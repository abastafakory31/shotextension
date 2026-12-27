"""Django Ninja API: /v1.

Phase 1: health + meta.
Phase 2: registration (proof-of-post via oEmbed), token auth
(refresh rotation + reuse detection), shot intake (202 + idempotency).

Design v2 rules baked in (Phase 0 report + addendum):
- no X OAuth, no paid X API — oEmbed is the only X touch, only during
  registration, only from the server;
- ALL shot rejections are indistinguishable from outside: intake returns
  202 before any decision, the worker decides later;
- tweet_id is client-announced; used for rate capping and abuse review
  only, never shown to clients;
- registration attempts are throttled per handle+IP (5/hour) so oEmbed
  cannot be spammed.
"""
import re
import secrets
import string

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from ninja import NinjaAPI, Schema
from ninja.security import HttpBearer

from core import oembed, tokens
from core.models import (
    Block,
    Mute,
    NotificationPreference,
    PendingShot,
    RefreshToken,
    RegistrationAttempt,
    Report,
    ShotEvent,
    XAccount,
    WsTicket,
)

api = NinjaAPI(title="X Pistol 2.0 API", version="0.2.0")

HANDLE_RE = re.compile(r"^[A-Za-z0-9_]{1,15}$")
WEAPONS = {"pistol", "shotgun", "sniper", "hammer"}
CLIENT_EVENT_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
CODE_ALPHABET = string.ascii_uppercase + string.digits


# --- auth -------------------------------------------------------------------

class BearerAuth(HttpBearer):
    def authenticate(self, request, token):
        account_id = tokens.verify_access_token(token)
        if account_id is None:
            return None
        return XAccount.objects.filter(id=account_id).first()


# --- schemas ------------------------------------------------------------------

class HandleIn(Schema):
    handle: str


class VerifyIn(Schema):
    attempt_id: int
    tweet_url: str


class RefreshIn(Schema):
    refresh_token: str


class ShotIn(Schema):
    client_event_id: str
    target_handle: str
    weapon: str
    tweet_id: str = ""


class PrefsIn(Schema):
    receiving_enabled: bool = None
    notify: bool = None
    overlay: bool = None
    sound: bool = None


class HandleActionIn(Schema):
    handle: str


class ReportIn(Schema):
    event_id: int
    reason: str


class AckIn(Schema):
    event_ids: list[int]


class ReadIn(Schema):
    up_to_event_id: int


# --- meta ---------------------------------------------------------------------

@api.get("/health", tags=["meta"])
def health(request):
    """Liveness probe. Deliberately touches the database so a dead DB fails it."""
    from django.db import connection
    with connection.cursor() as cursor:
        cursor.execute("SELECT 1")
    return {"status": "ok"}


@api.get("/meta", tags=["meta"])
def meta(request):
    return {
        "service": "xpistol-backend",
        "version": "0.2.0",
        "design": "v2",  # no X API, no X OAuth; registration via oEmbed proof
        "weapons": ["pistol", "shotgun", "sniper", "hammer"],
        "limits": {
            "shot_rate_per_minute": settings.XP_SHOT_RATE_PER_MINUTE,
            "shot_rate_per_hour_pair": settings.XP_SHOT_RATE_PER_HOUR_PAIR,
            "shot_per_tweet_per_day": settings.XP_SHOT_PER_TWEET_PER_DAY,
            "retention_days": settings.XP_RETENTION_DAYS,
        },
    }


# --- registration (Phase 2) ---------------------------------------------------

def _client_ip(request):
    return request.META.get("REMOTE_ADDR", "") or "unknown"


def _throttled(handle, ip, now):
    """Registration throttle (report 4.3), IP-aware and lockout-safe.

    - 5 attempts/hour per (handle, IP) pair: the same person cannot spam
      their own handle, but a stranger from another IP cannot lock the
      handle out for its real owner (their pair count is independent).
    - 15 attempts/hour per IP across ALL handles: one machine cannot
      crawl the oEmbed endpoint through many handles.
    """
    hour_ago = now - timezone.timedelta(hours=1)
    by_pair = RegistrationAttempt.objects.filter(
        handle=handle, ip=ip, issued_at__gte=hour_ago
    ).count()
    if by_pair >= settings.XP_REG_MAX_ATTEMPTS_PER_HOUR:
        return True
    by_ip = RegistrationAttempt.objects.filter(ip=ip, issued_at__gte=hour_ago).count()
    if by_ip >= settings.XP_REG_MAX_STARTS_PER_IP_PER_HOUR:
        return True
    return False


@api.post("/register/start", tags=["registration"])
def register_start(request, payload: HandleIn):
    """Step 1: client submits their handle; we issue a proof code.

    The code is bound to THIS attempt row (not just the handle), is
    single-use and expires after XP_REG_CODE_TTL_MINUTES.
    """
    handle = payload.handle.strip().lstrip("@")
    if not HANDLE_RE.match(handle):
        return api.create_response(request, {"error": "invalid_handle"}, status=400)
    handle = handle.lower()
    now = timezone.now()
    ip = _client_ip(request)

    if _throttled(handle, ip, now):
        return api.create_response(request, {"error": "too_many_attempts"}, status=429)

    attempt = RegistrationAttempt.objects.create(
        handle=handle,
        ip=ip,
        code=f"XP-{secrets_token()}",
        expires_at=now + timezone.timedelta(minutes=settings.XP_REG_CODE_TTL_MINUTES),
    )
    return {
        "attempt_id": attempt.id,
        "handle": handle,
        "code": attempt.code,
        "expires_at": attempt.expires_at,
        # Suggested tweet text (fixed sentence + code, report §10).
        "instructions": f"verifying my XP Pistol account: {attempt.code}",
    }


def secrets_token():
    # 6 chars from 36^6 (~2.1e9) — single-use, 15-minute-lived, throttled.
    return "".join(secrets.choice(CODE_ALPHABET) for _ in range(6))


@api.post("/register/verify", tags=["registration"])
def register_verify(request, payload: VerifyIn):
    """Step 2: client posts the tweet URL; we check it via oEmbed.

    Verifications: URL shape, attempt alive (issued, unexpired,
    unconsumed), author handle == attempt handle (from author_url, never
    author_name), proof code present in tweet text. On success: account
    is created/refreshed, old sessions revoked (handle transfer), app
    tokens issued, code consumed.
    """
    attempt = RegistrationAttempt.objects.filter(
        id=payload.attempt_id, status="issued"
    ).first()
    if attempt is None:
        return api.create_response(request, {"error": "invalid_attempt"}, status=400)
    if attempt.is_expired:
        attempt.status = "expired"
        attempt.save(update_fields=["status"])
        return api.create_response(request, {"error": "code_expired"}, status=400)

    canonical = oembed.normalize_tweet_url(payload.tweet_url)
    if canonical is None:
        return api.create_response(request, {"error": "invalid_tweet_url"}, status=400)

    ok, detail = oembed.check_tweet(canonical, attempt.code)
    if not ok:
        _fail_attempt(attempt)
        return api.create_response(request, {"error": f"verification_failed:{detail}"}, status=400)
    if detail != attempt.handle:  # author handle from author_url
        _fail_attempt(attempt)
        return api.create_response(request, {"error": "wrong_author"}, status=400)

    with transaction.atomic():
        account, _ = XAccount.objects.get_or_create(handle=attempt.handle)
        had_sessions = account.refresh_tokens.filter(revoked_at__isnull=True).exists()
        if had_sessions:
            # Handle re-verification: transfer to the new owner, kill old sessions.
            RefreshToken.revoke_all(account)
        account.verified_at = timezone.now()
        account.save(update_fields=["verified_at"])
        attempt.status = "verified"
        attempt.consumed_at = timezone.now()
        attempt.tweet_url = canonical
        attempt.save(update_fields=["status", "consumed_at", "tweet_url"])
        refresh_raw = tokens.issue_refresh_token(account)
        access = tokens.issue_access_token(account.id)

    return {
        "handle": account.handle,
        "access_token": access,
        "refresh_token": refresh_raw,
        "access_expires_in": tokens.ACCESS_TTL_SECONDS,
        "previous_sessions_revoked": had_sessions,
    }


def _fail_attempt(attempt):
    """Count the failure; after the hourly budget the attempt exhausts."""
    attempt.status = "exhausted"
    attempt.save(update_fields=["status"])


@api.post("/auth/refresh", tags=["auth"])
def auth_refresh(request, payload: RefreshIn):
    """Rotate refresh token -> new access + refresh pair.

    Reuse of an already-rotated token revokes the whole family (theft
    response per report 8.2). Rotation is atomic (select_for_update):
    two concurrent refreshes with one token — one wins, the other trips
    the reuse detection.
    """
    result = tokens.rotate_refresh_token(payload.refresh_token)
    if result[0] is None:
        return api.create_response(request, {"error": result[1]}, status=401)
    account, access, new_refresh = result
    return {
        "handle": account.handle,
        "access_token": access,
        "refresh_token": new_refresh,
        "access_expires_in": tokens.ACCESS_TTL_SECONDS,
    }


@api.post("/auth/logout", tags=["auth"])
def auth_logout(request, payload: RefreshIn):
    """Revoke one refresh token (this device's session) by presenting it.

    Logout needs the refresh token itself (not the access token) so a
    stolen access token alone cannot kill the victim's session. Revoking
    an already-revoked token is a no-op that still returns 200 — logout
    must be idempotent.
    """
    tokens.revoke_refresh_token(payload.refresh_token)
    return {"status": "logged_out"}


# --- shots (Phase 2) ----------------------------------------------------------------

def _intake_rate_capped(sender, client_event_id):
    """First line of defense at intake: 30 accepted shots per minute per
    sender. Replays of an already-accepted client_event_id are exempt
    (idempotency must never 429). The worker's caps stay as before.
    Called AFTER the new row was created in this transaction, so the
    just-created row is excluded from the count: cap rows of history
    means this one is over the cap."""
    minute_ago = timezone.now() - timezone.timedelta(minutes=1)
    others = PendingShot.objects.filter(
        sender=sender, received_at__gte=minute_ago
    ).exclude(client_event_id=client_event_id).count()
    return others >= settings.XP_SHOT_RATE_PER_MINUTE


@api.post("/shots", tags=["shots"], auth=BearerAuth())
def post_shot(request, payload: ShotIn):
    """Shot intake: validate shape + idempotency, enqueue, return 202.

    NO decision is made here (v2): the worker decides later and every
    rejection is indistinguishable. tweet_id is client-announced, kept
    for rate capping and abuse review only. A per-minute intake cap
    (30/min, replays exempt) protects the queue from floods.
    """
    account = request.auth
    target = payload.target_handle.strip().lstrip("@").lower()
    if not HANDLE_RE.match(target):
        return api.create_response(request, {"error": "invalid_target_handle"}, status=400)
    if payload.weapon not in WEAPONS:
        return api.create_response(request, {"error": "invalid_weapon"}, status=400)
    if not CLIENT_EVENT_RE.match(payload.client_event_id):
        return api.create_response(request, {"error": "invalid_client_event_id"}, status=400)
    if payload.tweet_id and not payload.tweet_id.isdigit():
        return api.create_response(request, {"error": "invalid_tweet_id"}, status=400)

    with transaction.atomic():
        _, created = PendingShot.objects.get_or_create(
            sender=account,
            client_event_id=payload.client_event_id,
            defaults={
                "target_handle": target,
                "weapon": payload.weapon,
                "tweet_id": payload.tweet_id,
            },
        )
        if created and _intake_rate_capped(account, payload.client_event_id):
            # Roll back: the flood never entered the queue.
            transaction.set_rollback(True)
            return api.create_response(request, {"error": "rate_limited"}, status=429)
    # Same response for a fresh shot and a replayed one (idempotency).
    return api.create_response(request, {"status": "accepted"}, status=202)


# --- notifications / history (Phase 3) ------------------------------------------
#
# Privacy rule 8.4: every query is scoped to request.auth — a guessed id
# can never surface someone else's event. tweet_id never leaves the
# server (report 8.1: no tweet link in notifications or history).


def _event_row(event):
    """Client shape of a ShotEvent. tweet_id is deliberately absent."""
    return {
        "event_id": event.id,
        "sender_handle": event.sender.handle,
        "weapon": event.weapon,
        "silent": event.silent,
        "created_at": event.created_at,
        "read": event.read_at is not None,
    }


@api.get("/notifications", tags=["notifications"], auth=BearerAuth())
def list_notifications(request, limit: int = 50, before: int = None):
    """Own events, newest first, cursor-paginated (id < before).

    `limit` is clamped to 200; `before` is an event id cursor. Includes
    silent (muted-sender) events — they are history, not pushes."""
    limit = max(1, min(limit, 200))
    qs = ShotEvent.objects.filter(recipient=request.auth).order_by("-id")
    if before is not None:
        qs = qs.filter(id__lt=before)
    events = list(qs[: limit + 1][: limit])
    return {
        "events": [_event_row(e) for e in events],
        "unread": ShotEvent.objects.filter(
            recipient=request.auth, read_at__isnull=True
        ).count(),
        "next_before": events[-1].id if len(events) == limit else None,
    }


@api.post("/notifications/ack", tags=["notifications"], auth=BearerAuth())
def ack_notifications(request, payload: AckIn):
    """Ack channel delivery (WebSocket resync bookkeeping).

    Only ids of the caller's own events count; foreign ids are ignored
    (silently) — ack must never leak whether an id exists."""
    own = ShotEvent.objects.filter(
        recipient=request.auth, id__in=payload.event_ids
    ).values_list("id", flat=True)
    return {"acked": len(set(own))}


@api.post("/notifications/read", tags=["notifications"], auth=BearerAuth())
def mark_read(request, payload: ReadIn):
    """Mark own events up to AND including up_to_event_id as read.

    The cutoff must belong to the caller (rule 8.4); otherwise 400
    without touching anything."""
    own = ShotEvent.objects.filter(recipient=request.auth, id=payload.up_to_event_id).exists()
    if not own:
        return api.create_response(request, {"error": "invalid_event"}, status=400)
    updated = ShotEvent.objects.filter(
        recipient=request.auth,
        id__lte=payload.up_to_event_id,
        read_at__isnull=True,
    ).update(read_at=timezone.now())
    return {"marked_read": updated}


# --- settings (Phase 3) ---------------------------------------------------------


@api.get("/settings", tags=["settings"], auth=BearerAuth())
def get_settings(request):
    """Own notification preferences (row created lazily; defaults are
    receiving=on, notify=on, overlay=on, sound=off — v2 privacy default)."""
    prefs = NotificationPreference.objects.filter(account=request.auth).first()
    if prefs is None:
        return {"receiving_enabled": True, "notify": True, "overlay": True, "sound": False}
    return {
        "receiving_enabled": prefs.receiving_enabled,
        "notify": prefs.notify,
        "overlay": prefs.overlay,
        "sound": prefs.sound,
    }


@api.put("/settings", tags=["settings"], auth=BearerAuth())
def update_settings(request, payload: PrefsIn):
    """Update any subset of own preferences; absent keys stay unchanged."""
    fields = {}
    for name in ("receiving_enabled", "notify", "overlay", "sound"):
        value = getattr(payload, name)
        if value is not None:
            fields[name] = value
    if fields:
        NotificationPreference.objects.update_or_create(account=request.auth, defaults=fields)
    return get_settings(request)


# --- blocks and mutes (Phase 3) --------------------------------------------------
#
# Both are keyed by HANDLE in the API but stored by account id, so a
# handle change later does not silently unblock someone.


def _target_by_handle(request, handle):
    clean = handle.strip().lstrip("@").lower()
    if not HANDLE_RE.match(clean):
        return None, api.create_response(request, {"error": "invalid_handle"}, status=400)
    target = XAccount.objects.filter(handle=clean).first()
    if target is None or target.id == request.auth.id:
        # Unregistered target and self are indistinguishable (same rule
        # as shot rejections) — but blocking yourself is a client bug.
        return None, api.create_response(request, {"error": "invalid_handle"}, status=400)
    return target, None


def _list_relations(qs):
    return {"handles": [row[0] for row in qs.values_list("handle")]}


@api.get("/blocks", tags=["blocks"], auth=BearerAuth())
def list_blocks(request):
    return _list_relations(XAccount.objects.filter(blocked_by__blocker=request.auth))


@api.post("/blocks", tags=["blocks"], auth=BearerAuth())
def block_handle(request, payload: HandleActionIn):
    """Block: their future shots at you are rejected by the worker."""
    target, err = _target_by_handle(request, payload.handle)
    if err:
        return err
    Block.objects.get_or_create(blocker=request.auth, blocked=target)
    return {"status": "blocked", "handle": target.handle}


@api.delete("/blocks", tags=["blocks"], auth=BearerAuth())
def unblock_handle(request, handle: str):
    target, err = _target_by_handle(request, handle)
    if err:
        return err
    deleted, _ = Block.objects.filter(blocker=request.auth, blocked=target).delete()
    return {"status": "unblocked" if deleted else "not_blocked", "handle": target.handle}


@api.get("/mutes", tags=["mutes"], auth=BearerAuth())
def list_mutes(request):
    return _list_relations(XAccount.objects.filter(muted_by__blocker=request.auth))


@api.post("/mutes", tags=["mutes"], auth=BearerAuth())
def mute_handle(request, payload: HandleActionIn):
    """Mute: their shots are stored silently (no push), still rate-capped."""
    target, err = _target_by_handle(request, payload.handle)
    if err:
        return err
    Mute.objects.get_or_create(blocker=request.auth, muted=target)
    return {"status": "muted", "handle": target.handle}


@api.delete("/mutes", tags=["mutes"], auth=BearerAuth())
def unmute_handle(request, handle: str):
    target, err = _target_by_handle(request, handle)
    if err:
        return err
    deleted, _ = Mute.objects.filter(blocker=request.auth, muted=target).delete()
    return {"status": "unmuted" if deleted else "not_muted", "handle": target.handle}


# --- reports (Phase 3) ------------------------------------------------------------


@api.post("/reports", tags=["reports"], auth=BearerAuth())
def create_report(request, payload: ReportIn):
    """Report abuse about an event you RECEIVED (rule 8.4 again: you can
    only report your own events — no enumeration of others').

    The stored reason is capped at 1000 chars; an event can be reported
    once per reporter (idempotent), and the whole endpoint is capped at
    10 reports/hour to prevent report spam."""
    event = ShotEvent.objects.filter(
        id=payload.event_id, recipient=request.auth
    ).first()
    if event is None:
        return api.create_response(request, {"error": "invalid_event"}, status=400)
    reason = payload.reason.strip()
    if not (1 <= len(reason) <= 1000):
        return api.create_response(request, {"error": "invalid_reason"}, status=400)
    hour_ago = timezone.now() - timezone.timedelta(hours=1)
    if Report.objects.filter(reporter=request.auth, created_at__gte=hour_ago).count() >= 10:
        return api.create_response(request, {"error": "too_many_reports"}, status=429)
    _, created = Report.objects.get_or_create(reporter=request.auth, event=event, defaults={"reason": reason})
    return {"status": "reported" if created else "already_reported"}


# --- account deletion (Phase 3) ----------------------------------------------------


@api.delete("/account", tags=["account"], auth=BearerAuth())
def delete_account(request):
    """Delete own account and everything attached (full CASCADE).

    Requires the caller's live access token — a stolen refresh token
    alone (never exchanged) cannot delete the account. Tokens, events,
    blocks, mutes, reports and preferences all die with the account."""
    handle = request.auth.handle
    with transaction.atomic():
        RefreshToken.revoke_all(request.auth)
        request.auth.delete()
    return {"status": "deleted", "handle": handle}


# --- websocket tickets (Phase 4) ----------------------------------------------------


@api.post("/ws/ticket", tags=["realtime"], auth=BearerAuth())
def ws_ticket(request):
    """Issue a single-use websocket ticket.

    The ticket is opaque (random 32 bytes, only its sha256 is stored),
    lives XP_WS_TICKET_TTL_SECONDS, and is consumed atomically at
    connect time — a replayed ticket can never open a second socket.
    """
    import hashlib

    raw = secrets.token_urlsafe(32)
    now = timezone.now()
    WsTicket.objects.create(
        account=request.auth,
        token_hash=hashlib.sha256(raw.encode()).hexdigest(),
        expires_at=now + timezone.timedelta(seconds=settings.XP_WS_TICKET_TTL_SECONDS),
    )
    # Opportunistic cleanup of expired tickets (cheap index scan).
    WsTicket.objects.filter(expires_at__lt=now).delete()
    return {"ticket": raw, "expires_in": settings.XP_WS_TICKET_TTL_SECONDS}
