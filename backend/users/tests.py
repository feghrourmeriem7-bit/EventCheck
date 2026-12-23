from django.contrib import admin
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.test import TestCase
from django.urls import reverse

from users.admin import CustomUserChangeForm, CustomUserCreationForm, UserAdmin
from users.models import User


class UserModelTests(TestCase):
    """Tests for the custom email-based User model and manager."""

    def test_custom_user_model_is_configured(self):
        self.assertIs(get_user_model(), User)
        self.assertEqual(User.USERNAME_FIELD, "email")
        self.assertEqual(User.REQUIRED_FIELDS, [])
        field_names = {field.name for field in User._meta.get_fields()}
        self.assertNotIn("username", field_names)

    def test_create_user_success_and_defaults(self):
        user = User.objects.create_user(
            email="student@example.com",
            password="StrongPassword123!",
            first_name="Amina",
            last_name="Benali",
        )
        self.assertIsNotNone(user.id)
        self.assertEqual(user.email, "student@example.com")
        self.assertEqual(user.first_name, "Amina")
        self.assertEqual(user.last_name, "Benali")
        self.assertEqual(user.role, User.Role.STUDENT)
        self.assertTrue(user.is_active)
        self.assertFalse(user.is_staff)
        self.assertFalse(user.is_superuser)
        self.assertIsNotNone(user.date_joined)
        self.assertEqual(str(user), "student@example.com")

    def test_password_is_hashed_and_verifiable(self):
        raw_password = "StrongPassword123!"
        user = User.objects.create_user(
            email="hash@example.com",
            password=raw_password,
        )
        self.assertNotEqual(user.password, raw_password)
        self.assertTrue(user.check_password(raw_password))
        self.assertFalse(user.check_password("WrongPassword123!"))

    def test_email_is_normalized_to_lowercase(self):
        user = User.objects.create_user(
            email="  Test.User@Example.COM  ",
            password="StrongPassword123!",
        )
        self.assertEqual(user.email, "test.user@example.com")

    def test_direct_save_normalizes_email_to_lowercase(self):
        user = User(email="Mixed.Case@Example.ORG")
        user.set_password("StrongPassword123!")
        user.save()
        user.refresh_from_db()
        self.assertEqual(user.email, "mixed.case@example.org")

    def test_missing_email_is_rejected(self):
        with self.assertRaises(ValueError):
            User.objects.create_user(email=None, password="StrongPassword123!")

    def test_empty_email_is_rejected(self):
        with self.assertRaises(ValueError):
            User.objects.create_user(email="", password="StrongPassword123!")
        with self.assertRaises(ValueError):
            User.objects.create_user(email="   ", password="StrongPassword123!")

    def test_missing_or_empty_password_is_rejected(self):
        with self.assertRaises(ValueError):
            User.objects.create_user(email="nopass@example.com", password=None)
        with self.assertRaises(ValueError):
            User.objects.create_user(email="emptypass@example.com", password="")

    def test_create_superuser_defaults_and_permissions(self):
        admin_user = User.objects.create_superuser(
            email="Admin@Example.com",
            password="AdminPassword123!",
        )
        self.assertEqual(admin_user.email, "admin@example.com")
        self.assertTrue(admin_user.is_staff)
        self.assertTrue(admin_user.is_superuser)
        self.assertTrue(admin_user.is_active)
        self.assertEqual(admin_user.role, User.Role.ORGANIZER)
        self.assertTrue(admin_user.check_password("AdminPassword123!"))

    def test_create_superuser_rejects_invalid_flags(self):
        with self.assertRaises(ValueError):
            User.objects.create_superuser(
                email="bad1@example.com",
                password="AdminPassword123!",
                is_staff=False,
            )
        with self.assertRaises(ValueError):
            User.objects.create_superuser(
                email="bad2@example.com",
                password="AdminPassword123!",
                is_superuser=False,
            )
        with self.assertRaises(ValueError):
            User.objects.create_superuser(
                email="bad3@example.com",
                password="AdminPassword123!",
                is_active=False,
            )

    def test_default_role_is_student_and_organizer_can_be_assigned(self):
        student = User.objects.create_user(
            email="s@example.com",
            password="StrongPassword123!",
        )
        organizer = User.objects.create_user(
            email="o@example.com",
            password="StrongPassword123!",
            role=User.Role.ORGANIZER,
        )
        self.assertEqual(student.role, User.Role.STUDENT)
        self.assertEqual(organizer.role, User.Role.ORGANIZER)

    def test_case_insensitive_email_uniqueness(self):
        User.objects.create_user(
            email="test@example.com",
            password="StrongPassword123!",
        )
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                User.objects.create_user(
                    email="Test@example.com",
                    password="AnotherPassword123!",
                )

    def test_case_insensitive_db_constraint_bypassing_save(self):
        first = User.objects.create_user(
            email="unique@example.com",
            password="StrongPassword123!",
        )
        second = User.objects.create_user(
            email="other@example.com",
            password="StrongPassword123!",
        )
        # Update directly at SQL level to bypass Python save() lowercasing.
        User.objects.filter(pk=first.pk).update(email="Unique@Example.com")
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                User.objects.filter(pk=second.pk).update(email="unique@example.com")


class UserAdminAndHealthTests(TestCase):
    """Tests for custom User admin registration, forms, and existing health endpoint."""

    def test_admin_registration_and_configuration(self):
        self.assertIn(User, admin.site._registry)
        model_admin = admin.site._registry[User]
        self.assertIsInstance(model_admin, UserAdmin)
        self.assertEqual(
            model_admin.list_display,
            ("email", "first_name", "last_name", "role", "is_active", "is_staff"),
        )
        self.assertEqual(
            model_admin.search_fields,
            ("email", "first_name", "last_name"),
        )
        self.assertEqual(model_admin.ordering, ("email",))

    def test_admin_creation_form_creates_user_with_hashed_password(self):
        form = CustomUserCreationForm(
            data={
                "email": "New.AdminUser@Example.com",
                "first_name": "Karim",
                "last_name": "Said",
                "role": User.Role.ORGANIZER,
                "password1": "ComplexPass123!",
                "password2": "ComplexPass123!",
            }
        )
        self.assertTrue(form.is_valid(), form.errors)
        user = form.save()
        self.assertEqual(user.email, "new.adminuser@example.com")
        self.assertEqual(user.role, User.Role.ORGANIZER)
        self.assertTrue(user.check_password("ComplexPass123!"))

    def test_admin_creation_form_rejects_case_insensitive_duplicate_email(self):
        User.objects.create_user(
            email="duplicate@example.com",
            password="ComplexPass123!",
        )
        form = CustomUserCreationForm(
            data={
                "email": "Duplicate@Example.com",
                "first_name": "Test",
                "last_name": "Dup",
                "role": User.Role.STUDENT,
                "password1": "ComplexPass123!",
                "password2": "ComplexPass123!",
            }
        )
        self.assertFalse(form.is_valid())
        self.assertIn("email", form.errors)

    def test_admin_change_form_updates_user(self):
        user = User.objects.create_user(
            email="edit@example.com",
            password="ComplexPass123!",
        )
        form = CustomUserChangeForm(
            instance=user,
            data={
                "email": "Edited@Example.com",
                "first_name": "Lina",
                "last_name": "Kaci",
                "role": User.Role.ORGANIZER,
                "is_active": True,
                "is_staff": False,
                "is_superuser": False,
                "date_joined": user.date_joined,
            },
        )
        self.assertTrue(form.is_valid(), form.errors)
        updated = form.save()
        self.assertEqual(updated.email, "edited@example.com")
        self.assertEqual(updated.role, User.Role.ORGANIZER)
        self.assertTrue(updated.check_password("ComplexPass123!"))

    def test_health_endpoint_remains_functional(self):
        response = self.client.get(reverse("health"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "ok"})


class AuthAPITests(TestCase):
    """Tests for registration, login, token refresh, and current-user API endpoints."""

    def setUp(self):
        from rest_framework.test import APIClient

        self.api_client = APIClient()
        self.register_url = reverse("auth-register")
        self.login_url = reverse("auth-login")
        self.refresh_url = reverse("auth-token-refresh")
        self.me_url = reverse("auth-me")

    def test_register_student_success_and_safe_response(self):
        raw_password = "EventCheck#2026!"
        response = self.api_client.post(
            self.register_url,
            {
                "email": "  New.Student@Example.COM  ",
                "password": raw_password,
                "first_name": "Sara",
                "last_name": "Amrani",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["email"], "new.student@example.com")
        self.assertEqual(response.data["first_name"], "Sara")
        self.assertEqual(response.data["last_name"], "Amrani")
        self.assertEqual(response.data["role"], User.Role.STUDENT)
        self.assertIn("id", response.data)
        self.assertIn("date_joined", response.data)
        self.assertNotIn("password", response.data)
        self.assertNotIn("is_staff", response.data)
        self.assertNotIn("is_superuser", response.data)

        user = User.objects.get(email="new.student@example.com")
        self.assertNotEqual(user.password, raw_password)
        self.assertTrue(user.check_password(raw_password))
        self.assertFalse(user.is_staff)
        self.assertFalse(user.is_superuser)

    def test_register_ignores_privileged_role_and_flags(self):
        response = self.api_client.post(
            self.register_url,
            {
                "email": "sneaky@example.com",
                "password": "EventCheck#2026!",
                "first_name": "Ali",
                "last_name": "Mansour",
                "role": User.Role.ORGANIZER,
                "is_staff": True,
                "is_superuser": True,
            },
            format="json",
        )
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["role"], User.Role.STUDENT)

        user = User.objects.get(email="sneaky@example.com")
        self.assertEqual(user.role, User.Role.STUDENT)
        self.assertFalse(user.is_staff)
        self.assertFalse(user.is_superuser)

    def test_register_rejects_duplicate_email_case_insensitive(self):
        User.objects.create_user(
            email="student@example.com",
            password="EventCheck#2026!",
        )
        response = self.api_client.post(
            self.register_url,
            {
                "email": "Student@Example.COM",
                "password": "AnotherStrong#2026!",
                "first_name": "Dup",
                "last_name": "User",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("email", response.data)

    def test_register_rejects_invalid_email(self):
        response = self.api_client.post(
            self.register_url,
            {
                "email": "not-an-email",
                "password": "EventCheck#2026!",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("email", response.data)

    def test_register_rejects_weak_passwords(self):
        weak_passwords = [
            "short",        # too short
            "password123",  # too common
            "1234567890",   # entirely numeric
            "amina.benali@example.com",  # similar to user email attribute
        ]
        for weak in weak_passwords:
            with self.subTest(password=weak):
                response = self.api_client.post(
                    self.register_url,
                    {
                        "email": "amina.benali@example.com",
                        "password": weak,
                        "first_name": "Amina",
                        "last_name": "Benali",
                    },
                    format="json",
                )
                self.assertEqual(response.status_code, 400)
                self.assertIn("password", response.data)

    def test_login_success_returns_tokens_and_safe_user(self):
        user = User.objects.create_user(
            email="login@example.com",
            password="EventCheck#2026!",
            first_name="Nadia",
            last_name="Cherif",
        )
        response = self.api_client.post(
            self.login_url,
            {
                "email": "Login@Example.COM",
                "password": "EventCheck#2026!",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIn("access", response.data)
        self.assertIn("refresh", response.data)
        self.assertEqual(response.data["user"]["id"], user.id)
        self.assertEqual(response.data["user"]["email"], "login@example.com")
        self.assertEqual(response.data["user"]["role"], User.Role.STUDENT)
        self.assertNotIn("password", response.data["user"])

    def test_login_invalid_credentials_does_not_reveal_email_existence(self):
        User.objects.create_user(
            email="exists@example.com",
            password="EventCheck#2026!",
        )
        wrong_password_resp = self.api_client.post(
            self.login_url,
            {
                "email": "exists@example.com",
                "password": "WrongPassword#2026!",
            },
            format="json",
        )
        unknown_email_resp = self.api_client.post(
            self.login_url,
            {
                "email": "doesnotexist@example.com",
                "password": "WrongPassword#2026!",
            },
            format="json",
        )
        self.assertEqual(wrong_password_resp.status_code, 401)
        self.assertEqual(unknown_email_resp.status_code, 401)
        self.assertEqual(wrong_password_resp.data, unknown_email_resp.data)

    def test_login_rejects_inactive_user(self):
        User.objects.create_user(
            email="inactive@example.com",
            password="EventCheck#2026!",
            is_active=False,
        )
        response = self.api_client.post(
            self.login_url,
            {
                "email": "inactive@example.com",
                "password": "EventCheck#2026!",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 401)

    def test_token_refresh_returns_new_access_token(self):
        User.objects.create_user(
            email="refresh@example.com",
            password="EventCheck#2026!",
        )
        login_resp = self.api_client.post(
            self.login_url,
            {
                "email": "refresh@example.com",
                "password": "EventCheck#2026!",
            },
            format="json",
        )
        refresh_token = login_resp.data["refresh"]

        refresh_resp = self.api_client.post(
            self.refresh_url,
            {"refresh": refresh_token},
            format="json",
        )
        self.assertEqual(refresh_resp.status_code, 200, refresh_resp.data)
        self.assertIn("access", refresh_resp.data)

        invalid_resp = self.api_client.post(
            self.refresh_url,
            {"refresh": "invalid.token.value"},
            format="json",
        )
        self.assertEqual(invalid_resp.status_code, 401)

    def test_me_endpoint_authenticated(self):
        user = User.objects.create_user(
            email="me@example.com",
            password="EventCheck#2026!",
            first_name="Youssef",
            last_name="Boudiaf",
        )
        login_resp = self.api_client.post(
            self.login_url,
            {
                "email": "me@example.com",
                "password": "EventCheck#2026!",
            },
            format="json",
        )
        access_token = login_resp.data["access"]
        self.api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {access_token}")

        response = self.api_client.get(self.me_url)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(
            set(response.data.keys()),
            {"id", "email", "first_name", "last_name", "role", "date_joined"},
        )
        self.assertEqual(response.data["id"], user.id)
        self.assertEqual(response.data["email"], "me@example.com")
        self.assertEqual(response.data["first_name"], "Youssef")
        self.assertEqual(response.data["last_name"], "Boudiaf")
        self.assertEqual(response.data["role"], User.Role.STUDENT)

    def test_me_endpoint_rejects_unauthenticated_and_invalid_token(self):
        unauth_resp = self.api_client.get(self.me_url)
        self.assertEqual(unauth_resp.status_code, 401)

        self.api_client.credentials(HTTP_AUTHORIZATION="Bearer invalid.jwt.token")
        invalid_resp = self.api_client.get(self.me_url)
        self.assertEqual(invalid_resp.status_code, 401)

    def test_health_endpoint_accessible_without_auth(self):
        response = self.api_client.get(reverse("health"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "ok"})


class PasswordHashingComplianceTests(TestCase):
    """Tests confirming Argon2 is the default password hasher with PBKDF2 compatibility."""

    def test_new_user_password_uses_argon2(self):
        from django.contrib.auth.hashers import identify_hasher

        raw_password = "EventCheck#2026!"
        user = User.objects.create_user(
            email="argon2@example.com",
            password=raw_password,
        )
        hasher = identify_hasher(user.password)
        self.assertEqual(hasher.algorithm, "argon2")
        self.assertTrue(user.password.startswith("argon2$"))
        self.assertTrue(user.check_password(raw_password))

    def test_existing_pbkdf2_password_hash_remains_verifiable(self):
        from django.contrib.auth.hashers import identify_hasher, make_password

        raw_password = "LegacyPassword#2026!"
        legacy_hash = make_password(raw_password, hasher="pbkdf2_sha256")
        user = User.objects.create(
            email="legacy@example.com",
            password=legacy_hash,
        )
        self.assertEqual(identify_hasher(user.password).algorithm, "pbkdf2_sha256")
        self.assertTrue(user.check_password(raw_password))
        self.assertFalse(user.check_password("WrongPassword#2026!"))
