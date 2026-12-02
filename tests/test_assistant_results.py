import pytest
from factories import auth_client, make_project, make_user
from fakes.llm import tool_call

from overbae.services import workspaces
from overbae.services.assistant import threads, turn
from overbae.services.experiments import records
from overbae.tasks.assistant import run_turn

pytestmark = [pytest.mark.django_db, pytest.mark.covers("assistant-results")]

COMPUTE = """\
import json
import matplotlib.pyplot as plt
json.dump([{"class": "first", "rows": 3}, {"class": "third", "rows": 5}], open("classes.json", "w"))
plt.bar(["first", "third"], [3, 5])
plt.savefig("classes.png")
open("notes.txt", "w").write("not an image")
"""


def present(image):
    return tool_call(
        "present",
        {
            "summary": "Showing",
            "root": {
                "type": "Stack",
                "children": [
                    {
                        "type": "Chart",
                        "title": "Rows",
                        "kind": "bar",
                        "data": "classes",
                        "x": "class",
                        "y": ["rows"],
                    },
                    {"type": "Image", "title": "Plot", "image": "plot"},
                ],
            },
            "tables": {"classes": "classes.json"},
            "images": {"plot": image},
        },
    )


def test_a_result_carries_the_kernels_rows_and_image_and_refuses_a_file_that_is_not_one(
    fake_llm, monkeypatch
):
    monkeypatch.setattr(run_turn, "delay", lambda *a: None)
    user = make_user()
    project = make_project(member=user)
    thread = records.create(project, user, name="E").assistant_thread
    fake_llm.stream_rounds(
        [
            ([tool_call("run_python", {"summary": "Computing", "code": COMPUTE})], ""),
            ([present("notes.txt")], ""),
            ([present("classes.png")], ""),
            ([], "Shown."),
        ]
    )
    threads.send(thread, user, request_key="first", text="Show the classes.")
    try:
        turn.run(thread.pk)
    finally:
        workspaces.provider().remove(str(project.pk))

    computed, refused, shown = thread.events.filter(kind="tool_result")
    assert computed.payload["ok"], computed.payload
    assert not refused.payload["ok"]
    assert "PNG, JPEG or WebP" in refused.payload["content"]["error"]
    result = shown.presentation
    assert result["data"]["classes"] == [
        {"class": "first", "rows": 3},
        {"class": "third", "rows": 5},
    ]
    url = f"/api/assistant-threads/{thread.pk}/images/{result['images']['plot']}/"
    image = auth_client(user).get(url)
    assert image.status_code == 200 and b"".join(image.streaming_content).startswith(b"\x89PNG")
    assert auth_client(make_user()).get(url).status_code == 404
