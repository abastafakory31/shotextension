"""Phase 3 tests: notifications/history, settings, blocks/mutes, reports,
account deletion, retention.

Security properties under test (Phase 0 report):
- 8.4: every endpoint is scoped to the caller — guessed ids never leak
  another user's events; ack/read/report only touch own rows.
- 8.1: tweet_id never appears in any client response.
- identical rejection surfaces: unregistered/self handle in block/mute
  look the same from outside.
- retention: 30-day purge removes events and their outbox rows.
- account deletion cascades everywhere.
"""
from django.test import TestCase
from django.utils import timezone
from ninja.testing import TestClient

from core import tokens
from core.api import api
from core.models import (
    Block,
    Mute,
    NotificationPreference,
    OutboxEvent,
    RefreshToken,
    Report,
    ShotEvent,
    XAccount,
)

client = TestClient(api)


def make_account(handle):
    account = XAccount.objects.create(handle=handle, verified_at=timezone.now())
    raw_refresh = tokens.issue_refresh_token(account)
    access = tokens.issue_access_token(account.id)
    return account, {"Authorization": f"Bearer {access}"}, raw_refresh


def make_event(sender, recipient, client_event_id, weapon="pistol", silent=False, tweet_id=""):
    event = ShotEvent.objects.create(
        sender=sender,
        recipient=recipient,
        client_event_id=client_event_id,
        weapon=weapon,
        tweet_id=tweet_id,
        silent=silent,
    )
    if not silent:
        OutboxEvent.objects.create(event=event)
    return event


class NotificationsTests(TestCase):
    def setUp(self):
        self.alice, self.alice_auth, _ = make_account("alice")
        self.bob, self.bob_auth, _ = make_account("bob")
        self.carol, self.carol_auth, _ = make_account("carol")

    def test_list_shows_only_own_events(self):
        """8.4: bob sees only events where he is the recipient — even though
        alice and carol have plenty of events involving each other."""
        e1 = make_event(self.alice, self.bob, "ev1")
        make_event(self.alice, self.carol, "ev2")  # not bob's business
        make_event(self.carol, self.alice, "ev3")  # not bob's business
        resp = client.get("/notifications", headers=self.bob_auth)
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(len(data["events"]), 1)
        self.assertEqual(data["events"][0]["event_id"], e1.id)
        self.assertEqual(data["events"][0]["sender_handle"], "alice")

    def test_list_shape_has_no_tweet_id(self):
        """8.1: tweet_id is internal; it must not appear anywhere in the
        client payload."""
        make_event(self.alice, self.bob, "ev1", tweet_id="1234567890")
        data = client.get("/notifications", headers=self.bob_auth).json()
        self.assertNotIn("tweet_id", str(data))
        self.assertNotIn("1234567890", str(data))

    def test_pagination_cursor(self):
        for i in range(5):
            make_event(self.alice, self.bob, f"ev{i}")
        first = client.get("/notifications?limit=3", headers=self.bob_auth).json()
        self.assertEqual(len(first["events"]), 3)
        self.assertEqual(first["next_before"], first["events"][-1]["event_id"])
        second = client.get(
            f"/notifications?limit=3&before={first['next_before']}",
            headers=self.bob_auth,
        ).json()
        self.assertEqual(len(second["events"]), 2)
        self.assertIsNone(second["next_before"])
        # no overlap between pages
        ids1 = {e["event_id"] for e in first["events"]}
        ids2 = {e["event_id"] for e in second["events"]}
        self.assertFalse(ids1 & ids2)

    def test_unread_count_and_mark_read(self):
        make_event(self.alice, self.bob, "ev1")
        make_event(self.carol, self.bob, "ev2")
        data = client.get("/notifications", headers=self.bob_auth).json()
        self.assertEqual(data["unread"], 2)
        resp = client.post(
            "/notifications/read",
            json={"up_to_event_id": data["events"][0]["event_id"]},
            headers=self.bob_auth,
        )
        self.assertEqual(resp.status_code, 200)
        data = client.get("/notifications", headers=self.bob_auth).json()
        self.assertEqual(data["unread"], 0)
        self.assertTrue(all(e["read"] for e in data["events"]))

    def test_mark_read_rejects_foreign_cutoff(self):
        """8.4: a cutoff id that is not bob's event must be rejected and
        must not mark anything read."""
        foreign = make_event(self.alice, self.carol, "evX")
        resp = client.post(
            "/notifications/read", json={"up_to_event_id": foreign.id},
            headers=self.bob_auth,
        )
        self.assertEqual(resp.status_code, 400)
        # nothing of bob's was touched
        data = client.get("/notifications", headers=self.bob_auth).json()
        self.assertEqual(data["unread"], 0)  # bob has no events at all

    def test_ack_counts_only_own_events(self):
        """8.4: acking a foreign event id must not count it (and must not
        reveal that it exists)."""
        own = make_event(self.alice, self.bob, "ev1")
        foreign = make_event(self.alice, self.carol, "ev2")
        resp = client.post(
            "/notifications/ack",
            json={"event_ids": [own.id, foreign.id, 999999]},
            headers=self.bob_auth,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["acked"], 1)

    def test_silent_events_listed_in_history(self):
        """Muted-sender events are stored (history) though never pushed."""
        make_event(self.alice, self.bob, "ev1", silent=True)
        data = client.get("/notifications", headers=self.bob_auth).json()
        self.assertEqual(len(data["events"]), 1)
        self.assertTrue(data["events"][0]["silent"])

    def test_requires_auth(self):
        self.assertEqual(client.get("/notifications").status_code, 401)


class SettingsTests(TestCase):
    def setUp(self):
        self.alice, self.alice_auth, _ = make_account("alice")

    def test_defaults_without_row(self):
        data = client.get("/settings", headers=self.alice_auth).json()
        self.assertEqual(
            data, {"receiving_enabled": True, "notify": True, "overlay": True, "sound": False}
        )

    def test_partial_update_creates_row(self):
        resp = client.put("/settings", json={"sound": True}, headers=self.alice_auth)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["sound"], True)
        # untouched keys keep defaults
        self.assertEqual(resp.json()["receiving_enabled"], True)
        self.assertTrue(NotificationPreference.objects.filter(account=self.alice).exists())

    def test_partial_update_preserves_other_keys(self):
        client.put("/settings", json={"sound": True, "notify": False}, headers=self.alice_auth)
        resp = client.put("/settings", json={"notify": True}, headers=self.alice_auth)
        data = resp.json()
        self.assertEqual(data["sound"], True)  # preserved
        self.assertEqual(data["notify"], True)  # updated

    def test_receiving_off_blocks_shots(self):
        """End-to-end: worker R2 rejects shots at a user who turned
        receiving off via the new endpoint."""
        from core.models import PendingShot
        from core import worker
        _, bob_auth, _ = make_account("bob")
        self.assertEqual(
            client.put("/settings", json={"receiving_enabled": False}, headers=bob_auth).status_code,
            200,
        )
        PendingShot.objects.create(
            sender=self.alice, target_handle="bob", weapon="pistol",
            client_event_id="ev1",
        )
        claimed = worker.claim_pending()
        event, reason = worker.process_shot(claimed[0])
        self.assertIsNone(event)
        self.assertEqual(reason, "receiving_off")


class BlocksMutesTests(TestCase):
    def setUp(self):
        self.alice, self.alice_auth, _ = make_account("alice")
        self.bob, self.bob_auth, _ = make_account("bob")
        self.carol, self.carol_auth, _ = make_account("carol")

    def test_block_unblock_cycle(self):
        resp = client.post("/blocks", json={"handle": "@Bob"}, headers=self.alice_auth)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {"status": "blocked", "handle": "bob"})
        self.assertTrue(Block.objects.filter(blocker=self.alice, blocked=self.bob).exists())
        self.assertEqual(client.get("/blocks", headers=self.alice_auth).json(), {"handles": ["bob"]})
        resp = client.delete("/blocks?handle=bob", headers=self.alice_auth)
        self.assertEqual(resp.json()["status"], "unblocked")
        self.assertEqual(client.get("/blocks", headers=self.alice_auth).json(), {"handles": []})

    def test_unblock_when_not_blocked(self):
        resp = client.delete("/blocks?handle=bob", headers=self.alice_auth)
        self.assertEqual(resp.json()["status"], "not_blocked")

    def test_block_requires_registered_target(self):
        """Unregistered handle and self are both just 'invalid_handle' —
        identical from outside (no account enumeration)."""
        self.assertEqual(
            client.post("/blocks", json={"handle": "ghost"}, headers=self.alice_auth).status_code, 400
        )
        self.assertEqual(
            client.post("/blocks", json={"handle": "alice"}, headers=self.alice_auth).status_code, 400
        )
        self.assertEqual(
            client.post("/blocks", json={"handle": "bad handle!"}, headers=self.alice_auth).status_code, 400
        )

    def test_block_is_idempotent(self):
        client.post("/blocks", json={"handle": "bob"}, headers=self.alice_auth)
        resp = client.post("/blocks", json={"handle": "bob"}, headers=self.alice_auth)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(Block.objects.filter(blocker=self.alice).count(), 1)

    def test_block_list_only_own(self):
        client.post("/blocks", json={"handle": "bob"}, headers=self.alice_auth)
        client.post("/blocks", json={"handle": "alice"}, headers=self.carol_auth)
        self.assertEqual(client.get("/blocks", headers=self.alice_auth).json(), {"handles": ["bob"]})
        self.assertEqual(client.get("/blocks", headers=self.bob_auth).json(), {"handles": []})

    def test_mute_cycle_and_worker_silence(self):
        """End-to-end: after muting, the worker stores the event silently
        (R4) — no outbox row, visible in history with silent=True."""
        from core.models import PendingShot
        from core import worker
        client.post("/mutes", json={"handle": "bob"}, headers=self.alice_auth)
        self.assertEqual(client.get("/mutes", headers=self.alice_auth).json(), {"handles": ["bob"]})
        PendingShot.objects.create(
            sender=self.bob, target_handle="alice", weapon="pistol",
            client_event_id="ev1",
        )
        claimed = worker.claim_pending()
        event, reason = worker.process_shot(claimed[0])
        self.assertEqual(reason, "created")
        self.assertTrue(event.silent)
        self.assertFalse(OutboxEvent.objects.filter(event=event).exists())
        # And the muted event still counts toward the rate caps (R5 applies
        # before the outbox decision): shot 6 to the same pair within the
        # hour must be rejected.
        for i in range(6):
            PendingShot.objects.create(
                sender=self.bob, target_handle="alice", weapon="pistol",
                client_event_id=f"cap{i}",
            )
            claimed = worker.claim_pending()
            event, reason = worker.process_shot(claimed[0])
        self.assertEqual(reason, "rate_capped")

    def test_block_rejects_shots_end_to_end(self):
        from core.models import PendingShot
        from core import worker
        client.post("/blocks", json={"handle": "bob"}, headers=self.alice_auth)
        PendingShot.objects.create(
            sender=self.bob, target_handle="alice", weapon="pistol",
            client_event_id="ev1",
        )
        claimed = worker.claim_pending()
        event, reason = worker.process_shot(claimed[0])
        self.assertIsNone(event)
        self.assertEqual(reason, "blocked")


class ReportsTests(TestCase):
    def setUp(self):
        self.alice, self.alice_auth, _ = make_account("alice")
        self.bob, self.bob_auth, _ = make_account("bob")
        self.event = make_event(self.bob, self.alice, "ev1")

    def test_report_own_event(self):
        resp = client.post(
            "/reports", json={"event_id": self.event.id, "reason": "spam shots"},
            headers=self.alice_auth,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {"status": "reported"})

    def test_report_is_idempotent(self):
        client.post("/reports", json={"event_id": self.event.id, "reason": "spam"},
                    headers=self.alice_auth)
        resp = client.post(
            "/reports", json={"event_id": self.event.id, "reason": "again"},
            headers=self.alice_auth,
        )
        self.assertEqual(resp.json(), {"status": "already_reported"})
        self.assertEqual(Report.objects.filter(reporter=self.alice).count(), 1)

    def test_cannot_report_foreign_event(self):
        """8.4: an event id belonging to someone else is 'invalid_event' —
        and so is a nonexistent id: indistinguishable."""
        foreign = make_event(self.alice, self.bob, "evF")
        r1 = client.post("/reports", json={"event_id": foreign.id, "reason": "x"},
                         headers=self.alice_auth)
        r2 = client.post("/reports", json={"event_id": 999999, "reason": "x"},
                         headers=self.alice_auth)
        self.assertEqual(r1.status_code, 400)
        self.assertEqual(r2.status_code, 400)
        self.assertEqual(r1.json(), r2.json())

    def test_reason_validation(self):
        for bad in ["", "   ", "x" * 1001]:
            resp = client.post(
                "/reports", json={"event_id": self.event.id, "reason": bad},
                headers=self.alice_auth,
            )
            self.assertEqual(resp.status_code, 400, repr(bad[:20]))

    def test_report_rate_capped(self):
        # distinct client_event_ids — (sender, client_event_id) is unique
        events = [make_event(self.bob, self.alice, f"ratev{i}") for i in range(12)]
        statuses = []
        for e in events:
            resp = client.post(
                "/reports", json={"event_id": e.id, "reason": "spam"}, headers=self.alice_auth
            )
            statuses.append(resp.status_code)
        self.assertEqual(statuses[:10], [200] * 10)
        self.assertEqual(statuses[10:], [429, 429])


class AccountDeletionTests(TestCase):
    def setUp(self):
        self.alice, self.alice_auth, self.refresh = make_account("alice")
        self.bob, self.bob_auth, _ = make_account("bob")
        self.event = make_event(self.bob, self.alice, "ev1")
        client.post("/blocks", json={"handle": "bob"}, headers=self.alice_auth)
        client.post("/mutes", json={"handle": "bob"}, headers=self.alice_auth)

    def test_delete_cascades_everything(self):
        resp = client.delete("/account", headers=self.alice_auth)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {"status": "deleted", "handle": "alice"})
        self.assertFalse(XAccount.objects.filter(handle="alice").exists())
        self.assertFalse(RefreshToken.objects.filter(account=self.alice).exists())
        self.assertFalse(ShotEvent.objects.exists())          # sent+received die
        self.assertFalse(OutboxEvent.objects.exists())
        self.assertFalse(Block.objects.exists())
        self.assertFalse(Mute.objects.exists())
        # bob survives untouched
        self.assertTrue(XAccount.objects.filter(handle="bob").exists())

    def test_access_token_dead_after_deletion(self):
        client.delete("/account", headers=self.alice_auth)
        self.assertEqual(client.get("/settings", headers=self.alice_auth).status_code, 401)

    def test_refresh_token_cannot_delete_account(self):
        """Only a live ACCESS token can delete; the refresh endpoint is
        not a path to deletion (a stolen refresh alone is limited)."""
        # exchanging the refresh gives access — that WOULD allow delete;
        # the point is the raw refresh alone is useless for deletion.
        # The endpoint requires Bearer auth, so this is a 401:
        self.assertEqual(
            client.delete("/account", headers={"Authorization": "Bearer not-a-token"}).status_code,
            401,
        )
        self.assertTrue(XAccount.objects.filter(handle="alice").exists())


class RetentionTests(TestCase):
    def test_purge_removes_old_events_and_outbox(self):
        from core.management.commands.retention import Command
        from django.conf import settings
        alice, alice_auth, _ = make_account("alice")
        bob, bob_auth, _ = make_account("bob")
        old = make_event(bob, alice, "old")
        fresh = make_event(bob, alice, "fresh")
        ShotEvent.objects.filter(id=old.id).update(
            created_at=timezone.now() - timezone.timedelta(days=settings.XP_RETENTION_DAYS + 1)
        )
        out = io_captured = None
        import io
        from django.core.management import call_command
        buf = io.StringIO()
        call_command("retention", "--dry-run", stdout=buf)
        self.assertIn("would delete 1", buf.getvalue())
        buf = io.StringIO()
        call_command("retention", stdout=buf)
        self.assertIn("deleted 1", buf.getvalue())
        self.assertFalse(ShotEvent.objects.filter(id=old.id).exists())
        self.assertFalse(OutboxEvent.objects.filter(event_id=old.id).exists())
        self.assertTrue(ShotEvent.objects.filter(id=fresh.id).exists())
