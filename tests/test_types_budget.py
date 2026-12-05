from codegraph_slicer import GraphStore, slice_context
from codegraph_slicer.cli import render_markdown_report, render_xml_report

PARTS = [f"pkg.parts:Part{i}" for i in range(6)]
DOC = "\n".join(
    f"    option_{k} documents a knob that the service reads at startup time." for k in range(40)
)


def _write(root, files):
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def _project(root, n_parts, target_lines=0):
    """``run(engine: Engine)``: Engine is a near type (depth 1); its field types ``Part*`` are far
    (depth 2), each a documented class of ~730 tokens."""
    parts = "\n\n".join(
        f'class Part{i}:\n    """Part {i}.\n\n{DOC}\n    """\n\n'
        f"    def size(self) -> int:\n        return {i}\n\n"
        f"    def weight(self) -> int:\n        return {i} * 2\n"
        for i in range(n_parts)
    )
    fields = "\n".join(f"    part{i}: Part{i}" for i in range(n_parts))
    imports = ", ".join(f"Part{i}" for i in range(n_parts))
    padding = "".join(f"    step_{k} = helper({k}) + helper({k + 1})\n" for k in range(target_lines))
    _write(
        root,
        {
            "pkg/__init__.py": "",
            "pkg/parts.py": parts + "\n",
            "pkg/engine.py": (
                f"from pkg.parts import {imports}\n\n\nclass Engine:\n{fields}\n\n"
                "    def total(self) -> int:\n        return self.part0.size()\n"
            ),
            "pkg/run.py": (
                "from pkg.engine import Engine\n\n\ndef helper(x):\n    return x + 1\n\n\n"
                f"def run(engine: Engine) -> int:\n{padding}    return helper(engine.total())\n"
            ),
        },
    )


def _slice(tmp_path, anchor, max_tokens, n_parts=6, target_lines=0):
    root = tmp_path / "proj"
    _project(root, n_parts, target_lines)
    with GraphStore(":memory:") as store:
        store.sync_workspace(root)
        return slice_context(store, [anchor], max_tokens=max_tokens)


def _types(result):
    return {e["symbol"]: e["text"] for e in result["sections"]["types_and_schemas"]}


def _is_signature(text):
    return '"""' not in text and len(text.splitlines()) == 2


def test_far_types_over_share_are_cut_to_signatures_even_when_the_slice_fits(tmp_path):
    # Six far types render ~4,400 tokens in full. The whole slice fits 8,000, but they would be
    # over half of it; above the 25% share the largest far types are cut to declaration lines.
    result = _slice(tmp_path, "pkg.run:run", 8000)

    assert "omitted" not in result
    types = _types(result)
    assert set(PARTS) <= set(types)
    cut = sorted(sid for sid in PARTS if _is_signature(types[sid]))
    assert cut and len(cut) < len(PARTS)
    assert sum(len(t) for t in types.values()) // 4 <= 8000 // 4
    # The near type keeps its full form.
    assert "part0: Part0" in types["pkg.engine:Engine"]
    # Coverage says which types lost their bodies, in every format.
    assert result["coverage"]["budget"]["condensed"] == cut
    assert "Types shown as signatures only" in render_markdown_report(result)
    assert f'condensed="{" ".join(cut)}"' in render_xml_report(result)


def test_far_types_under_share_keep_full_text(tmp_path):
    # Two far types (~1,460 tokens) are under the 2,000-token share: nothing is cut.
    result = _slice(tmp_path, "pkg.run:run", 8000, n_parts=2)

    types = _types(result)
    assert all('"""' in types[sid] for sid in PARTS[:2])
    assert "condensed" not in (result.get("coverage") or {}).get("budget", {})


def test_near_types_over_share_are_not_cut(tmp_path):
    # Anchored on Engine.total, Engine's field types are depth 1: they stay full even though
    # they exceed the share, because the slice fits.
    result = _slice(tmp_path, "pkg.engine:Engine.total", 8000)

    types = _types(result)
    assert all('"""' in types[sid] for sid in PARTS)
    assert "condensed" not in (result.get("coverage") or {}).get("budget", {})


def test_share_cut_far_types_stay_signatures_when_the_slice_overflows(tmp_path):
    # A long anchor body forces budget fitting. Compact summaries must not re-expand far types
    # the share already cut to signatures.
    result = _slice(tmp_path, "pkg.run:run", 3000, target_lines=400)

    assert result["tokens"] <= 3000
    types = _types(result)
    assert all(_is_signature(types[sid]) for sid in PARTS)
    assert result["coverage"]["budget"]["condensed"] == PARTS
