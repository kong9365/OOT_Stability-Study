# -*- coding: utf-8 -*-
"""a4ef25c 응답과 같은지 — 합성 자료로 굳힌 정답 파일과 견준다.

- 안정성 분석 · APQR 묶어 보기: 한 글자도 같아야 한다(M1 — OOT 규칙이 새지 않음).
  단 2026-10-22 '거짓 0' 고침으로 stab_P1_FIN · pooled_all · pooled_all_2023 · pooled_one 을 갱신했다 —
  원문 100.20 이 저장 숫자 0 으로 들어가 회귀·풀링에 0 이 섞였던 것(풀링 σ 12.66 → 3.05, 0 의 관리이탈 사라짐).
  2026-12-07 재분석: 안정성 응답에 noShelf·shortBatches·worstCensored 칸을 더하고 ANCOVA 안내를 '참고 판정'으로
  고쳐 stab_* 를 갱신했다 — 숫자(기울기·유효기간·σ)는 한 글자도 바뀌지 않음을 칸별 비교로 확인.
  2026-12-07 사용자 결정 반영으로 stab_* · stabtab_* · pooled_* 를 다시 갱신했다(전후 칸별 비교는 작업 보고):
  ① 외삽 한도 ICH Q1E(min(2X, X+12)) — 12개월 자료의 유효기간이 24개월을 넘지 않고 '교차 없음(외삽 한도)'로 표시
  ② 안정성·APQR 도 OOT 와 같은 값 규칙(규칙적용값 · 거짓 0·재시험 원값·2차 이상 단계 제외) — 표본 수 n 이 바뀜
  ③ 시점간 OOT 를 모든 배치의 회귀 잔차로(tpRows 에 batch 칸, tpBatch '전체 N개').
  ④ 같은 시험항목 이름이 여러 대분류에 있으면 한 대분류만 분석(stab_P1_FIN: 용출·함량이 섞여 49배치 → 함량 25배치).
  ⑤ 독립 검토 반영: 시점간 OOT 를 '그 점을 뺀 회귀 예측 잔차'로(끝 시점이 회귀선을 끌어 이탈을 숨기지 않게),
     LOT 을 골라도 통합 σ 는 전 배치로. lots_P1_LT 의 23003 이 ⚠ 로 바뀜 — 0개월(출하) 100.6 이 그 배치
     추세 예측 99.93 보다 +3.3σ(예전 맞춘 회귀선 잔차로는 회귀선이 그 점 쪽으로 끌려 정상).
  ⑥ 2026-12-09 표시 자릿수 고침: tpRows 의 meas·pred 를 소수 둘째 자리로 자르지 않고(pred 0.005 미만 차이),
     점마다 예측 σ(sig)·관리 범위(lo·hi — 높은 쪽 LOQ 반영, 검열값 없음) 칸을 더함(차트용). meas·pred·sig 는
     유효숫자 6자리. 판정·유효기간은 그대로. 2026-12-09: 의뢰번호(req) 칸 추가(화면 툴팁용).
- OOT 화면(oot_lot_summary): 규칙 줄이 없는 자료에서, 새로 더한 칸만 빼면 한 글자도 같아야 한다.
"""
from __future__ import annotations

import copy

import pytest

import golden_cases as G

# OOT 화면 응답에 새로 더한 칸(D-3① 대분류 · 규칙으로 뺀 줄 표시) — 이것만 빼고 견준다.
ADDED_ITEM_KEYS = ("group", "text", "ruleInfo")
ADDED_LOT_KEYS = ("excluded", "stabCrit", "stabWarn", "stabItems")
ADDED_TOP_KEYS = ("excluded", "ruleNote", "stabBasis")


def _strip_added(resp: dict) -> dict:
    resp = copy.deepcopy(resp)
    for k in ADDED_TOP_KEYS:
        resp.pop(k, None)
    for lot in resp.get("lots", []):
        for k in ADDED_LOT_KEYS:
            lot.pop(k, None)
        for it in lot.get("items", []) + lot.get("normalItems", []):
            for k in ADDED_ITEM_KEYS:
                it.pop(k, None)
    return resp


def _golden(name: str) -> str:
    with open(G.golden_path(name), encoding="utf-8") as f:
        return f.read().rstrip("\n")


@pytest.mark.parametrize("name,ds,fn", G.UNCHANGED_CASES, ids=[c[0] for c in G.UNCHANGED_CASES])
def test_stability_and_apqr_unchanged(fake_dbx, name, ds, fn):
    import kdp_core
    fake_dbx(G.ROWS[ds]())
    assert G.dumps(fn(kdp_core)) == _golden(name)


@pytest.mark.parametrize("name,ds,fn", G.LOT_CASES, ids=[c[0] for c in G.LOT_CASES])
def test_oot_lots_same_as_a4ef25c(fake_dbx, name, ds, fn):
    import kdp_core
    fake_dbx(G.ROWS[ds]())
    assert G.dumps(_strip_added(fn(kdp_core))) == _golden(name)
