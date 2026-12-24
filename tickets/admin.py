from django.contrib import admin

from .models import Attachment, Category, Comment, Ticket, TimeEntry


class CommentInline(admin.StackedInline):
    model = Comment
    extra = 0
    fields = ("author", "body", "is_public", "kind", "created_at")
    readonly_fields = ("created_at",)


class AttachmentInline(admin.TabularInline):
    model = Attachment
    extra = 0
    fields = ("file", "filename", "content_type", "size", "uploaded_by")


class TimeEntryInline(admin.TabularInline):
    model = TimeEntry
    extra = 0
    fields = ("user", "seconds", "created_at")
    readonly_fields = ("created_at",)


@admin.register(Ticket)
class TicketAdmin(admin.ModelAdmin):
    list_display = ("id", "summary", "status", "priority", "requester", "assignee", "category", "created_at")
    list_filter = ("status", "priority", "source", "category", "assignee")
    search_fields = ("id", "summary", "description", "requester__display_name", "requester__email")
    raw_id_fields = ("requester", "assignee", "created_by", "parent", "merged_into")
    filter_horizontal = ("watchers", "devices")
    date_hierarchy = "created_at"
    inlines = [CommentInline, AttachmentInline, TimeEntryInline]


admin.site.register(Category)
