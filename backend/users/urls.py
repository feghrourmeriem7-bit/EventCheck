from django.urls import path
from rest_framework_simplejwt.views import TokenRefreshView

from users.views import login, me, register

urlpatterns = [
    path("register/", register, name="auth-register"),
    path("login/", login, name="auth-login"),
    path("token/refresh/", TokenRefreshView.as_view(), name="auth-token-refresh"),
    path("me/", me, name="auth-me"),
]
