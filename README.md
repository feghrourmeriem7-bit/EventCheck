# EventCheck

EventCheck is a Django REST API backend for creating and managing student events, free reservations, free tickets, and QR-code-based ticket access control. A React, Vite, and Tailwind CSS frontend is developed separately by other team members and consumes this API.

## Table of Contents

- [Project Overview](#project-overview)
- [Technology Stack](#technology-stack)
- [Backend Architecture](#backend-architecture)
- [Local Installation](#local-installation)
- [Environment Configuration](#environment-configuration)
- [Running the Backend](#running-the-backend)
- [Authentication](#authentication)
- [API Documentation](#api-documentation)
- [API Endpoints Reference](#api-endpoints-reference)
- [CORS Configuration](#cors-configuration)
- [Running Tests](#running-tests)
- [Security and Important Business Rules](#security-and-important-business-rules)
- [Troubleshooting](#troubleshooting)

## Project Overview

EventCheck supports student event registration and attendance management:

- **Events** are created and managed by organizers. An event can be a draft, published, cancelled, or completed.
- **Free reservations** are made by students for a published event and a ticket category.
- **Free tickets** are issued automatically for confirmed reservations. EventCheck does not implement prices, payments, checkout, or payment gateways.
- **Ticket categories** (`STANDARD`, `STUDENT`, `STAFF`) define free ticket quotas for each event. They are ticket categories, not user roles. No proof document is required for `STUDENT` or `STAFF` categories.
- **QR-code access control** gives each confirmed reservation one ticket, exposes a signed QR payload while it is presentable, and lets organizers scan it to admit the ticket holder once.
- **Accounts have exactly one role:**
  - **`STUDENT`** users can browse published events, view ticket categories, create and manage their own reservations, and retrieve their own tickets and QR payloads.
  - **`ORGANIZER`** users can create and manage their own events and ticket categories, see published events plus their own events in any status, and scan tickets for their own events.

Public registration always creates a `STUDENT` account. There is no payment or pricing feature anywhere in the system.

## Technology Stack

Versions are pinned in `backend/requirements.txt`.

| Component | Technology / Version | Notes |
| --- | --- | --- |
| Language | Python 3.14.3 | Verified in the project development environment. |
| Web framework | Django 6.1.4 | Settings, ORM, admin, migrations, and development server. |
| API framework | Django REST Framework (DRF) 3.18.3 | Function-based `@api_view` endpoints, serializers, JSON responses. |
| JWT authentication | `djangorestframework-simplejwt` 5.5.1 | Bearer access and refresh tokens. |
| OpenAPI / docs | `drf-spectacular` 0.30.0 | OpenAPI 3.0.3 schema, Swagger UI, and ReDoc. |
| CORS | `django-cors-headers` 4.9.0 | Explicit development origins for the React/Vite frontend. |
| Environment loading | `python-dotenv` 1.2.4 | Loads `backend/.env` when present. |
| Database | PostgreSQL hosted on Neon | Project database configured through environment variables. Local development can also use the SQLite fallback. |
| PostgreSQL driver | `psycopg[binary]` 3.3.10 | Required when PostgreSQL is selected. |
| Password hashing | `argon2-cffi` 25.1.0 | Argon2 is the preferred hasher; Django's other configured hashers remain available for compatibility. |
| Testing | `pytest` 9.2.0, `pytest-django` 4.14.0 | Test runner configured by `backend/pytest.ini`. |
| Weather provider | Open-Meteo API | Called over HTTPS using Python's standard library `urllib`; no API key is configured. |
| Frontend (separate) | React, Vite, Tailwind CSS | Developed separately; the Vite development server uses port 5173. |

## Backend Architecture

All backend code lives in `backend/`. The repository does not contain the frontend application.

```text
EventCheck/
├── AGENTS.md
├── README.md
└── backend/
    ├── manage.py
    ├── pytest.ini
    ├── requirements.txt
    ├── .env.example
    ├── config/
    │   ├── settings.py
    │   ├── settings_test.py
    │   ├── urls.py
    │   ├── views.py
    │   ├── tests.py
    │   ├── test_cors.py
    │   ├── asgi.py
    │   └── wsgi.py
    ├── users/
    │   ├── models.py
    │   ├── serializers.py
    │   ├── views.py
    │   ├── urls.py
    │   ├── admin.py
    │   ├── migrations/
    │   └── tests.py
    └── events/
        ├── models.py
        ├── serializers.py
        ├── views.py
        ├── urls.py
        ├── services.py
        ├── ticket_services.py
        ├── weather_services.py
        ├── admin.py
        ├── migrations/
        └── tests.py
```

### `config`

- `settings.py` contains Django, DRF, SimpleJWT, `drf-spectacular`, CORS, database selection, password hashing, and environment-driven configuration.
- `settings_test.py` imports the main settings and overrides the database with in-memory SQLite and a deterministic test-only ticket signing secret.
- `urls.py` defines the root routes: Django admin, health check, schema/Swagger/ReDoc, authentication routes, event/category/reservation routes, and ticket scanning.
- `views.py` contains the public health-check view.
- `tests.py` tests the OpenAPI schema, schema/docs endpoints, security scheme documentation, and basic API compatibility.
- `test_cors.py` tests CORS configuration, preflight behavior, origin restrictions, and JWT authentication compatibility.

### `users`

- `models.py` defines the custom email-authenticated `User` model with `STUDENT` and `ORGANIZER` roles, email normalization, case-insensitive email uniqueness, and the custom `UserManager`.
- `serializers.py` contains `UserSerializer` (safe public profile fields), `RegisterSerializer` (public student registration with password validation), and `LoginSerializer` (email/password authentication).
- `views.py` implements registration, login, current-user retrieval, and an annotated `EventCheckTokenRefreshView` that preserves SimpleJWT's token-refresh behavior.
- `urls.py` maps `/api/auth/` routes.
- `admin.py` registers the custom user model in Django admin.
- `tests.py` covers the user model and authentication behavior.

### `events`

- `models.py` defines `Event`, `TicketCategory`, `Reservation`, and `Ticket`, including statuses, validation, constraints, and indexes.
- `serializers.py` defines request validation serializers and safe response serializers for events, ticket categories, reservations, and tickets.
- `views.py` contains all function-based `@api_view` endpoints for events, event lifecycle actions, ticket categories, reservations, ticket retrieval, ticket scanning, and weather. Views enforce authentication and role/ownership checks, validate requests with serializers, and map service results to HTTP responses.
- `urls.py` maps the event, lifecycle, weather, category, and reservation-creation routes under `/api/events/`.
- `services.py` contains reservation business logic: creation, cancellation, quota counting, event cancellation cascades, and row locking. Reservation/cancellation mutations use `transaction.atomic` and lock rows in the order `Event` → `TicketCategory` → `Reservation` → `Ticket` in the paths that need them.
- `ticket_services.py` handles ticket issuance, HMAC-SHA256 QR payload generation and verification, presentable-payload rules, and single-use ticket scanning with row locks in the same order.
- `weather_services.py` calls Open-Meteo for eligible outdoor events, validates and normalizes the response, selects up to seven local calendar days within the event range, caches successful forecasts for 30 minutes using Django's configured cache, and returns structured availability reasons when weather is unavailable.
- `admin.py` registers events, categories, reservations, and tickets in Django admin.
- `tests.py` covers events, categories, reservations, tickets, scanning, and weather behavior.

### Request flow

1. A request enters through `config/urls.py` and the app URL configuration.
2. DRF `@api_view` and permission classes enforce authentication and basic permissions.
3. Serializers validate request bodies and reject protected/unknown fields where applicable.
4. Views call service functions for transactional business rules when needed.
5. Views return serialized JSON responses with appropriate HTTP status codes.
6. `drf-spectacular` generates the OpenAPI schema using serializers and explicit view annotations. Django admin and the schema/docs routes themselves are excluded from the generated schema.

## Local Installation

Prerequisites: Git, Python 3.14.3, and Windows PowerShell. PostgreSQL is optional for local development because the settings support an SQLite fallback when no PostgreSQL configuration is present and `DEBUG` is true.

Run these commands from PowerShell in the directory where you want to create the repository. Replace `<repository-url>` with your team's Git repository URL.

```powershell
git clone <repository-url> EventCheck
cd EventCheck\backend

python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt

Copy-Item .env.example .env
```

Then edit `backend/.env` (the `.env` file inside the `backend/` directory) and replace the placeholder values as described in [Environment Configuration](#environment-configuration). In particular, the copied `.env.example` contains an active placeholder `DATABASE_URL` and placeholder secrets:

- Replace the placeholder `SECRET_KEY` and `TICKET_SIGNING_SECRET` with your own random values for real use.
- Either replace `DATABASE_URL` with a valid local PostgreSQL connection URL, or comment out `DATABASE_URL` and every `DB_*` value to use the SQLite development fallback.

After configuring the database, apply migrations to your local database and optionally create an admin account:

```powershell
python manage.py migrate
python manage.py createsuperuser
```

`createsuperuser` creates a superuser account with the `ORGANIZER` role. It is optional and useful for Django admin access and for creating local organizer accounts.

Important:

- Never commit `backend/.env` or real credentials. Only the placeholder template `backend/.env.example` belongs in Git.
- If PowerShell blocks script activation, you can avoid activation and invoke `.\.venv\Scripts\python.exe` directly for every command instead.
- `python manage.py migrate` applies migrations to whatever database your local configuration selects. Make sure your `.env` points to a local development database before running it.

## Environment Configuration

`config/settings.py` loads `backend/.env` with `python-dotenv`. Existing process environment variables take precedence over values in `.env`. From the repository root, start by copying the template (if you are already in `backend/`, run only `Copy-Item .env.example .env`):

```powershell
cd backend
Copy-Item .env.example .env
```

Only the variables present in `backend/.env.example` (or read by `settings.py`) are listed below. Never put real secrets or credentials in documentation, Git, or README examples.

| Variable | Required? | Purpose and behavior |
| --- | --- | --- |
| `SECRET_KEY` | Required when `DEBUG=False`. Optional in development. | Django secret key. When `DEBUG=True` and this variable is empty, settings use a clearly marked development-only fallback. When `DEBUG=False`, a missing secret raises `ImproperlyConfigured`. Use a long random value outside local development. |
| `DEBUG` | Optional | Defaults to `True`. Values `1`, `true`, `yes`, and `on` (case-insensitive) enable debug mode; anything else disables it. `.env.example` sets `True`. |
| `ALLOWED_HOSTS` | Optional in local development; configure for shared or non-debug environments. | Comma-separated hostnames with whitespace trimmed. Defaults to an empty list if unset. `.env.example` uses `localhost,127.0.0.1`; add the actual hostnames for non-debug or shared environments. |
| `TICKET_SIGNING_SECRET` | Required for ticket issuance, QR payload generation, ticket retrieval payloads, and ticket scanning. | Dedicated HMAC-SHA256 signing secret for QR tickets. There is no fallback: signing or scanning fails closed with `ImproperlyConfigured` when it is unset. Use a separate random value from `SECRET_KEY`; do not reuse `SECRET_KEY`. Never expose or commit it. |
| `DATABASE_URL` | Optional | PostgreSQL connection URL using the `postgres://` or `postgresql://` scheme. When set, it takes priority over all `DB_*` variables. It must include a hostname and database name; query string parameters are passed to Django's PostgreSQL `OPTIONS` (for example `sslmode`). `.env.example` contains a placeholder. |
| `DB_NAME` | Part of discrete PostgreSQL configuration | Database name when `DATABASE_URL` is not set. Required when any discrete `DB_*` variable is set. |
| `DB_USER` | Part of discrete PostgreSQL configuration | Database user when `DATABASE_URL` is not set. Required when any discrete `DB_*` variable is set. |
| `DB_PASSWORD` | Part of discrete PostgreSQL configuration | Database password when `DATABASE_URL` is not set. Supplied to the PostgreSQL connection; use the credentials from your local or Neon database. |
| `DB_HOST` | Part of discrete PostgreSQL configuration | Database hostname when `DATABASE_URL` is not set. Required when any discrete `DB_*` variable is set. |
| `DB_PORT` | Optional | PostgreSQL port when using discrete `DB_*` configuration. Defaults to `5432`. `.env.example` includes `5432`. |
| `DB_SSLMODE` | Optional | Commented example in `.env.example`; when set, passed as PostgreSQL `OPTIONS["sslmode"]` (for example `require`). |

### Database selection order

`settings.py` selects the database in this order:

1. If `DATABASE_URL` is non-empty, use it as PostgreSQL configuration.
2. Otherwise, if any of `DB_NAME`, `DB_USER`, `DB_PASSWORD`, `DB_HOST`, `DB_PORT`, or `DB_SSLMODE` is set, use PostgreSQL with the discrete `DB_*` variables. In this mode, `DB_NAME`, `DB_USER`, and `DB_HOST` must be non-empty or startup raises `ImproperlyConfigured`.
3. Otherwise, if `DEBUG=True`, use SQLite at `backend/db.sqlite3`.
4. Otherwise (`DEBUG=False` with no database configured), settings raise `ImproperlyConfigured`.

### Configuring PostgreSQL locally

You can configure PostgreSQL in either of two ways, depending on your setup:

1. **Connection URL:** Copy `.env.example` to `.env` and replace the placeholder `DATABASE_URL` with your PostgreSQL URL. Because `DATABASE_URL` takes priority, this is the only database setting needed. Keep it secret.
2. **Discrete fields:** Comment out or empty `DATABASE_URL`, then set `DB_NAME`, `DB_USER`, `DB_PASSWORD`, `DB_HOST`, `DB_PORT`, and optionally `DB_SSLMODE`. If `.env.example` is copied as-is, its placeholder `DATABASE_URL` is still active and takes priority, so remove or comment it when using discrete fields.

For a Neon database, use the connection details from your Neon project/team configuration; do not guess or hardcode credentials, and do not commit them.

### Using the SQLite development fallback

To use SQLite locally without PostgreSQL:

1. Set `DEBUG=True` (the default).
2. Comment out or remove `DATABASE_URL` and **all** discrete `DB_*` variables (`DB_NAME`, `DB_USER`, `DB_PASSWORD`, `DB_HOST`, `DB_PORT`, `DB_SSLMODE`). Even one non-empty `DB_*` variable switches settings into PostgreSQL mode.
3. The database file is created at `backend/db.sqlite3` when you run migrations. Do not commit local database files.

The CORS development origins are currently configured directly in `config/settings.py`, not through environment variables. See [CORS Configuration](#cors-configuration).

## Running the Backend

After activating the virtual environment and configuring `.env` (and applying migrations to your configured local database), start the Django development server from `backend/`. From the repository root, run the commands below; if you are already in `backend/`, omit `cd backend`:

```powershell
cd backend
.\.venv\Scripts\Activate.ps1
python manage.py runserver
```

The default development URL is:

```text
http://127.0.0.1:8000/
```

Useful local URLs:

| URL | Purpose |
| --- | --- |
| `http://127.0.0.1:8000/api/health/` | Health check. |
| `http://127.0.0.1:8000/api/docs/swagger/` | Swagger UI. |
| `http://127.0.0.1:8000/api/docs/redoc/` | ReDoc reference. |
| `http://127.0.0.1:8000/api/schema/` | OpenAPI schema. |
| `http://127.0.0.1:8000/admin/` | Django admin (for staff/superuser accounts). |

Stop the server with `Ctrl+C`.

## Authentication

EventCheck uses an email-based custom user model and JWT Bearer authentication via SimpleJWT.

### Roles and accounts

Each account has exactly one role:

- `STUDENT` — default role and the only role created by public registration.
- `ORGANIZER` — manages events, categories, and ticket scanning for their own events.

Public registration never accepts or assigns the role or staff flags from the request; it always creates an active `STUDENT` account. `ORGANIZER` accounts are not created by the public registration endpoint. Locally, you can create one through Django admin (`/admin/`) or by running `python manage.py createsuperuser`, which creates an `ORGANIZER`-role superuser; you can also change a user's role in Django admin.

Email addresses are trimmed and normalized to lowercase. Duplicate emails are rejected case-insensitively.

### Registration

Endpoint: `POST /api/auth/register/` — public (no authentication required).

Request body fields:

| Field | Required | Notes |
| --- | --- | --- |
| `email` | Yes | Valid email address; normalized to lowercase. |
| `password` | Yes | Validated by Django's configured password validators; never returned in responses. |
| `first_name` | No | String, maximum 150 characters, defaults to `""`. |
| `last_name` | No | String, maximum 150 characters, defaults to `""`. |

Example request:

```http
POST /api/auth/register/
Content-Type: application/json

{
  "email": "student@example.com",
  "password": "<choose-a-strong-password>",
  "first_name": "Amina",
  "last_name": "Benali"
}
```

Success: `201 Created` with the safe user profile:

```json
{
  "id": 1,
  "email": "student@example.com",
  "first_name": "Amina",
  "last_name": "Benali",
  "role": "STUDENT",
  "date_joined": "2026-01-01T12:00:00Z"
}
```

Errors: `400 Bad Request` for invalid fields, a duplicate email, a password that fails validation, or a malformed body.

### Login

Endpoint: `POST /api/auth/login/` — public (no authentication required).

Request body: `{"email": "...", "password": "..."}` (both required).

Example request:

```http
POST /api/auth/login/
Content-Type: application/json

{
  "email": "student@example.com",
  "password": "<your-password>"
}
```

Success: `200 OK`

```json
{
  "access": "<access-token>",
  "refresh": "<refresh-token>",
  "user": {
    "id": 1,
    "email": "student@example.com",
    "first_name": "Amina",
    "last_name": "Benali",
    "role": "STUDENT",
    "date_joined": "2026-01-01T12:00:00Z"
  }
}
```

Errors:

- `400 Bad Request` for missing/invalid `email` or `password` fields or a malformed body.
- `401 Unauthorized` for an invalid email/password combination or an inactive account (`{"detail": "..."}`).

### Authenticated requests

Protected endpoints require the access token in the `Authorization` header using the `Bearer` scheme:

```http
Authorization: Bearer <access-token>
```

- Access tokens expire after 30 minutes.
- Refresh tokens expire after 7 days.
- Only the `Bearer` header type is accepted.
- Missing, expired, malformed, or invalid credentials return `401 Unauthorized`. For invalid or malformed Bearer tokens, the error body can include `detail`, `code`, and `messages`; missing credentials return `detail`.
- JWT authentication is stateless Bearer authentication; no cookie authentication is used.

### Current user

Endpoint: `GET /api/auth/me/` — requires authentication (either role).

Success: `200 OK` with the same safe user object shape as registration/login (`id`, `email`, `first_name`, `last_name`, `role`, `date_joined`).

Errors: `401 Unauthorized` when credentials are missing or invalid.

### Refresh an access token

Endpoint: `POST /api/auth/token/refresh/` — public (the refresh token is supplied in the request body).

Request body: `{"refresh": "<refresh-token>"}`.

Success: `200 OK`

```json
{
  "access": "<new-access-token>"
}
```

Refresh token rotation is disabled, so the response contains only a new access token and does not include a new refresh token.

Errors:

- `400 Bad Request` when `refresh` is missing or not a string, or the body is malformed.
- `401 Unauthorized` when the refresh token is invalid or expired, or the account is inactive. The error body includes both `detail` and `code`.

## API Documentation

The API documentation routes are public (no authentication required) and are excluded from the generated schema itself:

| Endpoint | Purpose |
| --- | --- |
| `GET /api/schema/` | Returns the OpenAPI 3.0.3 schema for the API. YAML is returned by default; request `Accept: application/vnd.oai.openapi+json` for JSON. |
| `GET /api/docs/swagger/` | Swagger UI interactive documentation, loading the schema from `/api/schema/`. |
| `GET /api/docs/redoc/` | ReDoc readable reference documentation, loading the schema from `/api/schema/`. |

The schema documents all 26 API operations across 20 API paths, including request bodies, query parameters, response schemas, status codes, and Bearer JWT security. Django admin routes and the schema/docs routes are not included in the schema.

## API Endpoints Reference

- **Base URL (local development):** `http://127.0.0.1:8000`
- **Request/response format:** JSON (`Content-Type: application/json`).
- **Authentication:** Protected endpoints require `Authorization: Bearer <access-token>`.
- **Common status codes:** `401` missing/invalid credentials; `403` role/ownership/permission failure; `404` resource not found or not visible to the authenticated user; `400` validation or business-rule error; `409` state/quota conflict where listed below.
- **Error bodies:** Validation errors are field-keyed JSON objects; other errors generally use `{"detail": "..."}`. JWT authentication errors may also include `code` and `messages`.

The endpoints below are grouped by feature. They match the generated OpenAPI schema and current URL configuration.

### Health

| Method | URL | Authentication | Request | Responses |
| --- | --- | --- | --- | --- |
| `GET` | `/api/health/` | Public | None | `200 OK` — `{"status": "ok"}` |

### Authentication endpoints

| Method | URL | Authentication / role | Request | Responses |
| --- | --- | --- | --- | --- |
| `POST` | `/api/auth/register/` | Public | JSON body: `email`, `password`, optional `first_name`, `last_name` | `201` user profile; `400` invalid data, duplicate email, weak password, or malformed body |
| `POST` | `/api/auth/login/` | Public | JSON body: `email`, `password` | `200` `{access, refresh, user}`; `400` missing/invalid field; `401` invalid credentials or inactive account |
| `POST` | `/api/auth/token/refresh/` | Public | JSON body: `refresh` | `200` `{access}`; `400` missing/invalid `refresh` field or malformed body; `401` invalid/expired refresh token or inactive account |
| `GET` | `/api/auth/me/` | Authenticated (either role) | None | `200` user profile; `401` authentication required or invalid |

See [Authentication](#authentication) for request/response examples and user profile fields.

### Events

| Method | URL | Authentication / role | Request | Responses |
| --- | --- | --- | --- | --- |
| `GET` | `/api/events/` | Authenticated (either role); visibility rules apply | Query parameters listed below | `200` paginated events; `400` invalid query parameter; `401` authentication required or invalid |
| `POST` | `/api/events/` | Authenticated `ORGANIZER` | Event fields listed below; starts in `DRAFT` status | `201` event; `400` invalid data or protected field supplied; `401` authentication required; `403` not an `ORGANIZER` |
| `GET` | `/api/events/{id}/` | Authenticated (either role); visibility rules apply | Path `id` | `200` event; `401` authentication required; `404` not found or not visible |
| `PUT` | `/api/events/{id}/` | Authenticated `ORGANIZER` who owns the event | Event fields listed below | `200` updated event; `400` invalid data or protected field; `401` authentication required; `403` not organizer or not owner; `404` not found or not visible |
| `PATCH` | `/api/events/{id}/` | Authenticated `ORGANIZER` who owns the event | Any subset of event fields | `200` updated event; `400` invalid data or protected field; `401` authentication required; `403` not organizer or not owner; `404` not found or not visible |

**Visibility:** `STUDENT` users see only `PUBLISHED` events. `ORGANIZER` users see all `PUBLISHED` events plus events they organize in any status (`DRAFT`, `PUBLISHED`, `CANCELLED`, `COMPLETED`).

**Event list query parameters:**

| Parameter | Description |
| --- | --- |
| `search` | Case-insensitive substring match on event title. |
| `city` | Case-insensitive exact match on event city. |
| `date_from` | Minimum event start date in `YYYY-MM-DD` format. |
| `date_to` | Maximum event start date in `YYYY-MM-DD` format; must be on or after `date_from`. |
| `status` | Filter by event status: `DRAFT`, `PUBLISHED`, `CANCELLED`, or `COMPLETED` (within visibility rules). |
| `page` | 1-based page number; default `1`. Invalid values return `400`. |
| `page_size` | Number of events per page; default `10`, maximum `50` (values above 50 are capped at 50). Invalid values return `400`. |

Event list results are ordered by `start_date` and `id`. Paginated response shape:

```json
{
  "count": 1,
  "next": null,
  "previous": null,
  "results": []
}
```

**Event request fields (`POST`, `PUT`, `PATCH`):**

| Field | Required | Type / notes |
| --- | --- | --- |
| `title` | Yes | String, max 255 characters. |
| `location` | Yes | String, max 255 characters. |
| `start_date` | Yes | ISO 8601 datetime. |
| `end_date` | Yes | ISO 8601 datetime; must be later than `start_date`. |
| `description` | No | String, may be blank. |
| `address` | No | String, max 255 characters, may be blank. |
| `city` | No | String, max 100 characters, may be blank. |
| `country` | No | String, max 100 characters, may be blank. |
| `latitude` | No | Nullable decimal with up to 6 decimal places. |
| `longitude` | No | Nullable decimal with up to 6 decimal places. |
| `image_url` | No | URL string up to 500 characters, or empty string. |
| `registration_deadline` | No | Nullable ISO 8601 datetime; must not be later than `start_date`. |
| `is_outdoor` | No | Boolean; defaults to `false`. |

- `organizer` is assigned from the authenticated user on creation.
- New events start with status `DRAFT`.
- Protected fields rejected if supplied: `organizer`, `status`, `id`, `created_at`, `updated_at`.
- `PUT` requires the same required fields as creation; optional fields omitted from a `PUT` request are left unchanged (source schema description). `PATCH` accepts any subset of editable fields. Ownership and status cannot be changed through update endpoints.

**Event response fields:** `id`, `organizer` (user id), `title`, `description`, `location`, `address`, `city`, `country`, `latitude`, `longitude`, `image_url`, `start_date`, `end_date`, `registration_deadline`, `is_outdoor`, `status`, `created_at`, `updated_at`.

### Event lifecycle

All lifecycle endpoints require authentication and an `ORGANIZER` who owns the target event. Non-organizers receive `403`; missing events or events not owned by the authenticated organizer receive `404`; unauthenticated requests receive `401`.

| Method | URL | Allowed transition / behavior | Responses |
| --- | --- | --- | --- |
| `POST` | `/api/events/{id}/publish/` | `DRAFT` → `PUBLISHED` | `200` event; `400` already published or cannot publish from current status; `401`, `403`, `404` |
| `POST` | `/api/events/{id}/cancel/` | `DRAFT` or `PUBLISHED` → `CANCELLED`; cancels confirmed reservations and invalidates valid tickets | `200` event; `400` already cancelled or cannot cancel from current status; `401`, `403`, `404` |
| `POST` | `/api/events/{id}/complete/` | `PUBLISHED` → `COMPLETED` | `200` event; `400` already completed or cannot complete from current status; `401`, `403`, `404` |
| `DELETE` | `/api/events/{id}/delete/` | Deletes a `DRAFT` event only | `204` no body; `400` event is not `DRAFT`; `401`, `403`, `404` |

Request bodies are not required for these actions. Note the delete endpoint path includes `/delete/`.

### Ticket categories

Ticket categories are free categories for an event. Allowed `category_type` values are `STANDARD`, `STUDENT`, and `STAFF`; only one category of each type is allowed per event. `total_quota` is an integer of at least `1`.

| Method | URL | Authentication / role | Request | Responses |
| --- | --- | --- | --- | --- |
| `GET` | `/api/events/{event_id}/categories/` | Authenticated; event must be visible | None | `200` list of categories ordered by `category_type`, `id`; `401`; `404` event not found or not visible |
| `POST` | `/api/events/{event_id}/categories/` | Authenticated `ORGANIZER` who owns the event | JSON body: `category_type`, `total_quota` | `201` category; `400` invalid data, duplicate category type, or protected field; `401`; `403` not an `ORGANIZER`; `404` event not found or not owned |
| `GET` | `/api/events/{event_id}/categories/{category_id}/` | Authenticated; event must be visible | Path parameters | `200` category; `401`; `404` event or category not found or not visible |
| `PATCH` | `/api/events/{event_id}/categories/{category_id}/` | Authenticated `ORGANIZER` who owns the event | Any subset of `category_type`, `total_quota` | `200` updated category; `400` invalid data, duplicate type, quota below confirmed reservations, or protected field; `401`; `403` not an `ORGANIZER`; `404` event/category not found or not owned |
| `DELETE` | `/api/events/{event_id}/categories/{category_id}/` | Authenticated `ORGANIZER` who owns the event | None | `204` no body; `401`; `403` not an `ORGANIZER`; `404` event/category not found or not owned; `409` ticket category cannot be deleted because it is referenced by existing reservations |

**Category request fields:**

| Field | Required | Notes |
| --- | --- | --- |
| `category_type` | Yes on create | One of `STANDARD`, `STUDENT`, `STAFF`. |
| `total_quota` | Yes on create | Integer ≥ 1. On update, cannot be reduced below the number of confirmed reservations for the category. |

Protected fields rejected if supplied: `id`, `event`, `created_at`, `updated_at`.

**Category response fields:** `id`, `event` (event id), `category_type`, `total_quota`, `created_at`, `updated_at`.

`Reservation.category` uses `PROTECT`, so a category referenced by any reservation (confirmed or cancelled) cannot be deleted; only categories with no reservations can be deleted successfully. Direct category deletion does not delete the event.

### Reservations

Reservations are free and available only to active authenticated `STUDENT` users. A student can have only one active (`CONFIRMED`) reservation per event and may reserve again after cancelling a previous reservation.

| Method | URL | Authentication / role | Request | Responses |
| --- | --- | --- | --- | --- |
| `POST` | `/api/events/{event_id}/reservations/` | Authenticated `STUDENT` | JSON body: `category_id` | `201` reservation (and one ticket is issued); `400` invalid data/unknown `category_id` or business-rule validation error (unpublished event, closed registration, category does not belong to event); `401`; `403` not an active `STUDENT`; `404` event not found or category no longer exists; `409` active reservation already exists or category has no remaining quota |
| `GET` | `/api/reservations/` | Authenticated `STUDENT` | None | `200` array of the student's reservations, newest first; `401`; `403` not an active `STUDENT` |
| `GET` | `/api/reservations/{reservation_id}/` | Authenticated `STUDENT` | Path `reservation_id` | `200` reservation; `401`; `403` not an active `STUDENT`; `404` not found or not owned by the student |
| `POST` | `/api/reservations/{reservation_id}/cancel/` | Authenticated `STUDENT` who owns the reservation | None | `200` updated reservation; `401`; `403` not an active `STUDENT` or does not own reservation; `404` reservation not found; `409` reservation is not `CONFIRMED` or changed concurrently |

**Create reservation request body:**

```json
{
  "category_id": 1
}
```

Only `category_id` is accepted. Protected fields (`id`, `student`, `student_id`, `event`, `event_id`, `category`, `status`, `created_at`, `updated_at`, `cancelled_at`) and unknown fields are rejected with `400`.

Reservation creation requires the event to be `PUBLISHED` and registration to be open: the current time must not be later than `registration_deadline` when it is set, or the event `start_date` when no deadline is set. The selected category must belong to the event and have remaining quota. Quota is counted from `CONFIRMED` reservations. Creation is atomic and issues exactly one ticket for the confirmed reservation.

**Reservation response fields:** `id`, `event` (nested `id`, `title`, `location`, `start_date`, `end_date`, `status`), `category` (nested `id`, `category_type`, `total_quota`), `status` (`CONFIRMED` or `CANCELLED`), `created_at`, `updated_at`, `cancelled_at` (null unless cancelled).

Cancelling a `CONFIRMED` reservation sets its status to `CANCELLED`, records `cancelled_at`, and invalidates any `VALID` ticket for that reservation.

### Tickets

Each confirmed reservation has one ticket, issued automatically when the reservation is created. There is no separate ticket list endpoint.

| Method | URL | Authentication / role | Request | Responses |
| --- | --- | --- | --- | --- |
| `GET` | `/api/reservations/{reservation_id}/ticket/` | Authenticated `STUDENT` who owns the reservation | Path `reservation_id` | `200` ticket with conditional QR payload; `401`; `403` not an active `STUDENT`; `404` reservation not found, not owned by the student, or has no ticket |

**Ticket response fields:**

| Field | Type / notes |
| --- | --- |
| `reservation_id` | Integer id of the reservation. |
| `public_id` | Ticket UUID string. |
| `status` | `VALID`, `USED`, or `CANCELLED`. |
| `created_at` | ISO 8601 datetime. |
| `used_at` | Nullable ISO 8601 datetime set when the ticket is accepted on scan. |
| `qr_payload` | Nullable string. When present, format is `<uuid>.<64-character HMAC-SHA256 hex>`. |

`qr_payload` is a signed value only when the ticket status is `VALID` or `USED`, the reservation status is `CONFIRMED`, and the event is not `CANCELLED`. It is `null` for cancelled tickets, cancelled reservations, or cancelled events. The signing secret itself is never exposed.

### QR scanning

| Method | URL | Authentication / role | Request | Responses |
| --- | --- | --- | --- | --- |
| `POST` | `/api/tickets/scan/` | Authenticated active `ORGANIZER` | JSON body: `qr_payload` | `200` `{"result": "..."}`; `400` missing, blank, or non-string `qr_payload`, or malformed JSON; `401`; `403` not an active `ORGANIZER` |

Request body:

```json
{
  "qr_payload": "<signed-ticket-qr-payload>"
}
```

Response:

```json
{
  "result": "ACCEPTED"
}
```

Possible `result` values:

| Result | Meaning |
| --- | --- |
| `ACCEPTED` | The payload signature is valid, the ticket belongs to an event organized by the authenticated organizer, the ticket is `VALID`, the reservation is `CONFIRMED`, and the event is not `CANCELLED`. The ticket becomes `USED` and `used_at` is set to the current time. |
| `ALREADY_USED` | The ticket was already `USED`. The first scan timestamp (`used_at`) is preserved and no state is changed. |
| `CANCELLED` | The ticket, reservation, or event is cancelled. |
| `INVALID` | Payload is malformed, has an invalid signature, does not reference a known ticket, or references a ticket that does not belong to an event owned by the authenticated organizer. |

Only the organizer who owns the event can successfully scan its tickets; a ticket for another organizer's event returns `INVALID`. Invalid and already-used scans do not modify ticket state.

### Weather

| Method | URL | Authentication / role | Request | Responses |
| --- | --- | --- | --- | --- |
| `GET` | `/api/events/{id}/weather/` | Authenticated; event must be visible | Path `id` | `200` weather forecast or availability reason; `401`; `404` event not found or not visible |

This endpoint always returns `200` for a visible event, including when weather is unavailable. The response is one of two shapes:

**Available forecast:**

```json
{
  "available": true,
  "timezone": "Europe/Paris",
  "forecast": [
    {
      "date": "2026-01-01",
      "weather_code": 1,
      "temperature_max_c": 12.5,
      "temperature_min_c": 4.2,
      "precipitation_probability_max_percent": 15.0,
      "precipitation_sum_mm": 0.0,
      "wind_speed_max_kmh": 18.0,
      "wind_gusts_max_kmh": 30.0,
      "uv_index_max": 2.5
    }
  ],
  "attribution": {
    "text": "Weather data by Open-Meteo.com",
    "url": "https://open-meteo.com/"
  }
}
```

The example numbers are illustrative only. Available forecasts contain daily values for up to seven local calendar days within the event range, starting no earlier than the current local date.

**Unavailable:**

```json
{
  "available": false,
  "reason": "INDOOR_EVENT"
}
```

Possible `reason` values:

| Reason | Condition |
| --- | --- |
| `INDOOR_EVENT` | `is_outdoor` is `false`. |
| `MISSING_COORDINATES` | `latitude` or `longitude` is missing. |
| `INVALID_COORDINATES` | Coordinates cannot be parsed or fall outside valid latitude/longitude ranges. |
| `EVENT_NOT_ACTIVE` | Event status is `CANCELLED` or `COMPLETED`. |
| `OUTSIDE_FORECAST_WINDOW` | Event starts more than 7 days from now or has already ended. |
| `WEATHER_UNAVAILABLE` | Open-Meteo request failed/was invalid, or no forecast days matched the event range. |

Weather data comes from Open-Meteo over HTTPS with a 5-second timeout. The service validates provider responses and uses Django's configured cache for successful forecasts for 30 minutes; failures are not cached. Django's default `LocMemCache` is per-process, so in a multi-worker deployment each worker may fetch its own copy.

## CORS Configuration

The React + Vite frontend runs on port `5173` while the Django API runs on port `8000`. These are different origins, so browsers require CORS headers (and preflight responses for requests that send `Authorization` or JSON `Content-Type` headers).

CORS is configured in `backend/config/settings.py` with `django-cors-headers`:

- `corsheaders` is in `INSTALLED_APPS`.
- `corsheaders.middleware.CorsMiddleware` is the first middleware, before `CommonMiddleware`.
- **Allowed development origins:**
  - `http://localhost:5173`
  - `http://127.0.0.1:5173`
- **Allowed methods:** `DELETE`, `GET`, `OPTIONS`, `PATCH`, `POST`, `PUT`
- **Allowed request headers:** `accept`, `authorization`, `content-type`, `user-agent`, `x-csrftoken`, `x-requested-with`
- **Credentials:** `CORS_ALLOW_CREDENTIALS = False`
- **Wildcard origins:** disabled (`CORS_ALLOW_ALL_ORIGINS = False`)

CORS is required because the frontend sends the JWT access token in the `Authorization: Bearer <access-token>` header. That header is explicitly allowed. Because authentication uses JWT Bearer tokens rather than cookies, credentialed CORS is disabled and no cross-origin cookies are required.

Production origins must be explicitly configured when the real frontend domain is known. Do not use wildcard origins or invent a production domain. The current configuration intentionally lists only local development origins.

## Running Tests

Run tests from `backend/` with the virtual environment active (or call `.\.venv\Scripts\python.exe` directly). From the repository root, run the commands below; if you are already in `backend/`, omit `cd backend`:

```powershell
cd backend
.\.venv\Scripts\Activate.ps1
python -m pytest
```

`backend/pytest.ini` configures pytest to use `config.settings_test` and discovers `test_*.py` and `tests.py` files. Focused schema/CORS tests can be run with:

```powershell
python -m pytest config/tests.py config/test_cors.py
```

### Isolated test settings

`config/settings_test.py` imports the main settings and overrides:

- `DATABASES` to use in-memory SQLite (`:memory:`).
- `TICKET_SIGNING_SECRET` to a deterministic test-only value.

Tests therefore run without Neon or any external database. However, SQLite in-memory does not prove PostgreSQL concurrency behavior (for example, row-lock contention and `select_for_update` behavior under concurrent PostgreSQL transactions). The application's atomic transactions and locking are implemented for PostgreSQL, and concurrency-sensitive behavior should be verified against PostgreSQL when possible.

### Django system check

```powershell
python manage.py check --settings=config.settings_test
```

### Migration consistency check

Check that models and migrations are in sync without applying migrations:

```powershell
python manage.py makemigrations --check --dry-run --settings=config.settings_test
```

### Schema validation

Generate and validate the OpenAPI schema with warnings treated as failures (writes a temporary file outside the repository in PowerShell):

```powershell
python manage.py spectacular --settings=config.settings_test --validate --fail-on-warn --file "$env:TEMP\eventcheck-schema.yaml"
```

## Security and Important Business Rules

- **Free service only:** All reservations and tickets are free. There are no prices, payments, checkout flows, or payment gateways. No proof document is required for `STUDENT` or `STAFF` ticket categories.
- **Password handling:** Passwords are write-only in API serializers and are never returned in responses. Registration runs Django's configured password validators (user-attribute similarity, minimum length, common-password, and numeric-password checks). `PASSWORD_HASHERS` prefers `Argon2PasswordHasher` for new passwords, with Django's default hashers retained for compatibility. Email addresses are normalized to lowercase and must be unique case-insensitively.
- **JWT authentication:** Protected API endpoints use SimpleJWT `JWTAuthentication` with `Authorization: Bearer <access-token>`. Access tokens last 30 minutes and refresh tokens last 7 days. The refresh endpoint returns only a new access token (refresh token rotation is disabled). Real `SECRET_KEY` and `TICKET_SIGNING_SECRET` values are supplied through environment variables, not stored in the repository; the only built-in secret-like values are the clearly marked development-only and test-only fallbacks in `config/settings.py` and `config/settings_test.py`.
- **Roles and ownership:** There are exactly two roles, `STUDENT` and `ORGANIZER`, and each account has one role. Public registration creates `STUDENT` accounts only. Organizers can create/modify only their own events and categories, manage lifecycle actions only for their own events, and scan tickets only for their own events. Students can act only on their own reservations. Role and active-account checks are enforced in views and services; failures return `403` (or `401` for missing/invalid authentication).
- **Single active reservation:** A student can have at most one `CONFIRMED` reservation per event, enforced by service logic and a partial unique database constraint (`uniq_active_reservation_student_event` on `student` and `event` where status is `CONFIRMED`). Cancelled reservations are excluded from that constraint, so a student can reserve again after cancelling if the event is still open and quota remains.
- **Reservation quota integrity:** Reservation creation, cancellation, event cancellation, category updates, and ticket scanning use `transaction.atomic` and database row locks in a consistent order (`Event` → `TicketCategory` → `Reservation` → `Ticket` where applicable). Quota consumption counts `CONFIRMED` reservations and checks against `total_quota`, preventing overbooking; category quota cannot be reduced below the number of confirmed reservations. Database constraints enforce quota ≥ 1, valid reservation/ticket/category statuses, and status/timestamp consistency (for example, cancelled reservations require `cancelled_at`, and used tickets require `used_at`).
- **One ticket per confirmed reservation:** Each `Ticket` has a one-to-one relationship with a `Reservation`. Ticket issuance is atomic and returns the existing ticket if one already exists; only confirmed reservations can receive tickets.
- **Ticket QR signing:** Tickets are signed with HMAC-SHA256 using the dedicated `TICKET_SIGNING_SECRET` environment variable (never reuse `SECRET_KEY`). A QR payload is formatted as `<uuid>.<64-character HMAC-SHA256 hex>` over the ticket's canonical UUID string. Verification validates format, UUID, and signature using constant-time comparison (`hmac.compare_digest`). The signing secret is never returned by the API and must never be committed or logged. If the signing secret is missing, ticket signing/issuance/scanning fails closed with `ImproperlyConfigured`.
- **Single-use QR scanning:** A scan requires an active `ORGANIZER` and checks that the ticket belongs to an event they organize. A valid ticket is marked `USED` with `used_at` set once. A second scan returns `ALREADY_USED` and preserves the first `used_at` timestamp. Invalid signatures, unknown tickets, tickets for another organizer's event, and structurally malformed payload strings return `INVALID` without modifying ticket state. Missing, blank, or non-string `qr_payload` values are rejected with `400`.
- **Event cancellation cascade:** Cancelling a `DRAFT` or `PUBLISHED` event runs in a transaction, sets the event to `CANCELLED`, cancels all `CONFIRMED` reservations for that event (recording `cancelled_at`), and marks `VALID` tickets as `CANCELLED`. Already `USED` tickets remain `USED`, but because the event/reservation is cancelled, QR scanning returns `CANCELLED` and ticket retrieval returns `qr_payload: null`.
- **Reservation and ticket invalidation:** Cancelling one's own `CONFIRMED` reservation sets it to `CANCELLED` with a timestamp and invalidates its `VALID` ticket. Tokens/QR payloads for cancelled tickets, cancelled reservations, or cancelled events are not exposed (`qr_payload` is `null`). Cancelling an event only works from `DRAFT` or `PUBLISHED`; deleting an event is allowed only in `DRAFT` status.

## Troubleshooting

| Problem | Cause / fix |
| --- | --- |
| `ImproperlyConfigured: SECRET_KEY must be set in the environment when DEBUG is False.` | `DEBUG` is false and `SECRET_KEY` is empty. Set `SECRET_KEY` in `backend/.env` or the process environment, or use `DEBUG=True` for local development only. |
| `ImproperlyConfigured: TICKET_SIGNING_SECRET must be configured.` | Ticket operations require `TICKET_SIGNING_SECRET`. Set a dedicated random secret in `backend/.env` (do not reuse `SECRET_KEY`). |
| `ImproperlyConfigured: Incomplete PostgreSQL configuration; missing: ...` | One or more discrete `DB_*` variables is set without `DB_NAME`, `DB_USER`, or `DB_HOST`. Fill in all required discrete values, use `DATABASE_URL` instead, or remove all `DB_*` values to use the SQLite development fallback. |
| `ImproperlyConfigured: DATABASE_URL must use the postgres or postgresql scheme.` / `must include a hostname` / `must include a database name` / `contains an invalid port` | Fix the PostgreSQL URL, or comment out/remove `DATABASE_URL` if using discrete `DB_*` settings or SQLite. |
| `ImproperlyConfigured: DATABASE_URL or DB_NAME/DB_USER/DB_HOST must be set when DEBUG is False.` | Configure PostgreSQL (`DATABASE_URL` or discrete `DB_*`) or set `DEBUG=True` for local SQLite use. |
| Settings ignore changes in `backend/.env` | `python-dotenv` loads `backend/.env` from the `backend/` settings location, and existing process environment variables take precedence over `.env`. Ensure the file is at `backend/.env` and that conflicting environment variables are not set. |
| `No module named django` when running Python commands | Run commands from `backend/` using the project virtual environment: activate `.venv` or invoke `.\.venv\Scripts\python.exe`. |
| `401 Unauthorized` on a protected endpoint | Include `Authorization: Bearer <access-token>` with a valid, unexpired access token. Access tokens last 30 minutes; use `POST /api/auth/token/refresh/` with the refresh token to obtain a new access token. |
| `403 Forbidden` despite being logged in | The endpoint requires a different role or ownership: students can act only on their own reservations, and organizer actions require an owning organizer. Public registration creates `STUDENT` accounts only; create organizer accounts locally with `createsuperuser` or Django admin. |
| Browser reports a CORS error or missing `Access-Control-Allow-Origin` | The frontend origin must exactly match an origin in `CORS_ALLOWED_ORIGINS` (`http://localhost:5173` or `http://127.0.0.1:5173` in development). For a production frontend, configure its real origin explicitly in settings; wildcard origins are disabled. Requests needing preflight must use allowed methods and headers. |
| Weather endpoint returns `available: false` | This is expected behavior for ineligible events, missing/invalid coordinates, cancelled/completed events, events outside the forecast window, or Open-Meteo failures. Check the returned `reason` and the event's fields/status. |
| Tests cannot find Django settings | Run pytest from `backend/` so `pytest.ini` is loaded, or pass `--ds=config.settings_test`. Tests must not use any real Neon database. |
