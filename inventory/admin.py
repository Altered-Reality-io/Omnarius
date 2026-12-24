from django.contrib import admin

from .models import AssetType, CustomField, Device, Site, DeviceFile, DeviceStatus, Disk, NetworkAdapter, Software, SoftwareInstall, SoftwareLicense


class DiskInline(admin.TabularInline):
    model = Disk
    extra = 0


class AdapterInline(admin.TabularInline):
    model = NetworkAdapter
    extra = 0


class SoftwareInstallInline(admin.TabularInline):
    model = SoftwareInstall
    extra = 0
    raw_id_fields = ("software",)


class DeviceFileInline(admin.TabularInline):
    model = DeviceFile
    extra = 0
    fields = ("file", "filename", "description", "uploaded_by", "created_at")
    readonly_fields = ("created_at",)


@admin.register(Device)
class DeviceAdmin(admin.ModelAdmin):
    list_display = ("hostname", "asset_type", "manufacturer", "model", "serial_number",
                    "os_name", "current_user", "last_seen_at")
    list_filter = ("status", "site", "asset_type", "is_virtual", "manufacturer", "os_name", "retired")
    search_fields = ("hostname", "serial_number", "asset_tag", "current_user", "ip_address", "mac_address")
    raw_id_fields = ("primary_user",)
    inlines = [DeviceFileInline, DiskInline, AdapterInline, SoftwareInstallInline]


@admin.register(Software)
class SoftwareAdmin(admin.ModelAdmin):
    list_display = ("name", "vendor")
    search_fields = ("name", "vendor")


@admin.register(SoftwareLicense)
class SoftwareLicenseAdmin(admin.ModelAdmin):
    list_display = ("__str__", "seat_limit", "updated_at")
    search_fields = ("software__name", "notes")
    filter_horizontal = ("software",)
    exclude = ("key",)  # shown (and logged) on the Licenses page only


@admin.register(DeviceStatus)
class DeviceStatusAdmin(admin.ModelAdmin):
    list_display = ("name", "description", "color", "order", "device_count")
    list_editable = ("color", "order")
    search_fields = ("name",)

    @admin.display(description="Assets")
    def device_count(self, obj):
        return obj.devices.count()


@admin.register(CustomField)
class CustomFieldAdmin(admin.ModelAdmin):
    list_display = ("name", "kind", "for_types", "remind_days", "order")
    list_editable = ("order",)
    list_filter = ("kind", "types")
    filter_horizontal = ("types",)

    @admin.display(description="Shown on")
    def for_types(self, obj):
        return ", ".join(t.name for t in obj.types.all()) or "Every type"


@admin.register(Site)
class SiteAdmin(admin.ModelAdmin):
    list_display = ("name", "order", "asset_count")
    list_editable = ("order",)
    search_fields = ("name",)

    @admin.display(description="Assets")
    def asset_count(self, obj):
        return obj.devices.count()


@admin.register(AssetType)
class AssetTypeAdmin(admin.ModelAdmin):
    list_display = ("name", "category", "icon", "replace_years", "order", "asset_count")
    list_editable = ("category", "icon", "replace_years", "order")
    list_filter = ("category",)
    search_fields = ("name",)

    @admin.display(description="Assets")
    def asset_count(self, obj):
        return obj.devices.count()
