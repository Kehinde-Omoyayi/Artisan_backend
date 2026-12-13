from datetime import timedelta
from decimal import Decimal

from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from home.models import CustomUser, ServiceCategory
from manager.config_spec import ConfigError, normalise
from manager.models import ConfigChangeRequest, PlatformConfigVersion
from manager.services.config_engine import (
    ConfigConflictError,
    ConfigPermissionError,
    approve_change,
    current,
    invalidate_cache,
    request_change,
)
from manager.services.auth import issue_step_up
from manager.services.fees import quote


class DynamicPricingEngineTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.requester = CustomUser.objects.create_superuser(
            email="pricing-requester@example.test", first_name="Pricing", last_name="Requester",
            password="SecureTestPassword123!",
        )
        cls.approver = CustomUser.objects.create_superuser(
            email="pricing-approver@example.test", first_name="Pricing", last_name="Approver",
            password="SecureTestPassword123!",
        )
        cls.third_manager = CustomUser.objects.create_superuser(
            email="pricing-third@example.test", first_name="Pricing", last_name="Third",
            password="SecureTestPassword123!",
        )

    def setUp(self):
        cache.clear()

    def tearDown(self):
        cache.clear()

    def _propose_and_approve(self, key, value, *, reason="Approved pricing test change"):
        with self.captureOnCommitCallbacks(execute=True):
            change = request_change(
                user=self.requester, key=key, value=value, reason=reason,
            )
            self.assertEqual(change.status, ConfigChangeRequest.Status.PENDING)
            with self.assertRaises(ConfigPermissionError):
                approve_change(user=self.requester, change=change)
            approve_change(user=self.approver, change=change)
        return change

    def test_customer_fee_change_is_persistent_and_used_by_new_quotes(self):
        change = self._propose_and_approve("fees.customer_fee_kobo", "25000")
        self.assertEqual(change.status, ConfigChangeRequest.Status.APPLIED)
        self.assertEqual(current("fees.customer_fee_kobo"), 25000)
        priced = quote(2_000_000)
        self.assertEqual(priced["customer_fee_kobo"], 25000)
        self.assertEqual(priced["total_amount_kobo"], 2_025_000)
        self.assertEqual(
            PlatformConfigVersion.objects.get(key="fees.customer_fee_kobo", version=1).value,
            25000,
        )

    def test_customer_fee_modes_use_decimal_rounding_and_bounds(self):
        common = {
            "fees.customer_fee_kobo": 12_345,
            "fees.customer_fee_percent": "2.5000",
            "fees.min_fee_kobo": 0,
            "fees.max_fee_kobo": 0,
            "fees.commission_rate": "0.1000",
            "fees.category_commission_overrides": {},
            "fees.transaction_limit_kobo": 10_000_000,
        }
        fixed = quote(1_000_020, override={**common, "fees.customer_fee_mode": "FIXED"})
        percentage = quote(1_000_020, override={**common, "fees.customer_fee_mode": "PERCENTAGE"})
        combined = quote(1_000_020, override={**common, "fees.customer_fee_mode": "COMBINED"})
        capped = quote(1_000_020, override={
            **common, "fees.customer_fee_mode": "COMBINED", "fees.max_fee_kobo": 32_000,
        })
        floored = quote(1_000_020, override={
            **common, "fees.customer_fee_mode": "COMBINED", "fees.min_fee_kobo": 38_000,
        })
        self.assertEqual(fixed["customer_fee_kobo"], 12_345)
        self.assertEqual(percentage["customer_fee_kobo"], 25_001)  # ROUND_HALF_UP
        self.assertEqual(combined["customer_fee_kobo"], 37_346)
        self.assertEqual(capped["customer_fee_kobo"], 32_000)
        self.assertEqual(floored["customer_fee_kobo"], 38_000)

    def test_manager_transaction_limit_controls_new_quote_ceiling(self):
        self._propose_and_approve("fees.transaction_limit_kobo", 1_500_000)
        self.assertEqual(quote(1_500_000)["service_amount_kobo"], 1_500_000)
        with self.assertRaisesRegex(ValueError, "transaction limit"):
            quote(1_500_001)

    def test_category_override_is_keyed_by_the_real_service_category_primary_key(self):
        category = ServiceCategory.objects.create(name="Plumbing")
        self._propose_and_approve(
            "fees.category_commission_overrides", {str(category.pricing_id): "0.2000"},
        )
        category_quote = quote(1_000_000, category_slug=category.pricing_id)
        default_quote = quote(1_000_000, category_slug="Unconfigured category")
        stable_id = category.pricing_id
        self.assertNotEqual(str(stable_id), category.name)
        self.assertEqual(category_quote["commission_rate"], Decimal("0.2000"))
        self.assertEqual(
            quote(1_000_000, category_slug=stable_id)["commission_rate"],
            Decimal("0.2000"),
        )
        self.assertEqual(category_quote["platform_commission_kobo"], 200_000)
        self.assertEqual(default_quote["commission_rate"], Decimal("0.1000"))


    def test_legacy_category_name_override_remains_effective_until_manager_saves_new_key(self):
        category = ServiceCategory.objects.create(name="Electrical")
        PlatformConfigVersion.objects.create(
            key="fees.category_commission_overrides", version=1,
            value={category.pk: "0.1800"}, value_type="json",
            effective_from=timezone.now(), note="Existing name-keyed override",
        )
        invalidate_cache()
        legacy_quote = quote(1_000_000, category_slug=category.pricing_id, legacy_category_key=category.pk)
        self.assertEqual(legacy_quote["commission_rate"], Decimal("0.1800"))

    def test_outdated_manager_page_version_is_rejected_before_a_proposal_is_saved(self):
        self._propose_and_approve("fees.customer_fee_kobo", "22000")
        with self.assertRaises(ConfigConflictError):
            request_change(
                user=self.requester,
                key="fees.customer_fee_kobo",
                value="26000",
                reason="Stale page must not replace a newer value",
                expected_version=0,
            )
        self.assertEqual(
            ConfigChangeRequest.objects.filter(key="fees.customer_fee_kobo").count(), 1
        )

    def test_two_pending_proposals_cannot_both_apply_over_the_same_version(self):
        # Explicitly execute on_commit cache invalidation as a real committed
        # transaction would, while TestCase keeps the database isolated.
        with self.captureOnCommitCallbacks(execute=True):
            first = request_change(
                user=self.requester, key="fees.customer_fee_kobo", value="23000",
                reason="First proposal",
            )
            second = request_change(
                user=self.approver, key="fees.customer_fee_kobo", value="27000",
                reason="Second proposal from the same base version",
            )
            approve_change(user=self.third_manager, change=second)
            with self.assertRaises(ConfigConflictError):
                approve_change(user=self.approver, change=first)
        self.assertEqual(current("fees.customer_fee_kobo"), 27000)


    def test_financial_api_requires_step_up_and_a_different_approver(self):
        requester_client = APIClient()
        requester_client.force_authenticate(self.requester)
        change_url = "/api/v1/manager/config/fees.customer_fee_kobo/change/"
        missing_step_up = requester_client.post(
            change_url,
            {"value": 31000, "reason": "API security test", "expected_version": 0},
            format="json",
        )
        self.assertEqual(missing_step_up.status_code, 403)

        requester_grant = issue_step_up(self.requester, "config:finance")
        with self.captureOnCommitCallbacks(execute=True):
            created = requester_client.post(
                change_url,
                {"value": 31000, "reason": "API security test", "expected_version": 0},
                format="json",
                HTTP_X_STEP_UP_TOKEN=requester_grant["token"],
            )
        self.assertEqual(created.status_code, 201, created.data)
        change_id = created.data["id"]

        requester_approval_attempt = requester_client.post(
            f"/api/v1/manager/config-changes/{change_id}/approve/",
            {}, format="json",
            HTTP_X_STEP_UP_TOKEN=issue_step_up(self.requester, "config:approve")["token"],
        )
        self.assertEqual(requester_approval_attempt.status_code, 403)

        approver_client = APIClient()
        approver_client.force_authenticate(self.approver)
        with self.captureOnCommitCallbacks(execute=True):
            approved = approver_client.post(
                f"/api/v1/manager/config-changes/{change_id}/approve/",
                {}, format="json",
                HTTP_X_STEP_UP_TOKEN=issue_step_up(self.approver, "config:approve")["token"],
            )
        self.assertEqual(approved.status_code, 200, approved.data)
        self.assertEqual(current("fees.customer_fee_kobo"), 31000)

        stale_grant = issue_step_up(self.requester, "config:finance")
        stale = requester_client.post(
            change_url,
            {"value": 33000, "reason": "Stale dashboard version", "expected_version": 0},
            format="json",
            HTTP_X_STEP_UP_TOKEN=stale_grant["token"],
        )
        self.assertEqual(stale.status_code, 409)

    def test_invalid_precision_and_fee_boundaries_are_rejected(self):
        with self.assertRaises(ConfigError):
            normalise("fees.customer_fee_kobo", "25.005")
        with self.assertRaises(ConfigError):
            normalise("fees.commission_rate", "0.5001")
        with self.assertRaises(ConfigError):
            normalise("fees.customer_fee_percent", "NaN")

        PlatformConfigVersion.objects.create(
            key="fees.max_fee_kobo", version=1, value=2_000,
            value_type="int", effective_from=timezone.now(),
            note="Boundary validation fixture",
        )
        invalidate_cache()
        with self.assertRaises(ConfigError):
            normalise("fees.min_fee_kobo", "3000")

    def test_integer_money_configuration_rejects_fractional_kobo(self):
        with self.assertRaises(ConfigError):
            normalise("fees.customer_fee_kobo", 12500.5)

    def test_fee_bound_validation_reads_latest_database_values_not_stale_cache(self):
        now = timezone.now()
        PlatformConfigVersion.objects.create(
            key="fees.max_fee_kobo", version=1, value=2_000,
            value_type="int", effective_from=now, note="Initial cap",
        )
        invalidate_cache()
        self.assertEqual(current("fees.max_fee_kobo"), 2_000)
        PlatformConfigVersion.objects.create(
            key="fees.max_fee_kobo", version=2, value=1_000,
            value_type="int", effective_from=now + timedelta(microseconds=1),
            note="Newer cap from another manager worker",
        )
        # The local cache still contains 2,000, but validation must use the DB's
        # latest value (1,000) and reject a 1,500 minimum.
        with self.assertRaises(ConfigError):
            normalise("fees.min_fee_kobo", 1_500)

