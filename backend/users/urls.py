from django.urls import path

from users.views import EventCheckTokenRefreshView, login, me, register

urlpatterns = [
    path("register/", register, name="auth-register"),
    path("login/", login, name="auth-login"),
    path(
        "token/refresh/",
        EventCheckTokenRefreshView.as_view(),
        name="auth-token-refresh",
    ),
    path("me/", me, name="auth-me"),
]
