# Raw files of the refill benchmark runs

One folder per run. Each folder is named after the `run` column of [runs.csv](../runs.csv) (50 QPS runs) or [runs-qps1000.csv](../runs-qps1000.csv) (1,000 QPS runs). Those rows give the configuration, mode, round and log level of the run, and say why a run was left out of the comparisons.

Each folder has:

- `summary.yaml`, `cqStates.csv` and `wlStates.csv.gz` (gzipped `wlStates.csv`), written by the scheduler performance runner.
- `minimalkueue.stats.yaml`, the CPU time, wall time and peak memory of the minimalkueue process.

[The report](../index.html) is built from these runs.
