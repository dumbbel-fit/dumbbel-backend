# PingMe × DUMBBEL.fit: integration guide

DUMBBEL gives PingMe a **verified gym identity** and **live gym presence** for members who opt in. PingMe uses
them for Live Floor (chat with the people training at your gym right now), "met at the gym" connections and
real-world presence status. Members' phone numbers never leave DUMBBEL.

Everything is off until these are set on the DUMBBEL API (Cloud Run env vars):

| Variable | What it is |
|---|---|
| `PINGME_URL` | PingMe web app base, e.g. `https://pingme.app`. Members are sent to `{PINGME_URL}/sso?token=…` |
| `PINGME_SECRET` | Shared secret (32+ random chars). Signs login tokens and events; also PingMe's API key for calls to DUMBBEL |
| `PINGME_WEBHOOK_URL` | Optional. PingMe endpoint that receives check-in / opt-out events |

When they are unset, nothing is sent, the API returns `{"enabled": false}`, and the app hides the Live Floor card.

## 1. Member consent
A member sees "Join Live Floor" on the check-in success screen. The first tap shows what is shared; "Agree & open"
calls `POST /v1/me/pingme/opt-in`. They can stop any time (Profile → Share with PingMe, or
`POST /v1/me/pingme/opt-out`). Deleting the DUMBBEL account also stops sharing.

What PingMe receives: a pseudonymous member ref, name, photo, gender (if set), the gyms they hold an active plan at,
and check-in times. **Never** the phone number, payments, dues, food or health data.

## 2. Login hand-off (`/sso?token=…`)
DUMBBEL opens `{PINGME_URL}/sso?token=<JWT>`. Verify it on PingMe's **server**:

- Algorithm `HS256`, key `PINGME_SECRET`, `iss = "dumbbel.fit"`, `aud = "pingme"`. Valid for 5 minutes.
- Reject anything that fails verification. Use each token once (remember `sub` + `iat` for 5 minutes).

```json
{
  "iss": "dumbbel.fit", "aud": "pingme", "iat": 1764770000, "exp": 1764770300,
  "sub": "a91cda7811c792d093b56aea9646d617",
  "name": "Asha Rao", "photo": "https://…signed-url…", "gender": "female", "verified": true,
  "gyms": [{"id": "01a2…", "name": "Iron Republic Fitness", "city": "Hyderabad", "area": "Kondapur"}],
  "inside": {"gym": {"id": "01a2…", "name": "Iron Republic Fitness", "city": "Hyderabad", "area": "Kondapur"},
             "since": "2026-12-03T13:32:00Z", "until": "2026-12-03T14:47:00Z"},
  "to": "floor", "gym_id": "01a2…"
}
```

- `sub` is the member's permanent PingMe identity from DUMBBEL. It is stable, but it is not DUMBBEL's user id and can't be reversed.
- `inside` is `null` when they aren't at a gym now. `until` is the gym's usual session length after check-in.
- `to: "floor"` means open that gym's Live Floor straight away.
- `photo` is a signed URL valid for 24 hours. Copy the image if you need it longer.

## 3. Events from DUMBBEL (`POST PINGME_WEBHOOK_URL`)
These are sent only for opted-in members. Headers:

- `X-Dumbbel-Timestamp`: unix seconds.
- `X-Dumbbel-Signature`: `sha256=` + hex HMAC-SHA256 of `"{timestamp}.{raw body}"` with `PINGME_SECRET`.

Verify the signature over the raw bytes, and reject timestamps older than 5 minutes. Reply 2xx quickly. DUMBBEL
retries up to 3 times on 5xx or network errors, and doesn't retry 4xx. Events can arrive twice, so treat
`member` + `at` as the dedupe key.

```json
{"type": "checkin", "member": "a91c…", "gym": {"id": "01a2…", "name": "…", "city": "…", "area": "…"},
 "at": "2026-12-03T13:32:00Z", "until": "2026-12-03T14:47:00Z"}
```
```json
{"type": "opt_out", "member": "a91c…", "at": "2026-12-03T15:00:00Z"}
```
On `opt_out`, remove the member from Live Floor and stop showing their presence. Whether PingMe keeps or deletes
the member's PingMe account and chats is PingMe's own policy, but tell the member.

## 4. Presence API (PingMe → DUMBBEL)
`GET /v1/pingme/gyms/{gymId}/present` with header `X-PingMe-Key: <PINGME_SECRET>` (call it server-side only).

```json
{"gym": {"id": "01a2…", "name": "…", "city": "…", "area": "…"}, "training_now": 14,
 "members": [{"member": "a91c…", "name": "Asha Rao", "photo": "…", "gender": "female",
              "since": "2026-12-03T13:32:00Z", "until": "2026-12-03T14:47:00Z"}]}
```
`training_now` counts everyone inside, including people who never opted in. It's a number only.
`members` lists only opted-in members. Use this to fill a Live Floor when it opens. After that, keep it current from the events.

## 5. Safety rules PingMe should keep
- Live Floor is only for members currently inside (`until` hasn't passed). Remove them when it expires.
- "Met at the gym" requests only between two people who were inside the same gym at overlapping times.
- Offer block and report from day one. Consider a women-only floor using `gender`.
- Never ask members for their phone number inside PingMe, since not sharing it is the point.

Tested by `tests/pingme_e2e.py` (opt-in, token contents, events only for opted-in members, signatures, presence
API auth, opt-out).
