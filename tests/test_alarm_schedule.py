# -*- coding: utf-8 -*-
"""알람 재시도·새 업로드 감지·과거 재판정 제외."""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

import oot_fake_rows as F

CRIT = "관리이탈 (±3σ 초과)"


def _at(monkeypatch, oot_alarm, hh, mm):
    monkeypatch.setattr(oot_alarm.kst, "now", lambda: datetime(2026, 11, 12, hh, mm))


@pytest.mark.parametrize("hh,mm,retry", [(7, 31, True), (21, 29, True), (21, 30, True), (21, 31, False), (23, 0, False)])
def test_retry_until_22(monkeypatch, hh, mm, retry):
    import oot_alarm
    _at(monkeypatch, oot_alarm, hh, mm)
    monkeypatch.setattr(oot_alarm, "_log", lambda *_: None)
    monkeypatch.setattr(oot_alarm, "_seconds_until_daily", lambda dt: 86400.0)
    nxt = oot_alarm._next_after_attempt(False, "07:31", 1000.0)
    assert nxt == (1000.0 + oot_alarm.RETRY_SEC if retry else 1000.0 + 86400.0)


def test_done_waits_for_tomorrow(monkeypatch):
    import oot_alarm
    monkeypatch.setattr(oot_alarm, "_seconds_until_daily", lambda dt: 86400.0)
    assert oot_alarm._next_after_attempt(True, "07:31", 1000.0) == 87400.0


def test_stale_data_does_not_check(monkeypatch):
    import oot_alarm
    ran, released = [], []
    monkeypatch.setattr(oot_alarm, "_data_fresh", lambda: False)
    monkeypatch.setattr(oot_alarm, "check_once", lambda: ran.append(1) or True)
    monkeypatch.setattr(oot_alarm.lims_snapshot, "release", lambda: released.append(1))
    assert oot_alarm._attempt() is False
    assert ran == [] and released == [1]


def test_fresh_data_checks(monkeypatch):
    import oot_alarm
    monkeypatch.setattr(oot_alarm, "_data_fresh", lambda: True)
    monkeypatch.setattr(oot_alarm, "check_once", lambda: True)
    assert oot_alarm._attempt() is True


@pytest.mark.parametrize("seen,as_of,want", [
    (None, "2026-11-11T14:09:44+09:00", True),
    ("2026-11-11T12:09:11+09:00", "2026-11-11T14:09:44+09:00", True),
    ("2026-11-11T14:09:44+09:00", "2026-11-11T14:09:44+09:00", False),
    ("2026-11-11T15:00:00+09:00", "2026-11-11T14:09:44+09:00", False),
])
def test_new_upload_detected_by_data_time(monkeypatch, seen, as_of, want):
    import oot_alarm
    monkeypatch.setattr(oot_alarm.lims_snapshot, "latest_meta", lambda: {"data_as_of": as_of})
    assert (oot_alarm._new_upload_as_of(seen) == as_of) is want


def test_no_upload(monkeypatch):
    import oot_alarm
    monkeypatch.setattr(oot_alarm.lims_snapshot, "latest_meta", lambda: None)
    assert oot_alarm._new_upload_as_of(None) is None


def test_stale_upload_is_marked_seen_without_check(monkeypatch):
    import oot_alarm
    ran = []
    monkeypatch.setattr(oot_alarm, "_data_fresh", lambda: False)
    monkeypatch.setattr(oot_alarm, "check_once", lambda: ran.append(1))
    monkeypatch.setattr(oot_alarm.lims_snapshot, "release", lambda: None)
    assert oot_alarm._check_upload() is True and ran == []


def test_upload_read_failure_retries(monkeypatch):
    import oot_alarm

    def boom():
        raise RuntimeError("x")
    monkeypatch.setattr(oot_alarm, "_data_fresh", boom)
    monkeypatch.setattr(oot_alarm, "_log", lambda *_: None)
    monkeypatch.setattr(oot_alarm.lims_snapshot, "release", lambda: None)
    assert oot_alarm._check_upload() is False


def kst_today():
    import kst
    return kst.now().date()


class _Stop(Exception):
    pass


def _main_once(monkeypatch, oot_alarm, schedule):
    """주 반복을 한 바퀴만 돌린다."""
    import sys
    import threading

    def stop(_):
        raise _Stop
    monkeypatch.delenv("OOT_ALARM_OFF", raising=False)
    monkeypatch.setattr(sys, "argv", ["oot_alarm.py"])
    monkeypatch.setattr(threading.Thread, "start", lambda self: None)
    monkeypatch.setattr(oot_alarm.time, "sleep", stop)
    monkeypatch.setattr(oot_alarm, "_log", lambda *_: None)
    monkeypatch.setattr(oot_alarm, "_beat", lambda: None)
    monkeypatch.setattr(oot_alarm, "BOOT_DELAY_SEC", -1)
    monkeypatch.setattr(oot_alarm.oot_mail, "load_config", lambda **kw: {"schedule": schedule})
    with pytest.raises(_Stop):
        oot_alarm.main()


@pytest.mark.parametrize("ok,saved", [(True, ["2026-11-11T14:09:44+09:00"]), (False, [])])
def test_main_checks_new_upload_and_records_only_when_handled(monkeypatch, ok, saved):
    import oot_alarm
    got, checked = [], []
    monkeypatch.setattr(oot_alarm, "_load_seen", lambda: (True, None))
    monkeypatch.setattr(oot_alarm, "_new_upload_as_of", lambda seen: "2026-11-11T14:09:44+09:00")
    monkeypatch.setattr(oot_alarm, "_check_upload", lambda: checked.append(1) or ok)
    monkeypatch.setattr(oot_alarm, "_save_seen", got.append)
    monkeypatch.setattr(oot_alarm, "_seconds_until_daily", lambda dt: 86400.0)
    _main_once(monkeypatch, oot_alarm, {"mode": "daily", "daily_time": "07:31"})
    assert checked == [1] and got == saved


def test_main_skips_upload_check_when_seen_file_unreadable(monkeypatch):
    import oot_alarm
    monkeypatch.setattr(oot_alarm, "_load_seen", lambda: (False, None))
    monkeypatch.setattr(oot_alarm, "_new_upload_as_of", lambda seen: pytest.fail("읽지 못했는데 점검함"))
    monkeypatch.setattr(oot_alarm, "_seconds_until_daily", lambda dt: 86400.0)
    _main_once(monkeypatch, oot_alarm, {"mode": "daily", "daily_time": "07:31"})


def test_main_daily_failure_uses_retry_schedule(monkeypatch):
    import oot_alarm
    seen = []
    monkeypatch.setattr(oot_alarm, "_seconds_until_daily", lambda dt: 0.0)
    monkeypatch.setattr(oot_alarm, "_attempt", lambda: False)
    monkeypatch.setattr(oot_alarm, "_next_after_attempt", lambda done, dt, ts: seen.append(done) or ts + 1800)
    monkeypatch.setattr(oot_alarm, "_load_seen", lambda: (True, None))
    monkeypatch.setattr(oot_alarm, "_new_upload_as_of", lambda s: None)
    _main_once(monkeypatch, oot_alarm, {"mode": "daily", "daily_time": "07:31"})
    assert seen == [False]


def test_main_upload_failure_waits_with_same_limit(monkeypatch):
    import oot_alarm
    import sys
    import threading
    calls, waits = [], []
    ticks = iter([None, None, _Stop])

    def sleep(_):
        t = next(ticks)
        if t:
            raise t
    monkeypatch.delenv("OOT_ALARM_OFF", raising=False)
    monkeypatch.setattr(sys, "argv", ["oot_alarm.py"])
    monkeypatch.setattr(threading.Thread, "start", lambda self: None)
    monkeypatch.setattr(oot_alarm.time, "sleep", sleep)
    monkeypatch.setattr(oot_alarm, "_log", lambda *_: None)
    monkeypatch.setattr(oot_alarm, "_beat", lambda: None)
    monkeypatch.setattr(oot_alarm, "BOOT_DELAY_SEC", -1)
    monkeypatch.setattr(oot_alarm.oot_mail, "load_config", lambda **kw: {"schedule": {"mode": "daily", "daily_time": "07:31"}})
    monkeypatch.setattr(oot_alarm, "_seconds_until_daily", lambda dt: 86400.0)
    monkeypatch.setattr(oot_alarm, "_load_seen", lambda: (True, None))
    monkeypatch.setattr(oot_alarm, "_new_upload_as_of", lambda s: "2026-11-11T14:09:44+09:00")
    monkeypatch.setattr(oot_alarm, "_check_upload", lambda: calls.append(1) or False)
    monkeypatch.setattr(oot_alarm, "_next_after_attempt", lambda done, dt, ts: waits.append(done) or ts + 1800)
    with pytest.raises(_Stop):
        oot_alarm.main()
    assert calls == [1] and waits == [False]      # 세 바퀴 돌아도 대기 시각 전에는 다시 보지 않는다


def test_main_remembers_seen_upload_in_memory(monkeypatch):
    import oot_alarm
    import sys
    import threading
    calls, seen_args = [], []
    ticks = iter([None, _Stop])

    def sleep(_):
        t = next(ticks)
        if t:
            raise t
    monkeypatch.delenv("OOT_ALARM_OFF", raising=False)
    monkeypatch.setattr(sys, "argv", ["oot_alarm.py"])
    monkeypatch.setattr(threading.Thread, "start", lambda self: None)
    monkeypatch.setattr(oot_alarm.time, "sleep", sleep)
    monkeypatch.setattr(oot_alarm, "_log", lambda *_: None)
    monkeypatch.setattr(oot_alarm, "_beat", lambda: None)
    monkeypatch.setattr(oot_alarm, "BOOT_DELAY_SEC", -1)
    monkeypatch.setattr(oot_alarm.oot_mail, "load_config", lambda **kw: {"schedule": {"mode": "daily", "daily_time": "07:31"}})
    monkeypatch.setattr(oot_alarm, "_seconds_until_daily", lambda dt: 86400.0)
    monkeypatch.setattr(oot_alarm, "_load_seen", lambda: (True, None))
    monkeypatch.setattr(oot_alarm, "_new_upload_as_of", lambda s: seen_args.append(s) or ("A" if s is None else None))
    monkeypatch.setattr(oot_alarm, "_check_upload", lambda: calls.append(1) or True)
    monkeypatch.setattr(oot_alarm, "_save_seen", lambda v: None)
    with pytest.raises(_Stop):
        oot_alarm.main()
    assert calls == [1] and seen_args == [None, "A"]


def test_main_survives_broken_seen_file(monkeypatch):
    import oot_alarm

    def boom():
        raise AttributeError("x")
    monkeypatch.setattr(oot_alarm, "_load_seen", boom)
    monkeypatch.setattr(oot_alarm, "_seconds_until_daily", lambda dt: 86400.0)
    _main_once(monkeypatch, oot_alarm, {"mode": "daily", "daily_time": "07:31"})   # _Stop 까지 죽지 않음


def test_main_never_disables_snapshot(monkeypatch):
    import oot_alarm
    called = []
    monkeypatch.setattr(oot_alarm.lims_snapshot, "disable", lambda: called.append(1))
    monkeypatch.setattr(oot_alarm, "_load_seen", lambda: (True, None))
    monkeypatch.setattr(oot_alarm, "_new_upload_as_of", lambda s: None)
    monkeypatch.setattr(oot_alarm, "_seconds_until_daily", lambda dt: 86400.0)
    _main_once(monkeypatch, oot_alarm, {"mode": "daily", "daily_time": "07:31"})
    assert not called


def test_config_read_failure_keeps_schedule(monkeypatch):
    import oot_alarm
    import sys
    import threading
    resets = []
    ticks = iter([None, _Stop])
    reads = iter([{"schedule": {"mode": "daily", "daily_time": "07:31"}}] * 2 + [RuntimeError("x")] * 5)

    def sleep(_):
        t = next(ticks)
        if t:
            raise t

    def cfg(**kw):
        v = next(reads)
        if isinstance(v, Exception):
            raise v
        return v
    monkeypatch.delenv("OOT_ALARM_OFF", raising=False)
    monkeypatch.setattr(sys, "argv", ["oot_alarm.py"])
    monkeypatch.setattr(threading.Thread, "start", lambda self: None)
    monkeypatch.setattr(oot_alarm.time, "sleep", sleep)
    monkeypatch.setattr(oot_alarm, "_log", lambda *_: None)
    monkeypatch.setattr(oot_alarm, "_beat", lambda: None)
    monkeypatch.setattr(oot_alarm, "BOOT_DELAY_SEC", 3600)
    monkeypatch.setattr(oot_alarm.oot_mail, "load_config", cfg)
    monkeypatch.setattr(oot_alarm, "_seconds_until_daily", lambda dt: resets.append(dt) or 86400.0)
    with pytest.raises(_Stop):
        oot_alarm.main()
    assert resets == ["07:31"]                    # 읽기 실패를 일정 변경으로 보지 않는다


def _fresh_rows(ts):
    import oot_export
    return [{"T": t, "M": ts} for t in oot_export._TABLES]


def test_data_fresh_requires_today_load(monkeypatch):
    import oot_alarm
    import oot_export
    from datetime import timezone
    monkeypatch.setattr(oot_alarm, "_log", lambda *_: None)
    monkeypatch.setattr(oot_export, "now_utc", lambda: datetime(2026, 11, 11, 3, 0, tzinfo=timezone.utc))   # 12:00 KST
    monkeypatch.setattr(oot_alarm.core.dbx, "query", lambda sql, params=None: _fresh_rows("2026-11-10T19:00:00Z"))  # 04:00 KST
    assert oot_alarm._data_fresh() is True
    monkeypatch.setattr(oot_alarm.core.dbx, "query", lambda sql, params=None: _fresh_rows("2026-11-10T17:00:00Z"))  # 02:00 KST
    assert oot_alarm._data_fresh() is False


def test_check_upload_releases_snapshot(monkeypatch):
    import oot_alarm
    released = []
    monkeypatch.setattr(oot_alarm, "_data_fresh", lambda: True)
    monkeypatch.setattr(oot_alarm, "check_once", lambda: True)
    monkeypatch.setattr(oot_alarm.lims_snapshot, "release", lambda: released.append(1))
    assert oot_alarm._check_upload() is True and released == [1]


def test_alarm_query_carries_update_date(monkeypatch):
    import kdp_core
    assert "ttr.UPDATE_TIME AS RESULT_UPDATE_TIME" in kdp_core._OOT_CTE_ALARM
    rows = [{"ITEM_CD": F.P1, "ITEM_NM": F.P1_NAME, "LOT_NO": f"L{i}", "BIZPROCESS_NM": F.TT_FIN, "GROUP_NM": "g",
             "TESTITEM_NM": "i", "RULE_VALUE": 100.0 + (i % 3) * 0.1, "RESULT_TEXT": "", "RESULT_YN": "Y",
             "EXCLUDED_REASON": "", "REQUEST_NO": "", "RESULT_UPDATE_TIME": "2026-01-01T00:00:00Z"} for i in range(20)]
    rows.append({**rows[0], "LOT_NO": "BAD", "RULE_VALUE": 200.0, "RESULT_UPDATE_TIME": "2026-11-10T09:30:00Z"})
    seen = []
    monkeypatch.setattr(kdp_core.dbx, "query_iter", lambda sql, params=None: iter(seen.append(sql) or rows))
    out = kdp_core.fetch_oot_rows_for_types([F.TT_FIN])
    assert "RESULT_UPDATE_TIME" in seen[0].rsplit("FROM ruled", 1)[0].rsplit("SELECT", 1)[1]
    assert [o["수정일"] for o in out if o["제조번호"] == "BAD"] == ["2026-11-10"]


def test_interval_mode_also_requires_fresh_data(monkeypatch):
    import oot_alarm
    attempts = []
    monkeypatch.setattr(oot_alarm, "_attempt", lambda: attempts.append(1) or False)
    monkeypatch.setattr(oot_alarm, "check_once", lambda: pytest.fail("신선도 확인 없이 점검함"))
    _main_once(monkeypatch, oot_alarm, {"mode": "interval", "interval_min": 10})
    assert attempts == [1]


@pytest.fixture
def run(tmp_path, monkeypatch):
    import kdp_core
    import oot_alarm
    import oot_mail
    import storage_io
    sent = []
    box = {}
    state = str(tmp_path / "s.json")
    monkeypatch.setattr(oot_alarm, "_mailed", set())
    monkeypatch.setattr(oot_alarm, "_fails", {})
    monkeypatch.setattr(oot_alarm, "BOOTSTRAP_LAST_OK", kst_today())   # 표지 없음 = 기본 7일(첫 배포 시험은 따로)
    monkeypatch.setattr(storage_io, "_s3", None)
    monkeypatch.setattr(oot_alarm, "STATE_PATH", state)
    monkeypatch.setattr(oot_alarm, "LOG_PATH", str(tmp_path / "a.log"))
    monkeypatch.setattr(oot_alarm, "_ensure_internet_before_send", lambda: True)
    monkeypatch.setattr(oot_mail, "load_config", lambda **kw: {
        "enabled": True, "policy": "관리이탈만", "recipient_groups": {F.TT_FIN: ["qa@example.invalid"]}})
    monkeypatch.setattr(oot_mail, "send_oot_alert", lambda recs, **kw: (sent.append((recs, kw)), (True, "ok"))[1])
    monkeypatch.setattr(kdp_core, "fetch_oot_rows_for_types", lambda tts: [dict(c) for c in box["c"]])
    storage_io.write_json(state, [oot_alarm.KEY_MARK, oot_alarm.PARSE_MARK])

    def go(cands):
        box["c"] = cands
        sent.clear()
        assert oot_alarm.check_once() is True
        return [r["제조번호"] for recs, _ in sent for r in recs]
    go.state = lambda: set(storage_io.read_json(state, default=[]))
    go.sent = sent
    go.path = state
    return go


def _cand(lot, updated):
    return {"시험종류": F.TT_FIN, "품목": F.P1_NAME, "품목코드": F.P1, "제조번호": lot, "대분류": "g", "시험항목": "i",
            "LOT결과_0제외": "1", "OOT_구간분류_히트맵": CRIT, "확인_평균": "0", "확인_표준편차": "1", "수정일": updated}


def _days_ago(n):
    import kst
    return (kst.now().date() - timedelta(days=n)).isoformat()


def _stab(lot, req, updated):
    return {**_cand(lot, updated), "시험종류": F.TT_LT, "의뢰번호": req}


def _stab_run(run, monkeypatch):
    import oot_mail
    monkeypatch.setattr(oot_mail, "load_config", lambda **kw: {
        "enabled": True, "policy": "관리이탈만", "recipient_groups": {F.TT_LT: ["qa@example.invalid"]}})


def _req_of(run):
    return [r["의뢰번호"] for recs, _ in run.sent for r in recs]


def test_stability_next_time_point_is_new(run, monkeypatch):
    _stab_run(run, monkeypatch)
    t3 = _stab("S1", "R-3M", _days_ago(1))
    run([t3])
    assert _req_of(run) == ["R-3M"]
    run([t3, _stab("S1", "R-6M", _days_ago(0))])           # 같은 로트·항목·상태의 다음 시점
    assert _req_of(run) == ["R-6M"]
    run([t3, _stab("S1", "R-6M", _days_ago(0))])
    assert run.sent == []


def _v2_state(run, *extra):
    import oot_alarm
    import storage_io
    v2 = "|".join([F.TT_LT, F.P1, "S1", "g", "i", "관리이탈"])
    storage_io.write_json(run.path, [oot_alarm.KEY_MARK, oot_alarm.PARSE_MARK, v2, *extra])
    return v2


def test_stability_migration_mails_only_later_recent_points(run, monkeypatch):
    import oot_alarm
    _stab_run(run, monkeypatch)
    v2 = _v2_state(run)                                     # ee28910 까지: 3개월 시점을 보낸 기록(시점 없는 열쇠)
    pts = [_stab("S1", "R-3M", _days_ago(40)), _stab("S1", "R-6M", _days_ago(2))]
    run(pts)
    assert _req_of(run) == ["R-6M"]                         # 막혀 있던 뒤 시점만
    st = run.state()
    assert oot_alarm.STAB_MARK in st and v2 in st
    assert f"{v2}|R-3M" in st and f"{v2}|R-6M" in st
    run(pts)
    assert run.sent == []                                   # 한 번만


def test_stability_migration_does_not_resend_first_point(run, monkeypatch):
    _stab_run(run, monkeypatch)
    _v2_state(run)
    run([_stab("S1", "R-3M", _days_ago(2)), _stab("S1", "R-6M", _days_ago(1))])
    assert _req_of(run) == ["R-6M"]                         # 가장 이른 시점은 이미 보낸 것으로 본다


def test_stability_migration_old_points_send_nothing(run, monkeypatch):
    _stab_run(run, monkeypatch)
    _v2_state(run)
    run([_stab("S1", "R-3M", _days_ago(90)), _stab("S1", "R-6M", _days_ago(30))])
    assert run.sent == []


def test_stability_migration_runs_once(run, monkeypatch):
    import oot_alarm
    _stab_run(run, monkeypatch)
    _v2_state(run, oot_alarm.STAB_MARK)                     # 이미 옮김 — 옛 열쇠로 다시 막지 않는다
    run([_stab("S1", "R-3M", _days_ago(2))])
    assert _req_of(run) == ["R-3M"]


def test_stability_migration_keeps_held_points(run, monkeypatch):
    import oot_alarm
    import storage_io
    _stab_run(run, monkeypatch)
    v2 = "|".join([F.TT_LT, F.P1, "S1", "g", "i", "관리이탈"])
    storage_io.write_json(run.path, [oot_alarm.KEY_MARK, oot_alarm.PARSE_MARK, oot_alarm.HELD_MARK + v2])
    run([_stab("S1", "R-3M", _days_ago(30))])               # 못 보내 미뤄 둔 건 — 기준일보다 오래돼도 보낸다
    assert _req_of(run) == ["R-3M"]
    assert oot_alarm.HELD_MARK + f"{v2}|R-3M" not in run.state()


def test_stability_send_records_rollback_forms(run, monkeypatch):
    _stab_run(run, monkeypatch)
    run([_stab("S1", "R-3M", _days_ago(0))])
    st = run.state()
    v2 = "|".join([F.TT_LT, F.P1, "S1", "g", "i", "관리이탈"])
    v1 = "|".join([F.TT_LT, F.P1, "S1", "i", "관리이탈"])
    assert {f"{v2}|R-3M", v2, v1} <= st                      # ee28910·a4ef25c 로 되돌려도 다시 안 보냄


def test_non_stability_key_unchanged(run):
    run([_cand("N", _days_ago(0))])
    assert "|".join([F.TT_FIN, F.P1, "N", "g", "i", "관리이탈"]) in run.state()


def test_alarm_rows_carry_request_no_for_stability_only(monkeypatch):
    import kdp_core
    def rows(tt, req):
        base = [{"ITEM_CD": F.P1, "ITEM_NM": F.P1_NAME, "LOT_NO": f"L{i}", "BIZPROCESS_NM": tt, "GROUP_NM": "g",
                 "TESTITEM_NM": "i", "RULE_VALUE": 100.0 + (i % 3) * 0.1, "RESULT_TEXT": "", "RESULT_YN": "Y",
                 "EXCLUDED_REASON": "", "REQUEST_NO": f"Q{i}", "RESULT_UPDATE_TIME": "2026-01-01"} for i in range(20)]
        return base + [{**base[0], "LOT_NO": "BAD", "RULE_VALUE": 200.0, "REQUEST_NO": req}]
    # 안정성은 회귀 잔차 계산이 실패하면 옛 σ 판정으로 내려간다(그때도 의뢰번호를 싣는다).
    monkeypatch.setattr(kdp_core, "stab_resid_points",
                        lambda c, t: (_ for _ in ()).throw(RuntimeError("x")))
    today = kdp_core.kst.now().strftime("%Y-%m-%d")
    for tt, want in ((F.TT_LT, "R-6M"), (F.TT_FIN, "")):
        rr = [{**r, "RESULT_UPDATE_TIME": today} for r in rows(tt, "R-6M")]
        monkeypatch.setattr(kdp_core.dbx, "query_iter", lambda sql, params=None, _r=rr: iter(_r))
        out = kdp_core.fetch_oot_rows_for_types([tt])
        assert [o["의뢰번호"] for o in out if o["제조번호"] == "BAD"] == [want]


def _stab_alarm_rows(tt, updated):
    return [{"ITEM_CD": F.P1, "ITEM_NM": F.P1_NAME, "LOT_NO": "B1", "BIZPROCESS_NM": tt, "GROUP_NM": "g",
             "TESTITEM_NM": "i", "RULE_VALUE": 100.0 - m * 0.1, "RESULT_TEXT": "", "RESULT_YN": "Y",
             "EXCLUDED_REASON": "", "REQUEST_NO": f"R{m}", "RESULT_UPDATE_TIME": updated} for m in (3, 6, 9)]


def test_stability_alarm_uses_regression_residual(monkeypatch):
    """안정성 알림 = 배치 회귀선 잔차(화면과 같은 stab_resid_points). μ 칸에는 '회귀 예측'을 밝혀 적는다."""
    import kdp_core
    today = kdp_core.kst.now().strftime("%Y-%m-%d")
    monkeypatch.setattr(kdp_core.dbx, "query_iter", lambda sql, params=None: iter(_stab_alarm_rows(F.TT_LT, today)))
    pts = [{"batch": "B1", "group": "g", "item": "i", "time": 6.0, "value": 99.4, "pred": 99.9, "z": -3.2,
            "sigma": 0.15, "status": "관리이탈", "req": "R6", "basis": "회귀 잔차"},
           {"batch": "B1", "group": "g", "item": "i", "time": 0.0, "value": 100.0, "pred": 99.9, "z": 2.5,
            "sigma": 0.15, "status": "주의", "req": "", "basis": "회귀 잔차"},           # 0개월 출하시험 점 — 완제품 몫이라 뺀다
           {"batch": "B1", "group": "g", "item": "i", "time": 9.0, "value": 99.1, "pred": 99.1, "z": 0.1,
            "sigma": 0.15, "status": "정상", "req": "R9", "basis": "회귀 잔차"}]
    monkeypatch.setattr(kdp_core, "stab_resid_points", lambda c, t: pts)
    out = kdp_core.fetch_oot_rows_for_types([F.TT_LT])
    assert len(out) == 1
    o = out[0]
    assert (o["의뢰번호"], o["수정일"], o["OOT_구간분류_히트맵"]) == ("R6", today, "관리이탈 (±3σ 초과)")
    assert o["확인_평균"].endswith("(회귀 예측)")


def test_stability_alarm_skips_products_without_recent_update(monkeypatch):
    import kdp_core
    monkeypatch.setattr(kdp_core.dbx, "query_iter",
                        lambda sql, params=None: iter(_stab_alarm_rows(F.TT_LT, "2020-01-01")))
    called = []
    monkeypatch.setattr(kdp_core, "stab_resid_points", lambda c, t: called.append(1) or [])
    assert kdp_core.fetch_oot_rows_for_types([F.TT_LT]) == [] and not called


def test_past_result_not_mailed(run):
    assert run([_cand("OLD", _days_ago(8)), _cand("NEW", _days_ago(0)), _cand("EDGE", _days_ago(7))]) == ["NEW", "EDGE"]


def test_missing_update_date_not_mailed(run):
    assert run([_cand("X", "")]) == []


def test_past_result_mailed_after_lims_update(run):
    assert run([_cand("OLD", _days_ago(400))]) == []
    assert not any("OLD" in k for k in run.state())       # 기록하지 않아 수정되면 다시 대상
    assert run([_cand("OLD", _days_ago(0))]) == ["OLD"]
    assert run([_cand("OLD", _days_ago(0))]) == []         # 한 번만


def test_same_key_uses_latest_update(run):
    assert run([_cand("L", _days_ago(0)), _cand("L", _days_ago(100))]) == ["L"]


def test_same_key_mails_values_of_latest_row(run):
    new, old = _cand("L", _days_ago(0)), _cand("L", _days_ago(100))
    new["LOT결과_0제외"], old["LOT결과_0제외"] = "NEW", "OLD"
    run([new, old])
    assert run.sent[0][0][0]["결과값"] == "NEW"


def _with_last_ok(run, days):
    import oot_alarm
    import storage_io
    storage_io.write_json(run.path, [oot_alarm.KEY_MARK, oot_alarm.PARSE_MARK, f"{oot_alarm.LAST_OK_MARK}{_days_ago(days)}"])


def test_outage_gap_is_not_lost(run):
    _with_last_ok(run, 20)
    assert run([_cand("GAP", _days_ago(15)), _cand("EDGE", _days_ago(21)), _cand("OLD", _days_ago(22))]) == ["GAP", "EDGE"]


def test_recent_last_ok_keeps_seven_days(run):
    _with_last_ok(run, 1)
    assert run([_cand("IN", _days_ago(7)), _cand("OUT", _days_ago(8))]) == ["IN"]


def test_finished_check_records_today(run):
    import oot_alarm
    _with_last_ok(run, 20)
    run([])
    marks = [k for k in run.state() if k.startswith(oot_alarm.LAST_OK_MARK)]
    assert marks == [f"{oot_alarm.LAST_OK_MARK}{_days_ago(0)}"]


def test_state_save_failure_does_not_resend(run, monkeypatch):
    import oot_alarm

    def boom(_):
        raise OSError("x")
    monkeypatch.setattr(oot_alarm, "save_state", boom)
    assert run([_cand("N", _days_ago(0))]) == ["N"]
    assert run([_cand("N", _days_ago(0))]) == []


def _fail_send(monkeypatch, calls):
    import oot_mail
    monkeypatch.setattr(oot_mail, "send_oot_alert", lambda recs, **kw: (calls.append(1), (False, "x"))[1])


def test_send_failure_retries_then_stops_for_the_day(run, monkeypatch):
    import oot_alarm
    import kdp_core
    calls = []
    _fail_send(monkeypatch, calls)
    monkeypatch.setattr(kdp_core, "fetch_oot_rows_for_types", lambda tts: [_cand("N", _days_ago(0))])
    results = [oot_alarm.check_once() for _ in range(5)]
    assert results == [False, False, True, True, True]
    assert len(calls) == oot_alarm.MAX_SEND_FAILS
    assert not any("N" in k and "|" in k for k in run.state() if not k.startswith("#"))   # 보낸 것으로 기록하지 않음
    assert any(k.startswith(oot_alarm.HELD_MARK) for k in run.state())                    # 미뤄 둔 표시만


def test_one_group_failure_does_not_block_others(run, monkeypatch):
    import oot_alarm
    import oot_mail
    import kdp_core
    sent = []
    monkeypatch.setattr(oot_mail, "load_config", lambda **kw: {
        "enabled": True, "policy": "관리이탈만",
        "recipient_groups": {F.TT_FIN: ["a@example.invalid"], F.TT_LT: ["b@example.invalid"]}})
    monkeypatch.setattr(oot_mail, "send_oot_alert", lambda recs, **kw: (
        sent.append(recs[0]["제조번호"]), (recs[0]["시험종류"] != F.TT_FIN, "x"))[1])
    a = _cand("A", _days_ago(0))
    monkeypatch.setattr(kdp_core, "fetch_oot_rows_for_types", lambda tts: [dict(a)])
    for _ in range(oot_alarm.MAX_SEND_FAILS):
        oot_alarm.check_once()
    b = {**_cand("B", _days_ago(0)), "시험종류": F.TT_LT}
    monkeypatch.setattr(kdp_core, "fetch_oot_rows_for_types", lambda tts: [dict(a), dict(b)])
    sent.clear()
    assert oot_alarm.check_once() is True
    assert sent == ["B"]                                   # 막힌 A 는 보내지 않고 B 는 보낸다
    assert f"{oot_alarm.LAST_OK_MARK}{_days_ago(0)}" in run.state()


def test_long_failing_group_keeps_its_backlog(run, monkeypatch):
    import oot_alarm
    import oot_mail
    import kdp_core
    ok = {"v": False}
    sent = []
    monkeypatch.setattr(oot_mail, "send_oot_alert", lambda recs, **kw: (sent.append(recs[0]["제조번호"]), (ok["v"], "x"))[1])
    monkeypatch.setattr(kdp_core, "fetch_oot_rows_for_types", lambda tts: [_cand("A", _days_ago(0))])
    for _ in range(oot_alarm.MAX_SEND_FAILS):
        oot_alarm.check_once()
    import storage_io
    st = run.state()
    assert any(k.startswith(oot_alarm.HELD_MARK) for k in st)
    assert f"{oot_alarm.LAST_OK_MARK}{_days_ago(0)}" in st           # 상한으로 그만둔 날도 표지는 오늘로 감
    # 여러 날 실패가 이어진 뒤 수신자를 고친 상황: 그 건의 수정일은 이제 9일 전이다
    monkeypatch.setattr(oot_alarm, "_fails", {})
    ok["v"] = True
    sent.clear()
    monkeypatch.setattr(kdp_core, "fetch_oot_rows_for_types", lambda tts: [_cand("A", _days_ago(9))])
    assert storage_io.read_json(run.path, default=[])
    assert oot_alarm.check_once() is True
    assert sent == ["A"]
    assert not any(k.startswith(oot_alarm.HELD_MARK) for k in run.state())


def test_first_run_without_mark_uses_bootstrap_date(run, monkeypatch):
    import oot_alarm
    from datetime import date
    monkeypatch.setattr(oot_alarm, "BOOTSTRAP_LAST_OK", date.fromisoformat(_days_ago(20)))
    assert run([_cand("GAP", _days_ago(15)), _cand("OLD", _days_ago(22))]) == ["GAP"]


def test_first_config_read_failure_does_not_crash(monkeypatch):
    import oot_alarm
    import sys
    import threading

    def boom(**kw):
        raise OSError("x")
    monkeypatch.delenv("OOT_ALARM_OFF", raising=False)
    monkeypatch.setattr(sys, "argv", ["oot_alarm.py"])
    monkeypatch.setattr(threading.Thread, "start", lambda self: None)
    monkeypatch.setattr(oot_alarm.time, "sleep", lambda _: (_ for _ in ()).throw(_Stop()))
    monkeypatch.setattr(oot_alarm, "_log", lambda *_: None)
    monkeypatch.setattr(oot_alarm, "_beat", lambda: None)
    monkeypatch.setattr(oot_alarm, "BOOT_DELAY_SEC", 3600)
    monkeypatch.setattr(oot_alarm.oot_mail, "load_config", boom)
    monkeypatch.setattr(oot_alarm, "_seconds_until_daily", lambda dt: 86400.0)
    with pytest.raises(_Stop):
        oot_alarm.main()


def test_upload_not_checked_during_boot_delay(monkeypatch):
    import oot_alarm
    monkeypatch.setattr(oot_alarm, "_new_upload_as_of", lambda s: pytest.fail("기동 유예 중에 업로드 확인"))
    monkeypatch.setattr(oot_alarm, "_load_seen", lambda: pytest.fail("기동 유예 중에 업로드 확인"))
    monkeypatch.setattr(oot_alarm, "_seconds_until_daily", lambda dt: 86400.0)
    import sys
    import threading
    monkeypatch.delenv("OOT_ALARM_OFF", raising=False)
    monkeypatch.setattr(sys, "argv", ["oot_alarm.py"])
    monkeypatch.setattr(threading.Thread, "start", lambda self: None)
    monkeypatch.setattr(oot_alarm.time, "sleep", lambda _: (_ for _ in ()).throw(_Stop()))
    monkeypatch.setattr(oot_alarm, "_log", lambda *_: None)
    monkeypatch.setattr(oot_alarm, "_beat", lambda: None)
    monkeypatch.setattr(oot_alarm.oot_mail, "load_config", lambda **kw: {"schedule": {"mode": "daily", "daily_time": "07:31"}})
    assert oot_alarm.BOOT_DELAY_SEC >= 60
    with pytest.raises(_Stop):
        oot_alarm.main()


def test_once_does_not_disable_snapshot(monkeypatch):
    import oot_alarm
    import sys
    called, ran = [], []
    monkeypatch.delenv("OOT_ALARM_OFF", raising=False)
    monkeypatch.setattr(sys, "argv", ["oot_alarm.py", "--once"])
    monkeypatch.setattr(oot_alarm.lims_snapshot, "disable", lambda: called.append(1))
    monkeypatch.setattr(oot_alarm, "check_once", lambda: ran.append(1) or True)
    oot_alarm.main()
    assert ran == [1] and not called


def test_send_failure_does_not_advance_last_ok(run, monkeypatch):
    import oot_alarm
    import kdp_core
    _with_last_ok(run, 20)
    _fail_send(monkeypatch, [])
    monkeypatch.setattr(kdp_core, "fetch_oot_rows_for_types", lambda tts: [_cand("N", _days_ago(0))])
    assert oot_alarm.check_once() is False
    assert f"{oot_alarm.LAST_OK_MARK}{_days_ago(20)}" in run.state()


def test_lims_failure_returns_false_without_raw_error(run, monkeypatch):
    import oot_alarm
    import kdp_core
    logs = []

    def boom(_):
        raise RuntimeError("SELECT secret_value")
    monkeypatch.setattr(kdp_core, "fetch_oot_rows_for_types", boom)
    monkeypatch.setattr(oot_alarm, "_log", logs.append)
    assert oot_alarm.check_once() is False
    assert not any("secret_value" in m for m in logs)


def test_state_read_failure_returns_false(run, monkeypatch):
    import oot_alarm
    import kdp_core

    def boom():
        raise OSError("x")
    monkeypatch.setattr(kdp_core, "fetch_oot_rows_for_types", lambda tts: [])
    monkeypatch.setattr(oot_alarm, "load_state", boom)
    assert oot_alarm.check_once() is False


def test_subject_marks_snapshot(run, monkeypatch):
    import oot_alarm
    monkeypatch.setattr(oot_alarm.lims_snapshot, "status",
                        lambda: {"source": "snapshot", "data_as_of": "2026-11-11T14:09:44+09:00"})
    run([_cand("N", _days_ago(0))])
    assert "PC 업로드 자료 기준 2026-11-11 14:09" in run.sent[0][1]["subject"]


def test_databricks_subject_unchanged(run):
    run([_cand("N", _days_ago(0))])
    assert "PC 업로드" not in run.sent[0][1]["subject"]


def test_stability_alarm_end_to_end_matches_update_date(monkeypatch):
    """가짜로 바꾸지 않은 stab_resid_points 와 알림 조회 줄이 (대분류·항목·LOT·의뢰번호)로 맞물려 수정일이 붙는다.
    알림 조회 줄 쪽 값에 앞뒤 공백이 있어도 맞는다."""
    import kdp_core
    import pandas as pd
    today = kdp_core.kst.now().strftime("%Y-%m-%d")
    rows = []
    for b in ("B1", "B2", "B3"):
        for m in (0, 3, 6, 9, 12):
            y = 100 - 0.2 * m + {0: 0.02, 3: -0.03, 6: 0.01, 9: 0.03, 12: -0.02}[m]
            if b == "B2" and m == 9:
                y -= 1.5                                        # 이 점만 추세에서 크게 벗어남
            rows.append([b, "i", "g", float(m), y, f"R{b}{m}"])
    df = pd.DataFrame(rows, columns=["제조번호", "시험항목", "대분류", "시점(개월)", "결과값", "의뢰번호"])
    monkeypatch.setattr(kdp_core, "stability_df", lambda c, t: df)
    alarm_rows = [{"ITEM_CD": F.P1, "ITEM_NM": F.P1_NAME, "LOT_NO": f" {r[0]} ", "BIZPROCESS_NM": F.TT_LT,
                   "GROUP_NM": "g ", "TESTITEM_NM": "i", "RULE_VALUE": r[4], "RESULT_TEXT": "", "RESULT_YN": "Y",
                   "EXCLUDED_REASON": "", "REQUEST_NO": r[5], "RESULT_UPDATE_TIME": today} for r in rows]
    monkeypatch.setattr(kdp_core.dbx, "query_iter", lambda sql, params=None: iter(alarm_rows))
    out = kdp_core.fetch_oot_rows_for_types([F.TT_LT])
    hit = [o for o in out if o["제조번호"] == "B2" and o["의뢰번호"] == "RB29"]
    assert hit and hit[0]["수정일"] == today and hit[0]["OOT_구간분류_히트맵"].startswith("관리이탈")
