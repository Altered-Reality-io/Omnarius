from django.urls import path

from . import views

urlpatterns = [
    path("", views.queue, name="queue"),
    path("tickets/new/", views.ticket_new, name="ticket_new"),
    path("tickets/recurring/", views.recurring_list, name="recurring_list"),
    path("tickets/recurring/new/", views.recurring_edit, name="recurring_new"),
    path("tickets/recurring/<int:pk>/", views.recurring_edit, name="recurring_edit"),
    path("tickets/recurring/<int:pk>/delete/", views.recurring_delete, name="recurring_delete"),
    path("inventory/<int:pk>/recurring/", views.recurring_add_device, name="recurring_add_device"),
    path("tickets/<int:pk>/", views.ticket_detail, name="ticket"),
    path("tickets/<int:pk>/reply/", views.ticket_reply, name="ticket_reply"),
    path("tickets/<int:pk>/update/", views.ticket_update, name="ticket_update"),
    path("tickets/<int:pk>/clone/", views.ticket_clone, name="ticket_clone"),
    path("tickets/<int:pk>/comments/<int:comment_pk>/delete/", views.comment_delete, name="comment_delete"),
    path("tickets/<int:pk>/delete/", views.ticket_delete, name="ticket_delete"),
    path("tickets/<int:pk>/device/", views.ticket_device, name="ticket_device"),
    path("tickets/<int:pk>/device-search/", views.ticket_device_search, name="ticket_device_search"),
    path("attachments/<int:pk>/", views.attachment_download, name="attachment"),
    path("tickets/<int:pk>/close-subtickets/", views.ticket_close_subtickets, name="ticket_close_subtickets"),
]
