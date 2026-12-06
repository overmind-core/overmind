from __future__ import annotations

import fcntl
import functools
import json
import os
import shutil
import subprocess
import threading
import urllib.parse
import urllib.request
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import sync_playwright

from .stack import RUNS

FRONTEND = Path(__file__).resolve().parents[2] / "frontend"
PASSWORD = "test-pass-123"
# Vite inlines VITE_API_BASE_URL; each worker swaps it for its own live API after the build.
API_PLACEHOLDER = "http://journey-api.invalid"


def build_console(shared: Path) -> Path:
    dist = shared / "dist"
    shared.mkdir(parents=True, exist_ok=True)
    with (shared / "build.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not (dist / "index.html").exists():
            env = {
                **os.environ,
                "VITE_API_BASE_URL": API_PLACEHOLDER,
                "VITE_SELF_HOSTED": "true",
                "VITE_CLERK_PUBLISHABLE_KEY": "",
                "VITE_PUBLIC_POSTHOG_KEY": "",
                "VITE_FEATURE_SIGNALS": "true",
            }
            subprocess.run(
                ["bun", "run", "build", "--outDir", str(dist), "--emptyOutDir"],
                cwd=FRONTEND,
                env=env,
                check=True,
                capture_output=True,
                timeout=300,
            )
    return dist


class _SinglePageApp(SimpleHTTPRequestHandler):
    api_url = ""

    def send_head(self):
        if not Path(self.translate_path(self.path)).exists():
            self.path = "/index.html"
        return super().send_head()

    def do_POST(self):
        # The built console calls the collector on this origin. Journeys have no
        # collector, and an unimplemented POST is 501, which fails the page.
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        path = self.path.split("?", 1)[0]
        if path.rsplit("/", 1)[-1] == "ListTraces":
            self._json(self._list_traces(raw))
            return
        if path.startswith("/api.v1."):
            self._json({})
            return
        self.send_error(501, "Unsupported method ('POST')")

    def _list_traces(self, raw: bytes) -> dict:
        try:
            incoming = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            incoming = {}
        page_size = int(incoming.get("pageSize") or 25)
        token = str(incoming.get("pageToken") or "")
        page = int(token) // page_size + 1 if token.isdigit() else 1
        project = self.headers.get("X-Project-Id", "")
        query = urllib.parse.urlencode(
            {
                "all_spans": "true" if incoming.get("allSpans") else "false",
                "page": page,
                "page_size": page_size,
                "project": project,
                "search": incoming.get("nameContains") or "",
            }
        )
        url = f"{self.api_url.rstrip('/')}/api/traces/?{query}"
        headers = {"Accept": "application/json"}
        if auth := self.headers.get("Authorization"):
            headers["Authorization"] = auth
        with urllib.request.urlopen(
            urllib.request.Request(url, headers=headers), timeout=30
        ) as resp:
            payload = json.loads(resp.read().decode())
        rows = []
        for item in payload.get("results") or []:
            rows.append(
                {
                    "span": {
                        "durationNs": str(item.get("duration_ns") or 0),
                        "name": item.get("name") or "",
                        "parentSpanId": item.get("parent_span_id") or "",
                        "serviceName": item.get("service_name") or "",
                        "spanId": item.get("span_id") or "",
                        "startTimeNs": str(item.get("start_time_ns") or 0),
                        "statusCode": item.get("status_code") or 0,
                        "traceId": item.get("trace_id") or "",
                    }
                }
            )
        return {
            "nextPageToken": "",
            "rows": rows,
            "totalCount": str(payload.get("count") or len(rows)),
        }

    def _json(self, body: dict) -> None:
        encoded = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def log_message(self, *_args):
        pass


@contextmanager
def serve_console(built: Path, into: Path, api_url: str) -> Iterator[str]:
    dist = into / "dist"
    shutil.copytree(built, dist)
    for path in dist.rglob("*"):
        if path.suffix in {".js", ".html"}:
            text = path.read_text()
            if API_PLACEHOLDER in text:
                path.write_text(text.replace(API_PLACEHOLDER, api_url))
    _SinglePageApp.api_url = api_url
    server = ThreadingHTTPServer(
        ("127.0.0.1", 0), functools.partial(_SinglePageApp, directory=str(dist))
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()


class Browser:
    """Playwright's sync API runs an event loop on its thread; keeping it on its
    own thread leaves the test thread free for asyncio.run (MCP) and the ORM."""

    def __init__(self) -> None:
        self._thread = ThreadPoolExecutor(max_workers=1)
        self._playwright = self.call(lambda: sync_playwright().start())
        self._browser = self.call(self._playwright.chromium.launch)

    def call(self, fn, *args):
        return self._thread.submit(fn, *args).result()

    def page(self, base_url: str) -> Console:
        page = self.call(lambda: self._browser.new_page(base_url=base_url))
        self.call(page.set_default_timeout, 20_000)
        return Console(self, page)

    def close(self) -> None:
        self.call(self._browser.close)
        self.call(self._playwright.stop)
        self._thread.shutdown()


class Console:
    def __init__(self, browser: Browser, page) -> None:
        self._browser, self._page = browser, page
        self.page_errors = []
        self.server_errors = []
        browser.call(page.on, "pageerror", lambda error: self.page_errors.append(str(error)))
        browser.call(
            page.on,
            "response",
            lambda response: (
                self.server_errors.append({"status": response.status, "url": response.url})
                if response.status >= 500
                else None
            ),
        )

    def goto(self, path: str) -> None:
        self._browser.call(self._page.goto, path)

    def fill(self, selector: str, value: str) -> None:
        self._browser.call(self._page.fill, selector, value)

    def press(self, button: str) -> None:
        self._browser.call(lambda: self._page.get_by_role("button", name=button).first.click())

    def click(self, text: str) -> None:
        self._browser.call(lambda: self._page.get_by_text(text, exact=True).first.click())

    def command(self, name: str) -> None:
        self.press("Search")
        dialog = self._page.get_by_role("dialog", name="Search", exact=True)
        self._browser.call(lambda: dialog.get_by_role("combobox").fill(name))
        self._browser.call(lambda: dialog.get_by_role("option", name=name, exact=True).click())

    def choose(self, trigger: str, option: str) -> None:
        self._browser.call(self._page.click, trigger)
        self._browser.call(
            lambda: self._page.get_by_role("option", name=option, exact=True).click()
        )

    def sees(self, text: str, *, exact: bool = True) -> None:
        self._browser.call(
            lambda: self._page.get_by_text(text, exact=exact).filter(visible=True).first.wait_for()
        )

    def upload(self, selector: str, *paths: Path) -> None:
        self._browser.call(self._page.set_input_files, selector, [str(path) for path in paths])

    def signed_in(self) -> bool:
        return bool(self._browser.call(self._page.evaluate, "localStorage.getItem('jwt_access')"))

    def wait_until(self, script: str) -> None:
        self._browser.call(self._page.wait_for_function, script)

    def save_evidence(self, name: str) -> None:
        RUNS.mkdir(parents=True, exist_ok=True)
        self._browser.call(
            lambda: self._page.screenshot(path=str(RUNS / f"{name}.png"), full_page=True)
        )
        facts = self._browser.call(
            self._page.evaluate,
            """() => ({url: location.href, text: document.body.innerText,
                colorScheme: getComputedStyle(document.documentElement).colorScheme})""",
        )
        facts.update(page_errors=self.page_errors, server_errors=self.server_errors)
        (RUNS / f"{name}.browser.json").write_text(json.dumps(facts, indent=2))

    def healthy(self) -> None:
        assert not self.page_errors, self.page_errors
        assert not self.server_errors, self.server_errors
        self.wait_until("() => getComputedStyle(document.documentElement).colorScheme === 'dark'")

    def close(self) -> None:
        self._browser.call(self._page.close)
