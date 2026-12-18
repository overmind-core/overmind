from __future__ import annotations

import httpx
import pytest
from factories import make_user

from collector import make_project

pytestmark = [pytest.mark.covers("authentication")]


def test_a_console_session_token_signs_in_to_the_api_and_the_collector(
    trace_collector, client, clerk
):
    user = make_user()
    project = make_project(member=user)
    token = clerk.token(user.clerk_user_id)

    me = client.get("/api/auth/me/", HTTP_AUTHORIZATION=f"Bearer {token}")
    signals = httpx.post(
        f"{trace_collector}/api.v1.SignalService/ListSignalEvents",
        json={},
        headers={
            "Authorization": f"Bearer {token}",
            "Connect-Protocol-Version": "1",
            "X-Project-Id": str(project.pk),
        },
    )

    assert me.status_code == 200
    assert signals.status_code == 200, signals.text
