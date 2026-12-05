# Smoke-test results (2026-12-05)

The slicer's job is discovery and correct context: starting from evidence of a problem, hand the
fixer the code that has to change, and little else. Security findings are one kind of evidence; a
more specialized tool can sit on top of the slicer to hunt and fix those. These are first,
small-sample numbers meant to find blind spots, not to rank against other tools.

## 1. Replay remediated issues (primary)

`bench/fix_context.py` replays real fixes. For recent commits that change a test and source code
with a fix-like subject: check out the commit before the fix, apply only the fix's test changes
(the regression test, SWE-bench style), index that tree, slice from the new test, and score the
share of pre-fix source symbols the real fix went on to change that the slice surfaces. Budget
8,000 tokens; up to 8 commits per repo; anchors fall back to `path:line` when a test lives in an
anonymous `it()`/`test()` callback; whole test classes are not used as anchors when a test method is.

| repo | lang | scored | recall (in slice) | hinted (slice or `coverage`) | recall by name | median slice tokens |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| codegraph-slicer | Python | 8 | 0.45 | 0.55 | 0.45 | 2,055 |
| flask | Python | 8 | 0.00 | 0.38 | 0.00 | 589 |
| axios | JS | 5 (3 skipped) | 0.20 | 0.20 | 0.20 | 1,098 |
| express | JS | 0 (8 skipped) | n/a | n/a | n/a | n/a |
| ky | TS | 7 (1 skipped) | 0.00 | 0.04 | 0.00 | 3,037 |
| gson | Java | 8 | 0.06 | 0.19 | 0.19 | 4,493 |

"Hinted" counts a target the fix changed if it is in the slice or named anywhere in the slice's
`coverage` block (frontier callee, unresolved-call candidate, overload sibling, `next`). It measures
whether the model is told where to look next, not whether the slice already holds the code. Token
counts include the coverage block. Before the block existed, recall was 0.44 / 0.00 / 0.20 / n/a /
0.00 / 0.06 at 1,591 / 432 / 804 / n/a / 2,668 / 4,045 median tokens.

"Recall by name" ignores Java overload suffixes (`value#7` vs `value`). Raw rows: `results/fix-replay/`.

### Discovery gaps, with the evidence for each

The `coverage` block does not close these gaps; it names them in the output so the model can act.
Gaps 1, 2 and 4 now show up as `depth.frontier`, `unresolved` candidates and `overloads`; gap 3 shows
up as an `anchor_fallbacks` entry. Gaps 5 and 6 are still silent.

1. **One call level down, no deeper.** In `--db` mode the slice adds the anchor's direct callees
   only; `--max-hops` applies to lazy `--root` mode. gson's BOM fix lives in `JsonReader.fillBuffer`,
   two calls below the test; the slice is the same 7 symbols at any hop setting with a 30K budget
   and 3.6K used. Fixes below a public entry point are out of reach in every language.
2. **Receivers without a visible type don't resolve.** Every flask miss: tests call `app.run`,
   `client.open`, `session_transaction` on pytest fixtures. Same shape in JS/TS: `axios.get` and
   `ky.post` are calls on instances built by a factory (`const ky = createInstance()`), so they never
   reach `Ky.#fetch` or `Axios.getUri`.
3. **Anonymous callbacks aren't symbols.** JS/TS tests live in `it(() => ...)`/`test(async t => ...)`;
   a `path:line` anchor inside one resolves to the whole module (ky `test/main.ts` is 3.7K lines),
   so the slice starts from module imports instead of the test's calls.
4. **Java overloads bind by name.** gson `JsonTreeWriter.value(Number)` (`value#7`) is reached as
   the first `value` overload; argument types aren't used.
5. **Dispatch through registries and interfaces.** gson's `TypeAdapters.URI`/`URL` are adapter
   constants selected at run time through `Gson.getAdapter`; `TypeAdapter.read` calls resolve to the
   abstract method, not `MapTypeAdapterFactory.Adapter.read`.
6. **Assigned methods aren't indexed.** express defines `res.send = function send(body) {...}`, so
   none of its fix targets are symbols and all 8 commits were unscorable (3 axios commits likewise).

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
