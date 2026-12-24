from django.urls import path

from . import api, legacy, views

# Tech UI, under /inventory/agents/.
urlpatterns = [
    path("", views.agent_list, name="agents"),
    path("uninstall-both/", views.uninstall_both, name="agents_uninstall_both"),
    path("<int:pk>/action/", views.agent_action, name="agent_action"),
    path("blocked/<int:pk>/unblock/", views.agent_unblock, name="agent_unblock"),
]

# Agent-facing endpoints. These two prefixes are the only paths the reverse
# proxy should expose outside the LAN.
api_urlpatterns = [
    path("enroll", api.enroll),
    path("checkin", api.checkin),
    path("report", api.report),
]

# Spiceworks TLS Agent 10.0.6 compatibility (legacy.py). Anything not listed,
# including /agent/ (its auto-update download), is a 404 on purpose.
dataloader_urlpatterns = [
    path("loaddata_central_register", legacy.register),
    path("loaddata_central_settings", legacy.central_settings),
    path("loaddata_agent_respond", legacy.respond),
    path("loaddata", legacy.loaddata),
    path("loaddata_diffs", legacy.loaddata_diffs),
    path("loaddata_update_last_scan_time", legacy.update_last_scan_time),
    path("loaddata_agent_stats", legacy.agent_stats),
    path("create_exception", legacy.create_exception),
    path("validate_agent_auth", legacy.validate_agent_auth),
]
