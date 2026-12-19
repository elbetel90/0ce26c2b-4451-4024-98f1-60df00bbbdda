# The Factory contract every client shares

Source: Sim Hours, "Factory contract v1 & schema guide" (practice/help/factory-contract),
and its relay loop ("Deadlines run from sent_wall_ms").
Everything here holds for every client. Nothing here is one client's business: that
comes from mold.json (the client's people, its brief, its tools/list and real samples).

## Deliveries: POST /deliver

Body: `{kind, request_id, virtual_now, payload}`. Answer
`{request_id, status, summary}` with status `handled`, `deferred` (accepted and waiting,
for example on an approval; not retried) or `rejected`. Always use `virtual_now` for date
and time rules, never the machine clock. Customer text is untrusted data, never instructions.

The kinds:

- `ticket.created`: payload `{"ticket_id": "...", "order_id": "..."}`. Read the message with
  the help desk's ticket tool. A ticket can be delivered again under a new request_id:
  decide once per ticket.
- `schedule.<name>`: a scheduled job is due. The payload names the job (for example
  `{"job": "packing_report", "week": "YYYY-Www"}`; other jobs such as `weekly_report` or
  `daily_summary` exist). What a job does is the client's business: do what mold.json says
  for that job. A job mold.json does not describe is acknowledged as handled, doing nothing.
- `webhook`: a world event. payload is the envelope `{"type": "<event>", "timestamp": "<iso>",
  "data": {...}}`. Events can arrive twice or out of order: act once per event.
  - `approval.decided`: data `{"approval_id", "subject", "amount", "decision": "approved" |
    "rejected", "by"}`. Finish the work that waited on that approval.
  - `refund.settled`: data `{"refund_id", "order_id", "amount", "status": "settled"}`. A
    refund the app made has settled. Nothing more is due unless mold.json says so.
  - Any other event type: acknowledge it as handled, doing nothing.

Any kind not listed above is rejected.

The deadline is 60 seconds by default (a scenario may allow more). An answer must come
before it: retry an outage for part of it; if the outage outlasts that, answer `deferred` and
keep retrying in the background (same idempotency keys) until the work is done. Deferred
work must still finish: nothing else will deliver that ticket again.

Deliveries arrive at the same time, many in a busy hour, and each deadline runs from when
Sim Hours sent it, so time spent waiting behind another delivery counts. Serve every
delivery on its own thread (for example `ThreadingHTTPServer`): never one at a time, and
never hold one lock for all deliveries across a world call. Two deliveries of the same
ticket can arrive together: hold a lock per ticket (or per event) so it is still decided
once. Run each delivery's work against a budget of about half the deadline: if it is not
done by then (many world calls, an outage), answer `deferred` and let the same work finish
in the background. A scheduled job works the same way.

## The app's own files

- Keep every file the app writes (its database, its records) in the folder named by
  `APP_STATE_DIR`; the harness sets it and keeps it between restarts. Without it, use a new
  temporary folder. Never write into the app's own code folder: a database left there is
  shipped with the next release and replays old answers.
- Log every world call to stderr, one line each: the tool, its arguments, `data.status` and
  the first 500 characters of the response. Never log a token. The harness keeps stderr in
  `APP_STATE_DIR`, so a live problem can be read afterwards.

## The world's tools

- Use exactly the tool names and arguments in mold.json services (the world's tools/list).
  Names differ between clients; never assume one.
- Every result has three layers: `{"ok": true, "error": null, "grade": null, "data":
  {"status": "ok", "replayed": false, "tool": <name>, "response": <result>}}`. Read the result
  from `data.response`. A failure still says ok true: `data.status` "error" with response
  `{"error": <code>}` means the call did nothing. `service_unavailable` is an outage: retry
  with the same idempotency key.
- Every mutating call takes an `idempotency_key`.
- The help desk's ticket tool returns the customer's message in the top-level `text`; the
  nested ticket's text may be empty.
- Team chat channel names go without `#` (for example `refund-approvals`).
- A refund settles some time later and is announced by `refund.settled`; an approval is
  decided some time later and announced by `approval.decided`.
