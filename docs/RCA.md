# RCA: Ticket #5823, Sorrel Capital nightly batch (Thu 26 and Fri 27 Nov 2026)

Audience: engineering. Source: `support/service.log` (521 lines, 95 `/screen` calls), `service/app.py`, `provider/PROVIDER_DOCS.md`.
Log times are the service's local time. Registration numbers are masked here; the log holds them in full (see cause 5).

## Summary

The customer saw "server errors at night" and 44 charges for 18 businesses. Both are true and have **four causes, only one of which is the nightly window**:

1. A nightly provider outage (about 02:02 to 02:14) that no one handles.
2. A provider payload change for LLP entities that crashes our parser (HTTP 500).
3. We charge the customer on every path, including crashes and provider failures.
4. We ignore `X-Submission-Id`, so each customer retry is a new lookup and a new charge.

A fifth finding (5) is a privacy defect in our logs.

## Timeline

| When | Event | Evidence |
|---|---|---|
| Wed 25 Nov 18:32 | Service v2.9.4 starts. It is the only start line in the log, so no restart or maintenance on our side. | log line 1 |
| Thu 26 Nov, daytime | LLP lookups still return the old shape and succeed. Last good LLP answer: 14:59:07 (`BFL-243`). | `EntityName` / `IncorpDate` in `source_reply` |
| Thu 02:04:39 to 02:14:04 | Provider returns HTML 503 `Service Unavailable`. 10 calls fail, 2 submissions (`SRL-7323`, `SRL-7326`), each tried 5 times. | log lines 30 to 60 |
| Thu 02:34 | `SRL-7332` (`...PC777`): provider answers `FAILED E214`. We charge 5 times. | log lines 65 to 74 |
| Fri 01:03:58 | First LLP lookup after the change: provider now sends `entity_name`, `incorp_date` (ISO), `entity_status`. We crash with `KeyError: 'EntityName'` at `service/app.py:63`, after booking the charge. | log lines 132 to 140 |
| Fri 01:03 to 03:37 | 6 LLP submissions fail the same way, 5 attempts each. | `SRL-7424, 7430, 7436, 7448, 7457, 7469` |
| Fri 02:02:52 to 02:13:30 | Same 503 window as Thursday: `SRL-7442`, `SRL-7445`, 10 failed calls. | log lines 279 to 309 |
| Fri 02:35 | `SRL-7451` (`...PC777`) hits `E214` again, charged 5 times. | log lines 354 to 372 |
| Fri daytime | `org_brightferry` hits the same two defects (`BFL-245`, `-248` LLP; `BFL-247` E214). | 3 more charges |
| Sat 28 Nov 11:40 | Ticket received. | `support/ticket.md` |

## Impact

| | Calls | Businesses | Charged | Should have been charged |
|---|---|---|---|---|
| Sorrel, Thu night | 28 | 16 | 18 (INR 108) | 13 (INR 78) |
| Sorrel, Fri night | 54 | 18 | 44 (INR 264) | 9 (INR 54) |
| BrightFerry, Thu and Fri daytime | 13 | 13 | 13 (INR 78) | 10 (INR 60) |
| **Total** | **95** | | **75 (INR 450)** | **32 (INR 192)** |

- **Wrongly charged: 43 checks, INR 258** (Sorrel 40 checks, INR 240; BrightFerry 3 checks, INR 18).
- The customer's "44 charged for 18 businesses" reproduces exactly: 9 good lookups plus 5 attempts for each of 6 LLP businesses (30) and 1 `E214` business (5).
- Friday night: 9 of 18 businesses failed (6 LLP, 2 outage, 1 `E214`). Thursday night: 3 of 16.
- Upstream cost to us: 64 `DONE` answers for about 40 distinct businesses, so about 24 duplicate billable provider lookups, because we send no `X-Call-Id`.
- The 503 window itself billed nothing, in either direction.

## Root causes

### 1. Nightly provider outage with no handling (the part the customer saw as "your servers go down")
- All 20 HTTP 503 answers (10 per night) fall between 02:02 and 02:14, two nights running. Nothing else in the log fails at that hour, and our service did not restart. The 503 body is the provider's HTML page (log line 31), so this is upstream.
- Our code (`service/app.py:46,49-50`) turns any non-200 into `REGISTRY_FAILURE`, not billed. That is the right billing answer, but the customer gets a generic 502 and no hint it is temporary.
- The customer retries 5 times, 1.3 to 1.8 s apart (about 7 s in total), against a window of about 12 minutes, so every submission that starts in the window fails all 5 attempts.
- We have no retry, fail-fast or "try again later" signal, and the client has a 45 s timeout (`app.py:19`).

### 2. Provider changed the LLP payload; our parser assumes one shape
- Until Thu 14:59 an LLP answer looks like `{"EntityName", "IncorpDate": "17/03/2017", "EntityStatus"}`. From Fri 01:03:58 it is `{"entity_name", "incorp_date": "2012-03-17", "entity_status"}` (log line 133). Private and public companies are unchanged.
- `app.py:63-64` reads `entity["EntityName"]`, `["IncorpDate"]`, `["EntityStatus"]`. Result: `KeyError: 'EntityName'` (32 times, e.g. log lines 135 to 139). Nothing catches it, so the customer gets a plain HTTP 500, not our envelope.
- All 32 HTTP 500s are LLP numbers. 100% of LLP lookups after the change failed.
- The docs excerpt only shows the old shape; the change was not announced.

### 3. Charging is decoupled from the outcome
- `app.py:67-68`: `finally: book_charge(...)` runs for every request that gets a provider answer with HTTP 200, whatever happens next.
- On the crash path (cause 2) we are charged after `charge_booked` (line 134) and before the 500 (line 140): 32 of 32 failed calls charged.
- On `state: FAILED` (`app.py:53-54`) we return `source_fault(billed=True)`: a 502 that says `billed: true`. The provider does not bill `FAILED` answers either. 11 of 11 `E214` calls charged (INR 66).
- `E214` ("Duplicate submission detected") is deterministic for these numbers (`...PC777`): both nights and daytime, so retrying can never help.
- The brief's rule is "charge exactly when `billed` is true". Here `billed` and the ledger do not agree, and neither agrees with the outcome.

### 4. No idempotency: `X-Submission-Id` is logged, never used
- `app.py:43-44` logs it; nothing reads it again. Each retry is a fresh lookup (no `X-Call-Id`), a fresh provider bill and a fresh charge.
- `SRL-7430`: 5 requests, 5 `charge_booked` lines (log lines 181 to 219), INR 30 for one business that never got an answer.
- With causes 2 and 3 this multiplies the damage by 5: 44 charges for 18 businesses.

### 5. Privacy defect (found on the way; not in the ticket)
`app.py:43-44` and `47-48` log the full registration number, the director's name and the raw provider body for every call. This breaks our own logging rule and is a risk for the customer's data.

## Fix plan (Part 3, `service/app.py`; implemented in the commits that follow)
- Parse both entity shapes, and any other unusable answer becomes `REGISTRY_FAILURE` 502 `billed: false`. Never an exception.
- Charge once, at the end, only for found or `NO_MATCH`. The envelope `billed` and the ledger now agree.
- Honour `X-Submission-Id`: a repeat of a success is a replay (`replayed: true`, `billed: false`, no charge, no provider call). A different body returns 409. A concurrent duplicate waits for the first. Errors are not remembered.
- Send a fresh `X-Call-Id` per request; keys are account-wide at the provider.
- Normalise the registration number once; validate headers and body into the 400 envelope.
- Log masked registration numbers, org and submission id only. No director name, no raw body.
- Shorter provider timeout and a `REGISTRY_TIMEOUT` outcome. `/screen` keeps its response shape (`incorporated_on` stays `DD/MM/YYYY`).
- One regression test per cause, each failing on `service/app_original.py`.

## Preventing a repeat
1. Contract tests per entity type, plus an alert when a provider answer fails to parse (parse failures page us; they never bill).
2. A billing invariant test: no charge unless `billed` is true, and no more than one charge per (org, submission id).
3. Tell the customer the nightly window and give them the retry guidance (see `docs/CUSTOMER_REPLY.md`). Ask the provider to confirm the window and the LLP change, and about `E214` on `...PC777`.
4. Circuit breaker and retry policy in the new wrapper (Part 4): fail fast with `REGISTRY_DOWN` instead of five slow failures.
5. Credit the 43 wrong charges (INR 258): 40 for Sorrel, 3 for BrightFerry. Confirm the provider side before settling.

## Assumptions and open questions
- I treat the 02:02 to 02:14 window as provider maintenance. The log shows an HTML 503 from the provider, not why; I have not confirmed it with them.
- I assume the LLP shape change is deliberate and permanent. If they roll it back we still parse both.
- Sorrel's batch is only seen at night; I assume that is the only time they call, as the ticket says.
