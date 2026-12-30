"""http 下载 / redis 多 db / ssh 超时与退出码 / alias 重开关闭旧连接 的加固测试（无真实网络/DB）。"""

from __future__ import annotations

import sys
from unittest.mock import MagicMock

import httpx
import pytest

from autopilot.keywords.context import ExecutionContext
from autopilot.keywords.data import database as db_mod
from autopilot.keywords.data import redis_keywords as rd
from autopilot.keywords.data import ssh as ssh_mod
from autopilot.keywords.http import client as http_client
from autopilot.keywords.registry import KeywordError


def _patch_transport(monkeypatch, handler):
    real = httpx.Client

    def factory(*a, **kw):
        kw["transport"] = httpx.MockTransport(handler)
        kw.pop("proxy", None)
        return real(*a, **kw)

    monkeypatch.setattr(http_client.httpx, "Client", factory)


# ------------------------------------------------------------------ http download

@pytest.mark.parametrize("url,expected", [
    ("http://h/a\\..\\..\\evil.exe", "evil.exe"),
    ("http://h/dir/file.txt?x=1", "file.txt"),
    ("http://h/%2e%2e%5cevil.bin", "evil.bin"),
    ("http://h/a%2Fb.txt", "b.txt"),
    ("http://h/x/", "x"),
])
def test_safe_download_name(url, expected):
    assert http_client._safe_download_name(url) == expected


@pytest.mark.parametrize("url", ["http://h/..", "http://h/c:evil", "http://h/%2e%2e"])
def test_safe_download_name_rejects(url):
    with pytest.raises(KeywordError):
        http_client._safe_download_name(url)


def test_download_backslash_stays_inside_base(monkeypatch, tmp_path):
    _patch_transport(monkeypatch, lambda req: httpx.Response(200, content=b"data"))
    ctx = ExecutionContext()
    out = http_client.http_get_download(
        ctx, url="http://h/a\\..\\..\\evil.exe", file_selector="本地",
        file_path=str(tmp_path / "dl"), download_file_path="p")
    assert out["p"].startswith(str(tmp_path / "dl"))
    assert (tmp_path / "dl" / "evil.exe").read_bytes() == b"data"
    assert not (tmp_path / "evil.exe").exists()


def test_download_404_not_saved(monkeypatch, tmp_path):
    _patch_transport(monkeypatch, lambda req: httpx.Response(404, content=b"nope"))
    with pytest.raises(KeywordError, match="404"):
        http_client.http_get_download(
            ExecutionContext(), url="http://h/f.bin", file_selector="本地",
            file_path=str(tmp_path))
    assert not (tmp_path / "f.bin").exists()


def test_download_size_cap_removes_partial(monkeypatch, tmp_path):
    monkeypatch.setenv("AP_HTTP_DOWNLOAD_MAX_MB", "1")
    body = b"x" * (2 * 1024 * 1024)

    def handler(req):
        # 分块、不带 content-length，迫使走流式计数
        return httpx.Response(200, content=iter([body[i:i + 65536]
                                                 for i in range(0, len(body), 65536)]))

    _patch_transport(monkeypatch, handler)
    with pytest.raises(KeywordError, match="上限"):
        http_client.http_get_download(
            ExecutionContext(), url="http://h/big.bin", file_selector="本地",
            file_path=str(tmp_path))
    assert not (tmp_path / "big.bin").exists()


def test_download_unlimited_when_zero(monkeypatch, tmp_path):
    monkeypatch.setenv("AP_HTTP_DOWNLOAD_MAX_MB", "0")
    _patch_transport(monkeypatch, lambda req: httpx.Response(200, content=b"y" * 3000000))
    http_client.http_get_download(
        ExecutionContext(), url="http://h/ok.bin", file_selector="本地",
        file_path=str(tmp_path))
    assert (tmp_path / "ok.bin").stat().st_size == 3000000


def test_session_settings_reused_by_post_mock_and_proxy(monkeypatch):
    seen = {}

    def handler(req):
        seen["auth"] = req.headers.get("x-base")
        seen["url"] = str(req.url)
        return httpx.Response(200, text="ok")

    real = httpx.Client
    captured = []

    def factory(*a, **kw):
        captured.append(dict(kw))
        kw["transport"] = httpx.MockTransport(handler)
        kw.pop("proxy", None)
        return real(*a, **kw)

    monkeypatch.setattr(http_client.httpx, "Client", factory)
    from autopilot.keywords.http import session as sess

    ctx = ExecutionContext()
    sess.http_session_begin(ctx, base_url="http://base", header="x-base: 1", verify="false")
    out = http_client.http_post_mock(ctx, url="/p", resp_body="b")
    assert out["b"] == "ok" and seen["auth"] == "1" and seen["url"] == "http://base/p"
    # 会话存在 + proxy_url → 临时 client 复刻 verify/headers 并带 proxy
    http_client._send_httpx(
        ctx.http_session, "GET", "/q", headers=None, cookies=None, content=None,
        json_obj=None, params={}, timeout=5.0, follow=True, proxy_url="http://px:1")
    last = captured[-1]
    assert last["proxy"] == "http://px:1" and last["verify"] is False
    assert last["headers"] == {"x-base": "1"}
    sess.http_session_end(ctx)


# ------------------------------------------------------------------ redis

class _FakeRedis:
    def __init__(self, db, store):
        self.db = db
        self.store = store
        self.closed = False
        self.scans = 0

    def get(self, k):
        return self.store.get((self.db, k))

    def set(self, k, v):
        self.store[(self.db, k)] = v

    def scan_iter(self, match=None, count=None):
        import fnmatch
        self.scans += 1
        assert count
        return iter([k for (d, k) in list(self.store) if d == self.db
                     and fnmatch.fnmatch(k, match)])

    def keys(self, pattern):  # pragma: no cover - 不应被调用
        raise AssertionError("KEYS must not be used")

    def delete(self, *ks):
        n = 0
        for k in ks:
            n += self.store.pop((self.db, k), None) is not None
        return n

    def close(self):
        self.closed = True


def _redis_ctx():
    ctx = ExecutionContext()
    store: dict = {}
    made: list = []

    def factory(ip, port, pw, db):
        c = _FakeRedis(db, store)
        made.append(c)
        return c

    ctx.redis_factory = factory
    return ctx, made


def test_redis_one_client_per_db_and_reuse():
    ctx, made = _redis_ctx()
    rd.connect_redis(ctx, alias="r")
    rd.set_redis_string(ctx, alias="r", redisKey="k", redisValue="0", dbIndex="0")
    rd.set_redis_string(ctx, alias="r", redisKey="k", redisValue="3", dbIndex="3")
    rd.set_redis_string(ctx, alias="r", redisKey="k2", redisValue="3b", dbIndex="3")
    assert [c.db for c in made] == [0, 3]  # db3 只建一次
    assert rd.get_redis_val(ctx, alias="r", redisKey="k", redisValue="v", dbIndex="3") == {"v": "3"}
    assert rd.get_redis_val(ctx, alias="r", redisKey="k", redisValue="v", dbIndex="0") == {"v": "0"}


def test_redis_fuzzy_delete_uses_scan():
    ctx, made = _redis_ctx()
    rd.connect_redis(ctx, alias="r")
    for k in ("a:1", "a:2", "b:1"):
        rd.set_redis_string(ctx, alias="r", redisKey=k, redisValue="x", dbIndex="2")
    res = rd.delete_redis_key_with_result(ctx, alias="r", dbIndex="2", redisKey="a:*",
                                          delMode="模糊匹配", result="n")
    assert res == {"n": 2}
    rd.verify_keys_num(ctx, alias="r", dbIndex="2", redisKey="*", num="1")
    assert made[-1].scans >= 2


def test_redis_errors_propagate():
    ctx, _ = _redis_ctx()
    rd.connect_redis(ctx, alias="r")

    def boom(ip, port, pw, db):
        raise RuntimeError("refused")

    ctx.redis_factory = boom
    with pytest.raises(KeywordError, match="db5"):
        rd.get_redis_val(ctx, alias="r", redisKey="k", redisValue="v", dbIndex="5")
    with pytest.raises(KeywordError, match="dbIndex"):
        rd.get_redis_val(ctx, alias="r", redisKey="k", redisValue="v", dbIndex="abc")

    # 外部注入、仅能 SELECT 的客户端：SELECT 失败必须上报
    bad = MagicMock()
    bad.select.side_effect = RuntimeError("ERR invalid DB index")
    ctx.redis["inj"] = bad
    with pytest.raises(KeywordError, match="SELECT"):
        rd.get_redis_val(ctx, alias="inj", redisKey="k", redisValue="v", dbIndex="9")


def test_redis_reconnect_and_quit_close_old_clients():
    ctx, made = _redis_ctx()
    rd.connect_redis(ctx, alias="r")
    rd.set_redis_string(ctx, alias="r", redisKey="k", redisValue="1", dbIndex="4")
    rd.connect_redis(ctx, alias="r")
    assert made[0].closed and made[1].closed and not made[2].closed
    rd.quit_redis(ctx, alias="r")
    assert made[2].closed


# ------------------------------------------------------------------ ssh

class _Chan:
    def __init__(self, out=b"", err=b"", code=0, never_exit=False):
        self._out, self._err, self.code = out, err, code
        self.never_exit = never_exit
        self.closed = False

    def recv_ready(self):
        return bool(self._out)

    def recv(self, n):
        d, self._out = self._out, b""
        return d

    def recv_stderr_ready(self):
        return bool(self._err)

    def recv_stderr(self, n):
        d, self._err = self._err, b""
        return d

    def exit_status_ready(self):
        return not self.never_exit

    def recv_exit_status(self):
        return self.code

    def close(self):
        self.closed = True


class _Stream:
    def __init__(self, chan):
        self.channel = chan


class _SshClient:
    def __init__(self, chan):
        self.chan = chan
        self.timeouts = []
        self.closed = False

    def exec_command(self, cmd, timeout=None):
        self.timeouts.append(timeout)
        return None, _Stream(self.chan), _Stream(self.chan)

    def close(self):
        self.closed = True


def test_ssh_run_returns_stdout_and_passes_timeout():
    cli = _SshClient(_Chan(out="héllo".encode(), code=0))
    assert ssh_mod._run(cli, "echo", timeout=7) == "héllo"
    assert cli.timeouts == [7]


def test_ssh_nonzero_exit_raises_with_stderr_unless_ignored():
    cli = _SshClient(_Chan(out=b"partial", err=b"bad thing", code=2))
    with pytest.raises(KeywordError, match="bad thing"):
        ssh_mod._run(cli, "false")
    cli = _SshClient(_Chan(out=b"partial", err=b"bad thing", code=2))
    assert ssh_mod._run(cli, "false", ignore_exit_code=True) == "partial"


def test_ssh_timeout_closes_channel():
    chan = _Chan(never_exit=True)
    with pytest.raises(KeywordError, match="超时"):
        ssh_mod._run(_SshClient(chan), "sleep 99", timeout=0.1)
    assert chan.closed


def test_ssh_cancel_checkpoint(monkeypatch):
    import autopilot.engine.interrupt as intr
    monkeypatch.setattr(intr, "flow_checkpoint", lambda ctx: True)
    chan = _Chan(never_exit=True)
    with pytest.raises(KeywordError, match="取消"):
        ssh_mod._run(_SshClient(chan), "sleep 99", timeout=30, ctx=object())
    assert chan.closed


def test_ssh_connect_timeouts_and_reopen_closes_old(monkeypatch):
    connects = []

    class _Paramiko(MagicMock):
        pass

    class FakeClient:
        def __init__(self):
            self.closed = False

        def load_system_host_keys(self):
            pass

        def set_missing_host_key_policy(self, p):
            pass

        def connect(self, *a, **kw):
            connects.append(kw)

        def close(self):
            self.closed = True

    fake = MagicMock()
    fake.SSHClient = FakeClient
    fake.BadHostKeyException = type("B", (Exception,), {})
    fake.SSHException = type("S", (Exception,), {})
    monkeypatch.setitem(sys.modules, "paramiko", fake)
    monkeypatch.setenv("AP_SSH_CONNECT_TIMEOUT", "9")
    ctx = ExecutionContext()
    ssh_mod.connect_ssh(ctx, alias="s", IP="h", user="u", passwd="p", allow_unknown_host="1")
    assert connects[0]["timeout"] == connects[0]["banner_timeout"] \
        == connects[0]["auth_timeout"] == 9.0
    first = ctx.ssh["s"]
    ssh_mod.connect_ssh(ctx, alias="s", IP="h", user="u", passwd="p",
                        allow_unknown_host="1", timeout="3")
    assert first.closed and not ctx.ssh["s"].closed
    assert connects[1]["timeout"] == 3.0


# ------------------------------------------------------------------ database

def test_database_reopen_closes_previous_connection():
    ctx = ExecutionContext()
    db_mod.database_open(ctx, alias="d", type="sqlite", url=":memory:")
    first = ctx.db["d"]
    closed = []
    orig = first.close
    first.close = lambda: (closed.append(1), orig())[1]
    db_mod.database_open(ctx, alias="d", type="sqlite", url=":memory:")
    assert closed == [1] and ctx.db["d"] is not first
    db_mod.database_close(ctx, alias="d")
