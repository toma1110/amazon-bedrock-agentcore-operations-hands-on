"""Fixed-path AgentCore Runtime app for the S03 filesystem demonstration.

Only three fixed operations are accepted. The app never accepts a path or command from
the caller; it writes one fixed marker to /tmp and one to the configured /mnt
session-storage mount, then reads those same fixed files.
"""

from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PORT = 8080
EPHEMERAL = Path("/tmp/s03-ephemeral-marker.json")
PERSISTENT = Path("/mnt/s03-session-state/marker.json")
MARKER = {"exercise": "s03", "marker": "fixed-synthetic-value-v1"}


class Handler(BaseHTTPRequestHandler):
    def _send(self, status: int, value: dict[str, object]) -> None:
        encoded = json.dumps(value, sort_keys=True).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler contract
        if self.path == "/ping":
            self._send(200, {"status": "Healthy"})
        else:
            self._send(404, {"error": "not_found"})

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler contract
        if self.path != "/invocations":
            self._send(404, {"error": "not_found"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 1024:
                self._send(400, {"error": "invalid_length"})
                return
            request = json.loads(self.rfile.read(length))
        except (ValueError, json.JSONDecodeError):
            self._send(400, {"error": "invalid_json"})
            return
        if (not isinstance(request, dict) or not isinstance(request.get("action"), str)
                or request["action"] not in {"write", "read", "clear"}):
            self._send(400, {"error": "action_must_be_write_read_or_clear"})
            return
        # Every operation depends on the configured managed mount. In
        # particular, a missing mount must not make a read look like durable
        # state is absent or let cleanup report a successful clear.
        if not PERSISTENT.parent.is_dir():
            self._send(503, {"error": "session_storage_mount_missing"})
            return
        try:
            if request["action"] == "write":
                EPHEMERAL.write_text(json.dumps(MARKER), encoding="utf-8")
                PERSISTENT.write_text(json.dumps(MARKER), encoding="utf-8")
            elif request["action"] == "clear":
                EPHEMERAL.unlink(missing_ok=True)
                PERSISTENT.unlink(missing_ok=True)
            result = {
                "action": request["action"],
                "ephemeral": _read(EPHEMERAL),
                "session_storage": _read(PERSISTENT),
            }
            self._send(200, result)
        except OSError:
            # Keep filesystem/provider errors observable without exposing paths.
            self._send(500, {"error": "fixed_marker_io_failed"})

    def log_message(self, _format: str, *_args: object) -> None:
        return


def _read(path: Path) -> dict[str, object] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if value != MARKER:
        return {"state": "unexpected_value"}
    return {"state": "present", **value}


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
