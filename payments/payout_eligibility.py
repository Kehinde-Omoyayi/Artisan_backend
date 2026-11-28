"""Shared eligibility predicates for allocation, submission and earnings reads."""
from django.conf import settings
from django.db.models import Exists, F, OuterRef, Q
from django.utils import timezone
from django.utils.crypto import salted_hmac

from booking.models import Booking, BookingAdditionalOrder
from conversations.chargebacks import unresolved_chargebacks
from conversations.models import MediaPreservationHold
from services.identity_names import profile_name_matches_identity
from services.kyc_crypto import decrypt_identity_name
from services.models import ArtisanVerification
from support.models import SupportFinancialAction

from .ledger import record_financial_event
from .models import ArtisanPayoutAccount, EscrowPayment, EscrowRelease, PaymentLedgerEntry, PayoutAllocation


MINIMUM_ARTISAN_NET_KOBO = 10_000  # Fixed ₦100 per independently paid booking.


def minimum_kobo():
    """Business eligibility floor; never configured and never accumulated."""
    return MINIMUM_ARTISAN_NET_KOBO


def provider_minimum_kobo():
    """Configured transfer rail floor, distinct from the marketplace rule."""
    return max(MINIMUM_ARTISAN_NET_KOBO, int(getattr(settings, "ARTISAN_PAYOUT_MINIMUM_KOBO", MINIMUM_ARTISAN_NET_KOBO)))


def account_digest(bank_code, account_number):
    return salted_hmac("payments.payout.account.v1", f"{bank_code}:{account_number}", algorithm="sha256").hexdigest()


def artisan_destination(artisan, *, lock=False):
    """Do not change KYC or bank state while determining payout eligibility."""
    from home.models import CustomUser

    users = CustomUser.objects.all()
    checks = ArtisanVerification.objects.filter(artisan_id=artisan.pk)
    accounts = ArtisanPayoutAccount.objects.filter(artisan_id=artisan.pk)
    if lock:
        users = users.select_for_update(no_key=True, of=("self",))
        checks = checks.select_for_update(no_key=True, of=("self",))
        accounts = accounts.select_for_update(no_key=True, of=("self",))
    user = users.get(pk=artisan.user_id) if lock else artisan.user
    if artisan.profile_status != "ACTIVE" or not user.is_active:
        return None, "artisan_not_active"
    verification = checks.first()
    if not verification or verification.verification_status != "VERIFIED" or not verification.verified_identity_name_encrypted:
        return None, "artisan_identity_not_verified"
    try:
        name = decrypt_identity_name(verification.verified_identity_name_encrypted)
    except ValueError:
        return None, "artisan_identity_not_verified"
    if not profile_name_matches_identity(name, user.first_name, user.last_name):
        return None, "artisan_identity_name_mismatch"
    account = accounts.first()
    if not account:
        return None, "payout_account_missing"
    if account.status != ArtisanPayoutAccount.Status.VERIFIED or not account.is_active or not account.is_verified:
        return None, "payout_account_not_verified"
    if not account.provider_beneficiary_id:
        return None, "provider_beneficiary_missing"
    if ArtisanPayoutAccount.objects.filter(
        provider_beneficiary_id=account.provider_beneficiary_id, is_active=True, is_verified=True
    ).exclude(artisan_id=artisan.pk).exists():
        return None, "provider_beneficiary_shared"
    return account, ""


def documented_sources(qs=None):
    if qs is None:
        qs = EscrowRelease.objects.all()
    from reviews.models import Review
    artisan_review = Review.objects.filter(booking_id=OuterRef("payment__booking_id"))
    held = PaymentLedgerEntry.objects.filter(
        payment_id=OuterRef("payment_id"), event_type="ESCROW_HELD", amount_kobo=OuterRef("payment__total_amount_kobo"),
    ).filter(lines__account="ARTISAN_PAYABLE", lines__direction="CREDIT", lines__amount_kobo=OuterRef("amount_kobo"))
    duplicate_source = EscrowPayment.objects.filter(
        provider_transaction_id=OuterRef("payment__provider_transaction_id"), verified_at__isnull=False
    ).exclude(pk=OuterRef("payment_id"))
    financial_conflicts = PaymentLedgerEntry.objects.filter(
        payment_id=OuterRef("payment_id"), event_type__in=("PAYOUT_COMPLETED", "REFUNDED", "PARTIAL_REFUND_COMPLETED")
    )
    refund_actions = SupportFinancialAction.objects.filter(
        payment_id=OuterRef("payment_id"), status__in=("REQUESTED", "APPROVED", "PROCESSING", "PROCESSING_UNKNOWN", "SUCCEEDED")
    )
    return qs.filter(
        Exists(held), Exists(artisan_review), ~Exists(duplicate_source), ~Exists(financial_conflicts), ~Exists(refund_actions),
        payment__verified_at__isnull=False, payment__held_at__isnull=False,
        payment__provider_status__iexact="successful", payment__provider_transaction_id__isnull=False,
        payment__link_voided_at__isnull=True,
        payment__artisan_id=F("payment__booking__artisan_id"),
        payment__customer_id=F("payment__booking__customer__user_id"),
        amount_kobo=F("payment__artisan_payout_kobo"), amount_kobo__gt=0,
        payment__service_amount_kobo=F("payment__platform_commission_kobo") + F("amount_kobo"),
        payment__total_amount_kobo=F("payment__service_amount_kobo") + F("payment__customer_fee_kobo"),
        payment__booking__status=Booking.Status.COMPLETED,
        payment__booking__artisan_completed_at__isnull=False,
        payment__booking__customer_completed_at__isnull=False,
    ).exclude(payment__provider_transaction_id="").filter(
        Q(payment__addon_order__isnull=True) | Q(
            payment__addon_order__status=BookingAdditionalOrder.Status.APPROVED,
            payment__addon_order__booking_id=F("payment__booking_id"),
        )
    )


def has_hold(request_id):
    return unresolved_chargebacks() or MediaPreservationHold.objects.filter(service_request_id=request_id, active=True).exists()


def eligible_sources(qs=None, *, unallocated=True, check_global_hold=True):
    qs = documented_sources(qs).filter(payment__status=EscrowPayment.Status.RELEASE_PENDING).filter(
        Q(status=EscrowRelease.Status.PENDING, provider_transfer_id__isnull=True, provider_reference="", provider_payload={})
        | Q(status=EscrowRelease.Status.FAILED, legacy_recovered_at__isnull=False)
    )
    if check_global_hold and unresolved_chargebacks():
        return qs.none()
    qs = qs.filter(~Exists(MediaPreservationHold.objects.filter(
        service_request_id=OuterRef("payment__booking__request_id"), active=True,
    )))
    if unallocated:
        qs = qs.filter(~Exists(PayoutAllocation.objects.filter(release_id=OuterRef("pk"), retired_at__isnull=True)))
    return qs


def establish_earning(release):
    record_financial_event(payment=release.payment, event_type="ARTISAN_EARNING_ESTABLISHED",
                           event_key=f"release:{release.pk}:earned", amount_kobo=release.amount_kobo,
                           metadata={"release_reference": release.reference})


def record_eligibility(release):
    if release.eligible_at is not None:
        return
    establish_earning(release)
    now = timezone.now()
    if EscrowRelease.objects.filter(pk=release.pk, eligible_at__isnull=True).update(eligible_at=now):
        release.eligible_at = now
        record_financial_event(payment=release.payment, event_type="EARNING_ELIGIBLE",
                               event_key=f"release:{release.pk}:eligible", amount_kobo=release.amount_kobo)
