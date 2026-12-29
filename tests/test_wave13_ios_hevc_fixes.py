"""Regression tests for Wave 1 & 3 iOS HEVC fixes in AutoPilot."""

from __future__ import annotations

import asyncio
import struct
import sys
import threading
import types

import pytest


def test_p1_9_autopilot_hevc_sps_pps_change_rebuilds_hvcc_and_throttles_pli(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from autopilot.mobile import ios_hevc as mod

    def _fake_depacketize(payload: bytes, _fu: bytearray, out: list[bytes]) -> None:
        out.append(payload)

    def _fake_codec_str(sps: bytes) -> str:
        return f"hvc1.{sps[-1]}"

    def _fake_hvcc(vps: bytes, sps: bytes, pps: bytes) -> bytes:
        return b"HVCC:" + vps[-1:] + sps[-1:] + pps[-1:]

    fake_screen_stream = types.ModuleType(
        "pymobiledevice3.remote.core_device.screen_stream"
    )
    fake_screen_stream.depacketize_hevc = _fake_depacketize  # type: ignore[attr-defined]
    fake_screen_stream.hevc_codec_string_from_sps = _fake_codec_str  # type: ignore[attr-defined]
    fake_screen_stream.hevc_decoder_configuration_record = _fake_hvcc  # type: ignore[attr-defined]
    monkeypatch.setitem(
        sys.modules,
        "pymobiledevice3.remote.core_device.screen_stream",
        fake_screen_stream,
    )

    def _rtp(seq: int, payload: bytes, *, marker: bool = False, ssrc: int = 0x11223344) -> bytes:
        b1 = (0x80 if marker else 0x00) | 96
        return struct.pack("!BBHII", 0x80, b1, seq & 0xFFFF, 0, ssrc) + payload

    def _nal(nal_type: int, tag: int) -> bytes:
        return bytes([(nal_type & 0x3F) << 1, 0x01, tag])

    packets = [
        _rtp(1, _nal(32, 1)),
        _rtp(2, _nal(33, 1)),
        _rtp(3, _nal(34, 1)),
        _rtp(4, _nal(19, 1), marker=True),
        _rtp(6, _nal(1, 2)),
        _rtp(8, _nal(1, 3)),
        _rtp(10, _nal(1, 4), marker=True),
        _rtp(11, _nal(33, 2)),
        _rtp(12, _nal(34, 2)),
        _rtp(13, _nal(19, 2), marker=True),
    ]

    pli_sent: list[bytes] = []

    class _FakeTransport:
        def __init__(self, pkts: list[bytes], stop_ev: threading.Event) -> None:
            self._pkts = list(pkts)
            self._stop = stop_ev

        async def recv(self) -> bytes:
            if not self._pkts:
                self._stop.set()
                await asyncio.sleep(0)
                return b""
            return self._pkts.pop(0)

        async def sendto(self, data: bytes, _host: str, _port: int) -> None:
            pli_sent.append(data)

    stream = mod.IosHevcStream("udid-ap")
    transport = _FakeTransport(packets, stream._stop)
    asyncio.run(stream._recv_loop(transport, ("127.0.0.1", 5000), 100, 200))

    u1 = stream.read(timeout=0.1)
    u2 = stream.read(timeout=0.1)
    assert u1 is not None and u2 is not None
    assert u1.codec_string == "hvc1.1"
    assert u1.description == b"HVCC:\x01\x01\x01"
    assert u2.reset is True
    assert u2.codec_string == "hvc1.2"
    assert u2.description == b"HVCC:\x01\x02\x02"
    assert len(pli_sent) == 1
