# -*- coding: utf-8 -*-
"""사내 PC 에서 LIMS 를 읽어 OOT 앱 보관함에 사본을 올린다. 바탕화면 바로가기와 예약 작업이 C:/work/run/oot_lims_update.ps1 로 부른다.

--auto(예약 작업): Databricks 에 지난 사본 뒤로 새 적재가 있을 때만 올린다(2026-12-15 사용자 요청 — 무인 자동 업로드 ·
  적재를 기다렸다 받아 누락 없이 이어 올리기).
  표마다 가장 새 _ingested_at 을 지난 사본 머리표의 ingested_max 와 견준다. 적재는 짝수 시 :07~:18 에 표를 하나씩(몇 분 간격)
  채우므로, 새 적재가 보이면 가장 새 적재 뒤로 QUIET_MIN 분 조용해질 때까지 POLL_SEC 마다 다시 보며 그 자리에서 기다린다
  (최대 WAIT_MAX_MIN 분). 읽는 사이 적재가 바뀌면 다시 기다렸다 다시 읽는다(최대 MAX_REREAD 번).
  사본은 늘 전체(공장 005)를 담으므로, 한 회차를 놓쳐도(PC 꺼짐 등) 다음 회차 사본에 그 사이 적재가 모두 들어간다.
  끝 코드 0 = 올림 · 10 = 새 적재 없음 · 11 = 기다려도 적재가 끝나지 않음(다음 회차에 받음) · 1 = 실패.

앱이 쓰는 칸만(lims_snapshot.COLUMNS), 공장 005 행만 올린다. 보관함 키는 실행할 때 axhub CLI 로
받아 메모리에서만 쓰고 파일에 적지 않는다. Databricks 는 서비스 계정으로만 읽는다(SELECT·DESCRIBE 만).
"""
from __future__ import annotations

import gzip
import hashlib
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone

os.environ.pop("DATABRICKS_ALLOW_USER_AUTH", None)      # 개인 인증으로 넘어가지 않게
for _k in ("STORAGE_ENDPOINT", "STORAGE_BUCKET"):       # 이 PC 에서는 보관함 모듈이 S3 를 열지 않는다
    os.environ.pop(_k, None)

import databricks_client as dbx  # noqa: E402 — 인증서 주입을 boto3 보다 먼저
import lims_snapshot as snap  # noqa: E402

APP = "oot-stability-study"
CATALOG = "광동제약_gmp_lims"
PLANT_CD = "005"
PREFIX = "lims-snapshot/"
KEEP = 3
QUIET_MIN = 15        # --auto: 가장 새 적재 뒤 이만큼 조용하면 적재가 끝난 것으로 본다(12-15 실측: 표 사이 간격 최대 6분 ·
                      #   바뀐 행이 없는 표는 시각이 안 바뀌어 간격이 더 길 수 있어 넉넉히 — 12-15 검토)
POLL_SEC = 120        # 적재 중일 때 다시 보는 간격
WAIT_MAX_MIN = 35     # 적재 끝을 기다리는 최대 시간
RUN_MAX_MIN = 50      # 한 회차 전체(기다림 · 다시 읽기 · 느린 질의 포함) 마감 — 예약 한도 1시간 30분 안에 재시도까지 끝나게
READ_MIN = 12         # 다시 읽기를 시작하려면 마감까지 남아 있어야 하는 시간(읽기는 보통 2~10분)
MAX_REREAD = 2        # 읽는 사이 적재가 바뀌었을 때 다시 기다렸다 읽는 횟수
_sleep, _clock = time.sleep, time.monotonic   # 시험에서 바꿔 끼운다
BATCH_ROWS = 50_000   # 표를 이만큼씩 나눠 DuckDB 에 넣는다(메모리)
MIN_RATIO = 0.8        # 직전 판보다 표가 20% 넘게 줄면 잘못 읽은 것으로 보고 올리지 않는다
KST = timezone(timedelta(hours=9))
CAST_CHECKS = {
    "lims_dbo_test_request_receive": ("try_cast(nullif(REQUEST_DATE,'') AS DATE)", "try_cast(nullif(LOT_DATE,'') AS DATE)",
                                      "try_cast(nullif(EXPIRE_DATE,'') AS DATE)"),
    "lims_dbo_test_testitem_result": ("try_cast(RESULT_VALUE AS DOUBLE)",
                                      "try_cast(replace(RESULT_VALUE, ',', '') AS DOUBLE)"),
}


class UploadError(RuntimeError):
    """사용자에게 그대로 보여 줄 수 있는 실패(비밀값 없음)."""


def _duck_type(databricks_type: str) -> str:
    t = databricks_type.strip().lower()
    if t.startswith("decimal"):
        return t.upper()
    if t in ("int", "integer"):
        return "INTEGER"
    if t in ("bigint", "long"):
        return "BIGINT"
    if t in ("string", "timestamp", "timestamp_ntz", "date") or t.startswith(("varchar", "char")):
        return "VARCHAR"      # 시각은 Databricks 가 준 글 그대로 둔다(앱은 글로 받아 왔다)
    raise UploadError(f"처리하지 못하는 칸 형식입니다: {databricks_type}")


def _axhub() -> str:
    home = os.path.expanduser("~/.axhub/bin/axhub.exe")
    exe = shutil.which("axhub") or (home if os.path.exists(home) else None)
    if not exe:
        raise UploadError("axhub CLI 를 찾지 못했습니다.")
    return exe


def _bucket():
    """보관함 연결. 키는 이 함수 밖 파일·화면으로 나가지 않는다."""
    try:       # 입력을 막고 시간 한도 — 로그인 만료로 CLI 가 묻는 순간 창 없는 예약 실행이 멈추지 않게(2026-12-15 검토)
        r = subprocess.run([_axhub(), "apps", "storage", "status", "--app", APP, "--json"], stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
    except subprocess.TimeoutExpired:
        raise UploadError("axhub 보관함 정보를 2분 안에 받지 못했습니다. axhub 로그인 상태를 확인하세요.") from None
    if r.returncode != 0:
        raise UploadError(f"axhub 보관함 정보를 받지 못했습니다(종료 코드 {r.returncode}). axhub 로그인 상태를 확인하세요.")
    out = json.loads(r.stdout)
    d = out.get("data", out)
    import boto3
    from botocore.config import Config
    s3 = boto3.client("s3", endpoint_url=d["endpoint"], region_name="auto",
                      aws_access_key_id=d["access_key"], aws_secret_access_key=d["secret_key"],
                      config=Config(request_checksum_calculation="when_required",
                                    response_checksum_validation="when_required"))
    return s3, d["bucket"]


def _load_table(con, table: str, cols: tuple) -> int:
    import pyarrow as pa
    full = f"`{CATALOG}`.bronze.{table}"
    types = {c["col_name"]: c["data_type"] for c in dbx.query(f"DESCRIBE TABLE {full}")}
    missing = [c for c in cols if c not in types]
    if missing:
        raise UploadError(f"{table}: 칸이 없습니다 {missing}")
    expected = int(dbx.query(f"SELECT count(*) AS N FROM {full} WHERE PLANT_CD='{PLANT_CD}'")[0]["N"])
    select = ", ".join(f"CAST(`{c}` AS STRING) AS `{c}`" for c in cols)
    casts = ", ".join(f'CAST("{c}" AS {_duck_type(types[c])}) AS "{c}"' for c in cols)
    state = {"made": False, "got": 0}

    def flush(data: dict) -> None:
        # BATCH_ROWS 행씩 넣는다 — 큰 표(24만 행)를 파이썬 목록에 통째로 담으면 메모리가 모자란 PC 에서 죽었다(12-15 0xC0000005)
        staged = pa.table({c: pa.array(data[c], type=pa.string()) for c in cols})   # noqa: F841 — 아래 조회문이 이름으로 읽는다
        verb = f"INSERT INTO {table} SELECT" if state["made"] else f"CREATE TABLE {table} AS SELECT"
        con.execute(f"{verb} {casts} FROM staged")
        state["made"] = True
        state["got"] += len(data[cols[0]])

    data: dict[str, list] = {c: [] for c in cols}
    for row in dbx.query_iter(f"SELECT {select} FROM {full} WHERE PLANT_CD='{PLANT_CD}'"):
        for c in cols:
            data[c].append(row[c])
        if len(data[cols[0]]) >= BATCH_ROWS:
            flush(data)
            data = {c: [] for c in cols}
    if data[cols[0]] or not state["made"]:
        flush(data)
    if state["got"] != expected:
        raise UploadError(f"{table}: 행 수가 맞지 않습니다({state['got']}/{expected})")
    n = con.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
    if n != expected:
        raise UploadError(f"{table}: 저장 행 수가 맞지 않습니다({n}/{expected})")
    return n


def _to_kst(ingested: str) -> datetime:
    """_ingested_at(시간대 없는 UTC 글) → 한국 시각."""
    t = datetime.fromisoformat(str(ingested).strip().replace("Z", "+00:00").replace(" ", "T", 1))
    return (t if t.tzinfo else t.replace(tzinfo=timezone.utc)).astimezone(KST)


def _check_casts(con) -> None:
    """글을 날짜·숫자로 바꾸는 규칙이 Databricks 와 DuckDB 에서 같게 나오는지 전체 건수로 대조한다."""
    for table, exprs in CAST_CHECKS.items():
        for expr in exprs:
            total = f"sum({expr})" if "DOUBLE" in expr else "0"
            sql = f"SELECT count({expr}) AS N, count(DISTINCT {expr}) AS D, {total} AS S FROM {{}} WHERE PLANT_CD='{PLANT_CD}'"
            r = dbx.query(sql.format(f"`{CATALOG}`.bronze.{table}"))[0]
            n, d, s = con.execute(sql.format(table)).fetchone()
            if (int(r["N"]), int(r["D"])) != (n, d) or not math.isclose(float(r["S"] or 0), float(s or 0), rel_tol=1e-9):
                raise UploadError(f"{table}: 값 해석이 Databricks 와 다릅니다({expr}). 올리지 않았습니다.")


def dbx_loads() -> tuple[dict, datetime]:
    """({표: 가장 새 적재 시각(한국)}, Databricks 지금 시각(한국)) — 질의 한 번. 사본과 같은 범위(공장 005)."""
    parts = " UNION ALL ".join(
        f"SELECT '{t}' AS t, CAST(max(_ingested_at) AS STRING) AS m FROM `{CATALOG}`.bronze.{t} WHERE PLANT_CD='{PLANT_CD}'"
        for t in snap.COLUMNS)
    before = datetime.now(KST)
    rows = dbx.query(f"SELECT t, m, CAST(current_timestamp() AS STRING) AS now FROM ({parts}) x")
    after = datetime.now(KST)
    if not rows:
        raise UploadError("Databricks 적재 시각을 읽지 못했습니다.")
    loads = {r["t"]: _to_kst(r["m"]) for r in rows if r.get("m")}
    if set(loads) != set(snap.COLUMNS):
        raise UploadError(f"적재 시각이 없는 표가 있습니다: {sorted(set(snap.COLUMNS) - set(loads))}")
    now = _to_kst(rows[0]["now"])
    # 시각 글을 UTC 로 읽는다(_to_kst). Databricks 세션 시간대가 바뀌면 적재 중 판단이 어긋나므로 PC 시계와 견준다(2026-12-15 검토)
    # current_timestamp 는 질의를 시작한 때의 시각 — 질의가 오래 걸려도 [보내기 전, 받은 뒤] 구간 안에 든다(12-15 검토)
    slack = timedelta(minutes=10)
    if not (before - slack <= now <= after + slack) or now < max(loads.values()):
        raise UploadError("Databricks 시각이 이 PC 시각과 맞지 않습니다(시간대 설정 확인 필요). 올리지 않았습니다.")
    return loads, now


def wait_load(prev: dict | None, run_deadline: float | None = None):
    """새 적재가 끝날 때까지 기다린다 → 그때의 {표: 적재 시각} · 새 적재 없음 10 · 기다려도 안 끝남 11.
    기다림 한도는 WAIT_MAX_MIN 과 회차 마감(run_deadline) 가운데 이른 쪽."""
    stamp = lambda t: t.strftime("%m-%d %H:%M")
    deadline = _clock() + WAIT_MAX_MIN * 60
    if run_deadline is not None:
        deadline = min(deadline, run_deadline)
    while True:
        loads, now = dbx_loads()
        newest = max(loads.values())
        fresh = new_load(prev, loads)
        if not fresh:
            print(f"새 적재 없음 — Databricks 가장 새 적재 {stamp(newest)} 는 이미 올린 사본에 들어 있습니다. 올리지 않습니다.")
            return 10
        quiet = now - newest
        if quiet >= timedelta(minutes=QUIET_MIN):
            print(f"새 적재 확인: {', '.join(t.replace('lims_dbo_', '') for t in fresh)} (가장 새 적재 {stamp(newest)})", flush=True)
            return loads
        if _clock() + POLL_SEC > deadline:
            print(f"{WAIT_MAX_MIN}분 기다려도 적재가 끝나지 않았습니다(가장 새 적재 {stamp(newest)}) — 다음 회차에 받습니다.")
            return 11
        print(f"적재가 도는 중입니다(가장 새 적재 {stamp(newest)}, {int(quiet.total_seconds() // 60)}분 전) — "
              f"{POLL_SEC // 60}분 뒤 다시 봅니다.", flush=True)
        _sleep(POLL_SEC)


def same_loads(a: dict, b: dict) -> bool:
    return all(a[t].replace(microsecond=0) == b.get(t, a[t]).replace(microsecond=0) for t in a) and set(a) == set(b)


def new_load(prev: dict | None, loads: dict) -> list:
    """지난 사본 뒤로 적재 시각이 새로워진 표 이름들. 지난 머리표에 표별 시각이 없으면(예전 판) 모두 새로 본다."""
    seen = (prev or {}).get("ingested_max") or {}
    out = []
    for t, m in sorted(loads.items()):
        try:
            old = datetime.fromisoformat(seen[t])
        except (KeyError, TypeError, ValueError):
            out.append(t)
            continue
        if m.replace(microsecond=0) > old.replace(microsecond=0):     # 초 단위로 견준다(예전 머리표는 초까지만 적음)
            out.append(t)
    return out


def build(path: str) -> dict:
    import duckdb
    counts, as_of, maxes = {}, None, {}
    con = duckdb.connect(path)
    try:
        for table, cols in snap.COLUMNS.items():
            t0 = time.time()
            counts[table] = _load_table(con, table, cols)
            m = con.execute(f'SELECT max("_ingested_at") FROM {table}').fetchone()[0]
            if not m:
                raise UploadError(f"{table}: 적재 시각이 없습니다.")
            t = _to_kst(m)
            maxes[table] = t.isoformat()                        # 초 아래 자리까지 — 잘라 적으면 다음 회차가 같은 적재를 새것으로 본다(2026-12-15)
            as_of = t if as_of is None else min(as_of, t)      # 가장 늦게 멈춘 표 기준(넘김 판정과 같은 뜻)
            print(f"  {table}: {counts[table]:,}행 ({time.time() - t0:.0f}초)", flush=True)
        _check_casts(con)
        con.execute("CHECKPOINT")
    finally:
        con.close()
    return {"row_counts": counts, "data_as_of": as_of.isoformat(timespec="seconds"), "ingested_max": maxes}


def _previous(s3, bucket: str) -> dict | None:
    try:
        return json.loads(s3.get_object(Bucket=bucket, Key=PREFIX + snap.LATEST)["Body"].read().decode("utf-8"))
    except Exception as e:  # noqa: BLE001
        if str(getattr(e, "response", {}).get("Error", {}).get("Code", "")) in ("NoSuchKey", "404", "NotFound"):
            return None
        raise UploadError(f"직전 판을 읽지 못했습니다({type(e).__name__}). 다시 시도하세요.") from None


def _check_shrink(prev: dict | None, counts: dict) -> None:
    for table, n in ((prev or {}).get("row_counts") or {}).items():
        if counts.get(table, 0) < n * MIN_RATIO:
            raise UploadError(f"{table} 행 수가 직전 판보다 크게 줄었습니다({n:,} → {counts.get(table, 0):,}). 올리지 않았습니다.")


def _prune(s3, bucket: str, current: str) -> None:
    items = s3.list_objects_v2(Bucket=bucket, Prefix=PREFIX).get("Contents") or []
    olds = sorted((o for o in items if o["Key"].endswith(".duckdb.gz") and o["Key"] != current),
                  key=lambda o: o["LastModified"], reverse=True)
    for o in olds[KEEP - 1:]:
        s3.delete_object(Bucket=bucket, Key=o["Key"])


def main(auto: bool = False) -> int:
    if not dbx._service_principal_credentials():
        raise UploadError("이 PC 에 Databricks 서비스 계정 설정이 없습니다.")
    print("[1/4] 보관함 연결 확인", flush=True)
    s3, bucket = _bucket()
    prev = _previous(s3, bucket)
    loads = None
    run_deadline = _clock() + RUN_MAX_MIN * 60
    if auto:
        loads = wait_load(prev, run_deadline)
        if loads in (10, 11):
            return loads
    with tempfile.TemporaryDirectory(prefix="lims_upload_") as tmp:
        db, gz = os.path.join(tmp, "lims.duckdb"), os.path.join(tmp, "lims.duckdb.gz")
        for n in range(MAX_REREAD + 1):
            print("[2/4] LIMS 읽기", flush=True)
            for f in (db, db + ".wal"):          # 다시 읽을 때 앞 판이 남아 있으면 같은 표를 만들지 못한다
                if os.path.exists(f):
                    os.remove(f)
            info = build(db)
            if not auto or same_loads(loads, dbx_loads()[0]):
                break
            # 읽는 몇 분 사이 새 적재가 들어왔다 — 섞인 판일 수 있어 올리지 않고, 적재가 끝나길 기다렸다 다시 읽는다
            if run_deadline - _clock() < READ_MIN * 60:
                print("읽는 동안 새 적재가 들어왔고 이번 회차 시간이 모자랍니다 — 다음 회차에 받습니다.")
                return 11
            print("읽는 동안 새 적재가 들어왔습니다 — 끝나길 기다렸다가 다시 읽습니다.", flush=True)
            loads = wait_load(prev, run_deadline - READ_MIN * 60)
            if loads in (10, 11):
                return 11
        else:
            print("읽을 때마다 적재가 바뀌어 이번에는 올리지 않습니다 — 다음 회차에 받습니다.")
            return 11
        _check_shrink(prev, info["row_counts"])
        if os.path.getsize(db) > snap.MAX_RAW_BYTES:
            raise UploadError("사본이 앱이 받을 수 있는 크기보다 큽니다.")
        print("[3/4] 압축", flush=True)
        with open(db, "rb") as src, gzip.GzipFile(gz, "wb", mtime=0) as dst:
            shutil.copyfileobj(src, dst, 1 << 20)
        h = hashlib.sha256()
        with open(gz, "rb") as f:
            for block in iter(lambda: f.read(1 << 20), b""):
                h.update(block)
        digest, size = h.hexdigest(), os.path.getsize(gz)
        if size > snap.MAX_GZ_BYTES:
            raise UploadError("사본이 상한보다 큽니다.")
        sid = digest[:12]
        key = f"{PREFIX}lims_{sid}.duckdb.gz"
        print(f"[4/4] 올리기 ({size / 1048576:.1f}MB)", flush=True)
        s3.upload_file(gz, bucket, key)
        if s3.head_object(Bucket=bucket, Key=key)["ContentLength"] != size:
            raise UploadError("올린 파일 크기가 맞지 않습니다.")
    built = datetime.now(KST).isoformat(timespec="seconds")
    manifest = {"schema": snap.SCHEMA, "id": sid, "gz_sha256": digest, "gz_bytes": size, "built_at": built, **info}
    s3.put_object(Bucket=bucket, Key=PREFIX + snap.LATEST, Body=json.dumps(manifest).encode("utf-8"),
                  ContentType="application/json")     # 머리표는 파일을 다 올린 뒤에 바꾼다
    _prune(s3, bucket, key)
    print(f"\n완료: {built[:16].replace('T', ' ')} 기준 자료를 올렸습니다.")
    print(f"LIMS 자료 기준 시각: {info['data_as_of'][:16].replace('T', ' ')}")
    print("Databricks 가 막혀 있는 동안 앱 화면은 몇 분 안에, 알람은 약 30초 안에 이 자료로 점검합니다. 성적서 검토 앱에 주는 OOT 넘김도 몇 분 안에 이 자료로 새로 만듭니다.")
    return 0


if __name__ == "__main__":
    for _s in (sys.stdout, sys.stderr):
        if hasattr(_s, "reconfigure"):
            _s.reconfigure(encoding="utf-8", errors="replace")
    try:
        raise SystemExit(main(auto="--auto" in sys.argv[1:]))
    except UploadError as e:
        print(f"\n실패: {e}")
        raise SystemExit(1)
    except Exception as e:  # noqa: BLE001 — 키·서명 주소가 실릴 수 있어 종류만
        print(f"\n실패({type(e).__name__}). 네트워크와 로그인을 확인하고 다시 시도하세요.")
        raise SystemExit(1)
