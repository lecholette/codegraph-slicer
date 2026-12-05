#!/usr/bin/env python3
"""Discovery + context benchmark on real bug-fix commits.

For each fix commit that changes both a test and source code, check out the fixed revision, index
it, and slice from the changed test lines (the test that pins the bug). Score whether the slice
surfaces the source functions the real fix changed, and how many tokens it took to get there.

    python bench/fix_context.py --repo PATH --lang python|typescript [--commits 8] [--max-tokens 8000]

This is the question the slicer exists to answer: starting from evidence of a problem, does it
hand the fixer the code that has to change, without the rest of the repo? Language-agnostic: it
only uses git, the snapshot's symbols table, and `codegraph-slicer slice --format json`.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

LANG_EXT = {
    "python": (".py",),
    "typescript": (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"),
}
TEST_RE = re.compile(r"(^|/)(tests?|__tests__|spec)/|(^|/)test_[^/]+\.py$|_test\.py$|\.(test|spec)\.[jt]sx?$")
FIX_RE = re.compile(r"\b(fix|fixes|fixed|bug|regression|correct|handle)\b", re.I)
HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
SPAN_RE = re.compile(r"^(?P<path>[^\s:]+):(?P<start>\d+)-(?P<end>\d+)", re.M)


def git(repo: Path, *args: str, timeout: float = 300) -> str:
    out = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=timeout)
    if out.returncode != 0:
        raise RuntimeError(f"git {' '.join(args[:3])}: {out.stderr.strip()[-300:]}")
    return out.stdout


def is_test(path: str) -> bool:
    return bool(TEST_RE.search(path))


def candidate_commits(repo: Path, lang: str, limit: int, scan: int) -> list[tuple[str, str]]:
    exts = LANG_EXT[lang]
    log = git(repo, "log", "--no-merges", f"-n{scan}", "--format=@@%H %s", "--name-only")
    picked: list[tuple[str, str]] = []
    for block in log.split("@@")[1:]:
        head, *files = [line for line in block.splitlines() if line.strip()]
        sha, _, subject = head.partition(" ")
        code = [f for f in files if f.endswith(exts)]
        if not FIX_RE.search(subject) or len(files) > 8:
            continue
        if any(is_test(f) for f in code) and any(not is_test(f) for f in code):
            picked.append((sha, subject))
        if len(picked) >= limit:
            break
    return picked


def changed_lines(repo: Path, sha: str, exts: tuple[str, ...]) -> dict[str, set[int]]:
    """New-side line numbers per file changed by the commit (additions and the line after a deletion)."""
    diff = git(repo, "diff", "-U0", f"{sha}^", sha)
    lines: dict[str, set[int]] = {}
    current = None
    for row in diff.splitlines():
        if row.startswith("+++ "):
            path = row[6:] if row.startswith("+++ b/") else None
            current = path if path and path.endswith(exts) else None
        elif current and (m := HUNK_RE.match(row)):
            start, count = int(m[1]), int(m[2] or 1)
            lines.setdefault(current, set()).update(range(start, start + max(count, 1)))
    return lines


def enclosing_symbols(db: Path, path: str, lines: set[int]) -> set[str]:
    """Innermost function/method/class symbol containing each line."""
    con = sqlite3.connect(db)
    rows = con.execute(
        "select symbol_id, start_line, end_line from symbols where file_path = ? and kind != 'module'", (path,)
    ).fetchall()
    con.close()
    found = set()
    for line in lines:
        best = None
        for sid, start, end in rows:
            if start <= line <= end and (best is None or end - start < best[2] - best[1]):
                best = (sid, start, end)
        if best:
            found.add(best[0])
    return found


def run_slice(db: Path, anchors: list[str], max_tokens: int) -> dict:
    out = subprocess.run(
        [sys.executable, "-m", "codegraph_slicer", "slice", "--db", str(db), "--format", "json",
         "--max-tokens", str(max_tokens), *anchors],
        capture_output=True, text=True, timeout=300,
    )
    if out.returncode != 0:
        return {"error": out.stderr.strip()[-300:]}
    return json.loads(out.stdout)


def slice_symbols(doc: dict) -> tuple[set[str], list[tuple[str, int, int]]]:
    symbols, spans = set(), []
    for entries in (doc.get("sections") or {}).values():
        for entry in entries or []:
            if entry.get("symbol"):
                symbols.add(entry["symbol"])
            spans += [(m["path"], int(m["start"]), int(m["end"])) for m in SPAN_RE.finditer(entry.get("text") or "")]
    return symbols, spans


def evaluate(repo: Path, lang: str, sha: str, max_tokens: int, workdir: Path) -> dict:
    exts = LANG_EXT[lang]
    tree = workdir / sha[:12]
    git(repo, "worktree", "add", "--detach", "-f", str(tree), sha, timeout=600)
    try:
        db = workdir / f"{sha[:12]}.sqlite"
        sync = subprocess.run(
            [sys.executable, "-m", "codegraph_slicer", "sync", str(tree), "--db", str(db), "--skip-unparseable"],
            capture_output=True, text=True, timeout=600,
        )
        if sync.returncode != 0:
            return {"sha": sha, "error": "sync: " + sync.stderr.strip()[-200:]}
        changed = changed_lines(repo, sha, exts)
        test_syms, target_syms, test_lines = set(), set(), []
        for path, lines in changed.items():
            (test_syms if is_test(path) else target_syms).update(enclosing_symbols(db, path, lines))
            if is_test(path):
                test_lines += [f"{path}:{min(lines)}"]
        if not target_syms:
            return {"sha": sha, "error": "no indexed source symbol in the diff"}
        if not test_lines:
            return {"sha": sha, "error": "no test change in the diff"}
        # JS tests live in anonymous it()/test() callbacks with no symbol: fall back to path:line anchors.
        anchors = sorted(test_syms)[:6] or test_lines[:6]
        doc = run_slice(db, anchors, max_tokens)
        if "error" in doc:
            return {"sha": sha, "error": "slice: " + doc["error"]}
        got, _ = slice_symbols(doc)
        hit = sorted(target_syms & got)
        repo_tokens = sum(len((tree / p).read_text(errors="replace")) // 4
                          for p in git(tree, "ls-files").splitlines() if p.endswith(exts))
        return {
            "sha": sha,
            "anchors": anchors,
            "targets": sorted(target_syms),
            "found": hit,
            "recall": round(len(hit) / len(target_syms), 3),
            "all_found": len(hit) == len(target_syms),
            "slice_tokens": doc.get("tokens"),
            "repo_tokens": repo_tokens,
        }
    finally:
        git(repo, "worktree", "remove", "--force", str(tree))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--repo", required=True, type=Path)
    ap.add_argument("--lang", required=True, choices=sorted(LANG_EXT))
    ap.add_argument("--commits", type=int, default=8)
    ap.add_argument("--scan", type=int, default=600, help="how many recent commits to scan for fixes")
    ap.add_argument("--max-tokens", type=int, default=8000)
    ap.add_argument("--out", type=Path)
    args = ap.parse_args(argv)

    workdir = Path(tempfile.mkdtemp(prefix="fixctx-"))
    rows = []
    try:
        for sha, subject in candidate_commits(args.repo, args.lang, args.commits, args.scan):
            row = evaluate(args.repo, args.lang, sha, args.max_tokens, workdir)
            row["subject"] = subject[:90]
            rows.append(row)
            print(json.dumps({k: row.get(k) for k in ("sha", "recall", "slice_tokens", "error")}), flush=True)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    scored = [r for r in rows if "recall" in r]
    summary = {
        "repo": args.repo.name,
        "lang": args.lang,
        "commits_scored": len(scored),
        "commits_skipped": len(rows) - len(scored),
        "mean_recall": round(sum(r["recall"] for r in scored) / len(scored), 3) if scored else None,
        "all_targets_found": sum(r["all_found"] for r in scored),
        "median_slice_tokens": sorted(r["slice_tokens"] for r in scored)[len(scored) // 2] if scored else None,
        "max_tokens": args.max_tokens,
    }
    print(json.dumps(summary, indent=2))
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps({"summary": summary, "rows": rows}, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
