"""A stand-in for Massive's REST API, for the container check in putcall-container.yml.

Serves the recorded two-page I:SPX chain snapshot from tests/fixtures for any underlying, with
``next_url`` pointed back at this server, and an empty holiday list. No key or network needed.

    python3 .github/ci/massive_stub.py [PORT]
"""

import json
import pathlib
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlsplit

FIXTURE = pathlib.Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "massive" / "spx_chain_snapshot.json"
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8080


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        url = urlsplit(self.path)
        if url.path == "/v1/marketstatus/upcoming":
            body = []
        elif url.path.startswith("/v3/snapshot/options/"):
            pages = json.loads(FIXTURE.read_text(encoding="utf-8"))["pages"]
            body = pages[1] if "cursor=page2" in url.query else dict(pages[0])
            if "next_url" in body:
                body["next_url"] = f"http://127.0.0.1:{PORT}{url.path}?cursor=page2"
        else:
            self.send_error(404)
            return
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


if __name__ == "__main__":
    HTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
