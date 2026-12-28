"""Focused tests for CORS configuration and JWT authentication compatibility."""

from django.conf import settings
from django.test import TestCase
from django.urls import reverse
from rest_framework.test import APIClient


ALLOWED_DEV_ORIGINS = {
    "http://localhost:5173",
    "http://127.0.0.1:5173",
}
DISALLOWED_ORIGINS = (
    "http://localhost:3000",
    "http://127.0.0.1:8000",
    "https://evil.example",
    "http://localhost:5173.evil.example",
)
REQUIRED_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"}
REQUIRED_HEADERS = {"authorization", "content-type"}


def parse_header_list(value):
    return {
        item.strip().lower()
        for item in value.split(",")
        if item.strip()
    }


class CorsConfigurationTests(TestCase):
    """Tests for explicit CORS settings and middleware placement."""

    def test_cors_settings_are_explicit_and_restrictive(self):
        self.assertIn("corsheaders", settings.INSTALLED_APPS)
        self.assertIs(settings.CORS_ALLOW_ALL_ORIGINS, False)
        self.assertIs(settings.CORS_ALLOW_CREDENTIALS, False)
        self.assertEqual(
            set(settings.CORS_ALLOWED_ORIGINS),
            ALLOWED_DEV_ORIGINS,
        )
        self.assertNotIn("*", settings.CORS_ALLOWED_ORIGINS)
        self.assertEqual(
            getattr(settings, "CORS_ALLOWED_ORIGIN_REGEXES", ()),
            (),
        )
        self.assertTrue(
            REQUIRED_METHODS.issubset(set(settings.CORS_ALLOW_METHODS))
        )
        self.assertTrue(
            REQUIRED_HEADERS.issubset(
                {header.lower() for header in settings.CORS_ALLOW_HEADERS}
            )
        )

    def test_cors_middleware_is_before_common_middleware(self):
        middleware = list(settings.MIDDLEWARE)
        cors_middleware = "corsheaders.middleware.CorsMiddleware"
        common_middleware = "django.middleware.common.CommonMiddleware"

        self.assertIn(cors_middleware, middleware)
        self.assertIn(common_middleware, middleware)
        self.assertLess(
            middleware.index(cors_middleware),
            middleware.index(common_middleware),
        )


class CorsRequestTests(TestCase):
    """Tests for CORS response headers and preflight handling."""

    def setUp(self):
        self.client = APIClient()
        self.health_url = reverse("health")

    def test_allowed_origins_receive_cors_header(self):
        for origin in sorted(ALLOWED_DEV_ORIGINS):
            with self.subTest(origin=origin):
                response = self.client.get(
                    self.health_url,
                    HTTP_ORIGIN=origin,
                )

                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), {"status": "ok"})
                self.assertEqual(
                    response.headers.get("Access-Control-Allow-Origin"),
                    origin,
                )
                self.assertNotIn(
                    "Access-Control-Allow-Credentials",
                    response.headers,
                )
                vary = parse_header_list(response.headers.get("Vary", ""))
                self.assertIn("origin", vary)

    def test_disallowed_origins_do_not_receive_cors_permission(self):
        for origin in DISALLOWED_ORIGINS:
            with self.subTest(origin=origin):
                response = self.client.get(
                    self.health_url,
                    HTTP_ORIGIN=origin,
                )

                self.assertEqual(response.status_code, 200)
                self.assertNotIn(
                    "Access-Control-Allow-Origin",
                    response.headers,
                )
                self.assertNotIn(
                    "Access-Control-Allow-Credentials",
                    response.headers,
                )

    def test_preflight_request_succeeds_for_allowed_origin(self):
        origin = "http://localhost:5173"
        response = self.client.options(
            reverse("event-list"),
            HTTP_ORIGIN=origin,
            HTTP_ACCESS_CONTROL_REQUEST_METHOD="POST",
            HTTP_ACCESS_CONTROL_REQUEST_HEADERS="authorization, content-type",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.headers.get("Access-Control-Allow-Origin"),
            origin,
        )
        self.assertEqual(
            parse_header_list(
                response.headers.get("Access-Control-Allow-Headers", "")
            ) & REQUIRED_HEADERS,
            REQUIRED_HEADERS,
        )
        self.assertNotIn(
            "Access-Control-Allow-Credentials",
            response.headers,
        )
        self.assertEqual(
            response.headers.get("Access-Control-Max-Age"),
            "86400",
        )

    def test_preflight_supports_required_http_methods(self):
        origin = "http://127.0.0.1:5173"
        for method in ("GET", "POST", "PUT", "PATCH", "DELETE"):
            with self.subTest(method=method):
                response = self.client.options(
                    reverse("event-list"),
                    HTTP_ORIGIN=origin,
                    HTTP_ACCESS_CONTROL_REQUEST_METHOD=method,
                )

                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    response.headers.get("Access-Control-Allow-Origin"),
                    origin,
                )
                allowed_methods = parse_header_list(
                    response.headers.get("Access-Control-Allow-Methods", "")
                )
                self.assertIn(method.lower(), allowed_methods)
                self.assertTrue(
                    REQUIRED_METHODS.issubset(
                        {value.upper() for value in allowed_methods}
                    )
                )

    def test_preflight_from_disallowed_origin_is_not_allowed(self):
        response = self.client.options(
            reverse("event-list"),
            HTTP_ORIGIN="https://evil.example",
            HTTP_ACCESS_CONTROL_REQUEST_METHOD="POST",
            HTTP_ACCESS_CONTROL_REQUEST_HEADERS="authorization, content-type",
        )

        self.assertNotIn("Access-Control-Allow-Origin", response.headers)
        self.assertNotIn("Access-Control-Allow-Methods", response.headers)
        self.assertNotIn("Access-Control-Allow-Headers", response.headers)
        self.assertNotIn(
            "Access-Control-Allow-Credentials",
            response.headers,
        )


class CorsJwtCompatibilityTests(TestCase):
    """Tests confirming CORS leaves JWT Bearer authentication unchanged."""

    def setUp(self):
        self.client = APIClient()
        self.origin = "http://localhost:5173"

    def test_jwt_authentication_configuration_is_unchanged(self):
        self.assertEqual(
            settings.REST_FRAMEWORK["DEFAULT_AUTHENTICATION_CLASSES"],
            ["rest_framework_simplejwt.authentication.JWTAuthentication"],
        )
        self.assertEqual(
            settings.REST_FRAMEWORK["DEFAULT_PERMISSION_CLASSES"],
            ["rest_framework.permissions.IsAuthenticated"],
        )
        self.assertEqual(settings.SIMPLE_JWT["AUTH_HEADER_TYPES"], ("Bearer",))

    def test_jwt_flow_works_with_allowed_origin(self):
        credentials = {
            "email": "cors.student@example.com",
            "password": "EventCheck#2026!",
        }

        unauthenticated = self.client.get(
            reverse("auth-me"),
            HTTP_ORIGIN=self.origin,
        )
        self.assertEqual(unauthenticated.status_code, 401)
        self.assertEqual(
            unauthenticated.headers.get("Access-Control-Allow-Origin"),
            self.origin,
        )

        register = self.client.post(
            reverse("auth-register"),
            credentials,
            format="json",
            HTTP_ORIGIN=self.origin,
        )
        self.assertEqual(register.status_code, 201, register.data)
        self.assertEqual(
            register.headers.get("Access-Control-Allow-Origin"),
            self.origin,
        )

        login = self.client.post(
            reverse("auth-login"),
            credentials,
            format="json",
            HTTP_ORIGIN=self.origin,
        )
        self.assertEqual(login.status_code, 200, login.data)
        self.assertEqual(
            login.headers.get("Access-Control-Allow-Origin"),
            self.origin,
        )
        self.assertEqual(set(login.data), {"access", "refresh", "user"})

        me = self.client.get(
            reverse("auth-me"),
            HTTP_AUTHORIZATION=f"Bearer {login.data['access']}",
            HTTP_ORIGIN=self.origin,
        )
        self.assertEqual(me.status_code, 200, me.data)
        self.assertEqual(me.data["email"], credentials["email"])
        self.assertEqual(
            me.headers.get("Access-Control-Allow-Origin"),
            self.origin,
        )

        invalid_token = self.client.get(
            reverse("auth-me"),
            HTTP_AUTHORIZATION="Bearer invalid.jwt.token",
            HTTP_ORIGIN=self.origin,
        )
        self.assertEqual(invalid_token.status_code, 401)
        self.assertEqual(
            invalid_token.headers.get("Access-Control-Allow-Origin"),
            self.origin,
        )
