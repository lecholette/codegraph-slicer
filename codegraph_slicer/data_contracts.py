"""Lightweight ORM data-model contract extraction for slices.

Covers JPA entities (Java), SQLAlchemy models (Python), EF Core entities (C#),
gorm structs (Go), and diesel/sqlx structs (Rust).
"""
from __future__ import annotations

import ast
from dataclasses import dataclass
import re

_PII_PATTERN = re.compile(
    r"(?:^|_)(email|tax_id|ssn|social_security|phone|mobile|passport|driver_license|dob|birth_date|iban|routing_number|card_number)(?:$|_)",
    re.IGNORECASE,
)

_RESTRICTION_RE = re.compile(
    r'@(?:SQLRestriction|Where)\s*\(\s*(?:clause\s*=\s*)?"((?:[^"\\]|\\.)*)"',
    re.DOTALL,
)
_COL_ANN_RE = re.compile(
    r'@(?:Column|JoinColumn)\s*\([^)]*\bname\s*=\s*"((?:[^"\\]|\\.)*)"',
    re.DOTALL,
)
_REL_ANN_RE = re.compile(r"@(OneToMany|ManyToMany|ManyToOne|OneToOne)\b")
_FIELD_DECL_RE = re.compile(
    r"(?:private|protected|public)?\s*(?:final\s+)?([A-Za-z_][\w.<>,\s\[\]?]*)\s+([A-Za-z_]\w*)\s*(?:=|;)"
)
_REL_CARDINALITY = {
    "OneToMany": "1:N",
    "ManyToMany": "M:N",
    "ManyToOne": "N:1",
    "OneToOne": "1:1",
}

_MAX_COLUMNS = 12
_MAX_SCAN_LINE = 500
_JAVA_PREAMBLE_PREFIXES = ("@", "//", "/*", "*")
_CS_PREAMBLE_PREFIXES = ("[", "//", "/*", "*")
_RS_PREAMBLE_PREFIXES = ("#", "//", "/*", "*")
_SNAKE_BOUNDARY_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")


@dataclass(frozen=True)
class _SymbolRecord:
    symbol_id: str
    kind: str
    file_path: str
    module: str
    start_line: int
    body: str

    @classmethod
    def from_row(cls, row: dict) -> "_SymbolRecord":
        return cls(
            symbol_id=str(row["symbol_id"]),
            kind=str(row["kind"]),
            file_path=str(row["file_path"]),
            module=str(row["module"]),
            start_line=int(row["start_line"]),
            body=str(row["body"]),
        )


@dataclass(frozen=True)
class DataContract:
    symbol: str
    path: str
    table: str
    filters: tuple[str, ...]
    columns: dict[str, str]
    relations: tuple[str, ...]
    pii_columns: tuple[str, ...]
    total_columns: int = 0

    def to_dict(self) -> dict:
        out = {
            "symbol": self.symbol,
            "path": self.path,
            "table": self.table,
            "filters": list(self.filters),
            "columns": dict(self.columns),
            "relations": list(self.relations),
            "pii_columns": list(self.pii_columns),
        }
        if self.total_columns > len(self.columns):
            out["total_columns"] = self.total_columns
            out["truncated"] = True
        return out


def _is_pii_name(name: str) -> bool:
    snake = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name).lower()
    return bool(_PII_PATTERN.search(snake))


def _snake_case(name: str) -> str:
    return _SNAKE_BOUNDARY_RE.sub("_", name).lower()


def _pluralize(name: str) -> str:
    snake = _snake_case(name)
    if len(snake) > 1 and snake.endswith("y") and snake[-2] not in "aeiou":
        return f"{snake[:-1]}ies"
    if snake.endswith(("s", "x", "z", "ch", "sh")):
        return f"{snake}es"
    return f"{snake}s"


def _simple_name(symbol_id: str) -> str:
    tail = symbol_id.rsplit(":", 1)[-1]
    return tail.rsplit(".", 1)[-1]


def _cap_columns(columns: dict[str, str]) -> dict[str, str]:
    return dict(list(columns.items())[:_MAX_COLUMNS])


def _build_contract(
    symbol: _SymbolRecord,
    table: str,
    columns: dict[str, str],
    relations: list[str],
    pii: list[str],
    filters: tuple[str, ...] = (),
) -> DataContract:
    return DataContract(
        symbol=symbol.symbol_id,
        path=symbol.file_path,
        table=table,
        filters=filters,
        columns=_cap_columns(columns),
        relations=tuple(dict.fromkeys(relations)),
        pii_columns=tuple(dict.fromkeys(pii)),
        total_columns=len(columns),
    )


def _preamble_before(lines: list[str], start_line: int, prefixes: tuple[str, ...]) -> list[str]:
    start = max(0, start_line - 1)
    preamble: list[str] = []
    for idx in range(start - 1, max(-1, start - 12), -1):
        stripped = lines[idx].strip()
        if not stripped or stripped.startswith(prefixes):
            preamble.append(lines[idx])
        else:
            break
    preamble.reverse()
    return preamble


def _class_preamble_lines(store, symbol: _SymbolRecord) -> list[str]:
    mod_rows = store.rows(
        "SELECT body FROM symbols WHERE symbol_id=?",
        (f"{symbol.module}:",),
    )
    if not mod_rows:
        return []
    return _preamble_before(
        mod_rows[0]["body"].splitlines(), symbol.start_line, _JAVA_PREAMBLE_PREFIXES
    )


def _file_body(store, symbol: _SymbolRecord) -> str:
    rows = store.rows(
        "SELECT body FROM symbols WHERE file_path=? AND kind='module' LIMIT 1",
        (symbol.file_path,),
    )
    return rows[0]["body"] if rows else ""


def _file_preamble_lines(store, symbol: _SymbolRecord, prefixes: tuple[str, ...]) -> list[str]:
    body = _file_body(store, symbol)
    if not body:
        return []
    return _preamble_before(body.splitlines(), symbol.start_line, prefixes)


def _format_java_relation(pending_rel: str | None, fname: str, col_name: str, ftype: str) -> str | None:
    card = _REL_CARDINALITY.get(pending_rel or "")
    if not card:
        return None
    if card in {"1:N", "M:N"}:
        return f"{card} {fname} -> {ftype}"
    return f"{card} {fname} ({col_name}) -> {ftype}"


def _record_java_field(
    line: str,
    pending_col: str | None,
    pending_rel: str | None,
    columns: dict[str, str],
    relations: list[str],
    pii: list[str],
) -> None:
    field_m = _FIELD_DECL_RE.match(line)
    if not field_m:
        return
    ftype, fname = field_m.group(1).strip(), field_m.group(2).strip()
    col_name = pending_col or fname
    if pending_col is not None:
        columns[fname] = pending_col
    if rel_str := _format_java_relation(pending_rel, fname, col_name, ftype):
        relations.append(rel_str)
    if _is_pii_name(col_name) or _is_pii_name(fname):
        pii.append(col_name)


def _scan_balanced_parens(text: str, open_idx: int) -> tuple[int, int]:
    """Return (end_idx_after_close, unclosed_depth) starting at '(' while skipping string literals."""
    depth = 1
    pos = open_idx + 1
    n = len(text)
    quote = ""
    while pos < n and depth > 0:
        ch = text[pos]
        if quote:
            if ch == "\\" and pos + 1 < n:
                pos += 2
                continue
            if ch == quote:
                quote = ""
        elif ch in ('"', "'"):
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        pos += 1
    return pos, depth


def _strip_leading_annotations(line: str) -> str:
    """Strip leading @Annotation(...) prefixes from a Java declaration line."""
    pos = 0
    n = len(line)
    while pos < n and line[pos] == "@":
        pos += 1
        while pos < n and (line[pos].isalnum() or line[pos] in "._"):
            pos += 1
        while pos < n and line[pos].isspace():
            pos += 1
        if pos < n and line[pos] == "(":
            pos, _ = _scan_balanced_parens(line, pos)
            while pos < n and line[pos].isspace():
                pos += 1
    return line[pos:].strip()


def _has_unclosed_ann_paren(line: str) -> bool:
    idx = line.find("(")
    while idx >= 0:
        end_pos, depth = _scan_balanced_parens(line, idx)
        if depth > 0:
            return True
        idx = line.find("(", end_pos)
    return False


def _scan_java_fields(
    body: str,
) -> tuple[dict[str, str], int, tuple[str, ...], tuple[str, ...]]:
    columns: dict[str, str] = {}
    relations: list[str] = []
    pii: list[str] = []
    pending_col: str | None = None
    pending_rel: str | None = None
    ann_buf = ""

    for raw_line in body.splitlines():
        line = raw_line.strip()
        if ann_buf:
            ann_buf = f"{ann_buf} {line}".strip()
            if _has_unclosed_ann_paren(ann_buf):
                continue
            line, ann_buf = ann_buf, ""
        elif line.startswith("@") and _has_unclosed_ann_paren(line):
            ann_buf = line
            continue
        if col_m := _COL_ANN_RE.search(line):
            pending_col = col_m.group(1)
        if rel_m := _REL_ANN_RE.search(line):
            pending_rel = rel_m.group(1)
        decl = _strip_leading_annotations(line)
        if not decl or decl.endswith("{"):
            continue
        _record_java_field(decl, pending_col, pending_rel, columns, relations, pii)
        pending_col = None
        pending_rel = None
    return dict(list(columns.items())[:12]), len(columns), tuple(relations), tuple(dict.fromkeys(pii))


def _extract_table_name(header_text: str, symbol: str) -> str:
    m = re.search(r"@Table\s*\(", header_text)
    if m:
        end_pos, _ = _scan_balanced_parens(header_text, m.end() - 1)
        table_args = header_text[m.end() : end_pos - 1]
        # Strip nested {...} (e.g., indexes={@Index(name="...")}) before matching name=
        top_args = re.sub(r"\{[^{}]*\}", "", table_args, flags=re.DOTALL)
        if nm := re.search(r'\bname\s*=\s*"((?:[^"\\]|\\.)*)"', top_args):
            return nm.group(1)
    return symbol.rsplit(":", 1)[-1].rsplit(".", 1)[-1]


def _extract_java_entity_contract(
    symbol: str, path: str, header_text: str, body: str
) -> DataContract | None:
    if "@Entity" not in header_text and "@Table" not in header_text:
        return None
    table = _extract_table_name(header_text, symbol)
    filters = tuple(_RESTRICTION_RE.findall(header_text))
    columns, total_columns, relations, pii = _scan_java_fields(body)
    return DataContract(
        symbol=symbol,
        path=path,
        table=table,
        filters=filters,
        columns=columns,
        relations=relations,
        pii_columns=pii,
        total_columns=total_columns,
    )


def _py_call_name(call: ast.Call) -> str:
    if isinstance(call.func, ast.Name):
        return call.func.id
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    return ""


def _py_orm_col_name(attr_name: str, value: ast.expr | None) -> str | None:
    if attr_name.startswith("__"):
        return None
    if isinstance(value, ast.Call):
        cname = _py_call_name(value)
        if cname in {"relationship", "association_proxy"}:
            return None
        if cname in {"Column", "mapped_column"}:
            if value.args and isinstance(value.args[0], ast.Constant) and isinstance(value.args[0].value, str):
                return value.args[0].value
            for kw in value.keywords:
                if kw.arg == "name" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                    return kw.value.value
    return attr_name


def _py_stmt_col_and_table(stmt: ast.stmt) -> tuple[str | None, tuple[str, str] | None]:
    attr_name: str | None = None
    value: ast.expr | None = None
    if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
        attr_name, value = stmt.targets[0].id, stmt.value
    elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
        attr_name, value = stmt.target.id, stmt.value
    if not attr_name:
        return None, None
    if attr_name == "__tablename__" and isinstance(value, ast.Constant) and isinstance(value.value, str):
        return value.value, None
    col_name = _py_orm_col_name(attr_name, value)
    return None, (attr_name, col_name) if col_name else None


def _parse_first_classdef(body: str) -> ast.ClassDef | None:
    if "__tablename__" not in body:
        return None
    try:
        mod = ast.parse(body)
    except SyntaxError:
        return None
    if not mod.body or not isinstance(mod.body[0], ast.ClassDef):
        return None
    return mod.body[0]


def _extract_python_orm_contract(symbol: str, path: str, body: str) -> DataContract | None:
    cls_node = _parse_first_classdef(body)
    if cls_node is None:
        return None
    table = ""
    columns: dict[str, str] = {}
    pii: list[str] = []
    for stmt in cls_node.body:
        tbl_val, col_pair = _py_stmt_col_and_table(stmt)
        if tbl_val:
            table = tbl_val
        elif col_pair:
            attr_name, col_name = col_pair
            columns[attr_name] = col_name
            if _is_pii_name(attr_name) or _is_pii_name(col_name):
                pii.append(col_name)
    if not table:
        return None
    return DataContract(
        symbol=symbol,
        path=path,
        table=table,
        filters=(),
        columns=dict(list(columns.items())[:12]),
        relations=(),
        pii_columns=tuple(dict.fromkeys(pii)),
        total_columns=len(columns),
    )


_CS_TYPE_DECL_RE = re.compile(r"\b(?:class|struct|interface|enum|record)\b")
_CS_COLLECTION_RE = re.compile(
    r"^(?:I?Collection|I?List|IEnumerable|HashSet|DbSet)\s*<\s*([\w.]+)\s*>$"
)
_CS_TABLE_RE = re.compile(r"\[\s*Table\s*\(([^)]*)\)")
_CS_COLUMN_ATTR_RE = re.compile(r'\[\s*Column\s*\(\s*"([^"]*)"')
_CS_FQ_ORM_ATTR_RE = re.compile(
    r"\[\s*System\.ComponentModel\.DataAnnotations(?:\.Schema)?\.(?:Column|Key)\b"
)
_CS_DBSET_RE = re.compile(r"\bDbSet\s*<\s*([\w.]+)\s*>")
_CS_CLASS_DECL_RE = re.compile(r"\b(?:class|struct|record)\s+([A-Za-z_]\w*)")
_CS_ACCESS = frozenset({"public", "internal", "protected", "private"})
_CS_MODIFIERS = frozenset(
    {"virtual", "override", "required", "new", "static", "readonly", "sealed", "abstract", "partial"}
)
_CS_SCALAR_TYPES = frozenset(
    {
        "string", "int", "long", "short", "byte", "bool", "float", "double",
        "decimal", "char", "object", "guid", "datetime", "datetimeoffset",
        "timespan", "uint", "ulong", "ushort", "sbyte", "nint", "nuint",
        "byte[]", "string?",
    }
)


def _cs_relation(
    modifiers: str, ptype: str, fname: str, known_types: set[str]
) -> str | None:
    base = ptype.strip().rstrip("?")
    if coll_m := _CS_COLLECTION_RE.match(base):
        return f"1:N {fname} -> {coll_m.group(1).rsplit('.', 1)[-1]}"
    simple = base.rsplit(".", 1)[-1]
    if base.lower() in _CS_SCALAR_TYPES or simple.lower() in _CS_SCALAR_TYPES:
        return None
    if simple in known_types or "virtual" in modifiers:
        return f"N:1 {fname} -> {simple}"
    return None


def _cs_column_name(attrs: list[str], fname: str) -> str:
    for attr in attrs:
        if m := _CS_COLUMN_ATTR_RE.match(attr):
            return m.group(1)
    return fname


def _cs_record_member(
    attrs: list[str],
    modifiers: str,
    ptype: str,
    fname: str,
    columns: dict[str, str],
    relations: list[str],
    pii: list[str],
    known_types: set[str],
) -> None:
    if any(attr.startswith("[NotMapped") for attr in attrs):
        return
    if rel := _cs_relation(modifiers, ptype, fname, known_types):
        relations.append(rel)
        return
    col = _cs_column_name(attrs, fname)
    columns[fname] = col
    if _is_pii_name(col) or _is_pii_name(fname):
        pii.append(col)


def _cs_take_attrs(line: str, pending: list[str]) -> tuple[str, str]:
    while line.startswith("["):
        end = line.find("]")
        if end < 0:
            return "", line
        pending.append(re.sub(r"\s+", " ", line[: end + 1]))
        line = line[end + 1 :].strip()
    return line, ""


def _cs_prop_parts(line: str) -> tuple[str, str, str] | None:
    brace = line.find("{")
    if brace < 0:
        return None
    parts = line[:brace].strip().split()
    if len(parts) < 3 or parts[0] not in _CS_ACCESS:
        return None
    name = parts[-1]
    if not name.isidentifier():
        return None
    idx = 1
    mods: list[str] = []
    while idx < len(parts) - 1 and parts[idx] in _CS_MODIFIERS:
        mods.append(parts[idx])
        idx += 1
    ptype = " ".join(parts[idx:-1])
    if not ptype:
        return None
    return " ".join(mods), ptype, name


def _cs_scan_members(
    body: str, known_types: set[str]
) -> tuple[dict[str, str], list[str], list[str]]:
    columns: dict[str, str] = {}
    relations: list[str] = []
    pii: list[str] = []
    pending: list[str] = []
    partial = ""
    for raw_line in body.splitlines():
        line = raw_line.strip()
        if partial:
            if "]" not in line:
                partial = f"{partial} {line}"
                continue
            close = line.find("]")
            pending.append(re.sub(r"\s+", " ", f"{partial} {line[: close + 1]}"))
            line = line[close + 1 :].strip()
            partial = ""
        line, partial = _cs_take_attrs(line, pending)
        if partial or not line:
            continue
        if _CS_TYPE_DECL_RE.search(line):
            pending = []
            continue
        prop = _cs_prop_parts(line)
        if prop is None:
            pending = []
            continue
        _cs_record_member(
            pending, prop[0], prop[1], prop[2], columns, relations, pii, known_types
        )
        pending = []
    return columns, relations, pii


def _cs_table_name(text: str, class_name: str) -> str:
    m = _CS_TABLE_RE.search(text)
    if m and (lit := re.search(r'"([^"]*)"', m.group(1))):
        return lit.group(1)
    return class_name


def _cs_known_types(file_text: str) -> set[str]:
    names = set(_CS_CLASS_DECL_RE.findall(file_text))
    names.update(t.rsplit(".", 1)[-1] for t in _CS_DBSET_RE.findall(file_text))
    return names


def _cs_has_orm_evidence(
    body: str, file_text: str, header: str, class_name: str
) -> bool:
    if _CS_TABLE_RE.search(header):
        return True
    fully_qualified = bool(_CS_FQ_ORM_ATTR_RE.search(body))
    if "[Column" not in body and "[Key" not in body and not fully_qualified:
        return False
    if "using System.ComponentModel.DataAnnotations" in file_text:
        return True
    if fully_qualified:
        return True
    if "DbContext" in file_text:
        return True
    return bool(
        re.search(r"\bDbSet\s*<\s*" + re.escape(class_name) + r"\s*>", file_text)
    )


def _csharp_contract_for_row(store, symbol: _SymbolRecord) -> DataContract | None:
    preamble = "\n".join(_file_preamble_lines(store, symbol, _CS_PREAMBLE_PREFIXES))
    header = f"{preamble}\n{symbol.body[:400]}"
    file_text = _file_body(store, symbol)
    class_name = _simple_name(symbol.symbol_id)
    if not _cs_has_orm_evidence(symbol.body, file_text, header, class_name):
        return None
    table = _cs_table_name(header, class_name)
    columns, relations, pii = _cs_scan_members(
        symbol.body, _cs_known_types(file_text)
    )
    return _build_contract(symbol, table, columns, relations, pii)


_GO_GORM_TAG_RE = re.compile(r'gorm:"([^"]*)"')
_GO_MODEL_TYPE_RE = re.compile(r"^(?:\[\])?\*?([A-Z]\w*)$")
_GO_STRUCT_DECL_RE = re.compile(r"\btype\s+([A-Za-z_]\w*)\s+struct\s*\{")
_GO_TABLE_FUNC_RE = (
    r"func\s*\(\s*(?:[A-Za-z_]\w*\s+)?\*?{name}\s*\)\s*TableName\s*\(\s*\)\s*string"
)


def _gorm_options(tag: str) -> dict[str, str] | None:
    m = _GO_GORM_TAG_RE.search(tag)
    if m is None:
        return None
    opts: dict[str, str] = {}
    for part in m.group(1).split(";"):
        key, sep, val = part.partition(":")
        if key.strip():
            opts[key.strip()] = val.strip() if sep else ""
    return opts


def _go_struct_field_lines(body: str) -> list[str]:
    if "{" not in body or "}" not in body:
        return []
    return body[body.find("{") + 1 : body.rfind("}")].splitlines()


def _go_field_parts(line: str) -> tuple[str, str, str] | None:
    line = line.strip()
    if not line or len(line) > _MAX_SCAN_LINE:
        return None
    tick = line.find("`")
    if tick >= 0:
        end = line.rfind("`")
        tag = line[tick + 1 : end] if end > tick else ""
        head = line[:tick]
    else:
        tag = ""
        head = line.split("//", 1)[0]
    parts = head.split()
    if len(parts) < 2:
        return None
    name, ftype = parts[0], parts[1]
    if not name.isidentifier():
        return None
    return name, ftype, tag


def _go_relation(
    fname: str, ftype: str, opts: dict[str, str] | None, model_types: set[str]
) -> str | None:
    m = _GO_MODEL_TYPE_RE.match(ftype)
    if m is None or m.group(1) == "Model":
        return None
    target = m.group(1)
    tagged = opts is not None and ("foreignKey" in opts or "references" in opts)
    if not tagged and target not in model_types:
        return None
    card = "1:N" if ftype.startswith("[]") else "N:1"
    return f"{card} {fname} -> {target}"


def _go_record_field(
    fname: str,
    ftype: str,
    opts: dict[str, str] | None,
    model_types: set[str],
    columns: dict[str, str],
    relations: list[str],
    pii: list[str],
) -> None:
    if opts is not None and "-" in opts:
        return
    if rel := _go_relation(fname, ftype, opts, model_types):
        relations.append(rel)
        return
    col = (opts or {}).get("column") or _snake_case(fname)
    columns[fname] = col
    if _is_pii_name(col) or _is_pii_name(fname):
        pii.append(col)


def _go_scan_struct(
    body: str, model_types: set[str]
) -> tuple[bool, dict[str, str], list[str], list[str]]:
    columns: dict[str, str] = {}
    relations: list[str] = []
    pii: list[str] = []
    has_gorm = False
    for line in _go_struct_field_lines(body):
        parts = _go_field_parts(line)
        if parts is None:
            continue
        opts = _gorm_options(parts[2])
        has_gorm = has_gorm or opts is not None
        _go_record_field(
            parts[0], parts[1], opts, model_types, columns, relations, pii
        )
    return has_gorm, columns, relations, pii


def _go_gorm_model_types(file_text: str) -> set[str]:
    names: set[str] = set()
    for m in _GO_STRUCT_DECL_RE.finditer(file_text):
        depth = 0
        idx = m.end() - 1
        while idx < len(file_text):
            ch = file_text[idx]
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    break
            idx += 1
        if _GO_GORM_TAG_RE.search(file_text[m.end() : idx]):
            names.add(m.group(1))
    return names


def _go_table_name(file_text: str, struct_name: str) -> str:
    pattern = _GO_TABLE_FUNC_RE.format(name=re.escape(struct_name))
    m = re.search(pattern, file_text)
    if m and (ret := re.search(r'return\s+"([^"]*)"', file_text[m.end() : m.end() + 120])):
        return ret.group(1)
    return _pluralize(struct_name)


def _go_contract_for_row(store, symbol: _SymbolRecord) -> DataContract | None:
    file_text = _file_body(store, symbol)
    model_types = _go_gorm_model_types(file_text)
    has_gorm, columns, relations, pii = _go_scan_struct(symbol.body, model_types)
    if not has_gorm:
        return None
    table = _go_table_name(file_text, _simple_name(symbol.symbol_id))
    return _build_contract(symbol, table, columns, relations, pii)


_RS_DIESEL_TABLE_RE = re.compile(r"diesel\s*\(\s*table_name\s*=\s*([\w:]+)")
_RS_SQLX_RE = re.compile(r"\bsqlx\s*\(")
_RS_FROM_ROW_RE = re.compile(r"derive\s*\([^)]*\bFromRow\b")
_RS_BELONGS_RE = re.compile(r"diesel\s*\(\s*belongs_to\s*\(\s*([\w:]+)\s*\)")
_RS_FIELD_PREFIX_RE = re.compile(r"^(?:pub(?:\([^)]*\))?\s+)?(?:r#)?")
_RS_FIELD_RE = re.compile(r"^([A-Za-z_]\w*)\s*:\s*(\S.*)$")
_RS_COLUMN_NAME_RE = re.compile(
    r'column_name\s*=\s*(?:"([^"]*)"|([A-Za-z_]\w*))'
)
_RS_RENAME_RE = re.compile(r'\brename\s*=\s*"([^"]*)"')


def _rust_has_marker(preamble: str) -> bool:
    return bool(
        _RS_DIESEL_TABLE_RE.search(preamble)
        or _RS_SQLX_RE.search(preamble)
        or _RS_FROM_ROW_RE.search(preamble)
    )


def _rust_table_name(preamble: str, struct_name: str) -> str:
    m = _RS_DIESEL_TABLE_RE.search(preamble)
    return m.group(1).rsplit("::", 1)[-1] if m else _pluralize(struct_name)


def _rust_column_name(attrs: list[str], fname: str) -> str:
    text = " ".join(attrs)
    if m := _RS_COLUMN_NAME_RE.search(text):
        return m.group(1) if m.group(1) is not None else m.group(2)
    if m := _RS_RENAME_RE.search(text):
        return m.group(1)
    return fname


def _rust_strip_field_prefix(line: str) -> str:
    m = _RS_FIELD_PREFIX_RE.match(line)
    end = m.end() if m else 0
    return line[end:].strip()


def _rust_field_lines(body: str):
    pending: list[str] = []
    for raw_line in body.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if len(line) > _MAX_SCAN_LINE:
            pending = []
            continue
        if line.startswith("#["):
            pending.append(line)
            continue
        stripped = _rust_strip_field_prefix(line)
        if stripped is None:
            pending = []
            continue
        if stripped.endswith(","):
            stripped = stripped[:-1].rstrip()
        field_m = _RS_FIELD_RE.match(stripped)
        if field_m is None:
            pending = []
            continue
        yield field_m.group(1), pending
        pending = []


def _rust_scan_fields(body: str) -> tuple[dict[str, str], list[str]]:
    columns: dict[str, str] = {}
    pii: list[str] = []
    for fname, attrs in _rust_field_lines(body):
        col = _rust_column_name(attrs, fname)
        columns[fname] = col
        if _is_pii_name(col) or _is_pii_name(fname):
            pii.append(col)
    return columns, pii


def _is_rust_comment(line: str) -> bool:
    stripped = line.strip()
    return stripped.startswith(("//", "/*", "*"))


def _rust_preamble_text(store, symbol: _SymbolRecord) -> str:
    lines = _file_preamble_lines(store, symbol, _RS_PREAMBLE_PREFIXES)
    return "\n".join(
        line
        for line in lines
        if len(line) <= _MAX_SCAN_LINE and not _is_rust_comment(line)
    )


def _rust_contract_for_row(store, symbol: _SymbolRecord) -> DataContract | None:
    preamble = _rust_preamble_text(store, symbol)
    if not _rust_has_marker(preamble):
        return None
    table = _rust_table_name(preamble, _simple_name(symbol.symbol_id))
    columns, pii = _rust_scan_fields(symbol.body)
    relations = [f"N:1 belongs_to -> {p}" for p in _RS_BELONGS_RE.findall(preamble)]
    return _build_contract(symbol, table, columns, relations, pii)


def _java_contract_for_row(store, symbol: _SymbolRecord) -> DataContract | None:
    preamble = "\n".join(_class_preamble_lines(store, symbol))
    return _extract_java_entity_contract(
        symbol.symbol_id,
        symbol.file_path,
        f"{preamble}\n{symbol.body[:400]}",
        symbol.body,
    )


_ROW_EXTRACTORS = {
    ".java": _java_contract_for_row,
    ".cs": _csharp_contract_for_row,
    ".go": _go_contract_for_row,
    ".rs": _rust_contract_for_row,
}


def _contract_for_row(store, symbol: _SymbolRecord) -> DataContract | None:
    if symbol.kind != "class":
        return None
    dot = symbol.file_path.rfind(".")
    suffix = symbol.file_path[dot:].lower() if dot >= 0 else ""
    if suffix == ".py":
        return _extract_python_orm_contract(symbol.symbol_id, symbol.file_path, symbol.body)
    handler = _ROW_EXTRACTORS.get(suffix)
    return handler(store, symbol) if handler else None


def extract_slice_data_contracts(store, sections: dict) -> list[dict]:
    """Extract compact ORM data contracts for symbols present in slice sections."""
    seen_sids: list[str] = []
    for sec_name in ("types_and_schemas", "target_implementations"):
        for entry in sections.get(sec_name, ()):
            sid = entry.get("symbol", "")
            if sid and sid not in seen_sids:
                seen_sids.append(sid)
    if not seen_sids:
        return []
    placeholders = ",".join("?" for _ in seen_sids)
    rows_by_id = {
        str(r["symbol_id"]): _SymbolRecord.from_row(r)
        for r in store.rows(
            f"SELECT * FROM symbols WHERE symbol_id IN ({placeholders})",
            tuple(seen_sids),
        )
    }
    contracts = [
        c.to_dict()
        for sid in seen_sids
        if sid in rows_by_id and (c := _contract_for_row(store, rows_by_id[sid])) is not None
    ]
    return contracts
