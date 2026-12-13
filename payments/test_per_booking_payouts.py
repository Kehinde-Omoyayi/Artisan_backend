"""Focused tests for independent booking entitlements and review-gated release."""
from unittest.mock import patch

from django.test import TestCase, override_settings
from reviews.models import Review

from .models import EscrowPayment, PayoutAllocation, PayoutBatch
from .payout_eligibility import minimum_kobo
from .payouts import B, accumulate
from .tasks import scan_artisan_payouts, submit_payout_batch
from .services import mark_payment_release_pending
from .test_accumulated_payouts import World


@override_settings(ARTISAN_PAYOUTS_ENABLED=True)
class PerBookingSettlementTests(World, TestCase):
    def setUp(self):
        self.make_world()

    def reviewed_release(self, amount_kobo):
        payment = self.make_payment(amount_kobo)
        Review.objects.create(
            booking=payment.booking, customer=self.customer_user,
            artisan=payment.artisan, rating=5, comment="Verified test review.",
        )
        release = mark_payment_release_pending(payment.pk)
        return payment, release


    def test_settlement_keeps_the_payment_payout_snapshot_after_manager_pricing_changes(self):
        from manager.models import PlatformConfigVersion
        from manager.services.config_engine import invalidate_cache

        payment, release = self.reviewed_release(250_000)
        saved_payout = payment.artisan_payout_kobo
        changed_at = __import__("django.utils.timezone", fromlist=["now"]).now()
        PlatformConfigVersion.objects.create(
            key="fees.commission_rate", version=1, value="0.3000",
            value_type="decimal", effective_from=changed_at,
            note="A later approved manager pricing change",
        )
        PlatformConfigVersion.objects.create(
            key="fees.customer_fee_kobo", version=1, value=50_000,
            value_type="int", effective_from=changed_at,
            note="A later approved manager fee change",
        )
        invalidate_cache()

        payment.refresh_from_db()
        release.refresh_from_db()
        self.assertEqual(payment.artisan_payout_kobo, saved_payout)
        self.assertEqual(release.amount_kobo, saved_payout)
        self.assertEqual(release.payment_id, payment.id)

        # The artisan earnings read model is sourced from the committed payment
        # and release snapshots, never recalculated from the new manager rate.
        from payments.earnings import summary as earnings_summary
        earnings = earnings_summary(self.artisan)
        self.assertEqual(earnings["bookings"][0]["artisan_net_kobo"], saved_payout)
        self.assertEqual(earnings["balances"]["lifetime_earned_kobo"], saved_payout)

    def test_fixed_minimum_is_one_hundred_naira_per_booking(self):
        self.assertEqual(minimum_kobo(), 10_000)
        payment, release = self.reviewed_release(9_999)
        batch, state = accumulate(self.artisan.pk, str(release.pk))
        self.assertIsNone(batch)
        self.assertEqual(state, "BELOW_PER_BOOKING_MINIMUM")
        self.assertFalse(PayoutAllocation.objects.filter(release=release).exists())
        payment.refresh_from_db()
        self.assertEqual(payment.status, EscrowPayment.Status.RELEASE_PENDING)

    def test_two_bookings_are_never_combined_into_one_provider_transfer(self):
        _first_payment, first = self.reviewed_release(11_200)
        _second_payment, second = self.reviewed_release(5_000)
        batch, state = accumulate(self.artisan.pk, str(first.pk))
        self.assertEqual(state, B.READY)
        self.assertEqual(batch.amount_kobo, 11_200)
        self.assertEqual(list(batch.allocations.values_list("release_id", flat=True)), [first.pk])
        self.assertFalse(PayoutAllocation.objects.filter(release=second).exists())
        self.assertEqual(PayoutBatch.objects.filter(artisan=self.artisan).count(), 1)
        blocked, reason = accumulate(self.artisan.pk, str(second.pk))
        self.assertIsNone(blocked)
        self.assertEqual(reason, "ANOTHER_BOOKING_TRANSFER_IN_FLIGHT")
        self.assertFalse(PayoutAllocation.objects.filter(release=second).exists())

    def test_two_individual_release_jobs_are_discovered_even_for_one_artisan(self):
        self.reviewed_release(11_200)
        self.reviewed_release(12_000)
        with patch("payments.tasks.accumulate_artisan_payout.delay") as enqueue:
            result = scan_artisan_payouts.run(limit=25)
        self.assertEqual(result["individual_releases"], 2)
        self.assertEqual(enqueue.call_count, 2)
        self.assertNotEqual(enqueue.call_args_list[0].args[1], enqueue.call_args_list[1].args[1])

    def test_legacy_multi_booking_batch_is_blocked_before_any_provider_call(self):
        _first_payment, first = self.reviewed_release(11_200)
        _second_payment, second = self.reviewed_release(12_000)
        batch, state = accumulate(self.artisan.pk, str(first.pk))
        self.assertEqual(state, B.READY)
        PayoutAllocation.objects.create(batch=batch, release=second, amount_kobo=12_000)
        batch.amount_kobo = 23_200
        batch.save(update_fields=["amount_kobo"])
        with patch("payments.payouts.FlutterwaveClient") as provider:
            from .payouts import submit
            result = submit(str(batch.pk))
        self.assertEqual(result, "RECONCILIATION_REQUIRED")
        provider.assert_not_called()
        batch.refresh_from_db()
        self.assertEqual(batch.status, B.RECONCILIATION_REQUIRED)
        self.assertTrue(PayoutAllocation.objects.filter(batch=batch).exists())

    @override_settings(ARTISAN_PAYOUT_MINIMUM_KOBO=15_000)
    def test_provider_rail_floor_does_not_combine_or_lower_the_business_floor(self):
        _payment, release = self.reviewed_release(11_200)
        batch, state = accumulate(self.artisan.pk, str(release.pk))
        self.assertEqual(state, B.READY)
        self.assertEqual(batch.amount_kobo, 11_200)
        with patch("payments.payouts.FlutterwaveClient") as provider:
            result = submit_payout_batch.run(str(batch.pk))
        self.assertEqual(result["status"], "PREFLIGHT_BLOCKED")
        provider.assert_not_called()
        self.assertEqual(minimum_kobo(), 10_000)
