from django.db import IntegrityError, transaction
from django.db.models import Q
from rest_framework import serializers

from booking.models import Booking, BookingAdditionalOrder
from notifications.events import notify_review_received
from conversations.events import record_booking_event
from core.services import create_audit_log

from .models import PlatformFeedback, Review

class ReviewSerializer(serializers.ModelSerializer):
    booking = serializers.PrimaryKeyRelatedField(queryset=Booking.objects.all())
    customer = serializers.PrimaryKeyRelatedField(read_only=True)
    artisan = serializers.PrimaryKeyRelatedField(read_only=True)

    class Meta:
        model = Review
        fields = ["id", "booking", "customer", "artisan", "rating", "comment"]
        read_only_fields = ["id", "customer", "artisan"]

    def validate(self, attrs):
        request = self.context["request"]
        booking = attrs["booking"]

        if booking.customer.user_id != request.user.id:
            raise serializers.ValidationError({"booking": "You can only review your own booking."})
        if booking.status != Booking.Status.COMPLETED:
            raise serializers.ValidationError({"booking": "A review can only be submitted for a completed booking."})
        comment = attrs.get("comment", "")
        if len(comment) > 5000:
            raise serializers.ValidationError({"comment": "Comment must be 5,000 characters or fewer."})
        if hasattr(booking, "review"):
            raise serializers.ValidationError({"booking": "This booking has already been reviewed."})
        return attrs

    @transaction.atomic
    def create(self, validated_data):
        request = self.context["request"]
        requested_booking = validated_data["booking"]
        booking = Booking.objects.select_for_update(of=("self",)).select_related("artisan__user", "customer").get(pk=requested_booking.pk)

        if booking.customer.user_id != request.user.id:
            raise serializers.ValidationError({"booking": "You can only review your own booking."})
        if booking.status != Booking.Status.COMPLETED:
            raise serializers.ValidationError({"booking": "A review can only be submitted for a completed booking."})
        if Review.objects.filter(booking=booking).exists():
            raise serializers.ValidationError({"booking": "This booking has already been reviewed."})

        try:
            with transaction.atomic():
                review = Review.objects.create(
                    booking=booking,
                    customer=request.user,
                    artisan=booking.artisan,
                    rating=validated_data["rating"],
                    comment=validated_data.get("comment", ""),
                )
                # This is the finalization gate: do not release escrow until the
                # required artisan rating is durably recorded.
                from django.utils import timezone
                from services.models import ServiceRequest
                booking.payout_eligible_at = timezone.now()
                booking.finalized_at = booking.finalized_at or timezone.now()
                booking.save(update_fields=["payout_eligible_at", "finalized_at", "updated_at"])
                service_request = ServiceRequest.objects.select_for_update().get(pk=booking.request_id)
                if service_request.status != ServiceRequest.Status.CLOSED:
                    service_request.status = ServiceRequest.Status.CLOSED
                    service_request.closed_at = timezone.now()
                    service_request.save(update_fields=["status", "closed_at", "updated_at"])
                from payments.models import EscrowPayment
                from payments.services import mark_payment_release_pending
                # Queue newly held payments and resume legacy RELEASE_PENDING
                # payments. The task and allocation checks are idempotent.
                payments = list(
                    EscrowPayment.objects.select_for_update(of=("self",))
                    .filter(
                        booking=booking,
                        status__in=[
                            EscrowPayment.Status.HELD,
                            EscrowPayment.Status.RELEASE_PENDING,
                        ],
                    )
                    .filter(
                        Q(addon_order__isnull=True)
                        | Q(addon_order__status=BookingAdditionalOrder.Status.APPROVED)
                    )
                    .order_by("created_at", "pk")
                )
                for payment in payments:
                    mark_payment_release_pending(payment.pk)
                    transaction.on_commit(
                        lambda payment_id=str(payment.pk): __import__(
                            "payments.tasks", fromlist=["release_artisan_payout"]
                        ).release_artisan_payout.delay(payment_id), robust=True
                    )
                # Resume any legacy READY payout batch paused before review.
                transaction.on_commit(
                    lambda booking_id=str(booking.pk): __import__(
                        "payments.payouts", fromlist=["resume_review_blocked_batches"]
                    ).resume_review_blocked_batches(booking_id),
                    robust=True,
                )
        except IntegrityError as exc:
            raise serializers.ValidationError({"booking": "This booking has already been reviewed."}) from exc

        create_audit_log(action="REVIEW_SUBMITTED", resource_type="Review", resource_id=str(review.id), actor=request.user, metadata={"booking_id": str(booking.id), "rating": review.rating})
        transaction.on_commit(
            lambda: record_booking_event(booking=booking, event_code="REVIEW_SUBMITTED", event_key=f"review:{review.id}:submitted", metadata={"booking_id": str(booking.id), "review_id": review.id, "rating": review.rating})
        )
        transaction.on_commit(
            lambda: notify_review_received(
                artisan_user=booking.artisan.user,
                booking=booking,
                rating=review.rating,
            )
        )
        return review


class PlatformFeedbackSerializer(serializers.ModelSerializer):
    """One improvement note from a user, about us rather than the artisan."""

    class Meta:
        model = PlatformFeedback
        fields = ["id", "note", "page", "created_at"]
        read_only_fields = ["id", "created_at"]

    def validate_note(self, value):
        text = str(value or "").strip()
        if not text:
            raise serializers.ValidationError("Write one thing we could do better.")
        if len(text) > 2000:
            raise serializers.ValidationError("Keep it under 2,000 characters.")
        return text

    def create(self, validated_data):
        validated_data["user"] = self.context["request"].user
        return super().create(validated_data)
