"""Tests for AutoPilot IDE AesClientSession and MgmtClient AES-256-GCM transport."""

from __future__ import annotations

import base64
import json
import os
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from autopilot.mgmt.aes_client import (
    AES_ACCEPT_HEADER,
    AES_ALGORITHM,
    AES_HEADER,
    AES_KEY_ID_HEADER,
    AES_VERSION,
    HKDF_INFO,
    MAX_KEY_RING_SIZE,
    AesClientSession,
    decrypt_envelope,
    encrypt_envelope,
    hkdf_sha256,
)
from autopilot.mgmt.client import MgmtClient


class _MockAesServer:
    """In-memory mock Platform server implementing ECDH/compat handshake & AES middleware."""

    def __init__(self, *, enabled: bool = True, enforce_required: bool = True) -> None:
        self.enabled = enabled
        self.enforce_required = enforce_required
        self.keys: dict[str, bytes] = {}
        self.handshake_calls = 0
        self.login_calls = 0
        self.create_job_calls = 0
        self._seq = 0

    def _new_key_id(self) -> str:
        self._seq += 1
        return f"k_{self._seq:020x}"

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path

        if path == "/api/v1/security/handshake":
            self.handshake_calls += 1
            body = json.loads(request.content.decode("utf-8"))
            mode = body.get("mode", "ecdh")
            key_id = self._new_key_id()
            if mode == "ecdh":
                raw_pub = base64.b64decode(body["client_pub_key"])
                client_pub = ec.EllipticCurvePublicKey.from_encoded_point(
                    ec.SECP256R1(), raw_pub
                )
                server_priv = ec.generate_private_key(ec.SECP256R1())
                shared = server_priv.exchange(ec.ECDH(), client_pub)
                salt = os.urandom(32)
                key = hkdf_sha256(shared, salt=salt, info=HKDF_INFO, length=32)
                server_pub_bytes = server_priv.public_key().public_bytes(
                    encoding=serialization.Encoding.X962,
                    format=serialization.PublicFormat.UncompressedPoint,
                )
                self.keys[key_id] = key
                return httpx.Response(
                    200,
                    json={
                        "key_id": key_id,
                        "mode": "ecdh",
                        "algorithm": AES_ALGORITHM,
                        "version": AES_VERSION,
                        "server_pub_key": base64.b64encode(server_pub_bytes).decode("ascii"),
                        "hkdf_salt": base64.b64encode(salt).decode("ascii"),
                        "hkdf_info": HKDF_INFO.decode("ascii"),
                        "expires_in": 7200,
                        "enabled": self.enabled,
                        "enforce_required": self.enforce_required,
                        "whitelist_paths": ["/api/v1/security/handshake"],
                        "encrypted_paths": ["/api/v1/auth/login", "/api/v1/jobs"],
                    },
                )
            key = os.urandom(32)
            self.keys[key_id] = key
            return httpx.Response(
                200,
                json={
                    "key_id": key_id,
                    "mode": "compat",
                    "algorithm": AES_ALGORITHM,
                    "version": AES_VERSION,
                    "session_key": base64.b64encode(key).decode("ascii"),
                    "expires_in": 7200,
                    "enabled": self.enabled,
                    "enforce_required": self.enforce_required,
                    "whitelist_paths": ["/api/v1/security/handshake"],
                    "encrypted_paths": ["/api/v1/auth/login", "/api/v1/jobs"],
                },
            )

        is_enc = request.headers.get(AES_HEADER) == "1"
        key_id = request.headers.get(AES_KEY_ID_HEADER, "")

        if self.enabled and self.enforce_required and request.method in ("POST", "PUT", "PATCH"):
            if not is_enc:
                return httpx.Response(
                    400,
                    json={
                        "detail": "当前接口要求使用 AES-256-GCM 传输加密",
                        "code": "AES_ENCRYPTION_REQUIRED",
                    },
                )

        active_key: bytes | None = None
        if is_enc:
            active_key = self.keys.get(key_id)
            if active_key is None:
                return httpx.Response(
                    400,
                    json={
                        "detail": "无效或已过期的 AES 会话密钥 (X-AP-Key-Id)",
                        "code": "AES_INVALID_KEY",
                    },
                )
            plaintext = decrypt_envelope(request.content, active_key)
            payload = json.loads(plaintext.decode("utf-8")) if plaintext else {}
        else:
            payload = json.loads(request.content.decode("utf-8")) if request.content else {}

        if path == "/api/v1/auth/login":
            self.login_calls += 1
            resp_data: dict[str, Any] = {
                "access_token": "tok_secret_123",
                "user": {"username": payload.get("username", "")},
            }
        elif path == "/api/v1/jobs":
            self.create_job_calls += 1
            resp_data = {"id": "job_001", "name": payload.get("name", "")}
        else:
            return httpx.Response(404, json={"detail": "not found"})

        if is_enc and active_key is not None and request.headers.get(AES_ACCEPT_HEADER) == "1":
            enc_resp = encrypt_envelope(
                json.dumps(resp_data, separators=(",", ":")).encode("utf-8"),
                active_key,
            )
            return httpx.Response(
                200,
                content=enc_resp,
                headers={
                    "Content-Type": "application/json",
                    AES_HEADER: "1",
                    AES_KEY_ID_HEADER: key_id,
                },
            )
        return httpx.Response(200, json=resp_data)


def test_aes_client_session_ecdh_and_compat_roundtrip() -> None:
    server = _MockAesServer(enabled=True, enforce_required=True)
    with httpx.Client(
        base_url="http://mock.local",
        transport=httpx.MockTransport(server.handler),
    ) as http_client:
        session = AesClientSession()
        hs_ecdh = session.handshake(http_client, "http://mock.local", mode="ecdh")
        assert hs_ecdh["mode"] == "ecdh"
        assert session.is_active is True
        assert session.policy["enabled"] is True
        assert session.policy["enforce_required"] is True
        assert session.key_bytes == server.keys[session.key_id]

        envelope, headers = session.encrypt_json({"hello": "world", "n": 42})
        assert headers[AES_HEADER] == "1"
        assert headers[AES_ACCEPT_HEADER] == "1"
        assert headers[AES_KEY_ID_HEADER] == session.key_id
        assert headers["Content-Type"] == "application/json"

        parsed_env = json.loads(envelope.decode("utf-8"))
        assert parsed_env["alg"] == AES_ALGORITHM
        assert parsed_env["v"] == AES_VERSION
        assert json.loads(decrypt_envelope(envelope, session.key_bytes).decode("utf-8")) == {
            "hello": "world",
            "n": 42,
        }

        # Compat mode handshake + key ring bounded to MAX_KEY_RING_SIZE
        first_key_id = session.key_id
        hs_compat = session.handshake(http_client, "http://mock.local", mode="compat")
        assert hs_compat["mode"] == "compat"
        assert session.key_bytes == server.keys[session.key_id]

        # Old key still decryptable while within ring size
        old_resp = httpx.Response(
            200,
            content=encrypt_envelope(b'{"from":"old_key"}', server.keys[first_key_id]),
            headers={AES_HEADER: "1", AES_KEY_ID_HEADER: first_key_id},
        )
        assert session.decrypt_response(old_resp) == {"from": "old_key"}

        for _ in range(MAX_KEY_RING_SIZE + 2):
            session.handshake(http_client, "http://mock.local", mode="compat")
        assert len(session._key_ring) == MAX_KEY_RING_SIZE


def test_mgmt_client_zero_overhead_when_aes_disabled() -> None:
    server = _MockAesServer(enabled=False, enforce_required=False)
    mc = MgmtClient("http://mock.local")
    mc._client.close()
    mc._client = httpx.Client(
        base_url="http://mock.local",
        transport=httpx.MockTransport(server.handler),
    )
    try:
        out = mc.login("alice", "Secret123!")
        assert out["access_token"] == "tok_secret_123"
        assert out["user"]["username"] == "alice"
        assert server.handshake_calls == 0
        assert server.login_calls == 1
    finally:
        mc.close()


def test_mgmt_client_reactive_retry_and_proactive_encryption() -> None:
    server = _MockAesServer(enabled=True, enforce_required=True)
    mc = MgmtClient("http://mock.local")
    mc._client.close()
    mc._client = httpx.Client(
        base_url="http://mock.local",
        transport=httpx.MockTransport(server.handler),
    )
    try:
        # 1st call: receives 400 AES_ENCRYPTION_REQUIRED -> handshakes once -> retries encrypted
        login_res = mc.login("alice", "Secret123!")
        assert login_res["access_token"] == "tok_secret_123"
        assert login_res["user"]["username"] == "alice"
        assert server.handshake_calls == 1
        assert server.login_calls == 1

        # 2nd call: session is now active -> encrypts proactively with zero extra handshake
        job_res = mc.create_job({"name": "nightly-smoke"})
        assert job_res == {"id": "job_001", "name": "nightly-smoke"}
        assert server.handshake_calls == 1
        assert server.create_job_calls == 1

        # Server clears keys (simulating restart/expiry) -> 400 AES_INVALID_KEY -> re-handshakes
        server.keys.clear()
        job_res2 = mc.create_job({"name": "after-restart"})
        assert job_res2 == {"id": "job_001", "name": "after-restart"}
        assert server.handshake_calls == 2
        assert server.create_job_calls == 2
    finally:
        mc.close()


def test_aes_client_decrypt_plaintext_passthrough() -> None:
    session = AesClientSession()
    resp = httpx.Response(200, json={"ok": True})
    assert session.decrypt_response(resp) == {"ok": True}

    empty_resp = httpx.Response(204, content=b"")
    assert session.decrypt_response(empty_resp) is None

    with pytest.raises(RuntimeError):
        session.encrypt_json({"x": 1})
