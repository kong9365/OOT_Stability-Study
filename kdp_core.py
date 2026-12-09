# -*- coding: utf-8 -*-
"""
kdp_core.py — 광동 품질·시험 통합 대시보드 백엔드 로직 (Streamlit 비의존).

FastAPI(dashboard_api.py)와 필요 시 다른 진입점이 공유하는 순수 Python 모듈.
Databricks `광동제약_gmp_lims`(수정판 LIMS 결과, databricks_client.py)에서 데이터를 받아
OOT 판정 / 안정성 회귀 / ANCOVA를 계산한다.

핵심 함수
  - oot_products(test_type)            : (품목코드, 품목) 목록
  - oot_lot_summary(code, test_type)   : LOT별 정상/주의/관리이탈/정성 카운트 + OOT 항목
  - stability_analysis(code, ...)      : 시점별 회귀·유효기간·시점간 OOT·ANCOVA
"""
from __future__ import annotations

import csv
import gzip
import io
import os
import pickle
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from typing import Optional

import numpy as np
import pandas as pd
from dotenv import load_dotenv

import databricks_client as dbx
import kst
import lims_snapshot
import result_parse as rp
from stability import analyze_dataframe, ci_bound  # 검증된 회귀 엔진 재사용

load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"), override=False)

# 데이터 출처: Databricks `광동제약_gmp_lims` (bronze, 서비스 계정 OAuth M2M). 인증·SQL 상세는 databricks_client.py.
LIMS_CATALOG = "광동제약_gmp_lims"
PLANT_CD = "005"

# 시험종류 — Tableau vf_시험종류 서버측 필터값(완제품 기본). 안정성 종류는 '안정성' 포함.
# 시험종류 목록(드롭다운 폴백). Tableau 뷰 'OOT_추출용'은 vf_시험종류 파라미터로 필터되며
# CSV에 '시험종류' 컬럼이 없어 동적 조회 불가 → 유효 파라미터 값을 여기서 수동 관리(폴백)한다.
# 근본 해결: 경량 뷰 '시험종류목록'(oot_test_types 참조) 생성 시 이 목록을 자동 대체.
# ※ 2026-07 Tableau 필터 전체 18종 반영.
OOT_TEST_TYPES = [
    "완제품", "의약외품(완제품)", "반제품", "원료시험", "직접자재", "표시자재",
    "시험기기 및 기구", "제조용수시험", "배지성능시험", "환경시험", "기타시험",
    "Qualification", "Validation",
    "장기 안정성시험(Long Term)", "가속 안정성시험(Acclerated)",
    "시판후 안정성시험(Ongoing Stability)",
    "4b장기 안정성시험(LT4b)", "4b시판후 안정성시험(OS4b)",
]
STAB_TEST_TYPES = [t for t in OOT_TEST_TYPES if "안정성" in t]

# 안정성 차트 배치 색상 팔레트(디자인 일치)
BATCH_COLORS = ["#E5310F", "#1F7A52", "#B8893B", "#2563eb", "#9333ea", "#0891b2"]

# ── 데이터 캐시(기존 Tableau 연동과 동일한 캐시 전략 유지) ───────────────────
_LOCK = threading.Lock()

# 조회 결과(CSV 텍스트) 인메모리 TTL 캐시 — 같은 params 반복 조회를 네트워크 없이 즉시 반환.
_DATA_CACHE: dict[str, tuple[str, float]] = {}   # key -> (csv_text, wall_ts)
_CACHE_TTL = float(os.getenv("KDP_CACHE_TTL_SEC", "300"))
# 캐시 글 전체 상한. 넘으면 오래된 것부터 지운다 — 웹·알람·넘김(새벽 약 360MB)이 한 1GiB 컨테이너를 같이 쓴다.
# 한글이 든 파이썬 글은 한 글자에 2바이트라, 메모리 MB 를 글자 수로 바꿀 때 절반으로 센다(기본 약 120MB).
def _cache_max_chars() -> int:
    try:
        mb = float(os.getenv("KDP_CACHE_MAX_MB", "120"))
    except ValueError:
        mb = 120.0                      # 값이 잘못돼도 웹 기동은 막지 않는다
    if not mb > 0:
        mb = 120.0
    return int(mb * 1_000_000 / 2)


_CACHE_MAX_CHARS = _cache_max_chars()


def _prune_cache_locked(now: float) -> None:
    """만료된 항목을 지우고 상한을 넘으면 오래된 것부터 지운다(_LOCK 안에서 부른다).
    만료 항목을 읽을 때 건너뛰기만 하면 메모리에는 계속 남아 재시작 때까지 쌓인다(11-09·11-10 메모리 초과)."""
    for k in [k for k, (_t, ts) in _DATA_CACHE.items() if now - ts >= _CACHE_TTL]:
        del _DATA_CACHE[k]
    total = sum(len(t) for t, _ts in _DATA_CACHE.values())
    if total <= _CACHE_MAX_CHARS:
        return
    for k, (t, _ts) in sorted(_DATA_CACHE.items(), key=lambda kv: kv[1][1]):
        if total <= _CACHE_MAX_CHARS:
            break
        del _DATA_CACHE[k]
        total -= len(t)
# 디스크 영속 캐시 — 서버 재시작 후에도 이전 조회 데이터를 즉시 재사용(Databricks 재조회 생략).
_CACHE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".kdp_data_cache.pkl.gz")


_SAVE_LOCK = threading.Lock()


def _save_cache_disk() -> None:
    """데이터 캐시를 디스크에 저장(실패 무시). 여러 조회가 함께 끝나도 한 번에 하나만 쓴다 —
    같은 .tmp 에 동시에 쓰면 파일이 깨진다(알림이 안정성 품목을 함께 계산할 때). 이미 쓰는 중이면 건너뛴다
    (그 쓰기가 끝난 뒤의 다음 조회가 다시 저장한다)."""
    if not _SAVE_LOCK.acquire(blocking=False):
        return
    try:
        with _LOCK:
            snap = dict(_DATA_CACHE)
        tmp = _CACHE_FILE + ".tmp"
        with gzip.open(tmp, "wb") as f:
            pickle.dump(snap, f, protocol=pickle.HIGHEST_PROTOCOL)
        os.replace(tmp, _CACHE_FILE)
    except Exception:
        pass
    finally:
        _SAVE_LOCK.release()


def _load_cache_disk() -> int:
    """디스크 캐시에서 TTL 이내 항목을 메모리로 적재. 적재 수 반환."""
    try:
        if not os.path.exists(_CACHE_FILE):
            return 0
        with gzip.open(_CACHE_FILE, "rb") as f:
            snap = pickle.load(f)
        now = time.time()
        n = 0
        with _LOCK:
            for k, v in snap.items():
                text, ts = v
                if (now - ts) < _CACHE_TTL:
                    _DATA_CACHE[k] = (text, ts)
                    n += 1
            _prune_cache_locked(now)            # 상한을 낮춘 뒤 다시 시작해도 바로 지킨다
            n = min(n, len(_DATA_CACHE))
        return n
    except Exception:
        return 0


def clear_data_cache() -> int:
    """데이터 캐시 전체 무효화('데이터 새로고침'). 무효화 항목 수 반환."""
    with _LOCK:
        n = len(_DATA_CACHE)
        _DATA_CACHE.clear()
        _testtype_cache["types"] = None            # 시험종류 목록도 다음 조회 시 재조회
    try:
        if os.path.exists(_CACHE_FILE):
            os.remove(_CACHE_FILE)
    except Exception:
        pass
    return n


# ── Databricks 조회 SQL (수정판 LIMS 결과 — gold 뷰 결함을 bronze에서 직접 보정) ──
# 상세: Databricks/DATABRICKS_LIMS_INTEGRATION.md §7.1·§7.3. PLANT_CD=005, 차수(ORDER_ID)까지
# 조인해 중복 제거, 문자 결과는 RESULT_VALUE_NUMBER에서 제외(try_cast 성공 시만 채움).
#
# 규칙 단계(ruled) — OOT 결정 규칙(2026-10-04). 저장 숫자 칸 RESULT_VALUE_NUMBER 는 그대로 두고
# 새 칸 RULE_VALUE(규칙 적용 값)·EXCLUDED_REASON(뺀 까닭)만 더한다. 새 칸은 OOT 경로 넷
# (화면 oot_lot_summary · 엑셀 oot_excel · 알람 fetch_oot_rows_for_types · 넘김 oot_export)만 쓰고,
# 안정성 분석·APQR 묶어 보기는 예전 칸을 그대로 읽는다.
#  ① 거짓 0(D-3③): 원문은 0 아닌 숫자인데 저장 숫자만 0 → 값 비움, 까닭 '거짓 0'
#  ② 쉼표 숫자: 원문이 그대로는 숫자가 아니지만 쉼표를 뺀 글이 저장 숫자와 같으면 저장 숫자를 씀
#  ③ 원문에 '분'과 '초'가 함께 있고 저장 숫자가 있는 줄 → 값은 지금처럼 비우고 까닭만 '서식 결과(결정 전)'
#  ④ D-4 잠정: 같은 품목코드·시험종류·제조번호·대분류·시험항목(안정성은 같은 의뢰번호까지) 안에
#     적부가 N/A('A')가 아닌 숫자 줄이 있으면, 적부 N/A 숫자 줄은 값 비움, 까닭 '재시험 원값(잠정)'.
#     홀로 있는 N/A 줄과 제조번호가 빈 줄은 그대로 둔다.
# 조회문은 둘이다. 앞부분(_RESULTS_CTE: 중복 지우기 + ①~③ 줄 하나 규칙)은 같다.
#  - _COMMON_CTE: 화면·엑셀·안정성·APQR 이 함께 쓰는 품목 조회(_fetch_csv). ①~③ 만 — 칸만 더하므로
#    a4ef25c 와 실행 모양이 같다(창 함수는 중복 지우기 하나뿐). ④ 의 창 함수를 여기에 넣으면
#    Databricks 가 돌려주는 줄 순서가 바뀌고, 첫 줄을 골라 쓰는 안정성·APQR 응답이 바뀐다(M1).
#    화면·엑셀의 ④ 는 apply_d4 가 pandas 로 같은 규칙을 낸다.
#  - _OOT_CTE: 넘김(oot_export) 전용(알람은 승인 전 결과도 보는 _OOT_CTE_ALARM). 각자 따로 묻는 조회문이라 ④ 까지 낸다.
# 정규식·백슬래시 없이 LIKE·replace·try_cast 만 써서 Databricks 와 오프라인(DuckDB)에서 같은 글로 돈다.
#
# 모집단: 승인 전 결과도 포함한다(기본). 시험자가 시험을 마친 뒤 승인 전에 OOT 를 확인해야 하기 때문
# (2026-10-21 승인만 쓰도록 바꿨다가 같은 날 되돌림 — 최근 2주 지시의 절반가량이 승인 전이라 화면에서 사라졌다).
# 승인(ORDER_STATUS='90')만 쓰려면 환경변수 OOT_APPROVED_ONLY=1 (재배포 필요). 재시험 원값 제외(④ D-4)는 그대로.
_APPROVED_ONLY = os.getenv("OOT_APPROVED_ONLY", "0").strip() in ("1", "true", "True")
_APPROVED_SQL = "AND tor.ORDER_STATUS = '90'" if _APPROVED_ONLY else ""
_RESULTS_CTE = f"""
WITH results AS (
  SELECT
    trr.ITEM_CD,
    CASE WHEN trim(coalesce(trr.ITEM_NM_REPORT,'')) = '' THEN cii.ITEM_NM ELSE trr.ITEM_NM_REPORT END AS ITEM_NM,
    trr.LOT_NO, qbm.BIZPROCESS_NM, ttr.TESTITEM_NM, ttr.GROUP_NM, ttr.STANDARD_TEXT,
    CASE WHEN try_cast(ttr.RESULT_VALUE AS DOUBLE) IS NOT NULL THEN ttr.RESULT_VALUE_NUMBER END AS RESULT_VALUE_NUMBER,
    try_cast(nullif(trr.REQUEST_DATE,'') AS DATE) AS REQUEST_DATE,
    try_cast(nullif(trr.LOT_DATE,'') AS DATE) AS LOT_DATE,
    try_cast(nullif(trr.EXPIRE_DATE,'') AS DATE) AS EXPIRE_DATE,
    trr.REQUEST_REMARK,
    ttr.RESULT_VALUE AS RESULT_TEXT, ttr.RESULT_VALUE_NUMBER AS RESULT_NUMBER_RAW,
    trr.REQUEST_NO, trr.REQUEST_ID, tor.ORDER_ID, ttr.TESTITEM_ID, tor.ORDER_SEQ, ttr.TESTITEM_SEQ,
    ttr.RESULT_YN, ttr.RETEST_ITEM_YN, trr.BIZPROCESS_CD
  FROM `{LIMS_CATALOG}`.bronze.lims_dbo_test_request_receive trr
  LEFT JOIN `{LIMS_CATALOG}`.bronze.lims_dbo_test_order_result tor
    ON tor.PLANT_CD=trr.PLANT_CD AND tor.REQUEST_ID=trr.REQUEST_ID
  LEFT JOIN `{LIMS_CATALOG}`.bronze.lims_dbo_test_testitem_result ttr
    ON ttr.PLANT_CD=tor.PLANT_CD AND ttr.REQUEST_ID=tor.REQUEST_ID AND ttr.ORDER_ID=tor.ORDER_ID
  LEFT JOIN `{LIMS_CATALOG}`.bronze.lims_dbo_cm_item_info cii
    ON cii.PLANT_CD=trr.PLANT_CD AND cii.ITEM_CD=trr.ITEM_CD
  LEFT JOIN `{LIMS_CATALOG}`.bronze.lims_dbo_qm_bizprocess_master qbm
    ON qbm.PLANT_CD=trr.PLANT_CD AND qbm.BIZPROCESS_CD=trr.BIZPROCESS_CD
  WHERE trr.PLANT_CD='{PLANT_CD}' AND ttr.TESTITEM_ID IS NOT NULL {_APPROVED_SQL}
  QUALIFY ROW_NUMBER() OVER (
    PARTITION BY trr.PLANT_CD,trr.REQUEST_ID,tor.ORDER_ID,ttr.TESTITEM_ID
    ORDER BY ttr.UPDATE_TIME DESC, tor.UPDATE_TIME DESC
  )=1
),
ruled0 AS (
  SELECT *,
    CASE
      WHEN RESULT_VALUE_NUMBER = 0 AND try_cast(RESULT_TEXT AS DOUBLE) <> 0 THEN NULL
      WHEN RESULT_VALUE_NUMBER IS NOT NULL THEN RESULT_VALUE_NUMBER
      WHEN RESULT_NUMBER_RAW IS NOT NULL AND RESULT_TEXT LIKE '%,%'
        AND try_cast(replace(RESULT_TEXT, ',', '') AS DOUBLE) = CAST(RESULT_NUMBER_RAW AS DOUBLE)
        THEN RESULT_NUMBER_RAW
    END AS RULE_VALUE0,
    CASE
      WHEN RESULT_VALUE_NUMBER = 0 AND try_cast(RESULT_TEXT AS DOUBLE) <> 0 THEN '거짓 0'
      WHEN RESULT_VALUE_NUMBER IS NULL AND RESULT_NUMBER_RAW IS NOT NULL
        AND RESULT_TEXT LIKE '%분%' AND RESULT_TEXT LIKE '%초%' THEN '서식 결과(결정 전)'
      ELSE ''
    END AS RULE_REASON0
  FROM results
)"""

_COMMON_CTE = _RESULTS_CTE + """,
ruled AS (
  SELECT *, RULE_VALUE0 AS RULE_VALUE, RULE_REASON0 AS EXCLUDED_REASON FROM ruled0
)
"""

_OOT_CTE = _RESULTS_CTE + """,
ruled1 AS (
  SELECT *,
    max(CASE WHEN RULE_VALUE0 IS NOT NULL AND coalesce(RESULT_YN, '') <> 'A' THEN 1 ELSE 0 END) OVER (
      PARTITION BY ITEM_CD, BIZPROCESS_NM, LOT_NO, GROUP_NM, TESTITEM_NM,
        CASE WHEN BIZPROCESS_NM LIKE '%안정성%' THEN REQUEST_NO ELSE '' END
    ) AS D4_HAS_OTHER
  FROM ruled0
),
ruled AS (
  SELECT *,
    CASE WHEN D4_HAS_OTHER = 1 AND RULE_VALUE0 IS NOT NULL AND coalesce(RESULT_YN, '') = 'A'
      AND trim(coalesce(LOT_NO, '')) <> '' THEN NULL ELSE RULE_VALUE0 END AS RULE_VALUE,
    CASE WHEN D4_HAS_OTHER = 1 AND RULE_VALUE0 IS NOT NULL AND coalesce(RESULT_YN, '') = 'A'
      AND trim(coalesce(LOT_NO, '')) <> '' THEN '재시험 원값(잠정)' ELSE RULE_REASON0 END AS EXCLUDED_REASON
  FROM ruled1
)
"""

# 알람 전용: 승인 전 결과도 대상이다(2026-10-21 결정). 입력은 됐지만 아직 승인 안 된 이탈 값을 승인을
# 기다리지 않고 바로 알리려는 것 — 승인 필터만 빼고 나머지(규칙 ①~④)는 _OOT_CTE 와 같다.
_RESULTS_CTE_ALL = _RESULTS_CTE.replace(_APPROVED_SQL, "") if _APPROVED_SQL else _RESULTS_CTE
# 알람만 결과의 LIMS 수정 시각을 더 본다 — 모집단 변화로 재판정된 옛 결과를 메일에서 빼려고.
_RESULT_COLS = "ttr.RESULT_YN, ttr.RETEST_ITEM_YN,"
assert _RESULT_COLS in _RESULTS_CTE_ALL
_RESULTS_CTE_ALL = _RESULTS_CTE_ALL.replace(_RESULT_COLS, _RESULT_COLS + " ttr.UPDATE_TIME AS RESULT_UPDATE_TIME,", 1)
_OOT_CTE_ALARM = _RESULTS_CTE_ALL + _OOT_CTE[len(_RESULTS_CTE):]

# 조회문 규칙이 계산에서 뺀 줄의 까닭(서식 결과는 값이 원래 비어 있어 따로 떼지 않는다).
OOT_EXCLUDE_REASONS = ("거짓 0", "재시험 원값(잠정)", rp.STAGE_REASON)
RULE_NOTE = ("재시험 원값(잠정 규칙): LIMS 적부가 N/A 인 원시험 값은, 같은 제조번호·대분류·시험항목"
             "(안정성은 같은 의뢰)에 다른 숫자 결과가 있으면 계산에서 뺍니다. 재시험 최종 표시를 "
             "받기 전까지 쓰는 잠정 규칙입니다.")


def _sql_literal(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


_FALSE_ZERO_USE_TEXT = os.getenv("OOT_FALSE_ZERO_USE_TEXT", "1").strip() not in ("0", "false", "False")


def _row_to_korean(r: dict) -> dict:
    """Databricks 결과행(영문 컬럼) → 기존 Tableau 'OOT_추출용' CSV와 동일한 한글 컬럼 dict.

    확인_평균·확인_표준편차·OOT_구간분류_히트맵은 Tableau 계산 필드였던 자리로, 이 값들은
    kdp_core의 사업 로직(oot_lot_summary 등)이 선택 연도 범위로 항상 자체 재계산하므로
    여기서는 '정량(수치) 결과 여부' 플래그로만 채운다(1=정량, 0=정성/결과없음).

    뒤쪽 칸(결과원문~시험종류코드)은 조회문 규칙 단계가 더한 것이다. OOT 경로만 읽고,
    안정성·APQR 은 읽지 않는다(_RESULTS_CTE 주석).
    """
    v = r.get("RESULT_VALUE_NUMBER")
    is_quant = v is not None
    vs = "" if v is None else str(v)
    # OOT 경로(규칙적용값)만: 순수 숫자가 아닌 결과 원문('76 ppm'·'N/D'·'<0.05 %'·용출 6개 값)을 읽는다.
    # 안정성·APQR 이 읽는 LOT결과_0제외 는 그대로(예전 값). 규칙은 result_parse 모듈 머리말.
    rule_v, reason = r.get("RULE_VALUE"), r.get("EXCLUDED_REASON") or ""
    text, nm, grp = r.get("RESULT_TEXT"), r.get("TESTITEM_NM") or "", r.get("GROUP_NM") or ""
    kind, loq = ("숫자" if rule_v is not None else ""), None
    stage = rp.stage_of(nm)
    if reason == "거짓 0":
        # 원문은 0 아닌 숫자인데 저장 숫자만 0 — LIMS 가 글자형 칸 결과를 저장하는 방식(단위 붙은 결과와 같음).
        # 2026-10-22 전수 조사: 5,764줄 중 5,725줄이 적부 적합 → 원문 숫자를 쓴다(되돌림: OOT_FALSE_ZERO_USE_TEXT=0).
        # 안정성·APQR 이 읽는 LOT결과_0제외 에도 0 이 들어가지 않게 한다(예전엔 0 이 회귀·풀링에 섞였다).
        tv = _num(text)
        if _FALSE_ZERO_USE_TEXT and tv == tv:
            reason, vs, is_quant = "", str(tv), True
        else:
            vs, is_quant = "", False
    if stage is not None and stage >= 2:
        if rule_v is not None or not rp.is_blank_result(text):     # 2차 이상을 실제로 한 줄
            rule_v, reason, kind = None, rp.STAGE_REASON, "2차이상"
    elif rule_v is None and not reason and (str(r.get("RESULT_YN") or "") != "A" or stage == 1):
        # 다단계 시험의 1차 결과는 2차로 넘어가 적부가 N/A 여도 넣는다(1차 트렌딩은 전 로트 — PDA TR 56)
        pv, kind, loq = rp.parse_result(text, nm, grp)
        if pv is not None:
            rule_v = round(pv, 6)
        else:
            kind = ""

    def _s(x) -> str:
        return "" if x is None else str(x)
    return {
        "품목코드": r.get("ITEM_CD") or "", "품목": r.get("ITEM_NM") or "",
        "제조번호": r.get("LOT_NO") or "", "시험항목": r.get("TESTITEM_NM") or "",
        "대분류": r.get("GROUP_NM") or "", "시험기준": r.get("STANDARD_TEXT") or "",
        "LOT결과_0제외": vs, "확인_평균": vs, "확인_표준편차": "1" if is_quant else "0",
        "OOT_구간분류_히트맵": "",
        "의뢰일자": r.get("REQUEST_DATE") or "", "제조일자": r.get("LOT_DATE") or "",
        "유효기한": r.get("EXPIRE_DATE") or "", "의뢰 특이사항": r.get("REQUEST_REMARK") or "",
        "결과원문": _s(r.get("RESULT_TEXT")), "저장숫자원값": _s(r.get("RESULT_NUMBER_RAW")),
        "규칙적용값": _s(rule_v), "뺀까닭": _s(reason),
        "의뢰번호": _s(r.get("REQUEST_NO")), "REQUEST_ID": _s(r.get("REQUEST_ID")),
        "ORDER_ID": _s(r.get("ORDER_ID")), "TESTITEM_ID": _s(r.get("TESTITEM_ID")),
        "차수": _s(r.get("ORDER_SEQ")), "순번": _s(r.get("TESTITEM_SEQ")),
        "적부": _s(r.get("RESULT_YN")), "재시험": _s(r.get("RETEST_ITEM_YN")),
        "시험종류코드": _s(r.get("BIZPROCESS_CD")),
        "값해석": kind, "LOQ": "" if loq is None else str(loq),
    }


_FULL_FIELDS = ["품목코드", "품목", "제조번호", "시험항목", "대분류", "시험기준",
               "LOT결과_0제외", "확인_평균", "확인_표준편차", "OOT_구간분류_히트맵",
               "의뢰일자", "제조일자", "유효기한", "의뢰 특이사항",
               "결과원문", "저장숫자원값", "규칙적용값", "뺀까닭", "의뢰번호",
               "REQUEST_ID", "ORDER_ID", "TESTITEM_ID", "차수", "순번", "적부", "재시험",
               "시험종류코드", "값해석", "LOQ"]


def _rows_to_csv(rows: list[dict], fields: list[str]) -> str:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=fields)
    w.writeheader()
    for r in rows:
        w.writerow(r)
    return buf.getvalue()


def _fetch_csv(params: dict) -> str:
    """Databricks 조회 → 기존 Tableau 뷰 CSV와 동일한 형태의 텍스트(네트워크 호출).

    params는 기존 Tableau 뷰 파라미터 이름을 그대로 쓴다(vf_시험종류/vf_품목코드) — 호출부 불변.
    vf_품목코드가 없으면(품목 목록 조회) 가벼운 DISTINCT 조회만 수행한다.
    """
    test_type = params.get("vf_시험종류")
    item_code = params.get("vf_품목코드")
    if item_code:
        clauses, sql_params = ["BIZPROCESS_NM = :tt", "ITEM_CD = :code"], {"tt": test_type, "code": item_code}
        sql = _COMMON_CTE + "SELECT * FROM ruled WHERE " + " AND ".join(clauses)
        rows = [_row_to_korean(r) for r in dbx.query(sql, sql_params)]
        return _rows_to_csv(rows, _FULL_FIELDS)
    # 품목 목록만 필요(oot_products) — 전체 조인 없이 가벼운 DISTINCT 조회.
    sql = f"""
SELECT DISTINCT trr.ITEM_CD AS ITEM_CD,
  coalesce(nullif(trr.ITEM_NM_REPORT, ''), cii.ITEM_NM) AS ITEM_NM
FROM `{LIMS_CATALOG}`.bronze.lims_dbo_test_request_receive trr
LEFT JOIN `{LIMS_CATALOG}`.bronze.lims_dbo_cm_item_info cii
  ON cii.PLANT_CD=trr.PLANT_CD AND cii.ITEM_CD=trr.ITEM_CD
LEFT JOIN `{LIMS_CATALOG}`.bronze.lims_dbo_qm_bizprocess_master qbm
  ON qbm.PLANT_CD=trr.PLANT_CD AND qbm.BIZPROCESS_CD=trr.BIZPROCESS_CD
WHERE trr.PLANT_CD='{PLANT_CD}' AND qbm.BIZPROCESS_NM = :tt AND trr.ITEM_CD IS NOT NULL
ORDER BY ITEM_CD
"""
    rows = [{"품목코드": r.get("ITEM_CD") or "", "품목": r.get("ITEM_NM") or ""}
            for r in dbx.query(sql, {"tt": test_type})]
    return _rows_to_csv(rows, ["품목코드", "품목"])


def _view_csv(params: dict) -> str:
    """조회 결과 CSV — 인메모리 TTL 캐시. 같은 params 재조회는 즉시(네트워크 생략)."""
    # 'v2': 규칙 칸이 없는 예전 디스크 임시 저장분을 읽지 않게 하는 판 표시.
    body = "|".join(f"{k}={v}" for k, v in sorted(params.items()))
    key = "v4|" + lims_snapshot.cache_tag() + body  # 사본 결과는 판 표시를 붙여 따로 담는다
    now = time.time()
    with _LOCK:
        hit = _DATA_CACHE.get(key)
        if hit and (now - hit[1] < _CACHE_TTL):
            return hit[0]
    text = _fetch_csv(params)                       # 네트워크는 락 밖에서(병렬 조회 허용)
    if len(text) > _CACHE_MAX_CHARS:                # 상한보다 큰 하나는 담지 않는다(넣으면 캐시가 통째로 비워짐)
        return text
    key = "v4|" + lims_snapshot.answered_tag() + body  # 이번 조회에 실제로 답한 출처로 담는다
    with _LOCK:
        now = time.time()
        _DATA_CACHE[key] = (text, now)
        _prune_cache_locked(now)
    _save_cache_disk()                              # 재시작 후에도 재사용되도록 디스크 저장
    return text


# ── 시험종류 목록: Databricks에서 동적 조회(+안전 폴백) ────────────────────
_testtype_cache: dict[str, object] = {"types": None, "ts": 0.0}
_TESTTYPE_TTL = float(os.getenv("KDP_TESTTYPE_TTL_SEC", "3600"))   # 시험종류는 자주 안 바뀜 → 1시간


def _order_test_types(types: list[str]) -> list[str]:
    """알려진 순서(OOT_TEST_TYPES) 우선, 신규 항목은 뒤, 안정성은 더 뒤로."""
    pref = {t: i for i, t in enumerate(OOT_TEST_TYPES)}
    return sorted(types, key=lambda t: (pref.get(t, len(OOT_TEST_TYPES) + (1000 if "안정성" in t else 0)), t))


def _fetch_test_types() -> Optional[list[str]]:
    """실제 시험 의뢰에 쓰인 시험종류(BIZPROCESS_NM) distinct. 조회 실패 시 None(→폴백)."""
    sql = f"""
SELECT DISTINCT qbm.BIZPROCESS_NM AS BIZPROCESS_NM
FROM `{LIMS_CATALOG}`.bronze.lims_dbo_test_request_receive trr
JOIN `{LIMS_CATALOG}`.bronze.lims_dbo_qm_bizprocess_master qbm
  ON qbm.PLANT_CD=trr.PLANT_CD AND qbm.BIZPROCESS_CD=trr.BIZPROCESS_CD
WHERE trr.PLANT_CD='{PLANT_CD}' AND qbm.BIZPROCESS_NM IS NOT NULL
"""
    rows = dbx.query(sql)
    out = [str(r["BIZPROCESS_NM"]).strip() for r in rows if r.get("BIZPROCESS_NM")]
    return out or None


def fetch_oot_rows_for_types(test_types: list[str]) -> list[dict]:
    """자동 알람(oot_alarm.py)용 — 지정된 전 시험종류를 한 번에 조회하고 Databricks에서
    품목·시험종류·시험항목별 평균/표준편차/Z-score까지 계산해 ±2σ 초과 후보만 반환한다.

    kdp_core의 다른 조회(_product_df 등)는 선택 연도 범위로 평균·표준편차를 자체 재계산하므로
    원천 확인_표준편차가 '정량 여부' 플래그로만 있어도 충분하지만, 이 알람 경로는 그 값을
    그대로 메일 본문·발송이력(oot_alarm_sent.csv)에 적는다 — 따라서 여기서는 전체 이력 기준
    실제 평균·표준편차를 계산해 돌려준다(기존 Tableau 'OOT_구간분류_히트맵'과 동일한 역할).

    반환: 기존 Tableau CSV와 동일한 한글 키 dict 목록(+시험종류), ±2σ 이내(정상)는 제외.
    값은 조회문 규칙 단계의 RULE_VALUE(거짓 0·D-4 잠정은 빠지고 쉼표 숫자는 들어옴)를 쓴다.
    """
    if not test_types:
        return []
    params = {f"tt{i}": t for i, t in enumerate(test_types)}
    placeholders = ", ".join(f":{k}" for k in params)
    sql = _OOT_CTE_ALARM + f"""
SELECT ITEM_CD, ITEM_NM, LOT_NO, BIZPROCESS_NM, GROUP_NM, TESTITEM_NM, RULE_VALUE,
       RESULT_TEXT, RESULT_YN, EXCLUDED_REASON, REQUEST_NO, RESULT_UPDATE_TIME
FROM ruled
WHERE ITEM_CD IS NOT NULL AND LOT_NO IS NOT NULL AND TESTITEM_NM IS NOT NULL
  AND BIZPROCESS_NM IN ({placeholders})
  AND (RULE_VALUE IS NOT NULL OR (coalesce(EXCLUDED_REASON, '') IN ('', '거짓 0')
       AND coalesce(RESULT_TEXT, '') <> '' AND length(RESULT_TEXT) <= 200))
"""
    # 조각 단위로 읽으며 계산에 필요한 값만 남긴다 — 전 이력을 dict 로 한꺼번에 들고 있지 않게(메모리, 웹과 같은 컨테이너).
    groups: dict[tuple, list] = {}
    names: dict[tuple, str] = {}
    for r in dbx.query_iter(sql, params):
        nm, grp = r.get("TESTITEM_NM") or "", r.get("GROUP_NM") or ""
        st = rp.stage_of(nm)
        if st is not None and st >= 2:
            continue                                   # 2차 이상은 트렌딩 제외(진입 이벤트는 화면)
        reason, yn = r.get("EXCLUDED_REASON") or "", r.get("RESULT_YN") or ""
        loq, censored = None, False
        if r.get("RULE_VALUE") is not None:
            v = float(r["RULE_VALUE"])
        elif reason == "거짓 0" and not _FALSE_ZERO_USE_TEXT:
            continue
        elif yn == "A" and st != 1:
            continue                                   # 적부 N/A 원문은 다단계 1차 결과만 읽는다
        else:
            v, kind, loq = rp.parse_result(r.get("RESULT_TEXT"), nm, grp)
            if v is None:
                continue
            censored = kind in rp.CENSORED_KINDS
        tt = r.get("BIZPROCESS_NM") or ""
        key = (r.get("ITEM_CD"), tt, grp, nm)
        names.setdefault(key, r.get("ITEM_NM") or "")
        req = str(r.get("REQUEST_NO") or "") if "안정성" in tt else ""
        groups.setdefault(key, []).append((v, censored, loq, sys.intern(str(r.get("LOT_NO") or "")),
                                           yn == "A", sys.intern(req),
                                           sys.intern(str(r.get("RESULT_UPDATE_TIME") or "")[:10])))
    out = []
    # 안정성은 시점을 섞은 μ±σ 가 아니라 배치 회귀선 잔차/σ 로 판정한다(2026-12-07 '회귀 잔차로 통일' —
    # 화면 LOT ⚠·안정성 화면과 같은 stab_resid_points). 최근 STAB_ALARM_SCAN_DAYS 안에 수정된 결과가 있는
    # 품목만 다시 계산한다(메일은 어차피 최근 수정분만 — oot_alarm.RECENT_DAYS). 계산이 실패한 품목은 옛 σ 판정.
    stab_keys = {k for k in groups if "안정성" in (k[1] or "")}
    scan_from = (kst.now() - timedelta(days=STAB_ALARM_SCAN_DAYS)).strftime("%Y-%m-%d")
    stab_products: dict = {}
    for key in stab_keys:
        if any(x[6] >= scan_from for x in groups[key]):
            stab_products.setdefault((key[0], key[1]), []).append(key)
    sigma_fallback: set = set()   # 최근 수정이 없는 안정성 품목은 메일 대상이 아니라 계산하지 않는다

    def _one(pk):
        item_cd, tt = pk
        keys = stab_products[pk]
        try:
            return pk, _stab_alarm_rows(item_cd, tt, {k: groups[k] for k in keys}, names.get(keys[0], ""))
        except Exception as e:
            print(f"[알림] 안정성 회귀 잔차 계산 실패({type(e).__name__}) — 그 품목은 σ 판정으로", flush=True)
            return pk, None
    if stab_products:
        # 품목마다 안정성·완제품 자료를 따로 읽으므로 몇 개씩 함께 돌린다(점검 한 번이 너무 길어지지 않게)
        with ThreadPoolExecutor(max_workers=min(4, len(stab_products))) as ex:
            for pk, rows in ex.map(_one, sorted(stab_products)):
                if rows is None:
                    sigma_fallback.update(stab_products[pk])
                else:
                    out.extend(rows)
    for key, items in groups.items():
        if key in stab_keys and key not in sigma_fallback:
            continue
        # D-4 잠정(화면 apply_d4 와 같은 규칙): 같은 로트(안정성은 같은 의뢰)에 적부 N/A 가 아닌 값이 있으면
        # 적부 N/A 값은 뺀다. 제조번호가 빈 줄은 그대로.
        has_other = {(x[3], x[5]) for x in items if not x[4] and x[3].strip()}
        items = [x for x in items if not (x[4] and x[3].strip() and (x[3], x[5]) in has_other)]
        stt = _base_stats([x[0] for x in items])
        if not stt or not stt[3]:
            continue
        mean_v, _sd_raw, _R, sd_v = stt
        loqs = [x[2] for x in items if x[2] is not None]
        loq = max(loqs) if loqs else None
        item_cd, tt, grp, nm = key
        for v, censored, _l, lot, _na, req, updated in items:
            z = rp.judge_z((v - mean_v) / sd_v, v, loq, censored)
            az = abs(z)
            if az <= 2:
                continue
            out.append({
                "시험종류": tt or "", "품목": names.get(key, ""), "품목코드": item_cd or "", "제조번호": lot,
                "대분류": grp, "시험항목": nm, "LOT결과_0제외": str(round(v, 6)),
                "OOT_구간분류_히트맵": "관리이탈 (±3σ 초과)" if az > 3 else "주의 (±2σ~±3σ)",
                "확인_평균": str(round(mean_v, 4)), "확인_표준편차": str(round(sd_v, 4)), "수정일": updated,
                "의뢰번호": req,                       # 안정성만(시점마다 의뢰가 따로), 그 밖은 빈 값
            })
    return out


STAB_ALARM_SCAN_DAYS = int(os.getenv("OOT_STAB_ALARM_SCAN_DAYS", "31"))


def _stab_alarm_rows(item_cd: str, tt: str, key_items: dict, item_name: str) -> list[dict]:
    """알림용 안정성 후보 — stab_resid_points 의 주의·관리이탈 점을 알림 줄 꼴로.

    수정일·품목명은 알림 조회 줄에서 (대분류·시험항목·제조번호·의뢰번호)로 찾는다. 0개월 출하시험 점
    (의뢰번호 없음)은 완제품 알림 몫이라 뺀다.
    """
    # 열쇠는 앞뒤 공백을 지워 맞춘다(stability_df 가 공백을 지운다 — 못 맞추면 수정일이 비어 메일에서 빠진다)
    upd: dict = {}
    upd_lot: dict = {}
    for (_cd, _tt, grp, nm), items in key_items.items():
        for x in items:
            lot, req, updated = x[3].strip(), x[5].strip(), x[6]
            k = (str(grp).strip(), str(nm).strip(), lot, req)
            if updated > upd.get(k, ""):
                upd[k] = updated
            if updated > upd_lot.get((lot, req), ""):
                upd_lot[(lot, req)] = updated
    out = []
    for p in stab_resid_points(item_cd, tt):
        if p["status"] not in ("관리이탈", "주의") or not p["req"]:
            continue
        b, rq = p["batch"].strip(), p["req"].strip()
        updated = upd.get((p["group"].strip(), p["item"].strip(), b, rq)) or upd_lot.get((b, rq), "")
        out.append({
            "시험종류": tt, "품목": item_name, "품목코드": item_cd, "제조번호": p["batch"],
            "대분류": p["group"], "시험항목": p["item"], "LOT결과_0제외": str(round(p["value"], 6)),
            "OOT_구간분류_히트맵": "관리이탈 (±3σ 초과)" if p["status"] == "관리이탈" else "주의 (±2σ~±3σ)",
            "확인_평균": (f"{round(p['pred'], 4)} (회귀 예측)" if p["basis"] == "회귀 잔차"
                         else f"{round(p['pred'], 4)} (시점 부족 — 전체 평균)"),
            "확인_표준편차": str(round(p["sigma"], 4)),
            "수정일": updated, "의뢰번호": p["req"],
        })
    return out


def oot_test_types() -> list[str]:
    """시험종류 드롭다운 목록 — 경량 뷰 동적 조회 우선, 실패 시 하드코딩 폴백. TTL 캐시."""
    with _LOCK:
        cached = _testtype_cache["types"]
        if cached and (time.monotonic() - float(_testtype_cache["ts"]) < _TESTTYPE_TTL):
            return list(cached)                     # type: ignore[arg-type]
    try:
        fetched = _fetch_test_types()
    except Exception:
        fetched = None
    result = _order_test_types(fetched) if fetched else list(OOT_TEST_TYPES)
    with _LOCK:
        _testtype_cache["types"] = result
        _testtype_cache["ts"] = time.monotonic()
    return list(result)


def stab_test_types() -> list[str]:
    """안정성 시험종류(동적 목록에서 파생)."""
    return [t for t in oot_test_types() if "안정성" in t]


# ── 유틸 ─────────────────────────────────────────────────────────────────────
def _num(x) -> float:
    try:
        return float(str(x).replace(",", "").strip())
    except (ValueError, TypeError):
        return float("nan")


def _oot_status(s) -> str:
    s = str(s or "")
    if "주의" in s:                 # '주의 (±2σ~±3σ)'에 3σ가 들어있어 주의를 먼저 판정
        return "주의"
    if "관리이탈" in s or "초과" in s:
        return "관리이탈"
    if "정상" in s:
        return "정상"
    return "데이터부족"


_QUAL_KW = ("불검출", "성상", "현탁액", "반점", "Rf", "S/N", "일치", "검액",
            "음성", "양성", "적합하다", "투명", "색상")
# 단위 토큰(긴 것부터 매칭 — ng/pg 등 g로 시작하는 단위가 g에 먹히지 않도록 순서 중요)
_UNIT = r"(?:mg|㎎|ng|㎍|μg|㎍|ug|pg|kg|g|%|ppm|ppb|IU|CFU)"


_RE_THOUSANDS = re.compile(r"(?<=\d),(?=\d{3}(?!\d))")          # 5,000 → 5000
_RE_NUM_UNIT = re.compile(r"(\d+\.?\d*)\s*" + _UNIT)
_RE_DIR = re.compile(r"\s*(?:\([^)]*\)\s*)?(이하|미만|이내|이상|초과)")   # 숫자·단위 바로 뒤의 방향 말
_RE_TEMP_RANGE = re.compile(r"[+\-−]?\d+\.?\d*\s*[∼~〜–—\-]\s*[+\-−]?\d+\.?\d*\s*(?:℃|°\s*C|도\b)")
_RE_SCI = re.compile(r"(?:(\d+\.?\d*)\s*[x×X\*]\s*)?10\s*(?:\^|\*\*)\s*([+\-−]?\d+)")
_RE_PREFIX_LE = re.compile(r"(?:≤|=<|NMT|Not more than)\s*(\d+\.?\d*)(\s*" + _UNIT + r")?", re.I)
_RE_PREFIX_GE = re.compile(r"(?:≥|>=|NLT|Not less than)\s*(\d+\.?\d*)(\s*" + _UNIT + r")?", re.I)


def _sci_value(m) -> float:
    return float(m.group(1) or 1) * 10 ** int(m.group(2).replace("−", "-"))


def parse_criterion(text):
    """시험기준 텍스트 → (규격하한, 규격상한). stability_page.parse_criterion 과 같은 규칙에 더해
    - 천 단위 쉼표를 뺀다("5,000 ppm 이하" → 상한 5000, 예전엔 000 → 0).
    - 숫자가 여럿이면 '이상/이하' 말이 바로 뒤따르는 마지막 것을 쓴다
      ("30 % 에탄올 … 10.0 % 이상" → 하한 10.0, "Q + 10 % 이상 (85 % 이상)" → 하한 85).
      그런 숫자가 없으면 예전처럼 첫 숫자.
    """
    if text is None or (isinstance(text, float) and np.isnan(text)):
        return (None, None)
    s = str(text).strip()
    if not s or any(k in s for k in _QUAL_KW):
        return (None, None)
    s = _RE_THOUSANDS.sub("", s)
    s = _RE_TEMP_RANGE.sub(" ", s)                    # '2 ~ 8 ℃ 에서 …' 의 보관 온도는 규격이 아니다
    s = _RE_SCI.sub(lambda m: f"{_sci_value(m):g}", s)   # '1.0 x 10^2' · '10^3' → 100 · 1000
    s = _RE_PREFIX_LE.sub(lambda m: f"{m.group(1)}{m.group(2) or ''} 이하", s)   # '≤ 0.5 %' · 'NMT 0.5%'
    s = _RE_PREFIX_GE.sub(lambda m: f"{m.group(1)}{m.group(2) or ''} 이상", s)   # '≥ 90 %' · 'NLT 90%'
    m = re.search(r"([+\-−]?\d+\.?\d*)\s*[∼~〜–—\-]\s*([+\-−]?\d+\.?\d*)", s)
    if m:
        return (float(m.group(1).replace("−", "-")), float(m.group(2).replace("−", "-")))
    cands = list(_RE_NUM_UNIT.finditer(s))
    if not cands:
        return (None, None)
    sel, word = cands[0], None
    lo_c = hi_c = None   # 방향 말이 붙은 마지막 하한·상한 숫자 — '90 % 이상 110 % 이하' 를 한 쌍으로
    for c in cands:
        d = _RE_DIR.match(s, c.end())
        if d:
            sel, word = c, d.group(1)
            if word in ("이상", "초과"):
                lo_c = float(c.group(1))
            else:
                hi_c = float(c.group(1))
    if lo_c is not None and hi_c is not None and lo_c < hi_c:
        return (lo_c, hi_c)
    val = float(sel.group(1))
    if word is None:
        word = next((w for w in ("이하", "미만", "이내", "이상", "초과") if w in s), None)
    if word in ("이하", "미만", "이내"):   # '이내'도 상한(붕해 등)
        return (None, val)
    if word in ("이상", "초과"):
        return (val, None)
    return (None, None)


def parse_unit(text):
    """시험기준 텍스트 → 단위 문자열(%, mg/100mL, ppm 등). 없으면 ''."""
    if text is None or (isinstance(text, float) and np.isnan(text)):
        return ""
    s = str(text)
    if any(k in s for k in _QUAL_KW):
        return ""
    # 숫자 뒤 단위 토큰(복합단위 mg/100mL·CFU/mL, 분모의 한글 단위 mg/1환·mg/1정 포함).
    m = re.search(r"\d[\d.,]*\s*(%|[A-Za-zµμ㎍㎎]+(?:\s*/\s*[\dA-Za-z가-힣]+)*)", s)
    if not m:
        return ""
    return re.sub(r"\s+", "", m.group(1))


def spec_text(lo, hi, unit):
    """규격 (하한, 상한, 단위) → 사람이 읽는 표기."""
    u = (" " + unit) if unit else ""
    if lo is not None and hi is not None:
        return f"{lo:g} ~ {hi:g}{u}".strip()
    if lo is not None:
        return f"{lo:g}{u} 이상".strip()
    if hi is not None:
        return f"{hi:g}{u} 이하".strip()
    return "—"


def _year_of(lot: str) -> str:
    return ("20" + lot[:2]) if lot[:2].isdigit() else "기타"


def _parse_date(s):
    """'2021. 8. 13.' / '2024-08-12' → date. 실패 시 None."""
    from datetime import date
    m = re.search(r"(\d{4})\D+(\d{1,2})\D+(\d{1,2})", str(s or ""))
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def _approved_months(mfg, exp):
    """허가 유효기간(개월) = 유효기한 − 제조일자. 가장 가까운 정수 개월로 반올림."""
    a, b = _parse_date(mfg), _parse_date(exp)
    if not a or not b:
        return None
    days = (b - a).days
    return int(round(days / 30.4375)) if days > 0 else None


# ── OOT ──────────────────────────────────────────────────────────────────────
def oot_products(test_type: str = "완제품") -> list[dict]:
    """(품목코드, 품목) 고유 목록. 2열만 추출(경량)."""
    text = _view_csv({"vf_시험종류": test_type})
    seen: dict[str, str] = {}
    for row in csv.DictReader(io.StringIO(text)):
        code = (row.get("품목코드") or "").strip()
        if code and code not in seen:
            seen[code] = (row.get("품목") or "").strip()
    return [{"code": k, "name": v} for k, v in sorted(seen.items())]


def prewarm() -> None:
    """기동 시 자주 쓰는 데이터 캐시 적재(백그라운드 호출용). 실패 무시.
    ① 완제품 품목목록  ② 자주/크게 조회되는 품목의 데이터(완제품·장기)를 미리 받아둠.
    대상 품목코드는 env KDP_WARM_CODES(콤마구분)로 조정. 캐시 6시간이면 재기동 후에도 빠름."""
    _load_cache_disk()                              # 재시작 후 이전 캐시 즉시 재사용(디스크)
    try:
        oot_products("완제품")
    except Exception:
        pass
    codes = [c.strip() for c in os.getenv(
        "KDP_WARM_CODES", "10024,29228,23260,23262,23263,23149,23150").split(",") if c.strip()]
    for code in codes:
        for tt in ("완제품", "장기 안정성시험(Long Term)"):
            try:
                _product_df(code, tt)   # _DATA_CACHE 적재(첫 사용자 조회를 즉시로)
            except Exception:
                pass


def _product_df(code: str, test_type: str) -> pd.DataFrame:
    text = _view_csv({"vf_품목코드": str(code), "vf_시험종류": test_type})
    return pd.DataFrame(list(csv.DictReader(io.StringIO(text))))


def _we_run_rules(zs: list) -> tuple:
    """Western Electric 연속 규칙(동일 방향).
    Rule2: 연속 3점 중 2점이 2σ 초과 · Rule3: 연속 5점 중 4점이 1σ 초과.
    입력 zs는 시간순 z-score. 규칙에 관여하는(한계 초과) 점만 True로 표시.
    반환: (r2_flags, r3_flags) — 각 zs와 같은 길이의 bool 리스트."""
    n = len(zs)
    r2 = [False] * n
    r3 = [False] * n
    for i in range(2, n):                                  # Rule2: 3점 창
        for side in (1, -1):
            hits = [j for j in (i - 2, i - 1, i) if zs[j] * side > 2]
            if len(hits) >= 2:
                for j in hits:
                    r2[j] = True
    for i in range(4, n):                                  # Rule3: 5점 창
        for side in (1, -1):
            hits = [j for j in range(i - 4, i + 1) if zs[j] * side > 1]
            if len(hits) >= 4:
                for j in hits:
                    r3[j] = True
    return r2, r3


def _we_rule_groups(zs: list) -> dict:
    """_we_run_rules 와 같은 창으로, 점마다 '함께 걸린 점들'을 모은다(화면 설명용 — 판정은 _we_run_rules).
    반환: {점 번호: [(규칙 이름, 방향 +1/-1, [함께 걸린 점 번호…]), …]}."""
    acc = {}
    for size, need, lim, name in ((3, 2, 2, "연속3중2점 >2σ"), (5, 4, 1, "연속5중4점 >1σ")):
        for i in range(size - 1, len(zs)):
            for side in (1, -1):
                hits = [j for j in range(i - size + 1, i + 1) if zs[j] * side > lim]
                if len(hits) >= need:
                    for j in hits:
                        acc.setdefault((j, name, side), set()).update(hits)
    out = {}
    for (j, name, side), mem in sorted(acc.items()):
        out.setdefault(j, []).append((name, side, sorted(mem)))
    return out


def _ord_series(pdf: pd.DataFrame) -> pd.Series:
    """시계열 정렬키(_ord) — 화면 관리도·엑셀 보고서가 같은 LOT 순서를 쓰도록 한곳에서 만든다.
    의뢰일자(원료 등 제조번호 채번이 불규칙한 경우) 우선, 없으면 제조번호.
    원료시험은 제조번호가 M25-002/ZA0262302처럼 혼재 → 의뢰일자순이 실제 접수 순서."""
    lot = pdf["제조번호"].astype(str)
    date_col = next((c for c in ["의뢰일자", "접수일자", "제조일자"] if c in pdf.columns), None)
    if not date_col:
        return lot
    _d = pdf[date_col].map(lambda s: (_parse_date(s).isoformat() if _parse_date(s) else ""))
    # 날짜가 대부분 있으면 날짜 우선(동일 날짜는 제조번호로 안정 정렬), 아니면 제조번호.
    has_date = (_d != "").mean() >= 0.5 if len(_d) else False
    return (_d + "|" + lot) if has_date else lot


def judge_rows(pdf: pd.DataFrame, year: Optional[str] = None) -> tuple[pd.DataFrame, dict]:
    """줄별 판정(반올림 전 값). 화면(oot_lot_summary)과 넘김 파일(oot_export)이 함께 쓴다.

    year 지정('전체' 제외) 시: 해당 연도(제조번호 앞 2자리) LOT만 대상으로
    시험항목별 평균·±3σ를 재계산해 OOT를 재판정(APQR 연도별 관점).
    year 미지정/'전체' 시에도 아래 로직이 항상 전 이력 기준으로 자체 재계산한다
    (원천 확인_평균/확인_표준편차는 쓰지 않음 — _row_to_korean 주석 참고).

    평균·σ·연속 규칙은 '대분류+시험항목' 묶음마다 따로 낸다(D-3① — 같은 이름이라도 대분류가 다르면 다른 항목).

    반환: (줄 표, 요약) — 줄 표에는 _v·_mu·_sd·_sd_raw·_base_n·_rules·_상태·_ord 칸이 붙는다.
          요약은 {name, years, sample_info}.
    """
    pdf = pdf.copy()
    if "대분류" not in pdf.columns:
        pdf["대분류"] = ""
    name = str(pdf.get("품목", pd.Series([""])).iloc[0]) if ("품목" in pdf and len(pdf)) else ""
    val_col = next((c for c in ["LOT결과_0제외", "시험결과_유효", "평균 시험결과"] if c in pdf.columns), None)
    pdf["_상태"] = pdf["OOT_구간분류_히트맵"].map(_oot_status)
    pdf["_sd_t"] = pdf["확인_표준편차"].map(_num)          # Tableau σ(정량 판별용)
    pdf["_sd"] = pdf["_sd_t"]
    pdf["_mu"] = pdf["확인_평균"].map(_num)
    pdf["_v"] = pdf[val_col].map(_num) if val_col else float("nan")
    if "규칙적용값" in pdf.columns:
        # 조회문 규칙 단계를 거친 값(쉼표 숫자는 들어오고 거짓 0·D-4 잠정은 빠짐)으로 계산 — OOT 경로만.
        pdf["_sd_t"] = pdf["규칙적용값"].map(lambda s: 1.0 if str(s).strip() else 0.0)
        pdf["_sd"] = pdf["_sd_t"]
        pdf["_v"] = pdf["규칙적용값"].map(_num)
    # 줄 열쇠(의뢰·차수·시험항목 번호) — 같은 날·같은 로트 줄의 순서를 실행마다 같게 한다.
    if {"REQUEST_ID", "ORDER_ID", "TESTITEM_ID"} <= set(pdf.columns):
        pdf["_rowkey"] = (pdf["REQUEST_ID"].astype(str) + "|" + pdf["ORDER_ID"].astype(str) + "|"
                          + pdf["TESTITEM_ID"].astype(str))
    else:
        pdf["_rowkey"] = ""
    pdf["_year"] = pdf["제조번호"].astype(str).map(_year_of)
    pdf["_ord"] = _ord_series(pdf)

    # 선택기용 연도 목록은 전체 데이터 기준(필터 전)
    years = sorted({y for y in pdf["_year"] if y != "기타"}, reverse=True)
    if bool((pdf["_year"] == "기타").any()):
        years.append("기타")

    sample_base = {}   # (대분류, 시험항목) -> {"n"} (기준선 표본 정보)
    base = {}          # (대분류, 시험항목) -> {"mu","sd","sd_raw","R","n"}
    sample_info = None                 # 상단 표본 안내(로트 기준)
    rule_tags = {}                     # pdf index -> [연속규칙 태그]
    rule_info = {}                     # pdf index -> [{rule, side, lots}] (화면 설명용 — 함께 걸린 LOT)
    MIN = 20
    # 표시·판정 대상 로트: 연도 선택 시 그 연도만(보충 없음), '전체'면 전 이력.
    # 어느 경우든 μ·σ는 대상 로트의 실제 값으로 재계산(Tableau 사전값 미사용) → 일관 판정.
    if bool(year) and year != "전체":
        pdf = pdf[pdf["_year"] == year].copy()                  # 그 연도 로트만
    else:
        pdf = pdf.copy()                                        # 전체 이력(=최대한 많은 표본)

    if not pdf.empty:
        nlot = int(pdf["제조번호"].astype(str).nunique())
        sample_info = {"lots": nlot, "min": MIN, "short": nlot < MIN,
                       "mode": ("전체" if (not year or year == "전체") else str(year))}
        # 시험항목별 μ·σ(ddof=1) = 대상 로트의 정량 값(정성 σ_t≤0 제외).
        # σ 하한(분해능 보정): 보고값이 정수 등으로 반올림돼(예: 수분 24) σ가 측정 분해능보다
        # 작아지면 1단위 차이가 3σ로 과대 판정됨. 분해능 R(서로 다른 값 간 최소 간격)을 σ 하한으로
        # 적용 → 1단위 차이 ≈ 1σ. 연속(잘 분해된) 데이터는 R이 작아 자동 무효(완제품 등 영향 없음).
        for (gr, it), grp in pdf.groupby(["대분류", "시험항목"]):
            # 값 순서로 더한다 — 조회 줄 순서가 실행마다 달라도(병렬 조회) 평균·σ 끝자리가 같게(같은 자료 = 같은 판)
            vals = grp.loc[grp["_sd_t"] > 0, "_v"].dropna().tolist()
            n = len(vals)
            stt = _base_stats(vals)
            mu, sd_raw, R, sd = stt if stt else (float("nan"), float("nan"), 0.0, float("nan"))
            loqs = [x for x in (grp["LOQ"].map(_num) if "LOQ" in grp.columns else []) if x == x]
            loq = max(loqs) if loqs else None                              # 정량한계(결과의 '<x' 에서)
            base[(str(gr), str(it))] = {"mu": mu, "sd": sd, "sd_raw": sd_raw, "R": R, "n": n, "loq": loq}
            sample_base[(str(gr), str(it))] = {"n": n}

        keys = list(zip(pdf["대분류"].astype(str), pdf["시험항목"].astype(str)))
        pdf["_mu"] = [base.get(k, {}).get("mu", float("nan")) for k in keys]
        pdf["_sd"] = [base.get(k, {}).get("sd", float("nan")) for k in keys]
        pdf.loc[pdf["_sd_t"] <= 0, "_sd"] = float("nan")        # 정성 행은 제외 유지

        # ── 판정: 단일점(±3σ/±2σ) + 관리도 연속 규칙(Western Electric Rule 2·3) ──
        # Rule1: 1점 >3σ = 관리이탈 · Rule2: 연속 3점 중 2점 >2σ(동일방향) = 경향이탈
        # Rule3: 연속 5점 중 4점 >1σ(동일방향) = 경향이탈. 시계열은 제조번호(로트) 오름차순.
        status_map, z_map = {}, {}
        for _key, grp in pdf.groupby(["대분류", "시험항목"]):
            q = grp[(grp["_sd"] > 0) & grp["_v"].notna() & grp["_mu"].notna()]
            q = q.sort_values(["_ord", "_rowkey"], kind="mergesort")   # 시간순, 같으면 줄 열쇠순(안정 정렬)
            idx = q.index.tolist()
            zs = ((q["_v"] - q["_mu"]) / q["_sd"]).tolist()
            # 판정 z: 불검출·정량한계 미만은 이탈로 보지 않고, OOT 상한 = max(μ+kσ, LOQ)(rp.judge_z)
            _loq = base.get((str(_key[0]), str(_key[1])), {}).get("loq")
            _cens = (q["값해석"].astype(str).isin(rp.CENSORED_KINDS).tolist() if "값해석" in q.columns
                     else [False] * len(zs))
            zs = [rp.judge_z(z, v, _loq, c) for z, v, c in zip(zs, q["_v"].tolist(), _cens)]
            for ix, z in zip(idx, zs):
                z_map[ix] = z
            r2, r3 = _we_run_rules(zs)
            groups = _we_rule_groups(zs)
            lots_q = q["제조번호"].astype(str).tolist()
            for k, ix in enumerate(idx):
                z, az, tags = zs[k], abs(zs[k]), []
                if r2[k]:
                    tags.append("연속3중2점 >2σ")
                if r3[k]:
                    tags.append("연속5중4점 >1σ")
                if az > 3:
                    st = "관리이탈"
                elif tags:
                    st = "경향이탈"
                elif az > 2:
                    st = "주의"
                else:
                    st = "정상"
                status_map[ix] = st
                if tags:
                    rule_tags[ix] = tags
                    rule_info[ix] = [{"rule": nm, "side": "높음" if sd_ > 0 else "낮음",
                                      "lots": list(dict.fromkeys(lots_q[j] for j in mem))}   # 한 LOT 두 줄이면 한 번만
                                     for nm, sd_, mem in groups.get(k, [])]
        pdf["_상태"] = pdf.index.map(lambda i: status_map.get(i, "데이터부족"))
        pdf["_z"] = pdf.index.map(lambda i: z_map.get(i, float("nan")))

    # 줄마다 기준선 정보(σ 원값·표본 수)와 연속 규칙 태그를 붙인다 — 로트 묶기·넘김 파일용.
    keys = list(zip(pdf["대분류"].astype(str), pdf["시험항목"].astype(str)))
    pdf["_sd_raw"] = [base.get(k, {}).get("sd_raw", float("nan")) for k in keys]
    pdf["_base_n"] = pd.Series([sample_base[k]["n"] if k in sample_base else None for k in keys],
                               index=pdf.index, dtype=object)
    pdf["_rules"] = pd.Series([rule_tags.get(i, []) for i in pdf.index], index=pdf.index, dtype=object)
    pdf["_loq"] = pd.Series([base.get(k, {}).get("loq") for k in keys], index=pdf.index, dtype=object)
    pdf["_rule_info"] = pd.Series([rule_info.get(i) for i in pdf.index], index=pdf.index, dtype=object)
    return pdf, {"name": name, "years": years, "sample_info": sample_info}


def lots_from_judged(pdf: pd.DataFrame) -> list[dict]:
    """judge_rows 결과를 LOT 별로 묶는다(화면 응답의 lots). 최신(의뢰일자/제조번호)순."""
    lots = []
    for lot, g in pdf.groupby(pdf["제조번호"].astype(str)):
        lot = str(lot).strip()
        if not lot:
            continue
        judged = g[g["_sd"] > 0]                       # 정성/데이터부족(σ 0·NULL) 제외
        crit = int((judged["_상태"] == "관리이탈").sum())
        trend = int((judged["_상태"] == "경향이탈").sum())
        warn = int((judged["_상태"] == "주의").sum())
        normal = int((judged["_상태"] == "정상").sum())
        qual = int(len(g) - len(judged))
        def _item(r):
            d = _item_core(r)
            loq = r.get("_loq")
            if loq is not None and loq == loq:
                d["loq"] = loq                             # OOT 상한 = max(μ+3σ, LOQ)
            kind = str(r.get("값해석") or "")
            if kind and kind != "숫자":
                d["valKind"] = kind                        # 숫자+단위·불검출·정량한계미만·여러값평균
            raw_t = r.get("결과원문")
            txt = "" if raw_t is None or (isinstance(raw_t, float) and raw_t != raw_t) else str(raw_t).strip()
            if txt and txt.lower() != "nan":
                d["text"] = txt[:40]                       # LIMS 결과 원문 — 화면이 보고 자릿수 그대로 보이게(0.50 → '0.500' 방지)
            ri = r.get("_rule_info")
            if isinstance(ri, list) and ri:
                d["ruleInfo"] = ri                         # 경향이탈 설명 — 규칙·방향·함께 걸린 LOT
            return d

        def _item_core(r):
            z = r["_z"] if "_z" in r else ((r["_v"] - r["_mu"]) / r["_sd"] if r["_sd"] else float("nan"))
            it = str(r.get("시험항목", ""))
            spec_lo, spec_hi = parse_criterion(r.get("시험기준"))   # 규격 하한·상한(관리도 기준선용)
            sd_raw = r["_sd_raw"]
            floored = bool(sd_raw is not None and not np.isnan(sd_raw)
                           and r["_sd"] and r["_sd"] > sd_raw + 1e-12)
            return {
                "name": it, "group": str(r.get("대분류", "")), "status": r["_상태"],
                "val": None if np.isnan(r["_v"]) else _sig6(r["_v"]),   # 유효숫자 6자리(0.00012 가 0.0001 로 잘리지 않게)
                "mean": None if np.isnan(r["_mu"]) else round(float(r["_mu"]), 4),
                "sd": None if np.isnan(r["_sd"]) else round(float(r["_sd"]), 4),
                "sdRaw": (None if (sd_raw is None or np.isnan(sd_raw)) else round(float(sd_raw), 4)),
                "sdFloored": floored,                      # 분해능 σ 하한 적용 여부
                "z": None if np.isnan(z) else round(float(z), 3),
                "baseN": r["_base_n"],                     # 기준선 표본수
                "rules": r["_rules"],                      # 연속규칙 태그(경향이탈)
                "specLo": spec_lo, "specHi": spec_hi,      # 규격 하한/상한(mg 등)
                "spec": (str(r.get("시험기준")).strip() if r.get("시험기준") is not None else None),
            }
        _flag = judged[judged["_상태"].isin(["주의", "관리이탈", "경향이탈"])]
        items = [_item(r) for _, r in _flag.iterrows()]
        items.sort(key=lambda it: ({"관리이탈": 3, "경향이탈": 2, "주의": 1}.get(it["status"], 0),
                                   abs(it["z"]) if it["z"] is not None else 0), reverse=True)
        normal_items = [_item(r) for _, r in judged[judged["_상태"] == "정상"].iterrows()]
        normal_items.sort(key=lambda it: abs(it["z"]) if it["z"] is not None else 0, reverse=True)
        seq = str(g["_ord"].iloc[0]) if "_ord" in g else lot     # 시계열 정렬키(의뢰일자|제조번호)
        lots.append({"lot": lot, "year": _year_of(lot), "normal": normal, "warn": warn,
                     "crit": crit, "trend": trend, "qual": qual, "flagged": bool(items),
                     "seq": seq, "items": items, "normalItems": normal_items})

    lots.sort(key=lambda l: l["seq"], reverse=True)              # 최신(의뢰일자/제조번호)순
    return lots


def oot_lot_summary(code: str, test_type: str = "완제품", year: Optional[str] = None) -> dict:
    """선택 품목의 LOT별 판정 요약. 한 번의 Databricks 호출로 전 LOT 계산.

    계산은 judge_rows(줄별 판정) → lots_from_judged(LOT 묶기). year 뜻은 judge_rows 참고.

    반환: {code, name, lots:[{lot, year, normal, warn, crit, qual, flagged,
            items:[{name, val, mean, sd, z, status}]}], years:[...]}
    """
    pdf = apply_d4(_product_df(code, test_type), test_type)
    if pdf.empty or "제조번호" not in pdf.columns:
        return {"code": code, "name": "", "lots": [], "years": ["전체"]}
    kept, dropped = split_excluded(pdf)                # 정성 개수에 섞이지 않게 먼저 떼어 낸다
    judged, info = judge_rows(kept, year)
    lots = lots_from_judged(judged)
    excluded, per_lot = _excluded_summary(dropped, year)
    events, entered = stage_events(pdf)
    for lot in lots:
        lot["excluded"] = per_lot.get(lot["lot"], {})
        if entered.get(lot["lot"]):
            lot["stageEntered"] = entered[lot["lot"]]
    out = {"code": code, "name": info["name"], "lots": lots,
           "years": ["전체"] + info["years"], "sampleInfo": info["sample_info"],
           "excluded": excluded, "ruleNote": RULE_NOTE}
    if "안정성" in str(test_type):
        # 안정성 LOT ⚠ 는 시점을 섞은 μ±σ 가 아니라 배치 회귀선 잔차/σ 로 낸다(2026-12-07 '회귀 잔차로 통일').
        # 시간에 따른 감소는 OOT 가 아니다. 계산을 못 하면 ⚠ 를 끄고 그 사실을 알린다(옛 σ 판정으로 되돌리지 않음).
        try:
            flags = stab_lot_flags(code, test_type)
            out["stabBasis"] = "회귀 잔차"
        except Exception as e:
            print(f"[안정성OOT] 회귀 잔차 판정 실패({type(e).__name__}) — LOT ⚠ 표시 없음", flush=True)
            flags, out["stabBasis"] = {}, "산출 실패"
        for lot in lots:
            f = flags.get(lot["lot"])
            lot["flagged"] = bool(f)
            lot["stabCrit"] = f["crit"] if f else 0
            lot["stabWarn"] = f["warn"] if f else 0
            lot["stabItems"] = f["items"] if f else []
    if events:
        out["stageEvents"] = events
    return out


_SD_EPS = 1e-9             # 이보다 작은 σ(상대)는 0 — 같은 값들의 부동소수 찌꺼기


def _base_stats(vals: list) -> Optional[tuple]:
    """(μ, σ원값, 분해능 R, 판정 σ) — 화면(judge_rows)·넘김·알람이 같은 계산을 쓴다. 표본 2개 미만이면 None.

    - σ 는 표본 표준편차(ddof=1). 값이 모두 같을 때의 부동소수 찌꺼기 σ 는 0.
    - 판정 σ = max(σ원값, R). R(서로 다른 값의 최소 간격)은 서로 다른 값이 3개 이상일 때만 — 보고값 반올림으로
      σ 가 분해능보다 작아져 1단위 차이가 3σ 로 과대 판정되는 것을 막고, {0(불검출), 76} 처럼 두 값뿐인
      '처음 검출'은 그대로 이탈로 잡는다.
    """
    vals = sorted(float(v) for v in vals)          # 값 순서로 더한다 — 줄 순서가 달라도 끝자리까지 같게
    n = len(vals)
    if n < 2:
        return None
    mu = float(np.mean(vals))
    sd_raw = float(np.std(vals, ddof=1))
    if sd_raw < _SD_EPS * max(1.0, abs(mu)):
        sd_raw = 0.0
    uniq = sorted(set(vals))
    R = min((b - a for a, b in zip(uniq, uniq[1:])), default=0.0) if len(uniq) >= 3 else 0.0
    return mu, sd_raw, R, max(sd_raw, R)
STAGE_RECENT = 10          # 최근 10배치
STAGE_MAX_IN_RECENT = 2    # 그중 2배치 이상 2차 진입 → 이벤트


def stage_events(pdf: pd.DataFrame) -> tuple[list, dict]:
    """다단계 시험의 2차 이상 진입을 이벤트형 OOT 로 본다(1차 결과 트렌딩과 별개).

    규칙: 최근 10배치 중 2배치 이상 진입, 또는 연속 2배치 진입. 진입 = 2차 이상 단계 항목에 실제 결과가
    있음(적부 N/A·빈 결과가 아님). 반환: ([이벤트], {제조번호: [진입한 시험 이름]}).
    """
    if pdf.empty or "시험항목" not in pdf.columns:
        return [], {}
    names = pdf["시험항목"].astype(str)
    st = names.map(rp.stage_of)
    fams = {rp.stage_family(n) for n in names[st.notna()]}
    if not fams:
        return [], {}
    # 단계 표기가 있는 줄 + 표기 없이 이름이 가족 이름과 같은 1차 줄(그 로트도 '시험한 로트'로 센다)
    plain1 = st.isna() & names.isin(fams)
    sub = pdf[st.notna() | plain1].copy()
    sub["_stage"] = st[sub.index].fillna(1).astype(int)
    sub["_fam"] = sub["시험항목"].astype(str).map(lambda n: rp.stage_family(n) if rp.stage_of(n) else n)
    date_col = "의뢰일자" if "의뢰일자" in sub.columns else None
    sub["_ord"] = ((sub[date_col].astype(str) + "|") if date_col else "") + sub["제조번호"].astype(str)
    yn = sub["적부"].astype(str) if "적부" in sub.columns else pd.Series("", index=sub.index)
    txt = sub["결과원문"] if "결과원문" in sub.columns else pd.Series("", index=sub.index)
    sub["_entered"] = (sub["_stage"] >= 2) & (yn != "A") & ~txt.map(rp.is_blank_result)
    events, entered_by_lot = [], {}
    for fam, g in sub.groupby("_fam"):
        per_lot = g.groupby(g["제조번호"].astype(str)).agg(ord=("_ord", "min"), entered=("_entered", "any"))
        per_lot = per_lot[per_lot.index.str.strip() != ""].sort_values("ord")
        for lot in per_lot.index[per_lot["entered"]]:
            entered_by_lot.setdefault(lot, []).append(fam)
        recent = per_lot.tail(STAGE_RECENT)
        flags = recent["entered"].tolist()
        n_in = int(sum(flags))
        consec = any(a and b for a, b in zip(flags, flags[1:]))
        rules = []
        if n_in >= STAGE_MAX_IN_RECENT:
            rules.append(f"최근 {len(flags)}배치 중 {n_in}배치 2차 이상 진입")
        if consec:
            rules.append("연속 2배치 2차 이상 진입")
        if rules:
            events.append({"family": fam, "rules": rules, "recentLots": len(flags),
                           "enteredLots": [l for l, f in zip(recent.index.tolist(), flags) if f]})
    return events, entered_by_lot


def apply_d4(pdf: pd.DataFrame, test_type: str) -> pd.DataFrame:
    """D-4 잠정(재시험 원값)을 화면·엑셀 줄에 적용한다 — _OOT_CTE 의 ruled1·ruled 와 같은 규칙.

    같은 품목코드·시험종류·제조번호·대분류·시험항목(안정성은 같은 의뢰번호까지) 안에 적부가 N/A('A')가
    아닌 규칙 적용 값이 있으면, 적부 N/A 이고 규칙 적용 값이 있는 줄은 값을 비우고 까닭을
    '재시험 원값(잠정)' 으로 적는다. 제조번호가 빈 줄과 홀로 있는 N/A 줄은 그대로 둔다.
    공통 조회문(_COMMON_CTE)에 창 함수를 넣지 않으려고 여기서 낸다. 결과는 줄 순서와 무관하다.
    _product_df 는 품목코드 하나·시험종류 하나 줄이라 시험종류는 인자로 받는다.
    """
    if pdf.empty or "규칙적용값" not in pdf.columns:
        return pdf
    pdf = pdf.copy()
    has = pdf["규칙적용값"].astype(str).str.strip() != ""
    na = pdf["적부"].astype(str) == "A"
    lot = pdf["제조번호"].astype(str)
    req = pdf["의뢰번호"].astype(str) if "안정성" in str(test_type) else pd.Series("", index=pdf.index)
    keys = [pdf["품목코드"].astype(str), lot, pdf["대분류"].astype(str), pdf["시험항목"].astype(str), req]
    other = (has & ~na).astype(int).groupby(keys).transform("max") == 1
    hit = other & has & na & (lot.str.strip() != "")
    pdf.loc[hit, "규칙적용값"] = ""
    pdf.loc[hit, "뺀까닭"] = "재시험 원값(잠정)"
    return pdf


def split_excluded(pdf: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    """조회문 규칙이 계산에서 뺀 줄(거짓 0 · 재시험 원값(잠정))을 떼어 낸다. (남길 줄, 뺀 줄)."""
    if "뺀까닭" not in pdf.columns:
        return pdf, pdf.iloc[0:0]
    mask = pdf["뺀까닭"].isin(OOT_EXCLUDE_REASONS)
    return pdf[~mask], pdf[mask]


def rule_values(pdf: pd.DataFrame, test_type: str) -> pd.Series:
    """줄별 계산 값 — OOT 화면과 같은 규칙(2026-12-07 사용자 결정): D-4 잠정 → 뺀 줄(거짓 0·재시험 원값·
    2차 이상 단계)은 NaN → 규칙적용값(쉼표 숫자·단위 붙은 숫자·불검출 등을 읽은 값). 안정성·APQR 이 쓴다.
    조회문 규칙 칸이 없는 자료(예전 CSV)면 예전처럼 LOT결과_0제외. 인덱스는 pdf 와 같다."""
    if pdf is None or pdf.empty:
        return pd.Series(dtype=float)
    if "규칙적용값" not in pdf.columns:
        col = next((c for c in ["LOT결과_0제외", "시험결과_유효", "평균 시험결과"] if c in pdf.columns), None)
        return pdf[col].map(_num) if col else pd.Series(float("nan"), index=pdf.index)
    p = apply_d4(pdf, test_type)
    v = p["규칙적용값"].map(_num).astype(float)
    if "뺀까닭" in p.columns:
        v[p["뺀까닭"].isin(OOT_EXCLUDE_REASONS)] = float("nan")
    return v


def _excluded_summary(dropped: pd.DataFrame, year: Optional[str]) -> tuple[dict, dict]:
    """뺀 줄 → ({까닭: [줄...]}, {제조번호: {까닭: 개수}}). 연도를 고르면 그 해 로트만."""
    yr = year if (year and year != "전체") else None
    out: dict[str, list] = {}
    per_lot: dict[str, dict] = {}
    for _, r in dropped.iterrows():
        lot = str(r.get("제조번호", "")).strip()
        if yr and _year_of(lot) != yr:
            continue
        reason = str(r["뺀까닭"])
        out.setdefault(reason, []).append({
            "lot": lot, "group": str(r.get("대분류", "")), "name": str(r.get("시험항목", "")),
            "text": str(r.get("결과원문", "")), "raw": str(r.get("저장숫자원값", ""))})
        cnt = per_lot.setdefault(lot, {})
        cnt[reason] = cnt.get(reason, 0) + 1
    for rows in out.values():
        rows.sort(key=lambda x: (x["lot"], x["group"], x["name"], x["text"]))
    return out, per_lot


# ── 동일품목군 (APQR 풀링 OOT) ────────────────────────────────────────────────
def _product_dfs(codes: list[str], test_type: str) -> list[pd.DataFrame]:
    """여러 품목코드를 병렬 조회(_view_csv 캐시 적용). 개별 실패는 빈 DataFrame."""
    codes = [str(c).strip() for c in codes if str(c).strip()]
    if not codes:
        return []

    def _safe(c):
        try:
            return _product_df(c, test_type)
        except Exception:
            return pd.DataFrame()

    with ThreadPoolExecutor(max_workers=min(4, len(codes))) as ex:
        return list(ex.map(_safe, codes))


def group_catalog(test_type: str = "완제품") -> list[dict]:
    """동일품목군 검색용 전체 품목 카탈로그 [{"품목코드","품목명"}, ...]."""
    return [{"품목코드": p["code"], "품목명": p["name"]} for p in oot_products(test_type)]


def group_test_items(codes: list[str], test_type: str = "완제품",
                     year: Optional[str] = None) -> list[str]:
    """선택 코드들에서 유효(σ>0) 시험항목 목록(합집합, 정렬) — 시험항목 선택용.
    year 지정('전체' 제외) 시 해당 연도(제조번호 앞2자리) 레코드만."""
    yr = year if (year and year != "전체") else None
    items: set[str] = set()
    for d in _product_dfs(codes, test_type):
        if d is None or d.empty or "시험항목" not in d.columns:
            continue
        if yr and "제조번호" in d.columns:
            d = d[d["제조번호"].astype(str).map(_year_of) == yr]
            if d.empty:
                continue
        if "규칙적용값" in d.columns:                 # group_records 와 같은 값 규칙(값이 있는 줄)
            sd = [1.0 if v == v else 0.0 for v in rule_values(d, test_type).tolist()]
        else:
            sd = (d["확인_표준편차"].map(_num).tolist()
                  if "확인_표준편차" in d.columns else [1.0] * len(d))
        for it, s in zip(d["시험항목"].astype(str).tolist(), sd):
            it = it.strip()
            if it and s > 0:
                items.add(it)
    return sorted(items)


def group_years(codes: list[str], test_type: str = "완제품") -> list[str]:
    """선택 코드들의 데이터에 존재하는 연도(제조번호 앞2자리, 내림차순) — 그룹 연도 선택기용."""
    ys: set[str] = set()
    for d in _product_dfs(codes, test_type):
        if d is None or d.empty or "제조번호" not in d.columns:
            continue
        for lot in d["제조번호"].astype(str):
            y = _year_of(lot)
            if y != "기타":
                ys.add(y)
    return sorted(ys, reverse=True)


def group_records(codes: list[str], test_type: str, test_item: str,
                  year: Optional[str] = None) -> list[dict]:
    """여러 품목코드의 유효 시험 레코드를 병렬 조회 → 시험항목(+연도) 필터 → 풀링 입력 스키마 매핑.

    반환: [{"품목코드","LOT","시험항목","시험결과","시험결과_유효"}, ...]
    - 시험항목은 클라이언트 필터(REST에 vf_시험항목 없음),
    - year 지정('전체' 제외) 시 제조번호 앞2자리로 연도 필터(풀링 전),
    - 유효 판정: 확인_표준편차 > 0(정성·데이터부족 제외 — oot_lot_summary와 동일 규칙),
    - 시험결과 = LOT결과_0제외(대체: 시험결과_유효/평균 시험결과), LOT = 제조번호.
    """
    yr = year if (year and year != "전체") else None
    frames = [d for d in _product_dfs(codes, test_type) if d is not None and not d.empty]
    if not frames:
        return []
    pdf = pd.concat(frames, ignore_index=True)
    if "시험항목" not in pdf.columns:
        return []
    has_rule = "규칙적용값" in pdf.columns
    vals = rule_values(pdf, test_type)                     # OOT 화면과 같은 값 규칙(2026-12-07)
    out = []
    for idx, r in pdf.iterrows():
        if str(r.get("시험항목", "")).strip() != test_item:
            continue
        lot = str(r.get("제조번호", "")).strip()
        if yr and _year_of(lot) != yr:                    # 연도 필터(풀링 전)
            continue
        if not has_rule and not (_num(r.get("확인_표준편차")) > 0):   # 정성/데이터부족 제외(예전 자료)
            continue
        v = float(vals.loc[idx])
        if np.isnan(v):
            continue
        out.append({
            "품목코드": str(r.get("품목코드", "")).strip(),
            "LOT": lot,
            "시험항목": test_item,
            "시험결과": float(v),
            "시험결과_유효": True,
        })
    return out


def group_pooled(codes: list[str], test_type: str, test_item: str,
                 group_id: str = "", year: Optional[str] = None) -> dict:
    """group_records(+연도필터) → oot_group.pool_and_flag → dict. 레코드 <2건이면 ValueError 전파."""
    import oot_group
    recs = group_records(codes, test_type, test_item, year=year)
    res = oot_group.pool_and_flag(recs, [str(c).strip() for c in codes], test_item, group_id=group_id)
    d = oot_group.pooled_to_dict(res)
    d["testType"] = test_type
    return d


def group_pooled_all(codes: list[str], test_type: str = "완제품",
                     year: Optional[str] = None) -> dict:
    """선택 코드들의 **모든 시험항목**을 각각 풀링(연도 반영, APQR 전체 관점).
    유효 레코드 <2건 항목은 제외. 반환: {testType, results:[pooled dict, ...]}(시험항목순)."""
    import oot_group
    cds = [str(c).strip() for c in codes if str(c).strip()]
    results = []
    for it in group_test_items(cds, test_type):        # 전 연도 기준 항목 목록
        recs = group_records(cds, test_type, it, year=year)
        if len(recs) < 2:
            continue
        try:
            res = oot_group.pool_and_flag(recs, cds, it)
        except ValueError:
            continue
        results.append(oot_group.pooled_to_dict(res))
    return {"testType": test_type, "results": results}


# ── 엑셀 리포트 (첨부 양식 build_report 재사용) ────────────────────────────────
def _excel_cfg(sheet: str, 품목: str, 시험종류: str, 시험항목: str,
               시험기준: str, lots: list, values: list) -> dict:
    """build_report용 cfg — 샘플 라벨에 프로젝트 데이터 매핑.
    규격하한(LSL·이상)·규격상한(USL·이하)을 parse_criterion 원값으로 전달 →
    build_report가 규격 유형별로 Cp·K·Cpk·기준일탈을 올바르게 산출한다."""
    lo, hi = parse_criterion(시험기준)
    unit = parse_unit(시험기준)
    spec = str(시험기준 or "").strip()
    # 붕해(시간) 규격: "N분 이내/이하" → 상한 = N (분 값 그대로).
    if hi is None and "붕해" in str(시험항목):
        mt = re.search(r"(\d+\.?\d*)\s*분", spec)
        if mt and re.search(r"이내|이하|미만", spec):
            hi = float(mt.group(1))
            unit = unit or "분"
    # '이하'(상한만) 규격은 하한을 0으로 두어 범위 Cp/K/Cpk 산출(불순물·NMOR 등).
    # 단, 붕해·제제균일성(균일성)·질량편차는 하한을 N/A로 유지 → 단측 Cpk만 산출(기존 방식).
    _NA_LO = ("붕해", "균일성", "질량편차")
    if hi is not None and lo is None:
        _it = str(시험항목)
        if not any(k in _it for k in _NA_LO):
            lo = 0.0
    return {
        "sheet": sheet, "title": f"{품목} {시험종류} {시험항목}".strip(),
        "제품명": 품목, "제조공정": 시험종류, "검사항목": 시험항목,
        "허가기준": spec, "규격하한": lo, "규격상한": hi,
        "단위": unit, "자가기준_1차": spec, "자가기준_2차": None,
        "lots": lots, "values": values,
    }


def _safe_sheet(name: str, used: set) -> str:
    """엑셀 시트명(≤31자·금지문자 제거·중복 회피)."""
    s = re.sub(r"[\\/?*\[\]:]", "_", str(name)).strip()[:31] or "sheet"
    base, i = s, 1
    while s in used:
        i += 1
        s = (base[:27] + f"_{i}")[:31]
    used.add(s)
    return s


def oot_excel(code: str, test_type: str = "완제품", year: Optional[str] = None) -> bytes:
    """OOT 조회(연도 필터 반영)를 첨부 양식 엑셀로. 시험항목당 시트 1개. bytes 반환."""
    import io as _io
    from openpyxl import Workbook
    import oot_excel_report
    pdf = apply_d4(_product_df(code, test_type), test_type)
    if pdf.empty or "제조번호" not in pdf.columns:
        raise ValueError("데이터가 없습니다.")
    name = str(pdf.get("품목", pd.Series([""])).iloc[0]) if "품목" in pdf else ""
    pdf, _ = split_excluded(pdf)                       # 거짓 0 · 재시험 원값(잠정)은 엑셀에서도 뺀다
    val_col = next((c for c in ["LOT결과_0제외", "시험결과_유효", "평균 시험결과"] if c in pdf.columns), None)
    rule = "규칙적용값" in pdf.columns
    if rule:
        val_col = "규칙적용값"
    yr = year if (year and year != "전체") else None
    wb = Workbook()
    wb.remove(wb.active)
    used: set = set()
    # D-3①: 대분류+시험항목 묶음마다 시트 하나. 같은 이름이 대분류 둘 이상에 있으면 이름 뒤에 (대분류).
    grp_col = (pdf["대분류"] if "대분류" in pdf.columns else pd.Series("", index=pdf.index)).astype(str).str.strip()
    item_col = pdf["시험항목"].astype(str)
    n_groups = grp_col.groupby(item_col.str.strip()).nunique()
    for (item, group), g in pdf.groupby([item_col, grp_col]):
        item = item.strip()
        if not item:
            continue
        label = f"{item}({group})" if (group and n_groups.get(item, 1) > 1) else item
        if rule:
            g = g[g["규칙적용값"].astype(str).str.strip() != ""]   # 규칙 적용 값이 있는 줄만
        else:
            g = g[g["확인_표준편차"].map(_num) > 0]            # 정량만(σ_t>0)
        if yr:
            g = g[g["제조번호"].astype(str).map(_year_of) == yr]
        if g.empty:
            continue
        # 화면 관리도와 같은 시간순(의뢰일자|제조번호) — 예전에는 조회해 온 줄 순서 그대로라 x축이 뒤섞였다
        g = g.assign(_ord=_ord_series(g)).sort_values("_ord", kind="mergesort")
        lots, values = [], []
        for _, r in g.iterrows():
            v = _num(r.get(val_col)) if val_col else float("nan")
            if np.isnan(v):
                continue
            lots.append(str(r.get("제조번호", "")).strip())
            values.append(round(float(v), 6))
        if len(values) < 2:
            continue
        specs = [str(x).strip() for x in g.get("시험기준", pd.Series([], dtype=str)).tolist() if str(x).strip()]
        spec = specs[0] if specs else ""
        cfg = _excel_cfg(_safe_sheet(label, used), name, test_type, item, spec, lots, values)
        cfg["검사항목"] = label
        cfg["title"] = f"{name} {test_type} {label} · {yr or '전체'}년".strip()
        oot_excel_report.build_report(wb, cfg)
    if not wb.sheetnames:
        raise ValueError("엑셀로 만들 유효한 시험항목이 없습니다(정량·2건 이상 필요).")
    buf = _io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def group_excel(codes: list[str], test_type: str = "완제품",
                year: Optional[str] = None) -> bytes:
    """APQR 풀링(연도 반영) — 선택 코드들의 **전 시험항목**을 시트당 1개로. bytes."""
    import io as _io
    from openpyxl import Workbook
    import oot_excel_report
    cds = [str(c).strip() for c in codes if str(c).strip()]
    frames = [d for d in _product_dfs(cds, test_type) if d is not None and not d.empty]
    if not frames:
        raise ValueError("데이터가 없습니다.")
    pdf = pd.concat(frames, ignore_index=True)
    if "시험항목" not in pdf.columns:
        raise ValueError("시험항목 컬럼이 없습니다.")
    has_rule = "규칙적용값" in pdf.columns
    pdf = pdf.assign(_val=rule_values(pdf, test_type))   # OOT 화면과 같은 값 규칙(2026-12-07)
    yr = year if (year and year != "전체") else None
    gname = "동일품목군"
    if "품목" in pdf.columns:
        names = [str(x).strip() for x in pdf["품목"].tolist() if str(x).strip()]
        if names:
            gname = max(set(names), key=names.count)
    wb = Workbook()
    wb.remove(wb.active)
    used: set = set()
    for item, g in pdf.groupby(pdf["시험항목"].astype(str)):
        item = item.strip()
        if not item:
            continue
        if not has_rule:
            g = g[g["확인_표준편차"].map(_num) > 0]        # 정량만(예전 자료)
        g = g[g["_val"].notna()]
        if yr:
            g = g[g["제조번호"].astype(str).map(_year_of) == yr]
        if g.empty:
            continue
        # 화면 관리도와 같은 시간순(의뢰일자|제조번호) — 예전에는 조회해 온 줄 순서 그대로라 x축이 뒤섞였다
        g = g.assign(_ord=_ord_series(g)).sort_values("_ord", kind="mergesort")
        lots, values = [], []
        for _, r in g.iterrows():
            v = float(r["_val"])
            if np.isnan(v):
                continue
            lots.append(str(r.get("제조번호", "")).strip())   # 제조번호만(품목코드 접두 제거)
            values.append(round(float(v), 6))
        if len(values) < 2:
            continue
        specs = [str(x).strip() for x in g.get("시험기준", pd.Series([], dtype=str)).tolist() if str(x).strip()]
        spec = specs[0] if specs else ""
        cfg = _excel_cfg(_safe_sheet(item, used), gname, test_type, item, spec, lots, values)
        cfg["title"] = f"[APQR 참고] {gname} {test_type} {item} · {yr or '전체'}년".strip()
        oot_excel_report.build_report(wb, cfg)
    if not wb.sheetnames:
        raise ValueError("엑셀로 만들 유효한 시험항목이 없습니다(정량·2건 이상 필요).")
    buf = _io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ── 안정성 일정표 조회(순수 판정은 stability_schedule.py) ──────────────────────
_SCHED_TTL = float(os.getenv("KDP_SCHEDULE_TTL_SEC", "600"))
_SCHED_CACHE: dict[tuple, tuple[float, Optional[list]]] = {}


def _fetch_stability_schedule(code: str, test_type: str) -> Optional[list]:
    """안정성 계획 일정. 실패하면 None(권한·표 이름 문제가 화면을 막지 않게 — 비고만으로 계속)."""
    import stability_schedule as _ss
    try:
        return list(dbx.query(_ss.query_sql(LIMS_CATALOG, PLANT_CD), {"code": code, "tt": test_type}))
    except Exception as e:  # noqa: BLE001 — 값이 실릴 수 있어 종류만
        print(f"[일정] 안정성 일정 조회 실패({type(e).__name__}) — 비고 기준으로 계속", flush=True)
        return None


def _stability_schedule(code: str, test_type: str) -> Optional[list]:
    key = (code, test_type, lims_snapshot.cache_tag())
    now = time.time()
    with _LOCK:
        hit = _SCHED_CACHE.get(key)
        if hit and now - hit[0] < _SCHED_TTL:
            return hit[1]
    rows = _fetch_stability_schedule(code, test_type)
    key = (code, test_type, lims_snapshot.answered_tag())
    with _LOCK:
        now = time.time()
        for k in [k for k, (ts, _r) in _SCHED_CACHE.items() if now - ts >= _SCHED_TTL]:
            del _SCHED_CACHE[k]                     # 만료 항목은 지운다(쌓이지 않게)
        _SCHED_CACHE[key] = (now, rows)
    return rows


# ── 안정성 ────────────────────────────────────────────────────────────────────
def stability_df(code: str, test_type: str) -> pd.DataFrame:
    """OOT_추출용 → 안정성 long format(제조번호·시험항목·대분류·시점(개월)·결과값·규격)."""
    from lims_parser import classify_month
    is_stab = "안정성" in test_type
    # 시험종류 데이터 + (안정성이면) 완제품 0개월 baseline 을 병렬 조회 → 콜드 로딩 절반.
    rel = None
    if is_stab:
        with ThreadPoolExecutor(max_workers=2) as ex:
            f_main = ex.submit(_product_df, code, test_type)
            f_rel = ex.submit(_product_df, code, "완제품")
            raw = f_main.result()
            try:
                rel = f_rel.result()
            except Exception:
                rel = pd.DataFrame()
    else:
        raw = _product_df(code, test_type)
    if raw.empty:
        return pd.DataFrame()
    vals = rule_values(raw, test_type)     # OOT 화면과 같은 값 규칙(2026-12-07)
    rec = []
    unmatched: dict = {}   # 시점을 못 읽어 빠진 줄(정량 결과는 있음) — 조용히 버리지 않고 알린다
    converted: dict = {}   # '기간 : N일'·'제조시'·일정표로 보완해 쓴 줄
    conflicts: dict = {}   # 비고의 개월과 일정표가 다른 줄(일정표를 쓴다)
    import stability_schedule as _ss
    sched_rows = _stability_schedule(code, test_type) if is_stab else None
    sched_m = _ss.schedule_months(sched_rows)
    for idx, row in raw.iterrows():
        remark = str(row.get("의뢰 특이사항", "") or "").strip()
        month, kind = classify_month(remark, test_type)
        val = vals.loc[idx]
        if np.isnan(val):
            continue
        sch = sched_m.get(_ss.rid(row.get("REQUEST_ID"))) if sched_m else None
        if sch is not None:
            if month is not None and month != sch[0]:
                c = conflicts.setdefault(remark, {"schedule": sch[1], "months": sch[0], "rows": 0})
                c["rows"] += 1
            elif month is None:
                c = converted.setdefault(remark or "(특이사항 비어 있음)",
                                         {"months": sch[0], "rows": 0, "by": "일정표"})
                c["rows"] += 1
            month, kind = sch[0], "일정표"
        if month is None:
            k = remark or "(특이사항 비어 있음)"
            unmatched[k] = unmatched.get(k, 0) + 1
            continue
        if kind in ("일", "제조시"):
            c = converted.setdefault(remark, {"months": month, "rows": 0})
            c["rows"] += 1
        crit = row.get("시험기준", "")
        lo, hi = parse_criterion(crit)
        rec.append({"제조번호": str(row.get("제조번호", "")).strip(),
                    "시험항목": str(row.get("시험항목", "")).strip(),
                    "대분류": str(row.get("대분류", "")).strip(),
                    "시점(개월)": month, "결과값": val,
                    "규격하한": lo if lo is not None else float("nan"),
                    "규격상한": hi if hi is not None else float("nan"),
                    "단위": parse_unit(crit),
                    "제조일자": str(row.get("제조일자", "")).strip(),
                    "유효기한": str(row.get("유효기한", "")).strip(),
                    "의뢰번호": str(row.get("의뢰번호", "") or "").strip(),
                    "값해석": str(row.get("값해석", "") or ""), "LOQ": _num(row.get("LOQ", ""))})

    # 0개월 기준값 = 완제품(출하시험) 결과 포함 (ICH·원 LIMS 앱과 동일: 출하시점 = 0개월).
    # 안정성 배치에 매칭되는 출하결과를 0개월 점으로 추가 → 시점 1개 늘어 회귀 가능해짐.
    # rel(완제품)은 위에서 병렬로 미리 조회됨.
    if is_stab and rec and rel is not None:
        if not rel.empty and "제조번호" in rel.columns:
            stab_keys = {(r["제조번호"], r["시험항목"]) for r in rec}
            have0 = {(r["제조번호"], r["시험항목"]) for r in rec if r["시점(개월)"] == 0.0}
            rel_vals = rule_values(rel, "완제품")
            for idx, row in rel.iterrows():
                b = str(row.get("제조번호", "")).strip()
                item = str(row.get("시험항목", "")).strip()
                val = rel_vals.loc[idx]
                key = (b, item)
                if key not in stab_keys or key in have0 or np.isnan(val):
                    continue
                crit = row.get("시험기준", "")
                lo, hi = parse_criterion(crit)
                rec.append({"제조번호": b, "시험항목": item,
                            "대분류": str(row.get("대분류", "")).strip(),
                            "시점(개월)": 0.0, "결과값": val,
                            "규격하한": lo if lo is not None else float("nan"),
                            "규격상한": hi if hi is not None else float("nan"),
                            "단위": parse_unit(crit),
                            "제조일자": str(row.get("제조일자", "")).strip(),
                            "유효기한": str(row.get("유효기한", "")).strip(),
                            "의뢰번호": "",        # 출하시험 값 — 안정성 의뢰가 아니다
                            "값해석": str(row.get("값해석", "") or ""), "LOQ": _num(row.get("LOQ", ""))})
                have0.add(key)
    out = pd.DataFrame(rec)
    if unmatched:
        out.attrs["unmatchedRemarks"] = unmatched
    if converted:
        out.attrs["convertedRemarks"] = converted
    if conflicts:
        out.attrs["monthConflicts"] = conflicts
    if sched_rows:
        out.attrs["lotSchedule"] = _ss.lot_schedule(sched_rows, lims_snapshot.as_of_date())
    return out


def _month_notes(df: pd.DataFrame) -> dict:
    """stability_df 가 붙인 '못 읽은/환산한 특이사항' 을 응답용으로 — 없으면 빈 dict(응답 꼴 불변)."""
    notes: dict = {}
    um = df.attrs.get("unmatchedRemarks") or {}
    if um:
        notes["unmatchedRemarks"] = [{"remark": k, "rows": int(v)}
                                     for k, v in sorted(um.items(), key=lambda kv: -kv[1])]
        notes["unmatchedRows"] = int(sum(um.values()))
    cv = df.attrs.get("convertedRemarks") or {}
    if cv:
        notes["convertedRemarks"] = [{"remark": k, "months": float(v["months"]), "rows": int(v["rows"]),
                                      **({"by": v["by"]} if v.get("by") else {})}
                                     for k, v in sorted(cv.items())]
    cf = df.attrs.get("monthConflicts") or {}
    if cf:
        notes["monthConflicts"] = [{"remark": k, "schedule": v["schedule"], "months": float(v["months"]),
                                    "rows": int(v["rows"])} for k, v in sorted(cf.items())]
    if df.attrs.get("lotSchedule"):
        notes["lotSchedule"] = df.attrs["lotSchedule"]
    return notes


def _ancova(d: pd.DataFrame) -> Optional[dict]:
    """함량 ~ 시점 + C(제조번호) + 시점:C(제조번호) 순차(Type I) ANOVA.

    교호작용 p < 0.25 → 배치별 개별 회귀, p ≥ 0.25 → 합산 가능(ICH Q1E·α=0.25).
    배치 2개 이상·각 배치 시점 2개 이상일 때만 산출. 불가 시 None.
    """
    bc = d.groupby("제조번호")["시점(개월)"].nunique()
    good = bc[bc >= 2].index
    d = d[d["제조번호"].isin(good)]
    nb = d["제조번호"].nunique()
    # 완전교호작용 모형 파라미터 = 2·배치수. 잔차자유도 ≥1 필요 → obs > 2·배치수.
    if nb < 2 or len(d) <= nb * 2:
        return None
    try:
        import statsmodels.formula.api as smf
        import statsmodels.api as sm
        dd = d.rename(columns={"결과값": "y", "시점(개월)": "t", "제조번호": "b"}).copy()
        dd["b"] = dd["b"].astype(str)
        model = smf.ols("y ~ t + C(b) + t:C(b)", data=dd).fit()
        tbl = sm.stats.anova_lm(model, typ=1)
    except Exception:
        return None

    label = {"t": "시간 (Month)", "C(b)": "제조번호 (Batch)",
             "t:C(b)": "시간×제조번호", "Residual": "오차 (Error)"}
    rows, inter_p, intercept_p = [], None, None
    for src in ["t", "C(b)", "t:C(b)", "Residual"]:
        if src not in tbl.index:
            continue
        r = tbl.loc[src]
        f = r.get("F"); p = r.get("PR(>F)")
        is_inter = src == "t:C(b)"
        is_intercept = src == "C(b)"   # 제조번호 주효과 = 절편 동일성
        if is_inter and pd.notna(p):
            inter_p = float(p)
        if is_intercept and pd.notna(p):
            intercept_p = float(p)
        rows.append({
            "source": label[src], "df": int(r["df"]),
            "ss": round(float(r["sum_sq"]), 2),
            "f": None if (pd.isna(f)) else round(float(f), 2),
            "p": None if (pd.isna(p)) else round(float(p), 3),
            "interaction": is_inter, "intercept": is_intercept,
            "error": src == "Residual",
        })
    if inter_p is None:
        return None

    # ICH Q1E 2단계: ① 기울기(교호작용) 동일성 → ② 절편(제조번호 주효과) 동일성
    slopes_common = inter_p >= 0.25
    intercepts_common = (intercept_p is not None and intercept_p >= 0.25)
    ip = "N/A" if intercept_p is None else f"{intercept_p:.3f}"
    if not slopes_common:
        poolable = False
        model_type = "개별 회귀 (기울기 상이)"
        verdict = "배치별 개별 회귀"
        note = (f"① 교호작용(시간×제조번호) p = {inter_p:.3f} < 0.25 → 배치 간 분해속도(기울기)가 달라 "
                "합산 불가(ICH Q1E 참고 판정). 배치별 회귀선의 유효기간 중 최단값(worst-case)을 봅니다.")
    elif not intercepts_common:
        poolable = True
        model_type = "공통 기울기·개별 절편 (부분 합산)"
        verdict = "공통 기울기·개별 절편"
        note = (f"① 교호작용 p = {inter_p:.3f} ≥ 0.25 → 기울기 공통. "
                f"② 제조번호(절편) p = {ip} < 0.25 → 절편은 배치별로 상이. "
                "공통 기울기·개별 절편 모형으로 합산할 수 있습니다(ICH Q1E 참고 판정).")
    else:
        poolable = True
        model_type = "완전 합산 (공통 기울기·절편)"
        verdict = "완전 합산 가능"
        note = (f"① 교호작용 p = {inter_p:.3f} ≥ 0.25 → 기울기 공통. "
                f"② 제조번호(절편) p = {ip} ≥ 0.25 → 절편도 공통. "
                "완전 합산(공통 기울기·절편)할 수 있습니다(ICH Q1E 참고 판정).")
    note += (" ※ 이 판정은 참고용입니다 — 유효기간은 위에서 고른 분석 방식(통합 오차 + 배치별 회귀선, "
             "또는 배치별 독립)으로 계산하며 이 판정에 따라 모형을 바꾸지 않습니다.")
    return {
        "alpha": 0.25, "rows": rows,
        "interactionP": round(inter_p, 3),
        "interceptP": None if intercept_p is None else round(intercept_p, 3),
        "slopesCommon": slopes_common, "interceptsCommon": intercepts_common,
        "poolable": poolable, "modelType": model_type,
        "verdict": verdict, "note": note,
    }


def _pick_test_item(df: pd.DataFrame) -> Optional[str]:
    """기본 시험항목 선택 — 함량(대분류) 항목 우선, 회귀가능 데이터 많은 순."""
    best, best_key = None, (-1, -1)
    for item, g in df.groupby("시험항목"):
        pairs = g.groupby("제조번호")["시점(개월)"].nunique()
        n = int(pairs[pairs >= 2].sum())
        is_assay = 1 if g["대분류"].astype(str).str.contains("함량").any() else 0
        key = (is_assay, n)              # 함량 우선, 그다음 데이터 많은 항목
        if key > best_key:
            best, best_key = item, key
    return best if best_key[1] >= 2 else (df["시험항목"].iloc[0] if len(df) else None)


def _steps_json(steps: dict) -> list:
    """RegressionResult.steps(중간계산) → JSON 안전한 [{k, v}] 순서 보존 리스트."""
    out = []
    for k, v in steps.items():
        if isinstance(v, float):
            out.append({"k": k, "v": None if (np.isnan(v)) else round(float(v), 6)})
        else:
            out.append({"k": k, "v": v})
    return out


def _oos_points(batches: list, sl, sh) -> list:
    """측정 시점별 규격 이탈(OOS) — 회귀 잔차(시점간 OOT)와 별개로, 값이 규격 밖이면 모두 낸다."""
    out = []
    for b in batches:
        for x, y in b["pts"]:
            if sl is not None and y < sl:
                out.append({"batch": b["batch"], "time": round(float(x), 1), "value": round(float(y), 2),
                            "side": "하한 미달", "limit": sl})
            elif sh is not None and y > sh:
                out.append({"batch": b["batch"], "time": round(float(x), 1), "value": round(float(y), 2),
                            "side": "상한 초과", "limit": sh})
    return out


SIG_CHANGE_PCT = 5.0   # ICH Q1A(R2): 함량의 초기값 대비 5% 변화


def _significant_change(batches: list, sl, sh, assay: bool) -> list:
    """가속시험 유의적 변화(ICH Q1A) — 배치별로 ① 초기값 대비 5% 이상 변화(함량만) ② 규격 이탈.

    초기값 = 가장 이른 시점의 값. 변화율은 초기값 대비 상대값(%)이고 가장 크게 변한 시점을 낸다.
    """
    out = []
    for b in batches:
        pts = sorted(b["pts"], key=lambda p: p[0])
        if len(pts) < 2:
            continue
        x0, y0 = pts[0]
        worst = None
        if assay and y0:
            for x, y in pts[1:]:
                ch = (y - y0) / abs(y0) * 100.0
                if worst is None or abs(ch) > abs(worst[1]):
                    worst = (x, ch, y)
        oos = [p for p in pts if (sl is not None and p[1] < sl) or (sh is not None and p[1] > sh)]
        over5 = bool(worst and abs(worst[1]) >= SIG_CHANGE_PCT)
        if not (over5 or oos):
            continue
        out.append({"batch": b["batch"], "initialTime": round(float(x0), 1), "initial": round(float(y0), 2),
                    "changePct": None if worst is None else round(float(worst[1]), 1),
                    "changeTime": None if worst is None else round(float(worst[0]), 1),
                    "overLimit": over5, "oosCount": len(oos)})
    return out


STAB_SIGMA_EPS = 1e-6      # σ 가 이보다 작으면(점이 추세선에 완전히 붙음) 잔차 판정을 하지 않는다
STAB_MIN_TIMES = 4         # 그 배치 자신의 회귀선으로 판정하려면 서로 다른 시점이 이만큼 있어야 한다
                           # (3개면 한 점을 뺀 두 점의 직선이 나머지를 그대로 지나 세 점의 |z| 가 같아진다)
STAB_FEW_OTHER_BATCHES = 1  # 자기 회귀가 되는 다른 배치가 이만큼 이하이면 공통선 σ 에 배치 간 차이가 들지 않는다 —
                            # 그때는 그 배치 자신의 다른 점들이 공통선에서 떨어진 정도(배치 수준 차이)를 σ 에 더한다
                            # (2026-12-07 실자료 대조: 1배치 비교에서 관리이탈 10%, 기대 0.3%. 빼 버리면 μ±σ 로
                            #  돌아가 80.0 같은 큰 이탈도 '주의'에 그쳐 — 독립 검토)


def _sig6(v) -> float:
    """유효숫자 6자리로 반올림(소수 자릿수로 자르면 아주 작은 값·σ 가 0 이 된다)."""
    return float(f"{float(v):.6g}")


def _resid_status(z) -> str:
    if z is None or z != z:
        return "판정불가"
    az = abs(z)
    return "관리이탈" if az > 3 else ("주의" if az > 2 else "정상")


def _fit_ss(x, y):
    """직선 회귀 (기울기, 절편, 잔차제곱합, x̄, Sxx). 서로 다른 x 가 2개 미만이면 None."""
    if len(x) < 2:
        return None
    xb = float(x.mean())
    sxx = float(np.sum((x - xb) ** 2))
    if sxx <= 0:
        return None
    b1 = float(np.sum((x - xb) * (y - y.mean())) / sxx)
    b0 = float(y.mean()) - b1 * xb
    return b1, b0, float(np.sum((y - (b0 + b1 * x)) ** 2)), xb, sxx


def _report_step(vals) -> float:
    """값들의 보고 자릿수 한 단위 — 값마다 소수 자릿수(0~6)를 세어, 그 자릿수 이상인 값이 4분의 1 이상인
    가장 큰 자릿수를 쓴다. 최댓값을 쓰면 계산값 하나(99.366667)가 단위를 1e-6 으로 없애고, 최빈값을 쓰면
    소수 첫째 자리 보고의 끝자리 0(97.0 → 97)이 많을 때 한 자리 크게 잡는다(2026-12-07 독립 검토).
    모든 값의 끝자리가 0 이면(0.10·0.20) 여전히 한 자리 크게 잡힌다. 값이 없으면 0."""
    import math
    from collections import Counter
    cnt = Counter()
    for v in vals:
        v = float(v)
        if not math.isfinite(v):
            continue
        d = 0
        while d < 6 and abs(v * 10 ** d - round(v * 10 ** d)) > 1e-9 * max(1.0, abs(v) * 10 ** d):
            d += 1
        cnt[d] += 1
    n = sum(cnt.values())
    if not n:
        return 0.0
    d = max(k for k in range(7) if sum(c for dd, c in cnt.items() if dd >= k) * 4 >= n)
    return 10.0 ** -d


def _stab_judge_frame(g: pd.DataFrame, method: str = "pooled") -> list[dict]:
    """한 (대분류·시험항목) 묶음의 안정성 점을 하나씩 판정한다 — 안정성 OOT 의 단일 기준.

    2026-12-07 사용자 결정 '회귀 잔차로 통일'. 판정할 점을 뺀 나머지로 ① 그 배치의 회귀선을 긋고 ② σ 를
    낸다(끝 시점이 회귀선을 끌거나 이탈값이 σ 를 키워 스스로를 숨기지 않게 — 독립 검토 지적).
    z = (값 − 예측) / (σ₋ᵢ·√(1 + 1/(n−1) + (x−x̄)²/Sxx)) — 새 점의 예측구간과 같은 꼴.
    σ₋ᵢ: pooled 면 같은 묶음 모든 배치의 잔차제곱합을 합친 통합 오차(이 점만 뺌), independent 면 그 배치만.
    시간에 따른 감소 자체는 OOT 가 아니다.
    서로 다른 시점이 STAB_MIN_TIMES 보다 적은 배치(갓 시작한 배치)는 자기 회귀선을 믿을 수 없어, 같은 묶음
    다른 배치들의 공통 추세선 예측과 비교한다 — basis '다른 배치 추세'. 그럴 배치도 없으면 묶음 전체 값의
    μ±σ(예전 판정, 분해능 하한 포함) — basis '시점 부족 σ'. 불검출·정량한계 미만은 rp.judge_z 로
    이탈로 보지 않는다(OOT 화면과 같음). 반환 줄: batch·time·value·pred·z·sigma·status·basis·req.
    """
    if g.empty:
        return []
    base = _base_stats(g["결과값"].astype(float).tolist())
    mu_all, sd_all = (base[0], base[3]) if base and base[3] else (None, None)
    # 분해능 하한 = 보고 자릿수 한 단위(예: 소수 첫째 자리면 0.1). 잔차 σ 가 이보다 작아지면 한 자리 차이가
    # 3σ 로 부풀어 이탈이 된다(2026-12-07 실자료 대조 — 회귀 잔차 관리이탈 3%, 기대 0.3%). 값 간격의 최솟값
    # (_base_stats 의 R)은 추세가 있는 묶음에서 시점 간 차이를 분해능으로 잘못 잡으므로 쓰지 않는다.
    # 반 단위로 둔다 — 한 자리 차이는 많아야 '주의'(z≈2), 두 자리부터 관리이탈. 한 단위 전체를 하한으로 두면
    # 정수로 보고하는 항목에서 2단위 이탈도 놓친다(2026-12-07 독립 검토).
    res_floor = _report_step(g["결과값"].astype(float).tolist()) / 2
    loqs = [v for v in (g["LOQ"] if "LOQ" in g.columns else []) if v is not None and v == v]
    loq = max(loqs) if loqs else None
    batches = []
    ss_tot, df_tot = 0.0, 0
    for batch, gb in g.groupby(g["제조번호"].astype(str), sort=True):
        x = gb["시점(개월)"].astype(float).to_numpy()
        y = gb["결과값"].astype(float).to_numpy()
        fit = _fit_ss(x, y)
        if fit is not None:
            ss_tot += fit[2]
            df_tot += len(x) - 2
        batches.append((str(batch), gb, x, y, fit))
    def _others_line(skip: str):
        """skip 배치를 뺀, 자기 회귀가 되는 배치들의 점으로 그은 공통 직선 (b0, b1, s, x̄, Sxx, n) — 없으면 None.
        배치 간 절편 차이도 s 에 들어가므로(보수적) 감소가 큰 항목에서도 시점을 섞은 μ±σ 보다 예민하다."""
        xs = [x for bt, _gb, x, _y, f in batches if bt != skip and f is not None and len(set(x.tolist())) >= STAB_MIN_TIMES]
        ys = [y for bt, _gb, x, y, f in batches if bt != skip and f is not None and len(set(x.tolist())) >= STAB_MIN_TIMES]
        if not xs:
            return None
        X, Y = np.concatenate(xs), np.concatenate(ys)
        f = _fit_ss(X, Y)
        if f is None or len(X) < 3:
            return None
        b1, b0, ss, xb, sxx = f
        sres = max(float(np.sqrt(ss / (len(X) - 2))), res_floor)
        return b0, b1, sres, xb, sxx, len(X), len(xs)

    out = []
    for batch, gb, x, y, fit in batches:
        kinds = gb["값해석"].astype(str).tolist() if "값해석" in gb.columns else [""] * len(gb)
        reqs = gb["의뢰번호"].astype(str).tolist() if "의뢰번호" in gb.columns else [""] * len(gb)
        enough = fit is not None and len(set(x.tolist())) >= STAB_MIN_TIMES
        for i in range(len(x)):
            pred = z = sig = None
            if enough:
                m = np.ones(len(x), dtype=bool)
                m[i] = False
                f = _fit_ss(x[m], y[m])
                basis = "회귀 잔차"
                if f is not None:
                    b1, b0, ss_i, xb, sxx = f
                    pred = b0 + b1 * float(x[i])
                    if method == "pooled":
                        ss, dof = ss_tot - fit[2] + ss_i, df_tot - 1
                    else:
                        ss, dof = ss_i, len(x) - 3
                    s_i = max(float(np.sqrt(ss / dof)), res_floor) if dof >= 1 else float("nan")
                    if s_i == s_i and s_i > STAB_SIGMA_EPS:
                        sig = s_i * float(np.sqrt(1 + 1 / (len(x) - 1) + (float(x[i]) - xb) ** 2 / sxx))
                        z = (float(y[i]) - pred) / sig
            else:
                ol = _others_line(batch)
                few = ol is not None and ol[6] <= STAB_FEW_OTHER_BATCHES
                if few and len(x) < 2:
                    ol = None          # 다른 배치 하나 · 이 배치 점 하나 — 배치 수준 차이를 가늠할 수 없다
                if ol is not None and ol[2] > STAB_SIGMA_EPS:
                    basis = "다른 배치 추세"
                    b0, b1, so, xb, sxx, n_o, _nb = ol
                    pred = b0 + b1 * float(x[i])
                    sig = so * float(np.sqrt(1 + 1 / n_o + (float(x[i]) - xb) ** 2 / sxx))
                    if few:            # 이 배치 다른 점들의 공통선 잔차(그 점 빼고) — 배치 수준 차이 몫
                        m = np.ones(len(x), dtype=bool)
                        m[i] = False
                        tau2 = float(np.mean((y[m] - (b0 + b1 * x[m])) ** 2))
                        sig = float(np.sqrt(sig ** 2 + tau2))
                    z = (float(y[i]) - pred) / sig
                else:
                    basis = "시점 부족 σ"
                    if sd_all:
                        pred, sig = float(mu_all), float(sd_all)
                        z = (float(y[i]) - pred) / sig
            if z is not None:
                z = rp.judge_z(z, float(y[i]), loq, kinds[i] in rp.CENSORED_KINDS)
            # 관리 범위(차트용) — 판정과 같은 규칙: 높은 쪽은 max(예측+3σ, LOQ), 검열값(불검출·LOQ 미만)은 판정 제외
            cens = kinds[i] in rp.CENSORED_KINDS
            lo = hi = None
            if pred is not None and sig is not None and not cens:
                lo, hi = pred - 3 * sig, pred + 3 * sig
                if loq is not None:
                    hi = max(hi, loq)
            out.append({"batch": batch, "time": float(x[i]), "value": float(y[i]),
                        "pred": pred, "z": z, "sigma": sig, "status": _resid_status(z),
                        "basis": basis, "req": reqs[i], "lo": lo, "hi": hi, "censored": cens})
    return out


def _stab_judge_group(g: pd.DataFrame, method: str = "pooled", results=None) -> list[dict]:
    """묶음 g 판정(results 는 예전 꼴 호환용 — 쓰지 않는다)."""
    return _stab_judge_frame(g, method)


def stab_resid_points(code: str, test_type: str) -> list[dict]:
    """품목·안정성 시험종류의 모든 (대분류·시험항목·배치) 점을 판정해 돌려준다(LOT 목록 ⚠·알림용).

    회귀는 안정성 화면과 같은 analyze_dataframe(pooled). 반환 줄에 group·item 을 더한다.
    """
    df = stability_df(code, test_type)
    if df.empty:
        return []
    out = []
    for (grp, item), g in df.groupby(["대분류", "시험항목"]):
        for p in _stab_judge_group(g):
            if p["z"] is None:
                continue
            p.update(group=str(grp), item=str(item))
            out.append(p)
    return out


def stab_lot_flags(code: str, test_type: str) -> dict:
    """LOT(제조번호)별 회귀 잔차 이탈 요약 {lot: {"crit","warn","items":[...]}} — 주의·관리이탈만."""
    flags: dict = {}
    for p in stab_resid_points(code, test_type):
        if p["status"] not in ("관리이탈", "주의"):
            continue
        f = flags.setdefault(p["batch"], {"crit": 0, "warn": 0, "items": []})
        f["crit" if p["status"] == "관리이탈" else "warn"] += 1
        f["items"].append({"name": p["item"], "group": p["group"], "time": round(p["time"], 1),
                           "val": round(p["value"], 4), "pred": round(p["pred"], 4),
                           "z": round(p["z"], 3), "status": p["status"]})
    for f in flags.values():
        f["items"].sort(key=lambda it: -abs(it["z"]))
    return flags


def stability_locate(code: str, batch: Optional[str] = None) -> dict:
    """OOT 조회 → 안정성 화면 연동용: 이 품목(과 LOT)이 들어 있는 안정성 시험종류를 찾는다.

    시험종류마다 품목 목록(가벼운 조회·캐시)에서 품목을 찾고, batch 가 있으면 그 종류의 자료에
    그 제조번호가 있는지도 본다. 반환: {"code", "name", "types": [{"testType", "hasBatch"}]}.
    """
    code = str(code or "").strip()
    batch = str(batch or "").strip() or None
    found, name, errors = [], "", 0
    for tt in stab_test_types():
        try:
            prods = oot_products(tt)
        except Exception:
            errors += 1                     # 조회 오류는 '자료 없음'과 구별해 알린다
            continue
        hit = next((p for p in prods if p["code"] == code), None)
        if not hit:
            continue
        name = name or hit["name"]
        has_batch = None
        if batch:
            try:
                # 안정성 분석과 같은 기준(숫자 결과 · 시점을 읽은 줄)으로 그 배치가 있는지 본다
                df = stability_df(code, tt)
                has_batch = bool(len(df)) and \
                    bool((df["제조번호"].astype(str).str.strip() == batch).any())
            except Exception:
                errors += 1
                has_batch = None
        found.append({"testType": tt, "hasBatch": has_batch})
    return {"code": code, "name": name, "batch": batch, "types": found, "errors": errors}


def stability_analysis(code: str, test_type: str, spec_low: float = 90.0,
                       spec_high: float = 150.0, method: str = "pooled",
                       test_item: Optional[str] = None, batch: Optional[str] = None,
                       test_group: Optional[str] = None) -> dict:
    """단일 시험항목에 대한 회귀·유효기간·시점간 OOT·ANCOVA 결과(JSON 친화 dict).

    같은 시험항목 이름이 여러 대분류에 있으면 한 대분류만 본다(D-3① — 섞으면 배치가 겹쳐 나온다):
    test_group 이 주어지면 그것, 아니면 줄이 가장 많은 대분류. 응답 groups 에 고를 수 있는 대분류를 싣는다.

    batch 지정 시 해당 제조번호(LOT) 한 배치의 결과만 보인다(OOT 교차연동용). 통합(pooled) 잔차오차·
    시점간 OOT 판정은 전 배치로 낸다 — 배치를 골라도 유효기간·판정이 전체 보기와 같다(2026-12-07).
    """
    df = stability_df(code, test_type)
    notes = _month_notes(df)
    if df.empty:
        return {"ok": False, "reason": "정량 시점 데이터 없음", **notes}
    df_all = df          # 통합 σ 는 전 배치로 낸다 — 배치를 고르면 결과만 그 배치로 거른다(LOT ⚠ 와 같은 σ)
    if batch:
        df = df[df["제조번호"].astype(str) == str(batch)]
        if df.empty:
            return {"ok": False, "reason": f"배치 {batch}의 정량 시점 데이터가 없습니다.", **notes}

    items = sorted(df["시험항목"].unique())
    item = test_item if test_item in items else _pick_test_item(df)
    if not item:
        return {"ok": False, "reason": "분석 가능한 시험항목 없음"}
    d = df[df["시험항목"] == item].copy()
    d_all = df_all[df_all["시험항목"] == item].copy()
    groups = sorted({str(g) for g in d["대분류"]}) if "대분류" in d.columns else []
    group = None
    if len(groups) > 1:
        cnt = d["대분류"].astype(str).value_counts()
        group = test_group if test_group in groups else str(cnt.index[0])
        d = d[d["대분류"].astype(str) == group].copy()
        d_all = d_all[d_all["대분류"].astype(str) == group].copy()
    elif groups:
        d_all = d_all[d_all["대분류"].astype(str) == groups[0]].copy()

    # 규격: 시험기준 파싱값 우선, 양쪽 모두 없으면 수동 기본값
    both_na = d["규격하한"].isna() & d["규격상한"].isna()
    d.loc[both_na, "규격하한"] = spec_low
    d.loc[both_na, "규격상한"] = spec_high
    sl = float(d["규격하한"].dropna().iloc[0]) if d["규격하한"].notna().any() else None
    sh = float(d["규격상한"].dropna().iloc[0]) if d["규격상한"].notna().any() else None
    # 단위·규격표기 (선택 시험항목 기준)
    unit = ""
    if "단위" in d.columns:
        uvals = [str(x) for x in d["단위"] if str(x).strip()]
        unit = uvals[0] if uvals else ""
    spec_str = spec_text(sl, sh, unit)

    # 허가 유효기간(개월) = 유효기한 − 제조일자 (배치별, 행정상 승인값)
    approved = {}
    for b, gb in d.groupby("제조번호"):
        mfg = next((x for x in gb.get("제조일자", []) if str(x).strip()), "")
        exp = next((x for x in gb.get("유효기한", []) if str(x).strip()), "")
        approved[str(b)] = _approved_months(mfg, exp)

    col_map = {"batch": "제조번호", "test": "시험항목", "major": "대분류",
               "time": "시점(개월)", "assay": "결과값",
               "spec_low": "규격하한", "spec_high": "규격상한"}
    na_all = d_all["규격하한"].isna() & d_all["규격상한"].isna()
    d_all.loc[na_all, "규격하한"] = spec_low
    d_all.loc[na_all, "규격상한"] = spec_high
    results_all = analyze_dataframe(d_all, col_map, spec_low, spec_high, method=method)
    judged_all = _stab_judge_group(d_all, method, results_all)
    results = [r for r in results_all if not batch or str(r.batch) == str(batch)]
    if not results:
        return {"ok": False, "reason": "회귀 가능한 데이터 없음(시점 2개 이상 필요)"}

    batches = []
    for i, r in enumerate(sorted(results, key=lambda r: r.batch)):
        batches.append({
            "batch": r.batch, "color": BATCH_COLORS[i % len(BATCH_COLORS)],
            "approved": approved.get(str(r.batch)),
            "pts": [[float(x), float(y)] for x, y in zip(r.x, r.y)],
            "slope": None if np.isnan(r.slope) else round(float(r.slope), 5),
            "intercept": None if np.isnan(r.intercept) else round(float(r.intercept), 3),
            "r2": None if np.isnan(r.r_squared) else round(float(r.r_squared), 4),
            "n": int(r.n), "se": None if np.isnan(r.se_resid) else float(r.se_resid),
            "tcrit": None if np.isnan(r.t_crit) else float(r.t_crit),
            "mx": float(np.mean(r.x)) if r.n else 0.0,
            "sxx": float(np.sum((r.x - np.mean(r.x)) ** 2)) if r.n else 0.0,
            "shelf": None if r.shelf_life is None else round(float(r.shelf_life), 1),
            "trend": r.trend, "lastT": float(r.last_timepoint),
            "limit": r.limiting_side, "steps": _steps_json(r.steps),
        })

    # 가속시험은 6개월 종료 → 유효기간(저장수명) 산출 대상 아님(ICH Q1A/Q1E).
    # 6개월 데이터를 36개월로 외삽하면 CI가 폭발해 무의미한 값이 나오므로 산출하지 않는다.
    accelerated = bool(re.search(r"가속|accel", str(test_type), re.I))
    if accelerated:
        for b in batches:
            b["shelf"] = None
            b["limit"] = "가속시험 — 유효기간 산출 대상 아님(6개월 종료)"

    valid = [b for b in batches if b["shelf"] is not None]
    worst = min(valid, key=lambda b: b["shelf"]) if valid else None
    # 유효기간을 내지 못한 배치(시작부터 신뢰구간이 규격 밖 · 자료 부족) — worst-case 에서 빠지므로 화면에 알린다
    # (시점이 모자라 회귀를 못 한 배치('-')는 개수만 — 목록에는 계산했는데 못 낸 배치만 싣는다)
    no_shelf = [] if accelerated else [{"batch": b["batch"], "limit": b["limit"], "n": b["n"]}
                                       for b in batches if b["shelf"] is None and b["limit"] != "-"]
    short_n = 0 if accelerated else sum(1 for b in batches if b["shelf"] is None and b["limit"] == "-")

    # 시점간 OOT — 모든 배치의 점을 판정(2026-12-07: 예전엔 worst 배치만, 같은 점이 맞춘 회귀선 잔차로 봤다).
    # OOT 조회 화면·LOT 목록 ⚠·알림과 같은 함수(_stab_judge_frame — 한 점 뺀 회귀 예측 잔차)를 쓴다.
    tb_name = worst["batch"] if worst else batches[0]["batch"]
    tb = next((r for r in results if r.batch == tb_name), results[0])
    sigma = float(tb.se_resid) if (tb.se_resid and not np.isnan(tb.se_resid)) else float("nan")
    tp_rows, n_oot, n_warn = [], 0, 0
    for p in sorted(judged_all, key=lambda p: (p["batch"], p["time"])):
        if batch and p["batch"] != str(batch):
            continue
        if p["z"] is None:
            continue
        st_ = p["status"]
        judge = {"관리이탈": "⚠ OOT (3σ 밖)", "주의": "주의 (2~3σ)"}.get(st_, "정상 (2σ 이내)")
        if st_ == "관리이탈":
            n_oot += 1
        elif st_ == "주의":
            n_warn += 1
        # meas 는 자르지 않는다(예전 소수 둘째 자리 반올림 — 0.034 가 0.03 으로 보였다). sig = 그 점의 예측 σ
        # (차트에 '추세 예측 ±3σ' 관리 범위를 그린다).
        tp_rows.append({"batch": p["batch"], "time": round(p["time"], 1), "meas": _sig6(p["value"]),
                        "pred": _sig6(p["pred"]), "dev": round(float(p["z"]), 2),
                        "sig": None if p.get("sigma") is None else _sig6(p["sigma"]),
                        "req": p.get("req") or None,
                        "lo": None if p.get("lo") is None else _sig6(p["lo"]),
                        "hi": None if p.get("hi") is None else _sig6(p["hi"]),
                        "judge": judge, "basis": p["basis"]})
    tp_batches = sorted({t["batch"] for t in tp_rows})

    ancova = _ancova(d)
    spec_assumed = bool(both_na.any())     # 규격 문구를 못 읽어 기본값(수동 입력)을 쓴 시험항목
    extra: dict = {}
    if spec_assumed:
        extra["specAssumed"] = True        # 이때 규격 이탈·유의적 변화는 판정하지 않는다(기본값은 근거 없음)
    elif "안정성" in test_type:             # 출하시험(완제품) 분석 화면에는 안정성 규격 이탈 칸을 만들지 않는다
        oos = _oos_points(batches, sl, sh)
        if oos:
            extra["oos"] = oos
        if accelerated:
            assay = bool(d["대분류"].astype(str).str.contains("함량").any()) if "대분류" in d.columns else False
            sig = _significant_change(batches, sl, sh, assay)
            if sig:
                extra["sigChange"] = sig
    pair_count = int(sum(len(b["pts"]) for b in batches))
    # 허가 유효기간 대표값(최빈값) + 추정 저장수명이 허가보다 짧은지 플래그
    av = [v for v in approved.values() if v]
    approved_months = max(set(av), key=av.count) if av else None
    # 가속은 유효기간 산출 대상이 아니므로 허가기간 비교 경고도 표시하지 않는다.
    approved_short = bool((not accelerated) and worst and approved_months
                          and worst["shelf"] < approved_months)
    accel_note = ("가속 안정성시험은 6개월 종료 시험으로, 유효기간(저장수명) 산출 대상이 아닙니다. "
                  "유의적 변화(significant change) 평가에 사용하며, 저장수명은 장기 안정성시험 "
                  "데이터로 산출합니다. (ICH Q1A/Q1E)") if accelerated else None
    return {
        "ok": True, "code": code, "testType": test_type, "testItem": item,
        "testItems": items, "batch": batch, "method": method, "specLow": sl, "specHigh": sh,
        **({"testGroup": group, "testGroups": groups} if group else {}),
        "unit": unit, "specText": spec_str,
        "accelerated": accelerated, "accelNote": accel_note,
        "batchCount": len(batches), "pairCount": pair_count,
        "approvedMonths": approved_months, "approvedShort": approved_short,
        "batches": batches, "worst": worst, "noShelf": no_shelf, "shortBatches": short_n,
        "worstCensored": bool(worst and str(worst.get("limit", "")).startswith("교차 없음")),
        "sigma": None if np.isnan(sigma) else round(sigma, 3),
        "sigmaBase": "통합 잔차오차" if method == "pooled" else "배치 잔차오차",
        "tpBatch": (tp_batches[0] if len(tp_batches) == 1
                    else (f"전체 {len(tp_batches)}개" if tp_batches else tb_name)),
        "tpRows": tp_rows, "nOot": n_oot, "nWarn": n_warn,
        "ancova": ancova,
        **extra, **notes,
    }


def stability_tables(code: str, test_type: str, spec_low: float = 90.0,
                     spec_high: float = 150.0, batch: Optional[str] = None) -> dict:
    """전 시험항목 × 배치에 대한 두 방식 비교표·상세 요약·원자료 (기존 LIMS 앱 정보 복원).

    batch 지정 시 해당 배치만.
    """
    df = stability_df(code, test_type)
    notes = _month_notes(df)
    if df.empty:
        return {"ok": False, "reason": "데이터 없음", **notes}
    df = df.copy()
    if batch:
        df = df[df["제조번호"].astype(str) == str(batch)]
        if df.empty:
            return {"ok": False, "reason": f"배치 {batch} 데이터 없음"}
    both_na = df["규격하한"].isna() & df["규격상한"].isna()
    df.loc[both_na, "규격하한"] = spec_low
    df.loc[both_na, "규격상한"] = spec_high
    col_map = {"batch": "제조번호", "test": "시험항목", "major": "대분류",
               "time": "시점(개월)", "assay": "결과값",
               "spec_low": "규격하한", "spec_high": "규격상한"}
    rp = analyze_dataframe(df, col_map, spec_low, spec_high, "pooled")
    ri = analyze_dataframe(df, col_map, spec_low, spec_high, "independent")

    # 가속시험(6개월 종료)은 유효기간 산출 대상 아님 → shelf 표시 안 함
    _accel = bool(re.search(r"가속|accel", str(test_type), re.I))
    if _accel:
        for r in list(rp) + list(ri):
            r.shelf_life = None
            r.limiting_side = "가속시험 — 유효기간 산출 대상 아님(6개월 종료)"

    def _srow(r):
        return {"component": r.test_item, "batch": r.batch, "n": int(r.n),
                "slope": None if np.isnan(r.slope) else round(float(r.slope), 4),
                "intercept": None if np.isnan(r.intercept) else round(float(r.intercept), 3),
                "r2": None if np.isnan(r.r_squared) else round(float(r.r_squared), 4),
                "trend": r.trend,
                "shelf": None if r.shelf_life is None else round(float(r.shelf_life), 1),
                "limit": r.limiting_side}
    summary_pooled = [_srow(r) for r in sorted(rp, key=lambda r: (r.test_item, r.batch))]
    summary_indep = [_srow(r) for r in sorted(ri, key=lambda r: (r.test_item, r.batch))]
    pmap = {(r.test_item, r.batch): r for r in rp}
    imap = {(r.test_item, r.batch): r for r in ri}
    comparison = []
    for k in sorted(pmap, key=lambda k: (k[0], k[1])):
        sp = pmap[k].shelf_life
        si = imap[k].shelf_life if k in imap else None
        comparison.append({"component": k[0], "batch": k[1],
                           "pooled": None if sp is None else round(float(sp), 1),
                           "indep": None if si is None else round(float(si), 1),
                           "diff": None if (sp is None or si is None) else round(float(sp - si), 1)})
    raw = []
    for r in df.sort_values(["시험항목", "제조번호", "시점(개월)"]).to_dict("records"):
        raw.append({"제조번호": r["제조번호"], "시험항목": r["시험항목"], "대분류": r["대분류"],
                    "시점": r["시점(개월)"], "결과값": r["결과값"],
                    "규격하한": None if (isinstance(r["규격하한"], float) and np.isnan(r["규격하한"])) else r["규격하한"],
                    "규격상한": None if (isinstance(r["규격상한"], float) and np.isnan(r["규격상한"])) else r["규격상한"]})
    wp = min([r.shelf_life for r in rp if r.shelf_life is not None], default=None)
    wi = min([r.shelf_life for r in ri if r.shelf_life is not None], default=None)
    return {"ok": True, "summaryPooled": summary_pooled, "summaryIndep": summary_indep,
            "comparison": comparison, "raw": raw,
            "worstPooled": None if wp is None else round(float(wp), 1),
            "worstIndep": None if wi is None else round(float(wi), 1), **notes}


def stability_excel(code: str, test_type: str, spec_low: float = 90.0,
                    spec_high: float = 150.0, batch: Optional[str] = None) -> bytes:
    """안정성 분석결과 Excel(.xlsx) — 두방식비교·요약(통합/독립)·원자료 4개 시트."""
    from openpyxl import Workbook
    t = stability_tables(code, test_type, spec_low, spec_high, batch)
    wb = Workbook()
    ws = wb.active
    ws.title = "두방식비교"
    ws.append(["시험항목", "제조번호", "통합(권장)", "배치별독립", "차이(통합-독립)"])
    for r in t.get("comparison", []):
        ws.append([r["component"], r["batch"], r["pooled"], r["indep"], r["diff"]])
    for title, key in [("요약_통합", "summaryPooled"), ("요약_독립", "summaryIndep")]:
        s = wb.create_sheet(title)
        s.append(["시험항목", "제조번호", "데이터수", "기울기", "절편", "R2", "추세", "유효기간(개월)", "제한규격"])
        for r in t.get(key, []):
            s.append([r["component"], r["batch"], r["n"], r["slope"], r["intercept"],
                      r["r2"], r["trend"], r["shelf"], r["limit"]])
    s = wb.create_sheet("원자료")
    s.append(["제조번호", "시험항목", "대분류", "시점(개월)", "결과값", "규격하한", "규격상한"])
    for r in t.get("raw", []):
        s.append([r["제조번호"], r["시험항목"], r["대분류"], r["시점"], r["결과값"], r["규격하한"], r["규격상한"]])
    import io as _io
    buf = _io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
