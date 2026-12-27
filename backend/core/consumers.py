"""Channels consumers: the real /ws/v1/events protocol (Phase 4).

Protocol (Phase 0 report §4.2 + §8.5):

Connect:
  ws://.../ws/v1/events?ticket=<one-time ticket>
  - the ticket is consumed ATOMICALLY (conditional UPDATE); a second
    connect with the same ticket — even racing the first — loses;
  - on success the socket joins group "acct_<id>", receives "hello",
    then a "resync" of undelivered events (at-least-once: the client
    dedups by event_id).

Server -> client messages:
  {"type": "hello", "account": <handle>}
  {"type": "resync", "events": [...], "unread": N}
  {"type": "shot", "event_id": ..., "sender_handle": ..., "weapon": ...,
   "created_at": ...}                 — live push for a NEW event
  {"type": "acked", "count": N} / {"type": "read_ok", "count": N}
  {"type": "error", "code": "..."}

Client -> server messages:
  {"type": "ack", "event_ids": [...]}    — mark delivered (max 50)
  {"type": "read", "up_to_event_id": N}  — mark read (badge reset)

tweet_id is NEVER sent over the wire (report §8.1).
"""
import hashlib

from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncJsonWebsocketConsumer
from django.utils import timezone

from core.models import ShotEvent, WsTicket

RESYNC_LIMIT = 100
ACK_LIMIT = 50


def account_group(account_id: int) -> str:
    # channels group names allow only alphanumerics/hyphens/underscores/
    # dots — "account:<id>" would be rejected, so underscore it is.
    return f"acct_{account_id}"


def _event_row(event):
    """Wire shape — no tweet_id, ever (report §8.1)."""
    return {
        "event_id": event.id,
        "sender_handle": event.sender.handle,
        "weapon": event.weapon,
        "created_at": event.created_at.isoformat(),
        "read": event.read_at is not None,
    }


class EventsConsumer(AsyncJsonWebsocketConsumer):
    """One socket per authenticated account, ticket-authenticated."""

    async def connect(self):
        ticket = self.scope.get("query_string", b"").decode()
        ticket = ticket.removeprefix("ticket=")
        account_id = await self._consume_ticket(ticket)
        if account_id is None:
            # Bad, expired, used ticket — or no ticket at all: same answer.
            await self.close(code=4001)
            return
        self.account_id = account_id
        await self.channel_layer.group_add(account_group(account_id), self.channel_name)
        await self.accept()
        await self.send_json(
            {"type": "hello", "account": await self._account_handle()}
        )
        # Resync right after connect: undelivered events from the DB (the
        # source of truth), so a gap between worker push and socket
        # lifetime can never lose an attack (report §8.5).
        await self.send_json(await self._resync())

    async def disconnect(self, code):
        if getattr(self, "account_id", None) is not None:
            await self.channel_layer.group_discard(
                account_group(self.account_id), self.channel_name
            )

    async def receive_json(self, content, **kwargs):
        msg_type = content.get("type")
        if msg_type == "ack":
            ids = content.get("event_ids") or []
            if not isinstance(ids, list) or len(ids) > ACK_LIMIT or not all(
                isinstance(i, int) for i in ids
            ):
                await self.send_json({"type": "error", "code": "bad_ack"})
                return
            count = await self._ack(ids)
            await self.send_json({"type": "acked", "count": count})
        elif msg_type == "read":
            up_to = content.get("up_to_event_id")
            if not isinstance(up_to, int):
                await self.send_json({"type": "error", "code": "bad_read"})
                return
            count = await self._read(up_to)
            if count is None:
                await self.send_json({"type": "error", "code": "invalid_event"})
            else:
                await self.send_json({"type": "read_ok", "count": count})
        elif msg_type == "ping":
            # Heartbeat from the extension client: keep the socket warm.
            # No reply frame — an open socket IS the health signal.
            return
        else:
            await self.send_json({"type": "error", "code": "unknown_type"})

    # --- group push handler ---------------------------------------------------

    async def shot_push(self, message):
        """Called when the publisher sends to this account's group."""
        await self.send_json(
            {
                "type": "shot",
                "event_id": message["event_id"],
                "sender_handle": message["sender_handle"],
                "weapon": message["weapon"],
                "created_at": message["created_at"],
            }
        )

    # --- DB helpers (sync, wrapped by channels) -------------------------------

    @database_sync_to_async
    def _consume_ticket(self, raw):
        """Atomic single-use consumption: UPDATE the ticket only if
        unconsumed; the row lock makes a racing second connect lose."""
        from django.db import transaction

        if not raw:
            return None
        token_hash = hashlib.sha256(raw.encode()).hexdigest()
        with transaction.atomic():
            ticket = WsTicket.objects.select_for_update().filter(
                token_hash=token_hash,
                consumed_at__isnull=True,
                expires_at__gt=timezone.now(),
            ).first()
            if ticket is None:
                return None
            ticket.consumed_at = timezone.now()
            ticket.save(update_fields=["consumed_at"])
            return ticket.account_id

    @database_sync_to_async
    def _account_handle(self):
        from core.models import XAccount

        return XAccount.objects.get(id=self.account_id).handle

    @database_sync_to_async
    def _resync(self):
        """Undelivered own events, oldest first (client dedups by id)."""
        events = list(
            ShotEvent.objects.filter(
                recipient_id=self.account_id, delivered_at__isnull=True
            )
            .select_related("sender")
            .order_by("id")[:RESYNC_LIMIT]
        )
        unread = ShotEvent.objects.filter(
            recipient_id=self.account_id, read_at__isnull=True
        ).count()
        return {
            "type": "resync",
            "events": [_event_row(e) for e in events],
            "unread": unread,
        }

    @database_sync_to_async
    def _ack(self, event_ids):
        """delivered_at = now for OWN undelivered events only (foreign ids
        are ignored — no existence oracle)."""
        return ShotEvent.objects.filter(
            recipient_id=self.account_id,
            id__in=event_ids,
            delivered_at__isnull=True,
        ).update(delivered_at=timezone.now())

    @database_sync_to_async
    def _read(self, up_to_event_id):
        """read_at for own events up to an OWNED cutoff (rule 8.4).

        Returns None if the cutoff is not the caller's event."""
        own = ShotEvent.objects.filter(
            recipient_id=self.account_id, id=up_to_event_id
        ).exists()
        if not own:
            return None
        return ShotEvent.objects.filter(
            recipient_id=self.account_id,
            id__lte=up_to_event_id,
            read_at__isnull=True,
        ).update(read_at=timezone.now())
