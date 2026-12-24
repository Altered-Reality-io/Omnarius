from django.urls import path

from . import views

urlpatterns = [
    path("", views.triage, name="mail_triage"),
    path("<int:pk>/", views.triage_action, name="mail_triage_action"),
    path("log/", views.log, name="mail_log"),
    path("<int:pk>/retry/", views.retry, name="mail_retry"),
    path("rules/", views.rules, name="mail_rules"),
]
