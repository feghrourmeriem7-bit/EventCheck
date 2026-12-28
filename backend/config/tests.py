"""Focused tests for the OpenAPI schema and API documentation endpoints."""

import json

from django.test import TestCase
from django.urls import reverse
from drf_spectacular.drainage import GENERATOR_STATS
from drf_spectacular.generators import SchemaGenerator
from drf_spectacular.validation import validate_schema
from rest_framework.test import APIClient


_EXPECTED_OPERATIONS = {
    "/api/health/": {"get": "health_retrieve"},
    "/api/auth/register/": {"post": "auth_register"},
    "/api/auth/login/": {"post": "auth_login"},
    "/api/auth/token/refresh/": {"post": "auth_token_refresh"},
    "/api/auth/me/": {"get": "auth_me_retrieve"},
    "/api/events/": {
        "get": "events_list",
        "post": "events_create",
    },
    "/api/events/{id}/": {
        "get": "events_retrieve",
        "put": "events_update",
        "patch": "events_partial_update",
    },
    "/api/events/{id}/weather/": {"get": "events_weather_retrieve"},
    "/api/events/{id}/publish/": {"post": "events_publish"},
    "/api/events/{id}/cancel/": {"post": "events_cancel"},
    "/api/events/{id}/complete/": {"post": "events_complete"},
    "/api/events/{id}/delete/": {"delete": "events_delete"},
    "/api/events/{event_id}/categories/": {
        "get": "events_categories_list",
        "post": "events_categories_create",
    },
    "/api/events/{event_id}/categories/{category_id}/": {
        "get": "events_categories_retrieve",
        "patch": "events_categories_partial_update",
        "delete": "events_categories_delete",
    },
    "/api/events/{event_id}/reservations/": {
        "post": "events_reservations_create",
    },
    "/api/reservations/": {"get": "reservations_list"},
    "/api/reservations/{reservation_id}/": {
        "get": "reservations_retrieve",
    },
    "/api/reservations/{reservation_id}/ticket/": {
        "get": "reservations_ticket_retrieve",
    },
    "/api/reservations/{reservation_id}/cancel/": {
        "post": "reservations_cancel",
    },
    "/api/tickets/scan/": {"post": "tickets_scan"},
}

_PUBLIC_OPERATION_IDS = {
    "health_retrieve",
    "auth_register",
    "auth_login",
    "auth_token_refresh",
}

_JSON_SCHEMA_MEDIA_TYPE = "application/vnd.oai.openapi+json"


class ApiSchemaTests(TestCase):
    """Tests for schema generation, contents, security, and documentation UIs."""

    def get_schema(self):
        response = self.client.get(
            reverse("schema"),
            HTTP_ACCEPT=_JSON_SCHEMA_MEDIA_TYPE,
        )
        self.assertEqual(response.status_code, 200)
        return json.loads(response.content)

    def test_schema_generation_is_valid_and_warning_free(self):
        schema = SchemaGenerator().get_schema(request=None, public=True)

        self.assertFalse(
            GENERATOR_STATS,
            "Schema generation emitted warnings or errors.",
        )
        validate_schema(schema)

    def test_schema_endpoint_is_public_json_and_deterministic(self):
        url = reverse("schema")
        self.assertEqual(url, "/api/schema/")
        api_client = APIClient()

        first = api_client.get(url, HTTP_ACCEPT=_JSON_SCHEMA_MEDIA_TYPE)
        second = api_client.get(url, HTTP_ACCEPT=_JSON_SCHEMA_MEDIA_TYPE)
        yaml_response = api_client.get(url)

        for response in (first, second):
            self.assertEqual(response.status_code, 200)
            self.assertEqual(
                response["Content-Type"].split(";")[0],
                _JSON_SCHEMA_MEDIA_TYPE,
            )
        self.assertEqual(first.content, second.content)
        validate_schema(json.loads(first.content))
        self.assertFalse(GENERATOR_STATS)

        self.assertEqual(yaml_response.status_code, 200)
        self.assertEqual(
            yaml_response["Content-Type"].split(";")[0],
            "application/vnd.oai.openapi",
        )

        documented = api_client.get(
            url,
            HTTP_AUTHORIZATION="Bearer invalid.jwt.token",
        )
        self.assertEqual(documented.status_code, 200)

    def test_schema_contains_exact_expected_operations(self):
        schema = self.get_schema()
        paths = schema["paths"]

        self.assertEqual(set(paths), set(_EXPECTED_OPERATIONS))
        seen_operation_ids = set()
        for path, expected_methods in _EXPECTED_OPERATIONS.items():
            with self.subTest(path=path):
                self.assertEqual(set(paths[path]), set(expected_methods))
                for method, expected_operation_id in expected_methods.items():
                    operation = paths[path][method]
                    self.assertEqual(
                        operation["operationId"],
                        expected_operation_id,
                    )
                    self.assertTrue(operation.get("summary"))
                    self.assertTrue(operation.get("description"))
                    self.assertIn("responses", operation)
                    self.assertNotIn(
                        expected_operation_id,
                        seen_operation_ids,
                    )
                    seen_operation_ids.add(expected_operation_id)

        self.assertEqual(
            len(seen_operation_ids),
            sum(len(methods) for methods in _EXPECTED_OPERATIONS.values()),
        )
        for path in paths:
            self.assertFalse(path.startswith("/admin/"))
            self.assertNotIn(
                path,
                {
                    "/api/schema/",
                    "/api/docs/swagger/",
                    "/api/docs/redoc/",
                },
            )

    def test_bearer_jwt_security_is_documented(self):
        schema = self.get_schema()
        self.assertNotIn("security", schema)
        self.assertEqual(
            schema["components"]["securitySchemes"],
            {
                "jwtAuth": {
                    "type": "http",
                    "scheme": "bearer",
                    "bearerFormat": "JWT",
                }
            },
        )

        expected_operation_ids = {
            operation_id
            for methods in _EXPECTED_OPERATIONS.values()
            for operation_id in methods.values()
        }
        seen_public = set()
        seen_protected = set()
        for path, path_item in schema["paths"].items():
            for method, operation in path_item.items():
                operation_id = operation["operationId"]
                context = f"{method.upper()} {path}"
                if operation_id in _PUBLIC_OPERATION_IDS:
                    self.assertNotIn("security", operation, context)
                    seen_public.add(operation_id)
                else:
                    self.assertEqual(
                        operation.get("security"),
                        [{"jwtAuth": []}],
                        context,
                    )
                    self.assertIn("401", operation["responses"], context)
                    seen_protected.add(operation_id)

        self.assertEqual(seen_public, _PUBLIC_OPERATION_IDS)
        self.assertEqual(
            seen_protected,
            expected_operation_ids - _PUBLIC_OPERATION_IDS,
        )

    def test_swagger_and_redoc_pages_are_public(self):
        api_client = APIClient()
        expectations = (
            ("swagger-ui", "/api/docs/swagger/", "SwaggerUIBundle"),
            ("redoc", "/api/docs/redoc/", "redoc.standalone.js"),
        )
        for route_name, expected_path, marker in expectations:
            with self.subTest(route=route_name):
                self.assertEqual(reverse(route_name), expected_path)
                response = api_client.get(
                    expected_path,
                    HTTP_AUTHORIZATION="Bearer invalid.jwt.token",
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    response["Content-Type"].split(";")[0],
                    "text/html",
                )
                html = response.content.decode("utf-8")
                self.assertIn("EventCheck API", html)
                self.assertIn("/api/schema/", html)
                self.assertIn(marker, html)


class ExistingApiCompatibilityTests(TestCase):
    """Focused smoke test confirming existing API behavior is unchanged."""

    def test_health_and_auth_flow_remain_functional(self):
        api_client = APIClient()

        health = api_client.get(reverse("health"))
        self.assertEqual(health.status_code, 200)
        self.assertEqual(health.json(), {"status": "ok"})

        credentials = {
            "email": "schema.compat.student@example.com",
            "password": "EventCheck#2026!",
        }
        register = api_client.post(
            reverse("auth-register"),
            credentials,
            format="json",
        )
        self.assertEqual(register.status_code, 201, register.data)
        self.assertEqual(register.data["email"], credentials["email"])
        self.assertEqual(register.data["role"], "STUDENT")

        login = api_client.post(
            reverse("auth-login"),
            credentials,
            format="json",
        )
        self.assertEqual(login.status_code, 200, login.data)
        self.assertEqual(set(login.data), {"access", "refresh", "user"})
        self.assertEqual(login.data["user"]["email"], credentials["email"])

        authenticated = APIClient()
        authenticated.credentials(
            HTTP_AUTHORIZATION=f"Bearer {login.data['access']}"
        )
        me = authenticated.get(reverse("auth-me"))
        self.assertEqual(me.status_code, 200, me.data)
        self.assertEqual(me.data["email"], credentials["email"])

        events = authenticated.get(reverse("event-list"))
        self.assertEqual(events.status_code, 200, events.data)
        self.assertEqual(events.data["count"], 0)
        self.assertEqual(events.data["results"], [])

        refreshed = APIClient().post(
            reverse("auth-token-refresh"),
            {"refresh": login.data["refresh"]},
            format="json",
        )
        self.assertEqual(refreshed.status_code, 200, refreshed.data)
        self.assertEqual(set(refreshed.data), {"access"})

        unauthenticated = APIClient().get(reverse("auth-me"))
        self.assertEqual(unauthenticated.status_code, 401)
