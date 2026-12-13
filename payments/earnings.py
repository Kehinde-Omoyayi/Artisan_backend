"""Public read model: original earnings and outgoing transfers are different things."""
from decimal import Decimal
from booking.models import Booking

from django.db.models import Case, CharField, Count, DateTimeField, Exists, F, FilteredRelation, OuterRef, Q, Sum, Value, When
from django.db.models.functions import Cast
from django.utils import timezone

from .models import EscrowPayment, EscrowRelease, PayoutBatch, PayoutAllocation
from .payout_eligibility import artisan_destination, eligible_sources, minimum_kobo

B = PayoutBatch.Status
R = EscrowRelease.Status



def earning_rows(artisan):
    """Return independent booking earnings and their payout states."""

    releases = EscrowRelease.objects.filter(
        payment__artisan=artisan,
    )

    account, _ = artisan_destination(artisan)

    eligible = (
        eligible_sources(
            releases.filter(pk=OuterRef("pk"))
        )
        if account
        else releases.none()
    )

    states = {
        B.READY: "QUEUED",
        B.SUBMITTING: "SUBMITTING",
        B.SUBMITTED: "SUBMITTED",
        B.PROCESSING: "PROCESSING",
        B.UNKNOWN: "UNKNOWN",
        B.FAILED: "FAILED",
    }

    return (
        releases.annotate(
            reservation=FilteredRelation(
                "payout_allocations",
                condition=Q(
                    payout_allocations__retired_at__isnull=True,
                ),
            )
        )
        .annotate(
            batch_reference=F(
                "reservation__batch__reference"
            ),
            earning_state=Case(
                When(
                    status=R.SUCCESSFUL,
                    then=Value("PAID"),
                ),
                *(
                    When(
                        reservation__batch__status=state,
                        then=Value(label),
                    )
                    for state, label in states.items()
                ),
                When(
                    payment__status=EscrowPayment.Status.REFUNDED,
                    then=Value("REFUNDED"),
                ),
                When(
                    Exists(eligible),
                    then=Value("ELIGIBLE"),
                ),
                When(
                    status=R.SUBMITTED,
                    then=Value("UNKNOWN"),
                ),
                When(
                    status=R.FAILED,
                    legacy_recovered_at__isnull=True,
                    then=Value("FAILED"),
                ),
                default=Value("ON_HOLD"),
                output_field=CharField(),
            ),
        )
    )



def payment_payout_states(artisan, payment_ids, *, include_details=False):
    return {
        row["payment_id"]: ({"status": row["earning_state"], "earning_kobo": row["amount_kobo"],
                              "batch_reference": row["batch_reference"] or None} if include_details else {"status": row["earning_state"]})
        for row in earning_rows(artisan).filter(payment_id__in=payment_ids).values(
            "payment_id", "earning_state", "amount_kobo", "batch_reference",
        )
    }


def _earnings_history(rows, offset, limit):
    records = rows.select_related("payment__booking").order_by("-requested_at", "-pk")[offset:offset + limit + 1]
    result = []
    for row in records:
        payment = row.payment
        result.append({
            "id": str(row.pk), "payment_id": str(payment.pk), "payment_reference": payment.reference,
            "booking_id": str(payment.booking_id), "additional_order_id": str(payment.addon_order_id) if payment.addon_order_id else None,
            "release_reference": row.reference, "amount_kobo": row.amount_kobo,
            "earned_at": payment.booking.customer_completed_at or row.requested_at, "eligible_at": row.eligible_at,
            "settled_at": row.completed_at, "status": row.earning_state, "batch_reference": row.batch_reference or None,
        })
    return result[:limit], len(result) > limit


def _transfer_history(batches, legacy, offset, limit):
    fields = ("history_id", "history_reference", "history_amount", "history_status", "history_created",
              "history_submitted", "history_completed", "history_legacy")
    combined = batches.order_by().annotate(
        history_id=F("pk"), history_reference=F("reference"), history_amount=F("amount_kobo"), history_status=F("status"),
        history_created=F("created_at"), history_submitted=F("submitted_at"), history_completed=F("completed_at"),
        history_legacy=Value(False),
    ).values(*fields).union(legacy.order_by().filter(status__in=(R.SUBMITTED, R.FAILED, R.SUCCESSFUL)).annotate(
        history_id=F("pk"), history_reference=F("reference"), history_amount=F("amount_kobo"),
        history_status=Case(When(legacy_recovered_at__isnull=False, then=Value("FAILED")),
                            When(status=R.SUBMITTED, then=Value("UNKNOWN")), default=F("status"), output_field=CharField()),
        history_created=F("requested_at"), history_submitted=Cast(Value(None, output_field=DateTimeField()), DateTimeField()),
        history_completed=Case(When(legacy_recovered_at__isnull=False, then=Value(None)), default=F("completed_at"), output_field=DateTimeField()),
        history_legacy=Value(True),
    ).values(*fields), all=True).order_by("-history_created", "-history_id")
    records = list(combined[offset:offset + limit + 1])
    return [{
        "id": str(r["history_id"]), "reference": r["history_reference"], "amount_kobo": r["history_amount"],
        "status": r["history_status"], "created_at": r["history_created"], "submitted_at": r["history_submitted"],
        "completed_at": r["history_completed"], "legacy": r["history_legacy"],
    } for r in records[:limit]], len(records) > limit



def individual_booking_rows(artisan, *, offset=0, limit=10):
    """Return independent booking and add-on payment settlements."""
    from reviews.models import Review
    from booking.models import BookingAdditionalOrder

    payments = (
        EscrowPayment.objects.filter(artisan=artisan)
        .select_related(
            "booking",
            "booking__request",
            "booking__request__category",
            "addon_order",
        )
        .order_by("-created_at", "-pk")
    )

    records = list(payments[offset:offset + limit + 1])
    result = []

    labels = {
        B.READY: "PAYOUT_QUEUED",
        B.SUBMITTING: "RELEASE_PROCESSING",
        B.SUBMITTED: "RELEASE_PROCESSING",
        B.PROCESSING: "RELEASE_PROCESSING",
        B.UNKNOWN: "RELEASE_PROCESSING",
        B.FAILED: "RELEASE_FAILED",
        B.RECONCILIATION_REQUIRED: "RECONCILIATION_REQUIRED",
    }

    for payment in records[:limit]:
        booking = payment.booking

        release = (
            EscrowRelease.objects.filter(payment=payment)
            .order_by("-requested_at", "-pk")
            .first()
        )

        allocation = None

        if release:
            allocation = (
                PayoutAllocation.objects.filter(
                    release=release,
                    retired_at__isnull=True,
                )
                .select_related("batch")
                .order_by("-created_at")
                .first()
            )

        addon = payment.addon_order
        addon_approved = (
            not addon
            or addon.status == BookingAdditionalOrder.Status.APPROVED
        )

        if (
            payment.status == EscrowPayment.Status.RELEASED
            or (release and release.status == R.SUCCESSFUL)
        ):
            payout_state = "PAID"

        elif not addon_approved:
            payout_state = "AWAITING_ADDON_APPROVAL"

        elif allocation:
            payout_state = labels.get(
                allocation.batch.status,
                "RELEASE_PROCESSING",
            )

        elif release and release.status == R.FAILED:
            payout_state = "RELEASE_FAILED"

        elif payment.status == EscrowPayment.Status.RELEASE_PENDING:
            payout_state = (
                "RELEASE_PROCESSING"
                if release and release.status == R.SUBMITTED
                else "AWAITING_RELEASE_ELIGIBILITY"
            )

        elif payment.status == EscrowPayment.Status.HELD:
            if booking.status == Booking.Status.COMPLETION_REQUESTED:
                payout_state = "AWAITING_CUSTOMER_CONFIRMATION"
            elif booking.status == Booking.Status.COMPLETED:
                if not Review.objects.filter(booking=booking).exists():
                    payout_state = "AWAITING_ARTISAN_REVIEW"
                else:
                    payout_state = "AWAITING_RELEASE_ELIGIBILITY"
            else:
                payout_state = "AWAITING_SERVICE_COMPLETION"

        elif payment.status == EscrowPayment.Status.PAYMENT_PENDING:
            payout_state = "PAYMENT_PENDING"

        elif payment.status in {
            EscrowPayment.Status.REFUNDED,
            EscrowPayment.Status.CANCELLED,
        }:
            payout_state = payment.status

        elif payment.status == EscrowPayment.Status.DISPUTED:
            payout_state = "ON_HOLD"

        else:
            payout_state = (
                "RELEASE_FAILED"
                if payment.status == EscrowPayment.Status.FAILED
                else "ON_HOLD"
            )

        result.append({
            "booking_id": str(booking.pk),
            "booking_reference": str(booking.pk),
            "payment_id": str(payment.pk),
            "payment_reference": payment.reference,
            "earning_type": (
                "ADD_ON" if payment.addon_order_id else "BOOKING"
            ),
            "addon_order_id": (
                str(payment.addon_order_id)
                if payment.addon_order_id else None
            ),
            "addon_order_status": addon.status if addon else None,
            "service_amount_kobo": payment.service_amount_kobo,
            "commission_rate": str(payment.commission_rate),
            "commission_rate_percent": str(
                Decimal(payment.commission_rate) * Decimal("100")
            ),
            "commission_kobo": payment.platform_commission_kobo,
            "artisan_net_kobo": payment.artisan_payout_kobo,
            "payment_status": payment.status,
            "escrow_status": payment.status,
            "payout_status": payout_state,
            "transfer_reference": (
                allocation.batch.reference
                if allocation
                else release.reference if release else None
            ),
            "created_at": payment.created_at,
            "booking_status": booking.status,
        })

    return result, len(records) > limit
    

def summary(artisan, *, earnings_offset=0, payouts_offset=0, bookings_offset=0, limit=10):
    today = timezone.localdate()
    month = {"completed_at__month": today.month, "completed_at__year": today.year}
    rows = earning_rows(artisan)
    paid_with_date = Q(status=R.SUCCESSFUL, completed_at__isnull=False)
    paid_this_month = paid_with_date & Q(**month)
    grouped = {item["earning_state"]: item for item in rows.values("earning_state").annotate(
        total=Sum("amount_kobo"), paid=Sum("amount_kobo", filter=paid_with_date, default=0),
        paid_batched=Count("reservation__batch_id", distinct=True, filter=paid_with_date),
        paid_legacy=Count("pk", filter=paid_with_date & Q(reservation__isnull=True)),
        monthly=Sum("amount_kobo", filter=paid_this_month, default=0),
        monthly_batched=Count("reservation__batch_id", distinct=True, filter=paid_this_month),
        monthly_legacy=Count("pk", filter=paid_this_month & Q(reservation__isnull=True)),
    ).order_by()}

    def get(state):
        return grouped.get(state, {}).get("total", 0)

    earned = sum(row["total"] for key, row in grouped.items() if key != "REFUNDED")
    batches = PayoutBatch.objects.filter(artisan=artisan)
    legacy = EscrowRelease.objects.filter(payment__artisan=artisan).filter(
        Q(payout_allocations__isnull=True) | Q(legacy_recovered_at__isnull=False),
    ).distinct()
    paid = grouped.get("PAID", {})
    lifetime = {"amount_kobo": paid.get("paid", 0), "payout_count": paid.get("paid_batched", 0) + paid.get("paid_legacy", 0)}
    this_month = {"amount_kobo": paid.get("monthly", 0), "payout_count": paid.get("monthly_batched", 0) + paid.get("monthly_legacy", 0)}

    earnings, more_earnings = _earnings_history(rows, earnings_offset, limit)
    payouts, more_payouts = _transfer_history(batches, legacy, payouts_offset, limit)
    bookings, more_bookings = individual_booking_rows(artisan, offset=bookings_offset, limit=limit)
    return {
        "currency": "NGN", "minimum_payout_kobo": minimum_kobo(), "month_label": today.strftime("%B %Y"),
        # These backward compatible totals refer to completed bank transfers.
        "this_month": this_month, "lifetime": lifetime,
        "balances": {
            "lifetime_earned_kobo": earned, "outstanding_kobo": earned - get("PAID"),
            "eligible_unpaid_kobo": get("ACCUMULATING"), "awaiting_batch_kobo": get("ACCUMULATING"),
            "allocated_kobo": get("ALLOCATED"), "submitted_kobo": get("SUBMITTING") + get("SUBMITTED"),
            "processing_kobo": get("PROCESSING"), "unknown_kobo": get("UNKNOWN"),
            "paid_kobo": get("PAID"), "failed_kobo": get("FAILED"), "on_hold_kobo": get("ON_HOLD"),
        },
        "earnings": earnings, "payouts": payouts, "bookings": bookings,
        "next_bookings_offset": bookings_offset + limit if more_bookings else None,
        "next_earnings_offset": earnings_offset + limit if more_earnings else None,
        "next_payouts_offset": payouts_offset + limit if more_payouts else None,
    }
