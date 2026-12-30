"""数据库关键字：事务收尾、轮询可见外部写入、多语句脚本。"""

from __future__ import annotations

import sqlite3

import pytest

from autopilot.keywords.context import ExecutionContext
from autopilot.keywords.data import database as db


def _open(ctx, path):
    db.database_open(ctx, alias="a", type="sqlite", url=str(path))


def test_poll_sees_external_insert(tmp_path, monkeypatch):
    path = tmp_path / "t.db"
    ext = sqlite3.connect(path)
    ext.execute("create table t(id integer)")
    ext.commit()
    ctx = ExecutionContext()
    _open(ctx, path)
    assert db.database_query(ctx, alias="a", sql="select * from t", data_set="ds")["ds"] == []

    calls = {"n": 0}

    def fake_sleep(_s):
        calls["n"] += 1
        ext.execute("insert into t values (1)")
        ext.commit()

    monkeypatch.setattr(db.time, "sleep", fake_sleep)
    rows = db.database_query(ctx, alias="a", sql="select * from t", data_set="ds",
                             maxTimeOut="5")["ds"]
    assert rows == [{"id": 1}] and calls["n"] == 1
    db.database_close(ctx, alias="a")
    ext.close()


def test_alias_usable_after_error(tmp_path):
    ctx = ExecutionContext()
    _open(ctx, tmp_path / "t.db")
    with pytest.raises(Exception):
        db.database_query(ctx, alias="a", sql="select * from missing", data_set="ds")
    db.database_non_query(ctx, alias="a", sql="create table ok(x integer)")
    assert db.database_query(ctx, alias="a", sql="select * from ok", data_set="ds")["ds"] == []
    assert not db._conn(ctx, "a").conn.in_transaction


def test_multi_statement_file(tmp_path):
    f = tmp_path / "s.sql"
    f.write_text("create table m(x integer); insert into m values (1); insert into m values (2);",
                 encoding="utf-8")
    ctx = ExecutionContext()
    _open(ctx, tmp_path / "t.db")
    db.database_non_query_from_file(ctx, alias="a", path=str(f))
    rows = db.database_query(ctx, alias="a", sql="select x from m order by x", data_set="ds")["ds"]
    assert rows == [{"x": 1}, {"x": 2}]
