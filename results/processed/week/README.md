# WEEK analysis data

Browse by weekday, Berlin time, provider and scenario. For example, [Sunday at 19:00, AWS S1](Sunday/19-00/aws/S1/measurements.csv). S1 is same-zone and S3 is placement optimization.

| File | Contents |
| --- | --- |
| `measurements.csv` | RTT and receiver throughput summaries for the idle, single-flow and multi-flow phases |
| `native/<phase>/sockperf.csv.gz` | Elapsed seconds and RTT in microseconds |
| `native/<phase>/iperf3.json.gz` | One-second receiver throughput intervals in the loaded phases |
| `host-utilization.csv` | One-second machine metrics by phase and VM role |
| `hosts.csv` | VM and network characteristics used to interpret measurements |

Use `data_kind` to distinguish measured and estimated records. Estimate each missing phase over 60 seconds using all available measurements of that phase for the same provider and scenario. Average matching within-second RTT quantiles, receiver bytes, and per-VM host metrics. Where individual seconds are missing across all observations, interpolate interior gaps and extend the nearest available endpoint. Variables absent throughout remain blank. Estimates are updated as measurements arrive. A measured run replaces an estimate for its slot.

The 20:00 Berlin refresh publishes this analysis view from Halle. The archive of original run bundles is in Google Cloud Storage.
