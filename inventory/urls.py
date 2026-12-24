from django.urls import path

from . import views

urlpatterns = [
    path("", views.device_list, name="devices"),
    path("new/", views.device_new, name="device_new"),
    path("bulk/", views.device_bulk, name="device_bulk"),
    path("export.csv", views.device_export, name="device_export"),
    path("import/", views.device_import, name="device_import"),
    path("due/", views.coming_due, name="coming_due"),
    path("labels/", views.device_labels, name="device_labels"),
    path("<int:pk>/sheet/", views.device_sheet, name="device_sheet"),
    path("<int:pk>/", views.device_detail, name="device"),
    path("<int:pk>/edit/", views.device_edit, name="device_edit"),
    path("<int:pk>/delete/", views.device_delete, name="device_delete"),
    path("<int:pk>/status/", views.device_status, name="device_status"),
    path("<int:pk>/attach/", views.device_attach, name="device_attach"),
    path("<int:pk>/attach/search/", views.attach_search, name="attach_search"),
    path("<int:pk>/detach/", views.device_detach, name="device_detach"),
    path("links/", views.suggested_links, name="suggested_links"),
    path("<int:pk>/files/", views.device_file_upload, name="device_file_upload"),
    path("<int:pk>/notes/", views.device_note_add, name="device_note_add"),
    path("notes/<int:pk>/delete/", views.device_note_delete, name="device_note_delete"),
    path("files/<int:pk>/delete/", views.device_file_delete, name="device_file_delete"),
    path("files/<int:pk>/", views.device_file, name="device_file"),
    path("recovery-keys/<int:pk>/reveal/", views.recovery_key_reveal, name="recovery_key_reveal"),
    path("vault/", views.vault_page, name="vault"),
    path("licenses/", views.license_list, name="licenses"),
    path("licenses/new/", views.license_new, name="license_new"),
    path("licenses/<int:pk>/", views.license_edit, name="license_edit"),
    path("licenses/<int:pk>/key/", views.license_key, name="license_key"),
    path("licenses/<int:pk>/delete/", views.license_delete, name="license_delete"),
]
