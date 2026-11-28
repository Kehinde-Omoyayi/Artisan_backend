"""Read-only audit of existing payout records against the per-booking rules.

This command never changes payout, escrow, review or booking state. Records that
predate a rule are flagged for manual finance reconciliation, not rejected.
"""
import csv
import json
from pathlib import Path

from django.core.management.base import BaseCommand
from django.db import connection
from reviews.models import Review

from payments.models import EscrowPayment, EscrowRelease, PayoutAllocation
from payments.payout_eligibility import minimum_kobo


class Command(BaseCommand):
    help = "Export a read-only reconciliation report for historical booking payouts."

    def add_arguments(self, parser):
        parser.add_argument("--output", help="Write CSV to this path; otherwise print JSON to stdout.")

    def handle(self, *args, **options):
        rows = []
        payments = EscrowPayment.objects.filter(addon_order__isnull=True).select_related(
            "booking", "artisan__user", "booking__request"
        ).order_by("created_at", "pk")
        for payment in payments.iterator():
            booking = payment.booking
            release = EscrowRelease.objects.filter(payment=payment).first()
            has_review = Review.objects.filter(booking_id=booking.pk).exists()
            allocation = None
            active_count = 0
            if release:
                active = PayoutAllocation.objects.filter(release=release, retired_at__isnull=True)
                active_count = active.count()
                allocation = active.select_related("batch").first()
            flags = []
            if payment.artisan_payout_kobo < minimum_kobo():
                flags.append("NET_BELOW_CURRENT_PER_BOOKING_FLOOR")
            if booking.status == booking.Status.COMPLETED and not has_review:
                flags.append("COMPLETED_BOOKING_MISSING_MANDATORY_REVIEW")
            if payment.service_amount_kobo != payment.platform_commission_kobo + payment.artisan_payout_kobo:
                flags.append("SAVED_FINANCIAL_SNAPSHOT_MISMATCH")
            if payment.total_amount_kobo != payment.service_amount_kobo + payment.customer_fee_kobo:
                flags.append("CUSTOMER_TOTAL_SNAPSHOT_MISMATCH")
            if payment.status == EscrowPayment.Status.RELEASE_PENDING and release is None:
                flags.append("RELEASE_PENDING_WITHOUT_RELEASE_RECORD")
            if release and active_count > 1:
                flags.append("MULTIPLE_CURRENT_ALLOCATIONS")
            if allocation:
                batch_allocations = allocation.batch.allocations.filter(retired_at__isnull=True).count()
                if batch_allocations > 1:
                    flags.append("LEGACY_MULTI_BOOKING_TRANSFER_REQUIRES_RECONCILIATION")
            if release and release.status == EscrowRelease.Status.SUCCESSFUL and payment.status != EscrowPayment.Status.RELEASED:
                flags.append("RELEASE_PAYMENT_STATE_MISMATCH")
            if not flags:
                continue
            rows.append({
                "booking_id": str(booking.pk),
                "payment_id": str(payment.pk),
                "payment_reference": payment.reference,
                "artisan_user_id": str(payment.artisan.user_id),
                "booking_status": booking.status,
                "payment_status": payment.status,
                "release_status": release.status if release else "MISSING",
                "net_kobo": payment.artisan_payout_kobo,
                "commission_rate_snapshot": str(payment.commission_rate),
                "review_present": has_review,
                "transfer_reference": allocation.batch.reference if allocation else (release.reference if release else ""),
                "flags": ";".join(flags),
                "recommendation": "Manual reconciliation only; preserve the original obligation and provider evidence.",
            })
        table_names = set(connection.introspection.table_names())
        archived_tables = [name for name in (
            "payments_payoutbatch_legacy", "payments_payoutbatchallocation_legacy"
        ) if name in table_names]
        if options.get("output"):
            destination = Path(options["output"])
            destination.parent.mkdir(parents=True, exist_ok=True)
            fieldnames = list(rows[0]) if rows else [
                "booking_id", "payment_id", "payment_reference", "artisan_user_id", "booking_status",
                "payment_status", "release_status", "net_kobo", "commission_rate_snapshot", "review_present",
                "transfer_reference", "flags", "recommendation",
            ]
            with destination.open("w", newline="", encoding="utf-8") as file:
                writer = csv.DictWriter(file, fieldnames=fieldnames)
                writer.writeheader()
                writer.writerows(rows)
            self.stdout.write(self.style.SUCCESS(f"Wrote {len(rows)} flagged rows to {destination}"))
        else:
            self.stdout.write(json.dumps({
                "report_type": "read_only_historical_payout_reconciliation",
                "minimum_per_booking_net_kobo": minimum_kobo(),
                "flagged_records": len(rows),
                "archived_legacy_tables_present": archived_tables,
                "records": rows,
                "disclaimer": "No row was altered. A flag does not cancel, deny, or authorize a duplicate payment; reconcile against provider evidence.",
            }, default=str, indent=2))
