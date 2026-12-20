"""Rust (.rs) support: module naming, symbols, edges, slices, test paths."""

import subprocess
from pathlib import Path

from codegraph_slicer import GraphStore, extract_file, slice_context
from codegraph_slicer.ast_extractor import is_test_path
from codegraph_slicer.cli import _fence_lang, _file_language
from codegraph_slicer.rust_extractor import (
    _cargo_crate_name,
    extract_rust_file,
    rust_module_name,
)

WORKSPACE = {
    "Cargo.toml": """[workspace]
members = ["crates/core", "crates/app"]
resolver = "2"
""",
    "crates/core/Cargo.toml": """[package]
name = "core-lib"
version = "0.1.0"

[lib]
name = "core_kit"
""",
    "crates/core/src/lib.rs": """pub mod model;
pub mod store;
pub use crate::model::Widget;
""",
    "crates/core/src/model.rs": """pub trait Named {
    fn name(&self) -> u32;
}

pub trait Repository: Named {
    fn find(&self, id: u32) -> Option<Widget>;
}

pub struct Widget {
    pub size: u32,
    pub label: String,
}

pub enum Mode {
    Fast,
    Slow,
}

pub type WidgetId = u32;

impl Widget {
    pub fn new(size: u32) -> Self {
        Widget { size, label: String::new() }
    }

    fn helper(&self) -> u32 {
        self.size
    }

    pub fn describe(&self) -> u32 {
        Self::helper(self) + self.size
    }
}

pub struct Holder {
    pub widget: Widget,
}

impl Holder {
    pub fn read(&self) -> u32 {
        self.widget.size
    }
}

pub struct MemoryRepo {
    pub items: Vec<Widget>,
}

impl Repository for MemoryRepo {
    fn find(&self, id: u32) -> Option<Widget> {
        self.items.first().cloned()
    }
}
""",
    "crates/core/src/store.rs": """use crate::model::Widget;

pub fn classify(widget: &Widget) -> u32 {
    widget.size
}

pub fn build(size: u32) -> Widget {
    Widget::new(size)
}
""",
    "crates/app/Cargo.toml": """[package]
name = "app"
version = "0.1.0"

[dependencies]
core-kit = { path = "../core", package = "core-lib" }
""",
    "crates/app/src/main.rs": """mod frame;

use core_kit::store;
use core_kit::store::classify;
use core_kit::model::{Repository, Widget};

fn inspect(widget: &Widget) -> u32 {
    let local: Widget = Widget::new(2);
    store::classify(widget) + classify(&local) + widget.size
}

fn build_widget() -> Widget {
    Widget { size: 7, label: String::new() }
}

fn main() {
    let w = Widget::new(3);
    println!("{}", inspect(&w));
}
""",
    "crates/app/src/frame.rs": """use core_kit::Widget;

pub struct Frame {
    pub body: Widget,
}

impl Frame {
    pub fn area(&self) -> u32 {
        self.body.size
    }
}
""",
}


def _write_workspace(root: Path) -> None:
    for name, content in WORKSPACE.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def _edge_set(store: GraphStore, kind: str) -> set[tuple[str, str]]:
    return {
        (row["source_id"], row["target_id"])
        for row in store.rows(
            "SELECT source_id, target_id FROM edges WHERE kind=?", (kind,)
        )
    }


def test_rust_workspace_module_names(tmp_path):
    root = tmp_path / "ws"
    _write_workspace(root)
    with GraphStore(":memory:") as store:
        store.sync_workspace(root)
        modules = {
            row["path"]: row["module"]
            for row in store.rows("SELECT path, module FROM files")
        }
    assert modules == {
        "crates/app/src/frame.rs": "app.frame",
        "crates/app/src/main.rs": "app",
        "crates/core/src/lib.rs": "core_kit",
        "crates/core/src/model.rs": "core_kit.model",
        "crates/core/src/store.rs": "core_kit.store",
    }


def test_rust_module_name_mod_rs_and_crate_manifest(tmp_path):
    root = tmp_path / "crate"
    (root / "crates" / "core").mkdir(parents=True)
    (root / "crates" / "core" / "Cargo.toml").write_text(
        '[package]\nname = "core-lib"\n\n[lib]\nname = "core_kit"\n',
        encoding="utf-8",
    )
    root_s = str(root)
    assert rust_module_name("crates/core/src/lib.rs", "", root_s) == "core_kit"
    assert rust_module_name("crates/core/src/main.rs", "", root_s) == "core_kit"
    assert rust_module_name("crates/core/src/pair/mod.rs", "", root_s) == "core_kit.pair"
    assert rust_module_name("crates/core/src/raw.rs", "", root_s) == "core_kit.raw"


def test_rust_symbols_and_kinds(tmp_path):
    root = tmp_path / "ws"
    _write_workspace(root)
    with GraphStore(":memory:") as store:
        store.sync_workspace(root)
        kinds = {
            row["symbol_id"]: row["kind"]
            for row in store.rows("SELECT symbol_id, kind FROM symbols")
        }
    assert kinds["core_kit.model:Repository"] == "class"
    assert kinds["core_kit.model:Widget"] == "class"
    assert kinds["core_kit.model:Mode"] == "class"
    assert kinds["core_kit.model:WidgetId"] == "class"
    assert kinds["core_kit.model:Widget.size"] == "field"
    assert kinds["core_kit.model:Widget.new"] == "method"
    assert kinds["core_kit.model:Widget.helper"] == "method"
    assert kinds["core_kit.model:MemoryRepo.find"] == "method"
    assert kinds["core_kit.store:classify"] == "function"
    assert kinds["app:inspect"] == "function"
    assert kinds["app.frame:Frame.area"] == "method"


def test_rust_edges_cover_every_kind(tmp_path):
    root = tmp_path / "ws"
    _write_workspace(root)
    with GraphStore(":memory:") as store:
        store.sync_workspace(root)
        defines = _edge_set(store, "DEFINES")
        imports = _edge_set(store, "IMPORTS")
        calls = _edge_set(store, "CALLS")
        inherits = _edge_set(store, "INHERITS")
        uses_type = _edge_set(store, "USES_TYPE")
        reads = _edge_set(store, "READS")

    # DEFINES: methods and fields belong to their type.
    assert ("core_kit.model:Widget", "core_kit.model:Widget.new") in defines
    assert ("core_kit.model:Holder", "core_kit.model:Holder.widget") in defines

    # IMPORTS: direct use paths, module imports, and `pub use` re-exports.
    assert ("app:", "core_kit.model:Widget") in imports
    assert ("app:", "core_kit.store:") in imports
    assert ("app:", "core_kit.store:classify") in imports
    assert ("app.frame:", "core_kit.model:Widget") in imports
    assert ("core_kit:", "core_kit.model:Widget") in imports

    # CALLS: path calls, associated functions, Self::, recv.method(), struct literals.
    assert ("app:inspect", "core_kit.store:classify") in calls
    assert ("core_kit.store:build", "core_kit.model:Widget.new") in calls
    assert ("core_kit.model:Widget.describe", "core_kit.model:Widget.helper") in calls
    assert ("app:inspect", "core_kit.model:Widget") in calls  # struct literal via let
    assert ("app:build_widget", "core_kit.model:Widget") in calls

    # INHERITS: `impl Trait for Type` and trait supertraits.
    assert ("core_kit.model:MemoryRepo", "core_kit.model:Repository") in inherits
    assert ("core_kit.model:Repository", "core_kit.model:Named") in inherits

    # USES_TYPE: parameters, return types, and struct field types.
    assert ("app:inspect", "core_kit.model:Widget") in uses_type
    assert ("core_kit.model:Holder", "core_kit.model:Widget") in uses_type
    assert ("core_kit.store:classify", "core_kit.model:Widget") in uses_type

    # READS: self.f, typed params, let annotations, and chained access.
    assert ("core_kit.model:Widget.helper", "core_kit.model:Widget.size") in reads
    assert ("core_kit.store:classify", "core_kit.model:Widget.size") in reads
    assert ("app:inspect", "core_kit.model:Widget.size") in reads
    assert ("core_kit.model:Holder.read", "core_kit.model:Holder.widget") in reads
    assert ("core_kit.model:Holder.read", "core_kit.model:Widget.size") in reads


def test_rust_slices_list_implementors_and_field_readers(tmp_path):
    root = tmp_path / "ws"
    _write_workspace(root)
    with GraphStore(":memory:") as store:
        store.sync_workspace(root)
        trait_slice = slice_context(
            store, ["core_kit.model:Repository"], max_tokens=4000
        )
        struct_slice = slice_context(store, ["core_kit.model:Widget"], max_tokens=4000)

    assert "implementors" in trait_slice["sections"]
    implementors = trait_slice["sections"]["implementors"]
    assert [entry["symbol"] for entry in implementors] == ["core_kit.model:MemoryRepo"]
    assert "crates/core/src/model.rs:" in implementors[0]["text"]

    assert "field_readers" in struct_slice["sections"]
    field_readers = struct_slice["sections"]["field_readers"]
    assert [entry["symbol"] for entry in field_readers] == [
        "core_kit.model:Widget.size"
    ]
    text = field_readers[0]["text"]
    assert "core_kit.model:Widget.helper" in text
    assert "core_kit.model:Holder.read" in text
    assert "app:inspect" in text
    assert "app.frame:Frame.area" in text


def _cfg_test_workspace(root: Path) -> None:
    (root / "crates/matcher/src").mkdir(parents=True, exist_ok=True)
    (root / "crates/matcher/Cargo.toml").write_text(
        '[package]\nname = "grep-matcher"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    (root / "crates/matcher/src/lib.rs").write_text(
        """pub trait Matcher {
    fn find(&self, haystack: &[u8]) -> bool;
}

pub struct RealMatcher {
    pub n: u32,
}

impl Matcher for RealMatcher {
    fn find(&self, _haystack: &[u8]) -> bool {
        self.n > 0
    }
}

#[cfg(test)]
mod testutil;

#[cfg(test)]
mod helpers;
""",
        encoding="utf-8",
    )
    (root / "crates/matcher/src/testutil.rs").write_text(
        """use crate::Matcher;

pub struct RegexMatcher {
    pub n: u32,
}

impl Matcher for RegexMatcher {
    fn find(&self, _haystack: &[u8]) -> bool {
        self.n > 1
    }
}
""",
        encoding="utf-8",
    )
    (root / "crates/matcher/src/helpers").mkdir(parents=True, exist_ok=True)
    (root / "crates/matcher/src/helpers/mod.rs").write_text(
        """use crate::Matcher;

pub struct DirectoryMatcher;

impl Matcher for DirectoryMatcher {
    fn find(&self, _haystack: &[u8]) -> bool {
        true
    }
}
""",
        encoding="utf-8",
    )


def test_rust_cfg_test_modules_are_classified_as_test_code(tmp_path):
    root = tmp_path / "cfg_test"
    _cfg_test_workspace(root)
    with GraphStore(":memory:") as store:
        store.sync_workspace(root)
        assert store.is_test_file("crates/matcher/src/testutil.rs")
        assert store.is_test_file("crates/matcher/src/helpers/mod.rs")
        assert not store.is_test_file("crates/matcher/src/lib.rs")

        result = slice_context(store, ["grep_matcher:Matcher"], max_tokens=4000)

    implementors = {
        entry["symbol"] for entry in result["sections"].get("implementors", [])
    }
    assert implementors == {"grep_matcher:RealMatcher"}


def test_rust_inline_cfg_test_module_is_skipped():
    source = b"""pub struct Real { pub x: u32 }

#[cfg(test)]
mod tests {
    use super::*;

    struct Helper { y: u32 }

    #[test]
    fn it_works() {
        assert_eq!(Real { x: 1 }.x, 1);
    }
}

pub fn kept(a: &Real) -> u32 {
    a.x
}
"""
    analysis = extract_file("src/lib.rs", source)
    symbol_ids = {symbol.symbol_id for symbol in analysis.symbols}
    assert "tests" not in {sid.rsplit(".", 1)[-1] for sid in symbol_ids}
    assert any(sid.endswith("Real") for sid in symbol_ids)
    assert any(sid.endswith("kept") for sid in symbol_ids)
    edge_targets = {edge.target for edge in analysis.edges}
    assert not any("tests" in target or "Helper" in target for target in edge_targets)


def test_rust_test_paths_and_language_detection():
    assert is_test_path("crates/core/tests/integration.rs")
    assert is_test_path("crates/core/benches/bench.rs")
    assert not is_test_path("crates/core/src/lib.rs")
    assert _file_language("src/lib.rs") == "rust"
    assert _file_language("src/lib.ts") == "typescript"
    assert _fence_lang("src/lib.rs") == "rust"
    assert _fence_lang("src/App.tsx") == "tsx"


# -- behaviour corpus: generics, containers, inference, use trees, cross-crate --
#
# These fixtures pin the exact edges a user sees in slices: a generic bound must
# route a call to the trait, a `Vec<Widget>` field must produce a Widget read,
# and a nested use tree must produce the same import a reader would expect.

RUST_BEHAVIOUR_WORKSPACE = {
    "Cargo.toml": """[workspace]
members = ["crates/math", "crates/geom"]
resolver = "2"
""",
    "crates/math/Cargo.toml": """[package]
name = "math-kit"
version = "0.1.0"

[lib]
name = "math_kit"
""",
    "crates/math/src/lib.rs": """pub mod model;
pub mod inner;
""",
    "crates/math/src/model.rs": """pub trait Named {
    fn name(&self) -> u32;
}

pub trait Service: Named + Send {
    fn run(&self) -> u32;
    fn stop(&self) -> u32 {
        0
    }
}

pub struct Engine<T: Service, U>
where
    U: Named,
{
    pub svc: T,
    pub items: Vec<U>,
}

pub struct Widget {
    pub size: u32,
    pub label: String,
}

impl Widget {
    pub fn new(size: u32) -> Self {
        Widget { size, label: String::new() }
    }

    pub fn describe(&self) -> u32 {
        self.size
    }
}

pub struct Bag {
    pub items: Vec<Widget>,
    pub maybe: Option<Widget>,
    pub boxed: Box<Widget>,
    pub borrowed: &'static Widget,
    pub result: Result<Widget, u32>,
    pub grid: [[u32; 2]; 2],
    pub slice: [Widget],
}

impl Bag {
    pub fn indexed(&self) -> u32 {
        self.items[0].size
    }
    pub fn indexed_paren(&self) -> u32 {
        (self.items)[0].size
    }
    pub fn indexed_ref(&self) -> u32 {
        (&self.items)[0].size
    }
    pub fn boxed_size(&self) -> u32 {
        self.boxed.size
    }
    pub fn borrowed_size(&self) -> u32 {
        self.borrowed.size
    }
    pub fn parenthesized(&self) -> u32 {
        (self.boxed).size
    }
    pub fn dereferenced(&self) -> u32 {
        (*self.boxed).size
    }
    pub fn unwrapped(&self) -> u32 {
        self.boxed?.size
    }
    pub fn awaited(&self) -> u32 {
        self.boxed.await.size
    }
    pub fn literal_receiver(&self) -> u32 {
        Widget { size: 1, label: String::new() }.describe()
    }
    pub fn constructor_receiver(&self) -> u32 {
        Widget::new(2).describe()
    }
}

impl<T: Service> Engine<T, Vec<u32>> {
    pub fn tick(&self) -> u32 {
        self.svc.run() + self.svc.name()
    }
}

pub fn lifetime<'a>(value: &'a Widget) -> u32 {
    value.size
}

pub fn bounded<T>(value: T) -> u32
where
    T: Service,
{
    value.run() + value.name()
}

pub fn dynamic(value: &dyn Service) -> u32 {
    value.run()
}

pub mod helper {
    pub fn compute() -> u32 {
        1
    }
}

pub fn module_call() -> u32 {
    helper::compute()
}

pub fn crate_call() -> u32 {
    crate::helper::compute()
}

pub fn make() -> impl Service {
    Widget::new(1);
    todo!()
}

pub fn use_engine(engine: &Engine<Widget, Vec<u32>>) -> u32 {
    engine.tick()
}
""",
    "crates/math/src/inner/mod.rs": """pub struct Gadget {
    pub n: u32,
}
""",
    "crates/math/src/inner/gadget.rs": """pub struct Spare {
    pub n: u32,
}
""",
    "crates/geom/Cargo.toml": """[package]
name = "geom"
version = "0.1.0"

[dependencies]
math-kit = { path = "../math", package = "math-kit" }
""",
    "crates/geom/src/lib.rs": """use crate::shapes::{self, Widget, inner::{Gadget, self}, deep as Deep};
use crate::shapes::{self as shapes_mod};
use math_kit::model::{Widget as MathWidget, Service};
use math_kit::model::helper::compute;
use super::worker::Thing;
use crate::worker::*;

pub mod shapes;
pub mod worker;

pub fn infer() -> u32 {
    let built = Widget { size: 1, label: String::new() };
    let made = Widget::new(2);
    let cloned = &built;
    built.size + made.size + cloned.size
}

pub fn closure_capture() -> u32 {
    let w = Widget::new(5);
    let f = || w.size;
    f()
}

pub fn run_remote(svc: &MathWidget) -> u32 {
    compute() + svc.describe()
}

pub fn qualified(x: crate::shapes::Widget) -> u32 {
    x.size
}

pub fn chained(built: &Widget) -> u32 {
    built.outer.inner
}
""",
    "crates/geom/src/shapes.rs": """pub struct Widget {
    pub size: u32,
}
pub struct Gadget {
    pub n: u32,
}
pub mod deep {
    pub struct Deep;
}
""",
    "crates/geom/src/worker.rs": """pub struct Thing {
    pub n: u32,
}
""",
}


def _write_tree(root: Path, files: dict[str, str]) -> None:
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")


def _raw_edges(root: Path) -> dict[str, set[tuple[str, str]]]:
    """Edges exactly as the Rust extractor emits them, before store normalisation."""
    out: dict[str, set[tuple[str, str]]] = {}
    for path in sorted(root.rglob("*.rs")):
        rel = path.relative_to(root).as_posix()
        analysis = extract_rust_file(rel, path.read_bytes(), root=str(root))
        for edge in analysis.edges:
            out.setdefault(edge.kind, set()).add((edge.source, edge.target))
    return out


def test_rust_generic_bounds_where_clauses_and_trait_objects(tmp_path):
    root = tmp_path / "generic_ws"
    _write_tree(root, RUST_BEHAVIOUR_WORKSPACE)
    edges = _raw_edges(root)
    calls, uses, inherits = edges["CALLS"], edges["USES_TYPE"], edges["INHERITS"]

    # A where-clause bound on a function parameter routes the call to the trait.
    assert ("math_kit.model:bounded", "math_kit.model:Service.run") in calls
    assert ("math_kit.model:bounded", "math_kit.model:Service.name") in calls

    # A struct-level generic bound feeds impl-method receivers (`self.svc: T`).
    assert ("math_kit.model:Engine.tick", "math_kit.model:Service.run") in calls
    assert ("math_kit.model:Engine.tick", "math_kit.model:Service.name") in calls

    # dyn Trait and impl Trait are both recorded as the trait type.
    assert ("math_kit.model:dynamic", "math_kit.model:Service.run") in calls
    assert ("math_kit.model:dynamic", "math_kit.model:Service") in uses
    assert ("math_kit.model:make", "math_kit.model:Service") in uses

    # Trait supertraits emit INHERITS; builtin bounds (Send) are not symbols.
    assert ("math_kit.model:Service", "math_kit.model:Named") in inherits
    assert ("math_kit.model:Service", "math_kit.model:Send") not in inherits

    # Generic parameters themselves still show up in the type-use set, and an
    # `Self` return type resolves to the owning struct.
    assert ("math_kit.model:Engine", "math_kit.model:T") in uses
    assert ("math_kit.model:Engine", "math_kit.model:U") in uses
    assert ("math_kit.model:Widget.new", "math_kit.model:Widget") in uses

    # Concrete type arguments on a calling function resolve through the workspace.
    assert ("math_kit.model:use_engine", "math_kit.model:Engine") in uses
    assert ("math_kit.model:use_engine", "math_kit.model:Widget") in uses
    assert ("math_kit.model:use_engine", "math_kit.model:Engine.tick") in calls


def test_rust_element_types_through_references_containers_and_indexing(tmp_path):
    root = tmp_path / "elements_ws"
    _write_tree(root, RUST_BEHAVIOUR_WORKSPACE)
    edges = _raw_edges(root)
    reads, field_type, calls = edges["READS"], edges["FIELD_TYPE"], edges["CALLS"]

    # Smart pointers and references unwrap to the element type for field types.
    assert ("math_kit.model:Bag.boxed", "math_kit.model:Widget") in field_type
    assert ("math_kit.model:Bag.borrowed", "math_kit.model:Widget") in field_type
    assert ("math_kit.model:Bag.slice", "math_kit.model:Widget") in field_type

    # A field read through Box / & / Option-unwrap / await reaches Widget.size.
    for owner in ("boxed_size", "borrowed_size", "unwrapped", "awaited"):
        assert (
            f"math_kit.model:Bag.{owner}",
            "math_kit.model:Widget.size",
        ) in reads, owner + " should read Widget.size"

    # Indexing a Vec field resolves the element type, so `.size` is a Widget read.
    for owner in ("indexed", "indexed_paren", "indexed_ref"):
        owner_reads = {t for s, t in reads if s == f"math_kit.model:Bag.{owner}"}
        assert "math_kit.model:Bag.items" in owner_reads, owner
        assert "math_kit.model:Widget.size" in owner_reads, owner

    # Parenthesised and dereferenced receivers keep the type.
    for owner in ("parenthesized", "dereferenced"):
        assert (
            f"math_kit.model:Bag.{owner}",
            "math_kit.model:Widget.size",
        ) in reads, owner

    # Struct-literal and constructor receivers resolve to the type's method.
    assert ("math_kit.model:Bag.literal_receiver", "math_kit.model:Widget.describe") in calls
    assert ("math_kit.model:Bag.constructor_receiver", "math_kit.model:Widget.describe") in calls
    assert ("math_kit.model:Bag.constructor_receiver", "math_kit.model:Widget.new") in calls


def test_rust_local_inference_closures_and_nested_field_chains(tmp_path):
    root = tmp_path / "infer_ws"
    _write_tree(root, RUST_BEHAVIOUR_WORKSPACE)
    edges = _raw_edges(root)
    reads, calls, uses = edges["READS"], edges["CALLS"], edges["USES_TYPE"]

    # `let x = Widget { .. }` and `let y = Widget::new(..)` both type the local,
    # so `.size` resolves to Widget.size even across the crate boundary.
    assert ("geom:infer", "__fieldof__geom.shapes.Widget~size") in reads
    assert ("geom:infer", "geom.shapes.Widget") in calls
    assert ("geom:infer", "geom.shapes.Widget.new") in calls

    # Closures are scanned with the enclosing function as owner: a captured local
    # still yields a Widget read, and calling the closure is a CALLS edge.
    assert ("geom:closure_capture", "__fieldof__geom.shapes.Widget~size") in reads
    assert ("geom:closure_capture", "geom:f") in calls

    # Nested field chains keep the deferred owner so the chain is not truncated.
    assert ("geom:chained", "__fieldof__geom.shapes.Widget~outer") in reads
    assert ("geom:chained", "__fieldof__geom.shapes.Widget~outer~inner") in reads

    # A lifetime parameter is not mistaken for a type parameter; &'a Widget is a use.
    assert ("math_kit.model:lifetime", "math_kit.model:Widget") in uses
    assert ("math_kit.model:lifetime", "math_kit.model:Widget.size") in reads


def test_rust_nested_use_trees_self_super_glob_and_aliases(tmp_path):
    root = tmp_path / "use_ws"
    _write_tree(root, RUST_BEHAVIOUR_WORKSPACE)
    edges = _raw_edges(root)
    imports, aliases = edges["IMPORTS"], edges["ALIAS"]

    # Nested use lists flatten to full import targets.
    assert ("geom:", "geom.shapes.Widget") in imports
    assert ("geom:", "geom.shapes.inner.Gadget") in imports
    assert ("geom:", "geom.shapes.deep") in imports

    # aliases bind the local name to the resolved path.
    assert ("geom.Widget", "geom.shapes.Widget") in aliases
    assert ("geom.Gadget", "geom.shapes.inner.Gadget") in aliases
    assert ("geom.Deep", "geom.shapes.deep") in aliases

    # `self as name` imports the module itself, never a `..self` path.
    assert ("geom:", "geom.shapes") in imports
    assert ("geom.shapes_mod", "geom.shapes") in aliases
    assert not any(target.endswith(".self") for target in {t for _, t in imports | aliases})

    # `super::` resolves inside the current crate; a glob imports the module only.
    assert ("geom:", "geom.worker.Thing") in imports
    assert ("geom.Thing", "geom.worker.Thing") in aliases
    assert ("geom:", "geom.worker") in imports


def test_rust_cross_crate_imports_aliases_and_calls(tmp_path):
    root = tmp_path / "cross_ws"
    _write_tree(root, RUST_BEHAVIOUR_WORKSPACE)
    edges = _raw_edges(root)
    imports, aliases = edges["IMPORTS"], edges["ALIAS"]
    calls, uses = edges["CALLS"], edges["USES_TYPE"]

    # Renamed imports resolve in both type and call position.
    assert ("geom:", "math_kit.model.Widget") in imports
    assert ("geom.MathWidget", "math_kit.model.Widget") in aliases
    assert ("geom:run_remote", "math_kit.model.Widget") in uses
    assert ("geom:run_remote", "math_kit.model.Widget.describe") in calls

    # An imported free function is called through its binding, not `geom:compute`.
    assert ("geom:", "math_kit.model.helper.compute") in imports
    assert ("geom.compute", "math_kit.model.helper.compute") in aliases
    assert ("geom:run_remote", "math_kit.model.helper.compute") in calls

    # Module-relative and crate-relative calls keep their distinct owners.
    assert ("math_kit.model:module_call", "helper.compute") in calls
    assert ("math_kit.model:crate_call", "math_kit.helper.compute") in calls

    # The same edges survive a real workspace sync, where target ids are
    # normalised to symbol ids and supertrait methods resolve to their owner.
    with GraphStore(":memory:") as store:
        store.sync_workspace(root)
        stored_calls = _edge_set(store, "CALLS")
        stored_inherits = _edge_set(store, "INHERITS")
    assert ("geom:run_remote", "math_kit.model:Widget.describe") in stored_calls
    assert ("math_kit.model:Service", "math_kit.model:Named") in stored_inherits


def test_rust_module_name_fallbacks_without_manifest(tmp_path):
    root = tmp_path / "no_manifest"
    (root / "crates/widget/src").mkdir(parents=True)
    (root / "tool/src").mkdir(parents=True)
    (root / "src").mkdir()
    (root / "2fast/src").mkdir(parents=True)
    root_s = str(root)

    assert rust_module_name("crates/widget/src/lib.rs", "", root_s) == "widget"
    assert rust_module_name("tool/src/main.rs", "", root_s) == "tool"
    assert rust_module_name("2fast/src/lib.rs", "", root_s) == "_2fast"
    # `src/` at the top of the root falls back to the root directory's name.
    assert rust_module_name("src/lib.rs", "", root_s) == "no_manifest"
    # No `src` segment: the file path is appended under the root crate name.
    assert rust_module_name("plain/file.rs", "", root_s) == "no_manifest.plain.file"
    # Without a root or manifest there is no crate name at all.
    assert rust_module_name("src/lib.rs") == ""


def test_rust_cargo_manifest_name_forms(tmp_path):
    root = tmp_path / "manifest"
    pkg = root / "pkg_only"
    pkg.mkdir(parents=True)
    (pkg / "Cargo.toml").write_text('[package]\nname = "cool-lib"\n', encoding="utf-8")
    (pkg / "src").mkdir()

    empty_lib = root / "empty_lib"
    empty_lib.mkdir()
    (empty_lib / "Cargo.toml").write_text(
        '[package]\nname = "fallback_name"\n\n[lib]\nname = "  "\n', encoding="utf-8"
    )
    (empty_lib / "src").mkdir()

    broken = root / "broken"
    broken.mkdir()
    (broken / "Cargo.toml").write_text("not = [valid", encoding="utf-8")

    flat_lib = root / "flat_lib"
    flat_lib.mkdir()
    (flat_lib / "Cargo.toml").write_text(
        '[package]\nname = "flat_pkg"\nlib = "not-a-table"\n', encoding="utf-8"
    )
    (flat_lib / "src").mkdir()

    nameless = root / "nameless"
    nameless.mkdir()
    (nameless / "Cargo.toml").write_text(
        '[package]\nversion = "0.1.0"\n', encoding="utf-8"
    )

    assert rust_module_name("src/lib.rs", "", str(pkg)) == "cool_lib"
    assert rust_module_name("src/lib.rs", "", str(empty_lib)) == "fallback_name"
    # A non-table `lib` key is ignored; the package name wins.
    assert rust_module_name("src/lib.rs", "", str(flat_lib)) == "flat_pkg"
    # An unreadable manifest degrades to the path fallback (root directory name).
    assert rust_module_name("src/lib.rs", "", str(broken)) == "broken"
    # A manifest without any usable name also falls back to the root name.
    assert rust_module_name("src/lib.rs", "", str(nameless)) == "nameless"


def test_rust_symlinked_cargo_manifest_is_not_read(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "Cargo.toml").write_text(
        '[package]\nname = "leaked"\n', encoding="utf-8"
    )
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "src" / "lib.rs").write_text("pub fn f() {}\n", encoding="utf-8")
    (root / "Cargo.toml").symlink_to(outside / "Cargo.toml")

    assert _cargo_crate_name(root) is None
    with GraphStore(":memory:") as store:
        store.sync_workspace(root)
        modules = {
            row["path"]: row["module"]
            for row in store.rows("SELECT path, module FROM files")
        }
    assert modules == {"src/lib.rs": "repo"}
    assert all("leaked" not in module for module in modules.values())


def test_rust_scoped_sync_reads_crate_manifest_from_scope_ancestor(tmp_path):
    root = tmp_path / "ws"
    _write_workspace(root)
    with GraphStore(":memory:") as store:
        store.sync_workspace(root, scope=["crates/core/src/lib.rs"])
        modules = {
            row["path"]: row["module"]
            for row in store.rows("SELECT path, module FROM files")
        }
    # The crate manifest sits above the scoped file, outside the scope itself.
    assert modules == {"crates/core/src/lib.rs": "core_kit"}


def _cargo_fixture(root: Path, crate_name: str) -> None:
    (root / "src").mkdir(parents=True, exist_ok=True)
    (root / "Cargo.toml").write_text(
        f'[package]\nname = "{crate_name}"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )
    (root / "src" / "lib.rs").write_text(
        "pub mod util;\n\npub struct Widget { pub n: u32 }\n", encoding="utf-8"
    )
    (root / "src" / "util.rs").write_text(
        "pub fn helper(n: u32) -> u32 {\n    n + 1\n}\n", encoding="utf-8"
    )


def _file_modules(store) -> dict[str, str]:
    return {
        row["path"]: row["module"]
        for row in store.rows("SELECT path, module FROM files")
    }


def _symbol_ids(store) -> set[str]:
    return {row["symbol_id"] for row in store.rows("SELECT symbol_id FROM symbols")}


def test_rust_incremental_sync_reextracts_when_cargo_name_changes(tmp_path):
    root = tmp_path / "repo"
    _cargo_fixture(root, "alpha")
    with GraphStore(":memory:") as store:
        store.sync_workspace(root)
        before = _file_modules(store)
        before_symbols = _symbol_ids(store)

        (root / "Cargo.toml").write_text(
            '[package]\nname = "beta"\nversion = "0.1.0"\n', encoding="utf-8"
        )
        store.sync_workspace(root)
        incremental = _file_modules(store)
        incremental_symbols = _symbol_ids(store)

    with GraphStore(":memory:") as store:
        store.sync_workspace(root)
        clean = _file_modules(store)
        clean_symbols = _symbol_ids(store)

    assert before == {"src/lib.rs": "alpha", "src/util.rs": "alpha.util"}
    assert {"alpha:", "alpha:Widget", "alpha:Widget.n", "alpha.util:", "alpha.util:helper"} <= before_symbols
    assert incremental == {"src/lib.rs": "beta", "src/util.rs": "beta.util"}
    assert {"beta:", "beta:Widget", "beta:Widget.n", "beta.util:", "beta.util:helper"} <= incremental_symbols
    assert not any(sid.startswith("alpha") for sid in incremental_symbols)
    assert incremental == clean
    assert incremental_symbols == clean_symbols


def test_rust_revision_sync_reads_cargo_from_tree_not_worktree(tmp_path):
    root = tmp_path / "repo"
    _cargo_fixture(root, "alpha")
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)}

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
    git("add", "-A")
    git("commit", "-qm", "fixture")
    # Uncommitted worktree rename must not leak into the HEAD snapshot.
    (root / "Cargo.toml").write_text(
        '[package]\nname = "beta"\nversion = "0.1.0"\n', encoding="utf-8"
    )

    with GraphStore(":memory:") as store:
        store.sync_git_tree(root, "HEAD")
        revision = _file_modules(store)
        revision_symbols = _symbol_ids(store)

    with GraphStore(":memory:") as store:
        store.sync_workspace(root)
        workspace = _file_modules(store)

    assert revision == {"src/lib.rs": "alpha", "src/util.rs": "alpha.util"}
    assert {"alpha:", "alpha:Widget", "alpha.util:helper"} <= revision_symbols
    assert workspace == {"src/lib.rs": "beta", "src/util.rs": "beta.util"}
