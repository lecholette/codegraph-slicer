import pytest

from codegraph_slicer import GraphStore
from codegraph_slicer.cli import main


def _snapshot(root, files):
    root.mkdir()
    for name, source in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source)
    db = root.parent / f"{root.name}.sqlite"
    with GraphStore(db) as store:
        store.sync_workspace(root)
    return db


def test_slice_format_xml(tmp_path, capsys):
    db = _snapshot(tmp_path / "src", {
        "pkg/a.py": (
            "class OptionGroup:\n"
            "    def __init__(self, name: str):\n"
            "        self.name = name\n\n"
            "def helper():\n"
            "    return OptionGroup('test')\n"
        ),
    })
    exit_code = main(["slice", "--db", str(db), "pkg.a:OptionGroup", "--format", "xml"])
    assert exit_code == 0
    out = capsys.readouterr().out
    assert "<context tokens=" in out
    assert "<target_implementations>" in out
    assert '<code_slice symbol="pkg.a:OptionGroup"' in out
    assert "class OptionGroup:" in out
    assert "</code_slice>" in out
    assert "<upstream_callers>" in out
    assert '<code_slice symbol="pkg.a:helper"' in out
    assert "</context>" in out


def test_slice_outline_format_xml(tmp_path, capsys):
    db = _snapshot(tmp_path / "src", {
        "pkg/a.py": (
            "def foo():\n"
            "    return bar()\n\n"
            "def bar():\n"
            "    return 1\n"
        ),
    })
    exit_code = main(["slice", "--db", str(db), "pkg.a:foo", "--outline", "--format", "xml"])
    assert exit_code == 0
    out = capsys.readouterr().out
    assert "<slice_outline" in out
    assert "<entities>" in out
    assert '<entity id=' in out
    assert 'symbol="pkg.a:foo"' in out
    assert "<edges>" in out
    assert '<edge kind="CALLS"' in out
    assert "</slice_outline>" in out


def test_map_format_xml(tmp_path, capsys):
    db = _snapshot(tmp_path / "src", {
        "pkg/a.py": "def f(): pass\n",
        "pkg/b.py": "def g(): pass\n",
    })
    exit_code = main(["map", "--db", str(db), "--format", "xml"])
    assert exit_code == 0
    out = capsys.readouterr().out
    assert "<repository_map tokens=" in out
    assert "<file path=" in out
    assert "</repository_map>" in out


def test_impact_format_xml(tmp_path, capsys):
    db = _snapshot(tmp_path / "src", {
        "pkg/a.py": "def leaf(): pass\n",
        "pkg/b.py": "from pkg.a import leaf\ndef caller(): leaf()\n",
    })
    exit_code = main(["impact", "pkg.a:leaf", "--db", str(db), "--format", "xml"])
    assert exit_code == 0
    out = capsys.readouterr().out
    assert "<call_impact" in out
    assert '<caller id=' in out
    assert 'symbol="pkg.b:caller"' in out
    assert "</call_impact>" in out


def test_slice_outline_format_hybrid(tmp_path, capsys):
    import xml.etree.ElementTree as ET

    db = _snapshot(tmp_path / "src", {
        "pkg/a.py": (
            "def foo(a: int = 1) -> int:\n"
            "    return bar()\n\n"
            "def bar():\n"
            "    return 1\n"
        ),
    })
    exit_code = main(["slice", "--db", str(db), "pkg.a:foo", "--outline", "--format", "hybrid"])
    assert exit_code == 0
    out = capsys.readouterr().out
    assert "<slice_outline" in out
    assert "[function] pkg.a:foo" in out
    assert "-[CALLS@" in out
    assert "<entity id=" not in out
    ET.fromstring(out)


def test_map_outline_format_hybrid_and_scale_recommendation(tmp_path, capsys):
    import xml.etree.ElementTree as ET

    db = _snapshot(tmp_path / "src", {
        "pkg/a.py": "from pkg.b import bar\ndef foo(x: int) -> int:\n    return bar(x)\n",
        "pkg/b.py": "def bar(x: int) -> int:\n    return x + 1\n",
    })
    assert main(["map", "--db", str(db), "--outline", "--format", "xml", "--max-tokens", "8000"]) == 0
    xml_out = capsys.readouterr().out
    assert main([
        "map", "--db", str(db), "--outline", "--recommend-workflow", "--format", "hybrid", "--max-tokens", "8000"
    ]) == 0
    hyb_out = capsys.readouterr().out
    assert "<repository_outline" in hyb_out
    assert "<ScaleRecommendation " in hyb_out
    assert "[function] foo (L2) ::" in hyb_out
    assert "<entity id=" not in hyb_out
    assert len(hyb_out) < len(xml_out)
    ET.fromstring(hyb_out)


def test_impact_format_hybrid(tmp_path, capsys):
    import xml.etree.ElementTree as ET

    db = _snapshot(tmp_path / "src", {
        "pkg/a.py": "def leaf(): pass\n",
        "pkg/b.py": "from pkg.a import leaf\ndef caller(): leaf()\n",
    })
    assert main(["impact", "pkg.a:leaf", "--db", str(db), "--format", "hybrid"]) == 0
    out = capsys.readouterr().out
    assert "<call_impact" in out
    assert "\n  [d=1] pkg.b:caller (L2)\n" in out
    assert "(:2)" not in out
    assert "<caller id=" not in out
    ET.fromstring(out)


def test_slice_outline_format_hybrid_xml_escaping_with_diagnostics(tmp_path, capsys):
    import xml.etree.ElementTree as ET

    db = _snapshot(tmp_path / "src", {
        "pkg/a.ts": (
            "export function wrap<T>(x: T): T {\n"
            "  return unknownHelper<T>(x) && other(x);\n"
            "}\n"
        ),
    })
    assert main(["slice", "--db", str(db), "pkg.a:wrap", "--outline", "--format", "hybrid"]) == 0
    out = capsys.readouterr().out
    assert "<slice_outline" in out
    assert "<diagnostic " not in out
    ET.fromstring(out)


def test_hybrid_strips_control_chars_normalizes_multiline_and_handles_tight_map_budget(tmp_path, capsys):
    import xml.etree.ElementTree as ET
    from codegraph_slicer.cli import render_xml_report

    ctrl_sig = "def tricky(\x0bx: int,\n  y: str = '<tag>&') -> None:"
    slice_res = {
        "schema_version": 1,
        "tokens": 100,
        "entities": [
            {
                "id": "e0001",
                "kind": "function",
                "symbol": "pkg.a:tricky",
                "path": "pkg/a.py",
                "line": "<1>\x0b",
                "signature": ctrl_sig,
            }
        ],
        "edges": [],
        "diagnostics": [
            {"source": "e0001", "kind": "UNRESOLVED", "line": 2, "target": "x<T>\x0b", "reason": "line1\nline2\x0b"}
        ],
    }
    rendered_slice = render_xml_report(slice_res, hybrid=True)
    ET.fromstring(rendered_slice)
    assert "\x0b" not in rendered_slice
    assert "<1>" not in rendered_slice
    assert "(&lt;1&gt;)" in rendered_slice or ":&lt;1&gt;)" in rendered_slice
    assert "\nline2" not in rendered_slice

    repo_res = {
        "schema_version": 1,
        "tokens": 80,
        "files": [{"id": "f0001", "path": "pkg/a.py", "entities": slice_res["entities"]}],
        "edges": [],
        "omitted": {"edges": 2},
    }
    rendered_repo = render_xml_report(repo_res, hybrid=True)
    ET.fromstring(rendered_repo)
    assert '<edges count="2" />' in rendered_repo

    # Tight budget between JSON tokens and hybrid+ScaleRecommendation tokens must truncate cleanly, not InvalidBudgetError
    db = _snapshot(tmp_path / "src_tight", {
        "pkg/a.py": "from pkg.b import bar\ndef foo(x: int) -> int:\n    return bar(x)\n",
        "pkg/b.py": "def bar(x: int) -> int:\n    return x + 1\n",
        "pkg/c.py": "def baz(x: int) -> int:\n    return x + 2\n",
    })
    assert main(["map", "--db", str(db), "--outline", "--format", "json", "--max-tokens", "8000"]) == 0
    json_raw = capsys.readouterr().out
    json_tokens = (len(json_raw) + 3) // 4
    # A budget tight around JSON tokens still succeeds for --recommend-workflow --format hybrid
    rc = main([
        "map", "--db", str(db), "--outline", "--recommend-workflow",
        "--format", "hybrid", "--max-tokens", str(json_tokens + 20),
    ])
    assert rc == 0
    hyb_out = capsys.readouterr().out
    ET.fromstring(hyb_out)
