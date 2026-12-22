# 18 — Agent Observability

Every WhatsApp message becomes one **trace**: a timeline of what the agent decided, what it
looked up, what it asked Gemini, which guards ran, and how long the patient waited. **Metrics**
cover the trends across messages, and the scheduler. Both use OpenTelemetry, so the backend is a
configuration choice, not a code change.

It answers the questions the logs couldn't:

| Question | Where to look |
|---|---|
| Why was that reply slow? | The trace. Each wait is its own span or attribute. |
| Did the user get a real answer or an apology? | `app.degraded_reason` on the turn |
| Which tool did the model choose? | `app.route.intent` where `app.route.decided_by = model` |
| Why was the answer vague? | `app.tool.result_count` = 0 means nothing on file, not a bad model |
| How often did keywords cover for Gemini? | Turns with `app.route.decided_by = fallback` |
| How often do the medication guards fire? | `app.guardrail.checks` where outcome is `blocked` |
| Did SOS reach someone, with no LLM involved? | `app.sos.outcome`, and no `gemini.call` span in the trace |
| Is the scheduler still alive? | `app.job.last_success` going stale |

---

## 18.1 Turning it on

Nothing is exported until an endpoint is set. The app behaves the same either way.

### Traces → Langfuse

Langfuse understands LLM calls natively: tokens, cost, conversations.

1. Create a project at <https://cloud.langfuse.com> (EU) or <https://us.cloud.langfuse.com> (US).
   Under **Settings → API Keys**, create a key pair (`pk-lf-…`, `sk-lf-…`).
2. Encode the pair:
   ```bash
   printf '%s' 'pk-lf-…:sk-lf-…' | base64 | tr -d '\n'
   ```
3. In Railway → `api` service → **Variables**, add these (use the `us.` host for a US project):
   ```
   OTEL_EXPORTER_OTLP_ENDPOINT=https://cloud.langfuse.com/api/public/otel
   OTEL_EXPORTER_OTLP_HEADERS=Authorization=Basic <encoded>,x-langfuse-ingestion-version=4
   ```
4. Redeploy. The startup log should contain `telemetry_configured` with `"traces": true`.
5. Send three messages: something open-ended, then `what medicine do I take`, then `help`.
   **`help` alerts the real emergency contact unless `DEMO_MODE=true`.**
6. In Langfuse → **Traces**, the first should contain a Gemini generation; the other two should
   not. If nothing arrives, look for `Failed to export` in the Railway log. `401` means the
   header is wrong.

### Metrics → Grafana Cloud (optional)

Langfuse accepts metrics but throws them away, so they need their own destination.

1. In Grafana Cloud, open your stack → **OpenTelemetry → Configure**, and generate a token. It
   shows an endpoint and an `Authorization=Basic …` header.
2. Add to Railway. This endpoint is the **full** URL, including `/v1/metrics`:
   ```
   OTEL_EXPORTER_OTLP_METRICS_ENDPOINT=https://otlp-gateway-<zone>.grafana.net/otlp/v1/metrics
   OTEL_EXPORTER_OTLP_METRICS_HEADERS=Authorization=Basic <token>
   ```

To send both to Grafana, use its base URL (ending `/otlp`) as `OTEL_EXPORTER_OTLP_ENDPOINT` and
leave the metrics pair empty.

### Locally

Set `OTEL_EXPORTER_OTLP_ENDPOINT=http://observability:4318` in `.env`, then:

```bash
docker compose --profile observability up
```

Grafana is at <http://localhost:3000> (admin / admin) → Explore → Tempo.

---

## 18.2 What a trace looks like

From a local run with Gemini and Twilio faked, so the **shape** is real but the timings are not:

```
webhook twilio.inbound                     30 ms   outcome=accepted
└─ invoke_agent dementia-assistant        948 ms   intent=get_schedule  decided_by=model  steps=2
   ├─ outbound.typing_indicator           201 ms   (alongside the steps below)
   ├─ gemini.call                         414 ms   rate_limit_wait_ms=0
   │  └─ generate_content gemini-flash…   404 ms   asks for get_schedule
   ├─ execute_tool get_schedule             4 ms   outcome=returned  result_count=0
   ├─ gemini.call                         406 ms   rate_limit_wait_ms=0
   │  └─ generate_content gemini-flash…   401 ms   in=900 out=200 (180 of it thinking)
   ├─ guardrail unlisted_medication         0 ms   passed
   └─ outbound.send                       100 ms   throttle_wait_ms=0
```

**Where a slow reply hides.** Two waits are self-imposed and looked like "Gemini is slow" before:

- `app.gemini.rate_limit_wait_ms` — our own 8-requests-per-minute limiter, shared by **all**
  users. Once it is empty, each call queues for up to ~7.5 s.
- `app.outbound.throttle_wait_ms` — the 3-second gap between sends. A voice reply is two sends.

`outbound.typing_indicator` is not one of them. It runs alongside the reply and may end after it.

`gen_ai.usage.reasoning.output_tokens` is a third: thinking tokens the patient waits for and
nobody reads. `ai_usage.output_tokens` in Postgres does not include them, so it undercounts.

---

## 18.3 Rules for changing it

All of it lives in `app/core/telemetry.py`; nothing else imports the OpenTelemetry SDK.

- **DATA-2 is enforced, not requested.** Span attributes are an allowlist and an unknown key is
  dropped. Exceptions record a class and numeric code (`ClientError.429`), never their text,
  because that often quotes the message. Prompts and replies are never exported. That gives up
  the replay-the-prompt view most LLM tools lead with, deliberately: this is a patient's data.
- **No auto-instrumentation packages.** They capture URLs (including OAuth codes), SQL and
  prompts by default.
- **It cannot break a reply.** Recording helpers swallow their own errors and export runs on a
  background thread. `test_sos_still_works_when_telemetry_is_broken` holds that line for SAFETY-2.
- **New scheduler job?** Decorate it with `@telemetry.observed_job("<job id>")`; a test fails if
  you forget. Jobs get metrics, not traces — `flush_outbound_queue` alone runs ~518,000 times a
  month, and Langfuse bills per span. Note that "success" means *didn't crash*:
  `sync_all_gmail` catches per-account errors itself.
- **New tool?** Nothing to do: the agent loop traces every one. Its arguments and results are not
  recorded, because they can hold what the patient said. A new deterministic branch does need
  `telemetry.record_intent(...)`, or it shows as `unrouted`.
- **No user ids on metrics.** Each distinct value becomes a new time series.

User UUIDs and Twilio message SIDs do reach the backend, so it is a data processor. Fine for
synthetic data; a real deployment needs an agreement with the vendor, or self-hosted Langfuse.

## 18.4 Alerts worth having

In Grafana, where dots become underscores and units are appended:

| Alert | Query |
|---|---|
| Scheduler died | `time() - max by (app_job_name) (app_job_last_success_seconds{app_job_name="fire_due_reminders"}) > 300` |
| SOS reached nobody | `increase(app_sos_triggers_total{app_sos_outcome=~"send_failed\|no_contacts"}[5m]) > 0` |
| Users getting apologies | `sum(rate(app_turn_duration_seconds_count{app_degraded_reason!="none",app_route_decided_by!="fallback"}[15m])) / sum(rate(app_turn_duration_seconds_count[15m])) > 0.1` |

The first two are the ones that matter: both fail silently, and both can hurt someone. On the
first, set Grafana's **No data** state to *Alerting*. If the whole app is down there is no metric
to compare, and that is exactly when it needs to fire.

## 18.5 Not built

**Answer quality.** `scripts/eval_routing.py` measures whether the right tool is chosen. Nothing yet
measures whether what the model *writes* is good: right language, short sentences, no advice.
