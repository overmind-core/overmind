"""A local HTTPS New Relic collector: it answers the agent's handshake and keeps what it sends."""

from __future__ import annotations

import datetime
import gzip
import json
import ssl
import threading
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID


def _certificate(directory: Path) -> tuple[Path, Path]:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=1))
        .not_valid_after(now + datetime.timedelta(hours=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    cert_path, key_path = directory / "collector.pem", directory / "collector.key"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return cert_path, key_path


def _decode(body: bytes, encoding: str | None):
    if encoding == "gzip":
        body = gzip.decompress(body)
    elif encoding == "deflate":
        body = zlib.decompress(body)
    return json.loads(body) if body else None


class FakeCollector:
    def __init__(self, directory: Path):
        self.ca_bundle, key = _certificate(directory)
        self.received: dict[str, list] = {}
        collector = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                method = parse_qs(urlparse(self.path).query).get("method", [""])[0]
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                collector.received.setdefault(method, []).append(
                    _decode(body, self.headers.get("Content-Encoding"))
                )
                answers = {
                    "preconnect": {"redirect_host": "localhost"},
                    "connect": {"agent_run_id": "fake-run", "messages": []},
                }
                payload = json.dumps({"return_value": answers.get(method)}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *_):
                pass

        self.server = ThreadingHTTPServer(("localhost", 0), Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(self.ca_bundle, key)
        self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def agent_environment(self) -> dict[str, str]:
        return {
            "NEW_RELIC_LICENSE_KEY": "0" * 40,
            "NEW_RELIC_APP_NAME": "Overmind Console (test)",
            "NEW_RELIC_HOST": "localhost",
            "NEW_RELIC_PORT": str(self.port),
            "NEW_RELIC_CA_BUNDLE_PATH": str(self.ca_bundle),
        }

    def error_events(self) -> list[tuple[dict, dict]]:
        """(intrinsics, custom attributes) for each error event the agent sent."""
        return [
            (event[0], event[1])
            for payload in self.received.get("error_event_data", [])
            for event in payload[2]
        ]

    def transaction_events(self) -> list[tuple[dict, dict]]:
        return [
            (event[0], event[1])
            for payload in self.received.get("analytic_event_data", [])
            for event in payload[2]
        ]

    def close(self) -> None:
        self.server.shutdown()
