from django.contrib.auth.models import AbstractUser
from django.db import models
from django.db.models.functions import Lower

HANDLE_RE = r"^[a-zA-Z0-9_]{1,15}$"
WEAPONS = ("pistol", "shotgun", "sniper", "hammer")  # matches extension shared.js


class User(AbstractUser):
    """Custom user model (admin/staff logins).

    Kept decoupled from XAccount on purpose: end-user identity is the X
    handle (XAccount), authenticated with app-issued refresh tokens
    (Phase 2). Django users exist so staff can reach the admin site.
    """

    class Meta:
        db_table = "core_user"


class XAccount(models.Model):
    """An account keyed by handle (v2 design: no X OAuth, no X API).

    Handles are stored lowercased and enforced case-insensitively unique at
    the database level (UniqueConstraint on LOWER(handle)); X treats handles
    as case-preserving but case-insensitively unique, so we do too.
    Re-verification moves a handle to its new owner and revokes the old
    sessions (see RefreshToken.revoke_all).
    """

    handle = models.CharField(max_length=15, unique=True)
    # Kept for a future migration to the official X API; never used in v2 flows.
    x_user_id = models.CharField(max_length=32, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    verified_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "core_xaccount"
        constraints = [
            models.UniqueConstraint(Lower("handle"), name="uq_xaccount_handle_ci"),
        ]

    def save(self, *args, **kwargs):
        self.handle = self.handle.lower()
        super().save(*args, **kwargs)

    def __repr__(self):
        return f"<XAccount @{self.handle}>"


class RegistrationAttempt(models.Model):
    """One try at proving handle ownership via a code posted in a public tweet.

    Lifecycle (Phase 2 wires the oEmbed check; Phase 1 only stores state):
    issued -> verified | expired | exhausted
    """

    STATUS_CHOICES = (
        ("issued", "issued"),
        ("verified", "verified"),
        ("expired", "expired"),
        ("exhausted", "exhausted"),
    )
    handle = models.CharField(max_length=15, db_index=True)  # stored lowercase
    code = models.CharField(max_length=24)  # single-use, short-lived
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default="issued")
    issued_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(db_index=True)
    consumed_at = models.DateTimeField(null=True, blank=True)
    # IP that started this attempt — powers the per-IP oEmbed throttle.
    ip = models.GenericIPAddressField(null=True, blank=True, default=None, db_index=True)
    # Audit of oEmbed checks for this attempt (kept for abuse review only).
    tweet_url = models.CharField(max_length=256, blank=True, default="")

    class Meta:
        db_table = "core_registration_attempt"
        indexes = [
            models.Index(fields=["handle", "status"]),
            models.Index(fields=["ip", "issued_at"]),
        ]

    def save(self, *args, **kwargs):
        self.handle = self.handle.lower()
        super().save(*args, **kwargs)

    @property
    def is_expired(self):
        from django.utils import timezone
        return timezone.now() >= self.expires_at


class RefreshToken(models.Model):
    """App-issued refresh token: rotated, stored hashed, reuse-detected."""

    account = models.ForeignKey(XAccount, on_delete=models.CASCADE, related_name="refresh_tokens")
    token_hash = models.CharField(max_length=64, unique=True)  # sha256 hex
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    revoked_at = models.DateTimeField(null=True, blank=True)
    replaced_by_hash = models.CharField(max_length=64, blank=True, default="")

    class Meta:
        db_table = "core_refresh_token"

    @classmethod
    def revoke_all(cls, account):
        """Used when a handle re-verifies: kill every session of the old owner."""
        from django.utils import timezone
        cls.objects.filter(account=account, revoked_at__isnull=True).update(
            revoked_at=timezone.now()
        )


class PendingShot(models.Model):
    """A shot accepted by the API (202) awaiting the worker's decision.

    Lifecycle: pending -> processing -> done | (back to pending on error) | dead.
    Rejected shots are DELETED (identical silence from outside). Stale
    'processing' rows (crashed worker) are reclaimed after a timeout.

    In v2 the worker makes NO X API calls: it matches target_handle against
    registered accounts, checks receiving/block/mute from our database, and
    either creates a ShotEvent in the same transaction as the outbox row or
    rejects. From the sender's perspective all rejections look identical
    (the 202 was already returned).
    """

    STATUS_CHOICES = (
        ("pending", "pending"),
        ("processing", "processing"),  # claimed by a worker
        ("done", "done"),
        ("dead", "dead"),  # exceeded XP_PENDING_MAX_ATTEMPTS
    )
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default="pending", db_index=True)
    sender = models.ForeignKey(XAccount, on_delete=models.CASCADE, related_name="shots_sent")
    client_event_id = models.CharField(max_length=64)
    target_handle = models.CharField(max_length=15)  # stored lowercase
    weapon = models.CharField(max_length=10, choices=[(w, w) for w in WEAPONS])
    # Client-announced tweet id: used ONLY for per-tweet rate capping and
    # internal abuse review. Never shown to users; ownership is unverified.
    tweet_id = models.CharField(max_length=32, blank=True, default="")
    received_at = models.DateTimeField(auto_now_add=True)
    claimed_at = models.DateTimeField(null=True, blank=True)  # for stale reclaim
    attempts = models.PositiveSmallIntegerField(default=0)

    class Meta:
        db_table = "core_pending_shot"
        constraints = [
            models.UniqueConstraint(
                fields=["sender", "client_event_id"], name="uq_pending_sender_client_event"
            ),
        ]
        indexes = [models.Index(fields=["status", "received_at"])]

    def save(self, *args, **kwargs):
        self.target_handle = self.target_handle.lower()
        super().save(*args, **kwargs)


class ShotEvent(models.Model):
    """A delivered shot event (recipient-facing). TTL: XP_RETENTION_DAYS.

    silent=True means the event was stored (muted sender) but must never
    produce a notification push: no OutboxEvent row is created for it.
    """

    sender = models.ForeignKey(XAccount, on_delete=models.CASCADE, related_name="events_sent")
    recipient = models.ForeignKey(XAccount, on_delete=models.CASCADE, related_name="events_received")
    client_event_id = models.CharField(max_length=64)
    weapon = models.CharField(max_length=10, choices=[(w, w) for w in WEAPONS])
    tweet_id = models.CharField(max_length=32, blank=True, default="")  # internal only
    silent = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    delivered_at = models.DateTimeField(null=True, blank=True)
    read_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "core_shot_event"
        constraints = [
            models.UniqueConstraint(
                fields=["sender", "client_event_id"], name="uq_event_sender_client_event"
            ),
        ]
        indexes = [
            models.Index(fields=["recipient", "created_at"]),   # history listing
            models.Index(fields=["recipient", "read_at"]),      # unread badge
        ]


class OutboxEvent(models.Model):
    """Transaction outbox: published to the realtime channel after commit.

    Absence of a row means the event is silent (muted sender) and must not
    be pushed; it is still visible in history/resync.
    """

    event = models.OneToOneField(ShotEvent, on_delete=models.CASCADE, related_name="outbox")
    published_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "core_outbox_event"
        indexes = [models.Index(fields=["published_at"])]


class NotificationPreference(models.Model):
    account = models.OneToOneField(XAccount, on_delete=models.CASCADE, related_name="prefs")
    receiving_enabled = models.BooleanField(default=True)  # "receiving off" switch
    notify = models.BooleanField(default=True)
    overlay = models.BooleanField(default=True)
    sound = models.BooleanField(default=False)  # default OFF (v2 privacy decision)

    class Meta:
        db_table = "core_notification_preference"


class Block(models.Model):
    """Server-side block: shots from blocker's perspective reject the blocked."""

    blocker = models.ForeignKey(XAccount, on_delete=models.CASCADE, related_name="blocks")
    blocked = models.ForeignKey(XAccount, on_delete=models.CASCADE, related_name="blocked_by")

    class Meta:
        db_table = "core_block"
        constraints = [
            models.UniqueConstraint(fields=["blocker", "blocked"], name="uq_block_pair"),
        ]


class Mute(models.Model):
    """Server-side mute: sender's shots are stored silently (no notification)."""

    blocker = models.ForeignKey(XAccount, on_delete=models.CASCADE, related_name="mutes")
    muted = models.ForeignKey(XAccount, on_delete=models.CASCADE, related_name="muted_by")

    class Meta:
        db_table = "core_mute"
        constraints = [
            models.UniqueConstraint(fields=["blocker", "muted"], name="uq_mute_pair"),
        ]


class Report(models.Model):
    """Abuse report. May reference an announced tweet_id for admin review."""

    reporter = models.ForeignKey(XAccount, on_delete=models.CASCADE, related_name="reports")
    event = models.ForeignKey(ShotEvent, null=True, blank=True, on_delete=models.SET_NULL)
    reason = models.TextField(max_length=1000)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "core_report"


class WsTicket(models.Model):
    """Single-use WebSocket ticket (report 8, remaining risks: ticket
    reuse is tested in Phase 4).

    A ticket authorizes exactly ONE websocket connection: it is consumed
    atomically at connect time (UPDATE ... WHERE consumed_at IS NULL —
    a second connect racing the first loses). Short TTL; the account
    binds the group the socket may join.
    """

    account = models.ForeignKey(XAccount, on_delete=models.CASCADE, related_name="ws_tickets")
    token_hash = models.CharField(max_length=64, unique=True)  # sha256 hex
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    consumed_at = models.DateTimeField(null=True, blank=True)  # set = used

    class Meta:
        db_table = "core_ws_ticket"
        indexes = [models.Index(fields=["expires_at"])]  # cleanup scans
