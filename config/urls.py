from django.conf import settings
from django.contrib import admin
from django.http import HttpResponse
from django.urls import path
from rentals.api import api


def health(request):
    response = HttpResponse('ok', content_type='text/plain')
    if getattr(settings, 'LOCAL_OFFICE', False):
        response['X-Local-Office'] = '1'
    return response


urlpatterns = [path('healthz', health), path('api/v1/', api.urls)]
if settings.DJANGO_ADMIN_ENABLED:
    urlpatterns.append(path('admin/', admin.site.urls))
