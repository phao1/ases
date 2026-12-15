import hashlib
import io
import json
import subprocess
import sys
import zipfile
from uuid import UUID

import pytest

from ases import abilities, agent_package, cli, eval_bundle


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


@pytest.mark.parametrize("mode,window", [(None, None), ("scout", 200_000), ("native", 1_000_000)])
def test_fresh_builds_change_only_the_archive_comment(tree, tmp_path, monkeypatch, mode, window):
    def bundle(archive):
        archive.writestr(zipfile.ZipInfo("ases/opencode.fixture"), b"pinned")

    monkeypatch.setattr(eval_bundle, "bundle_opencode", bundle)
    first, second = [agent_package.build(tmp_path, **tree, opencode=mode, window=window) for _ in range(2)]
    assert first.path != second.path and first.label != second.label and first.sha256 != second.sha256
    files = []
    for package in (first, second):
        raw = package.path.read_bytes()
        assert hashlib.sha256(raw).hexdigest() == package.sha256
        assert package.label == "ases-" + package.sha256[:12]
        with zipfile.ZipFile(package.path) as archive:
            assert archive.comment.startswith(b"ases-build:") and archive.testzip() is None
            build_id = UUID(hex=archive.comment.removeprefix(b"ases-build:").decode("ascii"))
            assert build_id.version == 4
            files.append(raw[:-len(archive.comment)])
        replay = agent_package.build(tmp_path / "copy", **tree, opencode=mode, window=window, build_id=build_id)
        assert replay.path.read_bytes() == raw
    assert files[0] == files[1]


def test_same_sources_and_build_id_give_the_same_program_on_any_checkout(tree, tmp_path):
    tree["build_id"] = UUID(int=1)
    first = agent_package.build(tmp_path / "a", **tree)
    (tree["sources"] / "__init__.py").write_bytes(b"VALUE = 41\n")
    assert agent_package.build(tmp_path / "b", **tree).sha256 == first.sha256
    first.path.write_bytes(b"damaged")
    assert agent_package.build(tmp_path / "a", **tree).path.read_bytes() != b"damaged"
    (tree["sources"] / "__init__.py").write_bytes(b"VALUE = 42\n")
    assert agent_package.build(tmp_path / "a", **tree).label != first.label


def test_explicit_all_abilities_preserve_archive_entries_and_other_packages_are_canonical(tree, tmp_path):
    tree["build_id"] = UUID(int=2)
    legacy = io.BytesIO()
    with zipfile.ZipFile(legacy, "w", zipfile.ZIP_STORED) as archive:
        archive.comment = b"ases-build:" + tree["build_id"].hex.encode("ascii")
        for name, data in (("ases/__init__.py", b"VALUE = 41\n"), ("ases/core/__init__.py", b"")):
            entry = zipfile.ZipInfo(name, (1980, 1, 1, 0, 0, 0))
            entry.create_system, entry.external_attr = 3, 0o644 << 16
            archive.writestr(entry, data)
    all_on = agent_package.build(tmp_path / "all", abilities=abilities.ALL[::-1], **tree)
    assert all_on.path.read_bytes() == tree["runtime"].read_bytes() + legacy.getvalue()
    assert all_on.sha256 == agent_package.build(tmp_path / "default", **tree).sha256

    ablated = agent_package.build(tmp_path / "partial", abilities=["board", "map"], **tree)
    assert ablated.label != all_on.label
    assert ablated.sha256 == agent_package.build(tmp_path / "canonical", abilities=["map", "board"], **tree).sha256
    with zipfile.ZipFile(ablated.path) as archive:
        assert archive.namelist()[-1] == "ases/agent_config.json"
        assert archive.read("ases/agent_config.json") == b'{"abilities":["map","board"]}'
    cmd = ("import pkgutil, sys; sys.path.insert(0, sys.argv[1]); "
           "sys.stdout.buffer.write(pkgutil.get_data('ases', 'agent_config.json'))")
    result = subprocess.run([sys.executable, "-I", "-c", cmd, str(ablated.path)], capture_output=True, check=True)
    assert result.stdout == b'{"abilities":["map","board"]}'


@pytest.mark.parametrize("selected, message", [(["unknown"], "无法识别"), (["map", "map"], "重复"),
                                               (["overview", "map"], "knowledge"), (["verify"], "board"),
                                               (["consult", "experts", "map"], "board"), (["recursive", "board"], "map")])
def test_abilities_validate_ids_and_prerequisites(selected, message):
    with pytest.raises(ValueError, match=message):
        abilities.validate(selected)


def test_missing_or_changed_runtime_is_refused(tree, tmp_path):
    with pytest.raises(ValueError, match="找不到"):
        agent_package.build(tmp_path / "out", **{**tree, "runtime": tmp_path / "absent"})
    tree["runtime"].write_bytes(b"other")
    with pytest.raises(ValueError, match="不完整"):
        agent_package.build(tmp_path / "out", **tree)


def test_repository_runtime_matches_its_pinned_checksum():
    assert hashlib.sha256(agent_package.RUNTIME.read_bytes()).hexdigest() == agent_package.RUNTIME_SHA256


def test_window_and_opencode_are_baked_into_the_version(tree, tmp_path, monkeypatch):
    tree["build_id"] = UUID(int=3)

    def bundle(archive):
        archive.writestr(zipfile.ZipInfo("ases/opencode.fixture"), b"pinned")

    monkeypatch.setattr(eval_bundle, "bundle_opencode", bundle)
    scout = agent_package.build(tmp_path, **tree, window=200_000, opencode="scout")
    quick = agent_package.build(tmp_path, **tree, window=200_000, opencode="scout", time_limit_s=300)
    assert quick.label != scout.label
    with zipfile.ZipFile(quick.path) as archive:
        assert json.loads(archive.read("ases/agent_config.json"))["time_limit_s"] == 300
    assert scout == agent_package.build(tmp_path, **tree, window=200_000, opencode="scout", abilities=abilities.ALL[::-1])
    small = agent_package.build(tmp_path, **tree, window=200_000, opencode="native")
    large = agent_package.build(tmp_path, **tree, window=1_000_000, opencode="native")
    assert len({small.sha256, large.sha256, scout.sha256}) == 3
    for package, mode, window, enabled in ((scout, "scout", 200_000, list(abilities.ALL)),
                                           (large, "native", 1_000_000, [])):
        with zipfile.ZipFile(package.path) as archive:
            assert archive.read("ases/opencode.fixture") == b"pinned"
            assert json.loads(archive.read("ases/agent_config.json")) == {
                "abilities": enabled, "window": window, "opencode": mode,
            }
    path = tmp_path / "agent"
    assert cli.main(["eval", "package", "--out", str(path), "--window", "200000", "--opencode", "native"]) == 0
    with zipfile.ZipFile(path) as archive:
        assert json.loads(archive.read("ases/agent_config.json")) == {"abilities": [], "window": 200_000, "opencode": "native"}


@pytest.mark.parametrize("options", [{"window": True}, {"window": 0}, {"window": 1_000}, {"opencode": "bad"},
                                     {"opencode": "native", "abilities": ["map"]},
                                     {"opencode": "scout", "time_limit_s": True},
                                     {"opencode": "scout", "time_limit_s": 0},
                                     {"opencode": "native", "time_limit_s": 300}])
def test_invalid_experiment_settings_fail_before_packaging(tmp_path, tree, options):
    with pytest.raises(ValueError):
        agent_package.build(tmp_path, **tree, **options)
