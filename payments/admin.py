from django.contrib import admin

from .models import *
from core.admin_registry import register_missing_project_models


@admin.register(ArtisanPayoutAccount)
class ArtisanPayoutAccountAdmin(admin.ModelAdmin):
    """Read-only view of payout accounts; the artisan owns this state.

    A payout account is only ever created and verified by the artisan through
    ``PUT /payments/payout-account/``, which resolves the account with
    Flutterwave and registers the transfer beneficiary in one step. That flow
    deliberately stores no full account number, so a row written by hand here
    can never be verified: the provider checks would have nothing to re-check,
    and the row still blocks the artisan behind the change-protection code.

    The fields that encode that verified state are therefore read-only, and new
    rows cannot be added from the admin. A stranded row from an earlier manual
    edit is removed with the standard delete action so the artisan can submit
    the details again.
    """

    list_display = [
        "artisan",
        "bank_name",
        "account_number_last4",
        "status",
        "is_verified",
        "is_active",
        "provider_beneficiary_id",
        "payout_change_locked_until",
    ]
    list_filter = ["status", "is_verified", "is_active"]
    search_fields = [
        "artisan__user__email",
        "artisan__business_name",
        "account_name",
        "account_number_last4",
    ]
    exclude = ("account_number_encrypted", "account_identity_digest")
    readonly_fields = [
        "artisan",
        "bank_code",
        "bank_name",
        "account_number_last4",
        "account_name",
        "provider_beneficiary_id",
        "provider_subaccount_id",
        "status",
        "is_active",
        "is_verified",
        "payout_change_locked_until",
        "created_at",
        "updated_at",
    ]

    def has_add_permission(self, request):
        return False


class FinancialReadOnlyAdmin(admin.ModelAdmin):
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(PayoutBatch)
class PayoutBatchAdmin(FinancialReadOnlyAdmin):
    list_display = ("reference", "artisan", "amount_kobo", "status", "provider_transfer_id", "quoted_fee_kobo",
                    "provider_fee_ngn", "submitted_at", "reconciled_at", "next_action_at", "failure_code")
    list_filter = ("status", "currency", "created_at")
    search_fields = ("reference", "provider_transfer_id", "artisan__user__email")
    list_select_related = ("artisan__user",)
    exclude = ("account_identity_digest", "provider_response")


@admin.register(PayoutAllocation)
class PayoutAllocationAdmin(FinancialReadOnlyAdmin):
    list_display = ("batch", "release", "amount_kobo", "created_at", "retired_at")
    search_fields = ("batch__reference", "release__reference", "release__payment__reference")
    list_select_related = ("batch", "release")


@admin.register(EscrowRelease)
class EscrowReleaseAdmin(FinancialReadOnlyAdmin):
    list_display = ("reference", "payment", "amount_kobo", "status", "eligible_at", "legacy_recovered_at", "provider_transfer_id")
    list_filter = ("status", "eligible_at", "legacy_recovered_at")
    search_fields = ("reference", "payment__reference", "provider_reference", "provider_transfer_id", "payment__artisan__user__email")
    list_select_related = ("payment",)
    exclude = ("provider_payload", "failure_reason")
    readonly_fields = ("sanitized_provider_history",)

    @admin.display(description="Provider evidence (redacted)")
    def sanitized_provider_history(self, obj):
        from .payout_provider import sanitized_response
        return sanitized_response({"provider_payload": obj.provider_payload, "failure_reason": obj.failure_reason})


@admin.register(PaymentLedgerEntry)
class PaymentLedgerEntryAdmin(FinancialReadOnlyAdmin):
    list_display = ("created_at", "event_type", "payment", "amount_kobo", "actor")
    list_filter = ("event_type", "created_at")
    search_fields = ("event_key", "payment__reference")
    list_select_related = ("payment", "actor")


@admin.register(PaymentLedgerLine)
class PaymentLedgerLineAdmin(FinancialReadOnlyAdmin):
    list_display = ("entry", "account", "direction", "amount_kobo", "currency")
    list_filter = ("account", "direction", "currency")
    search_fields = ("entry__event_key", "entry__payment__reference")
    list_select_related = ("entry",)


@admin.register(PaymentReceiptEmail)
class PaymentReceiptEmailAdmin(FinancialReadOnlyAdmin):
    list_display = (
        "receipt_number", "status", "recipient_email", "attempt_count",
        "last_attempt_at", "next_attempt_at", "sent_at", "created_at",
    )
    list_filter = ("status", "created_at")
    search_fields = ("receipt_number", "recipient_email", "escrow_payment__reference", "promotion_payment__reference")
    readonly_fields = [field.name for field in PaymentReceiptEmail._meta.fields]
    actions = ("mark_stale_receipts_failed", "retry_failed_receipts")

    def has_change_permission(self, request, obj=None):
        # The change permission enables the controlled retry action only; every
        # model field remains read-only and financial records cannot be edited.
        return request.user.has_perm("payments.change_paymentreceiptemail")

    @admin.action(
        description="Mark stale sending receipts failed (only after confirming no email was accepted)",
        permissions=["change"],
    )
    def mark_stale_receipts_failed(self, request, queryset):
        from .receipt_email import mark_stale_payment_receipt_failed

        resolved = 0
        for receipt_id in queryset.filter(status=PaymentReceiptEmail.Status.SENDING).values_list("pk", flat=True):
            resolved += bool(
                mark_stale_payment_receipt_failed(
                    receipt_id, confirmed_not_delivered=True
                )
            )
        self.message_user(
            request,
            f"Resolved {resolved} stale receipt(s). Use this action only after checking provider logs and confirming no message was accepted.",
        )

    @admin.action(
        description="Retry failed receipts confirmed not delivered (check provider logs first)",
        permissions=["change"],
    )
    def retry_failed_receipts(self, request, queryset):
        from .receipt_email import retry_failed_payment_receipt

        retried = 0
        for receipt_id in queryset.filter(status=PaymentReceiptEmail.Status.FAILED).values_list("pk", flat=True):
            retried += bool(
                retry_failed_payment_receipt(
                    receipt_id, confirmed_not_delivered=True
                )
            )
        self.message_user(
            request,
            f"Queued {retried} failed receipt email(s). Confirm through provider logs that the original message was not accepted before using this action.",
        )


# Register all remaining concrete models owned by this application.
register_missing_project_models("payments")
