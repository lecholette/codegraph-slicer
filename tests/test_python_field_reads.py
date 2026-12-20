from codegraph_slicer import GraphStore, slice_context


def _write(root, files):
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def test_python_attribute_reads_indexed_and_sliced(tmp_path):
    root = tmp_path / "py_reads"
    _write(
        root,
        {
            "pkg/counter.py": """class Counter:
    total: int = 0

    def read_self(self):
        return self.total

    def read_other(self):
        other = Counter()
        return other.total

    def reset(self, value):
        self.total = value
""",
        },
    )
    field_sid = "pkg.counter:Counter.total"
    readers = {
        ("pkg.counter:Counter.read_self", field_sid),
        ("pkg.counter:Counter.read_other", field_sid),
    }
    with GraphStore(":memory:") as store:
        store.sync_workspace(root)
        field_kinds = {
            row["symbol_id"]: row["kind"]
            for row in store.rows("SELECT symbol_id, kind FROM symbols WHERE kind='field'")
        }
        read_edges = {
            (row["source_id"], row["target_id"])
            for row in store.rows("SELECT source_id, target_id FROM edges WHERE kind='READS'")
        }
        field_slice = slice_context(store, [field_sid], max_tokens=4000)
        class_slice = slice_context(store, ["pkg.counter:Counter"], max_tokens=4000)

    assert field_kinds == {field_sid: "field"}
    assert read_edges == readers
    field_entry = field_slice["sections"]["field_readers"][0]
    assert field_entry["symbol"] == field_sid
    assert "Counter.read_self (pkg/counter.py:5)" in field_entry["text"]
    assert "Counter.read_other (pkg/counter.py:9)" in field_entry["text"]
    assert "Counter.reset" not in field_entry["text"]
    assert class_slice["sections"]["field_readers"] == [field_entry]


def test_python_self_assigned_field_from_any_method(tmp_path):
    root = tmp_path / "py_self_fields"
    _write(
        root,
        {
            "svc.py": """class Service:
    def start(self):
        self.state = 1
        return self.state
""",
        },
    )
    field_sid = "svc:Service.state"
    with GraphStore(":memory:") as store:
        store.sync_workspace(root)
        field_rows = [
            row["symbol_id"]
            for row in store.rows("SELECT symbol_id FROM symbols WHERE kind='field'")
        ]
        read_sources = [
            row["source_id"]
            for row in store.rows(
                "SELECT source_id FROM edges WHERE kind='READS' AND target_id=?", (field_sid,)
            )
        ]

    assert field_rows == [field_sid]
    assert read_sources == ["svc:Service.start"]
