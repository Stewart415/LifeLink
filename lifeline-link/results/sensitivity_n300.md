# Sensitivity check (300 incidents x seeds 42, 43, 44, mean)

One assumption changed at a time. All figures are simulated.

| Assumption | Setting | False alarms /100: ours | timer | Median min to escalate: ours | timer | Slowest 10%: ours | timer | Ahead on false alarms and speed? |
|---|---|---|---|---|---|---|---|---|
| Baseline assumptions | 30-min timer, 80% fade in, 3-min satellite, on-scene as assumed | 9.8 | 19.5 | 1.0 | 13.0 | 13.3 | 29.5 | yes |
| Check-in timer | 20 min | 9.8 | 38.5 | 1.0 | 12.7 | 13.3 | 19.5 | yes |
| Check-in timer | 45 min | 9.8 | 6.1 | 1.0 | 13.0 | 13.3 | 44.5 | NO |
| Blackspots that fade in | 60% | 10.1 | 19.5 | 1.0 | 13.0 | 13.3 | 29.5 | yes |
| Blackspots that fade in | 95% | 9.6 | 19.5 | 1.0 | 13.0 | 13.3 | 29.5 | yes |
| Satellite text delay | 1 min | 9.8 | 19.5 | 1.0 | 13.0 | 13.3 | 29.5 | yes |
| Satellite text delay | 6 min | 9.8 | 19.5 | 1.0 | 13.0 | 13.3 | 29.5 | yes |
| Real on-scene times | 25% shorter | 5.5 | 19.6 | 1.0 | 10.0 | 13.3 | 29.5 | yes |
| Real on-scene times | 25% longer | 13.4 | 19.8 | 1.0 | 16.2 | 13.3 | 29.5 | yes |
