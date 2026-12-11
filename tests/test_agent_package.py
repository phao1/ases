import hashlib
import subprocess
import sys

import pytest

from ases import agent_package


@pytest.fixture
def tree(tmp_path):
    runtime = tmp_path / "runtime"
    runtime.write_bytes(b"\x7fELF runtime")
    sources = tmp_path / "ases"
    (sources / "core").mkdir(parents=True)
    (sources / "__pycache__").mkdir()
    (sources / "__init__.py").write_bytes(b'VALUE = 41\r\n')
    (sources / "core" / "__init__.py").write_bytes(b"")
    (sources / "__pycache__" / "stale.py").write_bytes(b"")
    (sources / "notes.local.json").write_bytes(b"{}")
    return {"runtime": runtime, "sources": sources,
            "runtime_sha256": hashlib.sha256(runtime.read_bytes()).hexdigest()}


def test_package_is_runnable_and_contains_only_sources(tree, tmp_path):
    package = agent_package.build(tmp_path / "out", **tree)
    data = package.path.read_bytes()
    assert data.startswith(b"\x7fELF runtime") and package.sha256 == hashlib.sha256(data).hexdigest()
    assert package.label == "ases-" + package.sha256[:12]
    code = ("import sys, zipfile; sys.path.insert(0, sys.argv[1]); import ases; "
            "print(ases.VALUE, sorted(zipfile.ZipFile(sys.argv[1]).namelist()))")
    out = subprocess.run([sys.executable, "-I", "-c", code, str(package.path)], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "41 ['ases/__init__.py', 'ases/core/__init__.py']"


def test_same_sources_give_the_same_program_on_any_checkout(tree, tmp_path):
    first = agent_package.build(tmp_path / "a", **tree)
    (tree["sources"] / "__init__.py").write_bytes(b"VALUE = 41\n")
    assert agent_package.build(tmp_path / "b", **tree).sha256 == first.sha256
    first.path.write_bytes(b"damaged")
    assert agent_package.build(tmp_path / "a", **tree).path.read_bytes() != b"damaged"
    (tree["sources"] / "__init__.py").write_bytes(b"VALUE = 42\n")
    assert agent_package.build(tmp_path / "a", **tree).label != first.label


def test_missing_or_changed_runtime_is_refused(tree, tmp_path):
    with pytest.raises(ValueError, match="找不到"):
        agent_package.build(tmp_path / "out", **{**tree, "runtime": tmp_path / "absent"})
    tree["runtime"].write_bytes(b"other")
    with pytest.raises(ValueError, match="不完整"):
        agent_package.build(tmp_path / "out", **tree)


def test_repository_runtime_matches_its_pinned_checksum():
    assert hashlib.sha256(agent_package.RUNTIME.read_bytes()).hexdigest() == agent_package.RUNTIME_SHA256
