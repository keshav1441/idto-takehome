Subject: Re: Ticket #5823, registry check errors and charges

Hi,

Thank you for the detailed report. You were right on both counts, and the errors were not caused by maintenance on our servers.

What happened
- On both nights our data source was unavailable from about 02:00 to 02:15. Checks in that window failed and were not charged.
- On Friday the data source changed how it describes LLPs. Our service could not read it, so LLP checks failed yet were charged, as were a few other failed checks. Each of your retries was charged again, which is how 18 businesses showed 44 charges.

What we did
- We fixed our service. LLP checks work, failed checks are never charged, and a repeat with the same submission id returns the first answer at no cost.
- We are crediting INR 240 for the 40 checks that should not have been charged.

What to change on your side
- Keep sending the same submission id on every retry.
- Wait a few minutes between retries, not one second.
- Start the batch after 02:30, or re-run failures from 02:00 to 02:15.

Sorry for the trouble.

Support team
