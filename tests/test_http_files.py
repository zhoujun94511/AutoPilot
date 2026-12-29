"""阶段13.1 HTTP 文件上传/下载关键字回归（本地服务，无外网）。

坐实 http_get_download / http_post_Multipart 为真实现（httpx），非降级。
"""

import pytest

import json
import sys
import threading
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
# noinspection PyBroadException
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

import autopilot.keywords  # noqa: F401
from autopilot.keywords.registry import REGISTRY
from autopilot.keywords.context import ExecutionContext

_PAYLOAD = b"hello-autopilot-file-content"


# noinspection PyPep8Naming
class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *_a):
        pass

    def do_GET(self):  # noqa: N802
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.end_headers()
        self.wfile.write(_PAYLOAD)

    def do_POST(self):  # noqa: N802
        n = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(n)
        header = f"Content-Type: {self.headers.get('Content-Type', '')}\r\n\r\n".encode("ascii")
        message = BytesParser(policy=policy.default).parsebytes(header + body)
        if message.get_content_type() != "multipart/form-data":
            self.send_error(415)
            return
        receipt = [
            {
                "name": part.get_param("name", header="content-disposition"),
                "filename": part.get_filename(),
                "content_hex": part.get_payload(decode=True).hex(),
            }
            for part in message.iter_parts()
        ]
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(receipt).encode())


@pytest.fixture
def server_url():
    with HTTPServer(("127.0.0.1", 0), _Handler) as server:
        worker = threading.Thread(target=server.serve_forever)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            worker.join()


def test_download(server_url, tmp_path) -> None:
    result = REGISTRY["http_get_download"].func(
        ExecutionContext(), url=f"{server_url}/myfile.bin",
        file_selector="本地", file_path=str(tmp_path),
        resp_code="code", download_file_path="saved",
    )
    assert result["code"] == 200
    saved = Path(result["saved"])
    assert saved == tmp_path / "myfile.bin"
    assert saved.read_bytes() == _PAYLOAD


def test_multipart_upload(server_url, tmp_path) -> None:
    (tmp_path / "up.txt").write_bytes(_PAYLOAD)
    ctx = ExecutionContext()
    ctx.project_path = str(tmp_path)
    result = REGISTRY["http_post_Multipart"].func(
        ctx, url=f"{server_url}/upload",
        filePath="up.txt", fileKey="file", resp_code="code", resp_body="body",
    )
    assert result["code"] == 200
    assert json.loads(result["body"]) == [
        {"name": "file", "filename": "up.txt", "content_hex": _PAYLOAD.hex()}
    ]


def main() -> int:
    return int(pytest.main([__file__]))


if __name__ == "__main__":
    raise SystemExit(main())
