import base64
import http.client
import json
import re
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

from tests.fakes.llm import Network


@contextmanager
def serve(network):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            envelope = json.loads(self.rfile.read(int(self.headers["content-length"])))
            status, headers, body = network._route(
                envelope["method"],
                envelope["url"],
                base64.b64decode(envelope["body"]),
                envelope["headers"],
            )
            result = json.dumps(
                {"status": status, "headers": headers, "body": base64.b64encode(body).decode()}
            ).encode()
            self.send_response(200)
            self.send_header("content-length", str(len(result)))
            self.end_headers()
            self.wfile.write(result)

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


class RemoteNetwork(Network):
    def __init__(self, url):
        super().__init__(None)
        self.target = urlparse(url)
        assert self.target.hostname in {"127.0.0.1", "localhost", "host.docker.internal"}

    def _route(self, method, url, body, headers):
        data = json.dumps(
            {
                "method": method,
                "url": url,
                "headers": headers,
                "body": base64.b64encode(
                    body.encode() if isinstance(body, str) else body or b""
                ).decode(),
            }
        )
        connection = http.client.HTTPConnection(self.target.hostname, self.target.port, timeout=60)
        try:
            connection.request("POST", "/", data, {"content-type": "application/json"})
            result = json.loads(connection.getresponse().read())
        finally:
            connection.close()
        return result["status"], result["headers"], base64.b64decode(result["body"])

    def __enter__(self):
        # Docker workers still reach the real temporary API and parser on the host.
        local = r"^https?://(127\.0\.0\.1|localhost|host\.docker\.internal)(:\d+)?/"
        self._respx.__enter__()
        self._respx.route(url__regex=local).pass_through()
        self._respx.route().mock(side_effect=self._httpx)
        self._responses.__enter__()
        self._responses.add_passthru(re.compile(local))
        for method in ("GET", "POST", "PUT", "PATCH", "DELETE"):
            self._responses.add_callback(
                method, re.compile("^(?!" + local[1:] + ").*"), callback=self._requests
            )
        return self
