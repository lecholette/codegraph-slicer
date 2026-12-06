#!/usr/bin/env python3
"""Discovery + context benchmark on real bug-fix commits.

Replays remediated issues. For each fix commit that changes both a test and source code: check out
the commit BEFORE the fix, apply only the fix's test changes (the regression test, as SWE-bench
does), index that tree, and slice from the new test. Score whether the slice surfaces the pre-fix
source symbols the real fix went on to change, and how many tokens it took to get there.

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
    "java": (".java",),
}
TEST_RE = re.compile(r"(^|/)(tests?|__tests__|spec)/|(^|/)test_[^/]+\.py$|_test\.py$|\.(test|spec)\.[jt]sx?$|Tests?\.java$")
FIX_RE = re.compile(r"\b(fix|fixes|fixed|bug|regression|correct|handle)\b", re.I)
HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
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


def changed_lines(repo: Path, sha: str, exts: tuple[str, ...], side: str) -> dict[str, set[int]]:
    """Changed line numbers per file, on the "old" (pre-fix) or "new" (post-fix) side of the diff.

    A pure insertion has no old lines; it counts the old line it was inserted after (and the next),
    since that is where a fixer has to look.
    """
    diff = git(repo, "diff", "-U0", f"{sha}^", sha)
    lines: dict[str, set[int]] = {}
    old_path = new_path = None
    for row in diff.splitlines():
        if row.startswith("--- "):
            old_path = row[6:] if row.startswith("--- a/") else None
        elif row.startswith("+++ "):
            new_path = row[6:] if row.startswith("+++ b/") else None
        elif m := HUNK_RE.match(row):
            if side == "old":
                path, start, count = old_path, int(m[1]), int(m[2] or 1)
                span = range(start, start + count) if count else range(max(start, 1), start + 2)
            else:
                path, start, count = new_path, int(m[3]), int(m[4] or 1)
                span = range(start, start + max(count, 1))
            if path and path.endswith(exts):
                lines.setdefault(path, set()).update(span)
    return lines


def drop_container_anchors(db: Path, symbols: set[str]) -> set[str]:
    """Keep `Class.method` anchors over the bare `Class` anchor (a changed import/field line otherwise
    anchors the whole test class, which eats the budget). Only classes are dropped: a test function
    that defines a nested route `test_x.index` must stay, since its body is what calls the code."""
    con = sqlite3.connect(db)
    kinds = dict(con.execute("select symbol_id, kind from symbols").fetchall())
    con.close()
    return {
        s for s in symbols
        if kinds.get(s) not in {"class", "interface", "enum", "record"}
        or not any(o != s and o.startswith(s + ".") for o in symbols)
    }


OVERLOAD_SUFFIX_RE = re.compile(r"#\d+$")


def base_name(symbol: str) -> str:
    """Symbol without a Java-style overload suffix (`Foo.value#7` -> `Foo.value`).

    Only a terminal numeric suffix is an overload; JS private methods (`Box.#foo`) keep their name.
    """
    return OVERLOAD_SUFFIX_RE.sub("", symbol)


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


EXTRA_SLICE_ARGS: list[str] = []


def run_slice(db: Path, anchors: list[str], max_tokens: int) -> dict:
    out = subprocess.run(
        [sys.executable, "-m", "codegraph_slicer", "slice", "--db", str(db), "--format", "json",
         "--max-tokens", str(max_tokens), *EXTRA_SLICE_ARGS, *anchors],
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


def section_breakdown(doc: dict, targets: set[str]) -> tuple[dict, dict, int]:
    """Approximate tokens per section (chars / 4), which section holds each found target,
    and the coverage block's size."""
    tokens, where = {}, {}
    for name, entries in (doc.get("sections") or {}).items():
        tokens[name] = sum(len(e.get("text") or "") for e in entries or []) // 4
        for e in entries or []:
            if e.get("symbol") in targets:
                where.setdefault(e["symbol"], name)
    cov = doc.get("coverage")
    return tokens, where, (len(json.dumps(cov)) // 4 if cov else 0)


def coverage_hints(doc: dict) -> set[str]:
    """Symbol ids the slice's coverage block names as places to expand next.

    Frontier callees, unresolved-call candidates, overload siblings, `next` anchors, and
    `budget.dropped` symbols (cut for the token budget; the model is told they exist).
    These are hints the consuming model could follow, not slice content.
    """
    cov = doc.get("coverage") or {}
    hints: set[str] = set()
    for entry in (cov.get("depth") or {}).get("frontier") or []:
        hints.update(entry.get("unexpanded_callees") or [])
    for entry in cov.get("unresolved") or []:
        hints.update(entry.get("candidates") or [])
    for entry in cov.get("overloads") or []:
        hints.update(entry.get("others") or [])
    hints.update(cov.get("next") or [])
    hints.update((cov.get("budget") or {}).get("dropped") or [])
    return hints


def hinted_targets(targets: set[str], got: set[str], hints: set[str]) -> list[str]:
    """Targets in the slice, or named by the coverage block exactly or by base name (no `#N`)."""
    hint_names = {base_name(h) for h in hints}
    return sorted(t for t in targets if t in got or t in hints or base_name(t) in hint_names)


def evaluate(repo: Path, lang: str, sha: str, max_tokens: int, workdir: Path) -> dict:
    """Replay a remediated issue: pre-fix code + the fix's new tests, slice from those tests,
    score against the pre-fix symbols the real fix went on to change."""
    exts = LANG_EXT[lang]
    tree = workdir / sha[:12]
    git(repo, "worktree", "add", "--detach", "-f", str(tree), f"{sha}^", timeout=600)
    try:
        test_files = [p for p in git(repo, "diff", "--name-only", f"{sha}^", sha).splitlines()
                      if p.endswith(exts) and is_test(p)]
        if test_files:
            patch = git(repo, "diff", "--binary", f"{sha}^", sha, "--", *test_files)
            applied = subprocess.run(["git", "-C", str(tree), "apply", "--whitespace=nowarn", "-"],
                                     input=patch, capture_output=True, text=True, timeout=120)
            if applied.returncode != 0:
                return {"sha": sha, "error": "test patch did not apply: " + applied.stderr.strip()[-150:]}
        db = workdir / f"{sha[:12]}.sqlite"
        sync = subprocess.run(
            [sys.executable, "-m", "codegraph_slicer", "sync", str(tree), "--db", str(db), "--skip-unparseable"],
            capture_output=True, text=True, timeout=600,
        )
        if sync.returncode != 0:
            return {"sha": sha, "error": "sync: " + sync.stderr.strip()[-200:]}
        test_syms, target_syms, test_lines = set(), set(), []
        for path, lines in changed_lines(repo, sha, exts, "new").items():
            if is_test(path):
                test_syms |= enclosing_symbols(db, path, lines)
                test_lines.append(f"{path}:{min(lines)}")
        for path, lines in changed_lines(repo, sha, exts, "old").items():
            if not is_test(path):
                target_syms |= enclosing_symbols(db, path, lines)
        test_syms = drop_container_anchors(db, test_syms)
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
        got_names = {base_name(g) for g in got}
        by_name = sorted(t for t in target_syms if base_name(t) in got_names)
        hinted = hinted_targets(target_syms, got, coverage_hints(doc))
        sec_tokens, hit_sections, cov_tokens = section_breakdown(doc, target_syms)
        repo_tokens = sum(len((tree / p).read_text(errors="replace")) // 4
                          for p in git(tree, "ls-files").splitlines() if p.endswith(exts))
        return {
            "sha": sha,
            "anchors": anchors,
            "targets": sorted(target_syms),
            "found": hit,
            "found_by_name": by_name,
            "recall": round(len(hit) / len(target_syms), 3),
            "all_found": len(hit) == len(target_syms),
            "hinted": hinted,
            "recall_hinted": round(len(hinted) / len(target_syms), 3),
            "slice_tokens": doc.get("tokens"),
            "section_tokens": sec_tokens,
            "hit_sections": hit_sections,
            "coverage_tokens": cov_tokens,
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
    ap.add_argument("--slice-arg", action="append", default=[], help="extra arg passed to `slice` (repeatable)")
    args = ap.parse_args(argv)
    EXTRA_SLICE_ARGS[:] = args.slice_arg

    workdir = Path(tempfile.mkdtemp(prefix="fixctx-"))
    rows = []
    try:
        for sha, subject in candidate_commits(args.repo, args.lang, args.commits, args.scan):
            row = evaluate(args.repo, args.lang, sha, args.max_tokens, workdir)
            row["subject"] = subject[:90]
            rows.append(row)
            print(json.dumps({k: row.get(k) for k in ("sha", "recall", "recall_hinted", "slice_tokens", "error")}), flush=True)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    scored = [r for r in rows if "recall" in r]
    summary = {
        "repo": args.repo.name,
        "lang": args.lang,
        "commits_scored": len(scored),
        "commits_skipped": len(rows) - len(scored),
        "mean_recall": round(sum(r["recall"] for r in scored) / len(scored), 3) if scored else None,
        "mean_recall_hinted": round(sum(r["recall_hinted"] for r in scored) / len(scored), 3) if scored else None,
        "all_targets_found": sum(r["all_found"] for r in scored),
        "mean_recall_by_name": round(sum(len(r["found_by_name"]) / len(r["targets"]) for r in scored) / len(scored), 3) if scored else None,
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
