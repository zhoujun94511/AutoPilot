"""syslog 文本解码：GBK 进程名 + UTF-8 正文混排。"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from autopilot.mobile.ios.monkey.device_logs.textcodec import (
    decode_syslog_line,
    decode_syslog_text,
)


def test_gbk_process_name_and_utf8_message():
    head = b"2026-07-05 19:04:45.822873 "
    raw = head + "爱投屏".encode("gbk") + "{CoreFoundation}[1017] <DEBUG>: 中文消息".encode()
    assert decode_syslog_line(raw) == "2026-07-05 19:04:45.822873 爱投屏{CoreFoundation}[1017] <DEBUG>: 中文消息"


def test_utf8_passthrough():
    line = "2026-07-05 19:04:45.822873 locationd{CoreFoundation}[76] <DEBUG>: 中文消息"
    assert decode_syslog_line(line.encode()) == line


def test_multiline_text():
    first = b"2026-07-05 19:04:45.822873 " + "爱投屏".encode("gbk") + b"{CoreFoundation}[1017] <DEBUG>: a"
    second = b"2026-07-05 19:04:45.822988 locationd{CoreFoundation}[76] <DEBUG>: b"
    assert decode_syslog_text(first + b"\r\n" + second + b"\n") == (
        "2026-07-05 19:04:45.822873 爱投屏{CoreFoundation}[1017] <DEBUG>: a\n"
        "2026-07-05 19:04:45.822988 locationd{CoreFoundation}[76] <DEBUG>: b\n"
    )


def main() -> int:
    return pytest.main([__file__])


if __name__ == "__main__":
    raise SystemExit(main())
