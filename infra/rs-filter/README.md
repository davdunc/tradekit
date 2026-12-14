# RS filter on Step Functions (stockability account)

This stack runs the relative-strength-vs-SPY filter across the whole US stock market in the
stockability account. It uses Massive data only. It applies the same rules as `tradekit rsfilter`
and the TradingView "RS Filter vs SPY" script. All three share one implementation,
`src/tradekit/analysis/rs_filter.py`, which `make build` copies into the Lambda package.

## The process

```
EventBridge Scheduler (America/New_York, weekdays)
  09:00  {"mode":"premarket","live":true}     17:30  {"mode":"eod"}
        │
        ▼
 ┌──────────────┐   ┌──────────────────────────┐   ┌──────────┐   ┌─────────┐
 │ PlanSessions │──▶│ FetchMissingSessions(Map)│──▶│ Compute  │──▶│ Publish │──▶ Done
 └──────────────┘   │  FetchDay × N, ≤4 at once│   └──────────┘   └─────────┘
        │           └──────────────────────────┘        │
        └──────────── any failure ─────────────────▶ NotifyFailure ──▶ Failed
```

| Step | What it does | Massive calls |
|---|---|---|
| PlanSessions | Lists the last ~72 weekdays: the 60 sessions the filter needs plus a holiday margin. Returns the ones not yet in S3. | 0 |
| FetchDay (Map) | **Shares falcon-distill's cache.** Reads `grouped/DATE.json.gz` from falcon-actions' DistillBucket. That file holds the raw Massive grouped-daily list and is written each night by distill-evening at 20:00 ET. Only a day that is missing (history older than distill's) is fetched, and it is written back in distill's exact format. | 1 per missing day |
| Compute | Loads the sessions and drops everything that isn't a common stock or ADR. In premarket mode it adds the live whole-market snapshot as "today". Then it runs `compute_rs_filter`. Results go to `results/DATE/MODE.json` and `results/latest.json`. | 1 (snapshot) + about 15 once a day for the stock list |
| Publish | Posts tickers and % values only to Slack, through a webhook kept in Secrets Manager. It is skipped if no webhook is configured. | 0 |
| NotifyFailure | Posts the failed run's error type. It never posts the error message. | 0 |

The first run fetches about 72 days, about 72 requests. After that, each run fetches one new day
plus the snapshot.

### What it never does

- Place orders.
- Write to DynamoDB.
- Post dollar amounts, share counts or account data.
- Log the API key or any request URL.

Its only writes are to its own S3 prefix and to Slack. Output is the same tickers, spreads,
RRS and RVOL as `tradekit rsfilter --json`.

## Deploy

Deploy only with the operator's OK. The schedules start **DISABLED**.

1. Log in to SSO: `aws sso login --profile stockability`
2. **Reuse the existing Massive credentials.** An application in the stockability account
   already holds the Massive API key and the S3 access keys, so this stack creates no secret.
   Pass that secret's name as `MASSIVE_SECRET=<name>`. It works whether the secret is a plain
   string or JSON with `MASSIVE_API_KEY` or `POLYGON_API_KEY`. If the key lives in SSM Parameter
   Store instead, `_api_key()` and the IAM policy need a small change.
3. Look up the managed pandas layer version for Python 3.13 in us-east-2. AWS publishes the ARN as
   `arn:aws:lambda:us-east-2:336392948345:layer:AWSSDKPandas-Python313:<n>`.
4. Deploy:
   `make deploy ARTIFACT_BUCKET=<existing bucket> PANDAS_LAYER=<arn> [SLACK_SECRET=<secret id>]`
5. Run it once by hand: `make run-eod`. Check the execution in the console, then run `make latest`.
   Compare the output with `tradekit rsfilter --json` for the same session.
6. Enable the schedules by redeploying with `ScheduleState=ENABLED`.

## Cost (rough)

- **Runs:** two a day, about 6 Lambda invocations each. Compute takes about 20 s at 2 GB.
- **Storage:** under 1 GB in S3.
- **Total:** pennies a month. The Massive stock plan has no per-call charge, and the job stays far
  under its 10 requests/s self-limit.

## Local checks

`make test` runs `tests/test_rs_filter_infra.py`, which covers:
- plan → fetch → compute against an in-memory S3 and a fake Massive;
- idempotency;
- the holiday handling;
- that no key ever appears in the stored results.
