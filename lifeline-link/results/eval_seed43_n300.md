# Lifeline Link — simulated evaluation (runs=300, seed=43)

All figures are from the simulator with synthetic crews. They are not field results.

| Metric | Lifeline Link | 30-min check-in timer |
|---|---|---|
| False escalations per 100 non-emergency silences | 10.5 | 20.2 |
| Emergencies missed in window | 0 / 62 | 0 / 62 |
| Time to escalate, median (min) | 1.0 | 16.0 |
| Time to escalate, p90 (min) | 15.0 | 29.5 |
| Correct cause 3 min after silence | 96% | n/a (no cause) |
| Cases flagged for human review at +3 min (low confidence) | 5% | n/a |

## By true cause

| True cause | n | Correct at +3 min | Ours escalated | Baseline escalated |
|---|---|---|---|---|
| DEAD_ZONE | 75 | 74 | 3 | 0 |
| INDOOR | 49 | 49 | 13 | 0 |
| NETWORK_OUTAGE | 44 | 44 | 0 | 29 |
| DEVICE_FAULT | 24 | 24 | 0 | 10 |
| CARRIER_FAILOVER | 23 | 23 | 0 | 0 |
| INCIDENT | 31 | 22 | 31 | 31 |
| DURESS_IN_GAP | 18 | 17 | 18 | 18 |
| DURESS_INDOOR | 13 | 13 | 13 | 13 |
| APP_FAULT | 23 | 23 | 9 | 9 |

## Ablation: each Telstra API switched off

| Without | Correct at +3 min | Human review at +3 min | False esc. /100 | Missed | Median time to escalate |
|---|---|---|---|---|---|
| (all four on) | 96% | 5% | 10.5 | 0 | 1.0 |
| availability | 96% | 5% | 22.3 | 0 | 1.0 |
| loss_of_connectivity | 96% | 15% | 10.5 | 0 | 1.5 |
| location_retrieval | 89% | 12% | 10.5 | 0 | 1.0 |
| location_verification | 96% | 21% | 10.5 | 0 | 1.0 |

## Duress in a blackspot or indoors: what each improvement adds

Time from the duress press to escalation, over 31 duress incidents. The check-in timer only gets duress the existing ways: the radio emergency button over GWN, or queued on the device it was pressed on.

| Design | Median (min) | Slowest 10% (min) | False alarms /100 (all incidents) |
|---|---|---|---|
| Lifeline Link, all improvements | 0.5 | 3.0 | 10.5 |
| Without phone-to-MDT relay | 0.5 | 10.0 | 10.5 |
| Without satellite text | 0.5 | 7.0 | 10.5 |
| Queue only (no relay, no satellite) | 0.5 | 10.0 | 10.5 |
| Fixed gap length instead of exit time | 0.5 | 3.0 | 12.2 |
| Exit time with a fixed 3-min margin (previous version) | 0.5 | 3.0 | 11.3 |
| Fixed 15-min indoor window (previous version) | 0.5 | 3.0 | 20.6 |
| No learned gaps (previous version) | 0.5 | 3.0 | 13.9 |
| No phone signal-log check | 0.5 | 3.0 | 10.5 |
| Any listed outage explains a silence (previous rule) | 0.5 | 3.0 | 10.5 |
| All of tonight's false-alarm fixes switched off | 0.5 | 3.0 | 26.9 |
| Without Loss of Connectivity and no heartbeat fallback | 0.5 | 3.0 | 24.4 |
| Without Location Retrieval and no frozen-app fallback | 0.5 | 3.0 | 16.4 |
| 30-min check-in timer | 2.0 | 13.0 | 20.2 |

## Do the confidence levels mean anything?

Verdicts 3 minutes after the silence starts, grouped by the confidence shown to the dispatcher.

| Confidence | Verdicts | Correct cause |
|---|---|---|
| high | 149 | 99% |
| medium | 136 | 95% |
| low | 15 | 87% |

## Single-technology outages

With the previous rule (any listed outage explains a silence), the slowest 10% of emergencies took 15.0 min to escalate; requiring the outage to cover every technology the devices can use brings that to 15.0 min.
