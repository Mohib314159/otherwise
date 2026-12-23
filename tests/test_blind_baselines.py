"""The baseline comparison: known answers on hand-made series, and the committed runs."""
import json
import math
import os

import pytest

from scripts import blind_baselines as bb
from scripts import blind_sql, next_eval_costs


def make(values_before, values_after, gap_prediction=None):
    """A series of (date, is_before, value, prediction), one value per month.
    Each argument is a list of years, each a list of 12 monthly values."""
    out, year = [], 2018
    for block, pre in ((values_before, True), (values_after, False)):
        for months in block:
            out += [(f"{year}-{m:02d}-15", pre, v, gap_prediction) for m, v in enumerate(months, 1)]
            year += 1
    return out


SEASON = [0.3, 0.35, 0.45, 0.6, 0.75, 0.8, 0.8, 0.75, 0.65, 0.5, 0.4, 0.3]


@pytest.mark.parametrize("avg", ["mean", "median"])
def test_a_yearly_cycle_with_no_change_scores_zero(avg):
    s = make([SEASON] * 3, [SEASON])
    assert bb.score_seasonal(s, avg) == pytest.approx(0.0)


@pytest.mark.parametrize("avg", ["mean", "median"])
def test_a_step_on_top_of_the_cycle_scores_the_step(avg):
    s = make([SEASON] * 3, [[v - 0.2 for v in SEASON]])
    assert bb.score_seasonal(s, avg) == pytest.approx(0.2)


def test_plain_drop_is_fooled_by_the_season_but_same_month_is_not():
    winter_only_after = [(f"2021-{m:02d}-15", False, SEASON[m - 1], None) for m in (1, 2, 12)]
    s = make([SEASON] * 3, []) + winter_only_after
    assert bb.score_naive(s) > 0.2
    assert bb.score_seasonal(s) == pytest.approx(0.0)


def test_median_ignores_one_bad_value():
    after = list(SEASON)
    after[0] -= 1.2
    s = make([SEASON] * 3, [after])
    assert bb.score_seasonal(s, "median") == pytest.approx(0.0)
    assert bb.score_seasonal(s, "mean") == pytest.approx(0.1)


def test_control_gap_is_prediction_minus_observed():
    s = make([[0.8] * 12], [[0.5] * 12], gap_prediction=0.75)
    assert bb.score_synth_gap(s) == pytest.approx(0.25)
    assert bb.score_synth_gap(make([[0.8] * 12], [[0.5] * 12])) is None


def test_missing_series_never_fires_and_counts_as_a_miss():
    assert bb.series({"charts": {}}, "clearing") == []
    rows = [{"expected": "REAL", "status": "NOT_REAL",
             "scores": {("seasonal", "mean"): bb.score_seasonal([])}}]
    assert bb.evaluate(rows, "seasonal")["detected"]["k"] == 0
    assert bb.evaluate(rows, "seasonal")["detected"]["n"] == 1


def test_fires_only_strictly_above_the_threshold():
    row = {"scores": {("seasonal", "mean"): 0.05}}
    assert not bb.fires(row, "seasonal", thr=0.05)
    assert bb.fires(row, "seasonal", thr=0.049)


def test_wilson_known_values():
    lo, hi = bb.wilson(50, 100)
    assert (lo, hi) == (pytest.approx(0.4038, abs=1e-4), pytest.approx(0.5962, abs=1e-4))
    lo, hi = bb.wilson(0, 10)
    assert lo == 0.0 and hi == pytest.approx(0.2775, abs=1e-4)


def test_mcnemar_exact_known_values():
    assert bb.mcnemar_exact(0, 0) == 1.0
    assert bb.mcnemar_exact(0, 5) == pytest.approx(2 / 32)
    assert bb.mcnemar_exact(1, 9) == pytest.approx(2 * 11 / 1024)
    assert bb.mcnemar_exact(5, 5) == 1.0


@pytest.fixture(scope="module")
def result():
    return bb.analyse(splits=200)


@pytest.fixture(scope="module")
def rows():
    return bb.load_runs()


def row_of(result, method, average):
    return next(t for t in result["table"] if t["method"] == method and t["average"] == average)


def test_full_method_row_equals_the_published_summary(result):
    with open(os.path.join(bb.RUN_DIR, "summary.json"), encoding="utf-8") as f:
        overall = json.load(f)["overall"]
    full = row_of(result, "full", None)
    assert full["detected"]["k"] == overall["events"]["hit"] == 69
    assert full["false_alarms"]["k"] == overall["nulls"]["false_alarm"] == 1
    assert full["no_verdict_events"] == overall["events"]["cant_tell"]
    assert full["no_verdict_nulls"] == overall["nulls"]["cant_tell"]


def test_headline_counts(result):
    got = {a: (row_of(result, "seasonal", a)["detected"]["k"], row_of(result, "seasonal", a)["false_alarms"]["k"])
           for a in ("mean", "median")}
    assert got == {"mean": (121, 3), "median": (120, 1)}


def test_loss_table_adds_up(result):
    table = result["loss"]
    assert sum(x["events_lost"] for x in table) == 130 - 69 == result["lost_events"]["n"]
    assert sum(x["nulls_cant_tell"] for x in table) == 38
    for cut in result["cuts"]:
        if cut["cut"] != "onset":
            assert sum(g["events"] for g in cut["groups"]) == 130
            assert sum(g["full"] for g in cut["groups"]) == 69
    onset = next(c for c in result["cuts"] if c["cut"] == "onset")
    assert sum(g["events"] for g in onset["groups"]) == 115


def test_unknown_stop_reason_is_an_error_not_a_silent_bucket():
    with pytest.raises(ValueError):
        bb.stop_rule({"id": "x", "reasons": ["something new"]})


def test_committed_reports_match_the_code():
    full = bb.analyse()
    with open(os.path.join(bb.RUN_DIR, "baselines.json"), encoding="utf-8") as f:
        saved = json.load(f)
    assert json.loads(json.dumps(full)) == saved
    with open(bb.DOC_PATH, encoding="utf-8") as f:
        assert f.read() == bb.render(full)
    with open(blind_sql.DOC_PATH, encoding="utf-8") as f:
        assert f.read() == blind_sql.render(blind_sql.build_db())


def test_database_counts_equal_the_json_counts(rows):
    db = blind_sql.build_db()
    one = lambda q: db.execute(q).fetchone()[0]
    assert one("SELECT COUNT(*) FROM item") == len(rows) == 247
    assert one("SELECT COUNT(*) FROM receipt") == sum(len(r["run"]["receipts"]) for r in rows)
    assert one("SELECT COUNT(*) FROM signal") == sum(len(r["run"]["signals"]) for r in rows)
    assert one("SELECT COUNT(*) FROM item WHERE expected='REAL' AND status='REAL'") == 69
    assert set(blind_sql.load_queries()) == set(blind_sql.TITLES)


def test_next_evaluation_plan_quotes_the_computed_numbers(rows):
    with open(os.path.join(bb.ROOT, "docs", "NEXT_EVALUATION.md"), encoding="utf-8") as f:
        doc = f.read()
    for p, *cells in next_eval_costs.width_table():
        line = f"| {p:.0%} | " + " | ".join(f"{100 * lo:.1f} to {100 * hi:.1f}" for _, lo, hi in cells) + " |"
        assert line in doc
    c = next_eval_costs.costs(rows)
    assert f"{c['median_s']:.0f} s at the median" in doc and f"{c['mean_s']:.0f} s on average" in doc
    assert f"about {c['gb_per_run_median']:.1f} GB per item" in doc
    assert f"about {c['new_raw_tb']:.1f} TB" in doc
    assert math.isclose(c["new_run_h"], 60, abs_tol=1)
