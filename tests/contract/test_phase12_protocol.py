from pathlib import Path

from segvision.application.protocol import operation_http


def test_phase12_commands_are_bound_only_to_owned_resources():
    rust = Path("apps/desktop-host/src-tauri/src/lib.rs").read_text()
    for operation, path in [
        ("sessions.local_edits", "/v1/sessions/{session_id}/local-edits"),
        ("datasets.workspace", "/v1/datasets/{dataset_id}/workspace"),
    ]:
        assert operation_http(operation) == ("POST", path)
        name = operation.replace(".", "_")
        assert f"fn {name}(" in rust and f"{name}," in rust and f'"{name}"' in rust
