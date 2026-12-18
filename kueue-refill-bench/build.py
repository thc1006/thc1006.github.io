#!/usr/bin/env python3
"""Build the static report from its exports; --check never writes files.

Percent changes compare arithmetic means of exported values. Wait comparisons
therefore compare means of per-run p90s, not a pooled percentile. A run's mean
cycle duration is its histogram sum divided by its count. Decimal arithmetic
and ROUND_HALF_UP give one decimal place without binary-float ties.
"""

import argparse
import csv
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, getcontext
from html import escape
from pathlib import Path
import re
import sys

getcontext().prec = 40
ROOT = Path(__file__).resolve().parent
CONFIGS = (
    'preemption-heavy (ours)', 'baseline', 'afs', 'tas', 'tas-dra',
    'tas-dra-attributes', 'large-scale',
)
QPS_CONFIGS = CONFIGS[:4]
MODES = ('FS off', 'FS only', 'FS + refill')
FS_MODES = MODES[1:]
RUN_HEADER = 'run,config,round,mode,log_level,cpu_profile,use,excluded_because,exit_code,flags_match,all_admitted,client_waits_over_50ms,refill_gate_metric,dropped_events,cpu_s,wall_s,max_rss_mb,cycles,preempted,cq_usage_pct'
QPS_RUN_HEADER = 'run,config,round,mode,log_level,use,excluded_because,exit_code,flags_match,all_admitted,client_qps,client_burst,client_waits_over_50ms,dropped_events,cycles,cycle_duration_count,cycle_duration_sum_s,cpu_s,wall_s,max_rss_mb,preempted,cq_usage_pct'
WAIT_HEADER = 'run,config,mode,class,use,wait_p90_s'
BUDGET_HEADER = 'config,cycles,cycles_with_refill,cycles_budget_spent,refills,stop_budget_exhausted,stop_no_free_capacity,stop_queue_empty,stop_successor_not_nominated,fs_only_cycles,fs_only_refills'
PROFILE_HEADER = 'run,mode,sampled_cpu_s,refill_pass_s,mid_cycle_pop_s,heap_rebuild_in_mid_cycle_pop_s,heap_rebuild_total_s'
METRICS = (
    ('Scheduling cycles', 'cycles'), ('minimalkueue CPU, s', 'cpu_s'),
    ('Wall time, s', 'wall_s'), ('Max RSS, MB', 'max_rss_mb'),
    ('Preempted workloads', 'preempted'), ('ClusterQueue usage, %', 'cq_usage_pct'),
)
QPS_METRICS = (
    ('Scheduling cycles', 'cycles'), ('Mean cycle duration, ms', 'cycle_mean_ms'),
    ('Time in cycles, s', 'cycle_duration_sum_s'), *METRICS[1:],
)
RANGE_WORDS = {'Separate': 'separate ranges', 'Overlap': 'overlapping ranges', 'Too few': 'too few runs to compare ranges'}
POP_CODE = 'https://github.com/kubernetes-sigs/kueue/blob/8549fc3aa422af8dda7554c62aa3b41a0f43dbcc/pkg/cache/queue/cluster_queue.go#L720-L746'


def require(condition, message):
    if not condition:
        raise ValueError(message)


def number(value, label, integer=False):
    try:
        result = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError(f'{label}: invalid number {value!r}') from exc
    require(result.is_finite() and result >= 0, f'{label}: expected a finite nonnegative number')
    require(not integer or result == result.to_integral_value(), f'{label}: expected an integer')
    return result


def read_csv(name, header, configs=CONFIGS):
    with (ROOT / name).open(encoding='utf-8', newline='') as handle:
        reader = csv.DictReader(handle)
        require(reader.fieldnames == header.split(','), f'{name}: unexpected header')
        rows = list(reader)
    require(rows, f'{name}: empty export')
    for line, row in enumerate(rows, 2):
        require(None not in row and None not in row.values(), f'{name}:{line}: wrong field count')
        require(configs is None or row['config'] in configs, f'{name}:{line}: unknown config')
    return rows


def check_runs(runs, configs, modes):
    by_id = {}
    for row in runs:
        label = row['run']
        require(label and label not in by_id, f'duplicate or empty run ID: {label!r}')
        by_id[label] = row
        require(row['round'] and row['mode'] in modes, f'{label}: invalid round or mode')
        for key in ('cpu_profile', 'use', 'flags_match', 'all_admitted'):
            if key in row:
                require(row[key] in ('yes', 'no'), f'{label}: invalid {key}')
        for key in ('log_level', 'exit_code', 'refill_gate_metric', 'dropped_events', 'max_rss_mb', 'cycles', 'preempted', 'cycle_duration_count'):
            if key in row:
                number(row[key], f'{label}.{key}', integer=True)
        for key in ('cpu_s', 'wall_s', 'cq_usage_pct', 'cycle_duration_sum_s'):
            if key in row:
                number(row[key], f'{label}.{key}')
        require(row['log_level'] in ('2', '3'), f'{label}: unexpected log level')
        require(row.get('refill_gate_metric', '0') in ('0', '1'), f'{label}: invalid gate metric')
        if row['client_waits_over_50ms']:
            number(row['client_waits_over_50ms'], label + '.client_waits_over_50ms', integer=True)
        require(bool(row['client_waits_over_50ms']) == (row['log_level'] == '3'), f'{label}: inconsistent client-wait availability')
        reasons = []
        if row['log_level'] == '3':
            reasons.append('level-3 count run')
        if row.get('cpu_profile') == 'yes':
            reasons.append('CPU-profiled round')
        if int(row['dropped_events']):
            reasons.append(f"runner dropped {row['dropped_events']} events")
        require(len(reasons) <= 1, f'{label}: overlapping exclusions need an explicit policy')
        require(row['excluded_because'] == (reasons[0] if reasons else ''), f'{label}: inconsistent exclusion reason')
        require((row['use'] == 'yes') == (not reasons), f'{label}: inconsistent inclusion flag')
        if row['use'] == 'yes':
            require(row['exit_code'] == '0' and row['flags_match'] == row['all_admitted'] == 'yes', f'{label}: unsuccessful included run')
    for config in configs:
        group = [r for r in runs if r['config'] == config]
        require(group, f'{config}: missing runs')
        for mode in modes:
            require(any(r['mode'] == mode and r['use'] == 'yes' for r in group), f'{config}: missing included mode {mode}')
        for mode in FS_MODES:
            require(sum(r['mode'] == mode and r['log_level'] == '3' for r in group) == 1, f'{config}: expected one log run for {mode}')
    return by_id


def check_waits(waits, runs, by_id, configs):
    seen = set()
    classes_by_run = {run: set() for run in by_id}
    for row in waits:
        key = (row['run'], row['class'])
        require(row['run'] in by_id and row['class'] and key not in seen, f'invalid or duplicate wait record: {key}')
        seen.add(key)
        require(all(row[k] == by_id[row['run']][k] for k in ('config', 'mode', 'use')), f'{key}: wait/run mismatch')
        number(row['wait_p90_s'], str(key), integer=True)
        classes_by_run[row['run']].add(row['class'])
    for config in configs:
        group = [r for r in runs if r['config'] == config]
        expected = classes_by_run[group[0]['run']]
        require(expected and all(classes_by_run[r['run']] == expected for r in group), f'{config}: incomplete wait classes')


def check_budgets(name, budgets, configs):
    require(len(budgets) == len(configs) and {b['config'] for b in budgets} == set(configs), f'{name}: missing or duplicate config')
    for row in budgets:
        b = {key: number(value, row['config'] + '.' + key, integer=True) for key, value in row.items() if key != 'config'}
        active, full = b['cycles_with_refill'], b['cycles_budget_spent']
        require(0 < active <= b['cycles'] and 0 <= full <= active, f"{row['config']}: invalid cycle counts")
        require(8 * full + active - full <= b['refills'] <= 8 * full + 7 * (active - full), f"{row['config']}: inconsistent successful-refill counts")
        require(b['fs_only_refills'] == 0, f"{row['config']}: FS-only log reports refills")


def load_data():
    runs = read_csv('runs.csv', RUN_HEADER)
    waits = read_csv('waits.csv', WAIT_HEADER)
    budgets = read_csv('budget.csv', BUDGET_HEADER)
    by_id = check_runs(runs, CONFIGS, MODES)
    check_waits(waits, runs, by_id, CONFIGS)
    check_budgets('budget.csv', budgets, CONFIGS)
    qps_runs = read_csv('runs-qps1000.csv', QPS_RUN_HEADER, QPS_CONFIGS)
    qps_waits = read_csv('waits-qps1000.csv', WAIT_HEADER, QPS_CONFIGS)
    qps_budgets = read_csv('budget-qps1000.csv', BUDGET_HEADER, QPS_CONFIGS)
    qps_by_id = check_runs(qps_runs, QPS_CONFIGS, FS_MODES)
    require(not set(qps_by_id) & set(by_id), 'run IDs repeat across the two client limits')
    for row in qps_runs:
        require(row['client_qps'] == '1000' and row['client_burst'] == '2000', f"{row['run']}: unexpected client limit")
        require(int(row['cycle_duration_count']) > 0, f"{row['run']}: no cycle-duration samples")
        row['cycle_mean_ms'] = str(Decimal(row['cycle_duration_sum_s']) / int(row['cycle_duration_count']) * 1000)
    check_waits(qps_waits, qps_runs, qps_by_id, QPS_CONFIGS)
    check_budgets('budget-qps1000.csv', qps_budgets, QPS_CONFIGS)
    profiles = read_csv('afs-profile.csv', PROFILE_HEADER, None)
    require(tuple(p['mode'] for p in profiles) == FS_MODES, 'afs-profile.csv: expected an FS-only and then a refill profile')
    for p in profiles:
        run = by_id.get(p['run'])
        require(run is not None and run['config'] == 'afs' and run['mode'] == p['mode'] and run['cpu_profile'] == 'yes', f"afs-profile.csv: {p['run']} is not a profiled afs run")
        v = {key: number(value, f"{p['run']}.{key}") for key, value in p.items() if key not in ('run', 'mode')}
        require(v['heap_rebuild_in_mid_cycle_pop_s'] <= min(v['mid_cycle_pop_s'], v['heap_rebuild_total_s']) and v['mid_cycle_pop_s'] <= v['refill_pass_s'] <= v['sampled_cpu_s'], f"{p['run']}: inconsistent profile totals")
    require(Decimal(profiles[0]['refill_pass_s']) == 0, 'afs-profile.csv: the FS-only profile has a refill pass')
    return runs, waits, budgets, qps_runs, qps_waits, qps_budgets, profiles


def mean(values):
    return sum(map(Decimal, values)) / len(values)


def delta(groups):
    baseline = mean(groups['FS only'])
    return None if baseline == 0 else (mean(groups['FS + refill']) / baseline - 1) * 100


def decimal(value, places=1):
    return f'{value.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP):.{places}f}'


def percent(value):
    return 'Not defined' if value is None else ('+' if value >= 0 else '') + decimal(value) + '%'


def status(groups):
    fs, refill = [list(map(Decimal, groups[m])) for m in FS_MODES]
    if min(len(fs), len(refill)) < 2:
        return 'Too few'
    return 'Separate' if max(refill) < min(fs) or min(refill) > max(fs) else 'Overlap'


def ranges(separate, total):
    if separate == total:
        return f'separate ranges in all {total}'
    return f'overlapping ranges in all {total}' if separate == 0 else f'separate ranges in {separate} of {total}'


def config_list(configs):
    shown = [f'<code>{escape(slug(c))}</code>' for c in configs]
    return shown[0] if len(shown) == 1 else ', '.join(shown[:-1]) + ' and ' + shown[-1]


def slug(config):
    return 'preemption-heavy' if config == CONFIGS[0] else config


def shown(key, value):
    return decimal(Decimal(value)) if key in ('cycle_mean_ms', 'cycle_duration_sum_s') else value


def cell(value, tag='td', attrs=''):
    return f'<{tag}{attrs}>{escape(str(value))}</{tag}>'


def row_html(values, numeric_columns=None):
    numeric_columns = set(range(1, len(values))) if numeric_columns is None else numeric_columns
    cells = [cell(values[0], 'th', ' scope="row"')]
    cells.extend(cell(v, attrs=' class="numeric"' if i in numeric_columns else '')
                 for i, v in enumerate(values[1:], 1))
    return '<tr>' + ''.join(cells) + '</tr>'


def metric_row(label, key, groups, modes):
    return (f'<tr data-metric="{escape(key, quote=True)}">' + cell(label, 'th', ' scope="row"')
            + ''.join(cell(', '.join(shown(key, v) for v in groups[m]), attrs=' class="numeric"') for m in modes)
            + cell(percent(delta(groups)), attrs=' class="numeric"') + '<td class="status-cell"><span class="status">' + status(groups) + '</span></td></tr>')


def change_cell(key, groups):
    return f'<td class="numeric" data-metric="{key}">{percent(delta(groups))}<span class="status">{status(groups)}</span></td>'


def table(name, caption, headings, rows, extra='', class_name='metrics-table'):
    return (f'<div class="table-scroll" tabindex="0" role="region" aria-labelledby="{name}-caption">\n'
            f'<table class="{class_name}"{extra}><caption id="{name}-caption">{escape(caption)}</caption>\n'
            '<thead><tr>' + ''.join(cell(h, 'th', ' scope="col"') for h in headings) + '</tr></thead>\n'
            '<tbody>\n' + '\n'.join(rows) + '\n</tbody></table>\n</div>')


def render_tokens(runs, waits, budgets, qps_runs, qps_waits, qps_budgets, profiles):
    included = [r for r in runs if r['use'] == 'yes']
    q_included = [r for r in qps_runs if r['use'] == 'yes']
    groups = lambda config, metric: {m: [r[metric] for r in included if r['config'] == config and r['mode'] == m] for m in MODES}
    qgroups = lambda config, metric: {m: [r[metric] for r in q_included if r['config'] == config and r['mode'] == m] for m in FS_MODES}
    wait_groups = lambda config, cls: {m: [w['wait_p90_s'] for w in waits if w['config'] == config and w['class'] == cls and w['mode'] == m and w['use'] == 'yes'] for m in MODES}
    q_wait_groups = lambda config, cls: {m: [w['wait_p90_s'] for w in qps_waits if w['config'] == config and w['class'] == cls and w['mode'] == m and w['use'] == 'yes'] for m in FS_MODES}
    wait_heads = ('Config', 'Workload class', 'FS-only mean p90, s', 'Refill mean p90, s', 'Runs: FS / refill', 'Change in mean p90')
    wait_row = lambda config, cls, g: row_html((config, cls, decimal(mean(g['FS only'])), decimal(mean(g['FS + refill'])), f"{len(g['FS only'])} / {len(g['FS + refill'])}", percent(delta(g))), numeric_columns={2, 3, 4, 5})
    overview, config_results, wait_changes = [], [], []
    for config in CONFIGS:
        cycles, cpu = groups(config, 'cycles'), groups(config, 'cpu_s')
        counts = {m: len(cycles[m]) for m in MODES}
        overview_row = f'<tr data-config="{escape(config, quote=True)}"><th scope="row"><a href="#config-{slug(config)}">{escape(config)}</a></th>'
        overview_row += ''.join(cell(counts[m], attrs=' class="numeric"') for m in FS_MODES)
        overview_row += change_cell('cycles', cycles) + change_cell('cpu_s', cpu)
        overview.append(overview_row + '</tr>')
        entries = [(label, key, groups(config, key)) for label, key in METRICS]
        classes = sorted({w['class'] for w in waits if w['config'] == config})
        for cls in classes:
            g = wait_groups(config, cls)
            entries.append((f'p90 wait, {cls}, s', 'wait:' + cls, g))
            if status(g) == 'Separate':
                wait_changes.append(wait_row(config, cls, g))
        metric_rows = [metric_row(label, key, g, MODES) for label, key, g in entries]
        count_text = '; '.join(f'{m}: {counts[m]}' for m in MODES)
        config_results.append(f'<details class="config-details" id="config-{slug(config)}" open>\n<summary><span>{escape(config)}</span><span class="run-counts">{count_text} timing runs</span></summary>\n' + table('measurements-' + slug(config), config + ': individual timing measurements, in export order', ('Metric', *MODES, 'Change in mean', 'Observed ranges'), metric_rows, f' data-config="{escape(config, quote=True)}"') + '\n</details>')

    cycle_rows, q_wait_changes, q_tables = [], [], []
    for config in QPS_CONFIGS:
        counts = {m: len(qgroups(config, 'cycles')[m]) for m in FS_MODES}
        row = f'<tr data-config="{escape(config, quote=True)}"><th scope="row">{escape(config)}</th>' + ''.join(cell(counts[m], attrs=' class="numeric"') for m in FS_MODES)
        cycle_rows.append(row + ''.join(change_cell(key, qgroups(config, key)) for key in ('cycles', 'cycle_mean_ms', 'cycle_duration_sum_s', 'cpu_s')) + '</tr>')
        entries = [(label, key, qgroups(config, key)) for label, key in QPS_METRICS]
        for cls in sorted({w['class'] for w in qps_waits if w['config'] == config}):
            g = q_wait_groups(config, cls)
            entries.append((f'p90 wait, {cls}, s', 'wait:' + cls, g))
            if status(g) == 'Separate':
                q_wait_changes.append(wait_row(config, cls, g))
        q_tables.append(table('qps1000-' + slug(config), config + ' at 1,000 QPS: individual timing measurements, in export order', ('Metric', *FS_MODES, 'Change in mean', 'Observed ranges'), [metric_row(label, key, g, FS_MODES) for label, key, g in entries], f' data-config="{escape(config, quote=True)}"'))

    def chart(metric, title, limits):
        chart_id = 'cycles' if metric == 'cycles' else 'cpu'
        lo, hi, step = limits
        lines = [f'<div class="chart-scroll" tabindex="0" role="region" aria-label="{escape(title, quote=True)} chart">', f'<svg class="plot" viewBox="0 0 700 274" role="img" aria-labelledby="{chart_id}-title {chart_id}-desc">', f'<title id="{chart_id}-title">{escape(title)}</title>', f'<desc id="{chart_id}-desc">One symbol per included timing run, relative to its configuration\'s FS-only mean. Hollow circle: FS off. Square: FS only. Triangle: FS plus refill. Individual values are in the configuration tables.</desc>']
        for tick in range(lo, hi + 1, step):
            x = decimal(Decimal(170) + Decimal(tick - lo) / (hi - lo) * 510)
            lines.append(f'<line class="grid{" zero" if tick == 0 else ""}" x1="{x}" x2="{x}" y1="26" y2="248"/><text class="tick" x="{x}" y="264" text-anchor="middle">{tick:+d}%</text>')
        for ci, config in enumerate(CONFIGS):
            lines.append(f'<text class="rowlabel" x="160" y="{53 + ci * 30}" text-anchor="end">{escape(config)}</text>')
            baseline = mean(groups(config, metric)['FS only'])
            require(baseline > 0, f'{config}: cannot plot a zero {metric} baseline')
            for mi, mode in enumerate(MODES):
                for r in included:
                    if r['config'] != config or r['mode'] != mode:
                        continue
                    d = (Decimal(r[metric]) / baseline - 1) * 100
                    require(lo <= d <= hi, f"{r['run']}: {metric} is outside the chart scale")
                    x, y = Decimal(170) + (d - lo) / (hi - lo) * 510, 42 + ci * 30 + mi * 7
                    attrs = ' '.join(f'data-{k}="{escape(v, quote=True)}"' for k, v in (('run', r['run']), ('config', config), ('mode', mode), ('value', r[metric]), ('delta', decimal(d, 6))))
                    tooltip = escape(f"{r['run']}; {mode}: {r[metric]} {'cycles' if metric == 'cycles' else 'CPU seconds'}; {percent(d)} from the FS-only mean")
                    if mi == 0:
                        mark = f'<circle class="d-off" cx="{decimal(x)}" cy="{y}" r="4.5" {attrs}>'
                        tag = 'circle'
                    elif mi == 1:
                        mark = f'<rect class="d-fs" x="{decimal(x - 4)}" y="{y - 4}" width="8" height="8" {attrs}>'
                        tag = 'rect'
                    else:
                        mark = f'<path class="d-rf" d="M {decimal(x)} {y - 5} L {decimal(x + 5)} {y + 4} L {decimal(x - 5)} {y + 4} Z" {attrs}>'
                        tag = 'path'
                    lines.append(mark + '<title>' + tooltip + f'</title></{tag}>')
        return '\n'.join(lines) + '\n</svg>\n</div>'

    budget_rows, stop_rows = [], []
    for config in CONFIGS:
        b = next(b for b in budgets if b['config'] == config)
        share = Decimal(b['cycles_budget_spent']) / Decimal(b['cycles_with_refill']) * 100
        budget_rows.append(row_html((config, b['cycles'], b['cycles_with_refill'], b['cycles_budget_spent'], decimal(share, 0) + '%', b['refills'])))
        stop_rows.append(row_html((config, b['stop_budget_exhausted'], b['stop_no_free_capacity'], b['stop_queue_empty'], b['stop_successor_not_nominated'], b['fs_only_cycles'], b['fs_only_refills'])))
    not_nominated = sum(int(b['stop_successor_not_nominated']) for b in budgets + qps_budgets)
    if not_nominated == 0:
        budget_note = f'None of the {len(budgets) + len(qps_budgets)} level-3 refill runs recorded a <code>SuccessorNotNominated</code> stop, so every unit of budget went to a successful insertion; a cycle with eight refills spent the whole budget.'
    else:
        budget_note = f'The level-3 refill runs recorded {not_nominated:,} <code>SuccessorNotNominated</code> stops; those workloads also used budget.'
    q_share = [Decimal(b['cycles_budget_spent']) / Decimal(b['cycles_with_refill']) * 100 for b in qps_budgets]
    budget_note += f' In the 1,000 QPS level-3 runs, {decimal(min(q_share), 0)}–{decimal(max(q_share), 0)}% of cycles with a refill had eight refills.'
    dropped = [r for r in runs if int(r['dropped_events'])]
    log_runs = [r for r in runs if r['log_level'] == '3']
    refill_runs = [r for r in runs if r['mode'] == 'FS + refill']
    exclusions = table('exclusions', 'Runs excluded from timing comparisons at 50 QPS', ('Reason', 'Runs'), [row_html(('CPU profiling', sum(r['cpu_profile'] == 'yes' for r in runs))), row_html(('Level-3 logging', len(log_runs))), row_html(('Dropped workload events', len(dropped)))], class_name='compact-table')
    exclusions += '\n<details class="supporting-details"><summary>Dropped-event records</summary>\n' + table('dropped-events', 'Excluded runs with dropped workload events', ('Run', 'Config', 'Dropped events'), [row_html((r['run'], r['config'], r['dropped_events']), numeric_columns={2}) for r in dropped]) + '\n</details>'
    cycle_deltas = [delta(groups(c, 'cycles')) for c in CONFIGS]
    if all(d < 0 for d in cycle_deltas):
        cycle_summary = f'In the 50 QPS runs, mean scheduling-cycle counts were {decimal(-max(cycle_deltas))}–{decimal(-min(cycle_deltas))}% lower with refill across these {len(CONFIGS)} configurations.'
    else:
        cycle_summary = f'In the 50 QPS runs, mean scheduling-cycle changes with refill ranged from {percent(min(cycle_deltas))} to {percent(max(cycle_deltas))} across these {len(CONFIGS)} configurations.'
    afs_cpu, afs_wall = delta(groups('afs', 'cpu_s')), delta(groups('afs', 'wall_s'))
    afs_summary = f'In the Admission Fair Sharing (afs) configuration, mean CPU time was {decimal(abs(afs_cpu))}% {"higher" if afs_cpu >= 0 else "lower"} and mean wall time was {decimal(abs(afs_wall))}% {"longer" if afs_wall >= 0 else "shorter"}.'
    other_cpu = [abs(delta(groups(c, 'cpu_s'))) for c in CONFIGS if c != 'afs']
    extra_summary = f'CPU-time means differed by up to {decimal(max(other_cpu))}% in the other {len(other_cpu)} configurations. '
    preemption_groups = [groups(c, 'preempted') for c in (CONFIGS[0], 'afs')]
    changes = [delta(g) for g in preemption_groups]
    extra_summary += f'Mean preemption counts were {decimal(abs(changes[0]))}% {"lower" if changes[0] < 0 else "higher"} in preemption-heavy and {decimal(abs(changes[1]))}% {"lower" if changes[1] < 0 else "higher"} in afs.'
    if all(status(g) == 'Separate' for g in preemption_groups):
        extra_summary += ' The observed preemption ranges were separate in both comparisons.'
    q_cycles = [qgroups(c, 'cycles') for c in QPS_CONFIGS]
    durations = [qgroups(c, 'cycle_mean_ms') for c in QPS_CONFIGS]
    totals = [qgroups(c, 'cycle_duration_sum_s') for c in QPS_CONFIGS]
    d_cyc, d_dur, d_tot = [delta(g) for g in q_cycles], [delta(g) for g in durations], [delta(g) for g in totals]
    if all(d < 0 for d in d_cyc) and all(d > 0 for d in d_dur):
        qps_summary = f'With a client limit of 1,000 QPS, refill ran {decimal(-max(d_cyc))}–{decimal(-min(d_cyc))}% fewer cycles, and the mean cycle took {decimal(min(d_dur))}–{decimal(max(d_dur))}% longer'
    else:
        qps_summary = f'With a client limit of 1,000 QPS, cycle-count changes with refill ranged from {percent(min(d_cyc))} to {percent(max(d_cyc))}, and mean cycle-duration changes from {percent(min(d_dur))} to {percent(max(d_dur))}'
    n_sep = sum(status(a) == status(b) == 'Separate' for a, b in zip(q_cycles, durations))
    qps_summary += '. Both changes had separate ranges in ' + (f'all {n_sep}' if n_sep == len(QPS_CONFIGS) else f'{n_sep} of the {len(QPS_CONFIGS)}') + ' configurations measured.'
    qps_summary += f' Total time in cycles changed by {percent(min(d_tot))} to {percent(max(d_tot))}, with {ranges(sum(status(g) == "Separate" for g in totals), len(QPS_CONFIGS))}.'
    checks = f'<p>The 50 QPS exports report exit code 0 for {sum(r["exit_code"] == "0" for r in runs)} of {len(runs)} runs, matching mode flags for {sum(r["flags_match"] == "yes" for r in runs)}, and all workloads admitted for {sum(r["all_admitted"] == "yes" for r in runs)}.</p>'
    checks += f'<p>The <code>kueue_feature_enabled{{name="FairSharingRefill"}}</code> metric is 0 in {sum(r["refill_gate_metric"] == "0" for r in refill_runs)} of {len(refill_runs)} refill records. Each level-3 refill run recorded at least {min(int(b["refills"]) for b in budgets + qps_budgets):,} refills; the {len(budgets) + len(qps_budgets)} FS-only log runs recorded {sum(int(b["fs_only_refills"]) for b in budgets + qps_budgets):,} in total.</p>'
    checks += f'<p>The 1,000 QPS exports report exit code 0 for {sum(r["exit_code"] == "0" for r in qps_runs)} of {len(qps_runs)} runs, matching mode flags for {sum(r["flags_match"] == "yes" for r in qps_runs)}, all workloads admitted for {sum(r["all_admitted"] == "yes" for r in qps_runs)} and {sum(int(r["dropped_events"]) for r in qps_runs)} dropped workload events. Each of their logs records the client limit of 1,000 QPS, burst 2,000.</p>'
    wait_counts = [int(r['client_waits_over_50ms']) for r in log_runs]
    q_wait_counts = [int(r['client_waits_over_50ms']) for r in qps_runs if r['log_level'] == '3']
    if max(q_wait_counts) == 0:
        q_log_waits = f'The {len(q_wait_counts)} level-3 runs in this set logged no client wait over 50 ms.'
    else:
        q_log_waits = f'The {len(q_wait_counts)} level-3 runs in this set logged {min(q_wait_counts):,} to {max(q_wait_counts):,} client waits over 50 ms.'
    pairs = sorted({(w['config'], w['class']) for w in qps_waits})
    separate_50 = sum(status(wait_groups(c, cls)) == 'Separate' for c, cls in pairs)
    separate_1000 = sum(status(q_wait_groups(c, cls)) == 'Separate' for c, cls in pairs)
    usage = []
    for limit, configs, fn in (('50 QPS', CONFIGS, groups), ('1,000 QPS', QPS_CONFIGS, qgroups)):
        for word, lower in (('lower', True), ('higher', False)):
            hits = [c for c in configs if status(fn(c, 'cq_usage_pct')) == 'Separate' and (delta(fn(c, 'cq_usage_pct')) < 0) == lower]
            if hits:
                usage.append(f'{word} in {config_list(hits)} at {limit}')
    usage_note = ('With refill, recorded usage was ' + (usage[0] if len(usage) == 1 else ', '.join(usage[:-1]) + ' and ' + usage[-1]) + ', each with separate ranges. These differences have not been investigated.') if usage else ''
    fs_prof, rf_prof = profiles
    afs_q = qgroups('afs', 'cpu_s')
    gap = Decimal(rf_prof['sampled_cpu_s']) - Decimal(fs_prof['sampled_cpu_s'])
    afs_profile = (f'In <code>afs</code>, CPU time was {decimal(abs(delta(afs_q)))}% {"higher" if delta(afs_q) >= 0 else "lower"} with refill at 1,000 QPS ({RANGE_WORDS[status(afs_q)]}). '
                   f'One CPU profile per mode at 50 QPS sampled {fs_prof["sampled_cpu_s"]} s with FS only and {rf_prof["sampled_cpu_s"]} s with refill. '
                   f'The refill pass, which FS only does not run, took {rf_prof["refill_pass_s"]} s of the {decimal(gap, 2)} s difference. Of that, {rf_prof["heap_rebuild_in_mid_cycle_pop_s"]} s rebuilt a ClusterQueue’s heap of pending workloads when refill <a href="{POP_CODE}">popped a workload mid-cycle</a>; '
                   'a pop rebuilds the heap while one of the ClusterQueue’s LocalQueues has a pending Admission Fair Sharing penalty.')
    drift, inside = [], True
    for config in ('tas-dra', 'tas-dra-attributes'):
        fs_runs = [r for r in included if r['config'] == config and r['mode'] == 'FS only']
        late = [r for r in fs_runs if r['round'] in ('R4', 'R5')]
        early = [r for r in fs_runs if r['round'] not in ('R4', 'R5')]
        require(len(late) == 1 and len(early) >= 2, f'{config}: expected one later FS-only round')
        parts = []
        for key, unit in (('cycles', 'cycles'), ('cpu_s', 'CPU seconds')):
            lo, hi = min(Decimal(r[key]) for r in early), max(Decimal(r[key]) for r in early)
            inside = inside and lo <= Decimal(late[0][key]) <= hi
            parts.append(f"{late[0][key]} {unit} ({lo}–{hi} before)")
        drift.append(f'<code>{config}</code> had ' + ' and '.join(parts))
    drift_note = ('The later FS-only runs stayed inside the earlier FS-only ranges: ' if inside else 'The later FS-only runs compared with the earlier ones: ') + '; '.join(drift) + '.'
    counts = [len(groups(c, 'cycles')[m]) for c in CONFIGS for m in MODES] + [len(qgroups(c, 'cycles')[m]) for c in QPS_CONFIGS for m in FS_MODES]
    return {
        'SUMMARY': '<p>' + cycle_summary + ' ' + afs_summary + '</p>\n<p>' + extra_summary + '</p>\n<p>' + qps_summary + '</p>',
        'OVERVIEW_TABLE': table('overview', 'Refill versus FS only at 50 QPS: changes in timing-run means', ('Config', 'FS only (n)', 'Refill (n)', 'Cycles', 'CPU'), overview, class_name='metrics-table overview-table'),
        'CYCLE_CHART': chart('cycles', 'Scheduling cycles relative to the FS-only mean', (-80, 60, 20)),
        'CPU_CHART': chart('cpu_s', 'minimalkueue CPU time relative to the FS-only mean', (-20, 10, 10)),
        'CONFIG_RESULTS': '\n'.join(config_results),
        'WAIT_CHANGES': table('wait-changes', 'Wait comparisons with separate observed ranges at 50 QPS', wait_heads, wait_changes),
        'WAIT_QPS_NOTE': f'For the {len(QPS_CONFIGS)} configurations rerun at 1,000 QPS, {separate_50} of {len(pairs)} class comparisons had separate ranges at 50 QPS and {separate_1000} at 1,000 QPS (<a href="#qps1000-waits">listed below</a>).',
        'CYCLE_TABLE': table('cycle-duration', 'Refill versus FS only at 1,000 QPS: changes in timing-run means', ('Config', 'FS only (n)', 'Refill (n)', 'Cycles', 'Mean cycle duration', 'Time in cycles', 'CPU'), cycle_rows, class_name='metrics-table overview-table'),
        'QPS_LOG_WAITS': q_log_waits,
        'QPS_WAIT_CHANGES': table('qps1000-wait-changes', 'Wait comparisons with separate observed ranges at 1,000 QPS', wait_heads, q_wait_changes),
        'AFS_PROFILE': afs_profile,
        'QPS_RESULTS': '\n'.join(q_tables),
        'BUDGET_TABLE': table('budget', 'Refill counts from one level-3 log run per configuration at 50 QPS', ('Config', 'Logged cycles', 'Cycles with refill', 'Cycles with 8 refills', 'Share of cycles with refill', 'Refills'), budget_rows) + '\n<details class="supporting-details"><summary>Stop counts and FS-only log counts</summary>\n' + table('budget-stops', 'Log counts: stop reasons and the FS-only comparison', ('Config', 'Stops: budget', 'Stops: no free capacity', 'Stops: queue empty', 'Stops: successor not nominated', 'FS-only cycles', 'FS-only refills'), stop_rows) + '\n</details>',
        'BUDGET_NOTE': budget_note,
        'EXPORT_CHECKS': checks,
        'EXCLUSIONS': exclusions,
        'CONFIG_YAML': escape((ROOT / 'preemption-heavy.yaml').read_text(encoding='utf-8')),
        'LOG_WAIT_RANGE': f'{min(wait_counts):,} to {max(wait_counts):,}',
        'USAGE_NOTE': usage_note,
        'DRIFT_NOTE': drift_note,
        'REPEAT_NOTE': f'Each comparison rests on {min(counts)} to {max(counts)} runs per mode. Dropped workload events excluded {len(dropped)} runs{", all with TAS and DRA" if all(r["config"].startswith("tas-dra") for r in dropped) else ""}.',
        'RUN_COUNTS': f'{len(runs)} runs at 50 QPS, {len(included)} included in timing comparisons; {len(qps_runs)} runs at 1,000 QPS, {len(q_included)} included. There are {min(counts)} to {max(counts)} timing runs per mode and configuration, on a shared four-core host.',
        'INPUT_COUNTS': f'{len(runs) + len(qps_runs)} run records, {len(waits) + len(qps_waits)} per-class wait records, {len(budgets) + len(qps_budgets)} budget records and {len(profiles)} profile summaries.',
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check', action='store_true', help='fail if index.html is stale; do not write')
    args = parser.parse_args()
    try:
        tokens = render_tokens(*load_data())
        template = (ROOT / 'template.html').read_text(encoding='utf-8')
        names = set(re.findall(r'\{\{([A-Z_]+)\}\}', template))
        require(names == set(tokens), f'template tokens differ: unknown={sorted(names - tokens.keys())}, missing={sorted(tokens.keys() - names)}')
        output = re.sub(r'\{\{([A-Z_]+)\}\}', lambda match: tokens[match[1]], template)
        require('{{' not in output and '}}' not in output, 'unexpanded template expression')
        target = ROOT / 'index.html'
        encoded = output.encode('utf-8')
        if args.check:
            require(target.exists() and target.read_bytes() == encoded, 'index.html is stale; run python3 build.py')
            print('Report matches the validated exports and template.')
        else:
            target.write_bytes(encoded)
            print('Built index.html from the validated exports.')
    except (OSError, ValueError, InvalidOperation) as exc:
        parser.exit(1, f'Error: {exc}\n')


if __name__ == '__main__':
    main()
