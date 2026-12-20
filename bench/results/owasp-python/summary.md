# OWASP BenchmarkPython v0.1 — codegraph-slicer taint

- slicer: 0.3.20 (4b3993966407cadff46c95f595f620ce239e5ee0)
- benchmark: 0651ecf20d3aa53f6b763913419e71223ce5b639
- date: 2026-12-05T15:53:53Z
- spec: python (default) (max_depth=16, max_paths=1000000)
- cases: 400 scored, 1230 in corpus
- runtimes: sync 0.88s, taint 17.16s

## Score by category

| category | CWE | cases | TP | FN | FP | TN | TPR | FPR | score |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| cmdi | CWE-78 | 20 | 6 | 7 | 1 | 6 | 0.4615 | 0.1429 | 0.3187 |
| sqli | CWE-89 | 16 | 2 | 3 | 0 | 11 | 0.4000 | 0.0000 | 0.4000 |
| pathtraver | CWE-22 | 168 | 30 | 35 | 20 | 83 | 0.4615 | 0.1942 | 0.2674 |
| xss | CWE-79 | 89 | 0 | 31 | 0 | 58 | 0.0000 | 0.0000 | 0.0000 |
| codeinj | CWE-94 | 53 | 9 | 11 | 10 | 23 | 0.4500 | 0.3030 | 0.1470 |
| deserialization | CWE-502 | 54 | 10 | 8 | 3 | 33 | 0.5556 | 0.0833 | 0.4722 |
| **overall** | | 400 | 57 | 95 | 34 | 214 | 0.3750 | 0.1371 | 0.2379 |

Score is OWASP's `TPR - FPR` (0.0 is no better than flagging nothing, 1.0 is perfect).

## Findings

- total findings: 91
- unattributed findings: 0
- cross-category findings: 0
- truncated findings: 0
- functions analyzed: 3707
- opaque functions: 1353
- scored cases containing an opaque function: 400

## Not modeled

| category | cases |
| --- | ---: |
| hash | 151 |
| ldapi | 29 |
| redirect | 34 |
| securecookie | 39 |
| trustbound | 37 |
| weakrand | 326 |
| xpathi | 186 |
| xxe | 28 |
