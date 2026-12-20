"""Coverage block on `slice --db`: where the slice stopped and why."""

import importlib.util
import json
from pathlib import Path

import pytest

from codegraph_slicer import GraphStore
from codegraph_slicer.cli import main
from codegraph_slicer.coverage import MIN_COVERAGE_TOKENS, estimate_coverage_tokens
from codegraph_slicer.slicer import RequiredAnchorOverflow, rendered_tokens, slice_context

BENCH = Path(__file__).resolve().parents[1] / "bench" / "fix_context.py"


def _snapshot(root: Path, files: dict[str, str]) -> Path:
    root.mkdir()
    for name, source in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source)
    db = root.parent / f"{root.name}.sqlite"
    with GraphStore(db) as store:
        store.sync_workspace(root)
    return db


def _slice(capsys, db: Path, *args: str) -> str:
    assert main(["slice", "--db", str(db), *args]) == 0
    return capsys.readouterr().out


CHAIN = {
    "pkg/chain.py": (
        "def c():\n    return 3\n\n\n"
        "def b():\n    return c() + 1\n\n\n"
        "def a(obj):\n    obj.run()\n    return b()\n"
    ),
    "pkg/foo.py": 'class Foo:\n    def run(self):\n        return "ran"\n',
}


@pytest.fixture
def chain_db(tmp_path):
    return _snapshot(tmp_path / "src", CHAIN)


def test_three_level_chain_lists_grandchild_in_frontier(chain_db, capsys):
    out = _slice(capsys, chain_db, "--format", "json", "pkg/chain.py:10")
    doc = json.loads(out)
    assert [e["symbol"] for e in doc["sections"]["downstream_dependencies"]] == ["pkg.chain:b"]
    depth = doc["coverage"]["depth"]
    assert depth["callee_levels"] == 1
    assert {"symbol": "pkg.chain:b", "unexpanded_callees": ["pkg.chain:c"]} in depth["frontier"]
    assert "pkg.chain:c" in doc["coverage"]["next"]
    assert doc["tokens"] == len(out) // 4 + 1, "coverage is counted in the printed token estimate"


def test_unresolved_method_call_names_indexed_candidate(chain_db, capsys):
    doc = json.loads(_slice(capsys, chain_db, "--format", "json", "pkg.chain:a"))
    unresolved = doc["coverage"]["unresolved"]
    assert unresolved == [
        {"from": "pkg.chain:a", "line": 10, "call": "obj.run", "candidates": ["pkg.foo:Foo.run"]}
    ]
    emitted = {e["symbol"] for v in doc["sections"].values() for e in v}
    assert "pkg.foo:Foo.run" not in emitted, "candidates are hints, never slice content"


def test_java_overload_siblings_listed(tmp_path, capsys):
    db = _snapshot(tmp_path / "src", {
        "com/x/Writer.java": (
            "package com.x;\n\npublic class Writer {\n"
            "    public Writer value(String s) {\n        return this;\n    }\n\n"
            "    public Writer value(long n) {\n        return this;\n    }\n\n"
            "    public Writer value(boolean b) {\n        return this;\n    }\n\n"
            '    public void emit() {\n        value("x");\n    }\n}\n'
        ),
    })
    doc = json.loads(_slice(capsys, db, "--format", "json", "com.x.Writer:Writer.emit"))
    (group,) = doc["coverage"]["overloads"]
    included = group["included"]
    assert included.split("#", 1)[0] == "com.x.Writer:Writer.value"
    expected = {"com.x.Writer:Writer.value", "com.x.Writer:Writer.value#2", "com.x.Writer:Writer.value#3"}
    assert set(group["others"]) == expected - {included}


def test_js_anchor_inside_anonymous_callback_reported_as_fallback(tmp_path, capsys):
    db = _snapshot(tmp_path / "src", {
        "lib.js": "function helper(x) {\n  return x + 1;\n}\nmodule.exports = { helper };\n",
        "test/lib.test.js": (
            "const { helper } = require('../lib');\n\n"
            "describe('helper', () => {\n  it('adds one', () => {\n"
            "    const got = helper(1);\n    expect(got).toBe(2);\n  });\n});\n"
        ),
    })
    doc = json.loads(_slice(capsys, db, "--format", "json", "test/lib.test.js:5"))
    assert doc["coverage"]["anchor_fallbacks"] == [
        {"anchor": "test/lib.test.js:5", "resolved": "test.lib.test:", "reason": "module"}
    ]


def test_symbol_anchor_is_never_a_fallback(tmp_path, capsys):
    db = _snapshot(tmp_path / "src", {"pkg/m.py": "def f():\n    return g()\n\n\ndef g():\n    return h()\n\n\ndef h():\n    return 1\n"})
    doc = json.loads(_slice(capsys, db, "--format", "json", "pkg.m:f"))
    assert "anchor_fallbacks" not in doc["coverage"]


@pytest.mark.parametrize("fmt", ["json", "markdown", "xml", "hybrid"])
def test_no_coverage_omits_block_and_leaves_slice_unchanged(chain_db, capsys, fmt):
    with_cov = _slice(capsys, chain_db, "--format", fmt, "pkg.chain:a")
    without = _slice(capsys, chain_db, "--format", fmt, "--no-coverage", "pkg.chain:a")
    if fmt == "json":
        on, off = json.loads(with_cov), json.loads(without)
        assert "coverage" in on and "coverage" not in off
        assert on["sections"] == off["sections"]
    else:
        assert "pkg.foo:Foo.run" in with_cov and "pkg.foo:Foo.run" not in without
        marker = "## Coverage" if fmt == "markdown" else "<coverage"
        assert marker in with_cov and marker not in without
        # Trailing section: everything before it is the unchanged slice (modulo the token header).
        head = with_cov.split("\n\n## Coverage" if fmt == "markdown" else "\n  <coverage", 1)[0]
        assert head.splitlines()[1:] == without.rstrip("\n").removesuffix("</context>").splitlines()[1:]


def test_empty_coverage_is_omitted(tmp_path, capsys):
    db = _snapshot(tmp_path / "src", {"pkg/a.py": "def alpha():\n    return 1\n"})
    doc = json.loads(_slice(capsys, db, "--format", "json", "pkg.a:alpha"))
    assert "coverage" not in doc


WIDE = {
    "pkg/wide.py": "\n".join(
        [f"def leaf{i}():\n    return {i}\n\n\ndef mid{i}():\n    return leaf{i}()\n\n" for i in range(40)]
        + ["def root():\n" + "".join(f"    mid{i}()\n" for i in range(40)) + "    return 0\n"]
    ),
}


def _printed_tokens(fmt: str, out: str) -> int:
    if fmt == "json":
        return json.loads(out)["tokens"]
    if fmt == "markdown":
        return int(out.split("Estimated context tokens: ", 1)[1].split("\n", 1)[0])
    return int(out.split('<context tokens="', 1)[1].split('"', 1)[0])


@pytest.mark.parametrize("fmt", ["json", "markdown", "xml"])
def test_tokens_stay_within_max_tokens_with_coverage(tmp_path, capsys, fmt):
    db = _snapshot(tmp_path / "src", WIDE)
    saw_trimmed = saw_full = False
    for budget in (300, 450, 600, 800, 1000, 1200, 1500, 2000, 3000, 6000):
        args = ["slice", "--db", str(db), "--format", fmt, "--max-tokens", str(budget), "pkg.wide:root"]
        on_code = off_code = 0
        try:
            main(args)
        except SystemExit as exc:
            on_code = exc.code
        on = capsys.readouterr().out
        try:
            main([*args, "--no-coverage"])
        except SystemExit as exc:
            off_code = exc.code
        off = capsys.readouterr().out
        assert on_code == off_code, "coverage must never change whether a slice fits"
        if on_code:
            continue
        assert len(on) // 4 + 1 <= budget
        assert _printed_tokens(fmt, on) <= budget
        if fmt == "json":
            doc = json.loads(on)
            if budget < 2000:  # no reservation below 2000: slice content is untouched
                assert doc["sections"] == json.loads(off)["sections"]
            cov = doc.get("coverage") or {}
            saw_trimmed |= bool(cov.get("more"))
            saw_full |= bool(cov) and not cov.get("more")
    if fmt == "json":
        assert saw_trimmed, "fixture should force '+N more' truncation at some budget"


def test_coverage_capped_near_600_tokens(tmp_path):
    db = _snapshot(tmp_path / "src", WIDE)
    with GraphStore(db) as store:
        on = slice_context(store, ["pkg.wide:root"], max_tokens=20000)
        off = slice_context(store, ["pkg.wide:root"], max_tokens=20000, no_coverage=True)
    assert on["sections"] == off["sections"]
    assert "more" in on["coverage"]
    assert MIN_COVERAGE_TOKENS <= on["tokens"] - off["tokens"] <= 620


def test_budget_dropped_lists_symbols_cut_by_max_tokens(tmp_path):
    params = ", ".join(f"parameter_number_{i}" for i in range(60))
    src = (
        f"def big({params}):\n    return 1\n\n\n"
        "def small():\n    return 2\n\n\n"
        "def root():\n    small()\n    return big(" + ", ".join(["0"] * 60) + ")\n"
    )
    db = _snapshot(tmp_path / "src", {"pkg/m.py": src})
    with GraphStore(db) as store:
        doc = slice_context(store, ["pkg.m:root"], max_tokens=300)
        off = slice_context(store, ["pkg.m:root"], max_tokens=300, no_coverage=True)
    assert [e["symbol"] for e in doc["sections"]["downstream_dependencies"]] == ["pkg.m:small"]
    assert doc["sections"] == off["sections"]
    assert doc["omitted"] == off["omitted"]
    cov = doc["coverage"]
    assert cov["budget"] == {"dropped": ["pkg.m:big"]}
    assert cov["next"] == ["pkg.m:big"]
    assert doc["tokens"] <= 300


def _bench():
    spec = importlib.util.spec_from_file_location("bench_fix_context", BENCH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_bench_hinted_recall_counts_slice_and_coverage_hints():
    bench = _bench()
    doc = {
        "coverage": {
            "depth": {"callee_levels": 1, "frontier": [{"symbol": "m:b", "unexpanded_callees": ["m:c"]}]},
            "unresolved": [{"from": "m:a", "line": 3, "call": "x.run", "candidates": ["m:Foo.run"]}],
            "overloads": [{"included": "m:W.value", "others": ["m:W.value#2"]}],
            "next": ["m:d"],
            "budget": {"dropped": ["m:Big"], "compacted": ["m:Field.x"]},
        }
    }
    hints = bench.coverage_hints(doc)
    assert hints == {"m:c", "m:Foo.run", "m:W.value#2", "m:d", "m:Big"}
    targets = {"m:a", "m:c", "m:Foo.run", "m:W.value#9", "m:d", "m:zzz"}
    assert bench.hinted_targets(targets, {"m:a"}, hints) == ["m:Foo.run", "m:W.value#9", "m:a", "m:c", "m:d"]
    assert bench.coverage_hints({}) == set()


def test_coverage_shrinks_to_fit_the_callers_render_estimator(chain_db):
    """The block is re-measured with the real estimator; an underestimate must not overflow."""

    def pricey(candidate):
        # Coverage costs 3x its JSON size under this renderer.
        base = len(json.dumps({k: v for k, v in candidate.items() if k != "coverage"})) // 4 + 1
        extra = len(json.dumps(candidate.get("coverage", {}))) * 3 // 4 if "coverage" in candidate else 0
        return base + extra

    with GraphStore(chain_db) as store:
        off = slice_context(store, ["pkg.chain:a"], max_tokens=2000, render_estimator=pricey, no_coverage=True)
        budget = off["tokens"] + 150
        on = slice_context(store, ["pkg.chain:a"], max_tokens=budget, render_estimator=pricey)
    assert on["sections"] == off["sections"]
    assert on["tokens"] == pricey(on) <= budget
    assert "coverage" in on


# --- review findings (codex) -------------------------------------------------


def _frontier_callees(doc: dict) -> set[str]:
    return {
        c
        for e in ((doc.get("coverage") or {}).get("depth") or {}).get("frontier") or []
        for c in e["unexpanded_callees"]
    }


def test_f1_member_rendered_inside_full_class_is_not_frontier(tmp_path):
    db = _snapshot(tmp_path / "src", {
        "pkg/m.py": (
            "def helper():\n    return 1\n\n\n"
            "class A:\n    def my_method(self):\n        return helper()\n\n\n"
            "def foo(a: A):\n    return a.my_method()\n"
        ),
    })
    with GraphStore(db) as store:
        doc = slice_context(store, ["pkg.m:foo"], max_tokens=8000)
    class_entry = next(e for e in doc["sections"]["types_and_schemas"] if e["symbol"] == "pkg.m:A")
    assert "return helper()" in class_entry["text"], "fixture premise: A is rendered in full"
    cov = doc.get("coverage") or {}
    assert "pkg.m:A.my_method" not in _frontier_callees(doc)
    assert "pkg.m:A.my_method" not in (cov.get("next") or [])
    # The visible method body is itself a frontier source.
    assert "pkg.m:helper" in _frontier_callees(doc)


def test_f2_unresolved_calls_from_module_anchor_in_js_callback(tmp_path, capsys):
    db = _snapshot(tmp_path / "src", {
        "lib.js": "class Store {\n  dispatch(action) {\n    return action;\n  }\n}\nmodule.exports = { Store };\n",
        "test/store.test.js": (
            "const { Store } = require('../lib');\n\n"
            "describe('store', () => {\n  it('dispatches', () => {\n"
            "    const myObj = make();\n    myObj.dispatch(1);\n  });\n});\n"
        ),
    })
    doc = json.loads(_slice(capsys, db, "--format", "json", "test/store.test.js:6"))
    calls = {(u["from"], u["call"]): u["candidates"] for u in doc["coverage"].get("unresolved") or []}
    hit = [c for (src, call), c in calls.items() if call.endswith("dispatch")]
    assert hit and "lib:Store.dispatch" in hit[0], calls


def test_f2_unresolved_calls_from_class_anchor_members(tmp_path):
    db = _snapshot(tmp_path / "src", {
        "pkg/svc.py": "class Svc:\n    def go(self, obj):\n        return obj.launch()\n",
        "pkg/rocket.py": "class Rocket:\n    def launch(self):\n        return 1\n",
    })
    with GraphStore(db) as store:
        doc = slice_context(store, ["pkg.svc:Svc"], max_tokens=8000)
    unresolved = (doc.get("coverage") or {}).get("unresolved") or []
    assert any(u["call"].endswith("launch") and "pkg.rocket:Rocket.launch" in u["candidates"] for u in unresolved), unresolved


def test_f3_frontier_includes_class_call_targets(tmp_path):
    db = _snapshot(tmp_path / "src", {
        "pkg/m.py": (
            "class B:\n    def __init__(self):\n        self.x = 1\n\n\n"
            "def c():\n    return B()\n\n\n"
            "def a():\n    return c()\n"
        ),
    })
    with GraphStore(db) as store:
        doc = slice_context(store, ["pkg.m:a"], max_tokens=8000)
    emitted = {e["symbol"] for v in doc["sections"].values() for e in v}
    assert "pkg.m:c" in emitted
    assert "pkg.m:B" in emitted or "pkg.m:B" in _frontier_callees(doc), doc.get("coverage")


def test_f4_js_private_methods_are_not_overloads(tmp_path, capsys):
    db = _snapshot(tmp_path / "src", {
        "lib.js": (
            "class Box {\n  #foo() {\n    return 1;\n  }\n\n  #bar() {\n    return 2;\n  }\n\n"
            "  run() {\n    return this.#foo() + this.#bar();\n  }\n}\nmodule.exports = { Box };\n"
        ),
    })
    with GraphStore(db) as store:
        ids = [r["symbol_id"] for r in store.rows("SELECT symbol_id FROM symbols WHERE symbol_id GLOB '*#*'")]
    assert ids, "fixture premise: private methods are indexed with '#'"
    doc = json.loads(_slice(capsys, db, "--format", "json", ids[0]))
    assert "overloads" not in (doc.get("coverage") or {}), doc.get("coverage")
    bench = _bench()
    assert bench.base_name("lib:Box.#foo") == "lib:Box.#foo"
    assert bench.base_name("m:W.value#7") == "m:W.value"


def test_f5_candidates_for_bare_and_dollar_names(tmp_path):
    db = _snapshot(tmp_path / "src", {
        "pkg/a.py": "def a(callback):\n    return callback()\n",
        "pkg/cb.py": "def callback():\n    return 1\n",
        "web/a.js": "function caller(obj) {\n  return obj.$run();\n}\nmodule.exports = { caller };\n",
        "web/k.js": "class K {\n  $run() {\n    return 1;\n  }\n}\nmodule.exports = { K };\n",
    })
    with GraphStore(db) as store:
        py = slice_context(store, ["pkg.a:a"], max_tokens=8000)
        js = slice_context(store, ["web.a:caller"], max_tokens=8000)
    py_u = (py.get("coverage") or {}).get("unresolved") or []
    js_u = (js.get("coverage") or {}).get("unresolved") or []
    assert any("pkg.cb:callback" in u["candidates"] for u in py_u), py_u
    assert any("web.k:K.$run" in u["candidates"] for u in js_u), js_u


@pytest.mark.parametrize("fmt", ["xml", "hybrid"])
def test_f6_xml_coverage_is_well_formed_with_control_chars(tmp_path, capsys, fmt):
    import xml.etree.ElementTree as ET

    db = _snapshot(tmp_path / "src", {
        "web/a.js": 'function a(obj) {\n  return obj["\x1b"].run();\n}\nmodule.exports = { a };\n',
        "web/r.js": "class R {\n  run() {\n    return 1;\n  }\n}\nmodule.exports = { R };\n",
        "pkg/a.py": 'def b():\n    return "\x1b".encode()\n',
    })
    for anchor in ("web.a:a", "pkg.a:b"):
        out = _slice(capsys, db, "--format", fmt, anchor)
        ET.fromstring(out)


def test_f7_candidate_lookup_is_one_symbols_scan(tmp_path, monkeypatch):
    from codegraph_slicer import coverage as coverage_mod

    body = "".join(f"    obj.m{i}()\n" for i in range(4))
    db = _snapshot(tmp_path / "src", {
        "pkg/a.py": "def a(obj):\n" + body + "    return 0\n",
        "pkg/t.py": "class T:\n" + "".join(f"    def m{i}(self):\n        return {i}\n\n" for i in range(5)),
    })
    with GraphStore(db) as store:
        anchor_rows = {"pkg.a:a": store.rows("SELECT * FROM symbols WHERE symbol_id='pkg.a:a'")[0]}
        real_rows = store.rows
        scans = []

        def spy(sql, params=()):
            if "FROM symbols" in sql and "qualname" in sql and "GLOB" in sql:
                scans.append(sql)
            return real_rows(sql, params)

        monkeypatch.setattr(store, "rows", spy)
        record = coverage_mod.collect_coverage(
            store, anchor_rows=anchor_rows, chosen=anchor_rows,
            sections={"target_implementations": [{"symbol": "pkg.a:a", "text": ""}]},
        )
    assert len(record.unresolved) == 4 and all(u.candidates for u in record.unresolved)
    assert len(scans) <= 1, f"{len(scans)} candidate scans"


FILLING = {
    "pkg/big.py": "\n".join(
        ["def helper():\n    return 1\n\n", "def target(x):\n    return helper() + x\n\n"]
        + [
            f"def caller{i}(x):\n"
            + "".join(f"    x = x + {j}  # step {j} of caller{i}\n" for j in range(25))
            + "    return target(x)\n\n"
            for i in range(150)
        ]
    ),
}


@pytest.mark.parametrize("budget", [3000, 4000, 8000])
def test_budget_filling_slice_reserves_room_for_coverage(tmp_path, budget):
    db = _snapshot(tmp_path / "src", FILLING)
    with GraphStore(db) as store:
        off = slice_context(store, ["pkg.big:target"], max_tokens=budget, no_coverage=True)
        on = slice_context(store, ["pkg.big:target"], max_tokens=budget)
    assert off.get("omitted"), "fixture premise: the slice fills the budget"
    assert off["tokens"] > budget - min(400, int(budget * 0.08)), "premise: no natural leftover"
    cov = on["coverage"]
    assert cov["depth"]["callee_levels"] == 1
    assert cov["budget"]["dropped"] or dict(cov.get("more", {})).get("dropped")
    assert on["tokens"] <= budget
    assert on["tokens"] == rendered_tokens(json.dumps(on, ensure_ascii=False, separators=(",", ":")))
    # Selection ran against max_tokens minus the reservation; leftover is not re-filled.
    reserve = min(400, int(budget * 0.08))
    assert on["tokens"] - estimate_coverage_tokens(cov) <= budget - reserve + 8


def test_no_reservation_below_2000_tokens(tmp_path):
    db = _snapshot(tmp_path / "src", FILLING)
    with GraphStore(db) as store:
        off = slice_context(store, ["pkg.big:target"], max_tokens=1900, no_coverage=True)
        on = slice_context(store, ["pkg.big:target"], max_tokens=1900)
    assert off.get("omitted"), "fixture premise: the slice fills the budget"
    assert on["sections"] == off["sections"]


def test_reservation_falls_back_when_required_content_needs_it(tmp_path):
    body = "".join(f"    x = x + {j}  # a long required line number {j}\n" for j in range(170))
    db = _snapshot(tmp_path / "src", {"pkg/r.py": "def big(x):\n" + body + "    return x\n"})
    with GraphStore(db) as store:
        off = slice_context(store, ["pkg.r:big"], max_tokens=4000, no_coverage=True)
        budget = off["tokens"] + 50  # fits without the reservation, not with it
        assert budget >= 2000 and off["tokens"] > budget - min(400, int(budget * 0.08))
        on = slice_context(store, ["pkg.r:big"], max_tokens=budget)
    assert on["sections"] == off["sections"]
    assert on["tokens"] <= budget


def test_coverage_not_collected_when_disabled_or_no_room(tmp_path, monkeypatch):
    import codegraph_slicer.slicer as slicer_mod

    def boom(*args, **kwargs):
        raise AssertionError("collect_coverage called")

    db = _snapshot(tmp_path / "src", FILLING)
    with GraphStore(db) as store:
        full = slice_context(store, ["pkg.big:target"], max_tokens=1900, no_coverage=True)
        assert 1900 - full["tokens"] < MIN_COVERAGE_TOKENS, "premise: no leftover below 2000"
        monkeypatch.setattr(slicer_mod, "collect_coverage", boom)
        slice_context(store, ["pkg.big:target"], max_tokens=1900)
        slice_context(store, ["pkg.big:target"], max_tokens=8000, no_coverage=True)
