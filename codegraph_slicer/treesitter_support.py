"""Shared Tree-sitter parsing and AST utilities for Java and TypeScript."""

import os
import threading
import re
from pathlib import Path
import pwd


def _fallback_ts_cache_parent() -> str | None:
    try:
        pw_home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    except (KeyError, OSError):
        return None
    for rel in ("Library/Caches", ".cache"):
        cand = pw_home / rel
        if (cand / "tree-sitter-language-pack").is_dir():
            return str(cand)
    return None


def _bundled_wheel_parser(grammar: str):
    try:
        from tree_sitter import Language, Parser

        if grammar == "java":
            import tree_sitter_java

            return Parser(Language(tree_sitter_java.language()))
        if grammar == "typescript":
            import tree_sitter_typescript

            return Parser(Language(tree_sitter_typescript.language_typescript()))
        if grammar == "tsx":
            import tree_sitter_typescript

            return Parser(Language(tree_sitter_typescript.language_tsx()))
        if grammar == "javascript":
            import tree_sitter_javascript

            return Parser(Language(tree_sitter_javascript.language()))
        if grammar == "go":
            import tree_sitter_go

            return Parser(Language(tree_sitter_go.language()))
        if grammar == "rust":
            import tree_sitter_rust

            return Parser(Language(tree_sitter_rust.language()))
        if grammar in {"c_sharp", "csharp"}:
            import tree_sitter_c_sharp

            return Parser(Language(tree_sitter_c_sharp.language()))
    except (ImportError, OSError, TypeError, ValueError, AttributeError, RuntimeError):
        return None
    return None


_thread_parsers = threading.local()


def parser_for(grammar: str):
    """Return this thread's parser for `grammar`.

    A tree-sitter Parser is not thread-safe: two threads parsing with one
    instance raise "the parser is already in use". Servers that parse on
    several threads need one parser per thread.
    """
    cache = getattr(_thread_parsers, "by_grammar", None)
    if cache is None:
        cache = _thread_parsers.by_grammar = {}
    parser = cache.get(grammar)
    if parser is None:
        parser = cache[grammar] = _new_parser(grammar)
    return parser


def _new_parser(grammar: str):
    bundled = _bundled_wheel_parser(grammar)
    if bundled is not None:
        return bundled
    try:
        from tree_sitter_language_pack import PackConfig, configure, get_parser
    except ImportError as exc:
        from .ast_extractor import CodeGraphError

        raise CodeGraphError(
            f"tree-sitter-language-pack is required to parse {grammar} files"
        ) from exc
    try:
        return get_parser(grammar)
    except Exception:
        fallback_dir = _fallback_ts_cache_parent()
        if fallback_dir is not None:
            configure(PackConfig(cache_dir=fallback_dir))
            return get_parser(grammar)
        raise


def _is_ts_tagged_template_false_positive(node, data: bytes) -> bool:
    return (
        node.type == "!"
        and node.parent is not None
        and node.parent.type == "non_null_expression"
        and data[node.start_byte :].lstrip().startswith(b"`")
    )


def _is_jsx_ampersand_error(node, data: bytes) -> bool:
    raw_err = data[node.start_byte : node.end_byte]
    if b"&" not in raw_err:
        return False
    curr = node.parent
    while curr is not None:
        if curr.type == "jsx_expression":
            return False
        if (
            curr.type in {"jsx_element", "jsx_self_closing_element", "jsx_Opening_element"}
            or curr.type.startswith("jsx_")
        ):
            return True
        curr = curr.parent
    return False


def _is_tolerated_error(node, data: bytes, grammar: str) -> bool:
    """An ERROR node the TS grammar raises on valid code: a bare `&` in TSX text."""
    return grammar == "tsx" and _is_jsx_ampersand_error(node, data)


def _has_non_jsx_syntax_error(root, data: bytes, grammar: str = "tsx") -> bool:
    for node in descendants(root):
        if node.is_missing:
            if not _is_ts_tagged_template_false_positive(node, data):
                return True
        elif node.type == "ERROR" and not _is_tolerated_error(node, data, grammar):
            return True
    return False


def split_source_lines(text: str) -> list[str]:
    if not text:
        return []
    trimmed = text[:-1] if text.endswith("\n") else text
    return [line.rstrip("\r") for line in trimmed.split("\n")]


def parse_tree(source: bytes, path: str, grammar: str):
    from .ast_extractor import CodeGraphParseError

    if b"\0" in source:
        raise CodeGraphParseError(f"binary source: {path}")
    try:
        text = source.decode("utf-8")
    except UnicodeError as exc:
        raise CodeGraphParseError(f"cannot parse {path}: {exc}") from exc
    data = text.encode("utf-8")
    root = parse_ts_tolerant(data, grammar)
    if root is None:
        raise CodeGraphParseError(f"cannot parse {path}: syntax error")
    return text, data, root


_TS_IMPORT_TYPE_RE = re.compile(rb"""import\(\s*(?:"(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*')\s*\)""")


def _mask_import_types(data: bytes) -> bytes:
    """Replace each `import("...")` with an identifier of identical byte length."""
    return _TS_IMPORT_TYPE_RE.sub(lambda m: b"I" + b"_" * (len(m.group()) - 1), data)


def _tree_is_valid(root, data: bytes, grammar: str) -> bool:
    if not root.has_error:
        return True
    return grammar in {"tsx", "typescript"} and not _has_non_jsx_syntax_error(
        root, data, grammar
    )


def parse_ts_tolerant(data: bytes, grammar: str):
    """Parse `data`; return the root node, or None when the source has a syntax error.

    tree-sitter-typescript cannot parse `import("m").Foo` type queries. When a
    TS/TSX parse fails, re-parse with each `import("...")` masked by a same-length
    identifier; if that parse is clean the file is valid and the masked tree is
    returned. Byte offsets are identical, so node spans still index the original
    `data`. Limitation: in such a file, dynamic `import("x")` expressions are
    identifiers in the tree (the extractor records no edges for them anyway).
    """
    root = parser_for(grammar).parse(data).root_node
    if _tree_is_valid(root, data, grammar):
        return root
    if grammar not in {"tsx", "typescript"}:
        return None
    masked = _mask_import_types(data)
    if masked == data:
        return None
    masked_root = parser_for(grammar).parse(masked).root_node
    return masked_root if _tree_is_valid(masked_root, masked, grammar) else None


def node_text(data: bytes, node) -> str:
    return data[node.start_byte : node.end_byte].decode("utf-8")


def start_line(node) -> int:
    return node.start_point[0] + 1


def end_line(node) -> int:
    row, col = node.end_point
    if col == 0:
        return max(start_line(node), row)
    return row + 1


def child_of_type(node, *types: str):
    for child in node.children:
        if child.type in types:
            return child
    return None


def children_of_type(node, *types: str) -> list:
    return [child for child in node.children if child.type in types]


def descendants(node):
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(reversed(current.children))


def scoped_descendants(
    node,
    skip_types: set[str] | frozenset[str],
    yield_skipped_types: set[str] | frozenset[str] = frozenset(),
):
    root_id = node.id
    stack = [node]
    while stack:
        current = stack.pop()
        if current.id != root_id and current.type in skip_types:
            if current.type in yield_skipped_types:
                yield current
            continue
        yield current
        stack.extend(reversed(current.children))


def compute_complexity(node, is_decision, skip) -> int:
    score = 1
    root_id = node.id
    stack = [node]
    while stack:
        current = stack.pop()
        if current.id != root_id and skip(current):
            continue
        if is_decision(current):
            score += 1
        stack.extend(reversed(current.children))
    return score


def binary_logic(node, operators=("&&", "||")) -> bool:
    return node.type == "binary_expression" and any(
        child.type in operators for child in node.children
    )


def _is_private_skeleton_line(line: str) -> bool:
    s = line.strip()
    return (
        s.endswith("{ ... }")
        and s.count("{ ... }") == 1
        and s.startswith(("private ", "#", "_", "async _", "static _"))
    )


def _is_class_boundary_line(line: str) -> bool:
    s = line.strip()
    return s.endswith("{") and any(
        tok in s for tok in ("class ", "interface ", "enum ", "record ")
    )


def _pop_closed_classes(stack: list[tuple[int, list[int]]], indent: int) -> None:
    while len(stack) > 1 and stack[-1][0] >= indent:
        stack.pop()


def _group_private_lines_by_class(lines: list[str]) -> list[list[int]]:
    root_group: list[int] = []
    groups: list[list[int]] = [root_group]
    stack: list[tuple[int, list[int]]] = [(-1, root_group)]
    for i, ln in enumerate(lines):
        indent = len(ln) - len(ln.lstrip())
        if _is_class_boundary_line(ln):
            _pop_closed_classes(stack, indent)
            grp: list[int] = []
            groups.append(grp)
            stack.append((indent, grp))
        elif ln.strip().startswith("}"):
            _pop_closed_classes(stack, indent)
        elif _is_private_skeleton_line(ln):
            stack[-1][1].append(i)
    return [g for g in groups if g]


def _fold_brace_private_methods(text: str) -> str:
    lines = text.splitlines()
    drop_set: set[int] = set()
    kept_tail_counts: dict[int, int] = {}
    for g in _group_private_lines_by_class(lines):
        for idx in g[3:]:
            drop_set.add(idx)
            kept_tail_counts[g[2]] = len(g) - 3
    if not drop_set:
        return text
    out_lines: list[str] = []
    for i, ln in enumerate(lines):
        if i in drop_set or (i - 1 in drop_set and not ln.strip()):
            continue
        out_lines.append(ln)
        if i in kept_tail_counts:
            indent = ln[: len(ln) - len(ln.lstrip())]
            out_lines.append(f"{indent}// ... (+{kept_tail_counts[i]} private methods)")
    return "\n".join(out_lines) + "\n"


def build_brace_skeleton(data: bytes, block_nodes: list) -> str:
    span_set = {(n.start_byte, n.end_byte) for n in block_nodes}
    outer = [
        n
        for n in block_nodes
        if not any(
            s <= n.start_byte and n.end_byte <= e and (s, e) != (n.start_byte, n.end_byte)
            for s, e in span_set
        )
    ]
    outer.sort(key=lambda n: n.start_byte, reverse=True)
    out = bytearray(data)
    for block in outer:
        out[block.start_byte : block.end_byte] = b"{ ... }"
    text = out.decode("utf-8")
    normalized = text if text.endswith("\n") else text + "\n"
    return _fold_brace_private_methods(normalized)


def signature_before_body(data: bytes, decl_node, body_node) -> str:
    if body_node is not None and body_node.start_byte > decl_node.start_byte:
        raw = data[decl_node.start_byte : body_node.start_byte].decode("utf-8").rstrip()
    else:
        raw = node_text(data, decl_node).splitlines()[0].rstrip()
    return " ".join(line.strip() for line in raw.splitlines() if line.strip())
