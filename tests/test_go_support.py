import subprocess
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


def test_go_var_declarations_bind_types_for_calls_and_reads(tmp_path):
    root = tmp_path / "vars"
    _write(
        root,
        {
            "go.mod": "module example.com/shop\n\ngo 1.22\n",
            "core/vars.go": """package core

type Item struct {
	ID   int
	Name string
}

type Grouped struct {
	Flag int
}

func Pair() (Item, error) { return Item{}, nil }

func Make() Item { return Item{} }

func makeStruct() struct{ N int } { return struct{ N int }{} }

func helper() int { return 1 }

func f() int { return 2 }

func UseVars(items []Item) int {
	var a Item
	var b, c = Pair()
	var (
		d Grouped
		e = Make()
	)
	var f = helper
	var g = f()
	var h = len(items)
	var x = makeStruct()
	_ = c
	_ = h
	_ = d.Flag
	_ = x.N
	return a.ID + b.ID + e.ID + g
}

func PairUse() int {
	first, err := Pair()
	_ = err
	return first.ID
}

func RangeItems(items []Item) int {
	total := 0
	for _, item := range items {
		total += item.ID
	}
	for _, raw := range make([]int, 0) {
		total += raw
	}
	return total
}
""",
        },
    )
    with GraphStore(":memory:") as store:
        store.sync_workspace(root)
        calls = _edge_set(store, "CALLS")
        reads = _edge_set(store, "READS")
        uses_type = _edge_set(store, "USES_TYPE")

    # Only variables whose type the extractor resolved produce field reads;
    # each name below comes from a different declaration/value form.
    assert (f"{CORE}:UseVars", f"{CORE}:Item.ID") in reads
    # d lives in a grouped var (...); its declared type must still bind.
    assert (f"{CORE}:UseVars", f"{CORE}:Grouped.Flag") in reads
    assert (f"{CORE}:RangeItems", f"{CORE}:Item.ID") in reads
    # Pair has a multi-value result list; the first value is an Item.
    assert (f"{CORE}:PairUse", f"{CORE}:Item.ID") in reads

    assert (f"{CORE}:UseVars", f"{CORE}:Pair") in calls
    assert (f"{CORE}:UseVars", f"{CORE}:Make") in calls
    assert (f"{CORE}:UseVars", f"{CORE}:makeStruct") in calls
    assert (f"{CORE}:UseVars", f"{CORE}:f") in calls

    assert (f"{CORE}:UseVars", f"{CORE}:Item") in uses_type
    assert (f"{CORE}:RangeItems", f"{CORE}:Item") in uses_type


def test_go_channels_and_type_specs_emit_symbols(tmp_path):
    root = tmp_path / "types"
    _write(
        root,
        {
            "go.mod": "module example.com/shop\n\ngo 1.22\n",
            "core/types.go": """package core

type Payload struct{ N int }

type C chan Payload
type R <-chan Payload
type S chan<- Payload
type Alias = Payload
type Box[T any] struct{ V T }

func Consume(ch chan Payload, r <-chan Payload, s chan<- Payload) {
	_ = ch
	_ = r
	_ = s
}
""",
        },
    )
    with GraphStore(":memory:") as store:
        store.sync_workspace(root)
        symbols = {
            row["symbol_id"]: row
            for row in store.rows(
                "SELECT symbol_id, kind, signature FROM symbols"
            )
        }
        uses_type = _edge_set(store, "USES_TYPE")

    for name in ("C", "R", "S", "Alias", "Box"):
        assert symbols[f"{CORE}:{name}"]["kind"] == "class"
    assert "chan Payload" in symbols[f"{CORE}:C"]["signature"]
    assert "<-chan Payload" in symbols[f"{CORE}:R"]["signature"]
    assert "chan<- Payload" in symbols[f"{CORE}:S"]["signature"]
    assert symbols[f"{CORE}:Alias"]["signature"] == "Alias = Payload"
    assert symbols[f"{CORE}:Box"]["signature"] == "type Box struct"

    assert (f"{CORE}:Consume", f"{CORE}:Payload") in uses_type


def test_go_interface_members_and_embedded_interfaces(tmp_path):
    root = tmp_path / "ifaces"
    _write(
        root,
        {
            "go.mod": "module example.com/shop\n\ngo 1.22\n",
            "core/ifaces.go": """package core

type Item struct{ ID int }

type Reader interface {
	Read() Item
}

type Writer interface {
	Write(item Item) error
}

type ReadWriter interface {
	Reader
	Writer
	Grab(x int) (Item, error)
	Noop()
}
""",
        },
    )
    with GraphStore(":memory:") as store:
        store.sync_workspace(root)
        symbols = {
            row["symbol_id"]: row["kind"]
            for row in store.rows("SELECT symbol_id, kind FROM symbols")
        }
        inherits = _edge_set(store, "INHERITS")
        uses_type = _edge_set(store, "USES_TYPE")

    assert (f"{CORE}:ReadWriter", f"{CORE}:Reader") in inherits
    assert (f"{CORE}:ReadWriter", f"{CORE}:Writer") in inherits

    assert symbols[f"{CORE}:Reader.Read"] == "method"
    assert symbols[f"{CORE}:Writer.Write"] == "method"
    assert symbols[f"{CORE}:ReadWriter.Grab"] == "method"
    assert symbols[f"{CORE}:ReadWriter.Noop"] == "method"

    assert (f"{CORE}:Reader.Read", f"{CORE}:Item") in uses_type
    assert (f"{CORE}:Writer.Write", f"{CORE}:Item") in uses_type
    assert (f"{CORE}:ReadWriter.Grab", f"{CORE}:Item") in uses_type


def test_go_imports_accept_raw_string_paths(tmp_path):
    root = tmp_path / "rawimport"
    _write(
        root,
        {
            "go.mod": "module example.com/shop\n\ngo 1.22\n",
            "core/helper.go": """package core

func Helper() int { return 1 }
""",
            "app/run.go": """package app

import ""
import `example.com/shop/core`

func Run() int { return core.Helper() }
""",
        },
    )
    with GraphStore(":memory:") as store:
        store.sync_workspace(root)
        imports = _edge_set(store, "IMPORTS")
        calls = _edge_set(store, "CALLS")

    assert (f"{APP}:", f"{CORE}:") in imports
    assert (f"{APP}:Run", f"{CORE}:Helper") in calls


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


def _git_fixture(root: Path, home: Path):
    env = {"PATH": "/usr/bin:/bin", "HOME": str(home)}

    def git(*arguments):
        subprocess.run(
            ["git", "-C", str(root), *arguments],
            env=env,
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

    git("init", "-q")
    git("config", "user.email", "test@example.invalid")
    git("config", "user.name", "Fixture")
    return git


def test_go_revision_sync_reads_root_go_mod_from_tree(tmp_path):
    root = tmp_path / "repo"
    _write(
        root,
        {
            "go.mod": "module example.com/m\n\ngo 1.22\n",
            "pkg/a.go": """package pkg

import "example.com/m/pkg/sub"

func Run() {
	sub.B()
}
""",
            "pkg/sub/b.go": """package sub

func B() {}
""",
        },
    )
    git = _git_fixture(root, tmp_path)
    git("add", "-A")
    git("commit", "-qm", "fixture")

    with GraphStore(":memory:") as store:
        store.sync_git_tree(root, "HEAD")
        modules = {
            row["path"]: row["module"]
            for row in store.rows("SELECT path, module FROM files")
        }
        calls = _edge_set(store, "CALLS")

    assert modules == {
        "pkg/a.go": "example.com/m/pkg",
        "pkg/sub/b.go": "example.com/m/pkg/sub",
    }
    assert calls == {("example.com/m/pkg:Run", "example.com/m/pkg/sub:B")}


def test_go_without_manifest_uses_directory_path_not_parent_name(tmp_path):
    root = tmp_path / "nogo"
    _write(
        root,
        {
            "x/util/u.go": "package util\n\nfunc Do() int { return 1 }\n",
            "y/util/u.go": "package util\n\nfunc Do() int { return 2 }\n",
            "z.go": "package root\n\nfunc Do() int { return 3 }\n",
        },
    )
    with GraphStore(":memory:") as store:
        store.sync_workspace(root)
        modules = {
            row["path"]: row["module"]
            for row in store.rows("SELECT path, module FROM files")
        }
        symbols = {
            row["symbol_id"] for row in store.rows("SELECT symbol_id FROM symbols")
        }
        # An incremental sync derives the same module ids from the path.
        (root / "x" / "util" / "u.go").write_text(
            "package util\n\nfunc Do() int { return 4 }\n", encoding="utf-8"
        )
        store.sync_workspace(root)
        modules_after = {
            row["path"]: row["module"]
            for row in store.rows("SELECT path, module FROM files")
        }

    assert modules["x/util/u.go"] == "x/util"
    assert modules["y/util/u.go"] == "y/util"
    # Root-level files keep the bare stem.
    assert modules["z.go"] == "z"
    assert "x/util:Do" in symbols
    assert "y/util:Do" in symbols
    assert modules_after == modules


def test_go_class_type_seeds_ignore_methods_from_other_files(tmp_path):
    root = tmp_path / "seeds"
    _write(
        root,
        {
            "go.mod": "module example.com/m\n\ngo 1.22\n",
            "p/a.go": """package p

type T struct {
	ID    int
	Name  string
	Extra int
}
""",
            "p/b.go": """package p

func (t T) Use(f Far) int {
	return f.N
}
""",
            "p/c.go": """package p

type Far struct{ N int }
""",
        },
    )
    with GraphStore(":memory:") as store:
        store.sync_workspace(root)
        result = slice_context(store, ["example.com/m/p:T"], max_tokens=4000)

    seeded = {
        entry["symbol"] for entry in result["sections"].get("types_and_schemas", [])
    }
    assert "example.com/m/p:Far" not in seeded


def test_go_nested_go_mod_without_root_module(tmp_path):
    root = tmp_path / "nested"
    _write(
        root,
        {
            "svc/go.mod": "module example.com/svc\n\ngo 1.22\n",
            "svc/util/u.go": """package util

func Help() int { return 1 }
""",
            "svc/api/h.go": """package api

import "example.com/svc/util"

func H() int { return util.Help() }
""",
        },
    )
    with GraphStore(":memory:") as store:
        store.sync_workspace(root)
        modules = {
            row["path"]: row["module"]
            for row in store.rows("SELECT path, module FROM files")
        }
        imports = _edge_set(store, "IMPORTS")
        calls = _edge_set(store, "CALLS")

    assert modules["svc/util/u.go"] == "example.com/svc/util"
    assert modules["svc/api/h.go"] == "example.com/svc/api"
    assert ("example.com/svc/api:", "example.com/svc/util:") in imports
    assert ("example.com/svc/api:H", "example.com/svc/util:Help") in calls


def test_go_nested_go_mod_under_python_src_layout(tmp_path):
    root = tmp_path / "mixed"
    _write(
        root,
        {
            "src/pkg/__init__.py": "",
            "src/svc/go.mod": "module ex.com/svc\n\ngo 1.22\n",
            "src/svc/a.go": "package svc\n\nfunc A() int { return 1 }\n",
        },
    )
    with GraphStore(":memory:") as store:
        store.sync_workspace(root)
        modules = {
            row["path"]: row["module"]
            for row in store.rows("SELECT path, module FROM files")
        }

    assert modules["src/svc/a.go"] == "ex.com/svc"


def test_go_nested_module_under_root_module(tmp_path):
    root = tmp_path / "rooted"
    _write(
        root,
        {
            "go.mod": "module example.com/root\n\ngo 1.22\n",
            "tools/go.mod": "module example.com/tools\n\ngo 1.22\n",
            "tools/x/x.go": "package x\n\nfunc X() int { return 1 }\n",
            "app/a.go": "package app\n\nfunc A() int { return 2 }\n",
        },
    )
    with GraphStore(":memory:") as store:
        store.sync_workspace(root)
        modules = {
            row["path"]: row["module"]
            for row in store.rows("SELECT path, module FROM files")
        }

    assert modules["tools/x/x.go"] == "example.com/tools/x"
    assert modules["app/a.go"] == "example.com/root/app"


def test_go_nested_module_cross_module_edges_in_both_directions(tmp_path):
    root = tmp_path / "bidirectional"
    _write(
        root,
        {
            "go.mod": "module example.com/root\n\ngo 1.22\n",
            "core/core.go": "package core\n\nfunc Run() int { return 1 }\n",
            "tools/go.mod": "module example.com/tools\n\ngo 1.22\n",
            "tools/cli/cli.go": """package cli

import "example.com/root/core"

func Main() int { return core.Run() }
""",
            "app/app.go": """package app

import "example.com/tools/cli"

func Start() int { return cli.Main() }
""",
        },
    )
    with GraphStore(":memory:") as store:
        store.sync_workspace(root)
        imports = _edge_set(store, "IMPORTS")
        calls = _edge_set(store, "CALLS")

    assert ("example.com/tools/cli:", "example.com/root/core:") in imports
    assert ("example.com/root/app:", "example.com/tools/cli:") in imports
    assert (
        "example.com/tools/cli:Main",
        "example.com/root/core:Run",
    ) in calls
    assert (
        "example.com/root/app:Start",
        "example.com/tools/cli:Main",
    ) in calls


def test_go_revision_sync_reads_nested_go_mod_from_tree(tmp_path):
    root = tmp_path / "repo"
    _write(
        root,
        {
            "svc/go.mod": "module example.com/svc\n\ngo 1.22\n",
            "svc/api/h.go": "package api\n\nfunc H() int { return 1 }\n",
        },
    )
    git = _git_fixture(root, tmp_path)
    git("add", "-A")
    git("commit", "-qm", "fixture")
    (root / "svc" / "go.mod").write_text(
        "module example.com/worktree\n\ngo 1.22\n", encoding="utf-8"
    )

    with GraphStore(":memory:") as store:
        store.sync_git_tree(root, "HEAD")
        modules = {
            row["path"]: row["module"]
            for row in store.rows("SELECT path, module FROM files")
        }

    assert modules["svc/api/h.go"] == "example.com/svc/api"


def test_go_nested_module_edit_invalidates_cached_ids(tmp_path):
    root = tmp_path / "rename"
    _write(
        root,
        {
            "svc/go.mod": "module example.com/svc\n\ngo 1.22\n",
            "svc/api/h.go": "package api\n\nfunc H() int { return 1 }\n",
        },
    )
    with GraphStore(":memory:") as store:
        store.sync_workspace(root)
        before = {
            row["path"]: row["module"]
            for row in store.rows("SELECT path, module FROM files")
        }
        (root / "svc" / "go.mod").write_text(
            "module example.com/renamed\n\ngo 1.22\n", encoding="utf-8"
        )
        store.sync_workspace(root)
        after = {
            row["path"]: row["module"]
            for row in store.rows("SELECT path, module FROM files")
        }

    assert before["svc/api/h.go"] == "example.com/svc/api"
    assert after["svc/api/h.go"] == "example.com/renamed/api"
