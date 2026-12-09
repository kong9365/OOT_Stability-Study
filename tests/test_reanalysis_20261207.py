# -*- coding: utf-8 -*-
"""2026-12-07 재분석에서 고친 것 — 유효기간 경계 · OOT→안정성 연동 시험종류 찾기."""
from __future__ import annotations

import oot_fake_rows as F
import stability as st


# ── 유효기간(stability.analyze) 경계 ─────────────────────────────────────────
def test_start_violation_gives_no_shelf_even_with_other_side():
    """0개월에서 이미 하한 밖 → 유효기간 없음. 예전에는 상한 쪽 탐색 끝값(60개월)을 냈다."""
    r = st.analyze("B", "x", [0, 3, 6, 9, 12], [94.8, 94.0, 93.2, 92.4, 91.6], 95, 105, conf=0.975)
    assert r.shelf_life is None
    assert r.limiting_side == "시작부터 규격 위반"


def test_no_crossing_is_labelled_as_search_end_not_crossing():
    """외삽 한도까지 신뢰구간이 규격 안 → 값은 한도, 사유는 '교차 없음'(예전엔 60개월 · 'CI 하한 교차')."""
    r = st.analyze("B", "x", [0, 3, 6, 9, 12], [100.1, 99.9, 100.0, 100.1, 99.95], 95, 105, conf=0.975)
    assert r.shelf_life == 24.0                       # ICH Q1E: min(2×12, 12+12)
    assert r.limiting_side.startswith("교차 없음")
    assert "ICH Q1E" in r.limiting_side


def test_extrapolation_limit_follows_ich_q1e():
    """마지막 시점 X 의 2배와 X+12 중 작은 값까지만 늘린다 — 6개월 자료는 12, 24개월 자료는 36."""
    flat = lambda xs: [100.0 + 0.01 * (i % 2) for i in range(len(xs))]
    for xs, lim in (([0, 3, 6], 12.0), ([0, 6, 12, 18, 24], 36.0)):
        r = st.analyze("B", "x", xs, flat(xs), 90, 110, conf=0.975)
        assert r.shelf_life == lim, (xs, r.shelf_life)


def test_real_crossing_beyond_limit_is_capped():
    """신뢰구간이 한도 뒤에서야 규격을 넘으면 한도에서 끊고 '≥' 로 본다(예전엔 그 뒤 교차점을 그대로 냈다)."""
    r = st.analyze("B", "x", [0, 3, 6, 9, 12], [100, 99.9, 99.8, 99.7, 99.6], 95, 105, conf=0.975)
    assert r.shelf_life == 24.0 and r.limiting_side.startswith("교차 없음")


def test_real_crossing_unchanged():
    r = st.analyze("B", "x", [0, 3, 6, 9, 12], [100, 99.2, 98.3, 97.6, 96.8], 95, 105, conf=0.975)
    assert 12 < r.shelf_life < 24
    assert r.limiting_side == "하한 95 (CI 하한 교차)"


def test_single_timepoint_batch_is_short_not_60_months():
    """같은 시점 값만 둘 → 기울기를 낼 수 없다. 예전에는 pooled 에서 유효기간 60.0 이 나왔다."""
    r = st.analyze("B", "x", [6, 6], [99, 98], 95, 105, conf=0.975, se_pool=0.5, df_pool=3)
    assert r.shelf_life is None
    assert r.trend == "데이터 부족"


# ── OOT → 안정성 연동: 품목·LOT 이 있는 안정성 시험종류 찾기 ────────────────────
def _types(monkeypatch):
    import kdp_core
    monkeypatch.setattr(kdp_core, "_fetch_test_types", lambda: [F.TT_FIN, F.TT_LT])
    kdp_core._testtype_cache["types"] = None


def test_locate_finds_stability_type_and_batch(fake_dbx, monkeypatch):
    import kdp_core
    fake_dbx(F.plain_rows())
    _types(monkeypatch)
    got = kdp_core.stability_locate(F.P1, "23001")
    assert got["types"] == [{"testType": F.TT_LT, "hasBatch": True}]
    assert got["errors"] == 0


def test_locate_reports_missing_batch(fake_dbx, monkeypatch):
    import kdp_core
    fake_dbx(F.plain_rows())
    _types(monkeypatch)
    got = kdp_core.stability_locate(F.P1, "24010")   # 완제품에만 있는 LOT
    assert got["types"] == [{"testType": F.TT_LT, "hasBatch": False}]


def test_locate_product_without_stability(fake_dbx, monkeypatch):
    import kdp_core
    fake_dbx(F.plain_rows())
    _types(monkeypatch)
    assert kdp_core.stability_locate(F.P2, "x")["types"] == []


def test_stability_response_lists_batches_without_shelf(fake_dbx, monkeypatch):
    """유효기간을 못 낸 배치를 noShelf/shortBatches 로 알린다(worst-case 에서 조용히 빠지지 않게)."""
    import kdp_core
    fake_dbx(F.plain_rows())
    _types(monkeypatch)
    a = kdp_core.stability_analysis(F.P1, F.TT_LT)
    assert a["ok"] and isinstance(a["noShelf"], list) and isinstance(a["shortBatches"], int)
    shelfless = [b for b in a["batches"] if b["shelf"] is None and b["limit"] != "-"]
    assert [x["batch"] for x in a["noShelf"]] == [b["batch"] for b in shelfless]
    assert a["shortBatches"] == sum(1 for b in a["batches"] if b["shelf"] is None and b["limit"] == "-")
    assert a["worstCensored"] == bool(a["worst"] and a["worst"]["limit"].startswith("교차 없음"))


# ── 안정성 OOT = 배치 회귀선 잔차/σ (2026-12-07 '회귀 잔차로 통일') ─────────────────
def _fake_stab(monkeypatch, rows):
    import kdp_core
    import pandas as pd
    df = pd.DataFrame(rows, columns=["제조번호", "시험항목", "대분류", "시점(개월)", "결과값", "의뢰번호"])
    monkeypatch.setattr(kdp_core, "stability_df", lambda code, tt: df)
    return kdp_core


def _batch(b, ys, item="함량", grp="함량", times=(0, 3, 6, 9, 12, 18)):
    return [[b, item, grp, float(t), float(y), f"R{b}{t}"] for t, y in zip(times, ys)]


def test_decline_alone_is_not_oot(monkeypatch):
    """꾸준히 내려가는 배치(분해) — 시점을 섞은 μ±σ 로는 마지막 시점이 튀지만 잔차로는 정상."""
    rows = (_batch("A", [100, 99, 98, 97, 96, 94.05]) + _batch("B", [100.2, 99.1, 98.1, 97.2, 95.9, 94.1])
            + _batch("C", [99.8, 98.9, 97.9, 96.8, 96.1, 93.9]))
    k = _fake_stab(monkeypatch, rows)
    flags = k.stab_lot_flags("X", "장기 안정성시험")
    assert all(f["crit"] == 0 for f in flags.values())       # 우연한 '주의'(±2σ)는 있을 수 있다
    # 예전 판정(시점을 섞은 μ±σ)이면 18개월 점이 이탈로 보였을 자료다
    import pandas as pd
    vals = pd.Series([r[4] for r in rows])
    assert abs((94.05 - vals.mean()) / vals.std()) > 1.5


def test_point_off_its_trend_is_flagged_with_request(monkeypatch):
    rows = (_batch("A", [100, 99, 98, 97, 96, 94]) + _batch("B", [100, 99, 95.5, 97, 96, 94])
            + _batch("C", [100.1, 98.9, 98.1, 96.9, 96.0, 94.1]))
    k = _fake_stab(monkeypatch, rows)
    flags = k.stab_lot_flags("X", "장기 안정성시험")
    assert set(flags) == {"B"}
    top = flags["B"]["items"][0]
    assert top["time"] == 6.0 and top["z"] < -2
    pts = [p for p in k.stab_resid_points("X", "장기 안정성시험") if p["batch"] == "B" and p["time"] == 6.0]
    assert pts[0]["req"] == "RB6"


def test_groups_are_pooled_separately(monkeypatch):
    """같은 시험항목이라도 대분류가 다르면 따로 회귀·σ (한 묶음의 큰 흩어짐이 다른 묶음 판정에 섞이지 않게)."""
    rows = (_batch("A", [100, 99, 98, 97, 96, 94], grp="함량")
            + _batch("B", [100.1, 99.1, 97.9, 97.0, 96.1, 94.0], grp="함량")
            + _batch("A", [5, 9, 2, 8, 3, 7], grp="기타"))
    k = _fake_stab(monkeypatch, rows)
    pts = k.stab_resid_points("X", "장기 안정성시험")
    sig = {g: [p["sigma"] for p in pts if p["group"] == g] for g in ("함량", "기타")}
    assert sig["함량"] and sig["기타"]
    assert max(sig["함량"]) < min(sig["기타"]) / 5      # 흩어진 '기타' 의 σ 가 '함량' 에 섞이지 않는다


def test_lot_summary_uses_residual_for_stability(fake_dbx, monkeypatch):
    import kdp_core
    fake_dbx(F.rule_rows())
    monkeypatch.setattr(kdp_core, "_fetch_stability_schedule", lambda c, t: None)
    called = {}
    monkeypatch.setattr(kdp_core, "stab_lot_flags",
                        lambda code, tt: called.setdefault("x", {"23002": {"crit": 1, "warn": 0, "items": [
                            {"name": "함량", "group": "", "time": 6.0, "val": 1, "pred": 2, "z": -3.5,
                             "status": "관리이탈"}]}}))
    s = kdp_core.oot_lot_summary(F.P1, F.TT_LT)
    assert s["stabBasis"] == "회귀 잔차"
    by = {l["lot"]: l for l in s["lots"]}
    assert by["23002"]["flagged"] and by["23002"]["stabCrit"] == 1
    assert not by["23001"]["flagged"]


def test_lot_summary_finished_product_unchanged(fake_dbx):
    import kdp_core
    fake_dbx(F.rule_rows())
    s = kdp_core.oot_lot_summary(F.P1, F.TT_FIN)
    assert "stabBasis" not in s and all("stabCrit" not in l for l in s["lots"])


# ── 안정성·APQR 도 OOT 화면과 같은 값 규칙(규칙적용값 · 뺀 줄 제외) ───────────────────
def test_rule_values_drop_excluded_and_use_rule_value():
    import kdp_core
    import pandas as pd
    pdf = pd.DataFrame({"품목코드": ["1"] * 3, "제조번호": ["L1", "L2", "L3"], "대분류": [""] * 3,
                        "시험항목": ["함량"] * 3, "규칙적용값": ["1219", "", "99.5"],
                        "뺀까닭": ["", "거짓 0", ""], "적부": ["Y", "Y", "Y"], "의뢰번호": ["", "", ""],
                        "LOT결과_0제외": ["", "0", "99.5"]})
    v = kdp_core.rule_values(pdf, "완제품").tolist()
    assert v[0] == 1219.0 and v[1] != v[1] and v[2] == 99.5


def test_same_item_name_in_two_groups_is_not_mixed(fake_dbx, monkeypatch):
    """같은 시험항목 이름이 두 대분류에 있으면 하나씩 본다(예전엔 섞여 배치가 겹쳐 나왔다)."""
    import kdp_core
    fake_dbx(F.rule_rows())
    _types(monkeypatch)
    a = kdp_core.stability_analysis(F.P1, F.TT_FIN)
    assert a["testGroups"] == ["용출", "함량"] and a["testGroup"] == "함량"
    b = kdp_core.stability_analysis(F.P1, F.TT_FIN, test_item=a["testItem"], test_group="용출")
    assert b["testGroup"] == "용출"
    df = kdp_core.stability_df(F.P1, F.TT_FIN)
    d = df[df["시험항목"] == a["testItem"]]
    for res, g in ((a, "함량"), (b, "용출")):
        assert res["pairCount"] == int((d["대분류"] == g).sum())


def test_extrapolation_limit_is_per_group_not_per_batch():
    """갓 들어온 배치(3개월 자료)가 자기 한도(6개월) 값으로 worst-case 를 정하지 않는다 — 한도는 묶음의 최장 시점."""
    import pandas as pd
    rows = []
    for b in "ABC":
        for t, y in zip((0, 3, 6, 9, 12, 18, 24, 36), (100, 99.8, 99.5, 99.4, 99.1, 98.8, 98.4, 97.7)):
            rows.append([b, "함량", float(t), y + (0.05 if b == "B" else 0)])
    rows += [["D", "함량", 0.0, 100.0], ["D", "함량", 3.0, 99.9]]
    df = pd.DataFrame(rows, columns=["b", "t_", "time", "y"])
    res = {r.batch: r for r in st.analyze_dataframe(df, {"batch": "b", "test": "t_", "time": "time", "assay": "y"},
                                                     95, 105, method="pooled")}
    assert not str(res["D"].limiting_side).startswith("교차 없음 (외삽 한도 6")
    assert all(r.shelf_life is None or r.shelf_life <= 48.0 for r in res.values())


# ── 독립 검토(2026-12-07)에서 짚인 반례 ──────────────────────────────────────────
def _frame(rows):
    import pandas as pd
    return pd.DataFrame(rows, columns=["제조번호", "시험항목", "대분류", "시점(개월)", "결과값", "의뢰번호",
                                       "값해석", "LOQ"])


def _good(b, times=(0, 3, 6, 9, 12), slope=-0.2):
    noise = (0.03, -0.02, 0.01, -0.03, 0.02, 0.0)
    return [[b, "i", "g", float(t), 100 + slope * t + noise[k], f"R{b}{t}", "숫자", float("nan")]
            for k, t in enumerate(times)]


def test_new_last_point_drop_is_caught_despite_leverage():
    """0·3·6개월 100/99.41/95 — 끝 시점이 회귀선을 끌어 예전 잔차로는 6개월이 '정상'이었다."""
    import kdp_core
    rows = _good("A") + _good("B") + [["C", "i", "g", 0.0, 100.0, "RC0", "숫자", float("nan")],
                                      ["C", "i", "g", 3.0, 99.41, "RC3", "숫자", float("nan")],
                                      ["C", "i", "g", 6.0, 95.0, "RC6", "숫자", float("nan")]]
    pts = {(p["batch"], p["time"]): p for p in kdp_core._stab_judge_frame(_frame(rows))}
    assert pts[("C", 6.0)]["status"] == "관리이탈"
    # 시점 3개 배치에서 이탈 하나 때문에 다른 두 점까지 같이 걸리지 않는다(2차 검토 A)
    assert pts[("C", 0.0)]["status"] == "정상" and pts[("C", 3.0)]["status"] != "관리이탈"


def test_young_batch_drop_caught_on_steep_decline():
    """감소가 큰 항목(36개월 100→85)에서 갓 시작한 배치의 3개월 92(예상 약 99)를 잡는다 — 시점을 섞은
    μ±σ 는 감소폭만큼 σ 가 커져 놓쳤다(2차 검토 B)."""
    import kdp_core
    rows = []
    for b, off in (("A", 0.0), ("B", 0.3), ("C", -0.2)):
        for k, t in enumerate((0, 3, 6, 9, 12, 18, 24, 36)):
            rows.append([b, "i", "g", float(t), 100 + off - (15 / 36) * t + (0.1, -0.1)[k % 2], f"R{b}{t}",
                         "숫자", float("nan")])
    rows += [["D", "i", "g", 0.0, 100.1, "RD0", "숫자", float("nan")],
             ["D", "i", "g", 3.0, 92.0, "RD3", "숫자", float("nan")]]
    p = [p for p in kdp_core._stab_judge_frame(_frame(rows)) if p["batch"] == "D" and p["time"] == 3.0][0]
    assert p["status"] == "관리이탈"


def test_two_point_batch_falls_back_to_other_batches():
    """시점이 둘뿐인 배치는 회귀선이 두 점을 지나 잔차가 늘 0 — 다른 배치 추세와 견준다(이탈 80.0 을 잡는다)."""
    import kdp_core
    rows = _good("A") + _good("B") + [["C", "i", "g", 0.0, 100.0, "", "숫자", float("nan")],
                                      ["C", "i", "g", 3.0, 80.0, "RC3", "숫자", float("nan")]]
    p = [p for p in kdp_core._stab_judge_frame(_frame(rows)) if p["batch"] == "C" and p["time"] == 3.0][0]
    assert p["basis"] == "다른 배치 추세" and p["status"] == "관리이탈"


def test_same_time_same_value_keeps_each_request():
    import kdp_core
    rows = _good("A") + [["A", "i", "g", 6.0, 100 - 1.2 + 0.01, "R-dup", "숫자", float("nan")]]
    reqs = sorted(p["req"] for p in kdp_core._stab_judge_frame(_frame(rows)) if p["time"] == 6.0)
    assert reqs == ["R-dup", "RA6"]


def test_not_detected_values_are_not_flagged():
    """불검출(→0) 사이의 작은 검출값을 이탈로 보지 않는다 — OOT 화면과 같은 judge_z."""
    import kdp_core
    rows = []
    for b in "AB":
        for k, t in enumerate((0, 3, 6, 9, 12)):
            nd = not (b == "A" and t == 9)
            rows.append([b, "유연", "g", float(t), 0.0 if nd else 0.05, f"R{b}{t}",
                         "불검출" if nd else "숫자", 0.05])
    flagged = [p for p in kdp_core._stab_judge_frame(_frame(rows)) if p["status"] in ("주의", "관리이탈")]
    assert flagged == []


def test_batch_view_uses_same_sigma_as_all_batches(fake_dbx, monkeypatch):
    """LOT 을 골라 넘어가도 시점간 OOT 의 판정이 전 배치 판정과 같다(예전엔 그 배치 하나의 오차를 썼다)."""
    import kdp_core
    fake_dbx(F.rule_rows())
    _types(monkeypatch)
    monkeypatch.setattr(kdp_core, "_fetch_stability_schedule", lambda c, t: None)
    a = kdp_core.stability_analysis(F.P1, F.TT_LT)
    one = kdp_core.stability_analysis(F.P1, F.TT_LT, test_item=a["testItem"], batch="23002")
    want = [(t["time"], t["dev"]) for t in a["tpRows"] if t["batch"] == "23002"]
    assert want and [(t["time"], t["dev"]) for t in one["tpRows"]] == want


# ── 실자료 대조(2026-12-07) 뒤 보강: 분해능 하한 · 비교 배치 수 ─────────────────────
def test_report_step_is_reporting_resolution():
    import kdp_core
    assert kdp_core._report_step([99.37, 100.02]) == 0.01
    assert kdp_core._report_step([100.6, 99.9, 98.0]) == 0.1
    assert kdp_core._report_step([100.0, 98.0]) == 1.0
    assert kdp_core._report_step([100 - 0.2 * 3 - 0.03]) == 0.01      # 부동소수 찌꺼기는 자릿수로 보지 않는다
    assert kdp_core._report_step([99.4, 99.5, 99.3, 99.2, 99.366667]) == 0.1   # 계산값 하나가 단위를 없애지 않는다
    assert kdp_core._report_step([100, 99, 98, 97, 96, 94, 100.1, 99.1, 97.9, 97.0, 96.1, 94.0]) == 0.1  # 끝자리 0
    assert kdp_core._report_step([1234567.8]) == 0.1                   # 큰 값의 소수도 자릿수로 본다
    assert kdp_core._report_step([float("inf"), 99.5]) == 0.1          # inf 는 거른다(예전엔 OverflowError)
    assert kdp_core._report_step([]) == 0.0


def _row(b, t, v):
    return [b, "i", "g", float(t), v, f"R{b}{t}", "숫자", float("nan")]


def test_one_digit_step_is_not_flagged_when_residual_sigma_is_below_resolution():
    """소수 첫째 자리로 보고하는 값이 추세선에 붙어(잔차 σ≈0) 한 자리(0.1) 차이가 3σ 를 넘던 것 — σ 하한을
    반 단위로 두어 '관리이탈'로 잡지 않는다. 실제 이탈(1.0)은 그대로 잡는다."""
    import kdp_core
    def rows(b, bump_t=None, bump=0.0):
        return [_row(b, t, round(y + (bump if t == bump_t else 0.0), 1))
                for t, y in zip((0, 3, 6, 9, 12, 18), (100.0, 99.7, 99.4, 99.1, 98.8, 98.2))]
    p = [p for p in kdp_core._stab_judge_frame(_frame(rows("A") + rows("B") + rows("C", 9, 0.1)))
         if p["batch"] == "C" and p["time"] == 9.0][0]
    assert p["status"] != "관리이탈" and p["sigma"] >= 0.05
    p = [p for p in kdp_core._stab_judge_frame(_frame(rows("A") + rows("B") + rows("C", 9, -1.0)))
         if p["batch"] == "C" and p["time"] == 9.0][0]
    assert p["status"] == "관리이탈"


def test_integer_reported_item_three_units_off_is_caught():
    """정수로 보고하는 항목 — 하한이 반 단위라 3단위 이탈은 관리이탈(한 단위 전체를 하한으로 두면 놓쳤다)."""
    import kdp_core
    ib = lambda b, bump=0: [_row(b, t, float(round(100 - 0.5 * t + (bump if t == 9 else 0)))) for t in (0, 3, 6, 9, 12, 18)]
    p = [p for p in kdp_core._stab_judge_frame(_frame(ib("A") + ib("B") + ib("C", -3)))
         if p["batch"] == "C" and p["time"] == 9.0][0]
    assert p["status"] == "관리이탈"


def test_single_other_batch_widens_sigma_by_batch_level_but_still_catches_drops():
    """자기 회귀가 되는 다른 배치가 하나뿐 — 공통선 σ 에 배치 간 차이가 없으므로 그 배치 다른 점들의 공통선
    잔차를 σ 에 더한다. 정상인 배치 수준 차이(0개월 100.6, 3개월 100.0)는 이탈이 아니고, 큰 이탈은 잡는다."""
    import kdp_core
    pts = [p for p in kdp_core._stab_judge_frame(_frame(_good("A") + [_row("C", 0, 100.6), _row("C", 3, 100.0)]))
           if p["batch"] == "C"]
    assert all(p["status"] != "관리이탈" for p in pts)
    cases = [(_good("A") + [_row("C", 0, 100.0), _row("C", 3, 99.41), _row("C", 6, 95.0)], 6.0),   # 끝 점 급락
             (_good("A") + [_row("C", 0, 100.6), _row("C", 3, 80.0)], 3.0)]                         # 시점 2개 큰 이탈
    steep = [[*_row("A", t, 100 - 1.0 * t + (0.03, -0.02)[k % 2])] for k, t in enumerate((0, 3, 6, 9, 12, 18, 24))]
    cases.append((steep + [_row("C", 0, 100.0), _row("C", 3, 93.0)], 3.0))                         # 가파른 감소
    for rows, t in cases:
        p = [p for p in kdp_core._stab_judge_frame(_frame(rows)) if p["batch"] == "C" and p["time"] == t][0]
        assert p["basis"] == "다른 배치 추세" and p["status"] == "관리이탈", (t, p)


def test_lot_items_carry_lims_text_for_display(fake_dbx, monkeypatch):
    """LOT 항목에 LIMS 결과 원문(text)을 싣는다 — 화면이 보고 자릿수 그대로 보이게('0.50' 을 '0.500' 으로 채우지 않음)."""
    import kdp_core
    fake_dbx(F.rule_rows())
    monkeypatch.setattr(kdp_core, "_fetch_stability_schedule", lambda c, t: None)
    s = kdp_core.oot_lot_summary(F.P1, "완제품")
    its = [it for l in s["lots"] for it in l["items"] + l["normalItems"]]
    assert its and any("text" in it for it in its)
    assert all(len(it.get("text", "")) <= 40 for it in its)


def test_chart_limits_follow_judgement_rules():
    """차트 관리 범위(lo·hi)는 판정과 같은 규칙 — 높은 쪽은 max(예측+3σ, LOQ), 불검출·LOQ 미만 점은 범위 없음,
    범위 밖 ⇔ 관리이탈."""
    import kdp_core
    rows = _good("A") + _good("B") + _good("C")
    rows[7] = rows[7][:6] + ["불검출", 0.5]                       # B 의 한 점을 불검출로
    rows = [r[:7] + [0.5] for r in rows]                         # LOQ 0.5(값 100 근처보다 한참 아래 — 상한엔 영향 없음)
    pts = kdp_core._stab_judge_frame(_frame(rows))
    for p in pts:
        if p["censored"]:
            assert p["lo"] is None and p["hi"] is None
        elif p["sigma"] is not None:
            assert abs(p["hi"] - max(p["pred"] + 3 * p["sigma"], 0.5)) < 1e-9
            assert (p["status"] == "관리이탈") == (p["value"] > p["hi"] or p["value"] < p["lo"])
    hi_loq = [r[:7] + [200.0] for r in _good("A") + _good("B") + _good("C")]   # LOQ 가 예측+3σ 보다 크면 상한 = LOQ
    p = [p for p in kdp_core._stab_judge_frame(_frame(hi_loq)) if p["sigma"] is not None][0]
    assert p["hi"] == 200.0


def test_sig6_keeps_small_values():
    import kdp_core
    assert kdp_core._sig6(0.00012) == 0.00012 and kdp_core._sig6(1.23e-5) == 1.23e-5 and kdp_core._sig6(99.366667) == 99.3667


def test_screen_code_is_revalidated_every_time():
    """화면 코드(js)는 Cache-Control: no-cache — 배포 뒤 예전 app.js 를 캐시에서 쓰지 않게(2026-12-09).
    index.html 의 app.js 버전 표시는 이번 판."""
    from fastapi.testclient import TestClient
    import dashboard_api
    c = TestClient(dashboard_api.app)
    r = c.get("/app.js")
    assert r.status_code == 200 and r.headers.get("cache-control") == "no-cache"
    html = c.get("/").text
    assert "app.js?v=" in html and "app.js?v=20261111" not in html


def test_rule_groups_match_we_rules_and_name_partner_lots():
    """경향이탈 설명(ruleInfo)은 판정(_we_run_rules)과 같은 점에만 붙고, 함께 걸린 점을 모두 담는다."""
    import random
    import kdp_core
    rnd = random.Random(7)
    for _ in range(2000):
        zs = [rnd.gauss(0, 1.6) for _ in range(rnd.randint(0, 12))]
        r2, r3 = kdp_core._we_run_rules(zs)
        g = kdp_core._we_rule_groups(zs)
        for i in range(len(zs)):
            names = {n for n, _s, _m in g.get(i, [])}
            assert ("연속3중2점 >2σ" in names) == r2[i] and ("연속5중4점 >1σ" in names) == r3[i]
            for _n, side, mem in g.get(i, []):
                assert i in mem and all(zs[j] * side > 0 for j in mem)
    assert kdp_core._we_rule_groups([0.3, 2.4, -0.5, 2.6, 0.2]) == {1: [("연속3중2점 >2σ", 1, [1, 3])], 3: [("연속3중2점 >2σ", 1, [1, 3])]}


def test_rules_manual_numbers_match_code():
    """메뉴얼(webapp/rules.js) 예시·상수가 계산 코드와 같은지 — 규칙을 바꾸면 이 시험이 메뉴얼 손질을 알린다."""
    import os
    import pandas as pd
    import kdp_core
    import oot_alarm  # noqa: F401  (알림 정책 이름 확인용 import 가 깨지지 않는지)
    txt = open(os.path.join(os.path.dirname(__file__), "..", "webapp", "rules.js"), encoding="utf-8").read()
    assert kdp_core.STAB_MIN_TIMES == 4 and "4개 이상" in txt
    assert kdp_core.STAGE_RECENT == 10 and kdp_core.STAGE_MAX_IN_RECENT == 2 and "최근 10배치 중 2배치" in txt
    mu, sr, R, sd = kdp_core._base_stats([24, 24, 25, 24, 24, 25, 24, 26])
    assert (mu, round(sr, 3), R, sd) == (24.5, 0.756, 1.0, 1.0) and "s = 0.756" in txt
    mu, sr, R, sd = kdp_core._base_stats([99.8, 100.2, 100.0, 99.6, 100.4, 100.1, 99.9, 100.3, 99.7, 101.6])
    assert round(mu, 2) == 100.16 and round(sd, 3) == 0.568 and round((101.6 - mu) / sd, 2) == 2.54
    assert f"{mu - 3 * sd:.2f} ~ {mu + 3 * sd:.2f}" in txt
    rows = []
    for b, ys in [("A", [100.2, 99.8, 99.3, 99.0, 98.5]), ("B", [100.0, 99.7, 99.2, 98.8, 98.4]), ("C", [100.1, 99.7, 97.9, 98.9, 98.5])]:
        rows += [{"제조번호": b, "시점(개월)": t, "결과값": y, "값해석": "숫자", "의뢰번호": "R"} for t, y in zip([0, 3, 6, 9, 12], ys)]
    p = [p for p in kdp_core._stab_judge_frame(pd.DataFrame(rows)) if p["batch"] == "C" and p["time"] == 6][0]
    assert p["status"] == "관리이탈" and f"{p['lo']:.2f} ~ {p['hi']:.2f}" in txt
    rows += [{"제조번호": "D", "시점(개월)": t, "결과값": y, "값해석": "숫자", "의뢰번호": "R"} for t, y in [(0, 100.1), (3, 98.2)]]
    p = [p for p in kdp_core._stab_judge_frame(pd.DataFrame(rows)) if p["batch"] == "D" and p["time"] == 3][0]
    assert p["basis"] == "다른 배치 추세" and p["status"] == "관리이탈" and f"z = −{abs(p['z']):.1f}" in txt
    assert f"예측 {p['pred']:.2f} · σ' {p['sigma']:.3f}" in txt


def test_lot_items_carry_rule_info_for_trend():
    """경향이탈 항목은 ruleInfo(규칙·방향·함께 걸린 LOT)를 싣는다."""
    import kdp_core
    import pandas as pd
    vals = [100.0, 100.1, 99.9, 100.0, 100.2, 99.8, 100.1, 99.9, 100.0, 100.1, 100.15, 100.16, 100.0, 100.17, 100.18]
    df = pd.DataFrame({"제조번호": [f"24{i:03d}" for i in range(len(vals))], "대분류": "함량", "시험항목": "X",
                       "LOT결과_0제외": [str(v) for v in vals], "OOT_구간분류_히트맵": "", "확인_평균": "", "확인_표준편차": "1"})
    judged, _ = kdp_core.judge_rows(df)
    tr = judged[judged["_상태"] == "경향이탈"]
    for _, r in tr.iterrows():
        info = r["_rule_info"]
        assert info and all(r["제조번호"] in g["lots"] and g["side"] in ("높음", "낮음") for g in info)


def test_rules_manual_false_zero_and_small_n_claims():
    """메뉴얼의 '거짓 0 → 원문 숫자' · '표본 적으면 이탈 불가' 설명이 코드와 맞는지."""
    import math
    import os
    import kdp_core
    txt = open(os.path.join(os.path.dirname(__file__), "..", "webapp", "rules.js"), encoding="utf-8").read()
    assert kdp_core._FALSE_ZERO_USE_TEXT and "원문 숫자(99.5)를 씁니다" in txt
    zmax = lambda n: (n - 1) / math.sqrt(n)
    assert zmax(10) < 3 < zmax(11) and zmax(5) < 2 < zmax(6) and "n ≤ 10 이면 관리이탈이 나올 수 없고" in txt
