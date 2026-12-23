"""kernel/ledger.py：账本的纯函数部分（check_entry、line_of、parse）。零 IO；文件读写在 tests/runtime/test_ledger_io.py。"""
import ast
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from pulseloop.kernel import executors as X
from pulseloop.kernel import ledger as L

pytestmark = pytest.mark.fast_contract

ROOT = Path(__file__).resolve().parents[2]
GO = {"backend": "opencode", "model": "opencode-go/deepseek-v4.1-flash"}
NOW = datetime(2026, 10, 18, 12, 0, 0, tzinfo=timezone.utc)
NEED = {"read_only": False, "effort": None}


def charge(at="2026-10-18T11:00:00Z", **kw):
    return {"schema": "pulseloop.ledger/1", "kind": "charge", "at": at, "subscription": "opencode-go", "executor": GO,
            "usage": {"cost": 0.25, "currency": "USD"}, "calls": 1, **kw}


def test_kernel_ledger_module_does_no_io():
    tree = ast.parse((ROOT / "src/pulseloop/kernel/ledger.py").read_text(encoding="utf-8"))
    imported = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    imported |= {n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module and n.level == 0}
    assert not imported & {"os", "fcntl", "pathlib", "asyncio", "subprocess", "time", "shutil", "tempfile", "socket"}
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    assert not names & {"open", "Path"}


# ---------------------------------------------------------------- check_entry

def test_check_entry_points_at_the_field():
    bad = charge()
    del bad["calls"]
    assert any("calls" in e for e in L.check_entry(bad))
    assert any("/usage" in e for e in L.check_entry({**charge(), "usage": {"cost": 1}}))    # cost 缺币种
    assert L.check_entry(charge()) == []


def test_check_entry_rejects_unknown_kind_and_non_objects():
    assert "kind" in L.check_entry({**charge(), "kind": "refund"})[0]
    assert L.check_entry([1]) == ["不是对象"]
    assert L.check_entry({}) != []


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf"), 1e400])
def test_check_entry_rejects_non_finite_numbers_anywhere(bad):
    for e in (charge(usage={"cost": bad, "currency": "USD"}), charge(usage={"tokens": bad}),
              charge(usage={"credits": bad}), {**charge(), "calls": bad},
              {"schema": "pulseloop.ledger/1", "kind": "exhausted", "at": "2026-10-18T11:00:00Z", "subscription": "s",
               "executor": GO, "retry_after_seconds": bad, "message_digest": "sha256:" + "d" * 64}):
        errs = L.check_entry(e)
        assert errs and "有限数" in errs[0], e


def test_line_of_is_canonical_one_line():
    e = charge()
    raw = L.line_of(e)
    assert raw.endswith(b"\n") and raw.count(b"\n") == 1
    assert json.loads(raw) == e
    assert L.line_of({"b": 1, "a": 2}) == b'{"a":2,"b":1}\n'


# ---------------------------------------------------------------- parse

def test_parse_clean_and_empty():
    assert L.parse(b"") == L.LedgerRead([], [])
    got = L.parse(L.line_of(charge()) + L.line_of(charge("2026-10-18T11:05:00Z")))
    assert len(got.entries) == 2 and got.problems == []


def test_parse_torn_tail_even_if_valid_json():
    raw = L.line_of(charge()) + b'{"schema":"pulseloop.ledger/1","kind":"char'
    got = L.parse(raw)
    assert len(got.entries) == 1 and [(q["kind"], q["line"]) for q in got.problems] == [("torn_tail", 2)]
    got = L.parse(L.line_of(charge()) + json.dumps(charge("2026-10-18T11:30:00Z")).encode())
    assert len(got.entries) == 1 and got.problems[0]["kind"] == "torn_tail"


def test_parse_skips_and_reports_bad_lines():
    good1, good2 = charge("2026-10-18T11:01:00Z"), charge("2026-10-18T11:05:00Z")
    raw = L.line_of(good1) + b"not json at all\n" + L.line_of({**charge(), "calls": 0}) + b"[1,2]\n\n   \n" + L.line_of(good2)
    got = L.parse(raw)
    assert got.entries == [good1, good2]
    assert [(q["kind"], q["line"]) for q in got.problems] == [("bad_json", 2), ("invalid", 3), ("invalid", 4)]
    assert "calls" in got.problems[1]["detail"]
    got = L.parse(L.line_of(charge()) + b"\xff\xfe\x00garbage\n")
    assert len(got.entries) == 1 and got.problems[0]["kind"] == "bad_json"


@pytest.mark.parametrize("literal", [b"NaN", b"Infinity", b"-Infinity", b"1e400", b"-1e999"])
def test_parse_reports_non_finite_lines_as_invalid_and_keeps_the_rest(literal):
    bad = (b'{"at":"2026-10-18T11:00:00Z","calls":1,"executor":{"backend":"opencode","model":"opencode-go/x"},'
           b'"kind":"charge","schema":"pulseloop.ledger/1","subscription":"opencode-go","usage":{"cost":' + literal +
           b',"currency":"USD"}}\n')
    good = charge("2026-10-18T11:05:00Z")
    got = L.parse(L.line_of(charge()) + bad + L.line_of(good))
    assert [e["at"] for e in got.entries] == ["2026-10-18T11:00:00Z", "2026-10-18T11:05:00Z"]
    assert [(q["kind"], q["line"]) for q in got.problems] == [("invalid", 2)]
    assert "有限数" in got.problems[0]["detail"] or "NaN" in got.problems[0]["detail"] or "Infinity" in got.problems[0]["detail"]


def test_one_bad_line_does_not_stop_scheduling():
    cfg = json.loads((ROOT / "tests/contracts/examples/executors_config.json").read_text(encoding="utf-8"))
    nan = (b'{"at":"2026-10-18T11:00:00Z","calls":1,"executor":{"backend":"opencode","model":"opencode-go/x"},'
           b'"kind":"charge","schema":"pulseloop.ledger/1","subscription":"opencode-go","usage":{"cost":NaN,"currency":"USD"}}\n')
    raw = nan + b"".join(L.line_of(charge((NOW - timedelta(minutes=i)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                                          usage={"cost": 3.0, "currency": "USD"})) for i in range(1, 5))
    got = L.parse(raw)
    assert len(got.entries) == 4 and got.problems[0]["kind"] == "invalid"
    sel = X.select([GO], cfg, X.fold(got.entries), NOW, NEED)
    assert sel["chosen"] is None and sel["skipped"][0]["detail"] == "opencode-go 5 小时窗口已用 $12.00 / $12"


def test_compact_result_decides_the_same_via_parse():
    cfg = json.loads((ROOT / "tests/contracts/examples/executors_config.json").read_text(encoding="utf-8"))
    es = [charge((NOW - timedelta(days=45, minutes=i)).strftime("%Y-%m-%dT%H:%M:%SZ")) for i in range(50)]
    es += [charge((NOW - timedelta(minutes=i)).strftime("%Y-%m-%dT%H:%M:%SZ"), usage={"cost": 4.0, "currency": "USD"})
           for i in range(1, 4)]
    small = X.compact(es, NOW, X.keep_windows(cfg))
    assert len(es) == 53 and len(small) == 3
    again = L.parse(b"".join(L.line_of(e) for e in small)).entries
    a = X.select([GO], cfg, X.fold(es), NOW, NEED)
    b = X.select([GO], cfg, X.fold(again), NOW, NEED)
    assert a == b and a["chosen"] is None
