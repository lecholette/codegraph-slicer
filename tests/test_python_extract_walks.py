import ast

from codegraph_slicer.ast_extractor import (
    _declarations,
    _mark_global_bindings_unknown,
    _mentions_declarations,
    _own_nodes,
    extract_file,
)


def _reference_own_nodes(node):
    result = []

    def walk(current):
        for child in ast.iter_child_nodes(current):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            result.append(child)
            walk(child)

    walk(node)
    return result


SOURCE = '''
import functools

def deco(fn):
    return fn

@deco
def outer(a, b=1, *, c=[x for x in range(3)]):
    values = {k: v for k, v in [(1, 2)]}
    gen = (i for i in values)
    fn = lambda z=None: [w for w in z or []]
    class Nested:
        attr = 1
        def method(self):
            return self.attr
    def inner():
        return outer
    async def ainner():
        return inner
    match a:
        case {"k": v} if v > 0:
            pass
        case [first, *rest]:
            pass
    try:
        values.update({1: 3})
    except* ValueError as eg:
        print(eg)
    else:
        pass
    finally:
        pass
    return fn, Nested, inner, ainner, gen
'''


def test_own_nodes_matches_recursive_reference_order():
    tree = ast.parse(SOURCE)
    checked = 0
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            expected = _reference_own_nodes(node)
            actual = _own_nodes(node)
            assert [id(n) for n in actual] == [id(n) for n in expected]
            checked += 1
    assert checked >= 5


def test_own_nodes_skips_nested_definitions():
    tree = ast.parse(SOURCE)
    outer = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "outer")
    names = {type(n).__name__ for n in _own_nodes(outer)}
    assert "ClassDef" not in names
    assert "FunctionDef" not in names
    assert "AsyncFunctionDef" not in names


def test_extract_file_global_binding_marks_module_name_unknown():
    analysis = extract_file("m.py", b"def x():\n    pass\n\ndef f():\n    global x\n    x = 5\n")
    alias = {(e.source, e.target) for e in analysis.edges if e.kind == "ALIAS"}
    assert ("m.x", "?x") in alias


def test_extract_file_nonlocal_resolution():
    analysis = extract_file(
        "m.py",
        b"def target():\n    return 1\ndef outer():\n    def target():\n        return 2\n"
        b"    def inner():\n        nonlocal target\n        return target()\n    return inner\n",
    )
    calls = {(e.source, e.target) for e in analysis.edges if e.kind == "CALLS"}
    assert ("m:outer.inner", "m:outer.target") in calls


def test_declarations_skip_when_source_has_no_declaration_keyword():
    assert _mentions_declarations("x = 1\n") is False
    assert _mentions_declarations("global x\n") is True
    assert _mentions_declarations("nonlocal y\n") is True
    tree = ast.parse(
        "def outer():\n    y = 1\n    def inner():\n        global x\n        nonlocal y\n"
    )
    inner_body = tree.body[0].body[1].body
    assert _declarations(inner_body, False) == (set(), set())
    assert _declarations(inner_body, True) == ({"x"}, {"y"})


def test_global_scan_skips_bindings_when_no_global_declared():
    tree = ast.parse("def f():\n    x = 1\n")
    calls = []

    def bindings(statements):
        calls.append(statements)
        return {"x": "?x"}

    module_frame = {}
    _mark_global_bindings_unknown(tree, module_frame, bindings, True)
    assert calls == []
    assert module_frame == {}


def test_global_scan_calls_bindings_for_declared_global():
    tree = ast.parse("def f():\n    global x\n    x = 1\n")
    calls = []

    def bindings(statements):
        calls.append(statements)
        return {"x": "?x"}

    module_frame = {}
    _mark_global_bindings_unknown(tree, module_frame, bindings, True)
    assert len(calls) == 1
    assert module_frame == {"x": "?x"}
