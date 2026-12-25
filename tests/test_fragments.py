"""Fragment planning for oversized source files (docs/22 §2)."""

import pytest

from ases.knowledge.fragments import Fragment, plan


def _assert_contiguous(blocks: list[Fragment], line_count: int) -> None:
    assert blocks, "expected at least one block"
    assert blocks[0].start == 1
    assert blocks[-1].end == line_count
    for prev, nxt in zip(blocks, blocks[1:]):
        assert nxt.start == prev.end + 1
    for block in blocks:
        assert 1 <= block.start <= block.end <= line_count


class FragmentsTest:
    def test_python_top_level_defs_become_labelled_blocks(self) -> None:
        text = ("import os\n"
                "def foo():\n"
                "    return 1\n"
                "\n"
                "class Bar:\n"
                "    x = 2\n"
                "\n"
                "y = 3\n")
        line_count = len(text.splitlines())
        blocks = plan("pkg/mod.py", text)
        _assert_contiguous(blocks, line_count)
        titles = [block.title for block in blocks]
        assert "FunctionDef foo" in titles
        assert "ClassDef Bar" in titles

    def test_nested_defs_do_not_create_extra_top_level_blocks(self) -> None:
        text = ("def outer():\n"
                "    def inner():\n"
                "        return 1\n"
                "    return inner\n")
        blocks = plan("m.py", text)
        titles = [block.title for block in blocks]
        assert "FunctionDef outer" in titles
        assert "FunctionDef inner" not in titles
        _assert_contiguous(blocks, len(text.splitlines()))

    def test_python_syntax_error_falls_back_to_line_blocks(self) -> None:
        text = "def broken(!!\n    x = 1\n    y = 2\n"
        line_count = len(text.splitlines())
        blocks = plan("bad.py", text, block_lines=2)
        _assert_contiguous(blocks, line_count)
        assert all(block.end - block.start + 1 <= 2 for block in blocks)

    def test_large_gaps_between_defs_are_subdivided(self) -> None:
        text = "def a():\n    return 1\n" + "# pad\n" * 900 + "def b():\n    return 2\n"
        blocks = plan("big.py", text, block_lines=100)
        _assert_contiguous(blocks, len(text.splitlines()))
        assert all(block.end - block.start + 1 <= 902 for block in blocks)
        assert sum(1 for block in blocks if block.title.startswith("lines ")) > 1

    def test_non_python_uses_line_blocks(self) -> None:
        text = "".join(f"line {i}\n" for i in range(1, 11))
        line_count = len(text.splitlines())
        blocks = plan("notes.txt", text, block_lines=3)
        _assert_contiguous(blocks, line_count)
        assert all(block.end - block.start + 1 <= 3 for block in blocks)

    def test_empty_text_is_single_line_block(self) -> None:
        assert plan("empty.txt", "") == [Fragment(1, 1, "lines 1-1")]

    def test_single_line_without_newline(self) -> None:
        assert plan("one.txt", "x" * 50) == [Fragment(1, 1, "lines 1-1")]

    def test_block_lines_must_be_positive(self) -> None:
        with pytest.raises(ValueError):
            plan("a.txt", "x\n", block_lines=0)
