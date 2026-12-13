"""Completeness and permission regression tests for project Admin registration."""
from types import SimpleNamespace

from django.contrib import admin
from django.test import RequestFactory, SimpleTestCase

from core.admin_registry import PROJECT_APP_LABELS, discover_project_models, register_missing_project_models


class FakeAdminUser:
    is_active = True
    is_staff = True

    def __init__(self, permissions=(), is_superuser=False):
        self.permissions = set(permissions)
        self.is_superuser = is_superuser

    def has_perm(self, permission, obj=None):
        return self.is_superuser or permission in self.permissions


class ProjectAdminRegistrationTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def test_every_project_concrete_model_is_registered(self):
        inventory = discover_project_models()
        self.assertTrue(inventory, "No project models discovered")
        missing = [f"{row['app_label']}.{row['model']}" for row in inventory if not row["registered"]]
        self.assertEqual(missing, [])
        self.assertTrue(set(row["app_label"] for row in inventory).issubset(set(PROJECT_APP_LABELS)))

    def test_superuser_can_view_every_registered_project_model(self):
        from django.apps import apps
        request = self.factory.get("/admin/")
        request.user = FakeAdminUser(is_superuser=True)
        for row in discover_project_models():
            model = apps.get_model(row["app_label"], row["model"])
            model_admin = admin.site._registry[model]
            self.assertTrue(
                model_admin.has_view_permission(request),
                f"Superuser cannot view {model._meta.label} in Django Admin",
            )

    def test_generated_registration_preserves_default_django_permissions(self):
        row = next(row for row in discover_project_models() if row["app_label"] == "promotions")
        from django.apps import apps
        model = apps.get_model(row["app_label"], row["model"])
        model_admin = admin.site._registry[model]
        request = self.factory.get("/admin/")
        request.user = FakeAdminUser()
        self.assertFalse(model_admin.has_view_permission(request))
        request.user = FakeAdminUser({f"{model._meta.app_label}.view_{model._meta.model_name}"})
        self.assertTrue(model_admin.has_view_permission(request))
        self.assertFalse(model_admin.has_change_permission(request))

    def test_sensitive_credentials_are_excluded_from_generated_forms(self):
        from django.apps import apps
        checks = (
            ("home", "StaffSecurityChallenge", "otp_hash"),
            ("manager", "ManagerProfile", "totp_secret_encrypted"),
            ("payments", "EscrowPayment", "provider_payload"),
            ("support", "SupportAccessGrant", "session_token_hash"),
        )
        for app_label, model_name, field_name in checks:
            model = apps.get_model(app_label, model_name)
            model_admin = admin.site._registry[model]
            request = self.factory.get("/admin/")
            self.assertIn(field_name, model_admin.get_exclude(request))

    def test_financial_and_security_history_is_read_only(self):
        from django.apps import apps
        checks = (("payments", "EscrowPayment"), ("core", "AuditLog"), ("home", "StaffPasswordResetToken"))
        request = self.factory.get("/admin/")
        request.user = FakeAdminUser(is_superuser=True)
        for app_label, model_name in checks:
            model = apps.get_model(app_label, model_name)
            model_admin = admin.site._registry[model]
            self.assertFalse(model_admin.has_add_permission(request))
            self.assertFalse(model_admin.has_delete_permission(request))
            self.assertTrue(model_admin.has_view_permission(request))
            self.assertFalse(model_admin.has_change_permission(request))

    def test_repeated_registration_is_idempotent(self):
        self.assertEqual(register_missing_project_models("home"), ())

    def test_existing_custom_admin_classes_and_actions_are_preserved(self):
        from home.models import CustomUser
        from payments.models import PaymentReceiptEmail
        from home.admin import CustomUserAdmin
        from payments.admin import PaymentReceiptEmailAdmin

        self.assertIsInstance(admin.site._registry[CustomUser], CustomUserAdmin)
        self.assertIsInstance(admin.site._registry[PaymentReceiptEmail], PaymentReceiptEmailAdmin)
        self.assertIn("anonymize_customer_accounts", CustomUserAdmin.actions)
        self.assertIn("retry_failed_receipts", PaymentReceiptEmailAdmin.actions)

    def test_sensitive_custom_admin_fields_are_not_exposed(self):
        from services.models import ArtisanVerification
        from services.admin import ArtisanVerificationAdmin
        from payments.models import ArtisanPayoutAccount
        from payments.admin import ArtisanPayoutAccountAdmin

        self.assertIn("verified_identity_name_encrypted", ArtisanVerificationAdmin.exclude)
        self.assertIn("account_number_encrypted", ArtisanPayoutAccountAdmin.exclude)

    def test_non_staff_users_are_denied_the_admin_site(self):
        request = self.factory.get("/admin/")
        request.user = SimpleNamespace(is_active=True, is_staff=False)
        self.assertFalse(admin.site.has_permission(request))

    def test_no_auto_created_intermediary_model_is_registered(self):
        from django.apps import apps
        for label in PROJECT_APP_LABELS:
            config = apps.get_app_config(label)
            for model in config.get_models(include_auto_created=True, include_swapped=False):
                if model._meta.auto_created:
                    self.assertFalse(admin.site.is_registered(model), model._meta.label)
