# Wave 3 lane "delivery": notes for the documentation writer

Branch `wave3/delivery`. Four items: a 24-hour default message lifetime, `notices --text --cooldown`,
`seat_ownership` in `capabilities` with a session-privacy test, and verified hook recipes.
Everything below was captured from this branch; nothing here touched a live mailbox.

## 1. Default message lifetime is now 24 hours

**User-facing behaviour.** A message sent without a lifetime now expires after 86,400 seconds (24 hours) instead
of 3,600 (one hour). 86,400 is also the maximum, so the default is "as long as allowed". An explicit lifetime is
validated exactly as before: greater than zero, finite, at most 86,400.

**Why.** On the owner's previous bridge 91 messages expired unacknowledged in one day: the reader's next turn came
later than the one-hour lifetime. Expiry only stops a message from being claimed or started; retention still
retires a never-claimed body 24 hours after it expires, as before.

**One place.** `agent-huddle send --ttl` and the MCP `huddle_send` `ttl` argument now default to "omitted"
(`None`). The store's `send` applies 86,400 when it receives `None`. The CLI, the MCP adapter and any later
remote client therefore get the default from the store, not from their own copy of a number.

```text
$ agent-huddle --root ./mailbox send --project demo --sender builder --recipient reviewer --id review-001 --body "please review"
{"project": "demo", "message_id": "review-001", "sender": "builder", "recipient": "reviewer", "reply_to": null, "body": "please review", "created_at": 1796047110.046646, "expires_at": 1796133510.046646, "state": "queued", "updated_at": 1796047110.046646, "expired": false}
exit=0

$ agent-huddle --root ./mailbox send --project demo --sender builder --recipient reviewer --id review-002 --body "x" --ttl 86401
{"error": "ttl must be greater than zero and at most 86400"}      (stderr)
exit=2

$ agent-huddle send --help
  --ttl TTL             seconds until the message expires (default and
                        maximum: 86400)
```

(`expires_at - created_at` = 86400 in the first receipt.)

**Documents outside this lane that still say one hour (not edited here):**
- `README.md:74`: "TTL (default one hour; maximum 24 hours) is never refreshed on retry." Should read
  "TTL (default and maximum 24 hours) ...".

`bootstrap.py`'s self-test sends without `--ttl` and assumes nothing about the lifetime, so it needed no change.
`tests/test_mcp_server.py:229` passes an explicit `ttl=3600` to the store; it is an explicit value, not the
default, and is outside this lane's region, so it stays.

**Tests.** `tests/test_huddle.py::test_send_defaults_to_24_hours_from_the_store_and_keeps_explicit_bounds`
(CLI default, explicit 86400 and 60, refusals of 0, -1, nan, inf, 86401, the store's own default for
`ttl=None`, the help text) and
`tests/test_mcp_server.py::test_send_without_ttl_gets_the_store_default_and_explicit_bounds_hold`.
The `send` test helper no longer passes `--ttl 3600`, so every other CLI test now runs on the default.
