# Registry validation wrapper and ticket #5823

Python 3.11+. Everything runs offline against the local mock provider.

## Run

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
export PYTHONDONTWRITEBYTECODE=1

uvicorn provider.mock_provider:app --port 9000                            # terminal 1: mock provider
PROVIDER_URL=http://127.0.0.1:9000 uvicorn wrapper.app:app --port 8001    # terminal 2: new wrapper
PROVIDER_URL=http://127.0.0.1:9000 uvicorn service.app:app --port 8000    # terminal 3: fixed current service
pytest                                                                     # all tests, no servers needed
SERVICE_APP=service.app_original pytest tests/test_service_regression.py  # same tests against the original service
```

Try the modes: `curl -XPOST localhost:9000/_mode/slow` (also `ratelimit`, `malformed`, `outage`, `flaky`, `normal`).

## Layout

| Path | What |
|---|---|
| `wrapper/app.py` | Parts 1 and 4: `POST /v1/validate`, `GET /v1/billing`, retries, budget, circuit breaker |
| `service/app.py`, `service/app_original.py` | Part 3: the fixed service and the untouched original |
| `tests/test_wrapper.py`, `tests/test_wrapper_reliability.py` | wrapper tests (API rows, replays, in-flight, retries, breaker) |
| `tests/test_service_regression.py` | one or more regression tests per root cause |
| `docs/` | `RCA.md`, `CUSTOMER_REPLY.md`, `API.md`, `AI_USE.md`, `STUCK_LOG.md` |

## Part 3 regression tests: before and after

Each root cause in `docs/RCA.md` has tests that **fail on the original service and pass on the fix**.

| Root cause | Tests | Original | Fixed |
|---|---|---|---|
| 1. Provider stalls or is unreachable | `test_provider_timeout_is_a_504_and_not_charged`, `test_provider_unreachable_is_a_502` | fail | pass |
| 2. LLP payload shape crashes the parser | `test_llp_answer_is_read`, `test_unreadable_answer_is_a_502_not_a_crash` | fail | pass |
| 3. Charged on crashes and provider failures | `test_provider_failure_is_not_charged`, `test_unreadable_answer_is_not_charged`, `test_provider_errors_map_to_envelope_codes` | fail | pass |
| 4. `X-Submission-Id` ignored | `test_retry_with_same_submission_id_is_free`, `test_submission_id_with_other_body_conflicts`, `test_duplicate_while_first_is_in_flight_waits_and_replays` | fail | pass |
| 4b. Input normalised once, errors in the envelope | `test_registration_number_is_normalised_once`, `test_bad_requests_are_400_envelopes` | fail | pass |
| 5. Personal data in logs | `test_logs_hold_no_personal_data` | fail | pass |
| Guards (already true before) | `test_charge_log_matches_billed_flag`, `test_submission_ids_are_per_org` | pass | pass |

Before, on the original service (`SERVICE_APP=service.app_original pytest tests/test_service_regression.py -rA`):

```
PASSED test_charge_log_matches_billed_flag
PASSED test_submission_ids_are_per_org
FAILED test_llp_answer_is_read
FAILED test_unreadable_answer_is_a_502_not_a_crash
FAILED test_provider_failure_is_not_charged
FAILED test_unreadable_answer_is_not_charged
FAILED test_provider_errors_map_to_envelope_codes
FAILED test_retry_with_same_submission_id_is_free
FAILED test_submission_id_with_other_body_conflicts
FAILED test_registration_number_is_normalised_once
FAILED test_bad_requests_are_400_envelopes
FAILED test_duplicate_while_first_is_in_flight_waits_and_replays
FAILED test_provider_timeout_is_a_504_and_not_charged
FAILED test_provider_unreachable_is_a_502
FAILED test_logs_hold_no_personal_data
13 failed, 2 passed in 2.89s
```

After, on the fixed service (`pytest tests/test_service_regression.py`):

```
15 passed in 2.37s
```

Whole suite on the fixed code: `64 passed in 10.53s`.

## Design decisions and assumptions

- **Dedupe value sent to the provider:** a fresh `X-Call-Id` per request, reused only across retries inside that request. The provider's keys are account-wide and it also replays failures, so a key derived from the customer's submission id could cross customers or freeze a failure. Our own cache handles replays.
- **Retries:** only connection errors, provider 5xx and truncated JSON, up to 3 attempts. Never a timeout (may already be billed), a throttle (billed), or a definite answer. See `docs/API.md`.
- **Time limits:** 3.5 s per attempt, 11 s per request, the last attempt trimmed to what remains.
- **Breaker:** 3 consecutive unavailable requests open it for 30 s, then one probe. Throttles and definite failures never open it. An unexpected crash during the probe is counted as a failure, so the breaker cannot get stuck half-open.
- **Provider `FAILED` codes:** `E117` is a 400, `E388` and HTTP 429 a 429, `E214` and anything else a 502. None are billed; the provider only bills `DONE` and throttles.
- **Provider shapes:** the provider sends two entity shapes (LLPs differ); both are parsed and the wrapper always returns `YYYY-MM-DD`.
- **Errors are not remembered, only successes** (found and `NO_MATCH`).
- **Assumptions:** the 02:02 to 02:14 outage is provider maintenance (an HTML 503, one service start line, no restarts); the LLP shape change is permanent. Both need confirming with the provider.
- **`/charge-log`:** a missing `X-Org-Id` now returns the 400 `MALFORMED_REQUEST` envelope (the brief accepts this) because the validation handler is global.
- **Repo visibility:** public, as the covering email asks (the brief says private).

## Real time spent

About 4 hours in total, including my own review and re-testing of every commit. The first draft was written with an AI assistant (see `docs/AI_USE.md`).

## What is left

- State (replay cache, charges, breaker) is in memory and per process. With several workers it needs a shared store, for example a database table with a unique `(org, submission id)` key. The in-code `shortcut:` comments mark each place.
- `Retry-After` is not passed on in the 429; the envelope helper has no header support.
- 404 and 405 pages are still FastAPI's default, not the envelope.
- Credit amounts and the maintenance window in `docs/CUSTOMER_REPLY.md` need confirmation by support and the provider.
- Timeouts are tested with `httpx.MockTransport` and a fake clock, not a real slow server. I also checked `slow` mode by hand: the service returns `REGISTRY_TIMEOUT` after about 3.5 s and charges nothing.
