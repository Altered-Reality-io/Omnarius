from django.urls import path

from . import views

urlpatterns = [
    path("", views.index, name="reports"),
    path("custom/new/", views.custom_report, name="custom_report_new"),
    path("custom/<int:pk>/", views.custom_report, name="custom_report"),
    path("<slug:slug>/", views.report_view, name="report"),
]
