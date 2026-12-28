"""
URL configuration for config project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/6.1/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
from django.contrib import admin
from django.urls import include, path
from drf_spectacular.views import (
    SpectacularAPIView,
    SpectacularRedocView,
    SpectacularSwaggerView,
)

from config.views import health
from events.views import (
    reservation_cancel,
    reservation_detail,
    reservation_list,
    reservation_ticket,
    ticket_scan,
)

urlpatterns = [
    path('admin/', admin.site.urls),
    path('api/health/', health, name='health'),
    path('api/schema/', SpectacularAPIView.as_view(), name='schema'),
    path(
        'api/docs/swagger/',
        SpectacularSwaggerView.as_view(url_name='schema'),
        name='swagger-ui',
    ),
    path(
        'api/docs/redoc/',
        SpectacularRedocView.as_view(url_name='schema'),
        name='redoc',
    ),
    path('api/auth/', include('users.urls')),
    path('api/events/', include('events.urls')),
    path(
        'api/reservations/',
        reservation_list,
        name='reservation-list',
    ),
    path(
        'api/reservations/<int:reservation_id>/',
        reservation_detail,
        name='reservation-detail',
    ),
    path(
        'api/reservations/<int:reservation_id>/ticket/',
        reservation_ticket,
        name='reservation-ticket',
    ),
    path(
        'api/reservations/<int:reservation_id>/cancel/',
        reservation_cancel,
        name='reservation-cancel',
    ),
    path(
        'api/tickets/scan/',
        ticket_scan,
        name='ticket-scan',
    ),
]
