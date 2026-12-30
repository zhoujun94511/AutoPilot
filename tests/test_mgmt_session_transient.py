"""管理台会话：仅在明确 401/403 时清会话；网络错误保留令牌。"""
from __future__ import annotations

from autopilot.ui.main_window import mgmt_session as ms


class _Err(RuntimeError):
    def __init__(self, msg="", status_code=0, response=None):
        super().__init__(msg)
        self.status_code = status_code
        self.response = response


class _Resp:
    def __init__(self, code):
        self.status_code = code


def test_is_auth_rejection_only_explicit_status():
    assert ms.is_auth_rejection(_Err("x", 401))
    assert ms.is_auth_rejection(_Err("x", 403))
    assert ms.is_auth_rejection(_Err("x", 0, _Resp(401)))
    assert not ms.is_auth_rejection(_Err("x", 500))
    assert not ms.is_auth_rejection(OSError("connection refused"))
    # 不得靠子串猜测
    assert not ms.is_auth_rejection(_Err("401 unauthorized in text", 0))


class _Console:
    def __init__(self):
        self.lines = []

    def log(self, msg, tag=""):
        self.lines.append(msg)


class _Fake:
    console = _Console()
    _mgmt_http_worker = None

    def __init__(self):
        self.console = _Console()
        self.refreshed = 0

    def _mgmt_refresh_session_ui(self):
        self.refreshed += 1


def _run_probe(monkeypatch, exc):
    cleared = []
    monkeypatch.delenv("AUTOPILOT_SKIP_LOGIN", raising=False)
    monkeypatch.setenv("QT_QPA_PLATFORM", "xcb")
    monkeypatch.setattr(ms.settings, "mc_is_logged_in", lambda: True)
    monkeypatch.setattr(ms.settings, "clear_mc_session", lambda: cleared.append(1))

    class _Worker:
        def __init__(self, fn, parent):
            self.fn = fn

            class _Sig:
                def connect(self, cb):
                    self.cb = cb
            self.done, self.finished = _Sig(), _Sig()
            self.finished.cb = None

        def start(self):
            self.done.cb(exc)
            self.finished.cb and self.finished.cb()

        def deleteLater(self):
            pass

    class _Loop:
        def __init__(self, *_a):
            pass

        def exec(self):
            pass

        def quit(self):
            pass

    monkeypatch.setattr(ms, "MgmtHttpWorker", _Worker)
    monkeypatch.setattr(ms, "QEventLoop", _Loop)
    fake = _Fake()
    # 401 会走到登录弹窗：让其立即取消
    import autopilot.ui.widgets.mgmt_login_gate_dialog as gate

    class _Dlg:
        logged_in = False

        def __init__(self, *_a):
            pass

        def exec(self):
            return 0
    monkeypatch.setattr(gate, "MgmtLoginGateDialog", _Dlg)
    res = ms.MgmtSessionMixin.ensure_ide_login(fake)
    return res, cleared, fake


def test_probe_network_error_keeps_session(monkeypatch):
    res, cleared, fake = _run_probe(monkeypatch, OSError("net down"))
    assert res is True
    assert cleared == []
    assert fake.console.lines


def test_probe_401_clears_session(monkeypatch):
    res, cleared, _ = _run_probe(monkeypatch, _Err("no", 401))
    assert cleared == [1]
    assert res is False


def test_login_failure_keeps_previous_session(monkeypatch):
    cleared = []
    monkeypatch.setattr(ms.settings, "mc_username", lambda: "u")
    monkeypatch.setattr(ms.settings, "mc_password", lambda: "p")
    monkeypatch.setattr(ms.settings, "clear_mc_session", lambda: cleared.append(1))
    monkeypatch.setattr(ms.QMessageBox, "warning", staticmethod(lambda *a, **k: None))

    class _Worker:
        def __init__(self, fn, parent):
            class _Sig:
                def connect(self, cb):
                    self.cb = cb
            self.done, self.finished = _Sig(), _Sig()

        def start(self):
            self.done.cb(OSError("net"))

        def deleteLater(self):
            pass

    class _Loop:
        def __init__(self, *_a):
            pass

        def exec(self):
            pass

        def quit(self):
            pass

    monkeypatch.setattr(ms, "MgmtHttpWorker", _Worker)
    monkeypatch.setattr(ms, "QEventLoop", _Loop)
    monkeypatch.setattr(ms.QTimer, "singleShot", staticmethod(lambda *a, **k: None))

    class _F(_Fake):
        def _drain_run_status_sync(self):
            pass

        def _mgmt_busy_http(self):
            return False
    fake = _F()
    assert ms.MgmtSessionMixin.mgmt_login(fake, quiet_if_fail=False) is False
    assert cleared == []


