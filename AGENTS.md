# EventCheck — Project Context

## 1. Project Overview
EventCheck is a web application for managing student events, reservations, free tickets, and QR-code access control.

## 2. Technology Stack
- Backend: Django and Django REST Framework.
- Database: PostgreSQL hosted on Neon.
- Authentication: Email and password using JWT.
- Frontend: React, Vite, and Tailwind CSS. The frontend is developed separately by other team members.

## 3. User Roles
There are exactly two user roles:
- STUDENT
- ORGANIZER

Each account has one role.

## 4. Main Features
- User registration and authentication.
- Event creation and management by organizers.
- Event browsing by students.
- Ticket categories and quota management.
- Student reservations and cancellations.
- QR ticket generation and cryptographic signature.
- QR-code scanning and ticket validation.
- Weather information for eligible outdoor events.

## 5. Ticket Categories
Supported categories:
- STANDARD
- STUDENT
- STAFF

These are ticket categories, not user roles.

All tickets and reservations are completely FREE.
Never implement prices, payments, checkout, or payment gateways.

## 6. Business Rules
- A student can have only one active reservation per event.
- A student may reserve again after cancelling a previous reservation.
- The system must prevent overbooking.
- Reservation and quota updates must be atomic.
- Each confirmed reservation has one ticket.
- QR tokens must be signed using HMAC-SHA256.
- Never expose the signing secret.
- A ticket can be used only once.
- A second scan must return ALREADY_USED and preserve the first scan timestamp.
- Cancelling an event must cancel its reservations and invalidate its tickets.
- No proof document is required for STUDENT or STAFF ticket categories.

## 7. Backend Architecture
Use this structure:
- Django models for database entities.
- Function-based Django REST Framework views using `@api_view`.
- Separate service functions for business logic when appropriate.
- Serializers for request validation and response formatting.
- URL configuration for API routes.
- Tests for important business rules.

## 8. Development Rules
- Implement the project incrementally, one logical feature at a time.
- Never generate the entire application in one task.
- Before coding, inspect the existing project structure.
- Modify only files necessary for the requested feature.
- Do not overwrite working code unnecessarily.
- Explain every created or modified file.
- Run relevant checks and tests after each feature.
- Do not proceed to the next feature until the current one is validated.
- Never hardcode passwords, API keys, tokens, or secrets.
- Use environment variables for sensitive configuration.
- Keep `.env` out of Git.
- Do not develop frontend code in this repository's backend tasks.
- Do not introduce prices or payment functionality.

## 9. Current Development Stage
The repository contains the initial Django project.
The next development task will be backend configuration and custom user authentication.

Do not implement that task yet. Only create this `AGENTS.md` file.
