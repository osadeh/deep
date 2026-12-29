"""Stands in for Docker: an HTTP server on a Unix socket that gives prepared answers and notes every request."""

import json
import re
import tempfile
import time
from contextlib import suppress
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from socketserver import ThreadingUnixStreamServer
from threading import Thread
from types import TracebackType
from typing import Any, NamedTuple, Self
from urllib.parse import parse_qsl, urlsplit


class Request(NamedTuple):
    method: str
    path: str  # without the API version
    query: dict[str, str]
    body: Any
    api: str


class Answer(NamedTuple):
    status: int = 200
    body: Any = b""  # bytes are sent as they are, anything else as JSON
    content_type: str = "application/json"
    cut: bool = False  # hang up halfway: less arrives than was announced
    delay: float = 0  # seconds of silence before it
    framing: str = "length"  # how the end is marked: "length", "chunked" or "close", by hanging up


class DockerServer:
    def __init__(self) -> None:
        version = {"Version": "28.3.2", "ApiVersion": "1.51", "MinAPIVersion": "1.24"}
        self.answers: dict[tuple[str, str], Answer] = {("GET", "/version"): Answer(body=version)}
        self.requests: list[Request] = []

    def on(self, method: str, path: str, status: int = 200, body: Any = b"", **more: Any) -> None:
        self.answers[method, path] = Answer(status, body, **more)

    def container(
        self, name: str, labels: dict[str, str] | None, container_id: str = "id1", status: str = "created", **host: Any
    ) -> None:
        """One made from the image deep:1, with the command that image has."""
        config = {"Entrypoint": ["python", "-m", "deep"], "Cmd": None}
        self.on("GET", "/images/deep:1/json", body={"Id": "sha256:one", "Config": config})
        body = {
            "Id": container_id,
            "Name": f"/{name}",
            "Image": "sha256:one",
            "State": {"Status": status, "Running": status == "running"},
            "Config": {"Labels": labels, "Image": "deep:1", **config},
            "HostConfig": {"NetworkMode": "bridge", "RestartPolicy": {"Name": "no", "MaximumRetryCount": 0}, **host},
        }
        self.on("GET", f"/containers/{name}/json", body=body)

    @property
    def changes(self) -> list[Request]:
        return [r for r in self.requests if r.method != "GET"]

    def __enter__(self) -> Self:
        self._folder = tempfile.TemporaryDirectory(dir="/tmp")  # a socket's path has to be short
        self.path = str(Path(self._folder.name) / "docker.sock")
        self._server = ThreadingUnixStreamServer(self.path, self._handler())
        Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        return self

    def __exit__(self, kind: type[BaseException] | None, e: BaseException | None, tb: TracebackType | None) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._folder.cleanup()

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def answer(self) -> None:
                self.close_connection = True
                url = urlsplit(self.path)
                versioned = re.fullmatch(r"(?:/v([\d.]+))?(/.*)", url.path)
                assert versioned
                api, path = versioned[1] or "", versioned[2]
                sent = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                body = json.loads(sent) if sent else None
                fake.requests.append(Request(self.command, path, dict(parse_qsl(url.query)), body, api))
                missing = Answer(404, {"message": f"no answer prepared for {self.command} {path}"})
                self.reply(fake.answers.get((self.command, path), missing))

            def reply(self, answer: Answer) -> None:
                time.sleep(answer.delay)
                body = answer.body if isinstance(answer.body, bytes) else json.dumps(answer.body).encode()
                self.send_response(answer.status)
                self.send_header("Content-Type", answer.content_type)
                if answer.framing == "chunked":
                    self.send_header("Transfer-Encoding", "chunked")
                    body = b"%x\r\n%s\r\n" % (len(body), body) + (b"" if answer.cut else b"0\r\n\r\n")
                elif answer.framing == "length" and answer.status not in (204, 304):
                    self.send_header("Content-Length", str(len(body) + (10 if answer.cut else 0)))
                self.end_headers()
                with suppress(BrokenPipeError):  # the client may have given up
                    self.wfile.write(body)

            do_GET = do_POST = do_DELETE = answer

            def log_message(self, format: str, *args: Any) -> None:
                pass

        return Handler
