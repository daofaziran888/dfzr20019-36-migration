"""Minimal ASGI client (the pinned env intentionally ships no httpx)."""

import asyncio
import json
from urllib.parse import urlencode


class Response:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body

    def json(self):
        return json.loads(self._body)


def request(app, method, path, params=None, json_body=None):
    async def run():
        query = ("?" + urlencode(params)) if params else ""
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": path,
            "raw_path": (path + query).encode(),
            "query_string": query.encode()[1:] if query else b"",
            "root_path": "",
            "headers": [(b"host", b"testserver"), (b"content-type", b"application/json")],
            "server": ("testserver", 80),
            "client": ("127.0.0.1", 12345),
        }
        messages = []
        body = json.dumps(json_body).encode() if json_body is not None else b""

        async def receive():
            return {"type": "http.request", "body": body, "more_body": False}

        async def send(message):
            messages.append(message)

        await app(scope, receive, send)
        status = next(m["status"] for m in messages if m["type"] == "http.response.start")
        chunks = [m.get("body", b"") for m in messages if m["type"] == "http.response.body"]
        return Response(status, b"".join(chunks))

    return asyncio.run(run())
