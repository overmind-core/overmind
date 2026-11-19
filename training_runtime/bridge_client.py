import http.client
import json
import sys

MAX_RESPONSE_BYTES = 32 * 1024 * 1024


def request(path, payload=None, *, port=8080):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    try:
        connection.request(
            "POST" if payload is not None else "GET",
            path,
            body=json.dumps(payload) if payload is not None else None,
            headers={"Content-Type": "application/json"},
        )
        response = connection.getresponse()
        body = response.read(MAX_RESPONSE_BYTES + 1)
        if len(body) > MAX_RESPONSE_BYTES:
            raise ValueError("Training bridge response exceeds its size limit")
        if response.status != 200:
            raise RuntimeError(f"Training bridge returned HTTP {response.status}")
        return json.loads(body)
    finally:
        connection.close()


if __name__ == "__main__":
    print(json.dumps(request(sys.argv[1], json.loads(sys.argv[2]))))
