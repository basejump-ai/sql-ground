"""Run every Python example in the README and compare its output with the text block that follows it.

A ``yaml <path>`` block is written to that path first, so examples can load it.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

README = Path(__file__).parent.parent / "README.md"
_BLOCK = re.compile(r"^```([^\n]*)\n(.*?)^```$", re.MULTILINE | re.DOTALL)


def _blocks() -> list[tuple[str, str]]:
    return [(info.strip(), body) for info, body in _BLOCK.findall(README.read_text(encoding="utf-8"))]


def _examples() -> list[tuple[str, str | None]]:
    blocks = _blocks()
    examples = []
    for i, (info, body) in enumerate(blocks):
        if info == "python":
            following = blocks[i + 1] if i + 1 < len(blocks) else None
            expected = following[1] if following is not None and following[0] == "text" else None
            examples.append((body, expected))
    return examples


def _files() -> list[tuple[str, str]]:
    return [(info.split(maxsplit=1)[1], body) for info, body in _blocks() if info.startswith("yaml ")]


EXAMPLES = _examples()


def test_readme_has_examples() -> None:
    assert len(EXAMPLES) >= 7
    assert all(expected is not None for _, expected in EXAMPLES)


@pytest.mark.parametrize(("code", "expected"), EXAMPLES, ids=[f"example-{i}" for i in range(len(EXAMPLES))])
def test_readme_example(code: str, expected: str | None, tmp_path: Path) -> None:
    for path, body in _files():
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding="utf-8")
    script = tmp_path / "example.py"
    script.write_text(code, encoding="utf-8")
    completed = subprocess.run(
        [sys.executable, str(script)], cwd=tmp_path, capture_output=True, text=True, timeout=60, check=False
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.rstrip("\n") == (expected or "").rstrip("\n")
