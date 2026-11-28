import json
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

from django.db import IntegrityError, close_old_connections, connection, transaction
from django.test import TestCase, TransactionTestCase, override_settings, skipUnlessDBFeature
from unittest import skip
from django.urls import reverse
from django.utils import timezone
from requests import Response
from rest_framework.test import APIClient

from booking.models import Booking, BookingAdditionalOrder
from conversations.models import MediaPreservationHold
from core.models import AuditLog
from home.models import ArtisanProfile, CustomerProfile, CustomUser, Locations, ServiceCategory
from services.kyc_crypto import encrypt_identity_name
from services.models import ArtisanVerification, ServiceRequest

from .flutterwave import FlutterwaveUnknownError
from .ledger import assert_payment_ledger_consistent, record_financial_event
from .models import ArtisanPayoutAccount, EscrowPayment, EscrowRelease, PaymentLedgerEntry, PaymentLedgerLine, PaymentWebhookEvent, PayoutAllocation, PayoutBatch
from .payout_eligibility import account_digest
from .payout_recovery import inspect_legacy, recover_batch
from .payouts import B, accumulate, assert_batch_consistent, reconcile, submit
from .services import mark_payment_release_pending
from .tasks import accumulate_artisan_payout, scan_artisan_payouts, submit_payout_batch

NUMBER = "0123456789"  # Synthetic account used only by mocked transport.
TRANSFER_ID = 81000001


class World:
    def make_world(self):
        self.category = ServiceCategory.objects.create(name="Electrical")
        self.location = Locations.objects.create(country="Nigeria", state="Lagos", area="Yaba")
        self.customer_user = CustomUser.objects.create_user(email="customer@example.test", first_name="Ada", last_name="Okoro", is_active=True)
        self.customer = CustomerProfile.objects.create(user=self.customer_user)
        self.artisan = self.make_artisan(91)

    def make_artisan(self, bene):
        user = CustomUser.objects.create_user(email=f"artisan{bene}@example.test", first_name="Jane", last_name="Okoro", is_active=True)
        artisan = ArtisanProfile.objects.create(user=user, profile_status="ACTIVE")
        ArtisanVerification.objects.create(artisan=artisan, verification_status="VERIFIED", verification_method="NIN",
                                            verified_identity_name_encrypted=encrypt_identity_name({"first_name": "Jane", "last_name": "Okoro"}))
        ArtisanPayoutAccount.objects.create(artisan=artisan, account_name="Jane Okoro", bank_code="044", account_number_last4=NUMBER[-4:],
                                             provider_beneficiary_id=bene, status="VERIFIED", is_active=True, is_verified=True,
                                             account_identity_digest=account_digest("044", NUMBER))
        return artisan

    def make_payment(self, amount, *, artisan=None, booking=None, addon=False, complete=True, verified=True):
        artisan = artisan or self.artisan
        now = timezone.now()
        if booking is None:
            request = ServiceRequest.objects.create(requester=self.customer_user, category=self.category, location=self.location,
                                                    preferred_date=timezone.localdate(), description="Repair an electrical fitting.")
            booking = Booking.objects.create(request=request, artisan=artisan, customer=self.customer, scheduled_time_start=now,
                                             scheduled_time_end=now + timedelta(hours=1), price_agreed=Decimal(amount) / 100,
                                             status=Booking.Status.COMPLETED if complete else Booking.Status.IN_PROGRESS,
                                             artisan_completed_at=now if complete else None, customer_completed_at=now if complete else None)
        order = BookingAdditionalOrder.objects.create(booking=booking, status=BookingAdditionalOrder.Status.APPROVED,
                                                       created_by=artisan.user) if addon else None
        payment = EscrowPayment.objects.create(
            booking=booking, addon_order=order, artisan=artisan, customer=self.customer_user, reference=f"PAY-{uuid.uuid4().hex}",
            status=EscrowPayment.Status.HELD, service_amount_kobo=amount, customer_fee_kobo=15_000,
            total_amount_kobo=amount + 15_000, platform_commission_kobo=0, artisan_payout_kobo=amount,
            provider_transaction_id=str(200000 + EscrowPayment.objects.count()), provider_status="successful" if verified else "pending",
            verified_at=now if verified else None, held_at=now if verified else None,
        )
        if verified:
            record_financial_event(payment=payment, event_key=f"payment:{payment.pk}:held", event_type="ESCROW_HELD", amount_kobo=payment.total_amount_kobo)
        return payment

    def earning(self, amount, **kwargs):
        return mark_payment_release_pending(self.make_payment(amount, **kwargs).pk)

    def pair(self):
        a, b = self.earning(9000), self.earning(5000)
        batch, status = accumulate(self.artisan.pk)
        self.assertEqual(status, B.READY)
        return a, b, batch

    def mock_provider(self, batch=None, *, state="NEW", available="10000.00", ident=TRANSFER_ID):
        client = MagicMock()
        client.get_beneficiary.return_value = {"data": {"id": 91, "bank_code": "044", "account_number": NUMBER, "full_name": "Jane Okoro", "currency": "NGN"}}
        client.get_ngn_payout_balance.return_value = {"data": {"currency": "NGN", "available_balance": available}}
        client.get_transfer_fee.return_value = {"data": [{"currency": "NGN", "fee_type": "value", "fee": 10.7575}]}
        client.get_transfer_retries.return_value = {"data": []}
        client.get_transfer_by_reference.return_value = {"data": []}
        if batch:
            client.create_transfer.return_value = self.transfer(batch, state=state, ident=ident)
            client.get_transfer.return_value = self.transfer(batch, state=state, ident=ident)
        return client

    def transfer(self, batch, *, state="NEW", ident=TRANSFER_ID, **overrides):
        data = {"id": ident, "status": state, "reference": batch.reference, "amount": str(Decimal(batch.amount_kobo) / 100),
                "currency": "NGN", "bank_code": "044", "account_number": NUMBER, "full_name": "Jane Okoro", "fee": 10.75}
        data.update(overrides)
        return {"status": "success", "data": data}

    def operator(self):
        return CustomUser.objects.create_user(email="finance@example.test", first_name="Finance", last_name="Operator", is_staff=True, is_superuser=True, is_active=True)

    def balances(self):
        api = APIClient()
        api.force_authenticate(self.artisan.user)
        response = api.get(reverse("artisan-earnings-summary"))
        self.assertEqual(response.status_code, 200, response.data)
        return response.data


@skip("Retired accumulated-wallet semantics; see test_per_booking_payouts.py")
@override_settings(ARTISAN_PAYOUTS_ENABLED=True)
class AccumulatedPayoutTests(World, TestCase):
    def setUp(self):
        self.make_world()

    def test_90_naira_earning_is_eligible_and_unpaid(self):
        earning = self.earning(9000)
        with patch("payments.payouts.FlutterwaveClient") as provider:
            result = accumulate_artisan_payout.run(str(self.artisan.pk))
        self.assertEqual(result["status"], "ACCUMULATING")
        provider.assert_not_called()
        self.assertFalse(PayoutBatch.objects.exists())
        self.assertTrue(PaymentLedgerEntry.objects.filter(payment=earning.payment, event_type="EARNING_ELIGIBLE").exists())
        summary = self.balances()
        self.assertEqual(summary["balances"]["eligible_unpaid_kobo"], 9000)
        self.assertEqual(summary["earnings"][0]["status"], "ACCUMULATING")
        self.assertEqual(summary["payouts"], [])

    def test_90_and_50_one_post_confirmed_settlement_and_no_replay(self):
        a, b, batch = self.pair()
        self.assertEqual(batch.amount_kobo, 14000)
        self.assertEqual(list(batch.allocations.order_by("-amount_kobo").values_list("release_id", "amount_kobo")), [(a.pk, 9000), (b.pk, 5000)])
        original = [(r.payment.reference, r.payment.provider_transaction_id, r.reference, r.amount_kobo, r.requested_at) for r in (a, b)]
        client = self.mock_provider(batch, state="SUCCESSFUL")
        with patch("payments.payouts.FlutterwaveClient", return_value=client):
            self.assertEqual(submit_payout_batch.run(str(batch.pk))["status"], B.SUBMITTED)
            self.assertEqual(submit_payout_batch.run(str(batch.pk))["status"], "NOT_CLAIMED")
            self.assertEqual(accumulate(self.artisan.pk)[0].pk, batch.pk)
            self.assertFalse(EscrowRelease.objects.filter(status=EscrowRelease.Status.SUCCESSFUL).exists())
            self.assertEqual(reconcile(batch.pk, force=True), B.SUCCESSFUL)
            self.assertEqual(reconcile(batch.pk, force=True), B.SUCCESSFUL)
            self.assertEqual(accumulate(self.artisan.pk)[1], "NO_ELIGIBLE_EARNINGS")
        client.create_transfer.assert_called_once()
        self.assertEqual(client.create_transfer.call_args.kwargs["amount_ngn"], Decimal("140"))
        self.assertEqual(client.create_transfer.call_args.kwargs["reference"], batch.reference)
        client.get_transfer.assert_called_once_with(str(TRANSFER_ID))
        batch.refresh_from_db()
        self.assertEqual(batch.provider_transfer_id, str(TRANSFER_ID))
        self.assertEqual(batch.provider_response["submission"]["data"]["id"], TRANSFER_ID)
        self.assertNotIn(NUMBER, json.dumps(batch.provider_response))
        self.assertEqual(batch.provider_fee_ngn, Decimal("10.75"))
        self.assertEqual(batch.quoted_fee_kobo, 1076)
        self.assertEqual(PaymentLedgerLine.objects.filter(account="PLATFORM_TRANSFER_FEE_EXPENSE").get().amount_kobo, 1075)
        for row in (a, b):
            row.refresh_from_db()
            self.assertEqual(row.status, EscrowRelease.Status.SUCCESSFUL)
            self.assertEqual(row.payment.status, EscrowPayment.Status.RELEASED)
            self.assertEqual(row.payment.booking.status, Booking.Status.COMPLETED)
            self.assertTrue(assert_payment_ledger_consistent(row.payment))
        self.assertEqual([(r.payment.reference, r.payment.provider_transaction_id, r.reference, r.amount_kobo, r.requested_at) for r in (a, b)], original)
        self.assertEqual(len(assert_batch_consistent(batch)), 2)
        result = self.balances()
        self.assertEqual(result["lifetime"], {"amount_kobo": 14000, "payout_count": 1})
        self.assertEqual(result["balances"]["outstanding_kobo"], 0)
        self.assertEqual({r["batch_reference"] for r in result["earnings"]}, {batch.reference})
        self.assertEqual(len(result["payouts"]), 1)
        from .receipts import payout_batch_receipt_pdf

        receipt = payout_batch_receipt_pdf(batch.pk, recipient_email=self.artisan.user.email)
        self.assertTrue(receipt.startswith(b"%PDF"))
        self.assertIn(batch.reference.encode(), receipt)
        self.assertNotIn(NUMBER.encode(), receipt)
        with self.assertRaises(ValueError):
            payout_batch_receipt_pdf(batch.pk, recipient_email=self.customer_user.email)


    def test_three_individual_earnings_sum_to_215(self):
        for amt in (9000, 5000, 7500):
            self.earning(amt)
        batch, _ = accumulate(self.artisan.pk)
        self.assertEqual(batch.amount_kobo, 21500)
        client = self.mock_provider(batch)
        with patch("payments.payouts.FlutterwaveClient", return_value=client):
            self.assertEqual(submit(batch.pk), B.SUBMITTED)
        self.assertEqual(client.create_transfer.call_args.kwargs["amount_ngn"], Decimal("215"))
        self.assertEqual(batch.allocations.count(), 3)

    def test_amounts_from_two_artisans_never_mix(self):
        other = self.make_artisan(92)
        self.earning(9000)
        self.earning(5000, artisan=other)
        self.assertIsNone(accumulate(other.pk)[0])
        self.assertIsNone(accumulate(self.artisan.pk)[0])
        self.assertEqual(self.balances()["balances"]["eligible_unpaid_kobo"], 9000)

    @override_settings(ARTISAN_PAYOUT_MINIMUM_KOBO=15_000)
    def test_central_threshold_above_provider_floor(self):
        self.earning(9000)
        self.earning(5000)
        self.assertIsNone(accumulate(self.artisan.pk)[0])
        self.assertEqual(self.balances()["minimum_payout_kobo"], 15_000)

    def test_duplicate_delivery_allocates_once(self):
        self.earning(12_000)
        with patch("payments.tasks.submit_payout_batch.delay"):
            first = accumulate_artisan_payout.run(str(self.artisan.pk))
            second = accumulate_artisan_payout.run(str(self.artisan.pk))
        self.assertEqual(first, second)
        self.assertEqual(PayoutAllocation.objects.count(), 1)
        self.assertEqual(PayoutBatch.objects.count(), 1)

    def test_timeout_reconciles_the_same_reference_and_never_reposts(self):
        a, _b, batch = self.pair()
        client = self.mock_provider()
        client.create_transfer.side_effect = FlutterwaveUnknownError("timed out", kind="TIMEOUT")
        with patch("payments.payouts.FlutterwaveClient", return_value=client):
            self.assertEqual(submit(batch.pk), B.UNKNOWN)
            self.assertEqual(reconcile(batch.pk, force=True), B.UNKNOWN)
            self.assertEqual(submit(batch.pk), "NOT_CLAIMED")
            client.get_transfer_by_reference.assert_called_once_with(batch.reference)
            client.get_transfer_by_reference.return_value = {"data": [{"reference": batch.reference, "id": TRANSFER_ID}]}
            client.get_transfer.return_value = self.transfer(batch, state="SUCCESSFUL")
            self.assertEqual(reconcile(batch.pk, force=True), B.SUCCESSFUL)
        client.create_transfer.assert_called_once()
        a.refresh_from_db()
        self.assertEqual(a.status, EscrowRelease.Status.SUCCESSFUL)

    def test_processing_and_new_earnings_dont_change_in_flight_total(self):
        _a, _b, batch = self.pair()
        client = self.mock_provider(batch, state="PENDING")
        with patch("payments.payouts.FlutterwaveClient", return_value=client):
            self.assertEqual(submit(batch.pk), B.SUBMITTED)
            self.assertEqual(reconcile(batch.pk, force=True), B.PROCESSING)
            new = self.earning(11000)
            self.assertEqual(accumulate(self.artisan.pk)[0].pk, batch.pk)
            self.assertFalse(new.payout_allocations.exists())
            self.assertEqual(self.balances()["balances"]["processing_kobo"], 14000)
            self.assertEqual(self.balances()["balances"]["awaiting_batch_kobo"], 11000)
            self.assertEqual(submit(batch.pk), "NOT_CLAIMED")
            client.get_transfer.return_value = self.transfer(batch, state="SUCCESSFUL")
            self.assertEqual(reconcile(batch.pk, force=True), B.SUCCESSFUL)
        next_batch, _ = accumulate(self.artisan.pk)
        self.assertEqual(next_batch.amount_kobo, 11000)
        self.assertEqual(next_batch.allocations.get().release_id, new.pk)

    def test_failure_requires_audited_recovery_and_retains_original_allocations(self):
        a, b, batch = self.pair()
        client = self.mock_provider(batch, state="FAILED")
        with patch("payments.payouts.FlutterwaveClient", return_value=client), patch("payments.payout_recovery.FlutterwaveClient", return_value=client):
            self.assertEqual(submit(batch.pk), B.SUBMITTED)
            self.assertEqual(reconcile(batch.pk, force=True), B.FAILED)
            self.assertIsNone(accumulate(self.artisan.pk)[0])
            result = recover_batch(batch.pk, actor=self.operator(), note="FIN-94 verified failure and reviewed the settlement statement")
            self.assertEqual(result, "RECOVERED")
        self.assertEqual(batch.allocations.filter(retired_at__isnull=False).count(), 2)
        self.assertTrue(AuditLog.objects.filter(action="PAYOUT_BATCH_RECOVERY_REVIEW", resource_id=batch.pk).exists())
        self.assertEqual(PaymentLedgerEntry.objects.filter(event_type="PAYOUT_RECOVERY").count(), 2)
        replacement, _ = accumulate(self.artisan.pk)
        self.assertNotEqual(replacement.reference, batch.reference)
        self.assertEqual(set(replacement.allocations.values_list("release_id", flat=True)), {a.pk, b.pk})
        self.assertEqual(PayoutAllocation.objects.filter(retired_at__isnull=True).count(), 2)
        client.create_transfer.assert_called_once()

    def test_legacy_90_minimum_rejection_recovered_only_after_reference_check(self):
        a = self.earning(9000)
        old = {"submission_error": {"http_status": 400, "message": "Minimum transfer amount is NGN 100", "provider_code": "MIN_AMOUNT"}}
        EscrowRelease.objects.filter(pk=a.pk).update(status=EscrowRelease.Status.FAILED, provider_payload=old)
        incoming = EscrowPayment.objects.filter(pk=a.payment_id).values().get()
        client = self.mock_provider()
        with patch("payments.payout_recovery.FlutterwaveClient", return_value=client):
            result = inspect_legacy(a.pk, actor=self.operator(), recover=True, note="FIN-91 verified the original minimum rejection")
        self.assertEqual(result, "RECOVERED")
        client.get_transfer_by_reference.assert_called_once_with(a.reference)
        client.create_transfer.assert_not_called()
        a.refresh_from_db()
        self.assertEqual(a.status, EscrowRelease.Status.FAILED)
        self.assertEqual(a.provider_payload, old)
        self.assertEqual(EscrowPayment.objects.filter(pk=a.payment_id).values().get(), incoming)
        self.assertEqual(accumulate(self.artisan.pk)[1], "ACCUMULATING")
        self.assertEqual(self.balances()["balances"]["awaiting_batch_kobo"], 9000)
        self.earning(5000)
        self.assertEqual(accumulate(self.artisan.pk)[0].amount_kobo, 14000)

    def test_legacy_transfer_already_paid_is_reconciled_and_not_rebatched(self):
        rel = self.earning(9000)
        EscrowRelease.objects.filter(pk=rel.pk).update(status=EscrowRelease.Status.FAILED, provider_reference=rel.reference)
        client = self.mock_provider(rel, state="SUCCESSFUL")
        client.get_transfer_by_reference.return_value = {"data": [{"id": TRANSFER_ID, "reference": rel.reference}]}
        with patch("payments.payout_recovery.FlutterwaveClient", return_value=client):
            result = inspect_legacy(rel.pk, actor=self.operator(), recover=True, note="FIN-96 provider records show payment succeeded")
        self.assertEqual(result, "SUCCESSFUL")
        self.assertEqual(accumulate(self.artisan.pk)[1], "NO_ELIGIBLE_EARNINGS")
        rel.refresh_from_db()
        self.assertEqual(rel.provider_transfer_id, str(TRANSFER_ID))
        self.assertIsNone(rel.legacy_recovered_at)
        client.create_transfer.assert_not_called()

    def test_rate_limit_preserves_provider_code_and_never_resubmits(self):
        from .flutterwave import FlutterwaveClient

        reply = Response()
        reply.status_code = 429
        reply._content = b'{"status":"error","code":"RATE_LIMIT_EXCEEDED","message":"Try again later"}'
        client = FlutterwaveClient()
        with patch.object(client.session, "request", return_value=reply):
            with self.assertRaises(FlutterwaveUnknownError) as context:
                client._request("POST", "/transfers", json={"reference": "synthetic-rate-limit"})
        self.assertEqual(context.exception.kind, "RATE_LIMIT")
        self.assertEqual(context.exception.provider_code, "RATE_LIMIT_EXCEEDED")
        _a, _b, batch = self.pair()
        mocked = self.mock_provider()
        mocked.create_transfer.side_effect = context.exception
        with patch("payments.payouts.FlutterwaveClient", return_value=mocked):
            self.assertEqual(submit(batch.pk), B.UNKNOWN)
            self.assertEqual(submit(batch.pk), "NOT_CLAIMED")
            self.assertEqual(reconcile(batch.pk, force=True), B.UNKNOWN)
        mocked.create_transfer.assert_called_once()
        mocked.get_transfer_by_reference.assert_called_once_with(batch.reference)
        batch.refresh_from_db()
        self.assertEqual(batch.provider_response["submission"]["http_status"], 429)
        self.assertEqual(batch.provider_response["submission"]["provider_code"], "RATE_LIMIT_EXCEEDED")

    def test_legacy_missing_reference_is_not_proof_after_ambiguous_post(self):
        a = self.earning(9000)
        EscrowRelease.objects.filter(pk=a.pk).update(status=EscrowRelease.Status.FAILED, provider_payload={})
        with patch("payments.payout_recovery.FlutterwaveClient", return_value=self.mock_provider()):
            self.assertEqual(inspect_legacy(a.pk, actor=self.operator(), recover=True, note="FIN-95 looked for a historic transfer"), "NOT_FOUND")
        self.assertFalse(EscrowRelease.objects.filter(pk=a.pk, legacy_recovered_at__isnull=False).exists())
        self.assertEqual(self.balances()["balances"]["failed_kobo"], 9000)

    def test_addon_earning_shares_batch_but_keeps_own_release_and_payment(self):
        a = self.earning(9000)
        b = self.earning(5000, booking=a.payment.booking, addon=True)
        batch, _ = accumulate(self.artisan.pk)
        self.assertEqual(batch.amount_kobo, 14000)
        self.assertNotEqual(a.reference, b.reference)
        self.assertTrue(b.payment.addon_order_id)
        self.assertEqual(len({row.release.payment_id for row in batch.allocations.all()}), 2)

    def test_incomplete_or_unverified_cannot_contribute_even_if_manually_requested(self):
        good = self.earning(9000)
        no_verify = self.earning(5000, verified=False)
        incomplete = self.make_payment(7500, complete=False)
        with self.assertRaises(ValueError):
            mark_payment_release_pending(incomplete.pk)
        incomplete.status = EscrowPayment.Status.RELEASE_PENDING
        incomplete.save(update_fields=["status"])
        EscrowRelease.objects.create(payment=incomplete, reference="INCOMPLETE", amount_kobo=7500)
        self.assertIsNone(accumulate(self.artisan.pk)[0])
        self.assertEqual(self.balances()["balances"]["eligible_unpaid_kobo"], good.amount_kobo)
        self.assertEqual(self.balances()["balances"]["on_hold_kobo"], no_verify.amount_kobo + 7500)

    def test_chargeback_and_preservation_holds_block_claim_and_last_check(self):
        a, b = self.earning(9000), self.earning(5000)
        hold = MediaPreservationHold.objects.create(service_request=a.payment.booking.request, kind="CHARGEBACK")
        self.assertIsNone(accumulate(self.artisan.pk)[0])
        hold.active = False
        hold.release_reason = "Provider hold was reviewed and cleared."
        hold.save()
        batch, _ = accumulate(self.artisan.pk)
        # Simulate a hold installed by a separate request before final authorization.
        client = self.mock_provider(batch)
        original = client.get_ngn_payout_balance.return_value

        def hold_during_quote():
            MediaPreservationHold.objects.create(service_request=b.payment.booking.request, kind="LEGAL")
            return original
        client.get_ngn_payout_balance.side_effect = hold_during_quote
        with patch("payments.payouts.FlutterwaveClient", return_value=client):
            self.assertEqual(submit(batch.pk), "PREFLIGHT_BLOCKED")
        client.create_transfer.assert_not_called()
        batch.refresh_from_db()
        self.assertEqual(batch.failure_code, "source_no_longer_eligible")

    def test_unresolved_chargeback_events_globally_gate_batching(self):
        self.earning(14000)
        PaymentWebhookEvent.objects.create(provider="flutterwave", event_type="chargeback.completed", event_key="chargeback:test", payload={})
        self.assertIsNone(accumulate(self.artisan.pk)[0])

    def test_wallet_preserves_unrelated_escrow_and_never_deducts_artisan_fee(self):
        _a, _b, batch = self.pair()
        self.make_payment(10000, complete=False)
        client = self.mock_provider(batch, available="155.00")  # enough for batch + fees, but not the unrelated hold
        with patch("payments.payouts.FlutterwaveClient", return_value=client):
            self.assertEqual(submit(batch.pk), "PREFLIGHT_BLOCKED")
        client.create_transfer.assert_not_called()
        batch.refresh_from_db()
        self.assertEqual(batch.failure_code, "insufficient_unencumbered_wallet_balance")
        self.assertEqual(batch.amount_kobo, 14000)

    def test_beneficiary_mismatch_and_missing_fee_fail_closed(self):
        _a, _b, batch = self.pair()
        client = self.mock_provider(batch)
        client.get_beneficiary.return_value["data"]["account_number"] = "9123456789"  # Same last four; different exact account.
        with patch("payments.payouts.FlutterwaveClient", return_value=client):
            self.assertEqual(submit(batch.pk), "PREFLIGHT_BLOCKED")
        self.assertEqual(PayoutBatch.objects.get(pk=batch.pk).failure_code, "beneficiary_mismatch")
        client = self.mock_provider(batch)
        client.get_transfer_fee.return_value = {"data": []}
        PayoutBatch.objects.filter(pk=batch.pk).update(next_action_at=timezone.now())
        with patch("payments.payouts.FlutterwaveClient", return_value=client):
            self.assertEqual(submit(batch.pk), "PREFLIGHT_BLOCKED")
        client.create_transfer.assert_not_called()

    def test_provider_wrong_amount_cannot_settle_and_unknown_cannot_be_recovered(self):
        a, _b, batch = self.pair()
        client = self.mock_provider(batch)
        client.get_transfer.return_value = self.transfer(batch, state="SUCCESSFUL", amount="139.99")
        with patch("payments.payouts.FlutterwaveClient", return_value=client):
            self.assertEqual(submit(batch.pk), B.SUBMITTED)
            self.assertEqual(reconcile(batch.pk, force=True), B.UNKNOWN)
            with self.assertRaisesMessage(ValueError, "reconcile unknowns first"):
                recover_batch(batch.pk, actor=self.operator(), note="FIN-31 compare amounts before recovery")
        a.refresh_from_db()
        self.assertEqual(a.status, EscrowRelease.Status.PENDING)
        self.assertFalse(PaymentLedgerEntry.objects.filter(event_type="PAYOUT_COMPLETED").exists())

    def test_booking_completion_returns_accumulating_and_preserves_reviews(self):
        pay = self.make_payment(9000, complete=False)
        now = timezone.now()
        Booking.objects.filter(pk=pay.booking_id).update(status=Booking.Status.COMPLETION_REQUESTED, artisan_completed_at=now)
        api = APIClient()
        api.force_authenticate(self.customer_user)
        url = f"/api/v1/booking/{pay.booking_id}/confirm-completion/"
        response = api.post(url, {}, format="json", HTTP_IDEMPOTENCY_KEY="client-confirm-escrow")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["status"], Booking.Status.COMPLETED)
        self.assertEqual(response.data["payout_states"], [{"payment_id": str(pay.pk), "status": "ACCUMULATING"}])
        self.assertFalse(PayoutBatch.objects.exists())
        self.assertEqual(EscrowRelease.objects.get(payment=pay).amount_kobo, 9000)
        review = api.post(reverse("review-create"), {"booking": str(pay.booking_id), "rating": 5, "comment": "Good work"}, format="json", HTTP_IDEMPOTENCY_KEY="review-after-accumulation")
        self.assertEqual(review.status_code, 201, review.data)

    def test_periodic_scan_queues_due_artisan_for_full_balance(self):
        self.earning(9000)
        self.earning(5000)
        with patch("payments.tasks.accumulate_artisan_payout.delay") as enqueue:
            result = scan_artisan_payouts.run(limit=1)
        self.assertEqual(result["artisans"], 1)
        enqueue.assert_called_once_with(str(self.artisan.pk))

    def test_signed_transfer_webhook_queues_get_without_changing_financial_state(self):
        _a, _b, batch = self.pair()
        client = self.mock_provider(batch)
        with patch("payments.payouts.FlutterwaveClient", return_value=client):
            self.assertEqual(submit(batch.pk), B.SUBMITTED)
        data = self.transfer(batch, state="SUCCESSFUL")["data"]
        data["id"] = 88888887
        with patch("payments.views.reconcile_payout_batch.delay") as enqueue, self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(reverse("flutterwave-webhook"), {"event": "transfer.completed", "data": data},
                                        content_type="application/json", HTTP_VERIF_HASH="test-only-placeholder")
        self.assertEqual(response.status_code, 200)
        event = PaymentWebhookEvent.objects.get(event_type="transfer.completed")
        enqueue.assert_called_once_with(str(batch.pk), webhook_event_id=event.pk)
        self.assertNotIn(NUMBER, json.dumps(event.payload))
        batch.refresh_from_db()
        self.assertEqual(batch.status, B.SUBMITTED)
        self.assertEqual(batch.provider_transfer_id, str(TRANSFER_ID))

    def test_http_contract_posts_exact_amount_and_get_verifies_success(self):
        _a, _b, batch = self.pair()
        mock = self.mock_provider(batch)
        sent = []

        def transport(method, url, **kwargs):
            response = Response()
            response.status_code = 200
            path = url.split("/v3/", 1)[-1]
            self.assertFalse(kwargs["allow_redirects"])
            payloads = {
                "beneficiaries/91": mock.get_beneficiary.return_value, "transfers/fee": mock.get_transfer_fee.return_value,
                "balances/NGN": mock.get_ngn_payout_balance.return_value, "transfers": self.transfer(batch),
                f"transfers/{TRANSFER_ID}": self.transfer(batch, state="SUCCESSFUL"),
            }
            if method == "POST":
                sent.append(kwargs["json"])
            response._content = json.dumps({"status": "success", **payloads[path]}).encode()
            return response
        with patch("requests.sessions.Session.request", side_effect=transport):
            self.assertEqual(submit(batch.pk), B.SUBMITTED)
            self.assertEqual(reconcile(batch.pk, force=True), B.SUCCESSFUL)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["amount"], 140)
        self.assertEqual(sent[0]["debit_currency"], "NGN")
        self.assertEqual(sent[0]["reference"], batch.reference)


@skip("Retired accumulated-wallet semantics; see test_per_booking_payouts.py")
@override_settings(ARTISAN_PAYOUTS_ENABLED=True)
class ConcurrentPayoutTests(World, TransactionTestCase):
    @skipUnlessDBFeature("has_select_for_update")
    def test_two_postgres_workers_allocate_and_submit_once_without_network_row_locks(self):
        self.make_world()
        self.earning(9000)
        self.earning(5000)
        barrier = threading.Barrier(2, timeout=10)

        def worker(function, ident):
            close_old_connections()
            try:
                barrier.wait()
                return function(ident)
            finally:
                connection.close()
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(worker, accumulate, self.artisan.pk) for _ in range(2)]
            batches = [f.result(20)[0] for f in futures]
        self.assertEqual(batches[0].pk, batches[1].pk)
        batch = batches[0]
        self.assertEqual(PayoutBatch.objects.count(), 1)
        self.assertEqual(PayoutAllocation.objects.count(), 2)
        client = self.mock_provider(batch)

        def post(**kwargs):
            self.assertFalse(connection.in_atomic_block, "No DB transaction is allowed around outgoing provider requests")
            return self.transfer(batch)
        client.create_transfer.side_effect = post
        with patch("payments.payouts.FlutterwaveClient", return_value=client), patch("payments.payouts._batch_notice"), ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(worker, submit, batch.pk) for _ in range(2)]
            self.assertCountEqual([f.result(20) for f in futures], [B.SUBMITTED, "NOT_CLAIMED"])
        client.create_transfer.assert_called_once()

    @skipUnlessDBFeature("has_select_for_update")
    def test_postgres_rejects_batch_whose_total_has_no_allocations(self):
        self.make_world()
        with self.assertRaises(IntegrityError), transaction.atomic():
            PayoutBatch.objects.create(artisan=self.artisan, beneficiary_id=91, amount_kobo=10000, reference="NOT-FUNDED",
                                       bank_code="044", account_last4="6789")
        self.assertFalse(PayoutBatch.objects.exists())

    def test_migrations_0016_and_0017_leave_historical_rows_unchanged(self):
        from django.db.migrations.executor import MigrationExecutor

        self.make_world()
        a = self.earning(9000)
        b = self.earning(5000, booking=a.payment.booking, addon=True)
        EscrowRelease.objects.filter(pk__in=[a.pk, b.pk]).update(
            status=EscrowRelease.Status.FAILED, provider_reference="LEGACY-REFERENCE", provider_payload={"status": "error"},
        )
        executor = MigrationExecutor(connection)
        previous = [("payments", "0015_backfill_bank_transfers")]
        latest = [("payments", "0017_payout_integrity")]
        executor.migrate(previous)
        try:
            old_apps = executor.loader.project_state(previous).apps
            old_releases = list(old_apps.get_model("payments", "EscrowRelease").objects.order_by("pk").values())
            old_payments = list(old_apps.get_model("payments", "EscrowPayment").objects.order_by("pk").values())
            self.assertEqual(len(old_releases), 2)
            MigrationExecutor(connection).migrate(latest)
            self.assertEqual(list(EscrowRelease.objects.order_by("pk").values(*old_releases[0])), old_releases)
            self.assertEqual(list(EscrowPayment.objects.order_by("pk").values(*old_payments[0])), old_payments)
            self.assertFalse(PayoutBatch.objects.exists())
        finally:
            MigrationExecutor(connection).migrate(latest)
