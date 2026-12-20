# Registry validation API

Check that a company exists by its 15 character registration number. All endpoints are JSON over HTTPS.

## Authentication and headers

| Header | Required | Meaning |
|---|---|---|
| `X-Org-Id` | yes | Your organisation id. |
| `X-Submission-Id` | no, but send it | Your id for one logical check. Use the same value on every retry of that check. |

## `POST /v1/validate`

Request:

```json
{"registration_number": "27BRKN2014PC481", "purpose": "vendor onboarding"}
```

- `registration_number` is trimmed and uppercased, then must be 2 digits, 4 letters, 4 digits, 2 letters, 3 digits.
- `purpose` is optional free text. It is never sent anywhere and never returned.

Response, always in this envelope (`replayed` appears only on a replay):

```json
{"status": "success", "error_code": null, "message": "Company found.", "billed": true,
 "data": {"registration_number_masked": "27**********481",
          "entity_name": "QUORVIN TEXTILES PRIVATE LIMITED",
          "incorporated_on": "2014-03-17", "entity_status": "LIVE"}}
```

A well formed number with no company returns `error_code: "NO_MATCH"`, `data: null`, HTTP 200, billed.

### Error codes

| `error_code` | HTTP | `billed` | When | What to do |
|---|---|---|---|---|
| `null` | 200 | true | Company found | |
| `NO_MATCH` | 200 | true | Number is valid but no such company | |
| `MALFORMED_REQUEST` | 400 | false | Missing `X-Org-Id`, missing or invalid body, bad number format, or the registry rejects the number | Fix the request. Do not retry unchanged. |
| `SUBMISSION_CONFLICT` | 409 | false | Same `X-Submission-Id` used with a different body | Use a new id for a new check. |
| `REGISTRY_THROTTLED` | 429 | false | Too many requests | Slow down, retry after a minute or more. |
| `REGISTRY_FAILURE` | 502 | false | The registry failed or answered unusably | Retry later with the same submission id. If one number always fails, contact support. |
| `REGISTRY_TIMEOUT` | 504 | false | The registry did not answer in time | Retry later with the same submission id. |
| `REGISTRY_DOWN` | 503 | false | The registry is unavailable and we did not call it | Retry in about a minute. |

Every error, including a missing header or a malformed body, uses this envelope.

## Billing

- A check costs **INR 6.00**. You are charged exactly when `billed` is `true`: a found company or `NO_MATCH`. Errors are never charged.
- `GET /v1/billing` (header `X-Org-Id`) lists your charges. It is plain JSON, not the envelope:

```json
{"org_id": "org_demo", "currency": "INR", "total": "12.00",
 "charges": [{"submission_id": "s-1", "error_code": null, "amount": "6.00"},
             {"submission_id": null, "error_code": "NO_MATCH", "amount": "6.00"}]}
```

## Retries and idempotency

- The key is `(X-Org-Id, X-Submission-Id)`. Other customers' ids never collide with yours.
- Repeating a **successful** check with the same id and the same body returns the original result with `"billed": false` and `"replayed": true`. You are not charged again.
- Errors are not remembered: a repeat after an error is a fresh attempt that can succeed and is charged only if it succeeds.
- If you send the same id while the first request is still running, the second waits and returns the first result as a replay: one charge in total.
- Request validation runs first, so an invalid repeat gets the 400, not a replay.
- Retry guidance for your client: reuse the submission id, back off for minutes (not seconds) on 502/503/504, and never retry 400 or 409.

## What we do for you (retry policy, for your engineers)

| Situation | What we do | Why |
|---|---|---|
| Registry connection error, 5xx, or truncated answer | Retry up to 3 attempts in total, 0.3 s then 0.6 s apart, always under the same dedupe key | Safe: the registry bills only completed lookups, and the same key returns the first answer instead of billing again |
| Registry does not answer within 3.5 s | Give up, `REGISTRY_TIMEOUT`, no retry | It may have served and billed the lookup; a retry could bill twice |
| Throttled (`429`) | Return `REGISTRY_THROTTLED`, no retry | The registry bills every throttled request |
| Definite answer or rejection (found, no match, rejected number, unusable) | Return it, no retry | Retrying cannot change it |
| Whole request | Never longer than 11 s | Total budget; the last attempt gets only what is left |
| 3 requests in a row find the registry unavailable (timeout, connection error, 5xx) | Stop calling it for 30 s and return `REGISTRY_DOWN` immediately | Fail fast instead of making every customer wait. After 30 s one request probes; success closes the breaker, failure reopens it |
