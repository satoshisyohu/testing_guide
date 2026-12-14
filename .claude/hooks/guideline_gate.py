#!/usr/bin/env python3
"""ガイドライン文書（docs/**/*.md）を機械的に検査する Stop hook。

使い方:
  Stop hook として:  python3 .claude/hooks/guideline_gate.py          （標準入力に hook の JSON）
  手で確かめるとき:  python3 .claude/hooks/guideline_gate.py --check  （問題があれば終了コード1）

判定（どちらも同じ入力なら同じ結果になる）:
  1. 出典: docs の各段落・各箇条に <!-- src: Q-xx --> か 【未決: Q-xx】 がある。
     src の ID は hearing/hearing.md で「状態: 確定」になっている。
     【未決: Q-xx】 の ID は hearing/hearing.md にある。
  2. 推敲: 各ファイルの内容が yomiyasu の検査記録と一致する
     （yomiyasu_check.py verify --final <file> --json の status が executed）。

問題があれば {"decision": "block"} で応答の終了を止め、理由を Claude に返す。
同じ応答の中で MAX_CONSECUTIVE_BLOCKS 回続けて止めたら、無限ループを防ぐため終了を許し、
未検査のファイルをユーザーに知らせる。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

MAX_CONSECUTIVE_BLOCKS = 3
DOCS_DIR = "docs"
HEARING_FILE = "hearing/hearing.md"
STATE_FILE = ".claude/state/guideline-gate.json"
VERIFY_TIMEOUT_SEC = 30

QID = r"Q-\d{2}(?:-[a-z])?"
SRC_RE = re.compile(r"<!--\s*src:\s*(.*?)\s*-->")
PENDING_RE = re.compile(r"【未決:\s*(" + QID + r")\s*】")
QID_RE = re.compile(r"^" + QID + r"$")
HEADING_RE = re.compile(r"^#{1,6}\s")
LIST_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
FENCE_RE = re.compile(r"^\s*(?:```|~~~)")
COMMENT_ONLY_RE = re.compile(r"^\s*<!--.*-->\s*$")
HEARING_Q_RE = re.compile(r"^#{2,4}\s+(" + QID + r")\b")
HEARING_STATUS_RE = re.compile(r"^-\s*状態:\s*(\S+)")


def project_dir() -> Path:
    env = os.environ.get("CLAUDE_PROJECT_DIR")
    return Path(env) if env else Path(__file__).resolve().parents[2]


def target_files(proj: Path) -> list[Path]:
    docs = proj / DOCS_DIR
    if not docs.is_dir():
        return []
    return sorted(p for p in docs.rglob("*.md") if p.is_file())


# ---------- 1. 出典 ----------

def load_hearing(proj: Path) -> dict[str, str]:
    """hearing.md から {質問ID: 状態} を読む。"""
    path = proj / HEARING_FILE
    if not path.is_file():
        return {}
    result: dict[str, str] = {}
    current: str | None = None
    for line in path.read_text(encoding="utf-8").splitlines():
        m = HEARING_Q_RE.match(line)
        if m:
            current = m.group(1)
            result[current] = "未記入"
            continue
        if current:
            s = HEARING_STATUS_RE.match(line)
            if s:
                result[current] = s.group(1)
    return result


def iter_blocks(lines: list[str]):
    """コードの囲みの外を空行で区切り、[(行番号, 行), ...] を返す。囲みの中は対象外。"""
    block: list[tuple[int, str]] = []
    in_fence = False
    for no, line in enumerate(lines, 1):
        if FENCE_RE.match(line):
            if block:
                yield block
                block = []
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if line.strip() == "":
            if block:
                yield block
                block = []
            continue
        block.append((no, line))
    if block:
        yield block


def split_units(block: list[tuple[int, str]]) -> list[list[tuple[int, str]]]:
    """箇条を含むブロックは箇条ごとに、それ以外はブロック全体を1単位にする。"""
    if not any(LIST_RE.match(line) for _, line in block):
        return [block]
    units: list[list[tuple[int, str]]] = []
    current: list[tuple[int, str]] = []
    for item in block:
        if LIST_RE.match(item[1]) and current:
            units.append(current)
            current = []
        current.append(item)
    if current:
        units.append(current)
    return units


def check_trace(proj: Path, path: Path, hearing: dict[str, str]) -> list[str]:
    rel = path.relative_to(proj).as_posix()
    problems: list[str] = []
    lines = path.read_text(encoding="utf-8").splitlines()
    for block in iter_blocks(lines):
        for unit in split_units(block):
            # 見出しと注記だけの単位は出典の注記を求めない（注記の中の ID は確かめる）
            body = [l for _, l in unit if not HEADING_RE.match(l) and not COMMENT_ONLY_RE.match(l)]
            first_no = unit[0][0]
            text = "\n".join(l for _, l in unit)
            srcs = SRC_RE.findall(text)
            pendings = PENDING_RE.findall(text)
            for raw in srcs:
                tokens = [t for t in re.split(r"[,、\s]+", raw) if t]
                if not tokens:
                    problems.append(f"{rel}:{first_no} 出典の注記が空です")
                for t in tokens:
                    if t == "meta":
                        continue
                    if not QID_RE.match(t):
                        problems.append(f"{rel}:{first_no} 出典 {t} は質問IDの形（Q-xx / Q-xx-a）ではありません")
                    elif t not in hearing:
                        problems.append(f"{rel}:{first_no} 出典 {t} は {HEARING_FILE} にありません")
                    elif hearing[t] != "確定":
                        problems.append(f"{rel}:{first_no} 出典 {t} は確定していません（状態: {hearing[t]}）。【未決: {t}】にするか、回答を確定させてください")
            for qid in pendings:
                if qid not in hearing:
                    problems.append(f"{rel}:{first_no} 【未決: {qid}】の {qid} は {HEARING_FILE} にありません")
            if body and not srcs and not pendings:
                problems.append(f"{rel}:{first_no} 出典の注記（<!-- src: Q-xx --> か 【未決: Q-xx】）がありません")
    return problems


# ---------- 2. 推敲（yomiyasu の検査記録） ----------

def version_key(name: str) -> tuple[int, ...] | None:
    try:
        return tuple(int(x) for x in name.split("."))
    except ValueError:
        return None


def find_checker() -> Path | None:
    env = os.environ.get("YOMIYASU_CHECK_SCRIPT")
    if env:
        p = Path(env).expanduser()
        return p if p.is_file() else None
    base = Path.home() / ".claude" / "plugins" / "cache" / "yomiyasu" / "yomiyasu"
    best: tuple[tuple[int, ...], Path] | None = None
    for p in base.glob("*/scripts/yomiyasu_check.py"):
        key = version_key(p.parent.parent.name)
        if key is not None and (best is None or key > best[0]):
            best = (key, p)
    if best:
        return best[1]
    fallback = Path.home() / ".claude" / "plugins" / "marketplaces" / "yomiyasu" / "scripts" / "yomiyasu_check.py"
    return fallback if fallback.is_file() else None


def verify_status(checker: Path, proj: Path, path: Path) -> str:
    rel = path.relative_to(proj).as_posix()
    try:
        r = subprocess.run(
            [sys.executable, "-B", str(checker), "verify", "--final", rel, "--json"],
            cwd=proj, capture_output=True, text=True, timeout=VERIFY_TIMEOUT_SEC,
        )
    except subprocess.TimeoutExpired:
        return "timeout"
    try:
        return json.loads(r.stdout).get("status") or f"exit={r.returncode}"
    except (json.JSONDecodeError, AttributeError):
        return f"exit={r.returncode}"


# ---------- まとめ ----------

def collect(proj: Path) -> tuple[list[str], list[str], list[str]]:
    """(出典の問題, 推敲の問題, ユーザーへの警告) を返す。"""
    files = target_files(proj)
    if not files:
        return [], [], []
    hearing = load_hearing(proj)
    trace: list[str] = []
    for f in files:
        trace.extend(check_trace(proj, f, hearing))
    review: list[str] = []
    warnings: list[str] = []
    checker = find_checker()
    if checker is None:
        warnings.append("yomiyasu_check.py が見つからないため、推敲の記録を確かめていません（yomiyasu プラグインを確認してください）。")
    else:
        for f in files:
            status = verify_status(checker, proj, f)
            if status != "executed":
                review.append(f"{f.relative_to(proj).as_posix()}: yomiyasu の検査記録と一致しません（{status}）")
    return trace, review, warnings


def format_problems(trace: list[str], review: list[str]) -> str:
    parts: list[str] = []
    if trace:
        parts.append("[出典]\n" + "\n".join(f"- {p}" for p in trace))
    if review:
        parts.append("[推敲]\n" + "\n".join(f"- {p}" for p in review))
    return "\n".join(parts)


def load_state(proj: Path) -> dict:
    try:
        return json.loads((proj / STATE_FILE).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def save_state(proj: Path, state: dict) -> None:
    path = proj / STATE_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")


def run_check(proj: Path) -> int:
    trace, review, warnings = collect(proj)
    for w in warnings:
        print(f"警告: {w}")
    if trace or review:
        print(format_problems(trace, review))
        return 1
    print(f"OK: {len(target_files(proj))} ファイルが出典と推敲の検査に通りました。")
    return 0


def run_hook(proj: Path) -> int:
    try:
        payload = json.load(sys.stdin)
    except (json.JSONDecodeError, ValueError):
        payload = {}
    trace, review, warnings = collect(proj)
    state = load_state(proj)
    blocks = int(state.get("blocks", 0)) if payload.get("stop_hook_active") else 0
    out: dict = {}
    if warnings:
        out["systemMessage"] = " ".join(warnings)

    if not trace and not review:
        save_state(proj, {"blocks": 0})
        if out:
            print(json.dumps(out, ensure_ascii=False))
        return 0

    problems = format_problems(trace, review)
    if blocks >= MAX_CONSECUTIVE_BLOCKS:
        save_state(proj, {"blocks": 0})
        msg = f"ガイドライン文書の検査に {MAX_CONSECUTIVE_BLOCKS} 回続けて通らなかったため、終了を許可しました。未解決の問題:\n{problems}"
        out["systemMessage"] = (out.get("systemMessage", "") + "\n" + msg).strip()
        print(json.dumps(out, ensure_ascii=False))
        return 0

    save_state(proj, {"blocks": blocks + 1})
    out["decision"] = "block"
    out["reason"] = (
        "ガイドライン文書が検査に通っていないため、応答を終えられません（CLAUDE.md「3.4 推敲の手順」）。\n"
        f"{problems}\n"
        "対応: 出典の問題を先に直してから、推敲が必要なファイルごとに yomiyasu:yomiyasu スキルで推敲し、"
        "最終稿を docs/ の元の場所へ写して、python3 .claude/hooks/guideline_gate.py --check が通ることを確かめてください。"
    )
    print(json.dumps(out, ensure_ascii=False))
    return 0


def main() -> int:
    proj = project_dir()
    if "--check" in sys.argv[1:]:
        return run_check(proj)
    return run_hook(proj)


if __name__ == "__main__":
    sys.exit(main())
