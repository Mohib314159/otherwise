# Plan for a fair retest

Not yet run. The point is to decide everything before seeing any new result, because the
247 items of seed 20260918 have now been looked at closely (`docs/BASELINES.md`).

## The question

Do the control areas and verdict rules do better than a same-month before/after threshold
when the whole region changes, not just the drawn area?

## The sample

| Group | n | What it is | Right answer |
|---|---|---|---|
| Events | 150 | Forest loss and burns, drawn as before; at least 50 with an exact date (burns, or dated deforestation alerts) | change |
| Stable controls | 150 | Forest with no recorded loss, as before | no change |
| Regional-change controls | 150 | Half cropland in a harvest month, half unlost forest in a region and year of severe drought | no change |

- New seed: **20270111**. No box may overlap one of the old 247.
- The regional group needs a mechanical rule written into the sampler before drawing, for
  example: cropland from ESA WorldCover with the harvest month from a published crop
  calendar, and drought from the SPEI Global Drought Monitor (12-month index below -1.5).
  No hand-picking. `scripts/blind_sample.py` cannot draw this group yet.
- A drought can hurt one box more than its neighbours. That would be a real local
  difference, but it is still counted as a false alarm, and reported as such.

## Fixed before the first run

1. The code commit for the sampler, the pipeline and `verdict.py`.
2. The simple rule: same calendar month, means, drop above 0.05. Medians reported beside it.
3. At most one changed verdict rule, chosen using only the old 247, committed before the
   draw, and reported beside the current rules. The current rules stay the main result.
4. Main comparisons: false alarms on the regional-change controls (full method against the
   simple rule, exact McNemar test), then events detected.
5. Can't tell is reported as its own column and never counted as correct.
6. No item is dropped or re-run by choice. Errors are listed.
7. If the full method does not beat the simple rule on regional controls, say that.

## What the sample size buys

95% Wilson interval for a rate observed in one group:

| Observed rate | n = 100 | n = 150 | n = 250 |
|---|---|---|---|
| 3% | 1.0 to 8.5 | 1.0 to 6.7 | 1.6 to 6.2 |
| 10% | 5.5 to 17.4 | 6.2 to 15.8 | 6.9 to 14.3 |
| 50% | 40.4 to 59.6 | 42.1 to 57.9 | 43.8 to 56.2 |
| 90% | 82.6 to 94.5 | 84.2 to 93.8 | 85.7 to 93.1 |

With 150 per group, the intervals for a 3% and a 12% false-alarm rate (1.0 to 6.7, and
7.7 to 18.2) do not overlap. Much smaller differences could not be told apart.

## Cost

From the saved run records of the v3 run (`python -m scripts.next_eval_costs`):

- **Time (observed).** One item took 417 s at the median and 476 s on average (longest
  1,663 s). 450 items is about 60 hours of run time, or about 15 hours with 4 in parallel
  if they do not slow each other down. The commit history of the v3 run shows about 23
  items an hour in its last stretch, which would make it about 20 hours.
- **Download (modelled, rough).** Bytes were not recorded. The raw pixels asked for come to
  about 9.3 GB per item (median), about 4.7 TB for 450 items, before file compression,
  which makes the real transfer smaller by an unknown factor. Count the bytes on three
  pilot items before starting.
- The regional group may take a different time per item. The pilot should include one.
