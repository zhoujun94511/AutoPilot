"""中间件关键字测试（Kafka/ES/HBase，注入 fake 客户端验证派发与 OUT，无需真实环境）。"""

import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# noinspection PyBroadException
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

import autopilot.keywords  # noqa: F401
from autopilot.keywords.context import ExecutionContext
from autopilot.keywords.registry import REGISTRY
from autopilot.model.testcase import TestCase, Step, ParamValue, Shell
from autopilot.engine import Executor, FaultStrategy


def step(k, **p):
    return Step(k, "", params=[ParamValue(i, v) for i, v in p.items()])


def run(ctx, steps):
    tc = TestCase(name="mw")
    tc.case = Shell("case", steps)
    return Executor(ctx, fault_strategy=FaultStrategy.CONTINUE).run_testcase(tc)


def test_kafka():
    sent = {}

    # noinspection PyMethodMayBeStatic,PyUnusedLocal
    class FakeProducer:
        def send(self, topic, value=None, _partition=None, **_k):
            sent["topic"] = topic
            sent["value"] = value

            class F:
                @staticmethod
                def get(timeout=None): return type("M", (), {"offset": 42})()
            return F()
        def flush(self): pass
        def close(self): pass

    ctx = ExecutionContext()
    ctx.kafka_producer_factory = lambda _hosts: FakeProducer()
    res = run(ctx, [step("produceKafkaMsg", msg="hello", topic="t1", hosts="h:9092")])
    assert "produceKafkaMsg" in REGISTRY
    assert res.counts().get("PASS") == 1, res.results
    assert sent == {"topic": "t1", "value": b"hello"}


def test_es():
    # noinspection PyMethodMayBeStatic,PyUnusedLocal
    class FakeES:
        def search(self, _index=None, _body=None, **_k):
            return {"hits": {"hits": [{"_source": {"msg": "log1"}}], "total": 1}}
    ctx = ExecutionContext()
    ctx.es_factory = lambda _url: FakeES()
    res = run(ctx, [step("es_query_dsl", url="http://es:9200",
                      dsl='{"query":{"match_all":{}}}', result_out_var="r")])
    assert "es_query_dsl" in REGISTRY
    assert res.counts().get("PASS") == 1, res.results
    assert json.loads(ctx.get_var("r"))["hits"]["hits"] == [{"_source": {"msg": "log1"}}]


def test_hbase():
    store = {}

    # noinspection PyMethodMayBeStatic,PyUnusedLocal
    class FakeTable:
        def __init__(self, name): self.name = name
        def put(self, rk, data): store.setdefault(self.name, {}).setdefault(rk, {}).update(data)
        def row(self, rk): return store.get(self.name, {}).get(rk, {})
        def delete(self, rk): store.get(self.name, {}).pop(rk, None)

    # noinspection PyMethodMayBeStatic,PyUnusedLocal
    class FakeConn:
        def table(self, name): return FakeTable(name)
        def tables(self): return [b"t1"]

    ctx = ExecutionContext()
    ctx.hbase_factory = lambda *_a, **_k: FakeConn()
    res = run(ctx, [
        step("hbase_connect", alias="h1", quorum="zk", clientPort="2181"),
        step("hbase_put", alias="h1", tableName="t1", rowKey="r1",
          columnFamily="cf", column="c", value="v1"),
        step("hbase_get", alias="h1", tableName="t1", rowKey="r1", outResult="row"),
    ])
    assert res.counts().get("PASS") == 3, res.results
    assert ctx.get_var("row") == {"cf:c": "v1"}


def main() -> int:
    return pytest.main([__file__])


if __name__ == "__main__":
    raise SystemExit(main())
