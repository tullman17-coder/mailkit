---
name: mailkit
description: Monitor and act on mail through a Mailkit engine. Use when the user mentions inbox, unread mail, IMAP, SMTP, Mailkit, invoices in email, or wants a cloud agent to watch mail without a local shell.
---

# Mailkit

Mailkit is a **local email engine**. Mail stays on the user's machine. You talk to it over HTTPS with a Bearer API key.

Required env (user pastes these; never commit them):

- `MAILKIT_BASE` — public or LAN base, no trailing slash (e.g. `https://xxxx.trycloudflare.com`)
- `MAILKIT_TOKEN` — `mk_…` agent key from `mailkit keys add`

```bash
curl -sS -H "Authorization: Bearer $MAILKIT_TOKEN" "$MAILKIT_BASE/v1/health"
curl -sS -H "Authorization: Bearer $MAILKIT_TOKEN" "$MAILKIT_BASE/v1/status"
curl -sS -H "Authorization: Bearer $MAILKIT_TOKEN" "$MAILKIT_BASE/v1/accounts"
curl -sS -H "Authorization: Bearer $MAILKIT_TOKEN" \
  "$MAILKIT_BASE/v1/messages?account=ACCOUNT_ID&mailbox=inbox&unread=true&limit=20"
curl -sS -H "Authorization: Bearer $MAILKIT_TOKEN" \
  "$MAILKIT_BASE/v1/events?limit=20"
```

SSE live feed:

```bash
curl -N -H "Authorization: Bearer $MAILKIT_TOKEN" \
  "$MAILKIT_BASE/v1/events/stream?account=ACCOUNT_ID"
```

Send / reply need a `write` scope key:

```bash
curl -sS -H "Authorization: Bearer $MAILKIT_TOKEN" -H "Content-Type: application/json" \
  -d '{"account":"ACCOUNT_ID","to":["a@b.com"],"subject":"Hi","body":"Hello"}' \
  "$MAILKIT_BASE/v1/send"
```

## Webhooks (no inbound URL required)

The engine can POST `mailkit.event.v1` to a URL you host. Header `X-Mailkit-Signature: sha256=<hex>` is HMAC-SHA256 of the raw body with the webhook secret. Ignore unknown event types.

## Rules

- Prefer `account` → `mailbox` → `message`. Do not invent a unified inbox unless asked (`unified=true`).
- Do not log tokens, passwords, or full message bodies.
- If `/v1/health` works but `/v1/accounts` is 401, the key is wrong or missing `read`.
- If the host is unreachable, the Mac engine or its tunnel is down. A last-seen snapshot may still be on `MAILKIT_RELAY` (Cloudflare Worker) if the user deployed `relay/`. Do not guess mail contents. Live IMAP only works while the Mailkit machine is on.
