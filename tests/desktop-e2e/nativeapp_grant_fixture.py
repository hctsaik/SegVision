"""An app-scoped NativeApp grant service for managed browser journeys."""

from __future__ import annotations

import json
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread


@contextmanager
def folder_grant_manager(
    *picked_paths: Path, instance_id: str = "parity-instance"
) -> Iterator[tuple[str, list[tuple[str, dict]]]]:
    """Serve queued folder selections and backend-only grant resolution."""
    paths_to_grants = {
        path: f"hostgrant_workspace_{index}"
        for index, path in enumerate(dict.fromkeys(picked_paths), start=1)
    }
    grants = {grant_id: path for path, grant_id in paths_to_grants.items()}
    picks = deque(paths_to_grants[path] for path in picked_paths)
    calls: list[tuple[str, dict]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append((self.path, body))
            if body.get("app_id") != "segvision" or body.get("instance_id") != instance_id:
                self.send_error(403)
                return
            if self.path == "/host/grants/pick" and picks:
                grant_id = picks.popleft()
                payload = {"grant_id": grant_id, "display_name": grants[grant_id].name}
            elif self.path == "/host/grants/resolve" and body.get("grant_id") in grants:
                payload = {"grant_id": body["grant_id"], "path": str(grants[body["grant_id"]])}
            else:
                self.send_error(404)
                return
            encoded = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def log_message(self, *_args: object) -> None:
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", calls
        finally:
            server.shutdown()
            worker.join(timeout=5)
