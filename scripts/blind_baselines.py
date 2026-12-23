"""How much do the control areas and verdict rules buy on the blind sample?

    python -m scripts.blind_baselines          # rewrites baselines.json and docs/BASELINES.md

Reads only the committed runs in showcase/blind_v3. Nothing is fetched and no
verdict rule or threshold is changed. Each baseline looks at the same optical
series the app saved (NDVI for clearing, NBR for burns) and says "change" when
the drop is larger than verdict.MIN_EFFECT, the app's own smallest meaningful
change. That number was not tuned here.
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import json
import math
import os
import random
import statistics as st

from src.app.verdict import MIN_EFFECT

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RUN_DIR = os.path.join(ROOT, "showcase", "blind_v3")
DOC_PATH = os.path.join(ROOT, "docs", "BASELINES.md")
THRESHOLD = MIN_EFFECT["NDVI"]
assert MIN_EFFECT["NBR"] == THRESHOLD        # one number is used for both signals
AVERAGES = {"mean": st.mean, "median": st.median}


# ----------------------------------------------------------------------------
# data
# ----------------------------------------------------------------------------
def load_runs(run_dir: str = RUN_DIR) -> list[dict]:
    """One dict per blind item: the results.jsonl row plus its saved run under 'run'."""
    with open(os.path.join(run_dir, "results.jsonl"), encoding="utf-8") as f:
        rows = [json.loads(line) for line in f if line.strip()]
    for r in rows:
        with open(os.path.join(run_dir, "runs", r["run_id"] + ".json"), encoding="utf-8") as f:
            r["run"] = json.load(f)
    return rows


def signal_name(change_type: str) -> str:
    return "NBR" if change_type == "burn" else "NDVI"


def series(run: dict, change_type: str) -> list[tuple[str, bool, float, float | None]]:
    """(date, is_before_event, area value, control-based prediction) per clear period."""
    chart = run["charts"].get(signal_name(change_type))
    if not chart:
        return []
    return [(d, bool(p), t, c) for d, p, t, c in
            zip(chart["dates"], chart["pre"], chart["treated"], chart["counterfactual"]) if t is not None]


# ----------------------------------------------------------------------------
# the three baselines. Each returns the size of the DROP (positive = the index
# fell), or None when the series cannot support it.
# ----------------------------------------------------------------------------
def score_naive(s, avg: str = "mean") -> float | None:
    """Average after the event minus average before it."""
    pre = [v for _, p, v, _ in s if p]
    post = [v for _, p, v, _ in s if not p]
    if not pre or not post:
        return None
    return AVERAGES[avg](pre) - AVERAGES[avg](post)


def seasonal_anomalies(s, avg: str = "mean") -> list[tuple[str, float]]:
    """Each post-event value minus the pre-event average for the same calendar month."""
    months = collections.defaultdict(list)
    for d, p, v, _ in s:
        if p:
            months[d[5:7]].append(v)
    base = {m: AVERAGES[avg](vs) for m, vs in months.items()}
    return [(d, v - base[d[5:7]]) for d, p, v, _ in s if not p and d[5:7] in base]


def score_seasonal(s, avg: str = "mean") -> float | None:
    a = seasonal_anomalies(s, avg)
    return -AVERAGES[avg]([v for _, v in a]) if a else None


def score_synth_gap(s, avg: str = "mean") -> float | None:
    """Control-based prediction minus what happened, averaged after the event.
    This is the app's counterfactual with no interval and no verdict rules."""
    gaps = [c - v for _, p, v, c in s if not p and c is not None]
    return AVERAGES[avg](gaps) if gaps else None


BASELINES = {"naive": score_naive, "seasonal": score_seasonal, "synth_gap": score_synth_gap}
LABELS = {
    "full": "Full app verdict",
    "naive": "Plain before/after drop",
    "seasonal": "Same-calendar-month drop",
    "synth_gap": "Control-area gap, no interval or rules",
}


def add_scores(rows: list[dict]) -> list[dict]:
    for r in rows:
        s = series(r["run"], r["type"])
        r["scores"] = {(m, a): f(s, a) for m, f in BASELINES.items() for a in AVERAGES}
    return rows


def is_event(r: dict) -> bool:
    return r["expected"] == "REAL"


def fires(r: dict, method: str, avg: str = "mean", thr: float = THRESHOLD) -> bool:
    """True when the method says 'change'. A missing series never fires."""
    if method == "full":
        return r["status"] == "REAL"
    v = r["scores"][(method, avg)]
    return v is not None and v > thr


# ----------------------------------------------------------------------------
# statistics
# ----------------------------------------------------------------------------
def wilson(k: int, n: int, z: float = 1.959964) -> tuple[float, float]:
    """95% Wilson interval for a proportion k/n."""
    if n == 0:
        return (0.0, 1.0)
    p = k / n
    den = 1 + z * z / n
    mid = (p + z * z / (2 * n)) / den
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / den
    return (max(0.0, mid - half), min(1.0, mid + half))


def mcnemar_exact(b: int, c: int) -> float:
    """Two-sided exact McNemar p: of b + c disagreements, how surprising is this split
    if each one were a fair coin?"""
    n = b + c
    if n == 0:
        return 1.0
    return min(1.0, 2 * sum(math.comb(n, i) for i in range(min(b, c) + 1)) / 2 ** n)


def _score(r: dict, method: str, avg: str) -> float:
    v = r["scores"][(method, avg)]
    return -math.inf if v is None else v


def auc(rows, method: str, avg: str = "mean") -> float:
    """Chance that a random event has a larger drop than a random no-change box."""
    e = [_score(r, method, avg) for r in rows if is_event(r)]
    n = [_score(r, method, avg) for r in rows if not is_event(r)]
    return sum((a > b) + 0.5 * (a == b) for a in e for b in n) / (len(e) * len(n))


def threshold_at_fa(rows, method: str, n_false: int, avg: str = "mean") -> float:
    """Threshold that lets exactly n_false no-change boxes through (ignoring ties)."""
    nulls = sorted((_score(r, method, avg) for r in rows if not is_event(r)), reverse=True)
    return nulls[n_false]


def split_half(rows, method: str, avg: str = "mean", splits: int = 2000, seed: int = 0) -> dict:
    """Pick the threshold on a random half of the no-change boxes (the largest drop
    among them), then count false alarms on the other half."""
    rng = random.Random(seed)
    events = [_score(r, method, avg) for r in rows if is_event(r)]
    nulls = [_score(r, method, avg) for r in rows if not is_event(r)]
    detect, false = [], []
    for _ in range(splits):
        ids = list(range(len(nulls)))
        rng.shuffle(ids)
        a, b = ids[:len(ids) // 2], ids[len(ids) // 2:]
        thr = max(nulls[i] for i in a)
        detect.append(sum(x > thr for x in events) / len(events))
        false.append(sum(nulls[i] > thr for i in b) / len(b))
    detect.sort()
    return {"median_detection": st.median(detect), "detection_p5": detect[splits // 20],
            "detection_p95": detect[splits * 19 // 20], "mean_heldout_false_alarm": st.mean(false)}


def count(k: int, n: int) -> dict:
    lo, hi = wilson(k, n)
    return {"k": k, "n": n, "rate": k / n if n else None, "ci95": [lo, hi]}


def evaluate(rows, method: str, avg: str = "mean", thr: float = THRESHOLD) -> dict:
    ev = [r for r in rows if is_event(r)]
    nu = [r for r in rows if not is_event(r)]
    return {
        "method": method, "average": None if method == "full" else avg,
        "detected": count(sum(fires(r, method, avg, thr) for r in ev), len(ev)),
        "false_alarms": count(sum(fires(r, method, avg, thr) for r in nu), len(nu)),
        "no_verdict_events": sum(r["status"] == "CANT_TELL" for r in ev) if method == "full" else 0,
        "no_verdict_nulls": sum(r["status"] == "CANT_TELL" for r in nu) if method == "full" else 0,
    }


def paired(rows, method: str, avg: str, thr: float) -> dict:
    """Events only: which method caught the ones the other did not."""
    ev = [r for r in rows if is_event(r)]
    b = sum(fires(r, "full") and not fires(r, method, avg, thr) for r in ev)
    c = sum(not fires(r, "full") and fires(r, method, avg, thr) for r in ev)
    return {"threshold": thr, "full_only": b, "baseline_only": c, "p": mcnemar_exact(b, c)}


# ----------------------------------------------------------------------------
# where the full method loses events (exploratory)
# ----------------------------------------------------------------------------
STOP_RULES = [
    ("few_controls", "Fewer than 20 usable control areas", "usable control cells"),
    ("few_pre", "Fewer than 20 clear periods before the event", "clear observation periods before"),
    ("poor_fit", "Controls did not track the area before the event", "does not track the area"),
    ("wide_drop", "Interval too wide, estimated drop at least 0.05", None),
    ("wide_small", "Interval too wide, estimated drop under 0.05", None),
    ("placebo", "Untouched control cells moved as much too often", "too often"),
    ("fake_date", "A fake earlier date also showed a change", "fake date before"),
    ("ruled_out", "Interval ruled out a meaningful change (verdict: no change)", "is ruled out by the interval"),
    ("opposite", "Moved the opposite way (verdict: not what was claimed)", "opposite direction"),
]


def stop_rule(r: dict) -> str:
    """Which check stopped a REAL verdict. Where several data checks fail at once,
    the first one verdict.decide tests is counted, so every item lands in one row."""
    first = r["reasons"][0]
    if "interval is too wide" in first:
        sig = r["run"]["signals"][r["lead"]]
        drop = -sig["expected_sign"] * -sig["point"]
        return "wide_drop" if drop >= MIN_EFFECT[r["lead"]] else "wide_small"
    for key, _, needle in STOP_RULES:
        if needle and needle in first:
            return key
    raise ValueError(f"unrecognised reason for {r['id']}: {first}")


def radar_alone(r: dict) -> bool:
    """Radar passed every test by itself. The app shows this; the verdict does not use it."""
    return r["run"]["evidence"]["radar"] == "supportive"


def loss_table(rows) -> list[dict]:
    lost = [r for r in rows if is_event(r) and r["status"] != "REAL"]
    nulls = [r for r in rows if not is_event(r) and r["status"] == "CANT_TELL"]
    out = []
    for key, label, _ in STOP_RULES:
        mine = [r for r in lost if stop_rule(r) == key]
        out.append({"rule": key, "label": label, "events_lost": len(mine),
                    "seasonal_mean_catches": sum(fires(r, "seasonal") for r in mine),
                    "radar_alone_passed": sum(radar_alone(r) for r in mine),
                    "nulls_cant_tell": sum(stop_rule(r) == key for r in nulls)})
    return out


def onset_months(r: dict) -> float | None:
    """Months from the given date to the first of two clear periods in a row that sit
    more than the threshold below the same month before the event."""
    a = seasonal_anomalies(series(r["run"], r["type"]))
    start = dt.date.fromisoformat(r["event_date"])
    for (d, v), (_, w) in zip(a, a[1:]):
        if v < -THRESHOLD and w < -THRESHOLD:
            return (dt.date.fromisoformat(d[:10]) - start).days / 30.44
    return None


def _onset_group(r: dict) -> str | None:
    if r["source"] != "hansen":
        return None
    m = onset_months(r)
    if m is None:
        return "no sustained drop seen"
    return "months 0 to 6" if m < 6 else "months 6 to 12" if m < 12 else "after month 12"


def _post_group(r: dict) -> str:
    n = r["n_post"]
    return "under 10" if n < 10 else "10 to 19" if n < 20 else "20 to 29" if n < 30 else "30 or more"


CUTS = [
    ("signal", "Signal the verdict was read from", lambda r: r["lead"],
     ["NDVI", "NBR", "VH"]),
    ("date", "Date precision (also dataset, change type and window length)",
     lambda r: "year only (Hansen clearing, 18 months)" if r["date_precision"] == "year"
     else "exact day (MTBS burn, 6 months)",
     ["year only (Hansen clearing, 18 months)", "exact day (MTBS burn, 6 months)"]),
    ("post", "Clear 10-day periods after the event", _post_group,
     ["under 10", "10 to 19", "20 to 29", "30 or more"]),
    ("onset", "Hansen only: when the drop first shows, counted from 1 January", _onset_group,
     ["months 0 to 6", "months 6 to 12", "after month 12", "no sustained drop seen"]),
    ("climate", "Climate", lambda r: r["climate"], ["tropical", "temperate", "boreal", "dry"]),
]


def cut_table(rows) -> list[dict]:
    ev = [r for r in rows if is_event(r)]
    out = []
    for key, label, f, order in CUTS:
        groups = []
        for g in order:
            mine = [r for r in ev if f(r) == g]
            groups.append({"group": g, "events": len(mine),
                           "full": sum(fires(r, "full") for r in mine),
                           "seasonal_mean": sum(fires(r, "seasonal") for r in mine)})
        out.append({"cut": key, "label": label, "groups": groups})
    return out


def interval_summary(rows) -> list[dict]:
    """Median width of the saved 90% interval, NDVI-led events only (one unit)."""
    ev = [r for r in rows if is_event(r) and r["lead"] == "NDVI"]
    groups = [("detected", [r for r in ev if r["status"] == "REAL"]),
              ("stopped as too wide", [r for r in ev if r["status"] != "REAL" and
                                       stop_rule(r).startswith("wide")])]
    return [{"group": name, "events": len(g),
             "median_width": st.median(r["hi"] - r["lo"] for r in g),
             "median_estimated_drop": st.median(-r["point"] for r in g)} for name, g in groups]


# ----------------------------------------------------------------------------
# everything together
# ----------------------------------------------------------------------------
def analyse(run_dir: str = RUN_DIR, splits: int = 2000) -> dict:
    rows = add_scores(load_runs(run_dir))
    out: dict = {
        "source": "showcase/blind_v3 (observed, committed runs)",
        "threshold": THRESHOLD,
        "n_events": sum(is_event(r) for r in rows),
        "n_nulls": sum(not is_event(r) for r in rows),
        "no_optical_series": sorted(r["id"] for r in rows if not series(r["run"], r["type"])),
        "table": [evaluate(rows, "full")] + [evaluate(rows, m, a) for m in BASELINES for a in AVERAGES],
    }
    one_fa = sum(fires(r, "full") for r in rows if not is_event(r))
    out["ranking"] = []
    for m in BASELINES:
        for a in AVERAGES:
            thr = threshold_at_fa(rows, m, one_fa, a)
            out["ranking"].append({
                "method": m, "average": a, "auc": auc(rows, m, a),
                "at_matched_false_alarms": {"false_alarms": one_fa, **paired(rows, m, a, thr),
                                            "detected": sum(fires(r, m, a, thr) for r in rows if is_event(r))},
                "at_fixed_threshold": paired(rows, m, a, THRESHOLD),
                "split_half": split_half(rows, m, a, splits),
            })
    answered = [r for r in rows if r["status"] != "CANT_TELL"]
    out["where_full_answered"] = [evaluate(answered, "full")] + [
        evaluate(answered, "seasonal", a) for a in AVERAGES]
    abstained = [r for r in rows if r["status"] == "CANT_TELL"]
    out["where_full_abstained"] = [evaluate(abstained, "seasonal", a) for a in AVERAGES]
    out["loss"] = loss_table(rows)
    out["cuts"] = cut_table(rows)
    out["interval"] = interval_summary(rows)
    hl = [r for r in rows if is_event(r) and r["source"] == "hansen" and r["status"] != "REAL"]
    out["late_onset"] = {"hansen_lost": len(hl),
                         "lost": sum(_onset_group(r) in ("months 6 to 12", "after month 12") for r in hl)}
    out["radar_alone"] = {
        "events_lost_but_radar_passed": sum(radar_alone(r) for r in rows if is_event(r) and r["status"] != "REAL"),
        "nulls_radar_passed": sum(radar_alone(r) for r in rows if not is_event(r)),
    }
    lost = [r for r in rows if is_event(r) and r["status"] != "REAL"]
    out["lost_events"] = {
        "n": len(lost),
        "cant_tell": sum(r["status"] == "CANT_TELL" for r in lost),
        "not_real": sum(r["status"] == "NOT_REAL" for r in lost),
        "estimate_already_over_threshold": sum(
            r["point"] is not None and -r["point"] >= MIN_EFFECT[r["lead"]] for r in lost if r["lead"] != "VH"),
    }
    return out


# ----------------------------------------------------------------------------
# the report
# ----------------------------------------------------------------------------
def _pct(c: dict) -> str:
    lo, hi = c["ci95"]
    return f"{c['k']}/{c['n']} ({100 * c['rate']:.0f}%, {100 * lo:.0f} to {100 * hi:.0f})"


def _fa(c: dict) -> str:
    lo, hi = c["ci95"]
    return f"{c['k']}/{c['n']} ({100 * c['rate']:.1f}%, {100 * lo:.1f} to {100 * hi:.1f})"


def _name(t: dict) -> str:
    return LABELS[t["method"]] + (f", {t['average']}s" if t["average"] else "")


def _find(seq, **kw):
    return next(x for x in seq if all(x[k] == v for k, v in kw.items()))


def render(d: dict) -> str:
    full = d["table"][0]
    sm = _find(d["table"], method="seasonal", average="mean")
    smd = _find(d["table"], method="seasonal", average="median")
    gap = _find(d["table"], method="synth_gap", average="mean")
    r_sm = _find(d["ranking"], method="seasonal", average="mean")
    L = []
    w = L.append
    w("# Does the full method beat a simple comparison on the blind sample?")
    w("")
    w("No. On this sample a same-month before/after threshold finds more of the real events "
      "than the full method, with a similar number of false alarms. This page says exactly what "
      "was compared and what that does not show. It is generated by "
      "`python -m scripts.blind_baselines` from the committed runs; the numbers are also in "
      "`showcase/blind_v3/baselines.json`.")
    w("")
    w("## What is being compared")
    w("")
    w(f"The blind sample has {d['n_events']} areas where a public dataset records forest loss or "
      f"fire (events) and {d['n_nulls']} areas where it records nothing (no-change boxes). Every "
      "method sees the same saved optical series for each area: a vegetation index, one value per "
      "clear 10-day period (NDVI for clearing, NBR for burns).")
    w("")
    w(f"Each simple method computes one number, the size of the drop, and says \"change\" if it is "
      f"above {d['threshold']}. That is the app's own smallest meaningful change "
      "(`MIN_EFFECT` in `src/app/verdict.py`), so it was not chosen to suit these results.")
    w("")
    w("- **Plain before/after**: average after the event date minus average before it.")
    w("- **Same calendar month**: subtract from each later value the average of the same month in "
      "the years before, then average those differences. This removes the yearly cycle: a tree "
      "that loses leaves every winter is compared with earlier winters.")
    w("- **Control-area gap**: the app's control-based prediction minus what happened, averaged. "
      "It uses the matched control areas but no interval and no verdict rules.")
    w("- **Full app verdict**: the same prediction, then a 90% interval (a range for the size of the "
      "change that allows for noise), placebo tests (the same procedure run on untouched cells, and "
      "on fake earlier dates, to see how often it finds a change that is not there) and fixed rules. "
      "It may answer \"can't tell\".")
    w("")
    w("Why it matters: the control areas and the rules are the clever part. If a much simpler "
      "method does as well, the clever part has not yet shown what it adds.")
    w("")
    w("## The result")
    w("")
    w("Both versions of each simple method are shown: one averaging with means, one with medians "
      "(for the same-month method, the median is used both for each month's baseline and for the "
      "final average). Brackets are 95% Wilson intervals, which describe how much a proportion "
      "could move with a different random sample of this size.")
    w("")
    w("| Method | Events detected | False alarms | No verdict |")
    w("|---|---|---|---|")
    for t in d["table"]:
        nv = f"{t['no_verdict_events']} events, {t['no_verdict_nulls']} boxes" if t["method"] == "full" else "never abstains"
        w(f"| {_name(t)} | {_pct(t['detected'])} | {_fa(t['false_alarms'])} | {nv} |")
    w("")
    w(f"{len(d['no_optical_series'])} items have no optical series ({', '.join(d['no_optical_series'])}). "
      "A simple method counts them as not detected, or as no false alarm, which slightly helps its "
      "false-alarm count.")
    w("")
    w("## Is it just the threshold?")
    w("")
    w("Three checks. All three reuse this sample, so they are checks on the comparison, not new evidence.")
    w("")
    one = r_sm["at_matched_false_alarms"]
    w(f"1. **Same number of false alarms.** Raise each simple method's threshold until it has "
      f"exactly {one['false_alarms']} false alarm, like the full method. The threshold is then "
      "picked using these boxes.")
    w("2. **Threshold picked on half the boxes.** Choose it on a random half of the no-change boxes "
      "(the largest drop among them), count false alarms on the other half, repeat 2,000 times.")
    w("3. **Ranking, no threshold.** AUC is the chance that a random event has a larger drop than a "
      "random no-change box. 1 is perfect, 0.5 is guessing.")
    w("")
    w(f"| Method | Detected at {one['false_alarms']} false alarm | Split-half median detection | "
      "Split-half mean false alarms | AUC |")
    w("|---|---|---|---|---|")
    for r in d["ranking"]:
        m, s = r["at_matched_false_alarms"], r["split_half"]
        w(f"| {_name(r)} | {m['detected']}/{d['n_events']} (drop above {m['threshold']:.3f}) | "
          f"{100 * s['median_detection']:.1f}% | {100 * s['mean_heldout_false_alarm']:.1f}% | {r['auc']:.3f} |")
    w("")
    fx = r_sm["at_fixed_threshold"]
    w(f"**Paired test.** Both methods saw the same events, so compare them event by event. At the "
      f"fixed {d['threshold']} threshold the same-month method (means) catches {fx['baseline_only']} "
      f"events the full method does not, and the full method catches {fx['full_only']} the other "
      f"does not. If the two were equally good, each disagreement would be a coin toss; the chance "
      f"of a split this lopsided is {fx['p']:.1g} (exact McNemar test). At matched false alarms the "
      f"split is {one['baseline_only']} to {one['full_only']} (p = {one['p']:.1g}).")
    w("")
    w("## What the full method buys: it can decline to answer")
    w("")
    ans, ab = d["where_full_answered"], d["where_full_abstained"]
    w("A detection count punishes every \"can't tell\". So here is the comparison split by whether "
      "the full method gave an answer.")
    w("")
    w("| Items | Method | Events detected | False alarms |")
    w("|---|---|---|---|")
    for t in ans:
        w(f"| Full method answered | {_name(t)} | {t['detected']['k']}/{t['detected']['n']} | "
          f"{t['false_alarms']['k']}/{t['false_alarms']['n']} |")
    for t in ab:
        w(f"| Full method said can't tell | {_name(t)} | {t['detected']['k']}/{t['detected']['n']} | "
          f"{t['false_alarms']['k']}/{t['false_alarms']['n']} |")
    w("")
    w("When the full method does answer, it is rarely wrong. But on the items it declined, the "
      "simple method was mostly right too. So here, declining gave up many correct answers to "
      "avoid very few wrong ones.")
    w("")
    w("## Where the events are lost (exploratory)")
    w("")
    lost = d["lost_events"]
    w("This section was done after seeing the result above, on the same runs. Treat it as a list of "
      "things to investigate, not as findings. No rule or threshold has been changed.")
    w("")
    w(f"The full method did not say REAL for {lost['n']} events ({lost['cant_tell']} can't tell, "
      f"{lost['not_real']} not real). In {lost['estimate_already_over_threshold']} of them its own "
      f"optical estimate was already a drop of at least {d['threshold']}.")
    w("")
    w("| Check that stopped it | Events lost | Of those, same-month (means) catches | "
      "Of those, radar alone passed | No-change boxes it left as can't tell |")
    w("|---|---|---|---|---|")
    for x in d["loss"]:
        w(f"| {x['label']} | {x['events_lost']} | {x['seasonal_mean_catches']} | {x['radar_alone_passed']} | {x['nulls_cant_tell']} |")
    tot = [sum(x[k] for x in d["loss"]) for k in
           ("events_lost", "seasonal_mean_catches", "radar_alone_passed", "nulls_cant_tell")]
    w(f"| **Total** | {tot[0]} | {tot[1]} | {tot[2]} | {tot[3]} |")
    w("")
    w("Where more than one data check failed, the item is counted under the first one the code tests.")
    w("")
    det, wide = d["interval"]
    w(f"**Interval width.** For NDVI events, the median 90% interval was {det['median_width']:.3f} "
      f"wide where the method detected the change and {wide['median_width']:.3f} where it stopped "
      f"as too wide (median estimated drops {det['median_estimated_drop']:.3f} and "
      f"{wide['median_estimated_drop']:.3f}). So the stopped events had both wider intervals and "
      "smaller drops.")
    w("")
    ra = d["radar_alone"]
    w(f"**Optical and radar.** The app grades radar separately and shows whether the two agree, but "
      "the verdict is read from the optical series when it has enough clear periods, and radar "
      "cannot turn a \"can't tell\" into REAL (`combine` in `verdict.py`). Radar passed every test "
      f"on its own for {ra['events_lost_but_radar_passed']} of the lost events and for "
      f"{ra['nulls_radar_passed']} of the {d['n_nulls']} no-change boxes. That is a lead to test on "
      "new data. It is not a result, because the idea came from looking at these items.")
    w("")
    w("**Cuts.** Events detected by the full method and by the same-month method (means).")
    w("")
    w("| Cut | Group | Events | Full method | Same month |")
    w("|---|---|---|---|---|")
    for c in d["cuts"]:
        for g in c["groups"]:
            w(f"| {c['label']} | {g['group']} | {g['events']} | {g['full']} | {g['seasonal_mean']} |")
    w("")
    w("- Date precision cannot be separated from anything else: every year-only date is a Hansen "
      "clearing with an 18-month window, every exact date is a US burn with a 6-month window.")
    w("- A year-only date is entered as 1 January, so a clearing in late summer leaves months of "
      "untouched forest inside the \"after\" window. The full method does much worse on the events "
      f"whose drop shows after month 6, but these are only {d['late_onset']['lost']} of the "
      f"{d['late_onset']['hansen_lost']} lost Hansen events. The timing is read from the same series "
      "(two clear periods in a row below the threshold), so it is a hint, not a measured date.")
    w("- More clear periods after the event did not go with better detection. The cause is not "
      "established here; a test on made-up series with a planted step would show whether the "
      "interval itself widens as the window grows.")
    w("")
    w("## What this does not show")
    w("")
    w("- **Not that the control areas are useless.** Their job is to tell a local event apart from "
      "a change across the whole region, such as drought or harvest. The no-change boxes here are "
      "forest that stayed forest, so that job was never tested.")
    w("- **Not that a threshold is a good product.** The events are clearings of at least 20 ha "
      "that fill most of the box, and fires, which are easy to see. The simple methods were not tried on floods, crops, construction or "
      "small changes, and they never say \"can't tell\".")
    w(f"- **Not that the control-area estimate is worse.** Without the rules it detects "
      f"{gap['detected']['k']}/{d['n_events']} with {gap['false_alarms']['k']}/{d['n_nulls']} false "
      f"alarms (means), level with the same-month method. On this sample it adds nothing over it "
      "either.")
    w("- **Not a fresh test.** The same sample was partly run under an earlier version of the method "
      "(`docs/BLIND_VALIDATION_v1.md`), and has now been studied again here. Year-only labels also "
      "limit what any method can be blamed for.")
    w("")
    w("The next step is in `docs/NEXT_EVALUATION.md`: a new sample, with controls where the whole "
      "region changes, and everything fixed before the first run.")
    w("")
    w(f"Headline numbers: full method {full['detected']['k']}/{d['n_events']} detected and "
      f"{full['false_alarms']['k']}/{d['n_nulls']} false alarms; same month {sm['detected']['k']} "
      f"and {sm['false_alarms']['k']} (means), {smd['detected']['k']} and "
      f"{smd['false_alarms']['k']} (medians).")
    w("")
    return "\n".join(L)


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--runs", default=RUN_DIR)
    ap.add_argument("--json", default=None, help="default: <runs>/baselines.json")
    ap.add_argument("--doc", default=DOC_PATH)
    a = ap.parse_args(argv)
    d = analyse(a.runs)
    with open(a.json or os.path.join(a.runs, "baselines.json"), "w", encoding="utf-8", newline="\n") as f:
        json.dump(d, f, indent=1)
        f.write("\n")
    with open(a.doc, "w", encoding="utf-8", newline="\n") as f:
        f.write(render(d))
    for t in d["table"]:
        print(f"{_name(t):55s} detected {t['detected']['k']:3d}/{t['detected']['n']}  "
              f"false alarms {t['false_alarms']['k']:2d}/{t['false_alarms']['n']}")


if __name__ == "__main__":
    main()
