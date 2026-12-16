import json
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID, uuid4


class Model(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        done = any(message.get("tool_call_id") == "probe-call" for message in body["messages"])
        name = "finish" if done else "probe"
        arguments = {"message": "14"} if done else {"value": 7}
        payload = json.dumps(
            {
                "id": "image-check",
                "object": "chat.completion",
                "created": 1,
                "model": "gpt-4o",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "tool_calls",
                        "message": {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": name + "-call",
                                    "type": "function",
                                    "function": {
                                        "name": name,
                                        "arguments": json.dumps(arguments),
                                    },
                                }
                            ],
                        },
                    }
                ],
                "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
            }
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def worker(root, phase):
    from openhands.sdk import LLM
    from pydantic import SecretStr

    from agent_runtime.openhands_session import deliver_message, open_conversation

    config = json.loads((root / "config.json").read_text())
    calls_path = root / "calls.json"
    calls = json.loads(calls_path.read_text()) if calls_path.exists() else []
    secret = "runtime-image-sentinel-not-a-real-key"
    definitions = [
        {
            "name": "probe",
            "description": "Double an integer.",
            "parameters": {
                "type": "object",
                "properties": {"value": {"type": "integer", "minimum": 1}},
                "required": ["value"],
                "additionalProperties": False,
            },
        },
        {
            "name": "finish",
            "description": "Deliver the result.",
            "parameters": {
                "type": "object",
                "properties": {"message": {"type": "string"}},
                "required": ["message"],
                "additionalProperties": False,
            },
        },
    ]

    def dispatch(identity, name, arguments):
        assert identity not in [call["id"] for call in calls]
        calls.append({"id": identity, "name": name, "arguments": arguments})
        calls_path.write_text(json.dumps(calls))
        return {"status": "completed", "accepted": True, "result": 14}

    def create(prompt="Double 7 with probe, then finish.", required=None):
        return open_conversation(
            identifier=UUID(config["id"]),
            persistence=root / "state",
            workspace=root / "work",
            resume=phase != "first",
            llm=LLM(
                model="openai/gpt-4o",
                api_key=SecretStr(secret),
                base_url=config["url"],
                api_mode="chat",
                stream=False,
                num_retries=0,
            ),
            prompt=prompt,
            definitions=definitions,
            dispatch=dispatch,
            required_actions=required if required is not None else [call["id"] for call in calls],
            max_iterations=1,
        )

    if phase == "resume":
        for changes in ({"prompt": "Changed prompt"}, {"required": [str(uuid4())]}):
            try:
                create(**changes)
            except ValueError:
                pass
            else:
                raise AssertionError("Invalid journal/runtime resumed")
    conversation = create()
    try:
        message = deliver_message(conversation, identifier="inbox-1", text="Double 7.")
        assert deliver_message(conversation, identifier="inbox-1", text="Double 7.") == message
        try:
            deliver_message(conversation, identifier="inbox-1", text="Changed")
        except ValueError:
            pass
        else:
            raise AssertionError("Changed inbox payload accepted")
        conversation.run()
        expected = ["probe"] if phase == "first" else ["probe", "finish"]
        assert [call["name"] for call in calls] == expected, calls
        if phase != "first":
            assert conversation.state.execution_status.value == "finished"
        assert calls[0]["arguments"] == {"value": 7}
    finally:
        conversation.close()
    for path in (root / "state").rglob("*.json"):
        assert secret not in path.read_text(), path.name


def main():
    if len(sys.argv) == 3:
        worker(Path(sys.argv[1]), sys.argv[2])
        return
    server = ThreadingHTTPServer(("127.0.0.1", 0), Model)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "work").mkdir()
            (root / "config.json").write_text(
                json.dumps(
                    {
                        "id": str(uuid4()),
                        "url": f"http://127.0.0.1:{server.server_port}/v1",
                    }
                )
            )
            for phase in ("first", "resume", "repeat"):
                subprocess.run([sys.executable, __file__, str(root), phase], check=True)
            calls = json.loads((root / "calls.json").read_text())
            print(json.dumps({"passed": True, "dispatches": len(calls)}))
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


if __name__ == "__main__":
    main()
