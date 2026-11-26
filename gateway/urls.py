from django.urls import path

from . import views

urlpatterns = [
    path("healthz", views.health, name="accelerator_health"),
    path("api/files/upload/", views.upload, name="accelerator_upload"),
]
