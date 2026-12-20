#!/usr/bin/env python3
"""Score the Python taint engine (``query_taint``) against OWASP BenchmarkPython.

The benchmark corpus is GPL-3 and this repository is Apache-2.0, so the harness
never copies benchmark sources into the repo. It clones the upstream repository
into a cache directory (or takes a local clone via ``--benchmark-dir``), stages
``testcode/`` and ``helpers/`` in a temporary directory, indexes them with the
public package API, and writes only our own results.

Usage::

    .venv/bin/python bench/owasp_python.py --benchmark-dir /path/to/clone
    .venv/bin/python bench/owasp_python.py            # clones into ~/.cache

Outputs (deterministic ordering) land in ``--out``:

* ``results.csv`` -- one row per scored test case;
* ``summary.json`` -- totals, metadata, runtimes;
* ``summary.md`` -- human-readable table.
"""

from __future__ import annotations

import argparse
import ast
import csv
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

BENCHMARK_URL = "https://github.com/AppSec-Tool-Benchmarking/OWASP-BenchmarkPython"
BENCHMARK_COMMIT = "0651ecf20d3aa53f6b763913419e71223ce5b639"
EXPECTED_FILE = "expectedresults-0.1.csv"
CACHE_ROOT = Path.home() / ".cache" / "codegraph-slicer-bench"
SCHEMA = "owasp-python-bench-v1"

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT = REPO_ROOT / "bench" / "results" / "owasp-python"

# Categories this engine models, in reporting order. ``codeinj`` is CWE-94 in
# the benchmark; the Python spec tags dynamic-code sinks as CWE-95, so the two
# are treated as the same weakness.
IN_SCOPE: tuple[tuple[str, int], ...] = (
    ("cmdi", 78),
    ("sqli", 89),
    ("pathtraver", 22),
    ("xss", 79),
    ("codeinj", 94),
    ("deserialization", 502),
)
SCOPE_CWE = dict(IN_SCOPE)
# Distinct CWE numbers that mean the same thing for scoring purposes.
CWE_ALIASES = {94: 95, 95: 94}

CASE_RE = re.compile(r"(BenchmarkTest\d{5})")
CWE_RE = re.compile(r"(?:cwe[-_ ]?)?(\d+)$", re.IGNORECASE)


# --------------------------------------------------------------------------
# Pure scoring helpers (covered by tests/test_bench_owasp_scoring.py)
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class ExpectedCase:
    name: str
    category: str
    expected: bool
    cwe: int


@dataclass(frozen=True)
class FindingRecord:
    cwe: int
    source_file: str
    sink_file: str


@dataclass(frozen=True)
class CaseOutcome:
    test: str
    category: str
    expected: bool
    flagged: bool
    finding_cwes: tuple[int, ...]


def parse_cwe(value: object) -> int:
    """Parse ``22`` (CSV) or ``CWE-78`` (report) into the integer weakness id."""
    if isinstance(value, int):
        return value
    text = str(value).strip()
    match = CWE_RE.search(text)
    if match is None:
        raise ValueError(f"unrecognized CWE value: {value!r}")
    return int(match.group(1))


def cwe_matches(finding_cwe: object, case_cwe: object) -> bool:
    """True when a finding's CWE is the one the case is scored against."""
    left, right = parse_cwe(finding_cwe), parse_cwe(case_cwe)
    return left == right or CWE_ALIASES.get(left) == right


def parse_expected(lines: Iterable[str]) -> list[ExpectedCase]:
    """Parse expected-results rows, skipping ``#`` comments and blank lines."""
    cases: list[ExpectedCase] = []
    for line in lines:
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        fields = [field.strip() for field in text.split(",")]
        if len(fields) < 4:
            raise ValueError(f"malformed expected-results row: {text!r}")
        name, category, verdict, cwe = fields[:4]
        if verdict.lower() not in ("true", "false"):
            raise ValueError(f"malformed expected verdict in row: {text!r}")
        cases.append(
            ExpectedCase(
                name=name,
                category=category,
                expected=verdict.lower() == "true",
                cwe=parse_cwe(cwe),
            )
        )
    return cases


def load_expected(path: os.PathLike[str] | str) -> list[ExpectedCase]:
    with open(path, encoding="utf-8") as handle:
        return parse_expected(handle)


def case_name_from_path(path: str) -> str | None:
    """Return the ``BenchmarkTestNNNNN`` stem of a path, if it names a case."""
    if not path:
        return None
    match = CASE_RE.search(Path(path).name)
    return match.group(1) if match else None


def attribute_case(finding: FindingRecord, known: Mapping[str, ExpectedCase]) -> str | None:
    """Attribute a finding to a case by its sink file, falling back to its source."""
    for path in (finding.sink_file, finding.source_file):
        name = case_name_from_path(path)
        if name is not None and name in known:
            return name
    return None


def group_findings_by_case(
    findings: Iterable[FindingRecord], known: Mapping[str, ExpectedCase]
) -> dict[str, list[int]]:
    grouped: dict[str, list[int]] = {}
    for finding in findings:
        name = attribute_case(finding, known)
        if name is None:
            continue
        grouped.setdefault(name, []).append(finding.cwe)
    return grouped


def is_in_scope(case: ExpectedCase) -> bool:
    return case.category in SCOPE_CWE


def score_cases(
    cases: Sequence[ExpectedCase], findings_by_case: Mapping[str, Sequence[int]]
) -> list[CaseOutcome]:
    """Score in-scope cases; out-of-scope categories are excluded entirely."""
    outcomes: list[CaseOutcome] = []
    for case in cases:
        if not is_in_scope(case):
            continue
        cwes = sorted({parse_cwe(cwe) for cwe in findings_by_case.get(case.name, ())})
        flagged = any(cwe_matches(cwe, case.cwe) for cwe in cwes)
        outcomes.append(
            CaseOutcome(
                test=case.name,
                category=case.category,
                expected=case.expected,
                flagged=flagged,
                finding_cwes=tuple(cwes),
            )
        )
    return outcomes


def aggregate(outcomes: Iterable[CaseOutcome]) -> dict[str, object]:
    tp = fn = fp = tn = 0
    for outcome in outcomes:
        if outcome.expected and outcome.flagged:
            tp += 1
        elif outcome.expected:
            fn += 1
        elif outcome.flagged:
            fp += 1
        else:
            tn += 1
    positives, negatives = tp + fn, fp + tn
    tpr = tp / positives if positives else 0.0
    fpr = fp / negatives if negatives else 0.0
    return {
        "tp": tp,
        "fn": fn,
        "fp": fp,
        "tn": tn,
        "tpr": tpr,
        "fpr": fpr,
        "score": tpr - fpr,
    }


def category_breakdown(outcomes: Sequence[CaseOutcome]) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for category, cwe in IN_SCOPE:
        subset = [outcome for outcome in outcomes if outcome.category == category]
        row: dict[str, object] = {
            "category": category,
            "cwe": f"CWE-{cwe}",
            "cases": len(subset),
        }
        row.update(aggregate(subset))
        rows.append(row)
    return rows


def not_modeled_breakdown(cases: Sequence[ExpectedCase]) -> list[dict[str, object]]:
    counts = Counter(case.category for case in cases if not is_in_scope(case))
    return [
        {"category": category, "cases": counts[category]}
        for category in sorted(counts)
    ]


def cross_category_findings(
    cases: Sequence[ExpectedCase], findings_by_case: Mapping[str, Sequence[int]]
) -> int:
    """Findings whose CWE does not match the category of the case they sit in."""
    known = {case.name: case for case in cases}
    noise = 0
    for name, cwes in findings_by_case.items():
        case = known.get(name)
        if case is None:
            continue
        noise += sum(1 for cwe in cwes if not cwe_matches(cwe, case.cwe))
    return noise


def unattributed_findings(
    findings: Iterable[FindingRecord], known: Mapping[str, ExpectedCase]
) -> int:
    return sum(1 for finding in findings if attribute_case(finding, known) is None)


# --------------------------------------------------------------------------
# Benchmark acquisition and staging
# --------------------------------------------------------------------------


def _run(args: list[str], timeout: float) -> None:
    result = subprocess.run(
        args, capture_output=True, text=True, timeout=timeout
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"command failed ({result.returncode}): {' '.join(args)}\n{result.stderr.strip()}"
        )


def ensure_benchmark(commit: str, *, timeout: float = 300.0) -> Path:
    """Return a checkout of ``commit``, cloning into the cache when absent."""
    target = CACHE_ROOT / "OWASP-BenchmarkPython"
    if not (target / EXPECTED_FILE).is_file():
        CACHE_ROOT.mkdir(parents=True, exist_ok=True)
        if target.exists():
            shutil.rmtree(target)
        _run(
            ["git", "clone", "--no-checkout", "--filter=blob:none", BENCHMARK_URL, str(target)],
            timeout,
        )
    head = git_sha(target)
    if head != commit:
        _run(["git", "-C", str(target), "fetch", "--depth", "1", "origin", commit], timeout)
        _run(["git", "-C", str(target), "checkout", "--detach", commit], timeout)
    return target


def git_sha(path: Path, *, timeout: float = 30.0) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def _local_imports(directory: Path) -> list[str]:
    """Top-level module names imported by the Python files in ``directory``."""
    names: set[str] = set()
    for path in sorted(directory.glob("*.py")):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (OSError, SyntaxError, UnicodeDecodeError):
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names.add(node.module.split(".")[0])
    return sorted(names)


def stage_benchmark(
    source: Path, destination: Path, case_names: set[str] | None = None
) -> None:
    """Copy the benchmark's Python modules into a temp root, nothing else.

    ``case_names`` restricts ``testcode/`` to those cases (quick runs); helpers
    are always staged because test cases import them.
    """
    destination.mkdir(parents=True, exist_ok=True)
    for name in ("testcode", "helpers"):
        src = source / name
        if not src.is_dir():
            raise FileNotFoundError(f"benchmark checkout is missing {name}/: {source}")
        if name == "testcode" and case_names is not None:
            (destination / name).mkdir()
            for case in sorted(case_names):
                shutil.copy2(src / f"{case}.py", destination / name / f"{case}.py")
            continue
        shutil.copytree(
            src, destination / name,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
    _stage_local_modules(source, destination)


def _stage_local_modules(source: Path, destination: Path) -> None:
    """Copy top-level modules that ``helpers/`` imports, when present."""
    for module in _local_imports(source / "helpers"):
        if module in ("testcode", "helpers"):
            continue
        file_candidate = source / f"{module}.py"
        dir_candidate = source / module
        if file_candidate.is_file():
            shutil.copy2(file_candidate, destination / file_candidate.name)
        elif dir_candidate.is_dir():
            shutil.copytree(
                dir_candidate, destination / dir_candidate.name,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
            )


# --------------------------------------------------------------------------
# Analysis run
# --------------------------------------------------------------------------


def run_taint(staged_root: Path, *, max_depth: int, max_paths: int):
    """Index ``staged_root`` and run one taint query; return (report, timings)."""
    from codegraph_slicer import GraphStore, query_taint
    from codegraph_slicer.store import sync_atomically

    with tempfile.TemporaryDirectory(prefix="owasp-python-db-") as tmp:
        db = Path(tmp) / "graph.sqlite"
        started = time.perf_counter()
        sync_atomically(
            db,
            lambda store: store.sync_workspace(staged_root, skip_unparseable=True),
        )
        sync_seconds = time.perf_counter() - started

        started = time.perf_counter()
        with GraphStore(db, readonly=True) as store:
            report = query_taint(store, max_depth=max_depth, max_paths=max_paths)
        taint_seconds = time.perf_counter() - started
    return report, sync_seconds, taint_seconds


def findings_to_records(report) -> list[FindingRecord]:
    return [
        FindingRecord(
            cwe=parse_cwe(finding.cwe),
            source_file=finding.source_file,
            sink_file=finding.sink_file,
        )
        for finding in report.findings
    ]


# --------------------------------------------------------------------------
# Output rendering
# --------------------------------------------------------------------------


def _ratio(value: float) -> str:
    return f"{value:.4f}"


def render_summary_markdown(summary: Mapping[str, Any]) -> str:
    bench = summary["benchmark"]
    slicer = summary["slicer"]
    runtimes = summary["runtimes"]
    lines = [
        "# OWASP BenchmarkPython v0.1 — codegraph-slicer taint",
        "",
        f"- slicer: {slicer['version']} ({slicer['git_sha'] or 'unknown'})",
        f"- benchmark: {bench['commit'] or 'unknown'}",
        f"- date: {summary['date']}",
        f"- spec: {slicer['spec']} (max_depth={slicer['max_depth']}, "
        f"max_paths={slicer['max_paths']})",
        f"- cases: {bench['cases_scored']} scored, {bench['cases_total']} in corpus"
        + (f", limit={bench['limit']}" if bench["limit"] is not None else ""),
        f"- runtimes: sync {runtimes['sync_seconds']:.2f}s, "
        f"taint {runtimes['taint_seconds']:.2f}s",
        "",
        "## Score by category",
        "",
        "| category | CWE | cases | TP | FN | FP | TN | TPR | FPR | score |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for row in summary["categories"]:
        lines.append(
            f"| {row['category']} | {row['cwe']} | {row['cases']} | {row['tp']} | "
            f"{row['fn']} | {row['fp']} | {row['tn']} | {_ratio(row['tpr'])} | "
            f"{_ratio(row['fpr'])} | {_ratio(row['score'])} |"
        )
    overall = summary["overall"]
    lines.append(
        f"| **overall** | | {bench['cases_scored']} | {overall['tp']} | "
        f"{overall['fn']} | {overall['fp']} | {overall['tn']} | "
        f"{_ratio(overall['tpr'])} | {_ratio(overall['fpr'])} | "
        f"{_ratio(overall['score'])} |"
    )
    lines.extend(
        [
            "",
            "Score is OWASP's `TPR - FPR` (0.0 is no better than flagging nothing, "
            "1.0 is perfect).",
            "",
            "## Findings",
            "",
            f"- total findings: {summary['totals']['findings']}",
            f"- unattributed findings: {summary['totals']['unattributed_findings']}",
            f"- cross-category findings: {summary['totals']['cross_category_findings']}",
            f"- truncated findings: {summary['totals']['truncated_findings']}",
            f"- functions analyzed: {summary['totals']['functions_analyzed']}",
            f"- opaque functions: {summary['totals']['opaque_functions']}",
            f"- scored cases containing an opaque function: "
            f"{summary['totals']['cases_with_opaque_functions']}",
            "",
            "## Not modeled",
            "",
            "| category | cases |",
            "| --- | ---: |",
        ]
    )
    for row in summary["not_modeled"]:
        lines.append(f"| {row['category']} | {row['cases']} |")
    if summary.get("blockers"):
        lines.extend(["", "## Blockers", ""])
        lines.extend(f"- {item}" for item in summary["blockers"])
    lines.append("")
    return "\n".join(lines)


def write_outputs(out_dir: Path, outcomes: Sequence[CaseOutcome], summary: Mapping[str, Any]) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    with open(out_dir / "results.csv", "w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(["test", "category", "expected", "flagged", "finding_cwes"])
        for outcome in sorted(outcomes, key=lambda item: item.test):
            writer.writerow([
                outcome.test,
                outcome.category,
                "true" if outcome.expected else "false",
                "true" if outcome.flagged else "false",
                ";".join(f"CWE-{cwe}" for cwe in outcome.finding_cwes),
            ])
    (out_dir / "summary.json").write_text(
        json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    (out_dir / "summary.md").write_text(render_summary_markdown(summary), encoding="utf-8")


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Score the Python taint engine against OWASP BenchmarkPython v0.1.",
    )
    parser.add_argument(
        "--benchmark-dir", type=Path, default=None,
        help=f"existing checkout of {BENCHMARK_URL}; clones into {CACHE_ROOT} when omitted",
    )
    parser.add_argument(
        "--commit", default=BENCHMARK_COMMIT, help="benchmark commit to use",
    )
    parser.add_argument(
        "--out", type=Path, default=DEFAULT_OUT, help=f"output directory (default: {DEFAULT_OUT})",
    )
    parser.add_argument(
        "--limit", type=int, default=None,
        help="score only the first N expected-results rows (quick runs)",
    )
    parser.add_argument("--max-depth", type=int, default=16)
    parser.add_argument("--max-paths", type=int, default=1_000_000)
    parser.add_argument(
        "--git-timeout", type=float, default=300.0, help="per-git-command timeout in seconds",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.limit is not None and args.limit < 1:
        raise SystemExit("--limit must be positive")

    started = time.perf_counter()
    source = args.benchmark_dir
    if source is None:
        print(f"cloning {BENCHMARK_URL} into {CACHE_ROOT} ...", file=sys.stderr)
        source = ensure_benchmark(args.commit, timeout=args.git_timeout)
    source = source.resolve()
    benchmark_commit = git_sha(source)

    cases = load_expected(source / EXPECTED_FILE)
    if args.limit is not None:
        cases = cases[: args.limit]
    known = {case.name: case for case in cases}

    with tempfile.TemporaryDirectory(prefix="owasp-python-src-") as staging:
        staged = Path(staging) / "root"
        stage_benchmark(
            source, staged,
            case_names={case.name for case in cases} if args.limit is not None else None,
        )
        print(f"indexing {staged} ...", file=sys.stderr)
        report, sync_seconds, taint_seconds = run_taint(
            staged, max_depth=args.max_depth, max_paths=args.max_paths,
        )

    findings = findings_to_records(report)
    grouped = group_findings_by_case(findings, known)
    outcomes = score_cases(cases, grouped)

    opaque_files = {entry.file for entry in report.diagnostics.opaque_functions}
    cases_with_opaque = sum(
        1 for outcome in outcomes
        if f"testcode/{outcome.test}.py" in opaque_files
    )

    status = _status_summary(report, findings)
    summary = {
        "schema": SCHEMA,
        "date": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "benchmark": {
            "url": BENCHMARK_URL,
            "commit": benchmark_commit,
            "expected_commit": args.commit,
            "dir": str(source),
            "expected_results": EXPECTED_FILE,
            "cases_total": len(load_expected(source / EXPECTED_FILE)),
            "cases_scored": len(outcomes),
            "limit": args.limit,
        },
        "slicer": {
            "version": _slicer_version(),
            "git_sha": git_sha(REPO_ROOT) or None,
            "spec": "python (default)",
            "max_depth": args.max_depth,
            "max_paths": args.max_paths,
            "skip_unparseable": True,
        },
        "runtimes": {
            "sync_seconds": round(sync_seconds, 3),
            "taint_seconds": round(taint_seconds, 3),
            "total_seconds": round(time.perf_counter() - started, 3),
        },
        "totals": {
            "findings": len(findings),
            "unattributed_findings": unattributed_findings(findings, known),
            "cross_category_findings": cross_category_findings(cases, grouped),
            "truncated_findings": report.diagnostics.truncated_findings,
            "functions_analyzed": report.stats.functions_analyzed,
            "opaque_functions": report.stats.opaque_functions,
            "cases_with_opaque_functions": cases_with_opaque,
        },
        "overall": aggregate(outcomes),
        "categories": category_breakdown(outcomes),
        "not_modeled": not_modeled_breakdown(cases),
        "blockers": status,
    }
    write_outputs(args.out, outcomes, summary)

    print(render_summary_markdown(summary))
    print(f"wrote {args.out}/results.csv, summary.json, summary.md", file=sys.stderr)
    return 0


def _slicer_version() -> str:
    try:
        from codegraph_slicer import __version__
    except Exception:  # pragma: no cover - package is required in practice
        return "unknown"
    return __version__


def _status_summary(report, findings: Sequence[FindingRecord]) -> list[str]:
    """Human-readable blockers found in the metrics, not in the corpus."""
    blockers: list[str] = []
    if not findings and report.stats.opaque_functions:
        blockers.append(
            f"no findings: {report.stats.opaque_functions} of "
            f"{report.stats.functions_analyzed} analyzed functions are opaque, "
            "and opaque summaries drop their sinks"
        )
    local_imports = sum(
        1 for message in report.diagnostics.messages
        if "unsupported Import" in message.message
    )
    if local_imports:
        blockers.append(
            f"{local_imports} functions are opaque because of an import inside "
            "the function body (the flow engine rejects local imports)"
        )
    return blockers


if __name__ == "__main__":
    raise SystemExit(main())
