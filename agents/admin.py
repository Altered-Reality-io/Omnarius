from django.contrib import admin

from .models import Agent, BlockedAgent


@admin.register(Agent)
class AgentAdmin(admin.ModelAdmin):
    list_display = ("hostname", "kind", "status", "uid", "device", "agent_version", "last_contact_at", "last_report_at")
    list_filter = ("kind", "status")
    search_fields = ("hostname", "uid", "serial_number", "smbios_uuid")
    raw_id_fields = ("device", "approved_by")
    readonly_fields = ("token_hash", "enrolled_at", "pending_snapshot")


@admin.register(BlockedAgent)
class BlockedAgentAdmin(admin.ModelAdmin):
    list_display = ("hostname", "uid", "serial_number", "blocked_at", "blocked_by", "attempts", "last_attempt_at")
    search_fields = ("hostname", "uid", "serial_number")
    raw_id_fields = ("blocked_by",)
