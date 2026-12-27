# X Pistol 2.0 — Backend

Phases 1–2 for the multiplayer layer of the X Pistol Chrome extension.
Design **v2**: **no paid X API, no X OAuth anywhere** — the only X touch
is the free oEmbed endpoint, called by the server, only during
registration. PostgreSQL and Redis run as containers on the same server
(`docker-compose.yml`), shared by three app processes: `api`, `realtime`,
`worker`. Every app container runs migrations at startup
(`entrypoint.sh` → `manage.py migrate`, a core-override command that
serializes concurrent migrators with a PostgreSQL advisory lock) and then
collects static files (WhiteNoise serves the Django Admin assets; no
external CDN, no nginx).

## What is implemented

### Phase 1 — Foundation

- **Models** (`core/models.py`):
  `User` (custom Django user for admin/staff — end-user identity is the
  handle-based `XAccount`, not a Django login), `XAccount` (handles stored
  **lowercase** and enforced **case-insensitively unique** at the DB level
  via `UniqueConstraint(Lower("handle"))`), `RegistrationAttempt`
  (proof-of-post code), `RefreshToken` (hashed, rotating, bulk revoke),
  `PendingShot` (idempotency via unique `(sender, client_event_id)`;
  pending → processing → done/dead with `claimed_at` for stale reclaim),
  `ShotEvent` (unique pair, history/unread indexes, `silent` flag),
  `OutboxEvent` (transaction outbox; absence of a row = never pushed),
  `NotificationPreference` (**sound defaults to off**), `Block`, `Mute`,
  `Report`.
- **Worker** (`core/worker.py`, `manage.py worker`), zero X API calls:
  - `claim_pending` — two-step claim inside one transaction:
    `SELECT ... FOR UPDATE SKIP LOCKED` + `UPDATE` to `status='processing'`.
    Row locks persist until COMMIT, so concurrent workers always get a
    clean partition of the queue; a claimed row cannot be re-claimed
    while its worker is alive; rows stuck in `processing` longer than
    `XP_PROCESSING_TIMEOUT_SECONDS` (crashed worker) are reclaimed.
    Portable across PostgreSQL and SQLite (no raw `UPDATE ... RETURNING`).
  - Decision rules, all rejections indistinguishable from outside:
    unregistered target → reject; receiving disabled → reject; blocked →
    reject; **muted → ShotEvent(silent=True) stored but NO OutboxEvent**
    (visible in history/resync, never pushed — but still rate-capped);
    rate caps (30/min per sender, 5/h per pair, 1/day per
    client-announced tweet) → reject. Idempotency is checked **before**
    the caps so a retry never looks like a rejection.
  - `attempts` is incremented exactly once per claim (claim-time,
    `F("attempts") + 1`); the error path never double-counts.
  - Decided rows (accepted or rejected) are **deleted** from
    `core_pending_shot`; accepted shots live on as `ShotEvent`.
- **Django Admin** at `/admin/` (custom user model, all domain models
  registered for abuse review).
- **Realtime stub** (`core/consumers.py`): WebSocket at `ws/v1/events`;
  the real protocol (one-time ticket, ack, resync) is Phase 4.

### Phase 2 — Registration, auth, shot intake

- **Registration** (`POST /v1/register/start`, `POST /v1/register/verify`):
  proof-of-post via a public tweet, checked with
  `GET https://publish.x.com/oembed` (`core/oembed.py`). Flow per the
  Phase 0 report §4.3: start issues a single-use 6-char code (`XP-XXXXXX`)
  bound to the attempt row, TTL 15 min. Verify normalizes the tweet URL
  (`x.com` **or `twitter.com`**, `www.` optional, share-style query
  strings/fragments allowed — host and path must still be the exact tweet
  shape), then checks the author handle **from `author_url`** (either
  domain; never `author_name`, which is a display name) and the **exact
  code of this attempt** in the tweet text (`html` field, tags stripped).
  A different-but-valid `XP-XXXXXX` — e.g. the victim's old verification
  tweet — is rejected, closing the takeover-by-old-tweet hole. oEmbed
  failures degrade cleanly (HTML error pages, unreachable endpoint, bad
  JSON all handled). On success: account created (or refreshed),
  **re-verification revokes every prior session** (handle transfer), app
  tokens issued, code consumed. Throttling is IP-aware and lockout-safe:
  5 attempts/hour per (handle, IP) pair — a stranger burning their own
  budget never blocks the real owner — plus 15 attempts/hour per IP
  across all handles (oEmbed farming guard).
- **Tokens** (`core/tokens.py`, `POST /v1/auth/refresh`,
  `POST /v1/auth/logout`): app-issued, no X OAuth. Access token:
  stateless HMAC-signed `id.exp.sig`, 15-minute TTL. Refresh token:
  256-bit random, stored **only** as sha256 hash, rotated on every
  exchange inside one `select_for_update` transaction — two concurrent
  refreshes of one token can never both succeed; **reuse of a rotated
  token revokes the whole family** (theft response per report §8.2).
  Logout revokes only the presented token (idempotent: 200 for unknown
  or already-revoked tokens); other sessions of the account survive.
- **Shot intake** (`POST /v1/shots`, Bearer auth): validates handle/weapon/
  client_event_id/tweet_id shape, enqueues a `PendingShot` idempotently
  (unique `(sender, client_event_id)`; replays get the same 202) and
  returns **202 with no decision** — the worker decides later and all
  rejections look identical from outside (v2 design). A first-line
  intake cap (30 accepted shots per minute per sender, replays exempt,
  over-cap rows rolled back with 429) protects the queue from floods
  before the worker ever sees them.

### Phase 3 — Notifications, settings, blocks, mutes, reports, retention

- **Notifications / history** (`GET /v1/notifications`,
  `POST /v1/notifications/ack`, `POST /v1/notifications/read`): the
  recipient's own events, newest first, cursor-paginated
  (`?limit=50&before=<id>`, limit clamped to 200), with an unread count
  for the badge. `ack` counts only the caller's own event ids (foreign
  ids silently ignored — no existence oracle); `read` marks own events
  up to an owned cutoff. **tweet_id never appears in any response**
  (report §8.1). Silent (muted-sender) events are history, not pushes:
  listed, never outboxed.
- **Settings** (`GET/PUT /v1/settings`): receiving/notify/overlay/sound,
  lazy row, partial updates keep untouched keys. Defaults: receiving on,
  notify on, overlay on, **sound off** (v2 privacy default). Turning
  receiving off feeds the worker's R2 rejection directly (tested
  end-to-end through the real worker).
- **Blocks / mutes** (`GET/POST/DELETE /v1/blocks`, `/v1/mutes`): keyed
  by handle in the API, stored by account id (a later handle change
  cannot silently unblock). Unregistered handle, self, and malformed
  input are all the same `invalid_handle` (no account enumeration).
  Blocking feeds worker R3 (reject); muting feeds worker R4 (store
  silently, still rate-capped) — both covered by end-to-end tests
  through the real worker.
- **Reports** (`POST /v1/reports`): report an event you RECEIVED (rule
  8.4 — foreign ids are `invalid_event`, indistinguishable from
  nonexistent ones), reason 1–1000 chars, idempotent per
  (reporter, event), capped at 10/hour. Admin shows sender/recipient
  handles for review; tweet_id stays admin-only.
- **Account deletion** (`DELETE /v1/account`): requires the caller's
  live access token; full CASCADE (tokens, sent+received events,
  outbox rows, blocks, mutes, reports, preferences).
- **Retention** (`manage.py retention [--dry-run]`): deletes
  ShotEvents older than `XP_RETENTION_DAYS` (30) and their outbox rows;
  idempotent, safe to run from cron daily.

### Phase 4 — Realtime: WebSocket tickets, push, resync, ack

- **Ticket auth** (`POST /v1/ws/ticket`): single-use, 60s TTL, opaque
  random (only its sha256 is stored). Consumed ATOMICALLY at connect
  (conditional `UPDATE ... WHERE consumed_at IS NULL` under
  `select_for_update`) — a replayed ticket, even racing the first
  connect, loses. Tested live.
- **Consumer** (`ws/v1/events?ticket=...`): on connect the socket joins
  group `acct_<id>`, receives `hello` + `resync` (undelivered own
  events, oldest first, cap 100, plus unread count). Client commands:
  `ack` (mark delivered, max 50 ids, foreign ids silently ignored) and
  `read` (badge reset up to an OWNED cutoff). Server pushes `shot`
  frames. **tweet_id never goes over the wire** (§8.1); every query is
  recipient-scoped (§8.4).
- **Publisher** (worker): `process_shot` registers an `on_commit` hook
  that publishes to the recipient's channel group and stamps
  `OutboxEvent.published_at` — the transaction-outbox pattern from
  §8.5. A crash between commit and publish is rescued by
  `publish_unpublished()` at the top of every worker loop
  (at-least-once; the client dedups by `event_id`).
- Tests drive the REAL websocket stack (`channels` `WebsocketCommunicator`
  through the real ASGI application and channel layer, no consumer
  mocks): hello/resync on connect, ticket reuse rejected, live push
  frame-by-frame, ack/read DB effects, resync-after-reconnect only
  undelivered, own-vs-foreign scoping, protocol error codes, publisher
  rescue path.

### Tests

`core/tests/` — **114 tests**, zero skipped, identical suite on SQLite and
PostgreSQL:
- `test_phase1.py` (29): health/meta, model constraints, CI-unique
  handles, sound default, token revocation, idempotency, every worker
  decision rule (including muted-still-rate-capped and
  attempts-counted-once), queue cleanup, and two-worker claim partition
  tests via `TransactionTestCase` (real commit semantics on BOTH
  backends — nothing is skipped on SQLite).
- `test_phase2.py` (33): full registration flow (success, wrong author,
  missing code, bad URL shapes, expired code, pair + per-IP throttles,
  stranger-cannot-lockout, **takeover-by-old-tweet regression**,
  re-verification session revocation), token roundtrip/tamper/expiry/
  reuse-detection/**threaded concurrent rotation race** (exactly one
  winner)/logout (per-token revoke + idempotent), shot intake (202,
  idempotent replay, validation, auth required, **intake rate cap with
  replay exemption**, end-to-end intake→worker delivery).
- `test_oembed.py` (11): URL normalization (share URLs, twitter.com,
  author_url on either domain) and defensive response parsing against
  recorded live shapes, plus the client-level **exact-code regression**
  (a different valid XP-XXXXXX in the tweet must not verify).
- `test_phase3.py` (28): notifications (own-events-only privacy, no
  tweet_id in payloads, cursor pagination, unread/read, ack scoping,
  silent events in history), settings (defaults, partial update,
  receiving-off → worker R2 end-to-end), blocks/mutes (cycles,
  idempotency, own-lists-only, identical invalid_handle, worker R3/R4
  end-to-end including muted-still-capped), reports (idempotent,
  privacy-identical invalid_event, reason validation, 10/hour cap),
  account deletion (full cascade, token death, access-token-only),
  retention command (dry-run, purge, outbox cascade).
- `test_phase4.py` (14): realtime protocol on the real ASGI stack —
  ticket issue (hash-only storage), atomic single-use consumption,
  expired-ticket rejection, connect/hello/resync, ticket reuse
  rejected, no-ticket/garbage rejected, live `shot` push frame,
  ack/read with DB verification, resync-after-reconnect
  (undelivered-only), ack/read scoping to own events (§8.4), protocol
  error codes, publisher published_at stamping, orphan rescue
  (`publish_unpublished`), and worker `on_commit` push through the
  real channel layer, silent ping heartbeat.

Ops demos shipped in `backend/scripts/`:
- `two_worker_race.py` — two real worker **processes** racing on one
  PostgreSQL queue: 60 shots → 30/30 split, 0 double-claims, 0 errors,
  queue fully drained (PASS).
- `concurrent_migrate_demo.py` — three `migrate` processes starting
  simultaneously (api/realtime/worker containers): the advisory lock
  serializes them; first applies, others no-op cleanly (PASS).
- `live_registration_drill.py` — one real registration attempt against
  the LIVE `publish.x.com/oembed` endpoint (real code issued, real tweet
  fetched through our client, verify correctly rejected because the
  live tweet does not contain the fresh code).

## Extension popup (minimal login)

`extension/` (at the repo root, next to `backend/`) holds the minimal
MV3 popup for Phase 2: registration (handle → code → tweet URL),
automatic access-token refresh (rotating the refresh token on every
use), and logout. Tokens live only in `chrome.storage.local`. Load it
via `chrome://extensions` → Load unpacked. Point `API_BASE` in
`extension/popup.js` at your backend before use.

## Phase 5 — Browser extension (complete)

`extension/` — Chrome MV3, no build step:

- **background.js (service worker)**: token session with proactive
  refresh (rotation + reuse detection = session death, mirroring the
  backend); WebSocket client — one-time ticket per connect (§8.5),
  25s ping heartbeat, exponential backoff reconnect (1s→5min),
  resync handling with `ack` after processing and client-side dedup
  by `event_id` (at-least-once); chrome.notifications for incoming
  shots (sender + weapon only — no tweet link, §8.1); unread badge;
  message hub for popup and content script (all authed API calls
  flow through the worker so tokens never leave it).
- **content.js / content.css**: weapon toolbar (🔫💥🎯🔨) injected on
  each tweet article on x.com/twitter.com — a click sends
  `POST /v1/shots` via the worker (always 202; the server decides
  silently, the client shows nothing about the decision); on an
  incoming `xp-shot` push: full-screen shatter effect, screen shake,
  HUD toast, then `read` is marked. Handle/tweet id are read from the
  DOM at click time and never stored.
- **popup**: registration (proof-of-post), shot history with
  mark-read-on-open, notification preferences (receiving / notify /
  overlay / sound), block & mute management, logout (revokes the
  refresh token server-side).

Setup: `chrome://extensions` → Developer mode → Load unpacked →
`extension/`. The backend URL defaults to
`http://localhost:8000` (see `API_BASE`/`WS_BASE` at the top of
`background.js` / `popup.js`; change both for a deployment).

## Not implemented yet (by design)

Nothing — all five phases of the Phase 0 report are implemented:
backend (1-4) and extension (5). Production hardening items
(deployment, domain, HTTPS/WSS, Redis-backed channel layer in
docker-compose) are operational tasks, not missing features.

## Running

```bash
# with Docker (api :8000, realtime :8001, worker, postgres, redis)
# entrypoint.sh runs migrate (advisory-locked) + collectstatic in every
# app container before starting the process.
export DJANGO_SECRET_KEY=change-me
docker compose up --build

# create the first admin user
docker compose exec api python manage.py createsuperuser

# local dev without Docker (SQLite + in-memory channel layer)
pip install -r requirements.txt
python manage.py migrate
python manage.py runserver          # or: daphne -b 0.0.0.0 -p 8000 xpistol.asgi:application
python manage.py worker             # shot-processing loop (--once for one batch)
```

## Testing

```bash
python manage.py test core          # 114 tests on SQLite, none skipped

# on PostgreSQL (any 16.x; set PG* or DATABASE_URL):
PGHOST=… PGPORT=… PGDATABASE=… PGUSER=… PGPASSWORD=… \
  python manage.py test core        # the same 114 tests, none skipped
```

## Conventions worth knowing

- All sender-visible rejections are indistinguishable from each other
  (the intake returns 202 before any decision).
- `tweet_id` on shots is **client-announced**, used only for rate capping
  and internal abuse review; tweet ownership is never verified and tweet
  links never appear in notifications (v2 design decision).
- Handles are stored lowercase; uniqueness is enforced case-insensitively
  at the database level (X handles are case-preserving,
  case-insensitively unique — same rule).
- A muted sender's shots are stored silently (`silent=True`, no outbox
  row): the recipient can see them in history, but nothing is ever
  pushed. Muted senders still consume rate budget like everyone else.
- Registration codes are bound to the attempt row, single-use, 15-minute
  lived; the oEmbed call happens only on the server, only in the verify
  step, with a short timeout.
