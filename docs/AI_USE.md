# AI use

I used an AI coding assistant for most of the typing: the wrapper, the service fix, the tests and first drafts of the documents. I then reviewed the code myself, and rebuilt the history in this repo one commit at a time: for each commit I read the diff, ran the tests, fixed what I found, and only then committed. The commit times show that review pass, not the time of the first working draft.

## Prompts that mattered most
1. "Read the brief and the starter pack, and check I can create the repo on my personal account. Never use the work account." Fixed the account and visibility question before any code. The brief says private, the email says public.
2. "Commit as you go, never everything at once, and push at the end of each Part." Gave the history one commit per feature or root cause.
3. "Parse `support/service.log` into one record per call and group by (org, submission id)." Turned 521 log lines into numbers I could check against the ticket (44 charges, 18 businesses).
4. "For each root cause, write a regression test that fails on `app_original.py` on a behaviour assertion." Gave the before/after table in the README.
5. "Review each commit properly before committing it, and I'll review alongside." Found the three real problems below.

## Where the AI was wrong or risky, and how it was caught
- **Circuit breaker could wedge.** If the single half-open probe crashed before the provider answered, every later request returned `REGISTRY_DOWN` forever. The suite passed; I only saw it by injecting a crash in the transport. Fixed, with a test that fails first.
- **A patch silently did not apply**, so my "after" check ran on unfixed code. I noticed because slow mode took 14 s and still charged. I applied the patch and reran.
- **A check script reported correct code as broken** (an empty body hid the JSON), which I found by rerunning it with a fixed helper.
- **Documents overstated.** The RCA described the fix as done before it existed, and the customer reply said "not maintenance on our side" (the log only shows an upstream 503) and was 214 words against a 200 limit.
- **Missing coverage.** The service had no in-flight duplicate test; I added one.

## What I did not delegate
- Whether to promise the customer a credit and a window. Those are company decisions, so the reply is a draft for support to confirm.
- Judging each root cause against a log line or a line of code.
- The final read of every line before the call, and the real time I spent.
