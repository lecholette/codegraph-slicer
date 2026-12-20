"""Data-contract extraction for C# (EF Core), Go (gorm), and Rust (diesel/sqlx)."""

import time

from codegraph_slicer import GraphStore
from codegraph_slicer.slicer import slice_context


def _write(root, rel_path: str, text: str) -> None:
    path = root / rel_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _contracts(root, anchor: str) -> list[dict]:
    with GraphStore(":memory:") as store:
        store.sync_workspace(root)
        result = slice_context(store, [anchor], max_tokens=4000)
        return result.get("data_contracts", [])


def test_csharp_ef_core_table_annotations_emit_contract(tmp_path):
    root = tmp_path / "cs"
    _write(
        root,
        "Models.cs",
        "using System.Collections.Generic;\n"
        "using System.ComponentModel.DataAnnotations;\n"
        "using System.ComponentModel.DataAnnotations.Schema;\n"
        "\n"
        "namespace Acme.Models\n"
        "{\n"
        "    [Table(\"orders\", Schema = \"billing\")]\n"
        "    public class Order\n"
        "    {\n"
        "        [Key]\n"
        "        public int Id { get; set; }\n"
        "        [Column(\"email_address\")]\n"
        "        public string Email { get; set; }\n"
        "        public string Name { get; set; }\n"
        "        public virtual Customer Customer { get; set; }\n"
        "        public ICollection<OrderItem> Items { get; set; }\n"
        "    }\n"
        "\n"
        "    public class Customer { public int Id { get; set; } }\n"
        "    public class OrderItem { public int Id { get; set; } }\n"
        "}\n",
    )
    contracts = _contracts(root, "Models.cs:Order")

    contract = next(c for c in contracts if c["table"] == "orders")
    assert contract["symbol"].endswith(":Order")
    assert contract["columns"]["Email"] == "email_address"
    assert contract["columns"]["Id"] == "Id"
    assert contract["columns"]["Name"] == "Name"
    assert "1:N Items -> OrderItem" in contract["relations"]
    assert "N:1 Customer -> Customer" in contract["relations"]
    assert "email_address" in contract["pii_columns"]


def test_csharp_plain_class_without_orm_markers_is_not_a_contract(tmp_path):
    root = tmp_path / "cs"
    _write(
        root,
        "Models.cs",
        "namespace Acme.Models\n"
        "{\n"
        "    public class Plan\n"
        "    {\n"
        "        public string Name { get; set; }\n"
        "    }\n"
        "}\n",
    )
    contracts = _contracts(root, "Models.cs:Plan")
    assert not any(c["symbol"].endswith(":Plan") for c in contracts)


def test_go_gorm_tags_and_table_name_method_emit_contract(tmp_path):
    root = tmp_path / "go"
    _write(
        root,
        "models.go",
        "package models\n\n"
        "type Order struct {\n"
        "\tgorm.Model\n"
        "\tID       uint        `gorm:\"primaryKey\"`\n"
        "\tEmail    string      `gorm:\"column:email_address;size:255\"`\n"
        "\tName     string\n"
        "\tItems    []OrderItem `gorm:\"foreignKey:OrderID\"`\n"
        "\tCustomer Customer    `gorm:\"foreignKey:CustomerID\"`\n"
        "}\n\n"
        "type OrderItem struct {\n"
        "\tID      uint\n"
        "\tOrderID uint\n"
        "}\n\n"
        "type Customer struct { ID uint }\n\n"
        "func (Order) TableName() string {\n"
        "\treturn \"dw_orders\"\n"
        "}\n",
    )
    contracts = _contracts(root, "models.go:Order")

    contract = next(c for c in contracts if c["table"] == "dw_orders")
    assert contract["columns"]["Email"] == "email_address"
    assert contract["columns"]["Name"] == "name"
    assert "1:N Items -> OrderItem" in contract["relations"]
    assert "N:1 Customer -> Customer" in contract["relations"]
    assert "email_address" in contract["pii_columns"]


def test_go_plain_struct_without_gorm_tags_is_not_a_contract(tmp_path):
    root = tmp_path / "go"
    _write(
        root,
        "plain.go",
        "package plain\n\n"
        "type Plain struct {\n"
        "\tName string\n"
        "\tAge  int\n"
        "}\n",
    )
    contracts = _contracts(root, "plain.go:Plain")
    assert not any(c["symbol"].endswith(":Plain") for c in contracts)


def test_rust_diesel_and_sqlx_models_emit_contracts(tmp_path):
    root = tmp_path / "rs"
    _write(
        root,
        "schema.rs",
        "use diesel::prelude::*;\n"
        "\n"
        "#[derive(Queryable, Identifiable)]\n"
        "#[diesel(table_name = crate::schema::orders)]\n"
        "pub struct Order {\n"
        "    pub id: i32,\n"
        "    #[diesel(column_name = \"email_address\")]\n"
        "    pub email: String,\n"
        "    pub name: String,\n"
        "}\n"
        "\n"
        "#[derive(Queryable)]\n"
        "#[diesel(belongs_to(Customer))]\n"
        "#[diesel(table_name = crate::schema::order_items)]\n"
        "pub struct OrderItem {\n"
        "    pub id: i32,\n"
        "    pub order_id: i32,\n"
        "}\n"
        "\n"
        "#[derive(FromRow)]\n"
        "pub struct Session {\n"
        "    pub id: i32,\n"
        "    #[sqlx(rename = \"api_token\")]\n"
        "    pub token: String,\n"
        "}\n",
    )
    contracts = _contracts(root, "schema.rs:Order")

    order = next(c for c in contracts if c["table"] == "orders")
    assert order["columns"]["email"] == "email_address"
    assert order["columns"]["name"] == "name"
    assert "email_address" in order["pii_columns"]

    with GraphStore(":memory:") as store:
        store.sync_workspace(root)
        item = slice_context(store, ["schema.rs:OrderItem"], max_tokens=4000)["data_contracts"][0]
        session = slice_context(store, ["schema.rs:Session"], max_tokens=4000)["data_contracts"][0]

    assert item["table"] == "order_items"
    assert "N:1 belongs_to -> Customer" in item["relations"]
    assert session["table"] == "sessions"
    assert session["columns"]["token"] == "api_token"


def test_rust_plain_struct_without_orm_markers_is_not_a_contract(tmp_path):
    root = tmp_path / "rs"
    _write(
        root,
        "plain.rs",
        "pub struct Plain {\n"
        "    pub name: String,\n"
        "}\n",
    )
    contracts = _contracts(root, "plain.rs:Plain")
    assert not any(c["symbol"].endswith(":Plain") for c in contracts)


def test_rust_diesel_unqualified_table_name(tmp_path):
    root = tmp_path / "rs"
    _write(
        root,
        "models.rs",
        "#[derive(Queryable)]\n"
        "#[diesel(table_name = users)]\n"
        "pub struct Account {\n"
        "    pub id: i32,\n"
        "}\n",
    )
    assert [c["table"] for c in _contracts(root, "models.rs:Account")] == ["users"]


def test_adversarial_long_field_lines_are_linear(tmp_path):
    root = tmp_path / "adv"
    rust_line = "a: x" + " " * 10000 + ","
    _write(
        root,
        "a.rs",
        "#[derive(FromRow)]\n"
        "pub struct Foo {\n"
        f"    {rust_line}\n"
        "    pub ok: i32,\n"
        "}\n",
    )
    go_line = "Name" + " " * 10000 + "string"
    _write(
        root,
        "a.go",
        "package m\n"
        "type User struct {\n"
        f"\t{go_line}\n"
        '\tID int `gorm:"primaryKey"`\n'
        "}\n",
    )
    start = time.perf_counter()
    rust = _contracts(root, "a.rs:Foo")
    go = _contracts(root, "a.go:User")
    elapsed = time.perf_counter() - start

    assert elapsed < 0.5
    assert rust[0]["columns"]["ok"] == "ok"
    assert go[0]["columns"]["ID"] == "id"


def test_rust_comments_ignored_and_unquoted_column_name(tmp_path):
    root = tmp_path / "rs"
    _write(
        root,
        "models.rs",
        "//! derive(FromRow) crate docs\n"
        "// derive(FromRow) docs\n"
        "#[derive(Debug)]\n"
        "/* derive(FromRow) block */\n"
        "/// FromRow helper\n"
        "pub struct Plain {\n"
        "    pub a: i32,\n"
        "}\n"
        "\n"
        "#[derive(Queryable)]\n"
        "/* model */\n"
        "#[diesel(table_name = users)]\n"
        "pub struct User {\n"
        "    #[diesel(column_name = email_addr)]\n"
        "    pub email: String,\n"
        "}\n",
    )
    assert not any(c["symbol"].endswith(":Plain") for c in _contracts(root, "models.rs:Plain"))
    user = next(c for c in _contracts(root, "models.rs:User") if c["table"] == "users")
    assert user["columns"]["email"] == "email_addr"


def test_default_table_pluralization_rules(tmp_path):
    root = tmp_path / "pl"
    _write(
        root,
        "m.go",
        "package m\n"
        "type Category struct {\n"
        '\tID uint `gorm:"primaryKey"`\n'
        "}\n",
    )
    _write(
        root,
        "box.go",
        "package m\n"
        "type Box struct {\n"
        '\tID uint `gorm:"primaryKey"`\n'
        "}\n",
    )
    _write(
        root,
        "row.rs",
        "#[derive(FromRow)]\n"
        "pub struct Category {\n"
        "    pub id: i32,\n"
        "}\n",
    )
    assert [c["table"] for c in _contracts(root, "m.go:Category")] == ["categories"]
    assert [c["table"] for c in _contracts(root, "box.go:Box")] == ["boxes"]
    assert [c["table"] for c in _contracts(root, "row.rs:Category")] == ["categories"]


def test_go_trailing_comment_and_non_model_capitalized_type(tmp_path):
    root = tmp_path / "go"
    _write(
        root,
        "m.go",
        "package m\n"
        "type Status string\n"
        "type Category struct {\n"
        '\tID uint `gorm:"primaryKey"`\n'
        "\tStatus Status\n"
        '\tName string `gorm:"column:n"` // trailing comment\n'
        "}\n",
    )
    contract = _contracts(root, "m.go:Category")[0]
    assert contract["columns"]["Name"] == "n"
    assert contract["columns"]["Status"] == "status"
    assert contract["relations"] == []


def test_csharp_column_key_without_orm_evidence_is_not_a_contract(tmp_path):
    root = tmp_path / "cs"
    _write(
        root,
        "unrelated.cs",
        "using My.Unrelated;\n"
        "namespace X {\n"
        "    public class Foo {\n"
        "        [Key]\n"
        "        public int Id { get; set; }\n"
        "        public string N { get; set; }\n"
        "    }\n"
        "}\n",
    )
    assert not any(c["symbol"].endswith(":Foo") for c in _contracts(root, "unrelated.cs:Foo"))


def test_csharp_multiline_column_attribute(tmp_path):
    root = tmp_path / "cs"
    _write(
        root,
        "m.cs",
        "using System.ComponentModel.DataAnnotations.Schema;\n"
        "namespace X {\n"
        "    public class P {\n"
        "        [Column(\n"
        '            "nm")]\n'
        "        public string Name { get; set; }\n"
        "    }\n"
        "}\n",
    )
    contract = next(
        c for c in _contracts(root, "m.cs:P") if c["symbol"].endswith(":P")
    )
    assert contract["columns"]["Name"] == "nm"


def test_csharp_non_virtual_reference_type_is_relation(tmp_path):
    root = tmp_path / "cs"
    _write(
        root,
        "m.cs",
        "using System.ComponentModel.DataAnnotations;\n"
        "namespace X {\n"
        "    public class Order {\n"
        "        [Key]\n"
        "        public int Id { get; set; }\n"
        "        public Customer Customer { get; set; }\n"
        "        public External External { get; set; }\n"
        "    }\n"
        "    public class Customer { public int Id { get; set; } }\n"
        "    public class Db { public DbSet<External> Externals { get; set; } }\n"
        "}\n",
    )
    contract = next(
        c for c in _contracts(root, "m.cs:Order") if c["symbol"].endswith(":Order")
    )
    assert "N:1 Customer -> Customer" in contract["relations"]
    assert "N:1 External -> External" in contract["relations"]
    assert "Customer" not in contract["columns"]
    assert "External" not in contract["columns"]
