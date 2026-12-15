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


class _Clock:
    """_sleep 이 부를 때마다 시계를 그만큼 앞으로 — 실제로 기다리지 않는다."""
    def __init__(self):
        self.t, self.slept = 0.0, []

    def sleep(self, sec):
        self.slept.append(sec)
        self.t += sec

    def clock(self):
        return self.t


def _auto(monkeypatch, seq, built=None):
    """dbx_loads 가 seq 의 (loads, now) 를 차례로 돌려준다. 마지막 것은 되풀이."""
    c = _Clock()
    items = list(seq)
    calls = {"n": 0, "build": 0}

    def loads():
        i = min(calls["n"], len(items) - 1)
        calls["n"] += 1
        return items[i]

    def build(p):
        import os
        assert not os.path.exists(p), "다시 읽을 때 앞 판을 지우지 않음(실제 duckdb 는 같은 표를 못 만든다)"
        open(p, "wb").close()
        calls["build"] += 1
        if built:
            built(calls)
        return {"row_counts": {}, "data_as_of": T0.isoformat(), "ingested_max": {}}

    monkeypatch.setattr(lu.dbx, "_service_principal_credentials", lambda: ("a", "b", "t"))
    monkeypatch.setattr(lu, "_bucket", lambda: (None, "b"))
    monkeypatch.setattr(lu, "_previous", lambda s3, b: _prev(_loads()))
    monkeypatch.setattr(lu, "dbx_loads", loads)
    monkeypatch.setattr(lu, "build", build)
    monkeypatch.setattr(lu, "_check_shrink", lambda prev, counts: (_ for _ in ()).throw(SystemExit("올리기 단계까지 옴")))
    monkeypatch.setattr(lu, "_sleep", c.sleep)
    monkeypatch.setattr(lu, "_clock", c.clock)
    return c, calls


def test_no_new_load_exits_10_without_reading(monkeypatch):
    c, calls = _auto(monkeypatch, [(_loads(), T0 + timedelta(minutes=30))])
    assert lu.main(auto=True) == 10
    assert calls["build"] == 0 and c.slept == []


def test_waits_while_loading_then_reads(monkeypatch):
    """적재 중(가장 새 적재 3분 전)이면 다음 회차로 미루지 않고 기다렸다가, 조용해지면 그 회차에서 읽는다."""
    L1 = _loads(lims_dbo_cm_item_info=T0 + timedelta(hours=2))                       # 16:18 쯤 첫 표
    L2 = _loads(lims_dbo_cm_item_info=T0 + timedelta(hours=2),
                lims_dbo_test_testitem_result=T0 + timedelta(hours=2, minutes=5))    # 몇 분 뒤 다음 표
    end = T0 + timedelta(hours=2, minutes=5)
    seq = [(L1, T0 + timedelta(hours=2, minutes=3)),
           (L2, end + timedelta(minutes=1)),
           (L2, end + timedelta(minutes=lu.QUIET_MIN - 1)),   # 아직
           (L2, end + timedelta(minutes=lu.QUIET_MIN)),       # 꼭 QUIET_MIN — 조용해짐 → 읽기
           (L2, end + timedelta(minutes=lu.QUIET_MIN + 3))]   # 읽은 뒤 확인: 같음
    c, calls = _auto(monkeypatch, seq)
    with pytest.raises(SystemExit, match="올리기"):
        lu.main(auto=True)
    assert calls["build"] == 1 and len(c.slept) == 3


def test_gives_up_after_wait_max(monkeypatch):
    newer = _loads(lims_dbo_test_order_result=T0 + timedelta(hours=2))
    c, calls = _auto(monkeypatch, [(newer, T0 + timedelta(hours=2, minutes=1))])   # 늘 1분 전 — 끝나지 않음
    assert lu.main(auto=True) == 11
    assert calls["build"] == 0 and sum(c.slept) <= lu.WAIT_MAX_MIN * 60


def test_sub_second_times_do_not_make_the_same_load_new():
    """Databricks 시각에 초 아래 자리가 있어도 같은 적재를 다시 올리지 않는다(2026-12-15 실측: 매번 다시 올림)."""
    fine = _loads(**{t: T0.replace(microsecond=123456) for t in lu.snap.COLUMNS})
    secs = {"ingested_max": {t: T0.isoformat(timespec="seconds") for t in lu.snap.COLUMNS}}   # 예전 머리표
    assert lu.new_load(secs, fine) == []
    full = {"ingested_max": {t: m.isoformat() for t, m in fine.items()}}                     # 새 머리표
    assert lu.new_load(full, fine) == []


def test_loads_changed_while_reading_waits_and_reads_again(monkeypatch):
    """읽는 동안 새 적재가 들어오면 그 판은 올리지 않고, 적재가 끝나길 기다렸다가 다시 읽는다."""
    A = _loads(lims_dbo_test_order_result=T0 + timedelta(hours=2))
    B = _loads(lims_dbo_test_order_result=T0 + timedelta(hours=4))
    seq = [(A, T0 + timedelta(hours=3)),          # 점검: 끝난 적재 A
           (B, T0 + timedelta(hours=4, minutes=2)),   # 읽은 뒤: B 로 바뀜
           (B, T0 + timedelta(hours=4, minutes=2)),   # 다시 기다림: 아직 적재 중
           (B, T0 + timedelta(hours=4, minutes=lu.QUIET_MIN + 1)),  # 조용해짐 → 다시 읽기
           (B, T0 + timedelta(hours=4, minutes=lu.QUIET_MIN + 4))]  # 읽은 뒤: 같음
    c, calls = _auto(monkeypatch, seq)
    with pytest.raises(SystemExit, match="올리기"):
        lu.main(auto=True)
    assert calls["build"] == 2 and len(c.slept) == 1


def test_loads_keep_changing_gives_up(monkeypatch):
    n = {"i": 0}

    def ever_new():
        n["i"] += 1
        t = T0 + timedelta(hours=n["i"])
        return _loads(lims_dbo_test_order_result=t), t + timedelta(minutes=20)

    _auto(monkeypatch, [(None, None)])
    monkeypatch.setattr(lu, "dbx_loads", ever_new)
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


def test_whole_run_stays_within_run_max(monkeypatch):
    """읽을 때마다 적재가 바뀌고 읽기가 20분씩 걸려도, 회차 마감(RUN_MAX_MIN)이 모자라면 다시 읽지 않고 11."""
    c, calls = _auto(monkeypatch, [(None, None)])
    n = {"i": 0}

    def ever_new():
        n["i"] += 1
        t = T0 + timedelta(hours=n["i"])
        return _loads(lims_dbo_test_order_result=t), t + timedelta(minutes=lu.QUIET_MIN + 5)

    def slow_build(p):
        calls["build"] += 1
        c.t += 20 * 60
        return {"row_counts": {}, "data_as_of": T0.isoformat(), "ingested_max": {}}

    monkeypatch.setattr(lu, "dbx_loads", ever_new)
    monkeypatch.setattr(lu, "build", slow_build)
    assert lu.main(auto=True) == 11
    assert calls["build"] == 2 and c.t <= lu.RUN_MAX_MIN * 60


def test_slow_query_is_not_a_clock_error(monkeypatch):
    """질의가 20분 걸려도(current_timestamp 는 시작 시각) 시간대 오류로 보지 않는다."""
    now = datetime.now(lu.KST)
    start = now - timedelta(minutes=20)
    utc_text = lambda t: t.astimezone(lu.timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")
    rows = [{"t": t, "m": utc_text(start - timedelta(hours=1)), "now": utc_text(start)} for t in lu.snap.COLUMNS]
    real = lu.datetime
    seq = [start, now]

    class _DT(real):
        @classmethod
        def now(cls, tz=None):
            return seq.pop(0) if seq else now

    monkeypatch.setattr(lu, "datetime", _DT)
    monkeypatch.setattr(lu.dbx, "query", lambda sql: rows)
    loads, got = lu.dbx_loads()
    assert len(loads) == len(lu.snap.COLUMNS)
