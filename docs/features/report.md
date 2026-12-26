# Cost report

```bash
gulliver report                                  # markdown, the last 30 days
gulliver report --format html -o costs.html      # one file for a browser, light and dark, no scripts
gulliver --json report --days 7
```

It reads the local ledger and receipts and runs no SQL. Money that did not go through Gulliver is not in it.

| Part | What it says | How sure |
|---|---|---|
| Spent | per agent, kind, day and query | measured; queries that were stopped half-way are `assumed`, at their estimate |
| Today | when `day_usd` runs out at the pace of the last hour | a straight line, nothing more |
| Next 30 days | a value and a 95% range from the days so far | only after 5 complete days; assumes no growth |
| Rewrites that were used | cost before and after, times the number of runs | `measured` when the original ran too, else `estimated` with the accuracy of that estimate |
| Stopped before running | what the gate refused and that did not run later | estimated, and not called a saving: the query may have been needed |
| How good the predictions were | how often the real value was inside the predicted range | measured, see also `gulliver calibration` |

A rewrite counts only when Gulliver offered it as "same rows" and it was then really run. When it turned out more
expensive, the report shows the loss.
