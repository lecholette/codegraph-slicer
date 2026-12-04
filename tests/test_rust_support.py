"""Rust (.rs) support: module naming, symbols, edges, slices, test paths."""

from pathlib import Path

from codegraph_slicer import GraphStore, extract_file, slice_context
from codegraph_slicer.ast_extractor import is_test_path
from codegraph_slicer.cli import _fence_lang, _file_language
from codegraph_slicer.rust_extractor import rust_module_name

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
