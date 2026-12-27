"""Phase 4 tests: realtime protocol — tickets, push, resync, ack, read.

These exercise the ACTUAL websocket stack: channels' Communicator drives
the real EventsConsumer through the real channel layer (InMemory in
tests, Redis in production) — no mocks of the consumer itself. The
publisher side is the real worker `publish_outbox` / `on_commit` path.
"""
import hashlib
import json


async def _recv_json(comm):
    return json.loads(await comm.receive_from())


async def _send_json(comm, obj):
    await comm.send_to(json.dumps(obj))


def _ws(raw_ticket):
    """Open a REAL websocket connection to /ws/v1/events."""
    from channels.testing import WebsocketCommunicator
    from xpistol.asgi import application

    comm = WebsocketCommunicator(
        application, f"/ws/v1/events?ticket={raw_ticket}"
    )
    # JSON helpers the communicator lacks
    comm.receive_json = lambda: _recv_json(comm)
    comm.send_json = lambda obj: _send_json(comm, obj)
    return comm


from channels.db import database_sync_to_async
from channels.testing import ApplicationCommunicator  # noqa: F401 (doc hint)
from django.test import TestCase, TransactionTestCase
from django.utils import timezone
from ninja.testing import TestClient

from core import tokens
from core.api import api
from core.models import OutboxEvent, ShotEvent, WsTicket, XAccount

client = TestClient(api)


def make_account(handle):
    account = XAccount.objects.create(handle=handle, verified_at=timezone.now())
    raw_refresh = tokens.issue_refresh_token(account)
    access = tokens.issue_access_token(account.id)
    return account, {"Authorization": f"Bearer {access}"}, raw_refresh


def make_event(sender, recipient, client_event_id, weapon="pistol", silent=False):
    event = ShotEvent.objects.create(
        sender=sender,
        recipient=recipient,
        client_event_id=client_event_id,
        weapon=weapon,
        silent=silent,
    )
    if not silent:
        OutboxEvent.objects.create(event=event)
    return event


def make_ticket(account):
    """Direct DB ticket creation (what POST /v1/ws/ticket does)."""
    raw = tokens.issue_access_token(account.id) + secrets_hex(8)
    ticket = WsTicket.objects.create(
        account=account,
        token_hash=hashlib.sha256(raw.encode()).hexdigest(),
        expires_at=timezone.now() + timezone.timedelta(seconds=60),
    )
    return ticket, raw


def secrets_hex(n=16):
    import secrets

    return secrets.token_hex(n)


class TicketEndpointTests(TestCase):
    """REST side: issuing tickets."""

    def setUp(self):
        self.alice, self.alice_auth, _ = make_account("alice")

    def test_issue_ticket(self):
        resp = client.post("/ws/ticket", headers=self.alice_auth)
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertIn("ticket", data)
        self.assertEqual(data["expires_in"], 60)
        # only the hash is stored
        self.assertTrue(
            WsTicket.objects.filter(
                token_hash=hashlib.sha256(data["ticket"].encode()).hexdigest()
            ).exists()
        )
        self.assertFalse(
            WsTicket.objects.exclude(
                token_hash=hashlib.sha256(data["ticket"].encode()).hexdigest()
            ).exists()
        )

    def test_requires_auth(self):
        self.assertEqual(client.post("/ws/ticket").status_code, 401)


class TicketModelTests(TestCase):
    """DB side: single-use semantics via the conditional-UPDATE path the
    consumer uses (this is the synchronous core of _consume_ticket)."""

    def setUp(self):
        self.alice, _, _ = make_account("alice")
        self.ticket, self.raw = make_ticket(self.alice)

    def test_consume_once(self):
        from django.db import transaction

        def consume(raw):
            with transaction.atomic():
                t = WsTicket.objects.select_for_update().filter(
                    token_hash=hashlib.sha256(raw.encode()).hexdigest(),
                    consumed_at__isnull=True,
                    expires_at__gt=timezone.now(),
                ).first()
                if t is None:
                    return None
                t.consumed_at = timezone.now()
                t.save(update_fields=["consumed_at"])
                return t.account_id

        self.assertEqual(consume(self.raw), self.alice.id)   # first wins
        self.assertIsNone(consume(self.raw))                 # reuse loses

    def test_expired_ticket_rejected(self):
        WsTicket.objects.filter(id=self.ticket.id).update(
            expires_at=timezone.now() - timezone.timedelta(seconds=1)
        )
        row = WsTicket.objects.filter(
            token_hash=hashlib.sha256(self.raw.encode()).hexdigest(),
            consumed_at__isnull=True,
            expires_at__gt=timezone.now(),
        ).first()
        self.assertIsNone(row)


import pytest  # noqa: E402
pytestmark = pytest.mark.asyncio  # not enforced (django test runner); see below

# --- live websocket tests (async) ---------------------------------------------
#
# Django's TestCase is sync; websocket tests need the async event loop.
# We use channels' Communicator inside Django's TestCase via
# `async_to_sync`-free approach: Django's own test runner supports
# async_to_sync of an async method per test (TestCase.async_to_sync in
# Django 4+, via `sync_to_async`... simplest correct approach:
# asgiref.async_to_sync around an async helper).


class RealtimeProtocolTests(TransactionTestCase):
    """Full-stack websocket tests through the real consumer.

    TransactionTestCase: WebsocketCommunicator runs its own event loop
    and DB access happens outside TestCase's atomic block."""

    def setUp(self):
        from channels.layers import get_channel_layer
        from asgiref.sync import async_to_sync

        self.alice, self.alice_auth, _ = make_account("alice")
        self.bob, self.bob_auth, _ = make_account("bob")
        self.layer = get_channel_layer()
        self.run = async_to_sync

    async def _connect(self, raw_ticket, communicator_factory):
        comm = communicator_factory()
        await comm.connect()
        return comm

    # helper wrappers ------------------------------------------------------

    def _ws(self, raw_ticket):
        return _ws(raw_ticket)

    def _run_ws(self, coro):
        from asgiref.sync import async_to_sync

        return async_to_sync(lambda: coro)()

    # tests ------------------------------------------------------------------

    def test_connect_hello_resync_and_reuse_rejected(self):
        make_event(self.bob, self.alice, "ev1")  # undelivered, sync context
        ticket, raw = make_ticket(self.alice)

        async def scenario():
            comm = self._ws(raw)
            connected, _ = await comm.connect()
            assert connected
            hello = await comm.receive_json()
            assert hello == {"type": "hello", "account": "alice"}
            resync = await comm.receive_json()
            assert resync["type"] == "resync"
            assert len(resync["events"]) == 1
            assert resync["events"][0]["sender_handle"] == "bob"
            assert "tweet_id" not in str(resync)  # §8.1 on the wire too
            await comm.disconnect()
            # reuse of the same ticket must fail
            comm2 = self._ws(raw)
            connected2, _ = await comm2.connect()
            assert not connected2
            await comm2.disconnect()

        self.run(scenario)()

    def test_connect_without_ticket_rejected(self):
        async def scenario():
            comm = self._ws("")
            connected, _ = await comm.connect()
            assert not connected
            await comm.disconnect()
            comm = self._ws("garbage")
            connected, _ = await comm.connect()
            assert not connected
            await comm.disconnect()

        self.run(scenario)()

    def test_live_push_and_ack_read(self):
        ticket, raw = make_ticket(self.alice)

        async def scenario():
            comm = self._ws(raw)
            connected, _ = await comm.connect()
            assert connected
            await comm.receive_json()  # hello
            await comm.receive_json()  # resync (empty)
            # worker pushes: this is exactly what publish_outbox does
            from core.consumers import account_group

            event = await database_sync_to_async(lambda: make_event(
                self.bob, self.alice, "ev2"
            ))()
            # worker pushes: this is exactly what publish_outbox does
            from core.consumers import account_group

            await self.layer.group_send(
                account_group(self.alice.id),
                {
                    "type": "shot.push",
                    "event_id": event.id,
                    "sender_handle": "bob",
                    "weapon": event.weapon,
                    "created_at": event.created_at.isoformat(),
                },
            )
            shot = await comm.receive_json()
            assert shot == {
                "type": "shot",
                "event_id": event.id,
                "sender_handle": "bob",
                "weapon": "pistol",
                "created_at": event.created_at.isoformat(),
            }
            # ack: delivered
            await comm.send_json({"type": "ack", "event_ids": [event.id]})
            acked = await comm.receive_json()
            assert acked == {"type": "acked", "count": 1}
            await database_sync_to_async(lambda: None)()  # yield
            # read: badge
            await comm.send_json({"type": "read", "up_to_event_id": event.id})
            read = await comm.receive_json()
            assert read == {"type": "read_ok", "count": 1}
            await comm.disconnect()
            # DB state: delivered AND read
            def check():
                event.refresh_from_db()
                assert event.delivered_at is not None
                assert event.read_at is not None
            await database_sync_to_async(check)()

        self.run(scenario)()

    def test_resync_after_reconnect_only_undelivered(self):
        e1 = make_event(self.bob, self.alice, "ev1")
        e2 = make_event(self.bob, self.alice, "ev2")
        # e1 was delivered in a previous session
        ShotEvent.objects.filter(id=e1.id).update(delivered_at=timezone.now())
        ticket, raw = make_ticket(self.alice)

        async def scenario():
            comm = self._ws(raw)
            connected, _ = await comm.connect()
            assert connected
            await comm.receive_json()  # hello
            resync = await comm.receive_json()
            ids = [e["event_id"] for e in resync["events"]]
            assert ids == [e2.id]  # only the undelivered one
            await comm.disconnect()

        self.run(scenario)()

    def test_ack_scoping_own_events_only(self):
        own = make_event(self.bob, self.alice, "ev1")
        foreign = make_event(self.alice, self.bob, "evF")
        ticket, raw = make_ticket(self.alice)

        async def scenario():
            comm = self._ws(raw)
            connected, _ = await comm.connect()
            assert connected
            await comm.receive_json()  # hello
            await comm.receive_json()  # resync
            await comm.send_json(
                {"type": "ack", "event_ids": [own.id, foreign.id, 999999]}
            )
            acked = await comm.receive_json()
            assert acked == {"type": "acked", "count": 1}  # own only
            await comm.send_json({"type": "read", "up_to_event_id": foreign.id})
            err = await comm.receive_json()
            assert err == {"type": "error", "code": "invalid_event"}
            await comm.disconnect()

            def check():
                foreign.refresh_from_db()
                assert foreign.delivered_at is None  # untouched
            await database_sync_to_async(check)()

        self.run(scenario)()

    def test_bad_messages_get_errors(self):
        ticket, raw = make_ticket(self.alice)

        async def scenario():
            comm = self._ws(raw)
            connected, _ = await comm.connect()
            assert connected
            await comm.receive_json()  # hello
            await comm.receive_json()  # resync
            await comm.send_json({"type": "wat"})
            assert (await comm.receive_json())["code"] == "unknown_type"
            await comm.send_json({"type": "ack", "event_ids": "nope"})
            assert (await comm.receive_json())["code"] == "bad_ack"
            await comm.send_json({"type": "read", "up_to_event_id": "x"})
            assert (await comm.receive_json())["code"] == "bad_read"
            await comm.disconnect()

        self.run(scenario)()

    def test_ping_heartbeat_silent(self):
        """The extension heartbeat: no reply, no error, socket stays up."""
        ticket, raw = make_ticket(self.alice)

        async def scenario():
            comm = self._ws(raw)
            connected, _ = await comm.connect()
            assert connected
            await comm.receive_json()  # hello
            await comm.receive_json()  # resync
            for _ in range(3):
                await comm.send_json({"type": "ping"})
            # still alive: a subsequent command gets its normal reply
            await comm.send_json({"type": "ack", "event_ids": []})
            acked = await comm.receive_json()
            assert acked == {"type": "acked", "count": 0}
            await comm.disconnect()

        self.run(scenario)()


class PublisherTests(TransactionTestCase):
    """The worker-side publisher (on_commit / publish_outbox / rescue)."""

    def setUp(self):
        self.alice, _, _ = make_account("alice")
        self.bob, self.bob_auth, _ = make_account("bob")

    def test_publish_outbox_marks_published(self):
        from core import worker

        event = make_event(self.bob, self.alice, "ev1")
        outbox = OutboxEvent.objects.get(event=event)
        self.assertIsNone(outbox.published_at)
        worker.publish_outbox(outbox.id)
        outbox.refresh_from_db()
        self.assertIsNotNone(outbox.published_at)
        # idempotent: a second run is a no-op (already published filter)
        worker.publish_outbox(outbox.id)  # must not raise

    def test_publish_unpublished_rescues_orphans(self):
        from core import worker

        event = make_event(self.bob, self.alice, "ev1")
        outbox = OutboxEvent.objects.get(event=event)
        # simulate a crash between commit and publish: published_at NULL
        rescued = worker.publish_unpublished()
        self.assertEqual(rescued, 1)
        outbox.refresh_from_db()
        self.assertIsNotNone(outbox.published_at)
        self.assertEqual(worker.publish_unpublished(), 0)  # drained

    def test_worker_run_publishes_after_commit(self):
        """End-to-end: process a PendingShot through the real worker path
        and confirm the push reaches the account's channel group."""
        from asgiref.sync import async_to_sync
        from channels.testing import WebsocketCommunicator

        from core import worker
        from core.consumers import account_group
        from core.models import PendingShot

        # capture group_send traffic on the real layer
        from channels.layers import get_channel_layer

        layer = get_channel_layer()
        received = []
        original_send = layer.group_send

        async def spy(group, message):
            received.append((group, message))
            return await original_send(group, message)

        layer.group_send = spy

        PendingShot.objects.create(
            sender=self.bob, target_handle="alice", weapon="pistol",
            client_event_id="ev1",
        )
        claimed = worker.claim_pending()
        event, reason = worker.process_shot(claimed[0])
        self.assertEqual(reason, "created")
        # process_shot ran inside TestCase's atomic block: force the
        # on_commit hooks (what a real commit would do).
        from django.test.utils import CaptureQueriesContext  # noqa: F401
        from django.db import connection
        connection.run_and_clear_commit_hooks()

        groups = [g for g, _ in received]
        self.assertIn(account_group(self.alice.id), groups)
        msg = dict(received[-1][1])
        self.assertEqual(msg["event_id"], event.id)
        self.assertEqual(msg["sender_handle"], "bob")
        outbox = OutboxEvent.objects.get(event=event)
        self.assertIsNotNone(outbox.published_at)
