# Calibration · 30 November 2026

One retained S1 VM pair per cloud ran three repetitions at each of 1, 2, 4 and 8 TCP streams. Browse [AWS](2026-11-30/aws/S1/), [Azure](2026-11-30/azure/S1/) or [GCP](2026-11-30/gcp/S1/). Four streams were selected for DAY and the WEEK multi-flow phase.

| File | Contents |
| --- | --- |
| [summary.csv](summary.csv) | Trial count, minimum, median and maximum receiver throughput in Gbit/s by cloud and stream count |
| `trials.csv` | The 12 observed receiver throughputs per cloud used in the thesis calibration table |
| `native/<n>-stream/repetition-<r>/sockperf.csv.gz` | Observed RTT in microseconds and elapsed time from the first valid logged reply |
| `native/<n>-stream/repetition-<r>/iperf3.json.gz` | Observed receiver intervals after iperf3's omitted period, with relative start and end seconds, bytes and bits per second |

Repetition numbers match `trials.csv` within each stream count. Use `trials.csv` for the selected-window throughput used in the paper. The traces retain their recorded coverage for inspection, including any fractional interval at the end.
