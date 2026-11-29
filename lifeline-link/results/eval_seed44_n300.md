# Lifeline Link — simulated evaluation (runs=300, seed=44)

All figures are from the simulator with synthetic crews. They are not field results.

| Metric | Lifeline Link | 30-min check-in timer |
|---|---|---|
| False escalations per 100 non-emergency silences | 9.4 | 17.5 |
| Emergencies missed in window | 0 / 66 | 0 / 66 |
| Time to escalate, median (min) | 1.0 | 8.0 |
| Time to escalate, p90 (min) | 12.5 | 29.5 |
| Correct cause 3 min after silence | 93% | n/a (no cause) |
| Cases flagged for human review at +3 min (low confidence) | 6% | n/a |

## By true cause

| True cause | n | Correct at +3 min | Ours escalated | Baseline escalated |
|---|---|---|---|---|
| DEAD_ZONE | 82 | 80 | 10 | 0 |
| INDOOR | 33 | 33 | 7 | 0 |
| NETWORK_OUTAGE | 31 | 31 | 0 | 23 |
| DEVICE_FAULT | 30 | 30 | 0 | 12 |
| CARRIER_FAILOVER | 35 | 35 | 0 | 0 |
| INCIDENT | 26 | 18 | 26 | 26 |
| DURESS_IN_GAP | 24 | 22 | 24 | 24 |
| DURESS_INDOOR | 16 | 16 | 16 | 16 |
| APP_FAULT | 23 | 15 | 5 | 6 |

## Ablation: each Telstra API switched off

| Without | Correct at +3 min | Human review at +3 min | False esc. /100 | Missed | Median time to escalate |
|---|---|---|---|---|---|
| (all four on) | 93% | 6% | 9.4 | 0 | 1.0 |
| availability | 93% | 6% | 19.2 | 0 | 1.0 |
| loss_of_connectivity | 93% | 8% | 12.4 | 0 | 1.5 |
| location_retrieval | 88% | 10% | 9.4 | 0 | 1.0 |
| location_verification | 93% | 19% | 9.4 | 0 | 1.0 |

## Duress in a blackspot or indoors: what each improvement adds

Time from the duress press to escalation, over 40 duress incidents. The check-in timer only gets duress the existing ways: the radio emergency button over GWN, or queued on the device it was pressed on.

| Design | Median (min) | Slowest 10% (min) | False alarms /100 (all incidents) |
|---|---|---|---|
| Lifeline Link, all improvements | 0.5 | 7.0 | 9.4 |
| Without phone-to-MDT relay | 2.0 | 10.0 | 9.4 |
| Without satellite text | 0.5 | 8.0 | 9.4 |
| Queue only (no relay, no satellite) | 2.0 | 10.0 | 9.4 |
| Fixed gap length instead of exit time | 0.5 | 7.0 | 11.5 |
| Exit time with a fixed 3-min margin (previous version) | 0.5 | 7.0 | 10.3 |
| Fixed 15-min indoor window (previous version) | 0.5 | 6.0 | 16.7 |
| No learned gaps (previous version) | 0.5 | 7.0 | 10.3 |
| No phone signal-log check | 0.5 | 7.0 | 12.8 |
| Any listed outage explains a silence (previous rule) | 0.5 | 7.0 | 9.4 |
| All of tonight's false-alarm fixes switched off | 0.5 | 6.0 | 23.9 |
| Without Loss of Connectivity and no heartbeat fallback | 0.5 | 7.0 | 19.2 |
| Without Location Retrieval and no frozen-app fallback | 0.5 | 7.0 | 17.1 |
| 30-min check-in timer | 4.0 | 10.0 | 17.5 |

## Do the confidence levels mean anything?

Verdicts 3 minutes after the silence starts, grouped by the confidence shown to the dispatcher.

| Confidence | Verdicts | Correct cause |
|---|---|---|
| high | 169 | 98% |
| medium | 112 | 93% |
| low | 19 | 58% |

## Single-technology outages

With the previous rule (any listed outage explains a silence), the slowest 10% of emergencies took 12.5 min to escalate; requiring the outage to cover every technology the devices can use brings that to 12.5 min.
