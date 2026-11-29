import os
from pathlib import Path
import subprocess
import sys

import pytest

from segvision.acceptance.controller import (
    TaskController,
    _evidence,
    _resolve_command,
    _safe_text,
    execute_command,
)
from segvision.acceptance.state import bootstrap_state


def test_controller_evidence_records_git_revision(tmp_path):
    root = Path(__file__).resolve().parents[2]
    try:
        head = subprocess.check_output(["git", "-C", str(root), "rev-parse", "--verify", "HEAD"],
                                       text=True, stderr=subprocess.DEVNULL).strip()
    except (FileNotFoundError, subprocess.CalledProcessError):
        pytest.skip("source Git revision is unavailable")
    evidence = _evidence(task={"id": "P00"}, run_id="sv-20260828T000000Z-00000000",
                         status="blocked_external_input", commands=[], root=root,
                         evidence_path=tmp_path / "not-written.json")
    assert evidence["source"]["revision"] == head


def test_controller_uses_repository_python_and_redacts_output(tmp_path):
    root = tmp_path / "repository"
    scripts_dir = "Scripts" if os.name == "nt" else "bin"
    python_name = "python.exe" if os.name == "nt" else "python"
    interpreter = root / ".venv" / scripts_dir / python_name
    interpreter.parent.mkdir(parents=True)
    interpreter.symlink_to(sys.executable)

    command = _resolve_command("python --version", root)
    assert Path(command[0]) == interpreter
    assert Path(_resolve_command("py -3.11 -m pytest", root)[0]) == interpreter
    assert Path(_resolve_command(".venv\\Scripts\\python.exe -m pytest", root)[0]) == interpreter
    scaffold_command = _resolve_command("py -3.11 -m venv .venv", root)
    if os.name == "nt":
        assert scaffold_command[:2] == ["py.exe", "-3.11"]
    else:
        assert scaffold_command[:2] == ["python3.11", "-m"]
    result = execute_command("python --version", root=root)
    assert result["exit_code"] == 0
    assert execute_command("py -3.11 -m venv .venv", root=root)["exit_code"] == 0
    assert len(result["stdout_sha256"]) == 64
    assert "REDACTED" in _safe_text("token=secret-value")


def test_controller_ready_tasks_are_dependency_ordered(tmp_path):
    state_path = tmp_path / "execution-state.json"
    bootstrap_state("sv-20260828T000000Z-00000000", output=state_path)
    controller = TaskController(state=state_path)
    graph, state = controller._load()
    ready = controller._ready(graph, state)
    assert ready
    assert ready[0]["dependencies"] == []
    assert all(task["id"] == "P00" for task in ready)


def test_checkbox_update_preserves_lf_newlines(tmp_path):
    tasks = tmp_path / "tasks.md"
    tasks.write_bytes(b"- [ ] 0.1 `P00` - preflight\n")
    controller = TaskController(tasks_file=tasks)

    controller._update_checkbox("P00", True)

    assert tasks.read_bytes() == b"- [x] 0.1 `P00` - preflight\n"
