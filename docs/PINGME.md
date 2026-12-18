# PingMe inside DUMBBEL.fit — Backend & Frontend Integration Guide

PingMe is built directly into the DUMBBEL backend as a **check-in-gated 1-to-1 gym messaging** feature.

## Core Rules
1. **Check-in gated (same gym only):**
   - A member is considered **checked in** for the gym's session window (`avg_session_min`, default **75 minutes**) after a successful check-in (`POST /v1/me/checkin`, staff QR scan, or manual check-in).
   - Only a currently checked-in member can view the gym's **Live Floor** (`/v1/me/pingme/floor`), open a new DM, or send messages.
   - **Both** sender and recipient must be currently checked in at the **same gym** to exchange messages.
2. **Automatic on check-in (opt-out anytime):**
   - `user.pingme_visible` defaults to `true`, so checked-in members appear automatically.
   - Any member can hide/opt out anytime via `PATCH /v1/me/pingme/settings` (`{"visible": false}`) or `PATCH /v1/me` (`{"pingme_visible": false}`).
   - Hidden members do not appear on the floor and cannot browse/send until they turn visibility back on.
3. **Session expiry (read-only history):**
   - As soon as either member's check-in window ends, sending locks immediately (`403 PINGME_SESSION_EXPIRED` or `403 PINGME_PEER_LEFT`).
   - Past threads and messages remain **read-only** (`can_send: false`, `lock_reason: "checkin_required" | "peer_left"`) and automatically unlock the next time both members check in together.
4. **Privacy & Safety:**
   - **Phone numbers, emails, dues, and plan financials are never returned** by any PingMe endpoint.
   - Full block/unblock and report endpoints included from day one.
   - Gym owners can optionally toggle `settings.pingme_enabled` (`true` by default).

---

## Check-in Response Hook (`POST /v1/me/checkin`)
When a member checks in successfully, the response now includes a `pingme` object so the check-in celebration screen can immediately display the PingMe CTA:

```json
{
  "result": "success",
  "pingme": {
    "available": true,
    "visible": true,
    "gym_id": "01a2...",
    "until": "2026-12-18T13:37:00Z",
    "remaining_sec": 4500,
    "people_here": 5
  }
}
```

---

## REST Endpoints (all require `Authorization: Bearer <access_token>`)

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/v1/me/pingme/status` | Returns `{visible, inside, unread_count, active_thread_count}` |
| `PATCH` | `/v1/me/pingme/settings` | Body `{"visible": true \| false}` |
| `GET` | `/v1/me/pingme/floor` | Checked-in members at your current gym (`?gym_id=` optional). Returns `403 PINGME_CHECKIN_REQUIRED` if not checked in. |
| `GET` | `/v1/me/pingme/threads` | Your 1-to-1 DM threads (`?gym_id=` optional). Always accessible (read-only when expired). |
| `POST` | `/v1/me/pingme/threads` | Body `{"member_id": "...", "gym_id": "..."}` — open or get a 1-to-1 DM with someone currently checked in at the same gym. |
| `GET` | `/v1/me/pingme/threads/{threadId}/messages` | Messages in chronological order (`?before=<iso>&after=<iso>&limit=50`) + live `thread.can_send` & `thread.lock_reason`. |
| `POST` | `/v1/me/pingme/threads/{threadId}/messages` | Body `{"body": "...", "client_id": "..."}` — send a message (1–2000 chars, rate-limited 30/min). |
| `POST` | `/v1/me/pingme/threads/{threadId}/read` | Mark thread read (`204`). |
| `DELETE` | `/v1/me/pingme/messages/{messageId}` | Unsend/delete your own message (`204`). |
| `GET` | `/v1/me/pingme/blocks` | List members you've blocked. |
| `POST` | `/v1/me/pingme/blocks` | Body `{"member_id": "..."}` — block a member. |
| `DELETE` | `/v1/me/pingme/blocks/{memberId}` | Unblock a member (`204`). |
| `POST` | `/v1/me/pingme/reports` | Body `{"member_id": "...", "reason": "harassment\|spam\|inappropriate\|fake_profile\|other", "note": "...", "thread_id": "...", "message_id": "...", "block": true}`. |

### Lock Reasons (`thread.lock_reason`) & Error Codes
- `checkin_required` / `PINGME_CHECKIN_REQUIRED` / `PINGME_SESSION_EXPIRED` → Show *"Check in at {gym} to chat"*.
- `peer_left` / `PINGME_PEER_LEFT` → Show *"{name} isn't at the gym right now · Read-only"*.
- `hidden` / `PINGME_HIDDEN` → Show *"Turn on PingMe visibility to chat"*.
- `blocked` / `PINGME_BLOCKED` → Hide composer; show blocked state.
- `gym_disabled` / `PINGME_DISABLED` → PingMe is turned off by this gym.

---

## Real-Time WebSocket (`/v1/me/pingme/ws`)
Connect with the member's existing DUMBBEL access token:
```
wss://<api-host>/v1/me/pingme/ws?token=<access_token>
```

### Server → Client Events
- `{"type": "connected", "user_id": "..."}`
- `{"type": "pong", "at": "..."}`
- `{"type": "message.new", "thread_id": "...", "gym_id": "...", "message": {...}}`
- `{"type": "message.deleted", "thread_id": "...", "message_id": "..."}`
- `{"type": "typing", "thread_id": "...", "member_id": "...", "is_typing": true}`
- `{"type": "thread.read", "thread_id": "...", "reader_member_id": "...", "read_at": "..."}`

### Client → Server Events
- `{"type": "ping"}`
- `{"type": "typing", "thread_id": "...", "is_typing": true}`
- `{"type": "thread.read", "thread_id": "..."}`

If a recipient is offline on WebSocket, an Expo push notification is automatically enqueued with `data: {"type": "pingme_message", "thread_id": "...", "gym_id": "...", "sender_member_id": "..."}`.
