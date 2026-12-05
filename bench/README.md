# OWASP BenchmarkPython harness

Scores the Python taint engine (`query_taint`, default Python spec) against
[OWASP BenchmarkPython v0.1](https://github.com/AppSec-Tool-Benchmarking/OWASP-BenchmarkPython).

## What it measures

The harness stages the benchmark's `testcode/` and `helpers/` in a temp
directory, indexes it with `GraphStore.sync_workspace` (one flat snapshot, no
per-case isolation), runs a single `query_taint`, and attributes every finding
to a case by the `BenchmarkTestNNNNN.py` file of its sink (falling back to the
source file). A case is *flagged* when any finding in its file carries the
case's CWE; CWE-94 and CWE-95 count as the same weakness.

Scored categories (400 cases):

| category | CWE | cases |
| --- | --- | ---: |
| cmdi | 78 | 20 |
| sqli | 89 | 16 |
| pathtraver | 22 | 168 |
| xss | 79 | 89 |
| codeinj | 94 | 53 |
| deserialization | 502 | 54 |

Everything else (`weakrand`, `xpathi`, `hash`, `securecookie`, `trustbound`,
`redirect`, `ldapi`, `xxe`) is listed in `summary.md` with counts and
deliberately not scored.

## Running it

```bash
# Use an existing checkout (fastest, recommended)
.venv/bin/python bench/owasp_python.py \
    --benchmark-dir /path/to/OWASP-BenchmarkPython

# No checkout: clones the pinned commit into ~/.cache/codegraph-slicer-bench/
.venv/bin/python bench/owasp_python.py

# Quick run over the first N expected-results rows
.venv/bin/python bench/owasp_python.py --benchmark-dir ... --limit 60
```

Optional flags: `--out DIR` (default `bench/results/owasp-python`),
`--commit SHA`, `--max-depth`, `--max-paths`, `--git-timeout`. Every git call
and the clone have a timeout.

Outputs, overwritten on each run:

* `results.csv` — `test,category,expected,flagged,finding_cwes`, sorted by test;
* `summary.json` — per-category and overall TP/FN/FP/TN, totals, metadata
  (slicer version and git sha, benchmark commit, date, runtimes), blockers;
* `summary.md` — the same table plus metadata.

`sync_seconds` and `taint_seconds` are reported separately so a change can be
attributed to indexing or to analysis.

## How to read the score

OWASP score is `TPR - FPR`: 1.0 is perfect, 0.0 is no better than flagging
nothing, negative means more false positives than true positives. TPR and FPR
are computed per category over that category's cases, then again overall
(micro-average).

## License

OWASP BenchmarkPython is GPL-3; this repository is Apache-2.0. The harness
fetches the benchmark at run time and never copies its sources into the repo.
The files under `bench/results/` contain only our own output — test names,
categories, verdicts, CWE labels, and timings — no benchmark source text. Keep
it that way: never commit benchmark code, only results in this shape.

## Caveat

Each benchmark case is a single file that imports shared `helpers/`. The score
therefore measures source/sink spec coverage, extractor coverage, and
intraprocedural precision. It says little about cross-file taint composition,
which is the engine's more distinctive feature.

## Baseline (2026-12-05, slicer 0.3.20)

| category | TP | FN | FP | TN | score |
| --- | ---: | ---: | ---: | ---: | ---: |
| cmdi | 0 | 13 | 0 | 7 | 0.0000 |
| sqli | 0 | 5 | 0 | 11 | 0.0000 |
| pathtraver | 0 | 65 | 0 | 103 | 0.0000 |
| xss | 0 | 31 | 0 | 58 | 0.0000 |
| codeinj | 5 | 15 | 5 | 28 | 0.0985 |
| deserialization | 0 | 18 | 0 | 36 | 0.0000 |
| overall | 5 | 147 | 5 | 243 | 0.0127 |

Ten findings total, all CWE-95. That is not yet a statement about the taint
rules. `flow.py` rejects `import` inside a function body, and nearly every
benchmark route function does a local `import` (`import urllib.parse`,
`import helpers.utils`, ...). Such a function is summarized as opaque, and an
opaque summary keeps only param-to-return flows — its sinks are dropped. 2,410
of 3,707 analyzed functions are opaque; 1,166 of those are opaque because of a
local import.

The single tuning lever with the largest expected effect is allowing
`ast.Import` / `ast.ImportFrom` inside function bodies for taint (imports do
not move data). Until then the benchmark measures that one restriction.
