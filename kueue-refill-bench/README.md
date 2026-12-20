# FairSharingRefill benchmark report

[Read the report](https://thc1006.github.io/kueue-refill-bench/).

This directory contains a static report of the 18–19 December 2026 scheduler
benchmark and its exported measurements. The report compares Fair Sharing off,
Fair Sharing only, and Fair Sharing with refill across seven configurations at
the default client limit of 50 QPS. Four configurations were also run at
1,000 QPS, with Fair Sharing only and with refill, to measure cycle duration.

## Files

| File | Contents |
| --- | --- |
| `runs.csv` | 81 run records at 50 QPS: metrics, inclusion flags, exclusion reasons and recorded checks |
| `waits.csv` | 471 per-run, per-class p90 admission waits at 50 QPS |
| `budget.csv` | Seven configurations' refill and stop counts from the 50 QPS level-3 logs |
| `runs-qps1000.csv` | 32 run records at 1,000 QPS, with cycle-duration histogram sums and counts |
| `waits-qps1000.csv` | 144 per-run, per-class p90 admission waits at 1,000 QPS |
| `budget-qps1000.csv` | Four configurations' refill and stop counts from the 1,000 QPS level-3 logs |
| `afs-profile.csv` | Sampled CPU totals from one afs CPU profile per mode |
| `preemption-heavy.yaml` | The additional workload configuration, also shown in the report |
| `raw/` | One folder per run: `summary.yaml`, `cqStates.csv`, `wlStates.csv.gz` and minimalkueue's process statistics |
| `template.html` | Page structure, explanatory text and named build placeholders |
| `styles.css` | Responsive layout, chart markers, focus styles and print rules |
| `build.py` | Validates the exports and generates the static HTML |
| `index.html` | Generated page served by GitHub Pages |

The CSV and YAML files are the original exports. The page uses the 55 runs at
50 QPS and the 24 runs at 1,000 QPS with `use=yes` for timing comparisons and
retains the excluded records in the downloads.
Each run's `summary.yaml`, `minimalkueue.stats.yaml`, `cqStates.csv` (one row per ClusterQueue) and `wlStates.csv.gz` (one row per Workload) are in [`raw/`](raw/).
The original commands, complete logs and metrics scrape archives are not included.
The recorded setup describes the experiment; these files alone cannot rerun it.

## Rebuild the page

From the repository root, with Python 3.9 or later:

```sh
python3 kueue-refill-bench/build.py
python3 kueue-refill-bench/build.py --check
```

The script uses the Python standard library. Edit `template.html` for prose and
structure, then rebuild; edit `styles.css` for appearance. Commit the generated
`index.html` with its source changes. `--check` validates the data and exits with
an error if the committed HTML differs from a fresh build. It does not write files.

The build checks CSV schemas, unique record keys, run-to-wait relationships,
inclusion flags, finite numbers and refill-count bounds. Unknown configurations,
missing modes and chart values outside the fixed axes fail the build so they can
be reviewed before publication. Setup and method text still need editorial review
when adding a different experiment.

To preview the page locally, run this command from the repository root and open
<http://localhost:8000/kueue-refill-bench/>:

```sh
python3 -m http.server 8000 --bind 127.0.0.1
```

## Reading the calculations

- A change is `100 × (mean(refill) / mean(FS only) − 1)`. Decimal arithmetic rounds
  it to one decimal with `ROUND_HALF_UP`. A displayed `+0.0%` can be a small increase.
- Wait comparisons use means of per-run p90s, not one percentile pooled across runs.
- ClusterQueue usage changes are relative percentages, not percentage points.
- “Separate” requires at least two runs in both groups and disjoint observed ranges.
  Touching ranges count as overlap. This is a descriptive check, not a significance test.
- `budget.csv` counts cycles from logs; `runs.csv` uses the last metric scrape.
  The runner takes no scrape when a run ends, so the last scrape misses the final
  cycles: 0 to 13 in the 50 QPS level-3 runs and 0 to 85 in the 1,000 QPS ones.
- `cycles_budget_spent` is presented as cycles with eight successful refill insertions,
  following the original report's definition. The scheduler also charges the budget
  for unsuccessful nominations; `stop_successor_not_nominated` counts those, and it is
  0 in every log run here, so the count covers every cycle that spent the budget.
- A run's mean cycle duration is `cycle_duration_sum_s / cycle_duration_count`, from
  the last scrape of `kueue_admission_attempt_duration_seconds`. Changes compare the
  means of those per-run values.

The page contains its text, tables and SVG charts without JavaScript or external
assets. Charts use shape and color for modes; tables provide the numeric alternative.
Wide data regions scroll independently on small screens.
