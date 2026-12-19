import shutil
from pathlib import Path

import pytest

from segvision.acceptance.contracts import validate_contracts
from segvision.core.errors import ContractValidationError


def test_contracts_validate_all_instances():
    result = validate_contracts("openspec/changes/build-segvision-v1")
    assert result["tasks"] == 74 and result["e2e_cases"] >= 90


def test_spec_hash_is_portable_between_line_endings_and_rejects_content_changes(tmp_path):
    source = Path("openspec/changes/build-segvision-v1")
    change = tmp_path / "change"
    shutil.copytree(source, change)
    baseline = validate_contracts(change)
    specs = sorted((change / "specs").glob("*/spec.md"))
    assert specs
    for path in specs:
        text = path.read_text(encoding="utf-8")
        path.write_bytes(text.replace("\n", "\r\n").encode("utf-8"))
    assert validate_contracts(change) == baseline
    with specs[0].open("ab") as stream:
        stream.write(b"\r\nChanged content\r\n")
    with pytest.raises(ContractValidationError, match="traceability specs_sha256 mismatch"):
        validate_contracts(change)
