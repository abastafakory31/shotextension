"""Shot-processing worker (v2: zero X API calls).

Claim protocol (Fix 2): `claim_pending` atomically flips rows
pending -> processing with a single UPDATE ... WHERE status='pending'
RETURNING (Postgres) inside a transaction, so:

- two workers can never claim the same row (the UPDATE takes the row lock
  and the WHERE re-checks the status), and
- the row stays marked 'processing' until this worker finishes with it —
  there is no window where another worker picks it up.

On PostgreSQL the claim is one statement; on SQLite (tests) the same
guarantee holds for a single worker process via an atomic UPDATE.

Stale reclaim: rows stuck in 'processing' longer than
XP_PROCESSING_TIMEOUT_SECONDS (crashed worker) are flipped back to
'pending' by claim_pending before the main claim.

Decision rules — all rejections are silent and identical from outside
(the API already returned 202):

  R1  target_handle is not a registered account          -> reject
  R2  target has receiving disabled                      -> reject
  R3  target blocked the sender (Block.blocker=target)   -> reject
  R4  target muted the sender  (Mute.blocker=target)   -> SILENT event:
      ShotEvent(silent=True) is stored (visible in history/resync) but NO
      OutboxEvent row is created, so no push is ever sent. The sender is
      still subject to all rate caps.
  R5  rate caps: 30/min per sender, 5/hour per pair,
      1/day per (sender, announced tweet_id)             -> reject

Accepted or rejected, the PendingShot row is DELETED (Fix 5): accepted
shots live on as ShotEvent; rejected shots leave no trace (the unique
(sender, client_event_id) constraint on ShotEvent preserves idempotency).

Accepted events create ShotEvent + OutboxEvent in ONE transaction
(transaction outbox pattern). Publishing to the channel layer happens
AFTER COMMIT (report §8.5): process_shot registers an on_commit hook
that pushes to the account group and stamps OutboxEvent.published_at.
If the process dies between commit and publish, publish_unpublished()
re-pushes those rows on the next worker loop — at-least-once delivery,
the client dedups by event_id.
"""
import logging
import time

from django.conf import settings
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from core.models import Block, Mute, NotificationPreference, OutboxEvent, PendingShot, ShotEvent

logger = logging.getLogger(__name__)

BATCH_SIZE = 100
POLL_SECONDS = 2.0
# A worker holding a 'processing' row longer than this is assumed dead.
XP_PROCESSING_TIMEOUT_SECONDS = 120


def claim_pending(limit=BATCH_SIZE):
    """Atomically claim a batch: pending -> processing, held until finished.

    Two-step claim inside one transaction (portable, no raw RETURNING —
    psycopg3 rejects fetching from an empty UPDATE...RETURNING result):

    1. SELECT ids ... FOR UPDATE SKIP LOCKED  — takes row locks; concurrent
       workers skip already-locked rows, so two workers never claim the
       same row.
    2. UPDATE those rows to status='processing' while the locks are held;
       the locks persist until COMMIT, so no other worker can see the rows
       as claimable in between.

    The rows stay 'processing' until this worker finishes with them (or a
    later run reclaims them after XP_PROCESSING_TIMEOUT_SECONDS).
    """
    # Reclaim stale 'processing' rows first (crashed worker).
    stale_cutoff = timezone.now() - timezone.timedelta(seconds=XP_PROCESSING_TIMEOUT_SECONDS)
    PendingShot.objects.filter(status="processing", claimed_at__lt=stale_cutoff).update(
        status="pending", claimed_at=None
    )

    with transaction.atomic():
        ids = list(
            PendingShot.objects.select_for_update(skip_locked=True)
            .filter(status="pending")
            .order_by("received_at")
            .values_list("id", flat=True)[: limit]
        )
        PendingShot.objects.filter(id__in=ids).update(
            status="processing",
            claimed_at=timezone.now(),
            attempts=F("attempts") + 1,
        )
    return list(PendingShot.objects.filter(id__in=ids).order_by("received_at"))


def rate_capped(sender, target, tweet_id, now=None):
    """Rule R5. tweet_id is client-announced; capping only, no ownership claim."""
    now = now or timezone.now()
    minute_ago = now - timezone.timedelta(minutes=1)
    hour_ago = now - timezone.timedelta(hours=1)
    day_ago = now - timezone.timedelta(days=1)

    if ShotEvent.objects.filter(sender=sender, created_at__gte=minute_ago).count() >= settings.XP_SHOT_RATE_PER_MINUTE:
        return True
    if (
        ShotEvent.objects.filter(sender=sender, recipient=target, created_at__gte=hour_ago).count()
        >= settings.XP_SHOT_RATE_PER_HOUR_PAIR
    ):
        return True
    if tweet_id and (
        ShotEvent.objects.filter(sender=sender, tweet_id=tweet_id, created_at__gte=day_ago).exists()
    ):
        return True
    return False


def process_shot(pending):
    """Apply rules R1-R5. Returns (event_or_None, reason).

    'duplicate' returns the existing event — a retry must never look like
    a rejection. The caller deletes the PendingShot either way.
    """
    from core.models import XAccount

    # Idempotency first: a retry of an already-created event is a duplicate,
    # never a rate-cap rejection (the pair/tweet caps must not mask retries).
    existing = ShotEvent.objects.filter(
        sender_id=pending.sender_id, client_event_id=pending.client_event_id
    ).first()
    if existing is not None:
        return existing, "duplicate"

    target = XAccount.objects.filter(handle=pending.target_handle).first()
    if target is None:  # R1: unregistered target
        return None, "unregistered_target"
    if target.id == pending.sender_id:  # sanity: self-shot carries no event
        return None, "self_target"

    prefs = NotificationPreference.objects.filter(account=target).first()
    if prefs is not None and not prefs.receiving_enabled:  # R2 (missing row = default on)
        return None, "receiving_off"

    if Block.objects.filter(blocker=target, blocked_id=pending.sender_id).exists():  # R3
        return None, "blocked"
    muted = Mute.objects.filter(blocker=target, muted_id=pending.sender_id).exists()  # R4

    if rate_capped(pending.sender, target, pending.tweet_id):  # R5 — muted included
        return None, "rate_capped"

    with transaction.atomic():
        event, created = ShotEvent.objects.get_or_create(
            sender_id=pending.sender_id,
            client_event_id=pending.client_event_id,
            defaults={
                "recipient": target,
                "weapon": pending.weapon,
                "tweet_id": pending.tweet_id,
                # Muted sender: stored, but no outbox row -> never pushed.
                "silent": muted,
            },
        )
        if created and not muted:
            outbox = OutboxEvent.objects.create(event=event)
    if created and not muted:
        # Publish only after the transaction is durably committed (§8.5).
        transaction.on_commit(lambda: publish_outbox(outbox.id))
    return event, ("created" if created else "duplicate")


def publish_outbox(outbox_id):
    """Push one outbox row to the recipient's channel group.

    Synchronous — called from on_commit (worker context) or from
    publish_unpublished. Marks published_at; a crash before the stamp
    just means one duplicate push later (at-least-once by design).
    """
    from asgiref.sync import async_to_sync
    from channels.layers import get_channel_layer

    from core.consumers import account_group

    row = OutboxEvent.objects.select_related("event__sender", "event__recipient").filter(
        id=outbox_id, published_at__isnull=True
    ).first()
    if row is None:
        return  # already published
    event = row.event
    layer = get_channel_layer()
    if layer is None:
        raise RuntimeError("No channel layer is configured; outbox row remains unpublished")
    async_to_sync(layer.group_send)(
        account_group(event.recipient_id),
        {
            "type": "shot.push",  # -> EventsConsumer.shot_push
            "event_id": event.id,
            "sender_handle": event.sender.handle,
            "weapon": event.weapon,
            "created_at": event.created_at.isoformat(),
        },
    )
    # Stamp only after a successful publish; failures remain retryable.
    OutboxEvent.objects.filter(id=row.id, published_at__isnull=True).update(published_at=timezone.now())
    logger.debug("pushed event %s to %s", event.id, event.recipient.handle)


def publish_unpublished(limit=BATCH_SIZE):
    """Re-push outbox rows left unpublished (crash between commit and
    publish). Runs at the top of every worker loop; normally a no-op."""
    ids = list(
        OutboxEvent.objects.filter(published_at__isnull=True)
        .values_list("id", flat=True)[:limit]
    )
    for outbox_id in ids:
        try:
            publish_outbox(outbox_id)
        except Exception:
            logger.exception("republish of outbox %s failed", outbox_id)
    return len(ids)


def finish(pending, reason):
    """Terminal handling: delete the PendingShot row (Fix 5).

    Attempts bookkeeping only survives for rows that will be retried
    (exceptions in run_worker); everything decided here is deleted.
    """
    pending.delete()
    logger.debug("shot %s finished: %s", pending.id, reason)


def run_worker(once=False):
    """Main loop. `manage.py worker` calls this.

    attempts is incremented exactly once per claim (inside claim_pending),
    so the error path here must NOT bump it again — only decide the
    row's fate based on the value claim_pending already set.
    """
    logger.info("worker started (batch=%s poll=%ss)", BATCH_SIZE, POLL_SECONDS)
    while True:
        publish_unpublished()  # rescue rows orphaned by a crash (§8.5)
        claimed = claim_pending()
        for pending in claimed:
            try:
                event, reason = process_shot(pending)
                finish(pending, reason)
            except Exception:
                # attempts was already incremented by claim_pending; refresh
                # from DB so a concurrent claim cannot double-count.
                pending.refresh_from_db(fields=["attempts"])
                if pending.attempts >= settings.XP_PENDING_MAX_ATTEMPTS:
                    pending.status = "dead"
                    pending.save(update_fields=["status"])
                else:
                    pending.status = "pending"  # retry later
                    pending.save(update_fields=["status"])
                logger.exception("shot %s failed, attempts=%s", pending.id, pending.attempts)
        if once or not claimed:
            if once:
                break
            time.sleep(POLL_SECONDS)
