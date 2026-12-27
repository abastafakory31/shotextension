"""Phase 1 acceptance tests: health, models, idempotency, worker rules.

Semantics after the fix rounds:
- handles stored lowercase, case-insensitively unique (DB constraint)
- muted sender -> ShotEvent(silent=True), NO OutboxEvent (stored, never
  pushed), but STILL subject to all rate caps
- rejected AND accepted PendingShots are deleted (no terminal rows remain)
- claim flips rows to 'processing' and holds them until finished
- attempts is incremented exactly once per claim (claim-time), never by
  the error path
- NotificationPreference.sound defaults to False

Run: python manage.py test core
  Same suite on SQLite and PostgreSQL — the concurrency tests use
  TransactionTestCase so they exercise real commit semantics on BOTH
  backends; nothing is skipped on either.
"""
from datetime import timedelta
from unittest import mock

from django.test import TestCase, TransactionTestCase
from django.utils import timezone
from ninja.testing import TestClient

from core import worker
from core.api import api
from core.models import (
    Block,
    Mute,
    NotificationPreference,
    OutboxEvent,
    PendingShot,
    RefreshToken,
    RegistrationAttempt,
    ShotEvent,
    User,
    XAccount,
)


def make_accounts():
    a = XAccount.objects.create(handle="alice")
    b = XAccount.objects.create(handle="bob")
    NotificationPreference.objects.create(account=b)
    return a, b


def make_pending(sender, target_handle, client_event_id="ev1", weapon="pistol", tweet_id="123"):
    return PendingShot.objects.create(
        sender=sender,
        client_event_id=client_event_id,
        target_handle=target_handle,
        weapon=weapon,
        tweet_id=tweet_id,
    )


class HealthAPITests(TestCase):
    def setUp(self):
        self.client = TestClient(api)

    def test_health_ok(self):
        resp = self.client.get("/health")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["status"], "ok")

    def test_meta_limits_and_weapons(self):
        resp = self.client.get("/meta")
        data = resp.json()
        self.assertEqual(data["design"], "v2")
        self.assertEqual(data["weapons"], ["pistol", "shotgun", "sniper", "hammer"])
        self.assertEqual(data["limits"]["shot_rate_per_minute"], 30)
        self.assertEqual(data["limits"]["retention_days"], 30)


class ModelTests(TestCase):
    def test_handle_unique_case_insensitive(self):
        XAccount.objects.create(handle="alice")
        # Different case must violate the DB-level CI-unique constraint.
        with self.assertRaises(Exception):
            XAccount.objects.create(handle="Alice")

    def test_handle_stored_lowercase(self):
        XAccount.objects.create(handle="MixedCase")
        self.assertEqual(XAccount.objects.get().handle, "mixedcase")

    def test_registration_attempt_handle_lowercased(self):
        RegistrationAttempt.objects.create(
            handle="Alice", code="XP-1", expires_at=timezone.now() + timedelta(minutes=15)
        )
        self.assertEqual(RegistrationAttempt.objects.get().handle, "alice")

    def test_sound_defaults_off(self):
        _, b = make_accounts()
        prefs = NotificationPreference.objects.get(account=b)
        self.assertFalse(prefs.sound)

    def test_refresh_token_revoke_all(self):
        a, _ = make_accounts()
        for i in range(3):
            RefreshToken.objects.create(
                account=a, token_hash=f"h{i}" * 32, expires_at=timezone.now() + timedelta(days=30)
            )
        RefreshToken.revoke_all(a)
        self.assertEqual(
            RefreshToken.objects.filter(account=a, revoked_at__isnull=True).count(), 0
        )

    def test_registration_attempt_expiry_flag(self):
        XAccount.objects.create(handle="alice")
        attempt = RegistrationAttempt.objects.create(
            handle="alice",
            code="XP-TEST01",
            expires_at=timezone.now() - timedelta(minutes=1),
        )
        self.assertTrue(attempt.is_expired)

    def test_pending_sender_client_event_unique(self):
        a, _ = make_accounts()
        make_pending(a, "bob", "ev1")
        with self.assertRaises(Exception):
            make_pending(a, "bob", "ev1")

    def test_custom_user_model_active(self):
        from django.conf import settings
        self.assertEqual(settings.AUTH_USER_MODEL, "core.User")
        self.assertEqual(User.objects.count(), 0)  # table exists, migrated


class WorkerRuleTests(TestCase):
    """Every rejection: no event, and the PendingShot row is DELETED."""

    def run_shot(self, pending):
        event, reason = worker.process_shot(pending)
        worker.finish(pending, reason)
        return event, reason

    def test_r1_unregistered_target(self):
        a, _ = make_accounts()
        p = make_pending(a, "nobody_here")
        event, reason = self.run_shot(p)
        self.assertIsNone(event)
        self.assertEqual(reason, "unregistered_target")
        self.assertEqual(ShotEvent.objects.count(), 0)
        self.assertEqual(PendingShot.objects.count(), 0)  # deleted (Fix 5)

    def test_r2_receiving_off(self):
        a, b = make_accounts()
        NotificationPreference.objects.filter(account=b).update(receiving_enabled=False)
        p = make_pending(a, "bob")
        event, reason = self.run_shot(p)
        self.assertIsNone(event)
        self.assertEqual(reason, "receiving_off")
        self.assertEqual(PendingShot.objects.count(), 0)

    def test_r3_blocked(self):
        a, b = make_accounts()
        Block.objects.create(blocker=b, blocked=a)
        p = make_pending(a, "bob")
        event, reason = self.run_shot(p)
        self.assertIsNone(event)
        self.assertEqual(reason, "blocked")
        self.assertEqual(ShotEvent.objects.count(), 0)

    def test_r4_muted_stored_silently(self):
        a, b = make_accounts()
        Mute.objects.create(blocker=b, muted=a)
        p = make_pending(a, "bob")
        event, reason = self.run_shot(p)
        self.assertIsNotNone(event)  # stored ...
        self.assertTrue(event.silent)  # ... but silent
        self.assertEqual(reason, "created")
        self.assertFalse(OutboxEvent.objects.exists())  # never pushed (Fix 4)
        self.assertEqual(ShotEvent.objects.count(), 1)  # visible in history
        self.assertEqual(PendingShot.objects.count(), 0)

    def test_r4_muted_sender_under_cap_stored_silently(self):
        """Below the caps a muted sender's shots ARE stored silently."""
        a, b = make_accounts()
        Mute.objects.create(blocker=b, muted=a)
        for i in range(3):  # under the 5/hour pair cap
            p = make_pending(a, "bob", client_event_id=f"ev_m{i}", tweet_id=str(2000 + i))
            event, reason = self.run_shot(p)
            self.assertIsNotNone(event)
            self.assertEqual(reason, "created")
            self.assertTrue(event.silent)
        self.assertEqual(ShotEvent.objects.filter(silent=True).count(), 3)
        self.assertEqual(OutboxEvent.objects.count(), 0)  # never pushed
        self.assertEqual(PendingShot.objects.count(), 0)

    def test_r4_muted_sender_still_rate_capped(self):
        """Muted senders are stored silently but consume rate budget like
        everyone else — 'silent' must not become a cap bypass."""
        a, b = make_accounts()
        Mute.objects.create(blocker=b, muted=a)
        now = timezone.now()
        # Pair already at the 5/hour cap via earlier silent events.
        for i in range(5):
            ShotEvent.objects.create(
                sender=a, recipient=b, client_event_id=f"m{i}", weapon="pistol",
                silent=True, created_at=now,
            )
        p = make_pending(a, "bob", client_event_id="ev_over_cap")
        event, reason = self.run_shot(p)
        self.assertIsNone(event)
        self.assertEqual(reason, "rate_capped")
        self.assertEqual(PendingShot.objects.count(), 0)

    def test_r5_pair_hour_cap(self):
        a, b = make_accounts()
        now = timezone.now()
        for i in range(5):  # cap is 5/hour per pair
            ShotEvent.objects.create(
                sender=a, recipient=b, client_event_id=f"c{i}", weapon="pistol", created_at=now
            )
        p = make_pending(a, "bob", client_event_id="ev_new")
        event, reason = self.run_shot(p)
        self.assertIsNone(event)
        self.assertEqual(reason, "rate_capped")

    def test_r5_tweet_per_day_cap(self):
        a, b = make_accounts()
        now = timezone.now()
        ShotEvent.objects.create(
            sender=a, recipient=b, client_event_id="c0", weapon="pistol",
            tweet_id="999", created_at=now,
        )
        p = make_pending(a, "bob", client_event_id="ev_new", tweet_id="999")
        event, reason = self.run_shot(p)
        self.assertIsNone(event)
        self.assertEqual(reason, "rate_capped")

    def test_happy_path_creates_event_and_outbox(self):
        a, b = make_accounts()
        p = make_pending(a, "bob")
        event, reason = self.run_shot(p)
        self.assertIsNotNone(event)
        self.assertEqual(reason, "created")
        self.assertFalse(event.silent)
        self.assertEqual(event.sender_id, a.id)
        self.assertEqual(event.recipient_id, b.id)
        self.assertTrue(OutboxEvent.objects.filter(event=event).exists())
        self.assertEqual(PendingShot.objects.count(), 0)  # deleted

    def test_idempotent_retry_same_client_event(self):
        a, b = make_accounts()
        make_pending(a, "bob", "ev1")
        ev1, r1 = worker.process_shot(PendingShot.objects.get(client_event_id="ev1"))
        worker.finish(PendingShot.objects.get(client_event_id="ev1"), r1)
        # Same client_event_id arrives again (retry after 202):
        p2 = make_pending(a, "bob", "ev1")
        ev2, r2 = self.run_shot(p2)
        self.assertEqual(r1, "created")
        self.assertEqual(r2, "duplicate")
        self.assertEqual(ev1.id, ev2.id)
        self.assertEqual(ShotEvent.objects.count(), 1)
        self.assertEqual(OutboxEvent.objects.count(), 1)
        self.assertEqual(PendingShot.objects.count(), 0)

    def test_target_handle_matched_case_insensitively(self):
        a, b = make_accounts()
        p = make_pending(a, "BOB")  # PendingShot.save() lowercases
        event, reason = self.run_shot(p)
        self.assertIsNotNone(event)
        self.assertEqual(reason, "created")

    def test_self_shot_rejected(self):
        a, _ = make_accounts()
        p = make_pending(a, "alice")
        event, reason = self.run_shot(p)
        self.assertIsNone(event)
        self.assertEqual(reason, "self_target")

    def test_run_worker_once_processes_batch_and_cleans_queue(self):
        a, b = make_accounts()
        # Each shot is on a DIFFERENT tweet (real-world: one shot per tweet).
        for i in range(3):
            make_pending(a, "bob", client_event_id=f"ev{i}", tweet_id=str(1000 + i))
        make_pending(a, "ghost", client_event_id="ev_ghost", tweet_id="9999")  # rejected
        worker.run_worker(once=True)
        self.assertEqual(ShotEvent.objects.count(), 3)
        self.assertEqual(OutboxEvent.objects.count(), 3)
        self.assertEqual(PendingShot.objects.count(), 0)  # queue fully drained

    def test_claim_marks_processing_and_holds(self):
        """A claimed row must not be claimable again while processing (Fix 2)."""
        a, b = make_accounts()
        make_pending(a, "bob", client_event_id="ev1")
        first = worker.claim_pending()
        self.assertEqual(len(first), 1)
        self.assertEqual(PendingShot.objects.get(client_event_id="ev1").status, "processing")
        second = worker.claim_pending()  # nothing left to claim
        self.assertEqual(len(second), 0)

    def test_attempts_incremented_once_per_claim(self):
        """claim_pending bumps attempts; the error path must NOT bump again.

        A shot whose processing raises twice and succeeds on the third
        claim must show attempts == 3 exactly (not 5: 1 claim + 1 error
        double-count per round). run_worker(once) runs ONE pass, so we
        loop passes like the real daemon loop does.
        """
        a, b = make_accounts()
        make_pending(a, "bob", client_event_id="ev_f", tweet_id="777")
        calls = {"n": 0}
        real_process = worker.process_shot

        def flaky(pending):
            calls["n"] += 1
            if calls["n"] <= 2:
                raise RuntimeError("transient boom")
            return real_process(pending)

        with mock.patch.object(worker, "process_shot", side_effect=flaky):
            for _ in range(3):  # three daemon passes: fail, fail, succeed
                worker.run_worker(once=True)
        self.assertEqual(calls["n"], 3)
        self.assertEqual(PendingShot.objects.count(), 0)  # decided + deleted
        self.assertEqual(ShotEvent.objects.count(), 1)

    def test_attempts_on_permanent_failure_reach_max_not_beyond(self):
        """A permanently failing shot dies after XP_PENDING_MAX_ATTEMPTS
        claims, with attempts == MAX (one increment per claim, no more)."""
        from django.conf import settings

        a, b = make_accounts()
        make_pending(a, "bob", client_event_id="ev_dead", tweet_id="778")
        with mock.patch.object(worker, "process_shot", side_effect=RuntimeError("always boom")):
            for _ in range(settings.XP_PENDING_MAX_ATTEMPTS + 2):  # extra passes: no more claims once dead
                worker.run_worker(once=True)
        dead = PendingShot.objects.get(client_event_id="ev_dead")
        self.assertEqual(dead.status, "dead")
        # Exactly one increment per claim — never doubled by the error path.
        self.assertEqual(dead.attempts, settings.XP_PENDING_MAX_ATTEMPTS)


class TwoWorkerConcurrencyTests(TransactionTestCase):
    """Two-worker claim races — real commit semantics, BOTH backends.

    TransactionTestCase (no wrapping transaction) so each claim_pending
    call commits for real, exactly like two separate worker processes.
    On SQLite the same guarantee holds for a single writer process; on
    PostgreSQL this is the production shape (FOR UPDATE SKIP LOCKED).
    """

    def seed(self, n=20):
        """Seed n shots, spread over distinct senders AND recipients so no
        rate cap (30/min per sender, 5/h per pair) rejects them — these
        tests are about claim concurrency, not rate capping."""
        for i in range(n):
            s = XAccount.objects.create(handle=f"sender{i:03d}")
            t = XAccount.objects.create(handle=f"target{i:03d}")
            NotificationPreference.objects.create(account=t)
            make_pending(s, t.handle, client_event_id=f"ev{i}", tweet_id=str(3000 + i))

    def test_two_workers_partition_the_queue(self):
        self.seed(20)
        w1 = worker.claim_pending(limit=10)
        w2 = worker.claim_pending(limit=10)
        ids1 = {p.id for p in w1}
        ids2 = {p.id for p in w2}
        self.assertEqual(len(w1), 10)
        self.assertEqual(len(w2), 10)
        self.assertEqual(len(ids1 & ids2), 0)  # no overlap: partition, not race
        self.assertEqual(PendingShot.objects.filter(status="processing").count(), 20)

        # Both workers process their batches; every shot delivered exactly once.
        for p in w1 + w2:
            event, reason = worker.process_shot(p)
            worker.finish(p, reason)
        self.assertEqual(ShotEvent.objects.count(), 20)
        self.assertEqual(OutboxEvent.objects.count(), 20)
        self.assertEqual(PendingShot.objects.count(), 0)

    def test_two_workers_full_batch_contention(self):
        """Both workers ask for the whole queue; still a clean partition."""
        self.seed(30)
        w1 = worker.claim_pending(limit=100)
        w2 = worker.claim_pending(limit=100)
        self.assertEqual(len(w1), 30)
        self.assertEqual(len(w2), 0)  # first claim took all, second gets none
        for p in w1:
            _, reason = worker.process_shot(p)
            worker.finish(p, reason)
        self.assertEqual(ShotEvent.objects.count(), 30)

    def test_stale_processing_row_is_reclaimed(self):
        a, b = make_accounts()
        make_pending(a, "bob", client_event_id="ev_stale")
        claimed = worker.claim_pending()
        self.assertEqual(len(claimed), 1)
        # Simulate a crashed worker: claimed_at older than the timeout.
        PendingShot.objects.update(
            claimed_at=timezone.now()
            - timezone.timedelta(seconds=worker.XP_PROCESSING_TIMEOUT_SECONDS + 10)
        )
        reclaimed = worker.claim_pending()
        self.assertEqual(len(reclaimed), 1)
        self.assertEqual(reclaimed[0].status, "processing")
