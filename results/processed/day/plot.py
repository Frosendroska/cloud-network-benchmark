"""Render the Chapter 6 DAY figures from the adjacent observed CSV files."""
import argparse
from datetime import datetime, timezone
from pathlib import Path

import matplotlib
matplotlib.use('Agg')
import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import numpy as np

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("output", type=Path, help="directory for the three PDFs")
args = parser.parse_args()
args.output.mkdir(parents=True, exist_ok=True)

data = Path(__file__).parent / '2026-11-30_2026-12-01'
providers = ('aws', 'azure', 'gcp')


def load(provider, filename):
    return np.loadtxt(data / provider / 'S1' / filename, delimiter=',', skiprows=1,
                      usecols=(0, 1, 2, 3), ndmin=2)


colors = {'aws': '#146c94', 'azure': '#bd4c23', 'gcp': '#348052'}
names = {'aws': 'AWS', 'azure': 'Azure', 'gcp': 'GCP'}
plt.rcParams.update({'font.family': 'DejaVu Sans', 'font.size': 9,
                     'axes.spines.top': False, 'axes.spines.right': False,
                     'pdf.fonttype': 42})


def utc_dates(seconds):
    return [datetime.fromtimestamp(value, timezone.utc) for value in seconds]


def finish(fig, stem):
    fig.savefig(args.output / (stem + '.pdf'), metadata={
        'Title': stem, 'Subject': 'Observed DAY data',
        'CreationDate': None, 'ModDate': None})
    plt.close(fig)


fig, ax = plt.subplots(figsize=(6.3, 3.65), layout='constrained')
for provider in providers:
    rows = load(provider, 'throughput.csv')
    # Each mean is receiver bytes divided by measured seconds within that minute.
    ax.plot(utc_dates(rows[:, 0]), rows[:, 1], color=colors[provider],
            linewidth=1.1, label=names[provider])
ax.set(ylabel='Receiver TCP throughput (Gbit/s)', ylim=(0, 13.5),
       xlabel='UTC, Monday–Tuesday')
ax.xaxis.set_major_locator(mdates.HourLocator(byhour=[0, 6, 12, 18], tz=timezone.utc))
ax.xaxis.set_major_formatter(mdates.DateFormatter('%a\n%H:%M', tz=timezone.utc))
ax.grid(axis='y', alpha=.2)
ax.legend(loc='upper right', frameon=False, ncol=3)
ax.annotate('AWS: 12.4 to 1.55 Gbit/s\nafter about 10 minutes',
            xy=(utc_dates([1796064300])[0], 1.55),
            xytext=(utc_dates([1796073000])[0], 4.3),
            arrowprops={'arrowstyle': '->', 'color': colors['aws']}, fontsize=8)
finish(fig, 'ch06_day_throughput')

fig, ax = plt.subplots(figsize=(3.0, 2.15), layout='constrained')
rows = load('aws', 'throughput.csv')[:21]
ax.plot((rows[:, 0] - rows[0, 0]) / 60, rows[:, 1], color=colors['aws'], linewidth=1.5)
ax.set(xlabel='Minutes from first minute bin', ylabel='TCP throughput (Gbit/s)',
       ylim=(0, 13.5), xticks=[0, 5, 10, 15, 20])
ax.grid(axis='y', alpha=.2)
finish(fig, 'ch06_day_aws_start')

fig, axes = plt.subplots(3, 1, figsize=(6.3, 5.2), sharex=True, sharey=True,
                         layout='constrained')
for ax, provider in zip(axes, providers):
    rows = load(provider, 'rtt.csv')
    for index, label, style in [(2, 'Median', '-'), (3, 'P99', '--')]:
        # Each segment covers only its observed acquisition interval.
        for row in rows:
            ax.plot(utc_dates(row[:2]), [row[index]] * 2, color=colors[provider],
                    linestyle=style, linewidth=1, label=None)
        ax.plot([], [], color=colors[provider], linestyle=style, label=label)
    ax.set_yscale('log')
    ax.set(ylim=(.1, 25), ylabel='Loaded RTT (ms)')
    ax.text(.015, .86, names[provider], transform=ax.transAxes, fontweight='bold')
    ax.set_yticks([.1, 1, 10], labels=['0.1', '1', '10'])
    ax.grid(axis='y', which='major', alpha=.2)
axes[0].legend(frameon=False, loc='upper right', ncol=2)
axes[-1].xaxis.set_major_locator(mdates.HourLocator(byhour=[0, 6, 12, 18], tz=timezone.utc))
axes[-1].xaxis.set_major_formatter(mdates.DateFormatter('%a\n%H:%M', tz=timezone.utc))
axes[-1].set_xlabel('UTC, Monday–Tuesday')
finish(fig, 'ch06_day_rtt')
