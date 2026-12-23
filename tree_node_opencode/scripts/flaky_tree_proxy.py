"""Tiny fault-injection proxy used by the live retry acceptance test.

It forwards everything to the real Tree server and returns HTTP 503 for the
first ``--fail-results`` calls to ``POST /sessions/result``.  The adapter keeps
the same parked payload and retries it; the model is not run again.

This is a test helper, not part of the adapter runtime.
"""

from __future__ import annotations

import argparse
import json
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

FAILURES = {"remaining": 0}
COUNTS = {"result": 0, "forwarded": 0}
LOCK = threading.Lock()


def make_handler(target):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _forward(self):
            length = int(self.headers.get("Content-Length", "0") or 0)
            body = self.rfile.read(length) if length else None
            if self.path.rstrip("/") == "/sessions/result":
                with LOCK:
                    COUNTS["result"] += 1
                    if FAILURES["remaining"] > 0:
                        FAILURES["remaining"] -= 1
                        data = json.dumps({"error": "injected result failure"}).encode()
                        self.send_response(503)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(data)))
                        self.end_headers()
                        self.wfile.write(data)
                        return
            headers = {key: value for key, value in self.headers.items()
                       if key.lower() not in ("host", "content-length", "connection")}
            request = urllib.request.Request(target + self.path, data=body, headers=headers, method=self.command)
            try:
                with urllib.request.urlopen(request, timeout=30) as response:
                    payload = response.read()
                    status = response.status
                    content_type = response.headers.get("Content-Type", "application/json")
            except urllib.error.HTTPError as exc:
                payload = exc.read()
                status = exc.code
                content_type = exc.headers.get("Content-Type", "application/json")
            with LOCK:
                COUNTS["forwarded"] += 1
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        do_GET = _forward
        do_POST = _forward

        def log_message(self, fmt, *args):
            return

    return Handler


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--listen-port", type=int, default=8001)
    parser.add_argument("--target", default="http://127.0.0.1:8000")
    parser.add_argument("--fail-results", type=int, default=2)
    args = parser.parse_args(argv)
    FAILURES["remaining"] = args.fail_results
    server = ThreadingHTTPServer(("127.0.0.1", args.listen_port), make_handler(args.target.rstrip("/")))
    print(json.dumps({"listening": server.server_port, "target": args.target,
                      "fail_results": args.fail_results}), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
