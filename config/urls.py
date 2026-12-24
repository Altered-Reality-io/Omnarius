from django.contrib import admin
from django.contrib.auth import views as auth_views
from django.contrib.auth.views import redirect_to_login
from django.urls import include, path, reverse

from accounts import views as account_views
from accounts.decorators import tech_required
from inventory import views as inventory_views
from siteconfig import views as site_views
from agents.urls import api_urlpatterns, dataloader_urlpatterns

admin.site.site_header = "Omnarius"
admin.site.site_title = "Omnarius"
# Django's admin edits everything (users and roles, mail rules, raw records): admins only.
# Its sign-in page goes to ours, so the two-factor code can't be skipped there.
admin.site.login = lambda request, extra_context=None: redirect_to_login(
    request.GET.get("next") or reverse("admin:index"))
admin.site.has_permission = lambda request: (request.user.is_active and request.user.is_staff
                                             and getattr(request.user, "is_admin", False))

urlpatterns = [
    path("admin/", admin.site.urls),
    path("login/", account_views.SignInView.as_view(), name="login"),
    path("login/code/", account_views.login_code, name="login_code"),
    path("login/duo/start/", account_views.login_duo_start, name="login_duo_start"),
    path("login/duo/", account_views.login_duo, name="login_duo"),
    path("settings/two-factor/", account_views.two_factor, name="two_factor"),
    path("logout/", auth_views.LogoutView.as_view(), name="logout"),
    path("password/", tech_required(account_views.PasswordChange.as_view()), name="password_change"),
    path("settings/", account_views.my_settings, name="settings"),
    path("settings/site/", site_views.site_settings, name="site_settings"),
    path("setup/", site_views.first_run, name="first_run"),
    path("password/done/", tech_required(auth_views.PasswordChangeDoneView.as_view()), name="password_change_done"),
    path("inventory/agents/", include("agents.urls")),
    path("inventory/", include("inventory.urls")),
    path("people/", inventory_views.people, name="people"),
    path("people/<int:pk>/", inventory_views.person, name="person"),
    path("reports/", include("reports.urls")),
    path("mail/", include("mail.urls")),
    path("api/agent/v1/", include(api_urlpatterns)),
    path("dataloader/", include(dataloader_urlpatterns)),
    path("", include("tickets.urls")),
]
