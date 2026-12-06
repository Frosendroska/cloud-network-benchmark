# DAY · 30 November–1 December 2026

One S1 VM pair per cloud ran four continuous TCP streams with concurrent Sockperf RTT probes. Browse [AWS](2026-11-30_2026-12-01/aws/S1/), [Azure](2026-11-30_2026-12-01/azure/S1/) or [GCP](2026-11-30_2026-12-01/gcp/S1/).

| File | Contents |
| --- | --- |
| [summary.csv](summary.csv) | Receiver coverage, aggregate receiver throughput, and RTT coverage and acquisition statistics by cloud |
| `throughput.csv` | Observed one-minute bins with mean and median receiver TCP throughput in Gbit/s and the covered seconds in each bin |
| `rtt.csv` | Observed Sockperf acquisitions with start and end times, median and P99 RTT, standard deviation, and reply count |

Timestamps are Unix seconds in UTC. RTT values are in milliseconds. Aggregate receiver throughput weights each minute mean by its observed duration. The RTT summaries take the median across acquisitions for each statistic.

The checkpoint recovery contains roughly 23 h 49 min of receiver data per cloud. Azure has 282 usable RTT acquisitions, while AWS and GCP have 283 each. The terminal suffix and one Azure RTT acquisition are absent. The files contain observed data with no gap filling.

Render the three diagnostic PDFs with Python, NumPy and Matplotlib from the CNB repository root.

```sh
python results/processed/day/plot.py /path/to/figures
```
