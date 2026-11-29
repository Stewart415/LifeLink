# Lifeline Link — simulated evaluation (runs=300, seed=42)

All figures are from the simulator with synthetic crews. They are not field results.

| Metric | Lifeline Link | 30-min check-in timer |
|---|---|---|
| False escalations per 100 non-emergency silences | 9.4 | 20.9 |
| Emergencies missed in window | 0 / 66 | 0 / 66 |
| Time to escalate, median (min) | 1.0 | 15.0 |
| Time to escalate, p90 (min) | 12.5 | 29.5 |
| Correct cause 3 min after silence | 96% | n/a (no cause) |
| Cases flagged for human review at +3 min (low confidence) | 5% | n/a |

## By true cause

| True cause | n | Correct at +3 min | Ours escalated | Baseline escalated |
|---|---|---|---|---|
| DEAD_ZONE | 76 | 74 | 10 | 0 |
| INDOOR | 37 | 37 | 6 | 0 |
| NETWORK_OUTAGE | 52 | 52 | 0 | 35 |
| DEVICE_FAULT | 20 | 20 | 0 | 6 |
| CARRIER_FAILOVER | 27 | 27 | 0 | 0 |
| INCIDENT | 29 | 23 | 29 | 29 |
| DURESS_IN_GAP | 24 | 24 | 24 | 24 |
| DURESS_INDOOR | 13 | 13 | 13 | 13 |
| APP_FAULT | 22 | 18 | 6 | 8 |

## Ablation: each Telstra API switched off

| Without | Correct at +3 min | Human review at +3 min | False esc. /100 | Missed | Median time to escalate |
|---|---|---|---|---|---|
| (all four on) | 96% | 5% | 9.4 | 0 | 1.0 |
| availability | 96% | 5% | 23.5 | 0 | 1.0 |
| loss_of_connectivity | 96% | 13% | 10.3 | 0 | 1.5 |
| location_retrieval | 90% | 10% | 9.4 | 0 | 1.0 |
| location_verification | 96% | 18% | 9.4 | 0 | 1.0 |

## Duress in a blackspot or indoors: what each improvement adds

Time from the duress press to escalation, over 37 duress incidents. The check-in timer only gets duress the existing ways: the radio emergency button over GWN, or queued on the device it was pressed on.

| Design | Median (min) | Slowest 10% (min) | False alarms /100 (all incidents) |
|---|---|---|---|
| Lifeline Link, all improvements | 0.5 | 15.0 | 9.4 |
| Without phone-to-MDT relay | 0.5 | 15.0 | 9.4 |
| Without satellite text | 0.5 | 15.0 | 9.4 |
| Queue only (no relay, no satellite) | 0.5 | 15.0 | 9.4 |
| Fixed gap length instead of exit time | 0.5 | 15.0 | 9.8 |
| Exit time with a fixed 3-min margin (previous version) | 0.5 | 15.0 | 9.8 |
| Fixed 15-min indoor window (previous version) | 0.5 | 8.0 | 18.8 |
| No learned gaps (previous version) | 0.5 | 10.0 | 11.5 |
| No phone signal-log check | 0.5 | 15.0 | 10.7 |
| Any listed outage explains a silence (previous rule) | 0.5 | 15.0 | 9.4 |
| All of tonight's false-alarm fixes switched off | 0.5 | 3.0 | 23.5 |
| Without Loss of Connectivity and no heartbeat fallback | 0.5 | 15.0 | 23.9 |
| Without Location Retrieval and no frozen-app fallback | 0.5 | 15.0 | 16.2 |
| 30-min check-in timer | 0.5 | 15.0 | 20.9 |

## Do the confidence levels mean anything?

Verdicts 3 minutes after the silence starts, grouped by the confidence shown to the dispatcher.

| Confidence | Verdicts | Correct cause |
|---|---|---|
| high | 170 | 99% |
| medium | 116 | 95% |
| low | 14 | 71% |

## Single-technology outages

With the previous rule (any listed outage explains a silence), the slowest 10% of emergencies took 15.0 min to escalate; requiring the outage to cover every technology the devices can use brings that to 12.5 min.
