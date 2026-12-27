"""WebSocket routing (Phase 4 implements the real protocol).

Phase 1 keeps a stub consumer so the ASGI stack and channel layer wiring can
be exercised in tests. Real protocol per the Phase 0 report: connect with a
one-time ticket, receive events for the account's group, ack after render.
"""
from django.urls import re_path

from core import consumers

websocket_urlpatterns = [
    re_path(r"^ws/v1/events$", consumers.EventsConsumer.as_asgi()),
]
