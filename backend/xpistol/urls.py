"""Root URL configuration: Django Ninja API under /v1, Django Admin."""
from django.contrib import admin
from django.contrib.staticfiles.urls import staticfiles_urlpatterns
from django.urls import path

from core.api import api

urlpatterns = [
    path("v1/", api.urls),
    path("admin/", admin.site.urls),
]

urlpatterns += staticfiles_urlpatterns()
