"""HAProxy 통합 검증용 가짜 백엔드. 실제 Mate 데이터나 AWS를 사용하지 않는다."""

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def handler(slot):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            if self.path == "/slow":
                time.sleep(3)
            body = json.dumps({"status": "UP", "slot": slot}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    return Handler


if __name__ == "__main__":
    for port, slot in (
        (18200, "blue"),
        (18201, "green"),
        (18210, "test-blue"),
        (18211, "test-green"),
    ):
        server = ThreadingHTTPServer(("127.0.0.1", port), handler(slot))
        threading.Thread(target=server.serve_forever, daemon=True).start()
    threading.Event().wait()
