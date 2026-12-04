import http.client
import json
import socket
from urllib.parse import urlencode

from agent_runtime.runtime_transport import RuntimeUnavailableError, unavailable


class EngineConnection(http.client.HTTPConnection):
    def __init__(self, path, timeout):
        super().__init__("localhost", timeout=timeout)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


class ContainerRuntime:
    def __init__(self, socket_path="/var/run/docker.sock"):
        self.socket_path = socket_path

    def request(self, method, path, body=None, *, timeout=40, missing_ok=False):
        connection = EngineConnection(self.socket_path, timeout)
        try:
            connection.request(
                method,
                path,
                body=json.dumps(body).encode() if body is not None else None,
                headers={"Content-Type": "application/json"},
            )
            response = connection.getresponse()
            data = response.read()
            if missing_ok and response.status == 404:
                return None
            if response.status in {502, 503, 504}:
                raise RuntimeUnavailableError("Container runtime is temporarily unavailable")
            if response.status >= 400:
                raise RuntimeError(f"Container runtime returned HTTP {response.status}")
            return json.loads(data) if data else None
        except (OSError, http.client.IncompleteRead) as error:
            if unavailable(error):
                raise RuntimeUnavailableError(
                    "Container runtime is temporarily unavailable"
                ) from None
            raise
        finally:
            connection.close()

    def inspect(self, identifier):
        return self.request("GET", f"/containers/{identifier}/json", missing_ok=True)

    def stop(self, identifiers):
        for identifier in identifiers:
            current = self.inspect(identifier)
            if current is None or not current["State"]["Running"]:
                continue
            self.request("POST", f"/containers/{identifier}/stop?t=10")
        for identifier in identifiers:
            current = self.inspect(identifier)
            if current is not None and current["State"]["Running"]:
                raise RuntimeError("A previous workspace writer is still running")

    def create(self, *, name, image, command, volumes, network, environment=(), labels=None):
        if not image.startswith("sha256:"):
            raise ValueError("The workspace runtime requires an immutable image identity")
        created = self.request(
            "POST",
            "/containers/create?" + urlencode({"name": name}),
            {
                "Image": image,
                "Cmd": command,
                "User": "10001:10001",
                "Env": list(environment),
                "Labels": labels or {},
                "WorkingDir": "/opt/runtime",
                "HostConfig": {
                    "NetworkMode": network,
                    "CapDrop": ["ALL"],
                    "SecurityOpt": ["no-new-privileges:true"],
                    "PidsLimit": 128,
                    "Memory": 2 * 1024**3,
                    "NanoCpus": 2 * 10**9,
                    "ReadonlyRootfs": True,
                    "Tmpfs": {
                        "/tmp": "rw,nosuid,nodev,size=256m",
                        "/home/runner": "rw,nosuid,nodev,size=64m,uid=10001,gid=10001,mode=0700",
                    },
                    "Mounts": [
                        {"Type": "volume", "Source": source, "Target": target}
                        for source, target in volumes.items()
                    ],
                },
            },
        )
        return created["Id"]

    def start(self, identifier):
        self.request("POST", f"/containers/{identifier}/start")
