import errno
import json
import socket
from http.client import IncompleteRead
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


class RuntimeUnavailableError(RuntimeError):
    pass


def unavailable(error):
    if isinstance(error, HTTPError):
        return error.code in {502, 503, 504}
    if isinstance(error, URLError):
        return unavailable(error.reason)
    return (
        isinstance(error, (TimeoutError, ConnectionError, IncompleteRead))
        or (isinstance(error, socket.gaierror) and error.errno == socket.EAI_AGAIN)
        or (
            isinstance(error, OSError)
            and error.errno in {errno.ENOENT, errno.ENETUNREACH, errno.EHOSTUNREACH}
        )
    )


class RuntimeClient:
    def __init__(self, endpoint, token):
        self.endpoint = endpoint.rstrip("/")
        self.token = token
        self.transport_failed = False

    def post(self, operation, body=None):
        request = Request(
            f"{self.endpoint}/{operation}/",
            data=json.dumps(body or {}).encode(),
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"},
        )
        try:
            with urlopen(request, timeout=180) as response:
                return json.load(response) if response.status != 204 else None
        except (OSError, URLError, IncompleteRead) as error:
            if unavailable(error):
                self.transport_failed = True
                raise RuntimeUnavailableError(
                    "Research runtime is temporarily unavailable"
                ) from None
            if isinstance(error, HTTPError):
                raise RuntimeError(f"Research runtime request returned HTTP {error.code}") from None
            raise
