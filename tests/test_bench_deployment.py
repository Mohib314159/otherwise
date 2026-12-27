"""The comparison and case building in scripts/bench_deployment.py. No network."""
import copy
import os

import pytest

from scripts import bench_deployment as bench
from src.app.ids import run_id


def test_science_drops_only_when_and_how_fast():
    result = {"created": "x", "timing": {"run_s": 1}, "label": "l", "verdict": {"status": "REAL"},
              "donors": {"cells": [1], "groups": [{"n": 3, "seconds": 2.0}, {"n": 4}]}}
    before = copy.deepcopy(result)
    assert bench.science(result) == {"verdict": {"status": "REAL"},
                                     "donors": {"cells": [1], "groups": [{"n": 3}, {"n": 4}]}}
    assert result == before


def test_equal_structures_have_no_differences():
    a = {"x": [1, {"y": float("nan")}], "z": None}
    b = {"x": [1, {"y": float("nan")}], "z": None}
    assert bench.differences(a, b) == []


@pytest.mark.parametrize("a, b, expected", [
    ({"s": [{"p": 1.0}]}, {"s": [{"p": 1.5}]}, [("s[0].p", 1.0, 1.5)]),
    ({"s": [1, 2]}, {"s": [1]}, [("s[len]", 2, 1)]),
    ({"s": {"p": 1}}, {"s": {}}, [("s.p", 1, "<absent>")]),
])
def test_differences_name_the_path(a, b, expected):
    assert bench.differences(a, b) == expected


@pytest.mark.parametrize("name", sorted(bench.CASES))
def test_a_benchmark_case_is_not_a_committed_run(name):
    req = bench.case_request(name)
    rid = run_id(req["geojson"], req["event_date"], req["change_type"], req["post_months"])
    assert not os.path.exists(os.path.join(bench.ROOT, "showcase", f"{rid}.json"))
