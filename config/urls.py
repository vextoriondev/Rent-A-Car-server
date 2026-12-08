from django.conf import settings
from django.contrib import admin
from django.http import HttpResponse
from django.urls import path
from rentals.api import api
urlpatterns = [path('healthz', lambda request: HttpResponse('ok', content_type='text/plain')), path('api/v1/', api.urls)]
if settings.DJANGO_ADMIN_ENABLED:
    urlpatterns.append(path('admin/', admin.site.urls))
