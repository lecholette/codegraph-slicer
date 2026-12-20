from codegraph_slicer import GraphStore, slice_context
from codegraph_slicer.cli import render_markdown_report, render_xml_report

STORE = "pkg.store:Store"
DB_FIELD = "pkg.store:Store.db"


def _write(root, files):
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def _store_project(root, n_readers):
    """A GraphStore-shaped class: one hot field read across a module, a few heavy callers."""
    params = ", ".join(f"option_{k}: int = {k}" for k in range(24))
    readers = "\n\n".join(
        f"def reader_{i}(store: Store, query_text: str, limit: int = 10, "
        f"offset: int = 0, verbose: bool = False):\n"
        f"    return store.db.execute(query_text)"
        for i in range(n_readers)
    )
    callers = "\n\n".join(
        f"def open_app_{i}(path, {params}):\n"
        f"    store = Store(path)\n"
        f"    store.connect()\n"
        f"    return store"
        for i in range(8)
    )
    _write(
        root,
        {
            "pkg/__init__.py": "",
            "pkg/store.py": """def _connect(path):
    return open(path)


def _schema(conn):
    return conn


class Store:
    def __init__(self, path):
        self.path = path
        self.db = None

    def connect(self):
        conn = _connect(self.path)
        self.db = _schema(conn)
        return self.db
""",
            "pkg/readers.py": f"from pkg.store import Store\n\n\n{readers}\n",
            "pkg/app.py": f"from pkg.store import Store\n\n\n{callers}\n",
        },
    )


def _slice(tmp_path, n_readers, max_tokens):
    root = tmp_path / "proj"
    _store_project(root, n_readers)
    with GraphStore(":memory:") as store:
        store.sync_workspace(root)
        return slice_context(store, [STORE], max_tokens=max_tokens)


def _reader_ids(result):
    return {
        line.strip()[3:].split(" (", 1)[0]
        for entry in result["sections"]["field_readers"]
        for line in entry["text"].splitlines()
        if line.strip().startswith("<- ")
    }


def test_large_field_readers_do_not_crowd_out_callers_and_callees(tmp_path):
    # ~170 reads of Store.db render ~6.6K tokens in full: alone they fit the 8,000 budget as
    # required content, so before the share cap every caller and callee was omitted.
    result = _slice(tmp_path, n_readers=170, max_tokens=8000)

    assert result["tokens"] <= 8000
    assert result.get("omitted", {}).get("upstream_callers", 0) == 0
    assert result.get("omitted", {}).get("downstream_dependencies", 0) == 0
    assert {e["symbol"] for e in result["sections"]["upstream_callers"]} == {
        f"pkg.app:open_app_{i}" for i in range(8)
    }
    assert {e["symbol"] for e in result["sections"]["downstream_dependencies"]} == {
        "pkg.store:_connect",
        "pkg.store:_schema",
    }
    # Every reader identity survives; only locations and signatures are cut.
    assert {f"pkg.readers:reader_{i}" for i in range(170)} <= _reader_ids(result)
    db_entry = next(
        e for e in result["sections"]["field_readers"] if e["symbol"] == DB_FIELD
    )
    assert "pkg/readers.py:" not in db_entry["text"]
    # The section fits its share of the budget.
    reader_chars = sum(len(e["text"]) for e in result["sections"]["field_readers"])
    assert reader_chars // 4 <= 8000 // 4
    # The coverage block tells the model which reader lists are lossy, in every format.
    assert result["coverage"]["budget"]["compacted"] == [DB_FIELD]
    assert "Field readers shortened to reader ids" in render_markdown_report(result)
    assert f'compacted="{DB_FIELD}"' in render_xml_report(result)


def test_field_readers_under_share_keep_full_text(tmp_path):
    # 10 readers (~390 tokens) under a 1,800 budget (share 450): the slice does not fit whole,
    # so budget fitting runs, but the reader section is under its share and stays verbose.
    result = _slice(tmp_path, n_readers=10, max_tokens=1800)

    assert result["tokens"] <= 1800
    assert result.get("omitted", {}).get("upstream_callers", 0) > 0
    db_entry = next(
        e for e in result["sections"]["field_readers"] if e["symbol"] == DB_FIELD
    )
    assert "pkg/readers.py:" in db_entry["text"]
    assert " :: def reader_0(" in db_entry["text"]
    assert "compacted" not in (result.get("coverage") or {}).get("budget", {})


def test_field_readers_full_when_whole_slice_fits(tmp_path):
    # 150 readers (~5.8K tokens) are over the share, but the whole slice fits: nothing is cut.
    result = _slice(tmp_path, n_readers=150, max_tokens=8000)

    assert "omitted" not in result
    db_entry = next(
        e for e in result["sections"]["field_readers"] if e["symbol"] == DB_FIELD
    )
    assert "pkg/readers.py:" in db_entry["text"]
    assert "budget" not in (result.get("coverage") or {})
