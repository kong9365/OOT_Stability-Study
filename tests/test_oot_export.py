# -*- coding: utf-8 -*-
"""넘김 파일(oot_export) — 같은 계산 · 꼴 · 해시 · 줄 수 · 판 보존 · 저장 자리 · 한 번에 하나 · 하루 한 번."""
from __future__ import annotations

import gzip
import hashlib
import json
import os
from datetime import datetime, timedelta, timezone

import pytest

import oot_fake_rows as F

KST = timezone(timedelta(hours=9))
FRESH_TS = "2026-10-03T18:40:00.000Z"          # = 10-04 03:40 KST (03:37 뒤)
STALE_TS = "2026-10-02T04:15:48.155Z"


def fake_export_query(rows, stamp=FRESH_TS, count_bias=0):
    import oot_export

    def _q(sql, params=None, large=False):
        if sql == oot_export.FRESH_SQL:
            return [{"T": t, "M": stamp} for t in oot_export._TABLES]
        if sql == oot_export.COUNT_SQL:
            n = sum(1 for r in rows if r["BIZPROCESS_NM"] == params["tt"])
            return [{"N": n + count_bias}]
        if sql == oot_export.ROWS_SQL:
            assert large is True
            return [dict(r) for r in rows if r["BIZPROCESS_NM"] == params["tt"]]
        raise AssertionError("모르는 조회문")
    return _q


def at_kst(h, m, day=4):
    return datetime(2026, 10, day, h, m, tzinfo=KST).astimezone(timezone.utc)


def build(rows=None, now=None):
    import oot_export
    q = fake_export_query(rows or F.rule_rows())
    by = {r["T"]: r["M"] for r in q(oot_export.FRESH_SQL)}
    now = now or at_kst(3, 50)
    as_of, fresh = oot_export.freshness(by, now)
    return oot_export.build(q, by, as_of, fresh, now, keep_jsonl=True)


def parse(jsonl: bytes) -> list[dict]:
    return [json.loads(x) for x in jsonl.decode("utf-8").splitlines()]


def test_same_calculation_as_screen(fake_dbx):
    """(가) 넘김 줄의 상태 = 같은 자료로 화면(oot_lot_summary)이 낸 상태."""
    import kdp_core
    lines = parse(build()[0])
    fake_dbx(F.rule_rows())
    for code in (F.P1, F.P2):
        resp = kdp_core.oot_lot_summary(code, F.TT_FIN, None)
        screen = {(l["lot"], it["group"], it["name"], it["val"]): it["status"]
                  for l in resp["lots"] for it in l["items"] + l["normalItems"]}
        mine = {(x["lot_no"], x["group_nm"], x["testitem_nm"], round(float(x["value"]), 4)): x["status"]
                for x in lines if x["item_cd"] == code and x["test_type"] == F.TT_FIN
                and x["lot_blank"] == "N" and x["status"] in ("정상", "주의", "관리이탈", "경향이탈")}
        assert mine == screen
        assert len(screen) >= 48


def test_line_shape_and_order():
    import oot_export
    jsonl, gz, meta = build()
    lines = parse(jsonl)
    assert all(tuple(sorted(x)) == tuple(sorted(oot_export.LINE_FIELDS)) for x in lines)
    assert all(isinstance(v, str) for x in lines for v in x.values())
    assert [oot_export._row_key(x) for x in lines] == sorted(oot_export._row_key(x) for x in lines)
    assert all(list(json.loads(t)) == sorted(json.loads(t)) for t in jsonl.decode().splitlines()[:5])
    by_reason = {}
    for x in lines:
        by_reason.setdefault(x["excluded_reason"], []).append(x)
    # 거짓 0(원문 숫자·저장 0)은 2026-10-22 부터 원문 숫자로 계산에 들어간다 — 뺀 줄 목록에 없다
    assert "거짓 0" not in by_reason
    assert {x["status"] for x in by_reason["재시험 원값(잠정)"]} == {"계산 제외"}
    assert {x["in_calc"] for x in by_reason["재시험 원값(잠정)"]} == {"N"}
    assert {x["status"] for x in by_reason["서식 결과(결정 전)"]} == {"정성"}
    assert any(x["lot_blank"] == "Y" and x["in_calc"] == "Y" for x in lines)   # 빈 제조번호도 평균에 들어감
    assert any(x["rules"] for x in lines if x["status"] == "경향이탈")
    assert any(x["sd_floored"] == "Y" for x in lines)                         # 정수 붕해 — σ 하한
    assert not any(k in json.dumps(meta, ensure_ascii=False) for k in ("TESTER", "EMP", "@"))


def test_hash_and_deterministic():
    jsonl, gz, meta = build()
    jsonl2, gz2, meta2 = build()
    assert jsonl == jsonl2 and gz == gz2
    assert b"\r\n" not in jsonl
    assert meta["export_id"] == hashlib.sha256(jsonl).hexdigest()[:12]
    assert meta["rows_sha256"] == hashlib.sha256(jsonl).hexdigest()
    assert gzip.decompress(gz) == jsonl
    assert meta["gz_sha256"] == hashlib.sha256(gz).hexdigest()


def test_same_rows_in_any_order_give_same_version():
    """조회 줄 순서가 실행마다 달라도(Databricks·DuckDB 병렬 조회) 같은 자료면 같은 판 — 평균·σ 끝자리까지.
    실측 2026-10-05: 같은 오프라인 사본을 두 번 돌려 판 id 가 갈렸고(평균·σ·z 끝자리 8,913줄), 생지황즙 증발잔류물
    두 줄은 z 가 -2.0 ↔ -2.0000000000000355 로 갈려 앱 화면 상태가 정상 ↔ 주의 로 바뀌었다."""
    import random
    import numpy as np
    vals = [99.38, 100.1, 98.7, 101.3, 99.9, 100.7, 98.95, 100.45, 99.15, 101.05]
    sums = set()
    for seed in range(50):                       # 이 시험의 전제 — 이 값들은 더하는 순서마다 평균 끝자리가 갈린다
        v = list(vals)
        random.Random(seed).shuffle(v)
        sums.add(float(np.mean(v)))
    assert len(sums) > 1
    b = F._Builder()
    for i, v in enumerate(vals):
        b.add(code=F.P1, tt=F.TT_FIN, lot=f"23{i + 1:03d}", group="함량", item="순서 시험",
              std="표시량의 95.0 ~ 105.0%", num=str(v), **F._dates(i))
    base = build(b.rows)[0]
    for seed in range(5):
        shuffled = list(b.rows)
        random.Random(seed).shuffle(shuffled)
        assert build(shuffled)[0] == base, seed


def test_counts_and_meta():
    import oot_export
    rows = F.rule_rows()
    jsonl, gz, meta = build(rows)
    assert meta["row_count"] == len(parse(jsonl)) == meta["source_row_count"] == len(rows)
    assert meta["counts_by_test_type"][F.TT_FIN]["rows"] == sum(r["BIZPROCESS_NM"] == F.TT_FIN for r in rows)
    assert meta["counts_by_test_type"]["의약외품(완제품)"] == {"rows": 0, "source_rows": 0}
    assert len(meta["test_types"]) == 7 and len(oot_export.TEST_TYPES) == 7
    assert meta["excluded_counts"] == {"재시험 원값(잠정)": 2, "서식 결과(결정 전)": 1}
    assert meta["schema"] == "oot-export/1" and meta["freshness"] == {"ok": True, "reason": ""}
    assert meta["data_as_of"] == "2026-10-03T18:40:00Z"
    assert meta["app_only_counts"]["trend"] > 0


def test_count_mismatch_stops():
    import oot_export
    q = fake_export_query(F.rule_rows(), count_bias=1)
    with pytest.raises(RuntimeError, match="줄 수"):
        oot_export.build(q, {}, "", {"ok": True, "reason": ""}, at_kst(3, 50))


def test_code_sha_ignores_line_endings(tmp_path):
    import oot_export
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir(), b.mkdir()
    for fn in oot_export.CODE_FILES:
        (a / fn).write_bytes(b"x = 1\ny = 2\n")
        (b / fn).write_bytes(b"x = 1\r\ny = 2\r\n")
    assert oot_export.code_sha256(str(a)) == oot_export.code_sha256(str(b))


def _version(i):
    rows = F.rule_rows()
    rows[0] = dict(rows[0], RULE_VALUE=F.dec(100 + i), RESULT_VALUE_NUMBER=F.dec(100 + i))
    return rows


def test_keep_seven_and_only_own_files(tmp_path):
    import oot_export
    store = oot_export._Folder(str(tmp_path))
    (tmp_path / "oot_alert_config.json").write_text("{}")        # 남의 파일 — 지우면 안 됨
    ids = []
    for i in range(9):
        jsonl, gz, meta = build(_version(i), now=at_kst(3, 50) + timedelta(days=i))
        assert oot_export.save_version(store, meta, gz) is True
        ids.append(meta["export_id"])
    left = sorted(p.name for p in tmp_path.iterdir())
    assert "oot_alert_config.json" in left
    assert sum(n.endswith(".jsonl.gz") for n in left) == 7
    assert not (tmp_path / f"oot_export_{ids[0]}.jsonl.gz").exists()
    assert json.loads((tmp_path / "oot_export_latest.json").read_text("utf-8"))["export_id"] == ids[-1]
    assert [e["export_id"] for e in json.loads((tmp_path / "oot_export_index.json").read_text("utf-8"))] == ids[2:]


def test_same_id_does_not_overwrite_meta(tmp_path):
    import oot_export
    store = oot_export._Folder(str(tmp_path))
    jsonl, gz, meta = build(now=at_kst(3, 50))
    assert oot_export.save_version(store, meta, gz) is True
    first = (tmp_path / f"oot_export_{meta['export_id']}.meta.json").read_bytes()
    jsonl2, gz2, meta2 = build(now=at_kst(3, 50) + timedelta(days=1))   # 같은 자료, 다른 날
    assert meta2["export_id"] == meta["export_id"]
    assert oot_export.save_version(store, meta2, gz2) is False
    assert (tmp_path / f"oot_export_{meta['export_id']}.meta.json").read_bytes() == first


def test_run_once_records_last_attempt(tmp_path):
    import oot_export
    store = oot_export._Folder(str(tmp_path))
    res = oot_export.run_once(store, fake_export_query(F.rule_rows()), now_fn=lambda: at_kst(3, 50))
    assert res["ok"] and res["new_version"] and len(res["export_id"]) == 12
    meta, attempt = oot_export.read_latest(store)
    assert meta["export_id"] == res["export_id"] and meta["storage"] == "folder"
    assert attempt == res
    # 적재가 안 된 채 04:45 를 넘기면 이전 판을 두고 까닭을 남긴다
    stale = oot_export.run_once(store, fake_export_query(_version(1), stamp=STALE_TS), wait_fresh=True,
                                now_fn=lambda: at_kst(4, 50), sleep_fn=lambda s: None)
    assert stale["ok"] is False and "04:45" in stale["reason"]
    meta2, attempt2 = oot_export.read_latest(store)
    assert meta2["export_id"] == res["export_id"] and attempt2 == stale


def test_wait_fresh_retries_until_loaded(tmp_path):
    import oot_export
    store = oot_export._Folder(str(tmp_path))
    clock = {"t": at_kst(3, 45)}
    stamps = [STALE_TS, STALE_TS, FRESH_TS]
    base = fake_export_query(F.rule_rows())

    def q(sql, params=None, large=False):
        if sql == oot_export.FRESH_SQL:
            s = stamps.pop(0) if len(stamps) > 1 else stamps[0]
            return [{"T": t, "M": s} for t in oot_export._TABLES]
        return base(sql, params, large)
    slept = []
    res = oot_export.run_once(store, q, wait_fresh=True, now_fn=lambda: clock["t"],
                              sleep_fn=lambda s: (slept.append(s), clock.update(t=clock["t"] + timedelta(seconds=s))))
    assert res["ok"] and slept == [900, 900]


def test_broken_s3_is_failure_not_disk(tmp_path, monkeypatch):
    import oot_export
    import storage_io
    monkeypatch.setattr(storage_io, "_ENDPOINT", "https://storage.invalid")
    monkeypatch.setattr(storage_io, "_BUCKET", "b")
    monkeypatch.setattr(storage_io, "_s3", None)
    monkeypatch.setattr(storage_io, "_EXPORT_DIR", str(tmp_path / "disk"))
    assert storage_io.export_mode() == "s3-broken"
    res = oot_export.run_once(oot_export._Store(), fake_export_query(F.rule_rows()),
                              now_fn=lambda: at_kst(3, 50))
    assert res["ok"] is False and "S3" in res["reason"]
    assert not (tmp_path / "disk").exists()


def test_storage_names_are_fenced(tmp_path, monkeypatch):
    import storage_io
    monkeypatch.setattr(storage_io, "_s3", None)
    monkeypatch.setattr(storage_io, "_EXPORT_DIR", str(tmp_path))
    storage_io.export_write("oot_export_0123456789ab.meta.json", b"{}")
    assert storage_io.export_read("oot_export_0123456789ab.meta.json") == b"{}"
    for bad in ("../oot_alert_config.json", "oot_alert_config.json", ".oot_alarm_state.json",
                "oot_export_0123456789AB.meta.json", "oot_export_0123456789ab.meta.json/../x", ""):
        with pytest.raises(ValueError):
            storage_io.export_read(bad)
        with pytest.raises(ValueError):
            storage_io.export_delete(bad)
    storage_io.export_delete("oot_export_0123456789ab.meta.json")
    assert storage_io.export_read("oot_export_0123456789ab.meta.json") is None
    assert storage_io._PREFIX == "oot-state/" and storage_io._EXPORT_PREFIX == "oot-export/"


class _FakeProc:
    def __init__(self, *a, **k):
        self.args = a[0]
        self.alive = True

    def poll(self):
        return None if self.alive else 0


def test_start_child_one_at_a_time(tmp_path, monkeypatch):
    import oot_export
    store = oot_export._Folder(str(tmp_path))
    procs = []
    monkeypatch.setattr(oot_export.subprocess, "Popen", lambda *a, **k: procs.append(_FakeProc(*a)) or procs[-1])
    monkeypatch.setattr(oot_export, "_child", None)
    assert oot_export.start_child(store=store) == "started"
    assert procs[0].args[-1].endswith("oot_export.py")
    assert oot_export.start_child(store=store) == "running"           # 같은 프로세스 안
    procs[0].alive = False
    assert oot_export.acquire_running(store, oot_export.now_utc()) is True   # 다른 실행이 표지를 잡음
    assert oot_export.start_child(store=store) == "running"           # 저장소 표지
    assert oot_export.acquire_running(store, oot_export.now_utc()) is False
    oot_export.release_running(store)
    assert oot_export.start_child(store=store) == "started"
    old = {"started_at": "2026-01-01T00:00:00Z", "pid": 1}
    store.write(oot_export.RUNNING, json.dumps(old).encode())
    procs[-1].alive = False
    assert oot_export.start_child(store=store) == "started"           # 3시간 넘은 표지는 무시


def test_scheduler_once_a_day(tmp_path):
    import oot_export
    store = oot_export._Folder(str(tmp_path))
    calls = []
    start = lambda args: (calls.append(args), "started")[1]           # noqa: E731
    assert oot_export.maybe_start_scheduled(store, at_kst(3, 30), start) == "not-yet"
    assert oot_export.maybe_start_scheduled(store, at_kst(3, 46), start) == "started"
    assert oot_export.maybe_start_scheduled(store, at_kst(9, 0), start) == "done-today"   # 재시작해도
    assert oot_export.maybe_start_scheduled(store, at_kst(3, 46, day=5), start) == "started"
    assert calls == [["--wait-fresh"], ["--wait-fresh"]]



# ── Databricks 가 막힌 동안 PC 업로드 사본으로(2026-11-19) ─────────────────────
_SNAP = {"source": "snapshot", "id": "aaaaaaaaaaaa", "built_at": "2026-10-03T23:40:00Z", "data_as_of": "2026-10-03T23:30:00Z", "stale": False}
YESTERDAY_TS = "2026-10-03T02:00:00.000Z"      # 어제 낮 적재 — 오늘 새벽 적재 전이지만 36시간 안


def test_run_once_builds_from_pc_snapshot_without_waiting(tmp_path):
    import oot_export
    store = oot_export._Folder(str(tmp_path))
    slept = []
    res = oot_export.run_once(store, fake_export_query(F.rule_rows(), stamp=YESTERDAY_TS), wait_fresh=True,
                              now_fn=lambda: at_kst(4, 50), sleep_fn=slept.append, source_fn=lambda: dict(_SNAP))
    assert res["ok"] and res["lims_source"] == "snapshot" and "PC 업로드" in res["reason"] and not slept
    meta, _ = oot_export.read_latest(store)
    assert meta["lims_source"] == {"source": "snapshot", "id": "aaaaaaaaaaaa", "built_at": _SNAP["built_at"], "data_as_of": _SNAP["data_as_of"]}
    assert json.loads((tmp_path / oot_export.STATE).read_text(encoding="utf-8"))["snapshot_built_at"] == _SNAP["built_at"]


def test_run_once_keeps_previous_version_when_snapshot_is_stale_or_source_changes(tmp_path):
    import oot_export
    store = oot_export._Folder(str(tmp_path))
    first = oot_export.run_once(store, fake_export_query(F.rule_rows()), now_fn=lambda: at_kst(3, 50))
    assert first["ok"] and first["lims_source"] == "offline" and oot_export.read_latest(store)[0].get("lims_source") == {"source": "offline"}
    for src, stamp in ((dict(_SNAP, stale=True), YESTERDAY_TS), (dict(_SNAP), STALE_TS)):     # 머리표가 오래됨 · 자료의 적재 시각이 오래됨
        stale = oot_export.run_once(store, fake_export_query(_version(1), stamp=stamp), now_fn=lambda: at_kst(9, 0), source_fn=lambda: src)
        assert stale["ok"] is False and "오래되어" in stale["reason"]
    future = oot_export.run_once(store, fake_export_query(_version(1), stamp="2026-10-09T00:00:00Z"), now_fn=lambda: at_kst(9, 0),
                                 source_fn=lambda: dict(_SNAP))
    assert future["ok"] is False and "앞날" in future["reason"]
    for second in ({"source": "databricks"}, dict(_SNAP, id="bbbbbbbbbbbb")):                # 도중에 연동이 돌아옴 · 사본 판이 바뀜
        answers = iter([dict(_SNAP), second])
        mixed = oot_export.run_once(store, fake_export_query(_version(2), stamp=YESTERDAY_TS), now_fn=lambda: at_kst(9, 30),
                                    source_fn=lambda: next(answers))
        assert mixed["ok"] is False and "출처가 바뀌어" in mixed["reason"]
    assert oot_export.read_latest(store)[0]["export_id"] == first["export_id"]


def test_scheduler_runs_again_for_a_new_pc_snapshot_only_while_blocked(tmp_path):
    import oot_export
    store = oot_export._Folder(str(tmp_path))
    calls = []
    start = lambda args: calls.append(args) or "started"
    latest = {"built_at": "2026-10-04T01:00:00Z"}
    assert oot_export.maybe_start_scheduled(store, at_kst(3, 46), start, lambda: latest) == "started"      # 하루 한 번(새벽)
    # 마지막 시도가 Databricks 로 성공했으면 새 사본이 있어도 다시 돌지 않는다
    oot_export.write_state(store, last_attempt={"at": "2026-10-03T18:50:00Z", "ok": True, "lims_source": "databricks", "reason": ""})
    assert oot_export.maybe_start_scheduled(store, at_kst(10, 0), start, lambda: latest) == "done-today"
    # 403 으로 실패했고 새 사본이 올라왔으면 그 사본으로 한 번 — 같은 사본으로는 다시 안 띄운다
    oot_export.write_state(store, last_attempt={"at": "2026-10-03T18:50:00Z", "ok": False, "lims_source": "",
                                                "reason": "HTTPError: 403 Client Error: Forbidden for url: x"})
    assert oot_export.maybe_start_scheduled(store, at_kst(10, 0), start, lambda: latest) == "started" and calls[-1] == []
    oot_export.write_state(store, last_attempt={"at": at_kst(10, 5).isoformat(), "ok": True, "lims_source": "snapshot", "reason": ""})   # 그 만들기가 끝남
    assert oot_export.maybe_start_scheduled(store, at_kst(10, 30), start, lambda: latest) == "done-today"
    # 도는 중이라 못 띄운 사본은 '한 것'으로 적지 않는다 — 다음 점검에서 다시 본다
    newer = {"built_at": "2026-10-04T01:20:00Z"}
    assert oot_export.maybe_start_scheduled(store, at_kst(10, 31), lambda a: "running", lambda: newer) == "running"
    assert oot_export.maybe_start_scheduled(store, at_kst(10, 32), start, lambda: newer) == "started"
    # 마지막 시도 뒤 15분 안에는 보관함을 보지 않는다
    oot_export.write_state(store, last_attempt={"at": at_kst(10, 40).isoformat(), "ok": True, "lims_source": "snapshot", "reason": ""})
    boom = lambda: (_ for _ in ()).throw(AssertionError("15분 안에는 읽지 않는다"))
    assert oot_export.maybe_start_scheduled(store, at_kst(10, 45), start, boom) == "done-today"
    assert oot_export.maybe_start_scheduled(store, at_kst(11, 0), start, lambda: {"built_at": "2026-10-04T01:50:00Z"}) == "started"
    assert len(calls) == 4


def test_run_once_error_reason_keeps_only_the_status_code(tmp_path):
    import requests
    import oot_export

    class _R:
        status_code = 403

    def q(sql, params=None, large=False):
        raise requests.HTTPError("403 Client Error: Forbidden for url: https://example.invalid/secret-path", response=_R())
    store = oot_export._Folder(str(tmp_path))
    res = oot_export.run_once(store, q, now_fn=lambda: at_kst(3, 50))
    assert res["ok"] is False and res["reason"] == "HTTPError: 403" and res["blocked"] is True
    state = {"last_attempt": dict(res, at="2026-10-03T18:50:00Z")}
    assert oot_export._new_snapshot(state, at_kst(10, 0), lambda: {"built_at": "x"}) == "x"


def test_run_once_keeps_only_own_error_text_and_releases_the_hold(tmp_path, monkeypatch):
    """라이브러리 오류 글(주소·키가 실릴 수 있다)은 종류만 남기고, 직접 만든 글은 그대로. 운영 길은 끝나면 묶음을 푼다."""
    import oot_export

    class ClientError(Exception):
        pass

    def q(sql, params=None, large=False):
        raise ClientError("An error occurred (403) when calling GetObject: AccessKeyId AKIAEXAMPLE https://example.invalid/x?sig=abc")
    store = oot_export._Folder(str(tmp_path))
    res = oot_export.run_once(store, q, now_fn=lambda: at_kst(3, 50))
    assert res["ok"] is False and res["reason"] == "오류(ClientError)"
    bad = oot_export.run_once(store, fake_export_query(F.rule_rows(), count_bias=1), now_fn=lambda: at_kst(3, 50))
    assert bad["ok"] is False and bad["reason"].startswith("RuntimeError: ")
    released = []
    monkeypatch.setattr(oot_export.dbx, "query", fake_export_query(F.rule_rows()))
    monkeypatch.setattr(oot_export.dbx, "query_iter", None)
    monkeypatch.setattr(oot_export.dbx.lims_snapshot, "hold_source", lambda: {"source": "databricks"})
    monkeypatch.setattr(oot_export.dbx.lims_snapshot, "release_hold", lambda: released.append(1))
    ok = oot_export.run_once(store, None, now_fn=lambda: at_kst(3, 50))
    assert ok["ok"] and ok["lims_source"] == "databricks" and released == [1]


# ── 적재마다 다시 만들기(2026-12-20 · 검토 앱이 점검할 때 OOT 판정이 하루 묵지 않게) ─────────────────
def _utc(h, m, day=4):
    from datetime import datetime, timezone, timedelta
    return (datetime(2026, 10, day, h, m, tzinfo=timezone(timedelta(hours=9)))).astimezone(timezone.utc)


def test_새_적재가_다_들어오면_그날_한_번_더_만든다(tmp_path):
    import oot_export
    store = oot_export._Folder(str(tmp_path))
    oot_export._load_poll["at"] = None
    calls = []
    start = lambda a: calls.append(a) or "started"
    assert oot_export.maybe_start_scheduled(store, at_kst(3, 46), start, loads_fn=lambda: {}) == "started"
    oot_export.write_state(store, last_attempt={"ok": True, "at": "2026-10-03T19:00:00Z", "lims_source": "databricks"},
                           built_loads={t: "2026-10-03T19:10:00Z" for t in oot_export.LOAD_TABLES})
    same = {t: "2026-10-03T19:10:00Z" for t in oot_export.LOAD_TABLES}
    assert oot_export.maybe_start_scheduled(store, at_kst(9, 0), start, loads_fn=lambda: same) == "done-today"
    oot_export._load_poll["at"] = None
    newer = dict(same, lims_dbo_test_testitem_result=_utc(10, 14).isoformat())
    assert oot_export.maybe_start_scheduled(store, at_kst(10, 20), start, loads_fn=lambda: newer) == "done-today"   # 적재 중(15분 안)
    assert oot_export.maybe_start_scheduled(store, at_kst(10, 30), start, loads_fn=lambda: newer) == "started"      # 다 들어옴
    assert calls[-1] == []                                                                                          # 기다리지 않고 바로


def test_새_적재_보기는_간격과_시간과_실패를_지킨다(tmp_path):
    import oot_export
    store = oot_export._Folder(str(tmp_path))
    oot_export.write_state(store, attempt_day="2026-10-04",
                           last_attempt={"ok": True, "at": "2026-10-03T19:00:00Z", "lims_source": "databricks"},
                           built_loads={t: "2026-10-03T19:10:00Z" for t in oot_export.LOAD_TABLES})
    asked = []
    newer = lambda: asked.append(1) or {"lims_dbo_test_order_result": _utc(9, 10).isoformat()}
    start = lambda a: "started"
    oot_export._load_poll["at"] = None
    assert oot_export.maybe_start_scheduled(store, at_kst(23, 30), start, loads_fn=newer) == "done-today" and not asked   # 밤에는 안 봄
    assert oot_export.maybe_start_scheduled(store, at_kst(10, 0), start, loads_fn=newer) == "started"
    assert oot_export.maybe_start_scheduled(store, at_kst(10, 5), start, loads_fn=newer) == "done-today" and len(asked) == 1  # 10분 안
    oot_export._load_poll["at"] = None
    boom = lambda: (_ for _ in ()).throw(RuntimeError("x"))
    assert oot_export.maybe_start_scheduled(store, at_kst(11, 0), start, loads_fn=boom) == "done-today"               # 조회 실패는 다음에
    oot_export._load_poll["at"] = None
    oot_export.write_state(store, last_attempt={"ok": False, "at": _utc(11, 50).isoformat(), "lims_source": "databricks"})
    assert oot_export.maybe_start_scheduled(store, at_kst(12, 0), start, loads_fn=newer) == "done-today"              # 방금 실패 → 쉼
    oot_export.write_state(store, last_attempt={"ok": True, "at": "x", "lims_source": "snapshot"})
    oot_export._load_poll["at"] = None
    assert oot_export.maybe_start_scheduled(store, at_kst(13, 0), start, lambda: {}, loads_fn=newer) == "done-today"  # 막힌 동안은 사본 길


def test_같은_적재로_여러_번_실패하면_다음_적재까지_쉰다(tmp_path):
    import oot_export
    store = oot_export._Folder(str(tmp_path))
    oot_export.write_state(store, attempt_day="2026-10-04",
                           built_loads={t: "2026-10-03T19:10:00Z" for t in oot_export.LOAD_TABLES})
    load = {"lims_dbo_test_order_result": _utc(9, 10).isoformat()}
    started = []
    for n, h in enumerate((10, 11, 12, 13)):
        oot_export._load_poll["at"] = None
        oot_export.write_state(store, last_attempt={"ok": False, "at": _utc(h - 1, 0).isoformat(), "lims_source": "databricks"})
        started.append(oot_export.maybe_start_scheduled(store, at_kst(h, 0), lambda a: "started", loads_fn=lambda: load))
    assert started == ["started", "started", "started", "done-today"]
    oot_export._load_poll["at"] = None
    newer = {"lims_dbo_test_order_result": _utc(13, 10).isoformat()}
    assert oot_export.maybe_start_scheduled(store, at_kst(13, 40), lambda a: "started", loads_fn=lambda: newer) == "started"


def test_줄이_그대로여도_확인_표에_적재_시각이_오른다(tmp_path):
    import oot_export
    store = oot_export._Folder(str(tmp_path))
    q1 = fake_export_query(F.rule_rows())
    r1 = oot_export.run_once(store, q1, now_fn=lambda: at_kst(10, 30), source_fn=lambda: {"source": "databricks"})
    c1 = oot_export._read_json(store, oot_export.CHECKED)
    r2 = oot_export.run_once(store, q1, now_fn=lambda: at_kst(12, 30), source_fn=lambda: {"source": "databricks"})
    c2 = oot_export._read_json(store, oot_export.CHECKED)
    assert r1["ok"] and r2["ok"] and r1["export_id"] == r2["export_id"] and not r2["new_version"]
    assert c1["export_id"] == c2["export_id"] and c2["checked_at"] > c1["checked_at"] and c2["data_latest"]



def test_marker_left_by_a_restarted_container_is_stale(tmp_path):
    """12-21 04:34 — 컨테이너가 다시 켜지면 만들던 자식이 함께 죽어 '도는 중' 표지가 남는다. 다른 기동의 표지는 기다리지 않는다."""
    import oot_export
    store = oot_export._Folder(str(tmp_path))
    now = oot_export.now_utc()
    assert oot_export.acquire_running(store, now, inst="boot-a:100") is True
    assert oot_export.acquire_running(store, now, inst="boot-a:100") is False        # 같은 기동 — 도는 중
    assert oot_export.acquire_running(store, now, inst="boot-a:200") is False        # 다른 기동 — 15분은 기다린다(배포 교체 겹침)
    later = now + oot_export.timedelta(seconds=oot_export.OTHER_INST_STALE_SEC + 1)
    assert oot_export.acquire_running(store, later, inst="boot-a:200") is True       # 컨테이너가 다시 켜짐 — 낡은 표지
    store.write(oot_export.RUNNING, json.dumps({"started_at": oot_export._iso(now), "pid": 7}).encode())
    assert oot_export.acquire_running(store, now, inst="boot-a:300") is False        # 옛 꼴 표지(기동 표 없음)는 시각만 본다
    assert oot_export._marker_fresh({"started_at": oot_export._iso(now), "inst": "x"}, now, inst="") is True   # 지금 기동 표를 못 읽으면 시각만


def test_snapshot_run_that_vanished_is_tried_again_a_few_times(tmp_path):
    """띄운 만들기가 끝 기록 없이 사라지면(재시작) 같은 사본으로 다시 — LOAD_FAIL_MAX 번까지. 끝 기록이 남으면 다시 안 띄운다."""
    import oot_export
    store = oot_export._Folder(str(tmp_path))
    latest = {"built_at": "2026-10-04T01:00:00Z"}
    calls = []
    start = lambda args: calls.append(args) or "started"                 # noqa: E731
    oot_export.write_state(store, attempt_day=at_kst(10, 0).date().isoformat(),
                           last_attempt={"at": "2026-10-03T18:50:00Z", "ok": True, "lims_source": "snapshot", "reason": ""})
    t = [at_kst(10, 0), at_kst(10, 20), at_kst(10, 40), at_kst(11, 0)]
    got = [oot_export.maybe_start_scheduled(store, x, start, lambda: latest) for x in t]
    assert got == ["started"] * oot_export.LOAD_FAIL_MAX + ["done-today"]
    state = json.loads((tmp_path / oot_export.STATE).read_text(encoding="utf-8"))
    assert state["snapshot_try"] == {"built": latest["built_at"], "n": oot_export.LOAD_FAIL_MAX}
    # 끝 기록이 있으면(성공이든 실패든) 같은 사본으로 다시 띄우지 않는다
    store2 = oot_export._Folder(str(tmp_path / "b"))
    oot_export.write_state(store2, attempt_day=at_kst(10, 0).date().isoformat(),
                           last_attempt={"at": "2026-10-03T18:50:00Z", "ok": True, "lims_source": "snapshot", "reason": ""})
    assert oot_export.maybe_start_scheduled(store2, at_kst(10, 0), start, lambda: latest) == "started"
    oot_export.write_state(store2, last_attempt={"at": at_kst(10, 10).isoformat(), "ok": False, "lims_source": "snapshot", "reason": "x"})
    assert oot_export.maybe_start_scheduled(store2, at_kst(10, 40), start, lambda: latest) == "done-today"
    # 도는 중(표지가 살아 있음)이면 띄우지 않고 '한 것'으로도 세지 않는다
    store3 = oot_export._Folder(str(tmp_path / "c"))
    oot_export.write_state(store3, attempt_day=at_kst(10, 0).date().isoformat(),
                           last_attempt={"at": "2026-10-03T18:50:00Z", "ok": True, "lims_source": "snapshot", "reason": ""})
    assert oot_export.maybe_start_scheduled(store3, at_kst(10, 0), start, lambda: latest) == "started"
    assert oot_export.maybe_start_scheduled(store3, at_kst(10, 20), lambda a: "running", lambda: latest) == "running"
    assert json.loads((tmp_path / "c" / oot_export.STATE).read_text(encoding="utf-8"))["snapshot_try"]["n"] == 1


def test_heavy_lock_waits_ticks_and_gives_up(tmp_path, monkeypatch):
    """무거운 일 잠금 — 다른 쪽이 쥐고 있으면 박동을 이어 가며 기다리고, 한도를 넘기면 잠금 없이 돈다. fcntl 이 없으면 아무것도 안 한다."""
    import sys
    import types
    import heavy_lock
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    held = {"n": 2}
    fake = types.SimpleNamespace(LOCK_EX=2, LOCK_NB=4, LOCK_UN=8, calls=[])

    def flock(f, op):
        fake.calls.append(op)
        if op & fake.LOCK_EX and held["n"] > 0:
            held["n"] -= 1
            raise OSError("busy")
    fake.flock = flock
    monkeypatch.setitem(sys.modules, "fcntl", fake)
    ticks, clock = [], iter(range(0, 10000, 5))
    with heavy_lock.heavy(wait_sec=60, tick=lambda: ticks.append(1), sleep_fn=lambda s: None, clock=lambda: next(clock)) as got:
        assert got is True
    assert len(ticks) == 2 and fake.calls[-1] == fake.LOCK_UN                  # 두 번 기다린 뒤 잡고, 끝나면 푼다
    held["n"] = 10 ** 6
    clock = iter(range(0, 10000, 30))
    with heavy_lock.heavy(wait_sec=60, sleep_fn=lambda s: None, clock=lambda: next(clock)) as got:
        assert got is False                                                  # 한도를 넘김 — 잠금 없이 돈다
    monkeypatch.setitem(sys.modules, "fcntl", None)                          # 윈도
    with heavy_lock.heavy() as got:
        assert got is None



def test_release_only_own_marker_and_state_read_error_does_not_wipe(tmp_path, monkeypatch):
    """다른 실행의 '도는 중' 표지는 지우지 않는다 · 상태 파일이 깨졌으면 덮어쓰지 않는다(배포 보안 5-2)."""
    import oot_export
    store = oot_export._Folder(str(tmp_path))
    store.write(oot_export.RUNNING, json.dumps({"started_at": oot_export._iso(oot_export.now_utc()), "pid": -5}).encode())
    oot_export.release_running(store)
    assert store.read(oot_export.RUNNING) is not None
    monkeypatch.setattr(oot_export, "_instance", lambda: "")
    assert oot_export.acquire_running(store, oot_export.now_utc() + oot_export.timedelta(hours=4)) is True
    oot_export.release_running(store)
    assert store.read(oot_export.RUNNING) is None                                  # 내 표지는 지운다
    store.write(oot_export.STATE, b"{broken")
    import pytest
    with pytest.raises(RuntimeError):
        oot_export.write_state(store, x=1)
    assert store.read(oot_export.STATE) == b"{broken"



def test_old_state_without_start_time_retries_a_snapshot_never_finished(tmp_path):
    """옛 판이 남긴 상태(띄운 시각 없음): 마지막으로 끝난 시도가 그 사본이 만들어지기 전이면 다시 띄운다(12-21 04:08 사본)."""
    import oot_export
    store = oot_export._Folder(str(tmp_path))
    latest = {"built_at": "2026-10-04T01:00:00Z"}
    calls = []
    start = lambda args: calls.append(args) or "started"                 # noqa: E731
    oot_export.write_state(store, attempt_day=at_kst(10, 0).date().isoformat(), snapshot_built_at=latest["built_at"],
                           last_attempt={"at": "2026-10-04T00:50:00Z", "ok": True, "lims_source": "snapshot", "reason": ""})
    assert oot_export.maybe_start_scheduled(store, at_kst(10, 30), start, lambda: latest) == "started"
    store2 = oot_export._Folder(str(tmp_path / "b"))
    oot_export.write_state(store2, attempt_day=at_kst(10, 0).date().isoformat(), snapshot_built_at=latest["built_at"],
                           last_attempt={"at": "2026-10-04T01:10:00Z", "ok": True, "lims_source": "snapshot", "reason": ""})
    assert oot_export.maybe_start_scheduled(store2, at_kst(10, 30), start, lambda: latest) == "done-today"   # 사본 뒤에 끝난 시도가 있음



def test_heavy_lock_does_not_wait_when_locking_is_unsupported(tmp_path, monkeypatch):
    import errno
    import sys
    import types
    import heavy_lock
    monkeypatch.setenv("TMPDIR", str(tmp_path))

    def flock(f, op):
        raise OSError(errno.ENOLCK, "no locks")
    monkeypatch.setitem(sys.modules, "fcntl", types.SimpleNamespace(LOCK_EX=2, LOCK_NB=4, LOCK_UN=8, flock=flock))
    slept = []
    with heavy_lock.heavy(wait_sec=60, sleep_fn=slept.append) as got:
        assert got is False and slept == []                                   # 잠금을 못 쓰는 곳 — 바로 잠금 없이
