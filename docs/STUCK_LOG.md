# Stuck log

## 1. Reconciling "44 charges for 18 businesses"
- **Trying to do:** explain the customer's number, not only list errors.
- **Tried, in order:** counted charges per day (too coarse); grepped the two example submission ids (five attempts each, but no total); parsed every call into a record and grouped by (org, submission id).
- **Unstuck:** the grouping gave 9 good lookups, plus 5 attempts for each of 6 LLP businesses and 1 `E214` business: 9 + 35 = 44.
- **Next:** ask the provider for its own usage report to compare our duplicate lookups.

## 2. Whether a timeout can be retried
- **Trying to do:** a retry policy that cannot bill anyone twice.
- **Tried:** retry everything under a new `X-Call-Id` (the docs say to do this after a timeout); then retry under the same id.
- **Unstuck:** the docs store a key only after the answer is delivered, so a timed-out lookup may already be billed and a new key bills it again. A retry cannot be proven safe, so a timeout returns `REGISTRY_TIMEOUT` with no retry. Connection errors, 5xx and truncated answers are retried under one key.
- **Next:** measure with the provider how often timed-out lookups were billed.

## 3. A breaker that passed every test but could get stuck
- **Trying to do:** review the Part 4 code before committing it.
- **Tried, in order:** read it (looked right); ran the suite (64 green); crashed the probe after the provider answered (breaker closed fine, no bug); crashed it before any answer.
- **Unstuck:** the last one left the half-open probe flag set, so every later request returned `REGISTRY_DOWN` forever. Any unexpected error now counts as a failure, and a test that failed first covers it.
- **Next:** a test that runs concurrent probes against the real server.
