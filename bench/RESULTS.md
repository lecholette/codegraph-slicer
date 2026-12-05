# Smoke-test results (2026-12-05)

The slicer's job is discovery and correct context: starting from evidence of a problem, hand the
fixer the code that has to change, and little else. Security findings are one kind of evidence; a
more specialized tool can sit on top of the slicer to hunt and fix those. These are first,
small-sample numbers meant to find blind spots, not to rank against other tools.

## 1. Fix context on real bug-fix commits (primary)

`bench/fix_context.py`: for recent commits that change a test and source code with a fix-like
subject, index the fixed revision, slice from the changed test (symbol, or `path:line` when the test
lives in an anonymous `it()` callback), and score the share of source symbols the real fix changed
that appear in the slice. Budget 8,000 tokens.

| repo | lang | commits scored | mean recall | all targets found | median slice tokens |
| --- | --- | ---: | ---: | ---: | ---: |
| codegraph-slicer | Python | 5 | 0.35 | 1 | 1,591 |
| flask | Python | 6 | 0.00 | 0 | 432 |
| axios | JS | 4 | 0.25 | 1 | 804 |
| express | JS | 0 (5 skipped) | n/a | n/a | n/a |

What this exposed (discovery gaps, in order of impact):
1. **Untyped receivers don't resolve.** Flask tests call `app.run(...)` where `app` is a pytest
   fixture; the slice stops at the test. Needs fixture-to-return-type resolution and a ranked
   name-based fallback for unresolved methods.
2. **Anonymous callbacks aren't symbols.** JS tests (`it(() => ...)`), route factories that return
   handlers, and promise callbacks have no symbol, so nothing can anchor on them or walk out of them.
3. **Assigned methods aren't indexed.** Express defines `res.send = function send(body) {...}`; the
   fix targets aren't symbols, so all 5 commits were unscorable.

Raw rows: `results/fix-context/*.json`.

## 2. Context fidelity for taint paths

`bench/context_fidelity.py`: for each taint finding, slice with the path lines as anchors and check
that every step (source, each hop, sink) is inside a rendered span.

| target | findings | full path in slice | multi-file | median slice tokens | slice / touched files |
| --- | ---: | ---: | ---: | ---: | ---: |
| code-safety VulnShop (Django) | 23 | 23 | 0 | 411 | 0.19 |
| 3-file Express probe (TS) | 2 | 2 | 2 | 405 | 1.89 (tiny files) |

## 3. Taint discovery (secondary)

OWASP BenchmarkPython v0.1 (`bench/owasp_python.py`, fetched at run time, GPL-3, not vendored).
Two engine fixes on this branch, both generic: function-local imports no longer make a function
opaque, and unresolved method calls carry the receiver's taint (`data.get(k)`, `s.strip()`).

| run | TPR | FPR | score (TPR - FPR) | opaque functions |
| --- | ---: | ---: | ---: | ---: |
| baseline | 0.033 | 0.020 | 0.013 | 2,410 / 3,707 |
| after fixes | 0.375 | 0.137 | 0.238 | 1,353 / 3,707 |

Of the remaining opaque functions, 1,230 are `init(app)` route registrars (their nested handlers are
analyzed separately) and 122 use `match` statements, which the flow gate still rejects. XSS scores 0:
returning a tainted string from a Flask view isn't modeled as a sink.

code-safety VulnShop (MIT, `laugiov/code-safety` @ 337c598), scored against the code's own
`VULNERABILITY Vxx` docstring labels because the shipped ground-truth JSON has stale lines and
function names: 14/21 baseline, 16/21 after the fixes; misses are stored XSS (3), a Django
`request.COOKIES` source, and one handler with a nested class. Two extra findings
(`server_logs`, `product_filter`) look like real, unlabeled injections.

OWASP Juice Shop (TS, MIT, @ bbcf269) server code (`routes/ lib/ server.ts models/`): 0 findings at
first, because every route is a factory returning an arrow handler and some destructure the request
(`({ params, query }) =>`). After the closure/destructuring fix on this branch: 13 findings, including
both `vuln-code-snippet vuln-line` SQLi lines (`login.ts:34`, `search.ts:23`), the SSRF in
`profileImageUrlUpload.ts`, the `eval` in `userProfile.ts`, and 3 of 4 `res.sendFile` file servers.
The closure fix is in the taint analyzer only; the slicer's symbol index still lacks callbacks (gap 2).
