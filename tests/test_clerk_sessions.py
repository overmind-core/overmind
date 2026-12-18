from __future__ import annotations

import httpx
import pytest
from factories import make_user

from collector import collector_server, make_project

pytestmark = [pytest.mark.covers("authentication")]


def test_a_console_session_token_signs_in_to_the_api_and_the_collector(
    transactional_db, client, clerk
):
    user = make_user()
    project = make_project(member=user)
    token = clerk.token(user.clerk_user_id)

    me = client.get("/api/auth/me/", HTTP_AUTHORIZATION=f"Bearer {token}")
    with clerk.serve() as clerk_url, collector_server(clerk_url=clerk_url) as url:
        signals = httpx.post(
            f"{url}/api.v1.SignalService/ListSignalEvents",
            json={},
            headers={
                "Authorization": f"Bearer {token}",
                "Connect-Protocol-Version": "1",
                "X-Project-Id": str(project.pk),
            },
        )

    assert me.status_code == 200
    assert signals.status_code == 200, signals.text
