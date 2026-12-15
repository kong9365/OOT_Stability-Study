# -*- coding: utf-8 -*-
"""lims_upload --auto 의 '새 적재' 판단(2026-12-15 무인 자동 업로드)."""
from datetime import datetime, timedelta

import pytest

lu = pytest.importorskip("lims_upload")

K = lu.KST
T0 = datetime(2026, 12, 15, 14, 18, tzinfo=K)


def _loads(**over):
    d = {t: T0 for t in lu.snap.COLUMNS}
    d.update(over)
    return d


def _prev(loads):
    return {"ingested_max": {t: m.isoformat(timespec="seconds") for t, m in loads.items()}}


def test_no_new_load_when_every_table_is_already_in_the_copy():
    assert lu.new_load(_prev(_loads()), _loads()) == []


def test_one_table_newer_is_a_new_load():
    t = "lims_dbo_test_testitem_result"
    now = _loads(**{t: T0 + timedelta(hours=2)})
    assert lu.new_load(_prev(_loads()), now) == [t]


def test_table_older_or_equal_is_not_new():
    t = "lims_dbo_cm_item_info"
    assert lu.new_load(_prev(_loads()), _loads(**{t: T0 - timedelta(days=3)})) == []


def test_old_manifest_without_per_table_times_counts_as_new_once():
    assert lu.new_load({"data_as_of": T0.isoformat()}, _loads()) == sorted(lu.snap.COLUMNS)
    assert lu.new_load(None, _loads()) == sorted(lu.snap.COLUMNS)
    bad = _prev(_loads())
    bad["ingested_max"]["lims_dbo_cm_item_info"] = "깨진 값"
    assert lu.new_load(bad, _loads()) == ["lims_dbo_cm_item_info"]


def test_auto_exit_codes(monkeypatch):
    """새 적재 없음 10 · 적재 중 11 — 무거운 읽기(build)를 하지 않는다."""
    monkeypatch.setattr(lu.dbx, "_service_principal_credentials", lambda: ("a", "b", "t"))
    monkeypatch.setattr(lu, "_bucket", lambda: (None, "b"))
    monkeypatch.setattr(lu, "build", lambda p: (_ for _ in ()).throw(AssertionError("읽으면 안 됨")))
    monkeypatch.setattr(lu, "_previous", lambda s3, b: _prev(_loads()))
    monkeypatch.setattr(lu, "dbx_loads", lambda: (_loads(), T0 + timedelta(minutes=30)))
    assert lu.main(auto=True) == 10
    newer = _loads(lims_dbo_test_order_result=T0 + timedelta(hours=2))
    monkeypatch.setattr(lu, "dbx_loads", lambda: (newer, T0 + timedelta(hours=2, minutes=5)))
    assert lu.main(auto=True) == 11


def test_sub_second_times_do_not_make_the_same_load_new():
    """Databricks 시각에 초 아래 자리가 있어도 같은 적재를 다시 올리지 않는다(2026-12-15 실측: 매번 다시 올림)."""
    fine = _loads(**{t: T0.replace(microsecond=123456) for t in lu.snap.COLUMNS})
    secs = {"ingested_max": {t: T0.isoformat(timespec="seconds") for t in lu.snap.COLUMNS}}   # 예전 머리표
    assert lu.new_load(secs, fine) == []
    full = {"ingested_max": {t: m.isoformat() for t, m in fine.items()}}                     # 새 머리표
    assert lu.new_load(full, fine) == []


def test_loads_changed_while_reading_is_not_uploaded(monkeypatch):
    """읽는 동안 새 적재가 시작되면(점검 때와 읽은 뒤 적재 시각이 다르면) 올리지 않고 11."""
    newer = _loads(lims_dbo_test_order_result=T0 + timedelta(hours=2))
    seq = iter([(newer, T0 + timedelta(hours=3)), (_loads(lims_dbo_test_order_result=T0 + timedelta(hours=4)), T0 + timedelta(hours=4))])
    monkeypatch.setattr(lu.dbx, "_service_principal_credentials", lambda: ("a", "b", "t"))
    monkeypatch.setattr(lu, "_bucket", lambda: (None, "b"))
    monkeypatch.setattr(lu, "_previous", lambda s3, b: _prev(_loads()))
    monkeypatch.setattr(lu, "dbx_loads", lambda: next(seq))
    monkeypatch.setattr(lu, "build", lambda p: {"row_counts": {}, "data_as_of": T0.isoformat(), "ingested_max": {}})
    assert lu.main(auto=True) == 11


def test_clock_mismatch_refuses(monkeypatch):
    """Databricks 시각이 PC 시각과 10분 넘게 다르면(세션 시간대가 바뀐 경우) 판단하지 않고 실패."""
    now = datetime.now(lu.KST)
    utc_text = lambda t: t.astimezone(lu.timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")
    rows = [{"t": t, "m": utc_text(now - timedelta(hours=1)), "now": utc_text(now + timedelta(hours=9))} for t in lu.snap.COLUMNS]
    monkeypatch.setattr(lu.dbx, "query", lambda sql: rows)
    with pytest.raises(lu.UploadError):
        lu.dbx_loads()
    rows = [{"t": t, "m": utc_text(now - timedelta(hours=1)), "now": utc_text(now)} for t in lu.snap.COLUMNS]
    loads, got = lu.dbx_loads()
    assert abs((got - now).total_seconds()) < 1 and len(loads) == len(lu.snap.COLUMNS)
