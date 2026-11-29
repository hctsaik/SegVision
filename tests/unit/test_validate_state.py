from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from segvision.acceptance.state import bootstrap_state, validate_state
from segvision.core.errors import ContractValidationError


def test_bootstrap_state_is_valid(tmp_path):
    state_path = tmp_path / "execution-state.json"
    bootstrap_state("sv-20260828T000000Z-2e186d64", output=state_path)

    result = validate_state(state_path)
    assert result["tasks"] == 74
    assert result["passed"] == 0
    assert result["project_state"] == "in_progress"


def test_bootstrap_never_overwrites_existing_execution_state(tmp_path):
    state_path = tmp_path / "execution-state.json"
    original = b'{"user": "existing evidence"}\n'
    state_path.write_bytes(original)

    with pytest.raises(ContractValidationError, match="already exists"):
        bootstrap_state("sv-20260828T000000Z-2e186d64", output=state_path)

    assert state_path.read_bytes() == original


def test_concurrent_bootstrap_creates_only_one_state(tmp_path):
    state_path = tmp_path / "execution-state.json"
    barrier = Barrier(2)

    def attempt(run_id):
        barrier.wait()
        try:
            bootstrap_state(run_id, output=state_path)
            return "created"
        except ContractValidationError as exc:
            assert "already exists" in str(exc)
            return "preserved"

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(attempt, ("sv-20260828T000000Z-00000001", "sv-20260828T000000Z-00000002")))
    assert sorted(outcomes) == ["created", "preserved"]
    assert validate_state(state_path)["passed"] == 0


def test_bootstrap_rejects_existing_dangling_symlink(tmp_path):
    target = tmp_path / "missing-state.json"
    state_path = tmp_path / "execution-state.json"
    try:
        state_path.symlink_to(target)
    except OSError:
        pytest.skip("symlink creation is unavailable")

    with pytest.raises(ContractValidationError, match="already exists"):
        bootstrap_state("sv-20260828T000000Z-2e186d64", output=state_path)
    assert state_path.is_symlink()
    assert not target.exists()
