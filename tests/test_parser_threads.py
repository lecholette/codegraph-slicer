"""tree-sitter parsers are not thread-safe; parser_for must hand each thread its own."""

import threading

import pytest

from codegraph_slicer.treesitter_support import parser_for


def test_same_thread_reuses_parser():
    assert parser_for("javascript") is parser_for("javascript")


def test_threads_get_distinct_parsers():
    seen = []
    t = threading.Thread(target=lambda: seen.append(parser_for("javascript")))
    t.start()
    t.join()
    assert seen[0] is not parser_for("javascript")


@pytest.mark.parametrize("grammar", ["javascript", "java"])
def test_concurrent_parses_do_not_collide(grammar):
    src = (
        b"function f(a){ return a.map(x => x*2).filter(Boolean); }\n"
        if grammar == "javascript"
        else b"class A { int f(int a) { return a * 2 + g(a); } }\n"
    ) * 4000
    n = 8
    barrier = threading.Barrier(n)
    errors = []

    def work():
        barrier.wait()
        for _ in range(3):
            try:
                tree = parser_for(grammar).parse(src)
                assert not tree.root_node.has_error
            except Exception as exc:  # noqa: BLE001 - collect, assert below
                errors.append(repr(exc))
                return

    threads = [threading.Thread(target=work) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
