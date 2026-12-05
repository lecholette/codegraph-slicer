# codegraph-slicer help

`codegraph-slicer` indexes Python (`.py`), Java (`.java`), TypeScript (`.ts`, `.tsx`),
and JavaScript (`.js`, `.jsx`, `.mjs`, `.cjs`) source into a SQLite snapshot, then builds a
ranked repository map, extracts bounded context around symbols, reports bounded
transitive callers, compares two snapshots, or builds bounded local Python
control/data-flow slices. It is static syntax analysis: it does not import or
execute indexed code, execute tests, or infer runtime behavior.

After `pip install`, the executable can be called by name from any working
directory. Every query uses an existing database. The first
example creates one; the later commands reuse that same index:

```sh
codegraph-slicer sync /path/to/project --db /tmp/project.sqlite
codegraph-slicer map --db /tmp/project.sqlite
codegraph-slicer slice --db /tmp/project.sqlite package.module:run
codegraph-slicer impact package.module:run --db /tmp/project.sqlite --max-depth 3 --max-nodes 200
codegraph-slicer flow package.module:run --db /tmp/project.sqlite --variable total
codegraph-slicer taint --db /tmp/project.sqlite --sink-cwe CWE-78
```

To try it on the bundled example from a checkout:

```sh
codegraph-slicer sync examples --db /tmp/example.sqlite
codegraph-slicer map --db /tmp/example.sqlite --max-tokens 500
codegraph-slicer slice --db /tmp/example.sqlite spend:admit
```

`--help` on the command or a subcommand gives a short form. `README.md` covers
installation, the agent skill, and benchmarks; this file covers every flag and
the static-analysis limits (see [Analysis limits](#analysis-limits)).

## Workflow

1. Run `sync` once to create the snapshot database (add `--scope` for monorepo
   subtrees or `--skip-unparseable` for legacy files). On a huge unindexed
   repository where you already know the target, skip this step and use
   `slice --root` instead.
2. Run `map --recommend-workflow` (or `route --prompt`) to decide whether to
   slice or read files directly.
3. Run `slice` for bounded context around one or more anchors.
4. Run `impact` for bounded transitive call reachability from one function or
   method (it does not trace values), or `flow` for a local Python data/control
   slice.
5. To review changes, sync base and head source into separate databases and
   run `delta --base-db BASE --head-db HEAD`.
6. Inspect the report, then run any tests separately. `delta` only reports
   static test-selection gaps; `--selected-test` does not execute or certify a
   test.

## Commands

### `sync`

```text
codegraph-slicer sync ROOT --db DATABASE [--revision REVISION]
                           [--scope PATH ...] [--skip-unparseable]
                           [--format json|markdown|xml|hybrid]
```

`ROOT` is a workspace directory or Git repository. Without `--revision`, sync
indexes the workspace's current Python (`.py`), Java (`.java`), TypeScript
(`.ts`, `.tsx`), and JavaScript (`.js`, `.jsx`, `.mjs`, `.cjs`) files in
parallel (`CODEGRAPH_JOBS` controls worker count), pruning ignored build and
dependency directories (`node_modules`, `.git`, `build`, `target`, `.gradle`,
`.next`, `dist`, `out`, `vendor`) in a single filesystem walk. Repeat
`--scope PATH` to restrict indexing to specific repo-relative directories or
files while preserving repository-root relative paths. Add `--skip-unparseable`
to record and skip files that fail syntax parsing instead of aborting the sync.
With `--revision`, it reads the specified Git commit tree instead. `DATABASE` is created or updated. A database
holds one selected source root/snapshot: syncing another source replaces the
current snapshot in that database. Keep base and head in separate database
files when comparing them. Sync is the only command that writes a database.

The parser cache is keyed by the actual `ast_extractor.py` and `store.py` bytes
plus the Python major/minor version. Missing or stale identity triggers a full
parse even if source blobs are unchanged; another sync with the same identity
and unchanged source takes the normal cache path. Sync takes an immediate
SQLite transaction on a temporary copy of the database beside it, and replaces
`DATABASE` atomically only when the sync succeeds, holding the old database's write lock for the swap (a writer mid-transaction makes the sync exit 2 with `database is locked`, old database intact). A query that runs during a
sync sees the previous complete database, or a "no completed sync exists yet"
error if there is none. A failed sync leaves the previous database untouched.
Concurrent syncs into one database each build their own copy; the last to
finish wins.
Sync is the only supported writer: a foreign connection that stays open across
a sync keeps writing to the replaced file, and those writes are not kept.

`map`, `route`, `slice --db`, `impact`, and `flow` check the recorded source
root before ordinary queries. They exit `2` with `StaleSnapshotError` when an
indexed source file (or `tsconfig.json` / `tsconfig.base.json`) has changed, the
Git HEAD moved, metadata is missing, or freshness cannot be verified. Re-run
sync to refresh. To explicitly inspect the historical cached snapshot, pass
`--snapshot` to any of those commands; this mode remains read-only and does not
change the database.
Parse or SQL errors roll back both graph data and cache identity.

Sync detects the project layout; there is nothing to configure. Packages are
the top-level directories holding an `__init__.py`. A pure `src/` layout (no
top-level package and no `src/__init__.py`) is indexed by import name, so
`src/acme/core.py` is module `acme.core`; otherwise `src/` stays part of the
module name. A string constant whose first dotted part is a detected package
(for example `"acme.plugins"` in a registry) becomes an `IMPORTS` edge. The
sync result reports `source_root` and `packages`, and a layout change triggers
a full parse.

```sh
codegraph-slicer sync /path/to/project --db /tmp/project.sqlite
codegraph-slicer sync /path/to/repo --revision HEAD --db /tmp/head.sqlite
codegraph-slicer sync /path/to/repo --scope services/orders --scope libs/shared \
  --db /tmp/scoped.sqlite
codegraph-slicer sync /path/to/repo --skip-unparseable --db /tmp/project.sqlite
```

Next, pass the created database to `map` or `slice`.

### `map`

```text
codegraph-slicer map --db DATABASE [--seed MODULE_OR_PATH ...]
                      [--max-tokens N] [--outline] [--recommend-workflow]
                      [--format json|markdown|xml|hybrid]
```

`--db` must name an existing index and is opened read-only. Repeat `--seed` to
rank from one or more indexed module names or source paths; with no seeds,
ranking starts across the whole indexed repository. `--max-tokens` defaults to
2000 and is a deterministic estimate, not a model tokenizer count. Add
`--recommend-workflow` to prepend a deterministic `ScaleRecommendation`
advisory (see [Scale recommendation](#scale-recommendation)) within the
`--max-tokens` budget. The map includes whole file skeletons in rank order while they fit. When files are
omitted, JSON and Markdown report the exact omitted count; emitted and omitted
counts reconcile to the complete map. Increase `--max-tokens` to retrieve more.
Seeded maps omit zero-score files. If the highest-ranked file cannot fit, its
path and the token budget that admits it are reported. Unseeded legacy map
output is unchanged. Add `--outline` to emit schema version 1 with per-file
entities (`id`, `name`, `kind`, `signature`, and `line`) and typed resolved
neighbor edges (`CALLS`, `IMPORTS`, `USES_TYPE`, `INHERITS`, and `DEFINES`).
Outline edge records are compact `{from,to,kind}` triples. Each file has a
local `fNNNN` ID, and its entities use local `eNNNN` IDs; edge references use
`fNNNN:eNNNN` to distinguish entities across files. Seed files and their
entities are budgeted and displayed first in the order of repeated `--seed`
arguments; ranked neighbors follow. `omitted.files` and `omitted.entities` give
per-path counts, `omitted.edges` counts eligible edges with at least one
unselected endpoint, and the single `omitted.max_tokens` value is the
complete-candidate budget that admits all omitted records. Seeded zero-score
files are outside the outline candidate set. Required seed entities must fit;
otherwise the command refuses without printing output and reports the smallest
admitting `--max-tokens` value. If required omission metadata does not fit, the
command also refuses.
The budget includes complete
printed output and its trailing newline in either format. A budget too small
for required map metadata is an error. `--format` defaults to JSON.

```sh
codegraph-slicer map --db /tmp/project.sqlite --seed package.module --max-tokens 1800
```

#### Scale recommendation

`--recommend-workflow` adds a `scale_recommendation` object (schema version 1)
computed over indexed non-test source files. Fields: `scope`, `source_files`,
`source_loc`, `languages`, `mode`, `bypass_slicer`, `skip_commands`, and
`reason`, plus `slice_targets` when monoliths are found and `skipped_files` /
`skipped_languages` when the index was synced with `--skip-unparseable`.

A monolith is a non-test file with `>= 300` lines, `>= 15` definitions and
`>= 200` lines, or cyclomatic complexity `>= 25`. Rules apply in this order:

| `mode` | `reason` | When |
| --- | --- | --- |
| `direct_read` | `incomplete_index` | Skipped files in an indexed production language exceed 2% of production files |
| `direct_read` | `empty_index` | No source files are indexed |
| `slice_monoliths` | `monolith_present` | At least one monolith; its paths are in `slice_targets` |
| `graph_optional` | `coupled_graph` | `>= 40` resolved cross-file edges |
| `map_then_read` | `compact_scale` | `< 30` files and `< 5,000` LOC |
| `map_then_read` | `compact_python` | Python-only, `< 50` files and `< 7,500` LOC |
| `graph_optional` | `graph_candidate` | Anything larger |

`direct_read` and `map_then_read` set `bypass_slicer: true` and list `slice`
and `delta` in `skip_commands`. The recommendation is advisory.

```sh
codegraph-slicer map --db /tmp/project.sqlite --recommend-workflow --format markdown
```

Next, choose a symbol from the indexed repository and use `slice` to retrieve
its implementation and related context.

### `route`

```text
codegraph-slicer route --db DATABASE --prompt PROMPT [--snapshot]
                       [--format json|markdown|xml|hybrid]
```

`route` resolves file and symbol tokens mentioned in `PROMPT` against an
existing indexed snapshot in `< 25 ms`, computes 4-axis structural difficulty
(`D_loc`, `D_coupling`, `D_monolith`, `D_spec`, and composite `R_struct`), and
returns `workflow_mode`, `bypass_slicer`, `resolved_anchors`, `target_files`,
and ranked `slice_targets`. Like `map`, it opens the database read-only and
refuses a stale snapshot unless `--snapshot` is passed.

```sh
codegraph-slicer route --db /tmp/project.sqlite \
  --prompt "Fix validation in CheckoutHandler.processOrder and update callers"
```

### `slice`

```text
codegraph-slicer slice (--db DATABASE | --root ROOT | --repo REPO) ANCHOR [ANCHOR ...]
                       [--ref REF] [--source-mode auto|local|remote]
                       [--cache-dir DIR] [--no-cache] [--refresh-cache]
                       [--max-tokens N] [--include-callee-bodies] [--outline]
                       [--include-imports] [--target-mode full|skeleton]
                       [--dedup-session] [--dedup-session-id ID] [--contracts]
                       [--max-files N] [--max-hops N] [--no-callers]
                       [--snapshot] [--format json|markdown|xml|hybrid]
```

Pass `--db DATABASE` (an existing index opened read-only), `--root ROOT`
(target-seeded lazy slicing of an unindexed workspace or `--ref` Git commit),
or `--repo REPO` (target-seeded lazy slicing from GitHub via `gh` CLI). With
none of them, `slice` exits `2`; `--db` cannot be combined with `--root`,
`--repo`, `--ref`, `--source-mode`, or remote cache flags. `--source-mode`
(`auto`, `local`, `remote`) controls whether local `--root` or remote `--repo`
is used when both are provided (verifying `origin` matches `--repo` in `auto`
and `local`). Lazy mode parses only the seed files, their resolved imports and
types up to `--max-hops` (default 2), and grep-matched candidate callers
(skipped with `--no-callers`), stopping at `--max-files` (default 40). It
emits a `coverage` block (`explored_files`, `indexed_files`, `truncated`,
`caller_discovery`, `tree_truncated`, `grep_note`, and any failed files) in
every format; callers outside that coverage are unexplored, not absent. Remote
`--repo` mode caches trees and SHA-1-verified blobs under `--cache-dir` (or
`CODEGRAPH_SLICER_CACHE_DIR` / `~/.cache/codegraph-slicer`) unless `--no-cache`
is set, and `--refresh-cache` bypasses cached tree TTL. `--snapshot` has no
effect in lazy mode.

`--target-mode skeleton` returns signature-only target implementations (useful
when you plan to read the target files anyway). `--dedup-session` compacts
types and callers already emitted by an earlier `slice` call in the same
session; pass `--dedup-session-id ID` to name the session explicitly.
When the slice contains ORM models, output carries a `<data_contracts>` block
(table, filters, columns, relations, PII). Recognized models: JPA entities,
SQLAlchemy models, EF Core entities (`[Table]`/`[Column]`/`[Key]`), gorm
structs (`gorm:"column:..."` tags, `TableName()`), and diesel/sqlx structs
(`#[diesel(table_name = ...)]`, `#[sqlx(...)]`, `derive(FromRow)`).
`--contracts` (or `CODEGRAPH_CONTRACTS=1`) annotates compressed method and
callee stubs with deterministic `@requires`, `@raises` (including 1-hop
`[via callee]` propagation), and `@mutates` clauses across Python, Java,
TypeScript, and JavaScript, failing open to unannotated stubs if tight
`--max-tokens` budgets would otherwise overflow.

Supply one or more anchors in any of these forms:

| Form | Meaning |
| --- | --- |
| `package.module:qualname` | A module-qualified symbol, such as `package.module:run` |
| `path/to/file.py:qualname` | A symbol's source path and qualified name |
| `path/to/file.py:line` | The innermost indexed definition containing that line |
| `symbol_id` | An exact symbol ID returned in index/query results |
| `package.module:` | The full source text of the module |

For example, `package.module:Outer.run` names a nested qualified symbol, and
`src/worker.py:42` selects the indexed definition containing line 42. Paths
are relative to the indexed root and use `/` separators. The selected root
controls module names: indexing a project root containing `acme/run/core.py`
gives `acme.run.core`, while indexing `acme/run` itself gives `core`. Beyond
the pure `src/` layout (see `sync`), the tool does not infer package roots.

`--max-tokens` defaults to 8000. It estimates the complete printed output as
`len(printed_output) // 4 + 1`, counting Unicode characters and the trailing
newline. JSON and Markdown each include their complete output, including
metadata. Required anchors and required type definitions must fit, as must
exact omission counts when optional records are dropped, or the command
refuses without printing a partial report. Increase `--max-tokens` to retrieve
more optional records. `--include-callee-bodies` adds optional callee
implementations instead of only their signatures; if a body does not fit, its
signature may still be returned and is counted as an emitted record.
Related class bodies whose combined size is larger than half the token budget
are summarized to keep their APIs visible; the half-budget threshold reserves
room for the selected target and other context when a set of class bodies
dominates a slice.
`--format` defaults to JSON.

Add `--outline` to return schema version 1 as a body-free structural graph. It
contains one `entities` table with deterministic local IDs (`e0001`, `e0002`,
...) and typed `edges` with `from`, `to`, `kind`, and source `line`. By default,
the graph includes observed `CALLS`, `USES_TYPE`, `INHERITS`, and `DEFINES`
relationships for the anchor neighborhood. Module (`:`) hops and `IMPORTS`
edges are included only with `--include-imports`. Every emitted edge endpoint
is present in `entities`; `omitted.edges` reports the exact number of eligible
edges whose other endpoint is outside the selected entities. IDs are assigned
by path, source line, and symbol ID; they are stable for the same indexed
snapshot and selected neighborhood. The `diagnostics` list keeps full
unresolved or external observations for anchors (`source`, textual `target`,
`kind`, source `line`, and `reason`); other entities have unresolved counts
keyed by local entity ID. These are observations, not claims that a target is
absent. Signatures, source locations, entities, and internal edges are
required; diagnostics are optional under the token budget. The query refuses
only if the required entities and edges do not fit.

`--include-imports` applies only with `--outline` and includes module nodes and
their one-hop import context.

When several anchors share required type definitions, those required types are
kept in the required section and are not repeated as optional callee entries.

```sh
codegraph-slicer slice --db /tmp/project.sqlite package.module:run package.module:helper
codegraph-slicer slice --db /tmp/project.sqlite src/worker.py:42 --include-callee-bodies --format markdown
codegraph-slicer slice --db /tmp/project.sqlite package.module:run --outline --format json
codegraph-slicer slice --db /tmp/project.sqlite package.module:run --outline --include-imports
codegraph-slicer slice --db /tmp/project.sqlite --format xml --target-mode skeleton \
  src/Checkout.java:CheckoutHandler.processOrder src/Validator.java:OrderValidator
codegraph-slicer slice --root /path/to/project --format xml --max-files 40 --max-hops 2 \
  src/Checkout.java:CheckoutHandler.processOrder
```

If the required definitions exceed `--max-tokens`, the command exits `2` with
`RequiredAnchorOverflow` and prints a `rerun:` line on stderr carrying the
smallest admitting `--max-tokens`; run that command as printed.

#### Coverage block

With `--db`, the result ends with a `coverage` block whenever the slice
stopped short of something (JSON key `coverage`; a trailing section in
markdown, xml and hybrid). It is omitted when there is nothing to report.

| field | meaning |
| --- | --- |
| `depth` | `callee_levels` expanded (1) and `frontier`: included symbols with `unexpanded_callees` |
| `unresolved` | `{from, line, call, candidates}`: calls with no resolved target; up to 3 name-matched candidates, ranked same file, then module prefix, then shortest |
| `overloads` | `{included, others}`: Java overload siblings (`name#N`) of an included symbol |
| `anchor_fallbacks` | `{anchor, resolved, reason}`: a `path:line` anchor resolved to a module or a span over 200 lines |
| `budget.dropped` | symbols cut by `--max-tokens` |
| `budget.compacted` | fields whose `field_readers` list was cut to reader ids (the section is held to ~25% of `--max-tokens` when callers or callees would not fit); slice the field for read sites |
| `next` | up to 3 anchors to slice next |
| `more` | counts of list entries trimmed to fit |

The block is counted inside `--max-tokens` and capped at 600 tokens. At
`--max-tokens 2000` or more, `min(400, 8%)` of the budget is reserved for it
out of optional callers and callees, so a slice that fills its budget still
carries it; required anchor content is never reduced for it. Candidates are
name matches, not resolved edges. `--no-coverage` omits the block. Lazy
`--root`/`--repo` mode keeps its own `coverage` object instead.

Next, inspect the returned sections; if the anchor is unknown, choose an
indexed symbol or module from the map/database.

### `impact`

```text
codegraph-slicer impact ANCHOR --db DATABASE [--max-depth N] [--max-nodes N]
                         [--unknown-boundaries N] [--max-tokens N]
                         [--snapshot] [--format json|markdown|xml|hybrid]
```

`impact` follows resolved `CALLS` edges backward from one indexed function or
method. `--max-depth` defaults to 3 caller hops and `--max-nodes` defaults to
200 returned caller nodes. Profile `python-call-impact-v2` uses caller fields
`symbol`, `depth`, `to`, and `line`. All edges are resolved `CALLS`; at depth 1,
`to: null` means the anchor. The smaller serialized representation wins:
a flat list of records or `{"columns":["symbol","depth","to","line"],"rows":[...]}`.
Callers are ordered by `(depth, symbol)` and filled up to `--max-nodes` and the
printed token budget. `omitted.max_nodes` counts depth-bounded callers excluded
by the node limit; `omitted.budget` counts eligible callers excluded by tokens.
The command refuses only if its header and first caller (if any) cannot fit.
`retrieve_details` is a runnable command with expanded node and admitting token
budgets for every caller within the requested depth and the requested unknown
sample, in the same output format. It does not expand the depth bound.

The total unresolved `CALLS` count and indexed-snapshot scope remain present.
`--unknown-boundaries N` requests a deterministic sample, independently bounded
from callers; unknown samples fill residual token room after callers.
`unknown_boundaries_omitted` counts every unprinted unknown record. These calls
cannot be linked to the selected anchor. `truncated` is true for omitted callers,
or reachable callers beyond the depth bound; unknown sampling is counted separately.
Markdown embeds the same versioned profile and exact printed token estimate.

This query reports static call reachability. It does not trace values, prove a
call executes at runtime, or establish that the result is a complete impact
set. It follows only resolved `CALLS` edges; dynamic dispatch, aliases or
external references may leave unknown boundaries.

### `delta`

```text
codegraph-slicer delta --base-db DATABASE --head-db DATABASE
                       [--forbid-import SOURCE TARGET ...]
                       [--selected-test PATH ...] [--max-tokens N] [--full]
                       [--projection legacy|v2] [--anchor SYMBOL ...]
                       [--kind KIND ...] [--edge-sample-limit N]
                       [--format json|markdown|xml|hybrid]
```

Both databases must already exist and are opened read-only. They should contain
the base and head snapshots respectively. Repeat `--forbid-import SOURCE
TARGET` for each forbidden module-prefix pair. Repeat `--selected-test PATH`
to record selected test paths when analyzing static test gaps; selection is not
evidence that a test ran or passed. `--format` defaults to JSON. `--max-tokens`
defaults to 8000 and bounds the complete printed output. The default
output is a priority-ranked summary with counts for every change kind, static
test reachability and gap status, plus exact omitted-record counts. Boundaries,
new cycles, complexity drift, import changes, affected entrypoints and test gaps
rank before routine symbol details. Call/import edge lists are always omitted
from summary mode; their counts and import-change samples are retained.
`serialized_tokens` estimates the complete printed JSON, including that field
and its trailing newline. In Markdown it still reports the JSON estimate, while
the budget applies to the complete rendered Markdown including its trailing
newline. Complexity drift over its configured threshold appears before lower-risk
drift. Each emitted test-coverage sample carries its own static status.

Use `--full` to include all raw delta details. It obeys the same budget and
refuses if the complete payload cannot fit. The command also refuses if summary
counts and metadata do not fit. Markdown reports use readable headings and
lists under the same budget. Static selected or reachable tests describe graph
selection only; this command never claims tests ran or passed. It distinguishes
whether tests were requested, updated-or-selected test evidence,
reachable-but-unselected tests, and no reachable tests. A requested path that
cannot be resolved is reported as unknown and refused. Summary output includes `--full --max-tokens N`
guidance for retrieving full details.

The default `legacy` projection keeps the existing output unchanged. Add
`--projection v2` for the additive `python-delta-v2` schema; using `--anchor`,
`--kind`, or `--edge-sample-limit` also selects v2 automatically. In v2, repeat
`--anchor SYMBOL` to retain records mentioning an exact symbol or a qualified
descendant, and repeat `--kind KIND` to retain a report category (such as
`complexity_drift`) or a relationship kind (such as `CALLS` or `IMPORTS`).
Filters apply before totals and samples are computed. The v2 `totals` object is
the one authoritative count per record kind; `samples` contains emitted
records, while `omitted` records the difference. Import relationships appear
only in `import_changes`; `added_edges` and `removed_edges` contain the other
relationship kinds. `--edge-sample-limit N` defaults to 20, must be at least 1,
and bounds added and removed edge samples independently. The same limit bounds
import change samples. Import change rows in this versioned projection are
deduplicated. `--full` is supported only by the
legacy projection and is refused with v2. Explicit `--projection legacy` cannot
be combined with v2 filters. The token budget covers complete JSON or Markdown
output, including its final newline.

```sh
codegraph-slicer sync /path/to/repo --revision BASE_REV --db /tmp/base.sqlite
codegraph-slicer sync /path/to/repo --revision HEAD --db /tmp/head.sqlite
codegraph-slicer delta --base-db /tmp/base.sqlite --head-db /tmp/head.sqlite \
  --forbid-import package.runtime package.execution \
  --selected-test tests/test_runtime.py --max-tokens 2400 --format markdown
codegraph-slicer delta --base-db /tmp/base.sqlite --head-db /tmp/head.sqlite \
  --full --max-tokens 8000
codegraph-slicer delta --base-db /tmp/base.sqlite --head-db /tmp/head.sqlite \
  --projection v2 --anchor package.runtime:run --kind CALLS \
  --edge-sample-limit 10 --max-tokens 2400
```

Edge identity is `(source, target, kind)`. Each reported line is one
representative occurrence, not a list of all call sites. Reachability uses
both snapshots, but test candidates and explicit test selections come from
observed HEAD test symbols. A test counts as updated only when its source
symbol changed; an edge rebind by itself does not count. Selection says only
that the test was selected, not that it ran. `affected_entrypoints` uses a
heuristic: `__main__` modules, module paths containing `cli`, `scripts`, or
`mcp`, and symbols named `main`. Arbitrary framework-decorated entrypoints are
not discovered automatically.

Next, review the static change report and run relevant tests separately. There
are no project-specific import boundaries unless supplied with
`--forbid-import`.

### `flow`

```text
codegraph-slicer flow ANCHOR --db DATABASE [--variable NAME_OR_ACCESS_PATH]
                      [--line LINE] [--direction backward|forward]
                      [--data-only] [--max-tokens N]
                      [--snapshot] [--compact]
                      [--format json|markdown|xml|hybrid]
```

`flow` requires one observed function or method; module/class and ambiguous
definitions are refused. It reads full module source from the cached snapshot,
analyzes one function on demand, and includes the observed symbol ID, file path,
database blob identity, and analyzed source SHA-256. Analysis uses cached source; ordinary freshness checks still inspect the
recorded source root. Sync the database to observe later source
edits; both cold indexing and incremental updates retain ordinary snapshot
semantics. The database is opened read-only.

With neither `--variable` nor `--line`, the report contains the complete
function graph. A variable selects its observed definitions, or uses if no
definition is modeled. A line selects modeled nodes at that line; combining
both requires a node to match both. Unknown selections refuse. Traversal is
backward by default; `--direction forward` follows dependencies outward from
the selected values. Control dependencies are included by default;
`--data-only` excludes them. The report keeps selected nodes, edge endpoints,
relevant diagnostics, and graph-wide limitations. It records `query.variable`,
`query.line`, `query.direction`, and `query.include_control`. With no selection
criteria the full graph is returned with `seeds: []`, including its CFG and AST
edges.

`--compact` is an additive, versioned JSON representation for smaller flow
payloads. It emits schema `python-local-cpg-flow-compact-v1`: shared function,
path, source/blob/engine identity, query, and seeds appear once; nodes and edges
use a `columns` list with positional `rows`; diagnostics group repeated
`code`/`message` pairs and retain each node ID and line as an occurrence.
Node rows are never merged by source location, so distinct cleanup nodes on the
same line remain distinct. Node columns retain IDs, kinds, source spans and
text, reachability, synthetic status, definitions, uses, and mutation targets;
the compact projection therefore keeps the data and mutation facts available
in the full graph. Use ordinary JSON without `--compact` as the recovery path
when consumers need the original named-field records. The token budget applies
to the selected representation. With `--format markdown`, the compact schema
is shown as an unindented JSON block rather than expanded into the named-field
flow view. Its token header measures the complete printed Markdown, including
the header and final newline. JSON and Markdown estimates use a bounded
fixed-point calculation and refuse if they do not converge.

```sh
codegraph-slicer flow spend:admit --db /tmp/example.sqlite \
  --variable total --line 15
codegraph-slicer flow spend:admit --db /tmp/example.sqlite \
  --variable new_estimate_cents --direction forward --data-only --format markdown
codegraph-slicer flow spend:admit --db /tmp/example.sqlite --compact
```

On `examples/spend.py`, the first is a backward slice at the `total` guardrail predicate, showing
observed dependencies such as billed and new estimates, loop-carried liability,
and relevant guard control. The second follows only data dependencies forward
from `new_estimate_cents`, avoiding unrelated liability flows. These examples
depend on the indexed source revision: use the actual path/qualname and line in
your snapshot.

The `python-local-cpg-v3` profile adds explicit raised-value data provenance into exception bindings, including cleanup and bare re-raises.
The profile is statement-granularity and
intraprocedural. It replaces `python-local-cpg-v1` because ordered target reads
change graphs for previously accepted functions, including annotated memory
targets. Engine/Python identity remains explicit.
It supports synchronous and async functions (without explicit
await), assignments, annotated/augmented assignments, expressions, if/elif/else,
for/while and loop else, break/continue, return/raise, assert/pass, and eagerly
evaluated named expressions. Walrus expressions inside short-circuit or
conditional expressions are refused because the definition may not execute.
Potentially overlapping chained attribute/subscript targets, assignment writes
that also rebind their receiver, and memory targets whose own evaluation
walrus-rebinds the receiver are refused with a source location. Rebinding a
receiver or subpath invalidates older direct-path facts where modeled; aliases
remain unresolved.

`try`/`except`/`else`/`finally`, `except*`, `with`, and `async with` have
conservative statement-level exceptional transfers. Every protected statement,
including nested statements, may raise before or after its writes. This retains
both pre-store and post-store reaching definitions, including partial bindings;
it does not infer exception types or expression-level failure points. Handler
type expressions are evaluated in source order: walrus bindings in a type are
available to that handler and to later handler type expressions and bodies, but
not to earlier handlers. Only normal try-body completion enters `else`. Finalizers
run on normal, exceptional, return, break, and continue paths, with separate
copies for pending completions; a finalizer's abrupt completion replaces the
pending completion. Handler aliases
are bound only on the matched handler path and deleted on every exit, including
implicit errors. Type lookup or matching may itself raise after any walrus
bindings; those failures propagate outward with the bindings already made.
`except*` models possible matched-handler subsets in source order, preserving
effects of earlier handlers even when they raise; unmatched or pending failures
may propagate. Exception matching is an overapproximation.

Context expressions evaluate left to right before their `as` bindings and body;
walrus bindings in a manager expression are visible to its binding and later
context expressions. Assignment evaluates its value before targets from left to
right; annotated assignment does not locally evaluate its annotation, and
augmented assignment evaluates its target once before its value. Loop iterable
expressions run before target binding, whose target reads and walrus bindings are
modeled on both ordinary and structured-control paths. A `raise` evaluates its
exception expression before its cause.
Acquired managers exit in reverse order on all completions; failed acquisition
does not exit that manager, but still unwinds earlier acquisitions. Each
`__exit__`/`__aexit__` may raise. On exceptional completion it may also suppress
the error and continue after the context statement, skipping the remaining suite.
Suppression never directly converts return, break, or continue into normal flow.
These are conservative possibilities, not inferred manager behavior or runtime
execution; implicit async protocol operations are modeled without executing them.
When nested `try` blocks with nonempty `finally` suites, `with`, and `async with`
exceed depth 4 inside the selected function body, the report adds a limitation
with the observed depth and deepest block location because graph size grows exponentially.

List/set/dict comprehensions and generator expressions collapse their reads into
the enclosing statement. The first iterable reads the outer scope. All target
names are local throughout the implicit scope after that first iterable, and
neither targets nor access paths rooted in them leak into outer definitions or
reads. Generator expressions are accepted only when deferred expressions have
no outer-name captures (for example, `(item for item in items)`); deferred outer
captures are refused because later assignments could affect them. Async
comprehensions, comprehension walrus expressions, and targets other than names
or name destructuring are refused.

Boolean and other statement-level expression reads are conservative, not
expression-path precise. Calls have opaque effects: arguments and receivers
are visible, but purity, return values, and alias side effects are not inferred.
Direct attribute/subscript writes are recorded; dynamic indexes, wildcard paths,
and aliasing do not prove memory paths disjoint. Explicit await, yield, lambdas,
nested definitions, imports, global/nonlocal mutation, and deletion refuse with a
specific source location. Functions without structured exception/context syntax
retain the original graph behavior, which has no implicit exceptional transfers.

`--max-tokens` defaults to 8000. It estimates the complete compact-JSON flow
report as `len(compact_json) // 4 + 1`; this includes identity and graph data,
not the outer `tokens` field or Markdown. If the selected dependencies do not
fit, the command errors without trimming them. This is a deterministic size
estimate, not a tokenizer count.

## Results and errors

Commands print JSON by default; `--format markdown` produces a readable report,
`--format xml` produces an XML envelope (structured for `map`, `slice`, and `impact`;
`delta` and `flow` wrap their JSON in `<codegraph_report>`), and `--format hybrid`
produces a compact hybrid XML envelope (compact line-oriented entities, edges,
diagnostics, and callers inside XML tags — ~29% fewer prompt tokens for `slice --outline`,
`map --outline`, and `impact` with full XML validity). Successful commands exit `0`. Invalid input, unreadable
source/database, unsupported syntax, an unknown anchor/seed, or a budget that
cannot hold required content reports an error on stderr and exits `2`.
Successful empty results are still JSON/Markdown output with exit `0` (for
example, an empty repository map when no files are indexed). The program does
not turn an unknown anchor or invalid database into an empty result. A delta
with no detected changes returns its report with empty change collections and
exit `0`.

Errors keep their original first diagnostic line and may add `hint:` lines
with indexed anchor suggestions, observed flow-variable lines, or database
open-state facts. Unsupported flow syntax suggests using `slice` for the
resolved function. A missing flow variable or an already informative stale
or budget error does not add an inferred suggestion.

To inspect unresolved references from Python, using the stdlib SQLite driver:

```sh
python3 - <<'PY'
import sqlite3

db = sqlite3.connect("file:/tmp/project.sqlite?mode=ro", uri=True)
for row in db.execute(
    "SELECT source_file,line,target,reason FROM diagnostics "
    "ORDER BY source_file,line,target"
):
    print(*row, sep="\t")
PY
```

This does not require the `sqlite3` shell executable. Diagnostics include
unmatched, shadowed, external, or dynamic references; they are observations,
not inferred definitions.

## Analysis limits

The repository index remains a static syntax model. `flow` adds only the
bounded intraprocedural CFG, reaching-definition, and mutation profile described
above; it does not provide whole-program CPG/CFG, runtime dispatch, arbitrary
alias-flow, package-root inference beyond the `src/` layout, or runtime-import evaluation. The broader
index still resolves lexical lambda, `global`, `nonlocal`, and comprehension
scopes.

Module-level re-exports resolve by one rule: `pkg.Name` resolves exactly when
`pkg`'s own module-scope reference to `Name` would. That holds when the final
module binding of `Name` is an unconditional import. A binding inside
`if`/`try`/loops/`match`, a later assignment, `del`, `except ... as Name`, a
match capture, or a function that declares `global Name` and binds it leaves the name
unknown, both inside the module and through the re-export, even when
another branch restores the import. The final binding
wins over an earlier definition of the same name. A `global Name` declaration
counts in function and class bodies alike, and so does a walrus in a decorator,
default, base class or annotation (annotations count even where Python 3.14
or `from __future__ import annotations` would not evaluate them). Import statements find their module
path through the import system: `import pkg.sub` and `from pkg.sub import x`
reach the submodule whatever `pkg` binds as `sub`, and `from pkg import sub`
reads `pkg`'s binding first, then the submodule. Attribute access `pkg.sub`
follows `pkg`'s binding, which wins over a same-named submodule, both inside
the module and through the re-export. Not modelled, for
in-module and re-exported names alike: `import pkg.sub` rebinding the
package attribute `sub`, star imports, writes through
`globals()`/`vars()`/`exec`/`eval`, `setattr` or assignment from another
module (`pkg.Name = x`), module `__getattr__`, and `sys.modules` replacement.
`CALLS` edges are static; runtime rebinding can falsify them. Budgets are deterministic size estimates,
not exact model tokenizer counts. No speed or fixed compression-ratio guarantee
is made.

### `taint`

```text
codegraph-slicer taint --db DATABASE [--spec FILE.json] [--from ANCHOR]
                       [--sink-cwe CWE] [--max-depth N] [--max-paths N]
                       [--snapshot] [--format json|markdown]
```

`taint` composes function-local taint summaries along resolved `CALLS` edges.
Python functions are analyzed with the same validation rules as `flow`; TypeScript
and JavaScript functions are analyzed over their tree-sitter AST. Functions the
engine cannot model are reported under `diagnostics.opaque_functions` and treated
as opaque pass-throughs rather than aborting the query. Summaries are iterated to
a fixed point; if the bounded iteration cap is reached, the output records
`diagnostics.iteration_cap`.

`--spec` takes a JSON file, or the name of a built-in language spec: `python`
(the default), `typescript`, or `javascript`. The two JS spec names share one
provider and cover `.ts`, `.tsx`, `.js`, `.jsx`, `.mjs`, and `.cjs`; the report's
`schema` and `language` follow the selected spec
(`<language>-interprocedural-taint-v1`). A database holding several languages is
analyzed one provider at a time, so run `taint` once per language.

Each finding contains `cwe`, source `{file,line,expr}`, sink
`{file,line,call,arg}`, an ordered `steps` list (`source`, `assign`, `param`,
`return`, `arg`, `sink`), and `hops`. `--max-depth` bounds call hops;
`--max-paths` bounds returned findings. Ordering is deterministic. `--from`
restricts findings whose source expression lies in the resolved anchor's
function, and `--sink-cwe` filters by CWE.

The built-in Python spec lives in `codegraph_slicer/taint_specs.py`: request
data (Flask/Werkzeug/Django/Starlette, plus `Request`-annotated parameters),
`input()`, `sys.argv`, and `os.environ` are sources; shell (CWE-78), SQL
(CWE-89), dynamic code (CWE-95), path (CWE-22), deserialization (CWE-502),
outbound request (CWE-918), and template (CWE-79) calls are sinks;
`shlex.quote`, numeric casts, `os.path.basename`, `secure_filename`, HTML
escapes, and `bleach.clean` are sanitizers. Sink entries may set
`"match": "method"` (match the final method name regardless of receiver, as the
SQL rules do for `.execute`/`.executemany`), `"match": "property"` (match an
assignment target, object key, or JSX attribute such as `innerHTML`), and
`"arg_name"` (also inspect a named keyword argument). A `--spec` JSON file with
the same shape merges by entry `id`: same-id entries replace, new ids extend.

The built-in `typescript`/`javascript` spec uses Express/Koa/Fastify request
fields (`req.query`, `req.body`, `req.params`, `req.headers`, `req.cookies`),
`process.argv`, Next.js `request.nextUrl.searchParams` and `await request.json()`,
and browser `location.search`/`location.hash`/`document.cookie` as sources. Its
sinks are `exec`/`execSync`, `spawn`/`execFile` gated on `shell: true` (CWE-78),
`eval`, `new Function`, string-arg timers, and `vm.runInNewContext` (CWE-95),
`.query`/`.execute`/`.raw`/`$queryRawUnsafe` on argument 0 (CWE-89), `fs` reads
and writes plus `res.sendFile` (CWE-22), `fetch`, `axios.*`, `http(s)` requests,
and `got` (CWE-918), `res.send`/`res.write`/`innerHTML`/`document.write`/
`dangerouslySetInnerHTML` (CWE-79), and `unserialize`/`yaml.load` (CWE-502).
`parseInt`, `parseFloat`, `Number`, `encodeURIComponent`, `path.basename`,
`escape-html`, `validator.escape`, `shell-quote` `quote`, and
`DOMPurify.sanitize` are sanitizers.

Precision is unsound by design: no points-to or alias analysis, heap and object
fields approximated by root name, flow-insensitive branch/loop merges, only
statically resolved calls composing, dynamic dispatch unmodeled, decorators
transparent, and unresolved calls assumed to pass arguments through unless the
callee matches a sanitizer or sink. Method calls resolve from constructor
receivers, constructor-assigned locals, and `self.`/`this.`, with keyword
arguments bound to parameters by name. Receiver-agnostic method sinks can flag
unrelated objects that share a method name. Non-Python functions are skipped by
the Python provider. TypeScript/JavaScript adds no type-based resolution:
positional binding only (no keyword arguments), object fields approximately
tainted whole, dynamic `require`/`import` opaque, and a top-level function with
no indexed symbol (for example an `export default` arrow) analyzed inside its
module's top-level summary with a `symbol-less-function` diagnostic. Treat
findings as review leads, not proof.

### Go and Rust

- Go module ids come from the nearest `go.mod` at or above the file, plus the
  package directory relative to it (`example.com/m/pkg`). Nested modules get
  their own path (`raft-compat/go.mod` declaring `github.com/hashicorp/raft/compat`
  gives `github.com/hashicorp/raft/compat/testcluster`), and imports between
  modules in the same repo resolve. Every `.go` file in a directory shares one
  module id, as Go packages do. A file with no `go.mod` above it uses its
  relative directory path (`x/util`), so same-named packages in different
  directories stay separate.
- A Go type gets an `INHERITS` edge to each in-repo interface whose required
  methods its method set covers, pointer receivers included. Satisfaction is
  structural, so no `implements` clause is needed.
- Rust module ids are the crate name from the nearest `Cargo.toml` plus the
  module path (`grep_cli.process`). When no `Cargo.toml` can be read, the crate
  name comes from the `crates/<name>/src` or `<name>/src` layout.
- Crate names come only from a literal `[lib].name` or `[package].name` string
  in that `Cargo.toml`; a name inherited from a workspace manifest
  (`name.workspace = true`) falls back to the path layout.
- `impl Trait for Type` gives `Type` an `INHERITS` edge to the trait.
- Files pulled in only by `#[cfg(test)] mod name;` count as tests, like
  `_test.go` files.
- `READS` edges (method to field) and the `field_readers` slice section cover
  Go and Rust, as well as Java, TypeScript and Python.

### C# limits

Known static-analysis limits of the C# extractor:

- Integer literal suffixes (`u`, `ul`, `lu`) are typed as `int` for overload
  matching, so `M(1u)` may link to `M(int)`.
- Array receivers are treated as their element type: `xs.Clone()` on a
  `Widget[]` can link to `Widget.Clone`.
- Calls inside local functions are attributed to the enclosing method. Local
  functions get no symbol of their own, as with lambdas.
- Expression-bodied members (`=> ...`) are not elided from repo-map file
  skeletons, as with Java and TypeScript expression bodies.
- Inside a type marked with a test attribute (`[TestFixture]`, `[TestClass]`),
  member attributes are not recorded as type uses.
- `--outline-on-overflow` in lazy `--root`/`--repo` mode re-discovers and
  re-parses files instead of reusing the first pass.
- Lazy `--root`/`--repo` mode does not locate a generic type's file through a
  constructed type reference (`Box<User>`) unless the file is otherwise
  discovered.
- Single capital letters and framework-like type names (`Task`, `Action`) are
  assumed external unless declared in the same file, so a cross-file project
  type with such a name loses type and call edges.
- A dotted call chain (`Acme.Util.Helper.Run()`) whose head is no local,
  parameter or field of the enclosing type is read as a namespace-qualified
  type. A head that is an inherited member is misread that way and reported
  unresolved; a chain with a generic step (`Acme.Box<int>.Make()`) is not
  linked.
- A `using N;` namespace import inside one namespace block of a multi-block
  file is visible to the whole file. Aliases and `using static` stay inside
  their block.
- `global using` applies within the nearest enclosing `.csproj` directory, or
  repo-wide when no `.csproj` is indexed. Lazy `--root`/`--repo` mode does not
  look for `.csproj` files, so its global usings are always repo-wide.
