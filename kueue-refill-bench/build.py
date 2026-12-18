#!/usr/bin/env python3
"""Build the static report from its exports; --check never writes files.

Percent changes compare arithmetic means of exported values. Wait comparisons
therefore compare means of per-run p90s, not a pooled percentile. Decimal
arithmetic and ROUND_HALF_UP give one decimal place without binary-float ties.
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
MODES = ('FS off', 'FS only', 'FS + refill')
RUN_HEADER = 'run,config,round,mode,log_level,cpu_profile,use,excluded_because,exit_code,flags_match,all_admitted,client_waits_over_50ms,refill_gate_metric,dropped_events,cpu_s,wall_s,max_rss_mb,cycles,preempted,cq_usage_pct'
WAIT_HEADER = 'run,config,mode,class,use,wait_p90_s'
BUDGET_HEADER = 'config,cycles,cycles_with_refill,cycles_budget_spent,refills,stop_budget_exhausted,stop_no_free_capacity,stop_queue_empty,fs_only_cycles,fs_only_refills'
METRICS = (
    ('Scheduling cycles', 'cycles'), ('minimalkueue CPU, s', 'cpu_s'),
    ('Wall time, s', 'wall_s'), ('Max RSS, MB', 'max_rss_mb'),
    ('Preempted workloads', 'preempted'), ('ClusterQueue usage, %', 'cq_usage_pct'),
)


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


def read_csv(name, header):
    with (ROOT / name).open(encoding='utf-8', newline='') as handle:
        reader = csv.DictReader(handle)
        require(reader.fieldnames == header.split(','), f'{name}: unexpected header')
        rows = list(reader)
    require(rows, f'{name}: empty export')
    for line, row in enumerate(rows, 2):
        require(None not in row and None not in row.values(), f'{name}:{line}: wrong field count')
        require(row['config'] in CONFIGS, f'{name}:{line}: unknown config')
    return rows


def load_data():
    runs = read_csv('runs.csv', RUN_HEADER)
    waits = read_csv('waits.csv', WAIT_HEADER)
    budgets = read_csv('budget.csv', BUDGET_HEADER)
    by_id = {}
    for row in runs:
        label = row['run']
        require(label and label not in by_id, f'duplicate or empty run ID: {label!r}')
        by_id[label] = row
        require(row['round'] and row['mode'] in MODES, f'{label}: invalid round or mode')
        for key in ('cpu_profile', 'use', 'flags_match', 'all_admitted'):
            require(row[key] in ('yes', 'no'), f'{label}: invalid {key}')
        for key in ('log_level', 'exit_code', 'refill_gate_metric', 'dropped_events', 'max_rss_mb', 'cycles', 'preempted'):
            number(row[key], f'{label}.{key}', integer=True)
        for key in ('cpu_s', 'wall_s', 'cq_usage_pct'):
            number(row[key], f'{label}.{key}')
        require(row['log_level'] in ('2', '3'), f'{label}: unexpected log level')
        require(row['refill_gate_metric'] in ('0', '1'), f'{label}: invalid gate metric')
        if row['client_waits_over_50ms']:
            number(row['client_waits_over_50ms'], label + '.client_waits_over_50ms', integer=True)
        require(bool(row['client_waits_over_50ms']) == (row['log_level'] == '3'), f'{label}: inconsistent client-wait availability')
        reasons = []
        if row['log_level'] == '3':
            reasons.append('level-3 count run')
        if row['cpu_profile'] == 'yes':
            reasons.append('CPU-profiled round')
        if int(row['dropped_events']):
            reasons.append(f"runner dropped {row['dropped_events']} events")
        require(len(reasons) <= 1, f'{label}: overlapping exclusions need an explicit policy')
        require(row['excluded_because'] == (reasons[0] if reasons else ''), f'{label}: inconsistent exclusion reason')
        require((row['use'] == 'yes') == (not reasons), f'{label}: inconsistent inclusion flag')
        if row['use'] == 'yes':
            require(row['exit_code'] == '0' and row['flags_match'] == row['all_admitted'] == 'yes', f'{label}: unsuccessful included run')
    seen = set()
    classes_by_run = {run: set() for run in by_id}
    for row in waits:
        key = (row['run'], row['class'])
        require(row['run'] in by_id and row['class'] and key not in seen, f'invalid or duplicate wait record: {key}')
        seen.add(key)
        require(all(row[k] == by_id[row['run']][k] for k in ('config', 'mode', 'use')), f'{key}: wait/run mismatch')
        number(row['wait_p90_s'], str(key), integer=True)
        classes_by_run[row['run']].add(row['class'])
    for config in CONFIGS:
        group = [r for r in runs if r['config'] == config]
        require(group, f'{config}: missing runs')
        expected = classes_by_run[group[0]['run']]
        require(expected and all(classes_by_run[r['run']] == expected for r in group), f'{config}: incomplete wait classes')
        for mode in MODES:
            require(any(r['mode'] == mode and r['use'] == 'yes' for r in group), f'{config}: missing included mode {mode}')
        for mode in MODES[1:]:
            require(sum(r['mode'] == mode and r['log_level'] == '3' for r in group) == 1, f'{config}: expected one log run for {mode}')
    require(len(budgets) == len(CONFIGS) and {b['config'] for b in budgets} == set(CONFIGS), 'budget.csv: missing or duplicate config')
    for row in budgets:
        b = {key: number(value, row['config'] + '.' + key, integer=True) for key, value in row.items() if key != 'config'}
        active, full = b['cycles_with_refill'], b['cycles_budget_spent']
        require(0 < active <= b['cycles'] and 0 <= full <= active, f"{row['config']}: invalid cycle counts")
        require(8 * full + active - full <= b['refills'] <= 8 * full + 7 * (active - full), f"{row['config']}: inconsistent successful-refill counts")
        require(b['fs_only_refills'] == 0, f"{row['config']}: FS-only log reports refills")
    return runs, waits, budgets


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
    fs, refill = [list(map(Decimal, groups[m])) for m in MODES[1:]]
    if min(len(fs), len(refill)) < 2:
        return 'Too few'
    return 'Separate' if max(refill) < min(fs) or min(refill) > max(fs) else 'Overlap'


def slug(config):
    return 'preemption-heavy' if config == CONFIGS[0] else config


def cell(value, tag='td', attrs=''):
    return f'<{tag}{attrs}>{escape(str(value))}</{tag}>'


def row_html(values, numeric_columns=None):
    numeric_columns = set(range(1, len(values))) if numeric_columns is None else numeric_columns
    cells = [cell(values[0], 'th', ' scope="row"')]
    cells.extend(cell(v, attrs=' class="numeric"' if i in numeric_columns else '')
                 for i, v in enumerate(values[1:], 1))
    return '<tr>' + ''.join(cells) + '</tr>'


def table(name, caption, headings, rows, extra='', class_name='metrics-table'):
    return (f'<div class="table-scroll" tabindex="0" role="region" aria-labelledby="{name}-caption">\n'
            f'<table class="{class_name}"{extra}><caption id="{name}-caption">{escape(caption)}</caption>\n'
            '<thead><tr>' + ''.join(cell(h, 'th', ' scope="col"') for h in headings) + '</tr></thead>\n'
            '<tbody>\n' + '\n'.join(rows) + '\n</tbody></table>\n</div>')


def render_tokens(runs, waits, budgets):
    included = [r for r in runs if r['use'] == 'yes']
    groups = lambda config, metric: {m: [r[metric] for r in included if r['config'] == config and r['mode'] == m] for m in MODES}
    wait_groups = lambda config, cls: {m: [w['wait_p90_s'] for w in waits if w['config'] == config and w['class'] == cls and w['mode'] == m and w['use'] == 'yes'] for m in MODES}
    overview, config_results, wait_changes = [], [], []
    for config in CONFIGS:
        cycles, cpu = groups(config, 'cycles'), groups(config, 'cpu_s')
        counts = {m: len(cycles[m]) for m in MODES}
        overview_row = f'<tr data-config="{escape(config, quote=True)}"><th scope="row"><a href="#config-{slug(config)}">{escape(config)}</a></th>'
        overview_row += ''.join(cell(counts[m], attrs=' class="numeric"') for m in MODES[1:])
        for key, group in (('cycles', cycles), ('cpu_s', cpu)):
            overview_row += f'<td class="numeric" data-metric="{key}">{percent(delta(group))}<span class="status">{status(group)}</span></td>'
        overview.append(overview_row + '</tr>')
        entries = [(label, key, groups(config, key)) for label, key in METRICS]
        classes = sorted({w['class'] for w in waits if w['config'] == config})
        for cls in classes:
            g = wait_groups(config, cls)
            entries.append((f'p90 wait, {cls}, s', 'wait:' + cls, g))
            if status(g) == 'Separate':
                wait_changes.append(row_html((config, cls, decimal(mean(g['FS only'])), decimal(mean(g['FS + refill'])), f"{len(g['FS only'])} / {len(g['FS + refill'])}", percent(delta(g))), numeric_columns={2, 3, 4, 5}))
        metric_rows = []
        for label, key, g in entries:
            metric_rows.append(f'<tr data-metric="{escape(key, quote=True)}">' + cell(label, 'th', ' scope="row"') + ''.join(cell(', '.join(g[m]), attrs=' class="numeric"') for m in MODES) + cell(percent(delta(g)), attrs=' class="numeric"') + '<td class="status-cell"><span class="status">' + status(g) + '</span></td></tr>')
        count_text = '; '.join(f'{m}: {counts[m]}' for m in MODES)
        config_results.append(f'<details class="config-details" id="config-{slug(config)}" open>\n<summary><span>{escape(config)}</span><span class="run-counts">{count_text} timing runs</span></summary>\n' + table('measurements-' + slug(config), config + ': individual timing measurements, in export order', ('Metric', *MODES, 'Change in mean', 'Observed ranges'), metric_rows, f' data-config="{escape(config, quote=True)}"') + '\n</details>')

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
        stop_rows.append(row_html((config, b['stop_budget_exhausted'], b['stop_no_free_capacity'], b['stop_queue_empty'], b['fs_only_cycles'], b['fs_only_refills'])))
    dropped = [r for r in runs if int(r['dropped_events'])]
    log_runs = [r for r in runs if r['log_level'] == '3']
    refill_runs = [r for r in runs if r['mode'] == 'FS + refill']
    exclusions = table('exclusions', 'Runs excluded from timing comparisons', ('Reason', 'Runs'), [row_html(('CPU profiling', sum(r['cpu_profile'] == 'yes' for r in runs))), row_html(('Level-3 logging', len(log_runs))), row_html(('Dropped workload events', len(dropped)))], class_name='compact-table')
    exclusions += '\n<details class="supporting-details"><summary>Dropped-event records</summary>\n' + table('dropped-events', 'Excluded runs with dropped workload events', ('Run', 'Config', 'Dropped events'), [row_html((r['run'], r['config'], r['dropped_events']), numeric_columns={2}) for r in dropped]) + '\n</details>'
    cycle_deltas = [delta(groups(c, 'cycles')) for c in CONFIGS]
    if all(d < 0 for d in cycle_deltas):
        cycle_summary = f'Mean scheduling-cycle counts were {decimal(-max(cycle_deltas))}–{decimal(-min(cycle_deltas))}% lower with refill across these {len(CONFIGS)} configurations.'
    else:
        cycle_summary = f'Mean scheduling-cycle changes with refill ranged from {percent(min(cycle_deltas))} to {percent(max(cycle_deltas))} across these {len(CONFIGS)} configurations.'
    afs_cpu, afs_wall = delta(groups('afs', 'cpu_s')), delta(groups('afs', 'wall_s'))
    afs_summary = f'In the Admission Fair Sharing (afs) configuration, mean CPU time was {decimal(abs(afs_cpu))}% {"higher" if afs_cpu >= 0 else "lower"} and mean wall time was {decimal(abs(afs_wall))}% {"longer" if afs_wall >= 0 else "shorter"}.'
    other_cpu = [abs(delta(groups(c, 'cpu_s'))) for c in CONFIGS if c != 'afs']
    extra_summary = f'CPU-time means differed by up to {decimal(max(other_cpu))}% in the other {len(other_cpu)} configurations. '
    preemption_groups = [groups(c, 'preempted') for c in (CONFIGS[0], 'afs')]
    changes = [delta(g) for g in preemption_groups]
    extra_summary += f'Mean preemption counts were {decimal(abs(changes[0]))}% {"lower" if changes[0] < 0 else "higher"} in preemption-heavy and {decimal(abs(changes[1]))}% {"lower" if changes[1] < 0 else "higher"} in afs.'
    if all(status(g) == 'Separate' for g in preemption_groups):
        extra_summary += ' The observed preemption ranges were separate in both comparisons.'
    checks = f'<p>The exports report exit code 0 for {sum(r["exit_code"] == "0" for r in runs)} of {len(runs)} runs, matching mode flags for {sum(r["flags_match"] == "yes" for r in runs)}, and all workloads admitted for {sum(r["all_admitted"] == "yes" for r in runs)}.</p>'
    checks += f'<p>The <code>kueue_feature_enabled{{name="FairSharingRefill"}}</code> metric is 0 in {sum(r["refill_gate_metric"] == "0" for r in refill_runs)} of {len(refill_runs)} refill records. Each level-3 refill run recorded at least {min(int(b["refills"]) for b in budgets):,} refills; the {len(budgets)} FS-only log runs recorded {sum(int(b["fs_only_refills"]) for b in budgets):,} in total.</p>'
    wait_counts = [int(r['client_waits_over_50ms']) for r in log_runs]
    return {
        'SUMMARY': '<p>' + cycle_summary + ' ' + afs_summary + '</p>\n<p>' + extra_summary + '</p>',
        'OVERVIEW_TABLE': table('overview', 'Refill versus FS only: changes in timing-run means', ('Config', 'FS only (n)', 'Refill (n)', 'Cycles', 'CPU'), overview, class_name='metrics-table overview-table'),
        'CYCLE_CHART': chart('cycles', 'Scheduling cycles relative to the FS-only mean', (-80, 60, 20)),
        'CPU_CHART': chart('cpu_s', 'minimalkueue CPU time relative to the FS-only mean', (-20, 10, 10)),
        'CONFIG_RESULTS': '\n'.join(config_results),
        'WAIT_CHANGES': table('wait-changes', 'Wait comparisons with separate observed ranges', ('Config', 'Workload class', 'FS-only mean p90, s', 'Refill mean p90, s', 'Runs: FS / refill', 'Change in mean p90'), wait_changes),
        'BUDGET_TABLE': table('budget', 'Refill counts from one level-3 log run per configuration', ('Config', 'Logged cycles', 'Cycles with refill', 'Cycles with 8 refills', 'Share of cycles with refill', 'Refills'), budget_rows) + '\n<details class="supporting-details"><summary>Stop counts and FS-only log counts</summary>\n' + table('budget-stops', 'Log counts: stop reasons and the FS-only comparison', ('Config', 'Stops: budget', 'Stops: no free capacity', 'Stops: queue empty', 'FS-only cycles', 'FS-only refills'), stop_rows) + '\n</details>',
        'EXPORT_CHECKS': checks,
        'EXCLUSIONS': exclusions,
        'CONFIG_YAML': escape((ROOT / 'preemption-heavy.yaml').read_text(encoding='utf-8')),
        'LOG_WAIT_RANGE': f'{min(wait_counts):,} to {max(wait_counts):,}',
        'RUN_COUNTS': f'{len(runs)} total runs; {len(included)} included in timing comparisons.',
        'INPUT_COUNTS': f'{len(runs)} run records, {len(waits)} per-class wait records and {len(budgets)} budget records.',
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
