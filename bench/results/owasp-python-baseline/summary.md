# OWASP BenchmarkPython v0.1 — codegraph-slicer taint

- slicer: 0.3.20 (3042f1fc36f642cc677ecbf89e8e62d2851fd9c8)
- benchmark: 0651ecf20d3aa53f6b763913419e71223ce5b639
- date: 2026-12-05T15:49:04Z
- spec: python (default) (max_depth=16, max_paths=1000000)
- cases: 400 scored, 1230 in corpus
- runtimes: sync 0.91s, taint 1.98s

## Score by category

| category | CWE | cases | TP | FN | FP | TN | TPR | FPR | score |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| cmdi | CWE-78 | 20 | 0 | 13 | 0 | 7 | 0.0000 | 0.0000 | 0.0000 |
| sqli | CWE-89 | 16 | 0 | 5 | 0 | 11 | 0.0000 | 0.0000 | 0.0000 |
| pathtraver | CWE-22 | 168 | 0 | 65 | 0 | 103 | 0.0000 | 0.0000 | 0.0000 |
| xss | CWE-79 | 89 | 0 | 31 | 0 | 58 | 0.0000 | 0.0000 | 0.0000 |
| codeinj | CWE-94 | 53 | 5 | 15 | 5 | 28 | 0.2500 | 0.1515 | 0.0985 |
| deserialization | CWE-502 | 54 | 0 | 18 | 0 | 36 | 0.0000 | 0.0000 | 0.0000 |
| **overall** | | 400 | 5 | 147 | 5 | 243 | 0.0329 | 0.0202 | 0.0127 |

Score is OWASP's `TPR - FPR` (0.0 is no better than flagging nothing, 1.0 is perfect).

## Findings

- total findings: 10
- unattributed findings: 0
- cross-category findings: 0
- truncated findings: 0
- functions analyzed: 3707
- opaque functions: 2410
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

## Blockers

- 1166 functions are opaque because of an import inside the function body (the flow engine rejects local imports)
