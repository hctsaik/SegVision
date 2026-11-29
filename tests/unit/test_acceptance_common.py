import shutil
import subprocess

import pytest

from segvision.acceptance.common import maintained_tree_hash


def test_maintained_tree_hash_excludes_language_build_caches(tmp_path):
    source = tmp_path / "src" / "module.py"
    source.parent.mkdir()
    source.write_text("VALUE = 1\n", encoding="utf-8")
    baseline = maintained_tree_hash(tmp_path)

    node_cache = tmp_path / "apps" / "ui" / "node_modules" / "package" / "index.js"
    node_cache.parent.mkdir(parents=True)
    node_cache.write_text("generated", encoding="utf-8")
    rust_cache = tmp_path / "apps" / "host" / "target" / "debug" / "artifact"
    rust_cache.parent.mkdir(parents=True)
    rust_cache.write_bytes(b"generated")

    assert maintained_tree_hash(tmp_path) == baseline


def test_source_identity_records_actual_revision_and_dirty_paths(tmp_path):
    from segvision.acceptance.common import source_identity

    if shutil.which("git") is None:
        pytest.skip("git is unavailable")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    tracked = tmp_path / "tracked file.txt"
    tracked.write_text("original", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "tracked file.txt"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                    "commit", "-qm", "fixture"], check=True)
    revision = subprocess.check_output(["git", "-C", str(tmp_path), "rev-parse", "HEAD"], text=True).strip()
    clean = source_identity(tmp_path)
    assert clean["revision"] == revision
    assert clean["dirty_paths"] == []
    tracked.write_text("changed", encoding="utf-8")
    (tmp_path / "新檔案.txt").write_text("new", encoding="utf-8")

    identity = source_identity(tmp_path)
    assert identity["revision"] == revision
    assert set(identity["dirty_paths"]) == {"tracked file.txt", "新檔案.txt"}
    assert identity["file_tree_sha256"] == maintained_tree_hash(tmp_path)

    subprocess.run(["git", "-C", str(tmp_path), "add", "tracked file.txt"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "mv", "tracked file.txt", "renamed.txt"], check=True)
    renamed = source_identity(tmp_path)
    assert {"tracked file.txt", "renamed.txt", "新檔案.txt"} == set(renamed["dirty_paths"])


def test_source_identity_without_git_reports_unknown_revision(tmp_path):
    from segvision.acceptance.common import source_identity

    (tmp_path / "source.py").write_text("value = 1\n", encoding="utf-8")
    identity = source_identity(tmp_path)
    assert identity["revision"] is None
    assert identity["dirty_paths"] == []
    assert identity["file_tree_sha256"] == maintained_tree_hash(tmp_path)
