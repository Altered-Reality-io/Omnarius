from django.contrib import admin
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin

from . import twofactor
from .models import SpiceworksAlias, User


@admin.action(description="Reset two-factor sign-in (lost phone)")
def reset_two_factor(modeladmin, request, queryset):
    for user in queryset:
        twofactor.turn_off(user)
    modeladmin.message_user(request, f"Two-factor reset for {queryset.count()}; they set it up again at "
                                     "their next sign-in if it's required for them.")


@admin.register(User)
class UserAdmin(BaseUserAdmin):
    actions = [reset_two_factor]
    list_display = ("username", "display_name", "email", "role", "department", "is_active")
    list_filter = ("role", "is_active", "department")
    search_fields = ("username", "display_name", "first_name", "last_name", "email")
    fieldsets = BaseUserAdmin.fieldsets + (
        ("Helpdesk", {"fields": ("role", "display_name", "title", "department", "location",
                                 "office_phone", "cell_phone", "entra_oid", "spiceworks_id")}),
    )


@admin.register(SpiceworksAlias)
class SpiceworksAliasAdmin(admin.ModelAdmin):
    list_display = ("spiceworks_id", "user", "note")
