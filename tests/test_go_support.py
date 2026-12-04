from pathlib import Path

from codegraph_slicer import GraphStore, slice_context
from codegraph_slicer.ast_extractor import extract_file, is_test_path
from codegraph_slicer.cli import render_markdown_report

CORE = "example.com/shop/core"
APP = "example.com/shop/app"


def _write(root: Path, files: dict[str, str]) -> None:
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def _go_fixture(root: Path) -> None:
    _write(
        root,
        {
            "go.mod": "module example.com/shop\n\ngo 1.22\n",
            "core/model.go": """package core

type Owner struct {
	Name string
}

type Item struct {
	ID    int
	Owner *Owner
}

type Repository interface {
	Find(id int) Item
	Save(item Item) error
}

type MemoryRepo struct {
	items map[int]Item
}

func (m *MemoryRepo) Find(id int) Item { return m.items[id] }

func (m *MemoryRepo) Save(item Item) error {
	m.items[item.ID] = item
	return nil
}

func (m *MemoryRepo) IDOf(id int) int {
	item := m.Find(id)
	return item.ID
}

func (m *MemoryRepo) OwnerName(id int) string {
	item := m.Find(id)
	return item.Owner.Name
}

func NewMemoryRepo() *MemoryRepo { return &MemoryRepo{items: map[int]Item{}} }

func helper() int { return 1 }

func Describe() int { return helper() }
""",
            "core/store.go": """package core

type Store interface {
	Get(key string) string
}

type Cache struct {
	entries map[string]string
}

func (c *Cache) Get(key string) string { return c.entries[key] }

type Special struct {
	Cache
	extra int
}
""",
            "app/service.go": """package app

import "example.com/shop/core"

func Run() string {
	repo := core.NewMemoryRepo()
	item := repo.Find(1)
	return repo.OwnerName(item.ID)
}

func UseItem(item core.Item) *core.Owner {
	return item.Owner
}
""",
            "core/model_test.go": """package core

import "testing"

func TestDescribe(t *testing.T) {
	if Describe() != 1 {
		t.Fatal("unexpected")
	}
}
""",
        },
    )


def _edge_set(store, kind: str) -> set[tuple[str, str]]:
    return {
        (row["source_id"], row["target_id"])
        for row in store.rows(
            "SELECT source_id, target_id FROM edges WHERE kind=?", (kind,)
        )
    }


def test_go_module_naming_and_symbols(tmp_path):
    root = tmp_path / "repo"
    _go_fixture(root)
    with GraphStore(":memory:") as store:
        store.sync_workspace(root)
        modules = {
            row["path"]: row["module"]
            for row in store.rows("SELECT path, module FROM files")
        }
        assert modules["core/model.go"] == CORE
        assert modules["core/store.go"] == CORE
        assert modules["core/model_test.go"] == CORE
        assert modules["app/service.go"] == APP

        symbols = {
            row["symbol_id"]: row["kind"]
            for row in store.rows("SELECT symbol_id, kind FROM symbols")
        }
        assert symbols[f"{CORE}:"] == "module"
        assert symbols[f"{CORE}:Item"] == "class"
        assert symbols[f"{CORE}:Repository"] == "class"
        assert symbols[f"{CORE}:Item.ID"] == "field"
        assert symbols[f"{CORE}:MemoryRepo.Find"] == "method"
        assert symbols[f"{CORE}:NewMemoryRepo"] == "function"

        assert is_test_path("core/model_test.go") is True
        assert is_test_path("core/model.go") is False


def test_go_edges_match_java_ts_conventions(tmp_path):
    root = tmp_path / "repo"
    _go_fixture(root)
    with GraphStore(":memory:") as store:
        store.sync_workspace(root)

        defines = _edge_set(store, "DEFINES")
        assert (f"{CORE}:Item", f"{CORE}:Item.ID") in defines
        assert (f"{CORE}:MemoryRepo", f"{CORE}:MemoryRepo.Find") in defines

        imports = _edge_set(store, "IMPORTS")
        assert (f"{APP}:", f"{CORE}:") in imports

        calls = _edge_set(store, "CALLS")
        assert (f"{APP}:Run", f"{CORE}:NewMemoryRepo") in calls
        assert (f"{CORE}:Describe", f"{CORE}:helper") in calls
        assert (f"{CORE}:MemoryRepo.OwnerName", f"{CORE}:MemoryRepo.Find") in calls
        assert (f"{APP}:Run", f"{CORE}:MemoryRepo.Find") in calls
        assert (f"{CORE}:NewMemoryRepo", f"{CORE}:MemoryRepo") in calls

        inherits = _edge_set(store, "INHERITS")
        assert (f"{CORE}:Special", f"{CORE}:Cache") in inherits
        assert (f"{CORE}:MemoryRepo", f"{CORE}:Repository") in inherits
        assert (f"{CORE}:Cache", f"{CORE}:Store") in inherits

        uses_type = _edge_set(store, "USES_TYPE")
        assert (f"{CORE}:MemoryRepo", f"{CORE}:Item") in uses_type
        assert (f"{CORE}:Repository.Find", f"{CORE}:Item") in uses_type
        assert (f"{APP}:UseItem", f"{CORE}:Item") in uses_type
        assert (f"{APP}:UseItem", f"{CORE}:Owner") in uses_type

        reads = _edge_set(store, "READS")
        assert (f"{CORE}:MemoryRepo.IDOf", f"{CORE}:Item.ID") in reads
        assert (f"{CORE}:MemoryRepo.OwnerName", f"{CORE}:Item.Owner") in reads
        assert (f"{CORE}:MemoryRepo.OwnerName", f"{CORE}:Owner.Name") in reads


def test_go_slices_list_implementors_and_field_readers(tmp_path):
    root = tmp_path / "repo"
    _go_fixture(root)
    with GraphStore(":memory:") as store:
        store.sync_workspace(root)

        iface = slice_context(store, [f"{CORE}:Repository"], max_tokens=4000)
        implementors = {
            item["symbol"] for item in iface["sections"].get("implementors", [])
        }
        assert implementors == {f"{CORE}:MemoryRepo"}
        iface_markdown = render_markdown_report(iface)
        assert "## implementors" in iface_markdown
        assert f"{CORE}:MemoryRepo" in iface_markdown

        struct = slice_context(store, [f"{CORE}:Item"], max_tokens=4000)
        field_readers = {
            item["symbol"] for item in struct["sections"].get("field_readers", [])
        }
        assert f"{CORE}:Item.ID" in field_readers
        struct_markdown = render_markdown_report(struct)
        assert "## field readers" in struct_markdown
        assert f"{CORE}:MemoryRepo.IDOf" in struct_markdown


def test_go_struct_slice_fits_budget_without_pulling_methods(tmp_path):
    root = tmp_path / "budget"
    fields = "\n".join(f"\tF{i} int" for i in range(40))
    readers = "\n\n".join(
        f"func read{i}(b *Big) int {{ return b.F{i} + b.F{(i + 1) % 40} }}" for i in range(40)
    )
    methods = "\n\n".join(
        f"func (b *Big) Method{i}() int {{\n\treturn b.F{i} * 2\n}}" for i in range(20)
    )
    _write(
        root,
        {
            "go.mod": "module example.com/big\n\ngo 1.22\n",
            "core/big.go": f"""package core

type Big struct {{
{fields}
}}

{methods}
""",
            "core/readers.go": f"""package core

{readers}
""",
        },
    )
    with GraphStore(":memory:") as store:
        store.sync_workspace(root)
        result = slice_context(store, ["example.com/big/core:Big"], max_tokens=2000)

    assert result["tokens"] <= 2000
    target = result["sections"]["target_implementations"]
    assert [entry["symbol"] for entry in target] == ["example.com/big/core:Big"]
    text = target[0]["text"]
    assert "type Big struct" in text
    # Methods are separate symbols in other ranges; they must not ride along in
    # the required target or the struct's required definitions.
    assert "func (b *Big) Method" not in text
    # Reader identities are the recall we care about; compacting them to ids
    # must fit the budget without dropping any reader group (this supersedes
    # the old drop-largest-first fitting order).
    assert result.get("omitted", {}).get("field_readers", 0) == 0
    reader_text = "\n".join(
        entry["text"] for entry in result["sections"].get("field_readers", [])
    )
    assert all(f"<- example.com/big/core:read{i}" in reader_text for i in range(40))


def test_go_test_file_implementors_are_excluded(tmp_path):
    root = tmp_path / "testimpl"
    _write(
        root,
        {
            "go.mod": "module example.com/t\n\ngo 1.22\n",
            "core/repo.go": """package core

type Repository interface {
	Find(id int) int
}

type ProdRepo struct{ n int }

func (r *ProdRepo) Find(id int) int { return r.n + id }
""",
            "core/repo_test.go": """package core

type testRepo struct{ n int }

func (r *testRepo) Find(id int) int { return r.n - id }
""",
        },
    )
    with GraphStore(":memory:") as store:
        store.sync_workspace(root)
        result = slice_context(
            store, ["example.com/t/core:Repository"], max_tokens=4000
        )

    implementors = {
        entry["symbol"] for entry in result["sections"].get("implementors", [])
    }
    assert implementors == {"example.com/t/core:ProdRepo"}


def test_go_extract_file_accepts_explicit_module_path():
    source = (
        b"package solo\n\n"
        b"type Thing struct { N int }\n\n"
        b"func NewThing() *Thing { return &Thing{} }\n"
    )
    analysis = extract_file(
        "solo/thing.go", source, go_module="example.com/solo"
    )
    assert analysis.module == "example.com/solo/solo"
    assert {s.symbol_id for s in analysis.symbols} >= {
        "example.com/solo/solo:Thing",
        "example.com/solo/solo:NewThing",
    }
