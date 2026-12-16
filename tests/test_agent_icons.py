import base64
import struct
import zlib

import pytest
from factories import make_project, make_user
from rest_framework.test import APIClient

pytestmark = [pytest.mark.django_db, pytest.mark.covers("state-machines")]


def png_icon(width=1):
    def chunk(kind, data):
        return (
            struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
        )

    image = b"\x89PNG\r\n\x1a\n"
    image += chunk(b"IHDR", struct.pack(">IIBBBBB", width, 1, 8, 6, 0, 0, 0))
    image += chunk(b"IDAT", zlib.compress(b"\0" + b"\xff\xff\xff\xff" * width))
    image += chunk(b"IEND", b"")
    return "data:image/png;base64," + base64.b64encode(image).decode()


@pytest.mark.parametrize(
    "icon,accepted",
    [
        ("library:robot-head", True),
        ("target", True),
        (png_icon(), True),
        (png_icon(257), False),
        ("library:../../private", False),
        ("https://example.com/icon.png", False),
        ("data:image/svg+xml;base64,PHN2Zz48L3N2Zz4=", False),
        ("data:image/png;base64,bm90IGFuIGltYWdl", False),
        ("data:image/png;base64," + "A" * 90000, False),
    ],
    ids=[
        "library",
        "pixel",
        "upload",
        "oversize-dimensions",
        "unknown-library",
        "remote-url",
        "svg",
        "invalid-png",
        "oversize-payload",
    ],
)
def test_agent_icon_is_validated_and_survives_reopening(icon, accepted):
    user = make_user()
    project = make_project(member=user)
    client = APIClient()
    client.force_authenticate(user)
    response = client.post(
        "/api/managed-agents/",
        {
            "project": str(project.pk),
            "name": "Quality review",
            "goal": "Compare quality",
            "request_key": "icon-setup",
            "icon": icon,
        },
        format="json",
    )
    assert response.status_code == (201 if accepted else 400), response.data
    if accepted:
        shown = client.get(f"/api/managed-agents/{response.data['id']}/")
        assert shown.data["icon"] == icon
