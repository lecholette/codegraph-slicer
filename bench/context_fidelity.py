#!/usr/bin/env python3
"""Does the slice for a taint finding hand a fixer the whole source-to-sink path, and at what size?

For every finding in a `codegraph-slicer taint --format json` report, slice the snapshot with the
finding's path lines as anchors and check that each step line (source, every propagation hop, sink)
falls inside a rendered span. Size is compared with the full text of the files the path touches.

    python bench/context_fidelity.py --db g.sqlite --root SRC --taint taint.json [--max-tokens 8000]

Language-agnostic: it only uses the taint JSON and the slice JSON.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

SPAN_RE = re.compile(r"^(?P<path>[^\s:]+):(?P<start>\d+)-(?P<end>\d+)", re.MULTILINE)


def path_lines(finding: dict) -> list[tuple[str, int]]:
    """Distinct (file, line) pairs on a finding's path, source first, sink last."""
    seen: list[tuple[str, int]] = []
    for step in finding.get("steps") or []:
        key = (step["file"], int(step["line"]))
        if key not in seen:
            seen.append(key)
    for end in ("source", "sink"):
        loc = finding.get(end) or {}
        if loc.get("file") and loc.get("line"):
            key = (loc["file"], int(loc["line"]))
            if key not in seen:
                seen.append(key)
    return seen


def rendered_spans(slice_doc: dict) -> list[tuple[str, int, int]]:
    spans = []
    for entries in (slice_doc.get("sections") or {}).values():
        for entry in entries or []:
            for match in SPAN_RE.finditer(entry.get("text") or ""):
                spans.append((match["path"], int(match["start"]), int(match["end"])))
    return spans


def covered(lines: list[tuple[str, int]], spans: list[tuple[str, int, int]]) -> list[tuple[str, int]]:
    """The path lines that no rendered span contains."""
    return [(f, n) for f, n in lines if not any(f == p and a <= n <= b for p, a, b in spans)]


def estimate_tokens(text: str) -> int:
    return max(1, len(text) // 4)


def run_slice(cli: list[str], db: str, anchors: list[str], max_tokens: int) -> dict:
    out = subprocess.run(
        [*cli, "slice", "--db", db, "--format", "json", "--max-tokens", str(max_tokens), *anchors],
        capture_output=True, text=True, timeout=120,
    )
    if out.returncode != 0:
        return {"error": out.stderr.strip()[-300:]}
    return json.loads(out.stdout)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db", required=True)
    ap.add_argument("--root", required=True, help="source root the snapshot was synced from")
    ap.add_argument("--taint", required=True, help="taint report JSON")
    ap.add_argument("--max-tokens", type=int, default=8000)
    ap.add_argument("--out", help="write per-finding JSON here")
    args = ap.parse_args(argv)

    cli = [sys.executable, "-m", "codegraph_slicer"]
    findings = json.loads(Path(args.taint).read_text())["findings"]
    rows = []
    for finding in findings:
        lines = path_lines(finding)
        anchors = [f"{f}:{n}" for f, n in lines]
        doc = run_slice(cli, args.db, anchors, args.max_tokens)
        files = sorted({f for f, _ in lines})
        file_tokens = sum(estimate_tokens((Path(args.root) / f).read_text(errors="replace")) for f in files)
        missing = covered(lines, rendered_spans(doc)) if "error" not in doc else lines
        rows.append({
            "cwe": finding["cwe"],
            "sink": f"{finding['sink']['file']}:{finding['sink']['line']}",
            "path_lines": len(lines),
            "files": len(files),
            "missing": [f"{f}:{n}" for f, n in missing],
            "slice_tokens": doc.get("tokens"),
            "file_tokens": file_tokens,
            "error": doc.get("error"),
        })
    full = [r for r in rows if not r["missing"] and not r["error"]]
    ratios = sorted(r["slice_tokens"] / r["file_tokens"] for r in full if r["slice_tokens"])
    summary = {
        "findings": len(rows),
        "full_path_in_slice": len(full),
        "multi_file_findings": sum(1 for r in rows if r["files"] > 1),
        "median_slice_tokens": sorted(r["slice_tokens"] or 0 for r in rows)[len(rows) // 2] if rows else 0,
        "median_slice_to_file_ratio": round(ratios[len(ratios) // 2], 3) if ratios else None,
        "errors": sum(1 for r in rows if r["error"]),
    }
    if args.out:
        Path(args.out).write_text(json.dumps({"summary": summary, "rows": rows}, indent=2) + "\n")
    print(json.dumps(summary, indent=2))
    for r in rows:
        if r["missing"] or r["error"]:
            print("INCOMPLETE", r["cwe"], r["sink"], "missing", r["missing"], r["error"] or "")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
