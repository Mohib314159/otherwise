"""Numbers behind docs/NEXT_EVALUATION.md: run time, download size and interval widths.

    python -m scripts.next_eval_costs

Run times are observed (saved in each run record). Download size is MODELLED:
run records do not store bytes transferred, so this counts the raw pixels the
pipeline asks for, before file compression.
"""
from __future__ import annotations

import statistics as st

from scripts.blind_baselines import load_runs, wilson

OUTER_M = 12_000          # control ring radius used by run_verdict
N_PER_GROUP = 150
GROUPS = 3
PARALLEL = 4              # --parallel used for the v3 run
GB = 1e9


def raw_pixel_bytes(run: dict) -> float:
    """Uncompressed bytes of the ring windows for the scenes a run kept.
    Sentinel-2: SCL (20 m, 1 byte), B03, B04, B08 (10 m, 2 bytes), B12 (20 m, 2 bytes).
    Sentinel-1: VV and VH (10 m, 4 bytes). Scenes dropped for cloud are ignored."""
    side = 2 * OUTER_M + run["data_summary"]["cell_m"]
    px10, px20 = (side / 10) ** 2, (side / 20) ** 2
    s2 = run["data_summary"]["s2_observations"] * (px20 * 1 + 3 * px10 * 2 + px20 * 2)
    s1 = run["data_summary"]["s1_observations"] * (2 * px10 * 4)
    return s2 + s1


def costs(rows: list[dict]) -> dict:
    secs = [r["seconds"] for r in rows]
    gb = [raw_pixel_bytes(r["run"]) / GB for r in rows]
    n = N_PER_GROUP * GROUPS
    return {
        "median_s": st.median(secs), "mean_s": st.mean(secs), "max_s": max(secs),
        "old_total_h": sum(secs) / 3600,
        "new_items": n,
        "new_run_h": n * st.mean(secs) / 3600,
        "new_wall_h": n * st.mean(secs) / 3600 / PARALLEL,
        "gb_per_run_median": st.median(gb),
        "new_raw_tb": n * st.mean(gb) / 1000,
    }


def width_table(ns=(100, 150, 250), rates=(0.03, 0.10, 0.50, 0.90)) -> list[tuple]:
    out = []
    for p in rates:
        row = [p]
        for n in ns:
            lo, hi = wilson(round(p * n), n)
            row.append((round(p * n) / n, lo, hi))
        out.append(tuple(row))
    return out


def main() -> None:
    for k, v in costs(load_runs()).items():
        print(f"{k:20s} {v:10.2f}")
    print("95% Wilson intervals (rate: n=100 | n=150 | n=250)")
    for p, *cells in width_table():
        print(f"{p:5.0%}  " + " | ".join(f"{100 * lo:.1f} to {100 * hi:.1f}" for _, lo, hi in cells))


if __name__ == "__main__":
    main()
