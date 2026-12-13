import uuid

from django.conf import settings
from django.db import models

class EscrowPayment(models.Model):
    class Status(models.TextChoices):
        PAYMENT_PENDING = "PAYMENT_PENDING", "Payment Pending"
        HELD = "HELD", "Held"
        DISPUTED = "DISPUTED", "Disputed"
        RELEASE_PENDING = "RELEASE_PENDING", "Release Pending"
        RELEASED = "RELEASED", "Released"
        REFUND_PENDING = "REFUND_PENDING", "Refund Pending"
        REFUNDED = "REFUNDED", "Refunded"
        FAILED = "FAILED", "Failed"
        CANCELLED = "CANCELLED", "Cancelled"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    booking = models.ForeignKey("booking.Booking", on_delete=models.PROTECT, related_name="escrow_payments")
    addon_order = models.OneToOneField("booking.BookingAdditionalOrder", on_delete=models.PROTECT, null=True, blank=True, related_name="payment")
    customer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="customer_escrow_payments")
    artisan = models.ForeignKey("home.ArtisanProfile", on_delete=models.PROTECT, related_name="artisan_escrow_payments")
    reference = models.CharField(max_length=150, unique=True)
    provider_transaction_id = models.CharField(max_length=100, blank=True, null=True)
    provider_reference = models.CharField(max_length=150, blank=True)
    provider_status = models.CharField(max_length=50, blank=True)
    service_amount_kobo = models.PositiveBigIntegerField()
    customer_fee_kobo = models.PositiveBigIntegerField(default=15_000)
    total_amount_kobo = models.PositiveBigIntegerField()
    commission_rate = models.DecimalField(max_digits=5, decimal_places=4, default=0.1000)
    platform_commission_kobo = models.PositiveBigIntegerField()
    artisan_payout_kobo = models.PositiveBigIntegerField()
    status = models.CharField(max_length=30, choices=Status.choices, default=Status.PAYMENT_PENDING, db_index=True)
    provider_payload = models.JSONField(default=dict, blank=True)
    verification_payload = models.JSONField(default=dict, blank=True)
    verified_at = models.DateTimeField(null=True, blank=True)
    held_at = models.DateTimeField(null=True, blank=True)
    release_requested_at = models.DateTimeField(null=True, blank=True)
    released_at = models.DateTimeField(null=True, blank=True)
    failure_reason = models.TextField(blank=True)
    # A cancelled booking neuters its unpaid payment link. The reference is kept
    # so a late provider callback can still be matched, verified and held for a
    # support refund review instead of being silently ignored.
    link_voided_at = models.DateTimeField(null=True, blank=True)
    link_void_reason = models.CharField(max_length=200, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["booking"], condition=models.Q(addon_order__isnull=True), name="one_base_payment_per_booking"),
            models.CheckConstraint(condition=models.Q(service_amount_kobo__gt=0), name="payment_service_positive"),
            models.CheckConstraint(condition=models.Q(total_amount_kobo=models.F("service_amount_kobo") + models.F("customer_fee_kobo")), name="payment_total_matches_parts"),
            models.CheckConstraint(condition=models.Q(platform_commission_kobo__lte=models.F("service_amount_kobo")), name="payment_commission_within_service"),
            models.CheckConstraint(condition=models.Q(artisan_payout_kobo__lte=models.F("service_amount_kobo")), name="payment_payout_within_service"),
            models.CheckConstraint(condition=models.Q(platform_commission_kobo=models.F("service_amount_kobo") - models.F("artisan_payout_kobo")), name="payment_service_matches_payout"),
            models.CheckConstraint(condition=models.Q(commission_rate__gte=0) & models.Q(commission_rate__lte=0.5), name="payment_commission_rate_bounds"),
        ]
        indexes = [
            models.Index(fields=["status", "updated_at"], name="payment_status_updated_idx"),
            models.Index(fields=["provider_transaction_id"], name="payment_provider_tx_idx"),
            models.Index(fields=["provider_reference"], name="payment_provider_ref_idx"),
        ]

    def __str__(self):
        return self.reference

class PaymentLedgerEntry(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    payment = models.ForeignKey(EscrowPayment, on_delete=models.PROTECT, related_name="ledger_entries")
    event_key = models.CharField(max_length=255, unique=True)
    event_type = models.CharField(max_length=80)
    status_before = models.CharField(max_length=30, blank=True)
    status_after = models.CharField(max_length=30, blank=True)
    amount_kobo = models.PositiveBigIntegerField(null=True, blank=True)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="payment_ledger_actions")
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at"]
        indexes = [models.Index(fields=["payment", "created_at"], name="payment_ledger_created_idx"), models.Index(fields=["event_type", "created_at"], name="payment_ledger_type_idx")]

    def save(self, *args, **kwargs):
        if self.pk and PaymentLedgerEntry.objects.filter(pk=self.pk).exists(): raise ValueError("Payment ledger entries are immutable.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValueError("Payment ledger entries cannot be deleted.")


class PaymentLedgerLine(models.Model):
    class Direction(models.TextChoices):
        DEBIT = "DEBIT", "Debit"
        CREDIT = "CREDIT", "Credit"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    entry = models.ForeignKey(PaymentLedgerEntry, on_delete=models.PROTECT, related_name="lines")
    account = models.CharField(max_length=60)
    direction = models.CharField(max_length=6, choices=Direction.choices)
    amount_kobo = models.PositiveBigIntegerField()
    currency = models.CharField(max_length=3, default="NGN")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.CheckConstraint(condition=models.Q(amount_kobo__gt=0), name="payment_ledger_line_positive"), models.CheckConstraint(condition=models.Q(currency="NGN"), name="payment_ledger_line_ngn_only")]
        indexes = [models.Index(fields=["entry", "account"], name="payment_ledger_line_entry_idx")]

    def save(self, *args, **kwargs):
        if self.pk and PaymentLedgerLine.objects.filter(pk=self.pk).exists(): raise ValueError("Payment ledger lines are immutable.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValueError("Payment ledger lines cannot be deleted.")


class EscrowRelease(models.Model):
    class Status(models.TextChoices):
        PENDING = "PENDING", "Pending"
        SUBMITTED = "SUBMITTED", "Submitted"
        SUCCESSFUL = "SUCCESSFUL", "Successful"
        FAILED = "FAILED", "Failed"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    payment = models.OneToOneField(EscrowPayment, on_delete=models.PROTECT, related_name="release")
    reference = models.CharField(max_length=150, unique=True)
    amount_kobo = models.PositiveBigIntegerField()
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING, db_index=True)
    provider_transfer_id = models.CharField(max_length=100, blank=True, null=True)
    provider_reference = models.CharField(max_length=150, blank=True)
    provider_payload = models.JSONField(default=dict, blank=True)
    # The original request, reference, amount and provider attempt remain historical facts.
    eligible_at = models.DateTimeField(null=True, blank=True, editable=False)
    legacy_recovered_at = models.DateTimeField(null=True, blank=True, editable=False)
    legacy_checks = models.PositiveSmallIntegerField(default=0, editable=False)
    legacy_next_check_at = models.DateTimeField(null=True, blank=True, editable=False)
    requested_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    failure_reason = models.TextField(blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            models.Index(fields=["status", "updated_at"], name="release_status_updated_idx"),
            models.Index(fields=["provider_transfer_id"], name="release_provider_tx_idx"),
        ]

    def __str__(self):
        return self.reference

class PaymentWebhookEvent(models.Model):
    provider = models.CharField(max_length=50)
    event_key = models.CharField(max_length=255, unique=True)
    event_type = models.CharField(max_length=100, blank=True)
    payload = models.JSONField(default=dict)
    received_at = models.DateTimeField(auto_now_add=True)
    processed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=["provider", "processed_at"], name="wh_provider_processed_idx"),
        ]

    def __str__(self):
        return f"{self.provider}:{self.event_key}"

class ArtisanPayoutAccount(models.Model):
    class Status(models.TextChoices):
        PENDING = "PENDING", "Pending"
        VERIFIED = "VERIFIED", "Verified"
        SUSPENDED = "SUSPENDED", "Suspended"

    artisan = models.OneToOneField("home.ArtisanProfile", on_delete=models.PROTECT, related_name="payout_account")
    bank_code = models.CharField(max_length=20)
    bank_name = models.CharField(max_length=150, blank=True)
    account_number_last4 = models.CharField(max_length=4)
    # The full number is retained only while a finance verification is pending,
    # and is encrypted with the existing KYC Fernet key. It is cleared on success.
    account_number_encrypted = models.TextField(blank=True)
    account_name = models.CharField(max_length=150)
    provider_beneficiary_id = models.PositiveBigIntegerField(null=True, blank=True)
    provider_subaccount_id = models.CharField(max_length=100, blank=True)
    account_identity_digest = models.CharField(max_length=64, blank=True, editable=False)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING)
    is_active = models.BooleanField(default=False)
    is_verified = models.BooleanField(default=False)
    # Changing the payout account is locked for a cooldown window after every
    # successful save; the first save starts the window too.
    payout_change_locked_until = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.artisan} ****{self.account_number_last4}"


class PaymentBankTransfer(models.Model):
    """Durable state machine for the virtual account of one payment.

    One ``EscrowPayment`` has at most one ``PaymentBankTransfer`` row. Every
    transition is written inside a transaction that holds the payment's row
    lock, so two requests can never mint competing accounts for the same
    payment. The row survives provider timeouts: an attempt whose outcome is
    unknown is reconciled against the provider with the *original* reference
    and is never silently replaced by a fresh one.
    """

    class Status(models.TextChoices):
        NOT_CREATED = "NOT_CREATED", "Not created"
        CREATING = "CREATING", "Creating"
        READY = "READY", "Ready"
        OUTCOME_UNKNOWN = "OUTCOME_UNKNOWN", "Outcome unknown"
        EXPIRED = "EXPIRED", "Expired"
        FAILED = "FAILED", "Failed"
        PAID = "PAID", "Paid"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    payment = models.OneToOneField(
        EscrowPayment, on_delete=models.PROTECT, related_name="bank_transfer"
    )
    status = models.CharField(
        max_length=20, choices=Status.choices, default=Status.NOT_CREATED, db_index=True
    )
    # The payment reference the attempt was minted (or will be minted) against.
    # Kept in step with EscrowPayment.reference so a callback can always be
    # tied back to this attempt; unique so one reference never backs two rows.
    reference = models.CharField(max_length=150, unique=True)
    transfer_reference = models.CharField(max_length=150, blank=True)
    transfer_account = models.CharField(max_length=34, blank=True)
    transfer_bank = models.CharField(max_length=150, blank=True)
    # The name the provider says the account belongs to. Never substituted with
    # the payer's name; blank when the provider returns none.
    beneficiary_name = models.CharField(max_length=150, blank=True)
    # The payer identity we sent to the provider. A separate fact from the
    # beneficiary, kept so support can reconcile a transfer that names them both.
    payer_name = models.CharField(max_length=150, blank=True)
    narration = models.CharField(max_length=200, blank=True)
    transfer_note = models.CharField(max_length=200, blank=True)
    transfer_amount_kobo = models.PositiveBigIntegerField(null=True, blank=True)
    mode = models.CharField(max_length=40, blank=True)
    account_expires_at = models.DateTimeField(null=True, blank=True)
    minted_at = models.DateTimeField(null=True, blank=True)
    creation_started_at = models.DateTimeField(null=True, blank=True)
    attempts = models.PositiveIntegerField(default=0)
    last_error = models.CharField(max_length=200, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(attempts__gte=0), name="bank_transfer_attempts_nonnegative"
            ),
        ]
        indexes = [
            models.Index(fields=["status", "account_expires_at"], name="bank_transfer_status_exp_idx"),
        ]

    def __str__(self):
        return f"{self.payment_id}:{self.status}"


class PayoutBatch(models.Model):
    class Status(models.TextChoices):
        READY = "READY", "Allocated, not sent"
        SUBMITTING = "SUBMITTING", "Submitting"
        SUBMITTED = "SUBMITTED", "Submitted"
        PROCESSING = "PROCESSING", "Processing"
        UNKNOWN = "UNKNOWN", "Unknown outcome"
        SUCCESSFUL = "SUCCESSFUL", "Successful"
        FAILED = "FAILED", "Failed"
        CANCELLED = "CANCELLED", "Cancelled before any transfer"
        RECONCILIATION_REQUIRED = "RECONCILIATION_REQUIRED", "Legacy transfer requires reconciliation"

    # Store the destination snapshot; setting up or changing an account never
    # changes where an already-authorized batch goes.
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    artisan = models.ForeignKey("home.ArtisanProfile", on_delete=models.PROTECT, related_name="payout_batches")
    currency = models.CharField(max_length=3, default="NGN", editable=False)
    amount_kobo = models.PositiveBigIntegerField()
    status = models.CharField(max_length=30, choices=Status.choices, default=Status.READY)
    reference = models.CharField(max_length=150, unique=True)
    beneficiary_id = models.PositiveBigIntegerField()
    bank_code = models.CharField(max_length=20)
    account_last4 = models.CharField(max_length=4)
    account_identity_digest = models.CharField(max_length=64, blank=True, editable=False)
    provider_transfer_id = models.CharField(max_length=100, null=True, blank=True, unique=True)
    provider_status = models.CharField(max_length=50, blank=True)
    provider_response = models.JSONField(default=dict, blank=True)
    quoted_fee_kobo = models.PositiveBigIntegerField(null=True, blank=True)
    # Flutterwave sometimes reports fractional kobo. Keep the actual quote in
    # provider_response and the actual settled fee here, not in artisan earnings.
    provider_fee_ngn = models.DecimalField(max_digits=22, decimal_places=8, null=True, blank=True)
    failure_code = models.CharField(max_length=80, blank=True)
    failure_reason = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    submitted_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    reconciled_at = models.DateTimeField(null=True, blank=True)
    recovered_at = models.DateTimeField(null=True, blank=True)
    preflight_checks = models.PositiveSmallIntegerField(default=0)
    reconcile_checks = models.PositiveSmallIntegerField(default=0)
    next_action_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=models.Q(currency="NGN"), name="payout_batch_ngn_only"),
            models.CheckConstraint(condition=models.Q(amount_kobo__gte=10000), name="payout_provider_floor"),
            models.CheckConstraint(condition=models.Q(beneficiary_id__gt=0), name="payout_beneficiary_positive"),
            models.UniqueConstraint(fields=["artisan"], condition=models.Q(
                status__in=["READY", "SUBMITTING", "SUBMITTED", "PROCESSING", "UNKNOWN"]
            ), name="payout_one_open_per_artisan"),
        ]
        indexes = [models.Index(fields=["status", "next_action_at"], name="payout_batch_due_idx"),
                   models.Index(fields=["artisan", "-created_at"], name="payout_artisan_history_idx")]

    def __str__(self):
        return self.reference


class PayoutAllocation(models.Model):
    batch = models.ForeignKey(PayoutBatch, on_delete=models.PROTECT, related_name="allocations")
    release = models.ForeignKey(EscrowRelease, on_delete=models.PROTECT, related_name="payout_allocations")
    amount_kobo = models.PositiveBigIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)
    # Only a reviewed, proven non-payment may retire a claim. The old row is
    # kept forever. A settled claim is never retired or made payable again.
    retired_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["batch", "release"], name="payout_one_release_per_batch"),
            models.UniqueConstraint(fields=["release"], condition=models.Q(retired_at__isnull=True), name="payout_one_current_allocation"),
            models.CheckConstraint(condition=models.Q(amount_kobo__gt=0), name="payout_allocation_positive"),
        ]


class PayoutWalletGate(models.Model):
    """Short DB mutex plus a durable, expiring lease for one wallet submission."""
    currency = models.CharField(max_length=3, primary_key=True, default="NGN", editable=False)
    lease_token = models.UUIDField(null=True, blank=True)
    leased_until = models.DateTimeField(null=True, blank=True)
    scan_after_artisan_id = models.UUIDField(null=True, blank=True)

    class Meta:
        constraints = [models.CheckConstraint(condition=models.Q(currency="NGN"), name="payout_wallet_ngn_only")]


class PaymentReceiptEmail(models.Model):
    """Durable, idempotent customer/payer receipt delivery record.

    Exactly one verified transaction is attached: either a booking/add-on escrow
    payment or a paid promotion payment. The receipt payload and recipient are
    snapshots taken at the point where provider verification succeeds.
    """

    class Status(models.TextChoices):
        PENDING = "PENDING", "Pending"
        SENDING = "SENDING", "Sending"
        SENT = "SENT", "Sent"
        FAILED = "FAILED", "Failed"
        SKIPPED = "SKIPPED", "Skipped"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    escrow_payment = models.OneToOneField(
        "payments.EscrowPayment",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="customer_receipt_email",
    )
    promotion_payment = models.OneToOneField(
        "promotions.PromotionPayment",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="payer_receipt_email",
    )
    receipt_number = models.CharField(max_length=48, unique=True)
    recipient_email = models.EmailField(blank=True)
    recipient_name = models.CharField(max_length=160, blank=True)
    subject = models.CharField(max_length=255)
    receipt_data = models.JSONField(default=dict, blank=True)
    status = models.CharField(
        max_length=12,
        choices=Status.choices,
        default=Status.PENDING,
        db_index=True,
    )
    attempt_count = models.PositiveSmallIntegerField(default=0)
    last_attempt_at = models.DateTimeField(null=True, blank=True)
    next_attempt_at = models.DateTimeField(null=True, blank=True, db_index=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    last_error = models.CharField(max_length=240, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(escrow_payment__isnull=False, promotion_payment__isnull=True)
                    | models.Q(escrow_payment__isnull=True, promotion_payment__isnull=False)
                ),
                name="payment_receipt_exactly_one_source",
            ),
        ]
        indexes = [
            models.Index(fields=["status", "created_at"], name="payment_receipt_status_idx"),
        ]

    def __str__(self):
        return f"{self.receipt_number} · {self.status}"
