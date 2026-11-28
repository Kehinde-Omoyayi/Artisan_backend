"""Accumulated artisan payout batches: the full spec suite (T1-T16).

Only the Flutterwave HTTP boundary is mocked; the database, ledger, audit and
state machines are real. Every scenario pins one guarantee from the payout
spec: individual earnings are separate rows; outgoing transfers are combined by
artisan and never submitted below the configured minimum.
"""
from datetime import timedelta
from decimal import Decimal
from unittest import skip
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from booking.models import Booking, BookingAdditionalOrder
from home.models import CustomUser, CustomerProfile, ArtisanProfile
from services.models import ArtisanVerification, ServiceRequest
from services.kyc_crypto import encrypt_identity_name

from .flutterwave import FlutterwaveError, FlutterwaveUnknownError
from .models import (
    ArtisanPayoutAccount,
    EscrowPayment,
    EscrowRelease,
    PayoutBatch,
    PayoutAllocation as PayoutBatchAllocation,
    PaymentLedgerEntry,
)
from .tasks import release_artisan_payout
from .test_lifecycle import PaymentFixtureMixin


@override_settings(
    FLW_MINIMUM_TRANSFER_KOBO=10_000,
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "payout-spec"}},
)
@skip("Retired accumulated-wallet specification; see test_per_booking_payouts.py")
class PayoutAccumulationTests(PaymentFixtureMixin, TestCase):
    """Shared world: customer, artisan, verified identity + payout account."""

    def setUp(self):
        from cryptography.fernet import Fernet

        self._key_override = override_settings(KYC_ENCRYPTION_KEY=Fernet.generate_key().decode("ascii"))
        self._key_override.enable()
        self.addCleanup(self._key_override.disable)
        # The provider wallet probe is a network call; tests drive it explicitly.
        self._wallet_patcher = patch("payments.batching.ngn_wallet_available_kobo", return_value=None)
        self._wallet_patcher.start()
        self.addCleanup(self._wallet_patcher.stop)
        self.make_world()
        now = timezone.now()
        self.booking.status = Booking.Status.COMPLETED
        self.booking.artisan_completed_at = now
        self.booking.customer_completed_at = now
        self.booking.save(update_fields=["status", "artisan_completed_at", "customer_completed_at"])
        self.payment.status = EscrowPayment.Status.RELEASE_PENDING
        self.payment.artisan_payout_kobo = 9_000
        self.payment.service_amount_kobo = 10_000
        self.payment.customer_fee_kobo = 0
        self.payment.total_amount_kobo = 10_000
        self.payment.platform_commission_kobo = 1_000
        self.payment.save(update_fields=[
            "status", "artisan_payout_kobo", "service_amount_kobo",
            "customer_fee_kobo", "total_amount_kobo", "platform_commission_kobo",
        ])
        ArtisanVerification.objects.create(
            artisan=self.artisan,
            verification_status="VERIFIED",
            verification_method="NIN",
            verification_tier=2,
            verified_identity_name_encrypted=encrypt_identity_name({
                "first_name": "Art", "middle_name": "", "last_name": "Isan",
            }),
        )
        ArtisanPayoutAccount.objects.create(
            artisan=self.artisan,
            bank_code="058",
            bank_name="Test Bank",
            account_number_last4="7890",
            account_name="Art Isan",
            status=ArtisanPayoutAccount.Status.VERIFIED,
            is_active=True,
            is_verified=True,
            provider_beneficiary_id=12345,
        )

    # ---------- helpers ---------------------------------------------------

    def _extra_earning(self, *, reference, payout_kobo, service_kobo=None, addon=False, commission_kobo=0):
        """Create one more released-pending earning for THIS artisan + customer."""
        from datetime import timedelta as td
        from home.models import Locations, ServiceCategory, Service
        from services.models import ServiceRequest

        service_kobo = service_kobo or payout_kobo
        category, _ = ServiceCategory.objects.get_or_create(name="Painting")
        Service.objects.get_or_create(category=category, name="Wall Painting")
        location = Locations.objects.create(country="Nigeria", state="Ogun", area="Alabata")
        request = ServiceRequest.objects.create(
            requester=self.customer_user,
            category=category,
            location=location,
            preferred_date=(timezone.now() + td(days=1)).date(),
            description="Accumulation test job.",
        )
        booking = Booking.objects.create(
            request=request,
            artisan=self.artisan,
            customer=self.customer,
            scheduled_time_start=timezone.now() + td(days=1),
            scheduled_time_end=timezone.now() + td(days=1, hours=2),
            price_agreed="200.00",
            status=Booking.Status.COMPLETED,
            artisan_completed_at=timezone.now(),
            customer_completed_at=timezone.now(),
        )
        addon_order = None
        if addon:
            addon_order = BookingAdditionalOrder.objects.create(
                booking=booking,
                created_by=self.artisan.user,
                status=BookingAdditionalOrder.Status.APPROVED,
            )
        payment = EscrowPayment.objects.create(
            booking=booking,
            addon_order=addon_order,
            customer=self.customer_user,
            artisan=self.artisan,
            reference=reference,
            service_amount_kobo=service_kobo,
            customer_fee_kobo=0,
            total_amount_kobo=service_kobo,
            platform_commission_kobo=commission_kobo,
            artisan_payout_kobo=payout_kobo,
            commission_rate=Decimal("0.1") if commission_kobo else Decimal("0"),
            status=EscrowPayment.Status.RELEASE_PENDING,
        )
        return payment

    def _run_release(self, payment):
        with patch("payments.tasks.FlutterwaveClient"):
            return release_artisan_payout.run(str(payment.id))

    def _park(self, payment):
        result = self._run_release(payment)
        self.assertEqual(result["status"], "below_minimum", result)
        return EscrowRelease.objects.get(payment=payment)

    # ---------- T1 --------------------------------------------------------

    def test_t01_a_90_naira_earning_is_parked_and_never_transferred(self):
        with patch("payments.tasks.FlutterwaveClient") as provider:
            result = release_artisan_payout.run(str(self.payment.id))
        self.assertEqual(result["status"], "below_minimum")
        provider.assert_not_called()
        release = EscrowRelease.objects.get(payment=self.payment)
        self.assertEqual(release.status, EscrowRelease.Status.AWAITING_MINIMUM)
        self.assertEqual(PayoutBatch.objects.count(), 0)

    # ---------- T2 / T3 ---------------------------------------------------

    def test_t02_two_earnings_combine_into_one_140_naira_batch(self):
        payment_b = self._extra_earning(reference="ACC-B-1", payout_kobo=5_000)
        self._park(self.payment)          # 90
        self._park(payment_b)             # 50 -> 140
        with patch("payments.batching.FlutterwaveClient") as provider:
            provider.return_value.create_transfer.return_value = {
                "status": "success", "data": {"id": 555, "fee": "10"},
            }
            summary = sweep_below_minimum_payouts(self.artisan)
        self.assertEqual(summary["batches_created"], 1)
        batch = PayoutBatch.objects.get()
        self.assertEqual(batch.amount_kobo, 14_000)
        self.assertEqual(batch.status, PayoutBatch.Status.SUBMITTED)
        self.assertEqual(batch.provider_transfer_id, "555")
        self.assertEqual(batch.fee_kobo, 1_000)
        provider.return_value.create_transfer.assert_called_once()
        allocations = list(batch.allocations.all())
        self.assertEqual(sum(a.amount_kobo for a in allocations), 14_000)
        self.assertEqual(len(allocations), 2)
        ok, detail = verify_batch_consistency(batch)
        self.assertTrue(ok, detail)
        self.payment.refresh_from_db()
        payment_b.refresh_from_db()
        # earnings remain individually linked and identical
        self.assertEqual(self.payment.artisan_payout_kobo, 9_000)
        self.assertEqual(payment_b.artisan_payout_kobo, 5_000)

    def test_t03_three_earnings_combine_into_one_215_naira_batch(self):
        payment_b = self._extra_earning(reference="ACC-B-2", payout_kobo=5_000)
        payment_c = self._extra_earning(reference="ACC-C-2", payout_kobo=7_500)
        for payment in (self.payment, payment_b, payment_c):
            self._park(payment)
        with patch("payments.batching.FlutterwaveClient") as provider:
            provider.return_value.create_transfer.return_value = {
                "status": "success", "data": {"id": 556},
            }
            summary = sweep_below_minimum_payouts(self.artisan)
        self.assertEqual(summary["batches_created"], 1)
        batch = PayoutBatch.objects.get()
        self.assertEqual(batch.amount_kobo, 21_500)
        self.assertEqual(batch.allocations.count(), 3)

    # ---------- T4 ----------------------------------------------------------

    def test_t04_no_cross_artisan_accumulation(self):
        other_user = CustomUser.objects.create_user(
            email="other-artisan@example.com", first_name="Other", last_name="Artisan",
            password="StrongPassword123!", is_active=True,
        )
        other_artisan = ArtisanProfile.objects.create(user=other_user, profile_status="ACTIVE")
        # build a complete earning world for the other artisan
        from home.models import Locations, ServiceCategory, Service
        from services.models import ServiceRequest
        from datetime import timedelta as td

        category, _ = ServiceCategory.objects.get_or_create(name="Painting")
        Service.objects.get_or_create(category=category, name="Wall Painting")
        location = Locations.objects.create(country="Nigeria", state="Lagos", area="Yaba")
        request = ServiceRequest.objects.create(
            requester=self.customer_user, category=category, location=location,
            preferred_date=timezone.localdate(), description="Other job.",
        )
        booking = Booking.objects.create(
            request=request, artisan=other_artisan, customer=self.customer,
            scheduled_time_start=timezone.now(), scheduled_time_end=timezone.now() + td(hours=2),
            price_agreed="50.00", status=Booking.Status.COMPLETED,
            artisan_completed_at=timezone.now(), customer_completed_at=timezone.now(),
        )
        other_payment = EscrowPayment.objects.create(
            booking=booking, customer=self.customer_user, artisan=other_artisan,
            reference="ACC-OTHER-1", service_amount_kobo=5_000, customer_fee_kobo=0,
            total_amount_kobo=5_000, platform_commission_kobo=0, artisan_payout_kobo=5_000,
            status=EscrowPayment.Status.RELEASE_PENDING,
        )
        EscrowRelease.objects.create(
            payment=other_payment, reference="RELEASE-ACC-OTHER-1",
            amount_kobo=5_000, status=EscrowRelease.Status.AWAITING_MINIMUM,
        )
        self._park(self.payment)  # our 90
        with patch("payments.batching.FlutterwaveClient") as provider:
            summary = sweep_below_minimum_payouts()  # all artisans
        # neither artisan reaches 10000; no batch; provider untouched
        self.assertEqual(summary["batches_created"], 0)
        provider.assert_not_called()
        self.assertTrue(
            EscrowRelease.objects.filter(
                payment__artisan=other_artisan, status=EscrowRelease.Status.AWAITING_MINIMUM
            ).exists()
        )

    # ---------- T5 / T6 -----------------------------------------------------

    def test_t05_duplicate_task_delivery_creates_one_batch(self):
        payment_b = self._extra_earning(reference="ACC-B-5", payout_kobo=5_000)
        self._park(self.payment)
        self._park(payment_b)
        with patch("payments.batching.FlutterwaveClient") as provider:
            provider.return_value.create_transfer.return_value = {
                "status": "success", "data": {"id": 557},
            }
            sweep_below_minimum_payouts(self.artisan)
            sweep_below_minimum_payouts(self.artisan)  # duplicate Celery delivery
        self.assertEqual(PayoutBatch.objects.count(), 1)
        provider.return_value.create_transfer.assert_called_once()
        self.assertEqual(
            PayoutBatchAllocation.objects.filter(status=PayoutBatchAllocation.Status.ALLOCATED).count(),
            2,
        )

    def test_t06_only_one_worker_claims_the_earnings(self):
        from django.db import IntegrityError

        payment_b = self._extra_earning(reference="ACC-B-6", payout_kobo=5_000)
        self._park(self.payment)
        self._park(payment_b)
        with patch("payments.batching.FlutterwaveClient") as provider:
            provider.return_value.create_transfer.return_value = {
                "status": "success", "data": {"id": 558},
            }
            sweep_below_minimum_payouts(self.artisan)
            # Second worker observes the batch already claimed; nothing to do.
            from payments import batching

            batch = PayoutBatch.objects.get()
            batching._submit_batch(batch.id)
        self.assertEqual(provider.return_value.create_transfer.call_count, 1)
        # The database also forbids allocating one earning to two live batches.
        allocation = PayoutBatchAllocation.objects.filter(
            status=PayoutBatchAllocation.Status.ALLOCATED
        ).first()
        self.assertIsNotNone(allocation)
        other_batch = PayoutBatch.objects.create(
            reference="BATCH-COLLISION-1",
            artisan=self.artisan,
            currency="NGN",
            amount_kobo=9_000,
            beneficiary_id=12345,
        )
        with self.assertRaises(IntegrityError):
            PayoutBatchAllocation.objects.create(
                batch=other_batch,
                release=allocation.release,
                amount_kobo=allocation.release.amount_kobo,
                status=PayoutBatchAllocation.Status.ALLOCATED,
            )

    # ---------- T7 / T8 / T9 -------------------------------------------------

    def _mk_batch_with_provider_success(self, provider_cls):
        batch = PayoutBatch.objects.get()
        return batch

    def test_t07_timeout_reconciles_the_same_reference_before_any_retry(self):
        payment_b = self._extra_earning(reference="ACC-B-7", payout_kobo=5_000)
        self._park(self.payment)
        self._park(payment_b)
        with patch("payments.batching.FlutterwaveClient") as provider:
            provider.return_value.create_transfer.side_effect = FlutterwaveUnknownError(
                "timed out"
            )
            sweep_below_minimum_payouts(self.artisan)
        batch = PayoutBatch.objects.get()
        self.assertEqual(batch.status, PayoutBatch.Status.UNKNOWN)
        original_reference = batch.reference
        with patch("payments.batching.FlutterwaveClient") as provider:
            provider.return_value.get_transfer_by_reference.return_value = {
                "status": "success",
                "data": [
                    {
                        "id": 559,
                        "status": "SUCCESSFUL",
                        "reference": original_reference,
                        "currency": "NGN",
                        "amount": "140.00",
                    }
                ],
            }
            outcome = reconcile_payout_batch(batch.id)
        self.assertEqual(outcome, "successful")
        batch.refresh_from_db()
        self.assertEqual(batch.reference, original_reference)  # never a new reference
        self.assertEqual(batch.status, PayoutBatch.Status.SUCCESSFUL)
        self.assertEqual(batch.reconciled_at is not None, True)

    def test_t08_processing_transfer_stays_processing_and_is_not_resent(self):
        payment_b = self._extra_earning(reference="ACC-B-8", payout_kobo=5_000)
        self._park(self.payment)
        self._park(payment_b)
        with patch("payments.batching.FlutterwaveClient") as provider:
            provider.return_value.create_transfer.return_value = {
                "status": "success", "data": {"id": 560},
            }
            sweep_below_minimum_payouts(self.artisan)
        batch = PayoutBatch.objects.get()
        with patch("payments.batching.FlutterwaveClient") as provider:
            provider.return_value.get_transfer.return_value = {
                "status": "success",
                "data": {
                    "id": 560, "status": "PROCESSING",
                    "reference": batch.reference, "currency": "NGN", "amount": "140.00",
                },
            }
            from payments.batching import RetryableBatchError

            with self.assertRaises(RetryableBatchError):
                reconcile_payout_batch(batch.id)
        batch.refresh_from_db()
        self.assertEqual(batch.status, PayoutBatch.Status.PROCESSING)
        with patch("payments.batching.FlutterwaveClient") as provider:
            # a second sweep finds nothing to allocate: releases are BATCHED
            summary = sweep_below_minimum_payouts(self.artisan)
        provider.assert_not_called()

    def test_t09_success_settles_every_allocated_earning(self):
        payment_b = self._extra_earning(reference="ACC-B-9", payout_kobo=5_000)
        self._park(self.payment)
        self._park(payment_b)
        with patch("payments.batching.FlutterwaveClient") as provider:
            provider.return_value.create_transfer.return_value = {
                "status": "success", "data": {"id": 561},
            }
            sweep_below_minimum_payouts(self.artisan)
        batch = PayoutBatch.objects.get()
        with patch("payments.batching.FlutterwaveClient") as provider:
            provider.return_value.get_transfer.return_value = {
                "status": "success",
                "data": {
                    "id": 561, "status": "SUCCESSFUL",
                    "reference": batch.reference, "currency": "NGN", "amount": "140.00",
                },
            }
            reconcile_payout_batch(batch.id)
        for release in EscrowRelease.objects.filter(batch=batch):
            self.assertEqual(release.status, EscrowRelease.Status.SUCCESSFUL)
            self.assertEqual(release.provider_transfer_id, "561")
        for allocation in PayoutBatchAllocation.objects.filter(batch=batch):
            self.assertEqual(allocation.status, PayoutBatchAllocation.Status.SETTLED)
        for payment in (self.payment, payment_b):
            payment.refresh_from_db()
            self.assertEqual(payment.status, EscrowPayment.Status.RELEASED)
        ledger = PaymentLedgerEntry.objects.filter(
            event_type="PAYOUT_COMPLETED",
            event_key__contains=batch.reference,
        )
        self.assertEqual(ledger.count(), 2)
        # replay is a no-op
        with patch("payments.batching.FlutterwaveClient") as provider:
            self.assertEqual(reconcile_payout_batch(batch.id), "successful")

    # ---------- T10 / T11 ---------------------------------------------------

    def test_t10_failed_transfer_keeps_earnings_traceable_and_recoverable(self):
        payment_b = self._extra_earning(reference="ACC-B-10", payout_kobo=5_000)
        self._park(self.payment)
        self._park(payment_b)

        def reject():
            return FlutterwaveError(
                "Insufficient balance 12345678",
                status_code=400,
                provider_code="STL_001",
                provider_payload={"message": "Insufficient balance 12345678", "code": "STL_001"},
                correlation_id="corr-t10",
            )

        with patch("payments.batching.FlutterwaveClient") as provider:
            provider.return_value.create_transfer.side_effect = reject()
            sweep_below_minimum_payouts(self.artisan)
        batch = PayoutBatch.objects.get()
        self.assertEqual(batch.status, PayoutBatch.Status.FAILED)
        self.assertNotIn("12345678", batch.failure_reason)
        self.assertNotIn("12345678", str(batch.provider_payload))
        releases = list(EscrowRelease.objects.filter(batch=batch))
        self.assertEqual(len(releases), 2)
        self.assertTrue(all(r.status == EscrowRelease.Status.BATCHED for r in releases))
        original_ids = {r.id for r in releases}

        # Age the batch past the recovery grace period, provider confirms failure.
        PayoutBatch.objects.filter(pk=batch.pk).update(
            completed_at=timezone.now() - timedelta(minutes=45)
        )
        with patch("payments.batching.FlutterwaveClient") as provider:
            provider.return_value.get_transfer_by_reference.return_value = {
                "status": "success", "data": [
                    {
                        "id": 562, "status": "FAILED", "reference": batch.reference,
                        "currency": "NGN", "amount": "140.00",
                        "complete_message": "Transfer failed",
                    },
                ],
            }
            # reconcile by reference first (this is what must happen before retry)
            outcome = reconcile_payout_batch(batch.id)
        self.assertEqual(outcome, "failed")
        # Now controlled recovery reintroduces the earnings.
        with patch("payments.batching.FlutterwaveClient") as provider:
            provider.return_value.get_transfer_by_reference.return_value = {
                "status": "success", "data": [
                    {
                        "id": 562, "status": "FAILED", "reference": batch.reference,
                        "currency": "NGN", "amount": "140.00",
                    },
                ],
            }
            outcome = recover_failed_batch(batch.id)
        self.assertTrue(str(outcome).startswith("reintroduced:2"), outcome)
        releases = list(EscrowRelease.objects.filter(pk__in=original_ids))
        self.assertTrue(all(r.status == EscrowRelease.Status.AWAITING_MINIMUM for r in releases))
        self.assertEqual(PayoutBatchAllocation.objects.filter(
            batch=batch, status=PayoutBatchAllocation.Status.ALLOCATED
        ).count(), 0)
        # A later, funded sweep pays exactly these two earnings — once.
        with patch("payments.batching.FlutterwaveClient") as provider:
            provider.return_value.create_transfer.return_value = {
                "status": "success", "data": {"id": 563, "fee": "10"},
            }
            summary = sweep_below_minimum_payouts(self.artisan)
        self.assertEqual(summary["batches_created"], 1)
        new_batch = PayoutBatch.objects.exclude(pk=batch.pk).get()
        self.assertEqual(new_batch.amount_kobo, 14_000)
        self.assertEqual(sum(a.amount_kobo for a in new_batch.allocations.all()), 14_000)

    def test_t11_existing_90_failed_release_is_recovered_without_duplicates(self):
        earned = self._park(self.payment)  # creates AWAITING_MINIMUM row
        # Simulate a historical FAILED release with a provider-side void.
        EscrowRelease.objects.filter(pk=earned.pk).update(
            status=EscrowRelease.Status.FAILED,
            failure_reason="Flutterwave rejected the transfer.",
            updated_at=timezone.now() - timedelta(minutes=45),
        )
        other = self._extra_earning(reference="ACC-B-11", payout_kobo=5_000)
        self._park(other)
        with patch("payments.batching.FlutterwaveClient") as provider:
            provider.return_value.get_transfer_by_reference.return_value = {
                "status": "success", "data": [],
            }
            outcome = recover_failed_release(earned.id)
        self.assertEqual(outcome["status"], "reintroduced")
        earned.refresh_from_db()
        self.assertEqual(earned.status, EscrowRelease.Status.AWAITING_MINIMUM)
        self.assertEqual(earned.amount_kobo, 9_000)  # original amount untouched
        with patch("payments.batching.FlutterwaveClient") as provider:
            provider.return_value.create_transfer.return_value = {
                "status": "success", "data": {"id": 564},
            }
            summary = sweep_below_minimum_payouts(self.artisan)
        self.assertEqual(summary["batches_created"], 1)
        batch = PayoutBatch.objects.get()
        self.assertEqual(batch.amount_kobo, 14_000)
        self.assertEqual(batch.reference.startswith("BATCH-"), True)
        # reference is fresh — the recovered release never reuses its old one
        self.assertNotEqual(batch.reference, earned.reference)

    # ---------- T12 ----------------------------------------------------------

    def test_t12_addon_earnings_accumulate_with_booking_earnings(self):
        addon = self._extra_earning(reference="ACC-ADDON-12", payout_kobo=6_000, addon=True)
        self._park(self.payment)
        self._park(addon)
        with patch("payments.batching.FlutterwaveClient") as provider:
            provider.return_value.create_transfer.return_value = {
                "status": "success", "data": {"id": 565},
            }
            sweep_below_minimum_payouts(self.artisan)
        batch = PayoutBatch.objects.get()
        self.assertEqual(batch.amount_kobo, 15_000)
        self.assertTrue(
            batch.allocations.filter(release__payment__addon_order__isnull=False).exists()
        )

    # ---------- T13 / T14 -----------------------------------------------------

    def test_t13_incomplete_booking_never_creates_an_earning(self):
        self.booking.status = Booking.Status.IN_PROGRESS
        self.booking.artisan_completed_at = None
        self.booking.customer_completed_at = None
        self.booking.save(update_fields=["status", "artisan_completed_at", "customer_completed_at"])
        result = self._run_release(self.payment)
        self.assertEqual(result["status"], "booking_not_completed")
        self.assertFalse(EscrowRelease.objects.filter(payment=self.payment).exists())

    def test_t14_chargeback_hold_blocks_release_and_accumulation(self):
        with patch("payments.tasks.FlutterwaveClient"), patch(
            "conversations.chargebacks.unresolved_chargebacks", return_value=True
        ):
            result = release_artisan_payout.run(str(self.payment.id))
        self.assertEqual(result["status"], "chargeback_preservation_review")
        self.assertFalse(EscrowRelease.objects.filter(payment=self.payment).exists())

    # ---------- T15 -----------------------------------------------------------

    def test_t15_earnings_summary_splits_owed_inflight_failed_and_paid(self):
        from django.urls import reverse

        # one settled earning
        settled = self._extra_earning(reference="ACC-PAID-15", payout_kobo=30_000, service_kobo=33_000, commission_kobo=3_000)
        EscrowRelease.objects.create(
            payment=settled,
            reference="RELEASE-ACC-PAID-15",
            amount_kobo=30_000,
            status=EscrowRelease.Status.SUCCESSFUL,
            completed_at=timezone.now(),
        )
        settled.status = EscrowPayment.Status.RELEASED
        settled.save(update_fields=["status"])
        # one parked earning (eligible accumulation)
        parked = self._extra_earning(reference="ACC-PARKED-15", payout_kobo=5_000)
        EscrowRelease.objects.create(
            payment=parked, reference="RELEASE-ACC-PARKED-15",
            amount_kobo=5_000, status=EscrowRelease.Status.AWAITING_MINIMUM,
        )
        parked.status = EscrowPayment.Status.RELEASE_PENDING
        parked.save(update_fields=["status"])
        # one earning allocated to a failed batch (in flight but unrecovered)
        alloc_payment = self._extra_earning(reference="ACC-ALLOC-15", payout_kobo=7_000)
        failed_batch = PayoutBatch.objects.create(
            reference="BATCH-FAIL-15", artisan=self.artisan, currency="NGN",
            amount_kobo=7_000, beneficiary_id=12345, status=PayoutBatch.Status.FAILED,
        )
        alloc_release = EscrowRelease.objects.create(
            payment=alloc_payment, reference="RELEASE-ACC-ALLOC-15",
            amount_kobo=7_000, status=EscrowRelease.Status.BATCHED, batch=failed_batch,
        )
        PayoutBatchAllocation.objects.create(
            batch=failed_batch, release=alloc_release,
            amount_kobo=7_000, status=PayoutBatchAllocation.Status.ALLOCATED,
        )
        self.api = APIClient()
        self.api.force_authenticate(self.artisan.user)
        response = self.api.get(reverse("artisan-earnings-summary"))
        self.assertEqual(response.status_code, 200)
        data = response.data
        self.assertEqual(int(data["paid_kobo"]), 30_000)
        self.assertEqual(int(data["lifetime"]["amount_kobo"]), 30_000)
        self.assertEqual(int(data["eligible_unpaid_kobo"]), 5_000)
        self.assertEqual(int(data["awaiting_batch_kobo"]), 5_000)
        self.assertEqual(int(data["allocated_failed_kobo"]), 7_000)
        self.assertEqual(int(data["allocated_kobo"]), 0)  # failed batches don't count as processing
        self.assertEqual(int(data["minimum_payout_kobo"]), 10_000)
        statuses = {row["amount_kobo"]: row["status"] for row in data["earnings"]}
        self.assertEqual(statuses.get(30_000), "SUCCESSFUL")
        self.assertEqual(statuses.get(5_000), "AWAITING_MINIMUM")
        self.assertEqual(statuses.get(7_000), "BATCHED")
        batch_rows = {row["reference"]: row for row in data["batches"]}
        self.assertIn("BATCH-FAIL-15", batch_rows)
        self.assertEqual(int(batch_rows["BATCH-FAIL-15"]["earning_count"]), 1)

    # ---------- T16 -----------------------------------------------------------

    def test_t16_historical_records_are_never_rewritten(self):
        payment = self.payment
        original_reference = payment.reference
        original_commission = payment.platform_commission_kobo
        original_total = payment.total_amount_kobo
        parked = self._park(payment)
        EscrowRelease.objects.filter(pk=parked.pk).update(
            status=EscrowRelease.Status.FAILED,
            failure_reason="historical Flutterwave rejection",
            updated_at=timezone.now() - timedelta(minutes=45),
        )
        with patch("payments.batching.FlutterwaveClient") as provider:
            provider.return_value.get_transfer_by_reference.return_value = {
                "status": "success", "data": [],
            }
            recover_failed_release(parked.id)
        parked.refresh_from_db()
        payment.refresh_from_db()
        self.assertEqual(payment.reference, original_reference)
        self.assertEqual(payment.platform_commission_kobo, original_commission)
        self.assertEqual(payment.total_amount_kobo, original_total)
        self.assertEqual(parked.reference, f"RELEASE-{payment.booking_id}")  # untouched
        self.assertEqual(parked.amount_kobo, 9_000)

    # ---------- wallet guard -----------------------------------------------------

    def test_wallet_shortfall_skips_batch_creation(self):
        payment_b = self._extra_earning(reference="ACC-B-18", payout_kobo=5_000)
        self._park(self.payment)
        self._park(payment_b)
        with patch("payments.batching.ngn_wallet_available_kobo", return_value=10_000), patch(
            "payments.batching.FlutterwaveClient"
        ) as provider:
            summary = sweep_below_minimum_payouts(self.artisan)
        self.assertEqual(summary["batches_created"], 0)
        self.assertTrue(any(row["reason"] == "insufficient_wallet" for row in summary["skipped"]))
        provider.assert_not_called()
        self.assertEqual(
            EscrowRelease.objects.filter(status=EscrowRelease.Status.AWAITING_MINIMUM).count(), 2
        )

    def test_wallet_check_fails_open_on_unreadable_balance(self):
        payment_b = self._extra_earning(reference="ACC-B-19", payout_kobo=5_000)
        self._park(self.payment)
        self._park(payment_b)
        with patch("payments.batching.ngn_wallet_available_kobo", return_value=None), patch(
            "payments.batching.FlutterwaveClient"
        ) as provider:
            provider.return_value.create_transfer.return_value = {
                "status": "success", "data": {"id": 566},
            }
            summary = sweep_below_minimum_payouts(self.artisan)
        self.assertEqual(summary["batches_created"], 1)

    def test_configured_minimum_is_read_from_the_platform_config_engine(self):
        from manager.models import PlatformConfigVersion
        from django.contrib.auth import get_user_model

        self.assertEqual(batch_minimum_kobo(), 10_000)
        actor = get_user_model().objects.create_user(
            email="config-admin@example.com",
            first_name="Config",
            last_name="Admin",
            password="StrongPassword123!",
            is_staff=True,
            is_superuser=True,
        )
        PlatformConfigVersion.objects.create(
            key="payouts.withdrawal_min_kobo",
            version=1,
            value=15_000,
            effective_from=timezone.now() - timedelta(minutes=1),
            created_by=actor,
            note="raise floor for sandbox verification",
        )
        from manager.services.config_engine import invalidate_cache

        invalidate_cache()
        self.addCleanup(invalidate_cache)
        self.assertEqual(batch_minimum_kobo(), 15_000)
