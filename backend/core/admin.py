"""Django Admin for staff: abuse review and account management.

End users never log in here (their identity is XAccount + refresh tokens).
"""

from django.contrib import admin

from core.models import (
    Block,
    Mute,
    NotificationPreference,
    OutboxEvent,
    PendingShot,
    RefreshToken,
    RegistrationAttempt,
    Report,
    ShotEvent,
    XAccount,
)


class NotificationPreferenceInline(admin.TabularInline):
    model = NotificationPreference
    extra = 0
    can_delete = False


@admin.register(XAccount)
class XAccountAdmin(admin.ModelAdmin):
    list_display = ("handle", "created_at", "verified_at")
    search_fields = ("handle",)
    inlines = [NotificationPreferenceInline]


@admin.register(RegistrationAttempt)
class RegistrationAttemptAdmin(admin.ModelAdmin):
    list_display = ("handle", "status", "issued_at", "expires_at", "consumed_at")
    list_filter = ("status",)
    search_fields = ("handle", "code")


@admin.register(RefreshToken)
class RefreshTokenAdmin(admin.ModelAdmin):
    list_display = ("account", "created_at", "expires_at", "revoked_at")
    search_fields = ("account__handle", "token_hash")


@admin.register(PendingShot)
class PendingShotAdmin(admin.ModelAdmin):
    list_display = ("id", "sender", "target_handle", "weapon", "status", "attempts", "received_at")
    list_filter = ("status", "weapon")
    search_fields = ("sender__handle", "target_handle", "client_event_id")


@admin.register(ShotEvent)
class ShotEventAdmin(admin.ModelAdmin):
    list_display = (
        "id", "sender", "recipient", "weapon", "silent", "created_at", "delivered_at", "read_at",
    )
    list_filter = ("weapon", "silent")
    search_fields = ("sender__handle", "recipient__handle", "client_event_id")


@admin.register(OutboxEvent)
class OutboxEventAdmin(admin.ModelAdmin):
    list_display = ("event_id", "published_at")


@admin.register(Block)
class BlockAdmin(admin.ModelAdmin):
    list_display = ("blocker", "blocked", )
    search_fields = ("blocker__handle", "blocked__handle")


@admin.register(Mute)
class MuteAdmin(admin.ModelAdmin):
    list_display = ("blocker", "muted")
    search_fields = ("blocker__handle", "muted__handle")


@admin.register(Report)
class ReportAdmin(admin.ModelAdmin):
    # Abuse review only: tweet_id stays visible to admins (8.1 — internal),
    # never exposed through the client API.
    list_display = ("reporter", "sender", "recipient", "created_at")
    search_fields = ("reporter__handle", "event__sender__handle", "event__recipient__handle")

    @admin.display(description="sender")
    def sender(self, obj):
        return obj.event.sender.handle if obj.event else "—"

    @admin.display(description="recipient")
    def recipient(self, obj):
        return obj.event.recipient.handle if obj.event else "—"
