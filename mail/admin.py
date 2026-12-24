from django.contrib import admin

from .models import MailMessage, MailRule


@admin.register(MailRule)
class MailRuleAdmin(admin.ModelAdmin):
    list_display = ("order", "name", "enabled", "sender", "subject", "body", "action", "folder", "category")
    list_display_links = ("name",)
    list_editable = ("order", "enabled")
    list_filter = ("action", "enabled")
    raw_id_fields = ("created_by",)


@admin.register(MailMessage)
class MailMessageAdmin(admin.ModelAdmin):
    list_display = ("received_at", "from_address", "subject", "decision", "state", "rule", "ticket")
    list_filter = ("decision", "state")
    search_fields = ("from_address", "subject", "internet_message_id")
    raw_id_fields = ("ticket", "rule", "handled_by")
    readonly_fields = [f.name for f in MailMessage._meta.fields]
