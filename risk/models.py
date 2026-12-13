import uuid
from decimal import Decimal

from django.conf import settings
from django.db import models
from django.db.models import Q


class CustomerRiskProfile(models.Model):
    LEVEL_CHOICES = [
        ("NORMAL", "Normal"),
        ("WARNING", "Warning"),
        ("REVIEW", "Review"),
        ("SUSPENDED", "Suspended"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    customer = models.OneToOneField(
        "home.CustomerProfile",
        on_delete=models.CASCADE,
        related_name="risk_profile",
    )
    # Points earned from qualifying customer-initiated payment and booking
    # cancellations in the rolling window. Half-points are preserved.
    event_points = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal("0.00"))
    # Signed correction applied by customer support / an administrator after an
    # appeal. It survives every recomputation, so an adjustment can never be
    # silently wiped by the next cancellation (or by any page read).
    manual_adjustment_points = models.DecimalField(max_digits=6, decimal_places=2, default=Decimal("0.00"))
    # Effective score, event_points + manual_adjustment_points clamped to 0..5.
    cancellation_points = models.DecimalField(max_digits=4, decimal_places=2, default=Decimal("0.00"))
    cancellation_count = models.PositiveIntegerField(default=0)
    eligible_booking_count = models.PositiveIntegerField(default=0)
    weighted_cancellation_rate = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=0,
    )
    risk_level = models.CharField(
        max_length=10,
        choices=LEVEL_CHOICES,
        default="NORMAL",
    )
    last_evaluated_at = models.DateTimeField(null=True, blank=True)
    suspended_at = models.DateTimeField(null=True, blank=True)
    suspension_reason = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            models.Index(fields=["risk_level", "updated_at"], name="risk_level_updated_idx"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=Q(cancellation_points__gte=0) & Q(cancellation_points__lte=5),
                name="risk_score_0_5",
            ),
            models.CheckConstraint(
                condition=Q(weighted_cancellation_rate__gte=0) & Q(weighted_cancellation_rate__lte=100),
                name="risk_rate_0_100",
            ),
        ]

    def __str__(self):
        return f"{self.customer.user.email} cancellation risk {self.cancellation_points}/5"


class CustomerPaymentCancellationEvent(models.Model):
    """One qualifying customer-initiated payment cancellation.

    The OneToOne on the payment is the duplicate guard: a repeated request, a
    page refresh, a network retry, a webhook replay or a retried background task
    can never add a second point for the same transaction, because the database
    row cannot exist twice.

    Payment cancellations retain their 1.00-point weight. Customer booking
    cancellations are recorded separately and contribute 0.50 points.
    """

    class Initiator(models.TextChoices):
        CUSTOMER = "CUSTOMER", "Customer"
        ARTISAN = "ARTISAN", "Artisan"
        ADMIN = "ADMIN", "Administrator"
        PROVIDER = "PROVIDER", "Payment provider"
        SYSTEM = "SYSTEM", "System"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    customer = models.ForeignKey(
        "home.CustomerProfile",
        on_delete=models.PROTECT,
        related_name="payment_cancellation_events",
    )
    payment = models.OneToOneField(
        "payments.EscrowPayment",
        on_delete=models.PROTECT,
        related_name="customer_cancellation_event",
    )
    booking = models.ForeignKey(
        "booking.Booking",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="customer_payment_cancellations",
    )
    payment_reference = models.CharField(max_length=150, blank=True)
    reason_code = models.CharField(max_length=50, blank=True)
    reason_text = models.TextField(blank=True)
    points = models.PositiveSmallIntegerField(default=1)
    initiated_by = models.CharField(
        max_length=20, choices=Initiator.choices, default=Initiator.CUSTOMER
    )
    occurred_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-occurred_at"]
        indexes = [
            models.Index(
                fields=["customer", "-occurred_at"],
                name="risk_pay_cancel_customer_idx",
            ),
        ]
        constraints = [
            models.CheckConstraint(
                condition=Q(points__gte=0) & Q(points__lte=5),
                name="pay_cancel_points_0_5",
            ),
        ]

    def __str__(self):
        return f"Payment cancellation {self.payment_reference} {self.points}/5"


class CustomerRiskAdjustment(models.Model):
    """A manual, audited change to a customer's risk score.

    Written by customer support or an administrator, never by the customer. The
    original payment cancellation history is never touched by an adjustment.
    """

    class Action(models.TextChoices):
        ADD = "ADD", "Add a risk point"
        REMOVE = "REMOVE", "Remove a risk point"
        SET = "SET", "Set the risk score"
        RESET = "RESET", "Reset the risk score"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    customer = models.ForeignKey(
        "home.CustomerProfile",
        on_delete=models.PROTECT,
        related_name="risk_adjustments",
    )
    action = models.CharField(max_length=10, choices=Action.choices)
    # Effective score before and after, so the audit row is self-contained even
    # if the underlying events are later purged.
    previous_points = models.DecimalField(max_digits=4, decimal_places=2)
    new_points = models.DecimalField(max_digits=4, decimal_places=2)
    delta = models.DecimalField(max_digits=5, decimal_places=2)
    reason = models.TextField()
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="customer_risk_adjustments",
    )
    support_case = models.ForeignKey(
        "support.SupportCase",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="risk_adjustments",
    )
    payment_event = models.ForeignKey(
        CustomerPaymentCancellationEvent,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="adjustments",
    )
    notify_customer = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(
                fields=["customer", "-created_at"],
                name="risk_adjustment_customer_idx",
            ),
            models.Index(fields=["actor", "-created_at"], name="risk_adjustment_actor_idx"),
        ]

    def __str__(self):
        return f"{self.customer_id} {self.previous_points}→{self.new_points} ({self.action})"


class CustomerCancellationEvent(models.Model):
    """One immutable booking-cancellation event with explicit initiator attribution.

    Only customer-initiated booking cancellations score 0.5. Events initiated by
    artisans, administrators, or the platform are retained for audit but score
    zero. UNKNOWN is deliberately unscored rather than guessed from old records.
    """

    class Initiator(models.TextChoices):
        CUSTOMER = "CUSTOMER", "Customer"
        ARTISAN = "ARTISAN", "Artisan"
        ADMIN = "ADMIN", "Administrator"
        SYSTEM = "SYSTEM", "Platform/system"
        UNKNOWN = "UNKNOWN", "Unknown legacy attribution"
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    customer = models.ForeignKey(
        "home.CustomerProfile",
        on_delete=models.PROTECT,
        related_name="cancellation_events",
    )
    booking = models.OneToOneField(
        "booking.Booking",
        on_delete=models.PROTECT,
        related_name="customer_cancellation_event",
    )
    reason_code = models.CharField(max_length=50)
    reason_text = models.TextField(blank=True)
    severity = models.PositiveSmallIntegerField(default=0)
    points = models.DecimalField(max_digits=4, decimal_places=2, default=Decimal("0.00"))
    initiated_by = models.CharField(max_length=20, choices=Initiator.choices, default=Initiator.UNKNOWN)
    customer_attributable = models.BooleanField(default=False)
    requires_review = models.BooleanField(default=False)
    ip_hash = models.CharField(max_length=64, blank=True)
    occurred_at = models.DateTimeField(auto_now_add=True)
    scheduled_time_start = models.DateTimeField()

    class Meta:
        indexes = [
            models.Index(fields=["customer", "occurred_at"], name="cancel_customer_time_idx"),
            models.Index(fields=["ip_hash", "occurred_at"], name="cancel_ip_time_idx"),
            models.Index(fields=["reason_code", "occurred_at"], name="cancel_reason_time_idx"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=Q(severity__gte=0) & Q(severity__lte=5),
                name="cancel_severity_0_5",
            ),
            models.CheckConstraint(
                condition=Q(points__gte=0) & Q(points__lte=5),
                name="cancel_points_0_5",
            ),
        ]

    def __str__(self):
        return f"Cancellation {self.booking_id} {self.points}/5"


class CustomerNetworkObservation(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    customer = models.ForeignKey(
        "home.CustomerProfile",
        on_delete=models.PROTECT,
        related_name="network_observations",
    )
    ip_hash = models.CharField(max_length=64)
    observation_type = models.CharField(max_length=30, default="ACTIVITY")
    first_seen_at = models.DateTimeField(auto_now_add=True)
    last_seen_at = models.DateTimeField(auto_now=True)
    observation_count = models.PositiveIntegerField(default=1)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["customer", "ip_hash"],
                name="unique_customer_ip_observation",
            )
        ]
        indexes = [
            models.Index(fields=["ip_hash", "last_seen_at"], name="network_ip_last_seen_idx"),
            models.Index(fields=["customer", "last_seen_at"], name="network_customer_last_seen_idx"),
        ]

    def __str__(self):
        return f"{self.customer.user.email} {self.ip_hash[:10]}"


class CustomerNetworkBlock(models.Model):
    SCOPE_CHOICES = [
        ("AUTH_BOOKING", "Authentication and booking"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    ip_hash = models.CharField(max_length=64, unique=True)
    scope = models.CharField(max_length=20, choices=SCOPE_CHOICES, default="AUTH_BOOKING")
    reason = models.CharField(max_length=255)
    confidence = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    block_count = models.PositiveIntegerField(default=1)
    blocked_until = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            models.Index(fields=["ip_hash", "blocked_until"], name="network_block_active_idx"),
            models.Index(fields=["blocked_until"], name="network_block_expiry_idx"),
        ]

    def __str__(self):
        return f"Network block {self.ip_hash[:10]} until {self.blocked_until.isoformat()}"
