from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread


@contextmanager
def collector():
    packets = []
    statuses = [200]

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            packets.append(self.rfile.read(int(self.headers["content-length"])))
            self.send_response(statuses[-1])
            self.send_header("content-length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", packets, statuses
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
