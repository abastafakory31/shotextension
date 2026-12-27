"""App-issued tokens (v2): rotating refresh + short-lived access.

No X OAuth anywhere — these tokens are ours. Design (Phase 0 report 8.2):

- Refresh token: random 256-bit, stored ONLY as sha256 hash, rotated on
  every exchange. Presenting an already-rotated (revoked) token is reuse:
  the whole family is revoked (theft response).
- Access token: random, short-lived (XP_ACCESS_TOKEN_MINUTES), stateless
  — signed with the Django SECRET_KEY (HMAC), no DB row.
- Handle re-verification revokes every refresh token of the account
  (RefreshToken.revoke_all) — a stolen-token victim re-verifies and the
  thief loses all sessions.
"""
import hashlib
import hmac
import secrets
import time

from django.conf import settings

from core.models import RefreshToken

ACCESS_TTL_SECONDS = settings.XP_ACCESS_TOKEN_MINUTES * 60


def _sign(payload: bytes) -> str:
    return hmac.new(settings.SECRET_KEY.encode(), payload, hashlib.sha256).hexdigest()


def issue_access_token(account_id: int) -> str:
    """Stateless access token: <account_id>.<exp>.<sig>."""
    exp = int(time.time()) + ACCESS_TTL_SECONDS
    payload = f"{account_id}.{exp}".encode()
    return f"{payload.decode()}.{_sign(payload)}"


def verify_access_token(token: str):
    """Returns account_id or None. Constant-time MAC comparison."""
    try:
        account_id_s, exp_s, sig = token.split(".")
        payload = f"{account_id_s}.{exp_s}".encode()
        if not hmac.compare_digest(_sign(payload), sig):
            return None
        if int(exp_s) < time.time():
            return None
        return int(account_id_s)
    except (ValueError, AttributeError):
        return None


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def issue_refresh_token(account) -> str:
    """Create a fresh refresh token row; returns the raw token (shown once)."""
    raw = secrets.token_urlsafe(32)
    RefreshToken.objects.create(
        account=account,
        token_hash=_hash(raw),
        expires_at=_default_expiry(),
    )
    return raw


def _default_expiry():
    from datetime import timedelta
    from django.utils import timezone
    return timezone.now() + timedelta(days=settings.XP_REFRESH_TOKEN_DAYS)


def revoke_refresh_token(raw: str):
    """Idempotent logout: revoke this token if it exists and is alive.

    Presenting the token itself is the authorization — a leaked access
    token alone cannot kill the session. Returns True if a live row was
    revoked, False otherwise (unknown/expired/already-revoked: no-op).
    """
    from django.utils import timezone

    row = RefreshToken.objects.filter(token_hash=_hash(raw)).first()
    if row is None or row.revoked_at is not None:
        return False
    row.revoked_at = timezone.now()
    row.save(update_fields=["revoked_at"])
    return True


def rotate_refresh_token(raw: str):
    """Exchange a refresh token for a new pair (rotation + reuse detection).

    Returns (account, access_token, new_refresh_raw) or (None, reason).
    On reuse of a rotated token, the ENTIRE account family is revoked.

    Atomicity: the row is locked with select_for_update and the rotation
    (revoke old + insert new) happens in one transaction, so two
    concurrent refreshes with the same token can never both succeed —
    one wins, the loser sees 'reused' and the family dies (theft
    response). SQLite (single writer) gets the same guarantee from its
    database-level write lock.
    """
    from django.db import transaction
    from django.utils import timezone

    with transaction.atomic():
        row = (
            RefreshToken.objects.select_for_update()
            .filter(token_hash=_hash(raw))
            .select_related("account")
            .first()
        )
        if row is None:
            return None, "invalid"
        if row.expires_at < timezone.now():
            return None, "expired"
        if row.revoked_at is not None:
            # Reuse of a rotated token => assume theft: kill every session.
            RefreshToken.revoke_all(row.account)
            return None, "reused"

        new_raw = secrets.token_urlsafe(32)
        new_row = RefreshToken.objects.create(
            account=row.account,
            token_hash=_hash(new_raw),
            expires_at=_default_expiry(),
        )
        row.revoked_at = timezone.now()
        row.replaced_by_hash = new_row.token_hash
        row.save(update_fields=["revoked_at", "replaced_by_hash"])

    access = issue_access_token(row.account_id)
    return (row.account, access, new_raw)
