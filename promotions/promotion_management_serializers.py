from datetime import datetime
from decimal import Decimal

from django.urls import reverse, NoReverseMatch
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from home.models import Institution, Locations
from services.geography import canonical_state, canonical_location
from .models import PromotionCampaign, PromotionPayment, PromotionPlan, PromotionInventory, PromotionCampaignAction, PromotionInventoryTypeConfig, PromotionTargetPriceOverride


def _promotion_performance_counts(obj):
    impressions = getattr(obj, "performance_impressions", None)
    visits = getattr(obj, "performance_profile_visits", None)
    if impressions is None or visits is None or not (impressions or visits):
        return None, None
    return int(impressions), int(visits)


class PromotionApplicantActionSummarySerializer(serializers.Serializer):
    action = serializers.CharField()
    status_before = serializers.CharField()
    status_after = serializers.CharField()
    reason = serializers.CharField()
    created_at = serializers.DateTimeField()


class PromotionSupportCaseSummarySerializer(serializers.Serializer):
    id = serializers.IntegerField()
    reference = serializers.CharField()
    subject = serializers.CharField()
    status = serializers.CharField()
    created_at = serializers.DateTimeField()


class PromotionCampaignAdminActionSummarySerializer(serializers.Serializer):
    id = serializers.CharField()
    action = serializers.CharField()
    action_label = serializers.CharField()
    status_before = serializers.CharField()
    status_after = serializers.CharField()
    reason = serializers.CharField()
    evidence_summary = serializers.CharField(allow_blank=True)
    support_case_id = serializers.IntegerField(allow_null=True)
    actor_name = serializers.CharField()
    created_at = serializers.DateTimeField()
    metadata = serializers.JSONField()


class PromotionOfferSerializer(serializers.Serializer):
    application_id = serializers.UUIDField()
    promotion_type = serializers.CharField()
    promotion_type_label = serializers.CharField()
    target = serializers.DictField()
    plan_name = serializers.CharField()
    price = serializers.DecimalField(max_digits=12, decimal_places=2)
    price_kobo = serializers.IntegerField()
    price_source = serializers.ChoiceField(choices=["GENERAL_PLAN", "TARGET_OVERRIDE", "SNAPSHOT"])
    currency = serializers.CharField()
    duration_days = serializers.IntegerField()
    terms_text = serializers.CharField(allow_blank=True)
    terms_version = serializers.IntegerField()
    terms_changed = serializers.BooleanField()
    availability = serializers.CharField()
    availability_reason = serializers.CharField(allow_blank=True)
    capacity = serializers.IntegerField()
    paid_campaigns_in_inventory = serializers.IntegerField()
    earliest_start_at = serializers.DateTimeField(allow_null=True)
    estimated_wait = serializers.CharField()
    schedule_note = serializers.CharField()
    quote_token = serializers.CharField()
    quote_expires_in_seconds = serializers.IntegerField()


class PromotionCheckoutSerializer(serializers.Serializer):
    quote_token = serializers.CharField(max_length=4000)
    accepted_terms = serializers.BooleanField()
    accepted_terms_version = serializers.IntegerField(min_value=1)


class PromotionPaymentApplicantSerializer(serializers.ModelSerializer):
    amount = serializers.SerializerMethodField()
    status_label = serializers.CharField(source="get_status_display", read_only=True)
    failure_reason = serializers.SerializerMethodField()
    initialization_stage = serializers.SerializerMethodField()
    receipt = serializers.SerializerMethodField()
    transaction_proof = serializers.SerializerMethodField()

    class Meta:
        model = PromotionPayment
        fields = [
            "id", "reference", "amount", "currency", "status", "status_label",
            "authorization_url", "provider_reference", "provider_transaction_id",
            "provider_status", "verified_at", "expires_at", "failure_reason",
            "initialization_stage", "initialization_dispatch_attempts",
            "initialization_dispatched_at", "initialization_worker_received_at",
            "initialization_worker_finished_at", "receipt", "transaction_proof", "created_at",
        ]
        read_only_fields = fields

    def get_amount(self, obj) -> str:
        return str(Decimal(obj.amount_kobo) / Decimal(100))

    def get_initialization_stage(self, obj) -> str:
        if obj.status != PromotionPayment.Status.INITIALIZATION_PENDING:
            return obj.status
        if obj.initialization_reconciliation_required:
            return "RECONCILIATION"
        if obj.initialization_worker_received_at and not obj.initialization_worker_finished_at:
            return "WORKER_RUNNING"
        if obj.initialization_worker_received_at and obj.initialization_worker_finished_at:
            return "RECONCILIATION"
        if obj.initialization_dispatch_error:
            return "DISPATCH_FAILED"
        if obj.initialization_dispatched_at:
            return "TASK_QUEUED"
        if obj.initialization_dispatch_started_at:
            return "DISPATCHING"
        return "NOT_DISPATCHED"

    def get_receipt(self, obj) -> dict:
        request = self.context.get("request")
        if not request or not getattr(request, "user", None) or obj.campaign.artisan.user_id != request.user.id:
            return {"available": False}
        from payments.receipts import build_promotion_receipt
        return build_promotion_receipt(obj, viewer="artisan")

    def get_transaction_proof(self, obj) -> dict:
        request = self.context.get("request")
        verified = obj.verified_at is not None and obj.status in {
            PromotionPayment.Status.VERIFIED,
            PromotionPayment.Status.REFUND_PENDING,
            PromotionPayment.Status.PARTIALLY_REFUNDED,
            PromotionPayment.Status.REFUNDED,
        }
        if not request or not getattr(request, "user", None) or obj.campaign.artisan.user_id != request.user.id or not verified:
            return {"verified": False}
        return {
            "verified": True,
            "provider": "Flutterwave",
            "platform_reference": obj.reference,
            "provider_reference": obj.provider_reference or "",
            "provider_transaction_id": obj.provider_transaction_id or "",
            "provider_status": obj.provider_status or "",
            "amount": str(Decimal(obj.amount_kobo) / Decimal(100)),
            "currency": obj.currency,
            "verified_at": obj.verified_at.isoformat(),
        }

    def get_failure_reason(self, obj) -> str | None:
        if obj.status == PromotionPayment.Status.REVIEW_REQUIRED:
            return "This payment needs a manual check. Please contact support before making another payment."
        if obj.status == PromotionPayment.Status.FAILED:
            return "The payment could not be confirmed. If money was deducted, contact support before trying again."
        return None


class PromotionCampaignApplicantSerializer(serializers.ModelSerializer):
    promotion_type_label = serializers.CharField(source="application.get_promotion_type_display", read_only=True)
    status_label = serializers.CharField(source="get_status_display", read_only=True)
    target_label = serializers.CharField(source="inventory.target_label", read_only=True)
    price = serializers.SerializerMethodField()
    payment_history = PromotionPaymentApplicantSerializer(source="payments", many=True, read_only=True)
    latest_payment = serializers.SerializerMethodField()
    queue_position = serializers.SerializerMethodField()
    estimated_start_at = serializers.SerializerMethodField()
    actions = serializers.SerializerMethodField()
    impressions = serializers.SerializerMethodField()
    profile_clicks = serializers.SerializerMethodField()
    profile_visits = serializers.SerializerMethodField()
    performance_data_available = serializers.SerializerMethodField()
    profile_visit_rate_percent = serializers.SerializerMethodField()

    class Meta:
        model = PromotionCampaign
        fields = [
            "id", "application", "promotion_type", "promotion_type_label", "target_snapshot", "target_label",
            "plan_name_snapshot", "price", "currency", "duration_days", "terms_snapshot", "status", "status_label",
            "payment_verified_at", "scheduled_start_at", "estimated_start_at", "started_at", "expires_at",
            "paused_at", "remaining_duration_seconds", "ended_at", "last_action_reason", "queue_position",
            "payment_history", "latest_payment", "impressions", "profile_clicks", "profile_visits",
            "performance_data_available", "profile_visit_rate_percent", "enquiries", "actions", "created_at", "updated_at",
        ]
        read_only_fields = fields

    def get_price(self, obj) -> str:
        return str(Decimal(obj.price_kobo) / Decimal(100))

    def get_impressions(self, obj) -> int | None:
        return _promotion_performance_counts(obj)[0]

    def get_profile_clicks(self, obj) -> int | None:
        return _promotion_performance_counts(obj)[1]

    def get_profile_visits(self, obj) -> int | None:
        return _promotion_performance_counts(obj)[1]

    def get_performance_data_available(self, obj) -> bool:
        return _promotion_performance_counts(obj)[0] is not None

    def get_profile_visit_rate_percent(self, obj) -> float | None:
        impressions, visits = _promotion_performance_counts(obj)
        if impressions is None or visits is None or not impressions:
            return None
        return round((visits / impressions) * 100, 2)

    @extend_schema_field(PromotionPaymentApplicantSerializer(allow_null=True))
    def get_latest_payment(self, obj):
        payment = getattr(obj, "latest_payment_obj", None)
        if payment is None:
            return None
        return PromotionPaymentApplicantSerializer(payment, context=self.context).data

    def get_queue_position(self, obj) -> int | None:
        positions = self.context.get("queue_positions", {})
        return positions.get(str(obj.pk))

    def get_estimated_start_at(self, obj) -> datetime | None:
        if obj.scheduled_start_at:
            return obj.scheduled_start_at
        estimates = self.context.get("estimated_starts", {})
        return estimates.get(str(obj.pk))

    @extend_schema_field(PromotionApplicantActionSummarySerializer(many=True))
    def get_actions(self, obj):
        actions = getattr(obj, "prefetched_campaign_actions", None)
        if actions is None:
            actions = obj.actions.all()[:30]
        return [
            {
                "action": item.action,
                "status_before": item.status_before,
                "status_after": item.status_after,
                "reason": item.reason,
                "created_at": item.created_at,
            }
            for item in actions
        ]


class PromotionHomepageArtisanSerializer(serializers.ModelSerializer):
    campaign_id = serializers.UUIDField(source="id", read_only=True)
    artisan_id = serializers.UUIDField(read_only=True)
    name = serializers.SerializerMethodField()
    business_name = serializers.CharField(source="artisan.business_name", read_only=True)
    description = serializers.CharField(source="artisan.bio", read_only=True)
    promotion_description = serializers.CharField(source="description_snapshot", read_only=True)
    profile_photo_url = serializers.SerializerMethodField()
    average_rating = serializers.DecimalField(source="artisan.average_rating", max_digits=3, decimal_places=2, read_only=True)
    review_count = serializers.SerializerMethodField()
    completed_services_count = serializers.SerializerMethodField()
    artisan_url = serializers.SerializerMethodField()
    target = serializers.JSONField(source="target_snapshot", read_only=True)
    services = serializers.JSONField(source="services_snapshot", read_only=True)

    class Meta:
        model = PromotionCampaign
        fields = ["campaign_id", "artisan_id", "name", "business_name", "description", "promotion_description", "profile_photo_url", "average_rating", "review_count", "completed_services_count", "artisan_url", "promotion_type", "target", "services", "started_at", "expires_at"]
        read_only_fields = fields

    def get_name(self, obj) -> str:
        return obj.artisan.user.get_full_name()

    def get_review_count(self, obj) -> int:
        return obj.artisan.reviews_received.count()

    def get_completed_services_count(self, obj) -> int:
        counts = self.context.get("completed_services_by_artisan")
        if counts is not None:
            return int(counts.get(obj.artisan_id, 0) or 0)
        from profiles.performance import artisan_booking_performance
        return int(artisan_booking_performance(obj.artisan)["completed_count"] or 0)

    def get_profile_photo_url(self, obj) -> str:
        photo = obj.artisan.profile_photo
        if not photo:
            return ""
        try:
            url = photo.url
        except (ValueError, OSError):
            return ""
        request = self.context.get("request")
        return request.build_absolute_uri(url) if request else url

    def get_artisan_url(self, obj) -> str:
        try:
            return reverse("artisan-detail", args=[obj.artisan_id])
        except NoReverseMatch:
            return f"/discover/artisans/{obj.artisan_id}/"


class PromotionPlanAdminSerializer(serializers.ModelSerializer):
    price = serializers.SerializerMethodField()
    updated_by_name = serializers.SerializerMethodField()

    class Meta:
        model = PromotionPlan
        fields = ["id", "promotion_type", "name", "is_enabled", "price", "price_kobo", "currency", "duration_days", "refund_policy", "terms_text", "version", "updated_at", "updated_by", "updated_by_name"]
        read_only_fields = ["id", "currency", "version", "updated_at", "updated_by", "updated_by_name"]

    def get_price(self, obj) -> str:
        return str(Decimal(obj.price_kobo) / Decimal(100))

    def get_updated_by_name(self, obj) -> str:
        if not obj.updated_by_id:
            return ""
        return obj.updated_by.get_full_name() or obj.updated_by.email


class PromotionPlanUpdateSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=120, required=False)
    is_enabled = serializers.BooleanField(required=False)
    price = serializers.DecimalField(max_digits=12, decimal_places=2, required=False, min_value=Decimal("0.00"))
    duration_days = serializers.IntegerField(required=False, min_value=1, max_value=365)
    refund_policy = serializers.ChoiceField(choices=PromotionPlan.RefundPolicy.choices, required=False)
    terms_text = serializers.CharField(required=False, max_length=10000, allow_blank=True)
    reason = serializers.CharField(required=False, max_length=1000, allow_blank=True, trim_whitespace=True)

    def validate(self, attrs):
        instance = self.instance
        price = attrs.get("price", Decimal(instance.price_kobo) / Decimal(100) if instance else Decimal("0"))
        enabled = attrs.get("is_enabled", instance.is_enabled if instance else False)
        terms = attrs.get("terms_text", instance.terms_text if instance else "")
        if price != price.to_integral_value():
            raise serializers.ValidationError({"price": "The current Flutterwave promotion checkout supports whole-NGN amounts only."})
        if enabled and (price <= 0 or len(terms.strip()) < 20):
            raise serializers.ValidationError({"is_enabled": "An enabled plan needs a positive whole-NGN price and at least 20 characters of customer-facing terms."})
        return attrs


class PromotionInventorySerializer(serializers.ModelSerializer):
    active_count = serializers.IntegerField(read_only=True)
    scheduled_count = serializers.IntegerField(read_only=True)
    queued_count = serializers.IntegerField(read_only=True)
    remaining_capacity = serializers.SerializerMethodField()

    class Meta:
        model = PromotionInventory
        fields = ["id", "promotion_type", "target_key", "target_label", "capacity", "active_count", "scheduled_count", "queued_count", "remaining_capacity", "updated_at"]
        read_only_fields = ["id", "promotion_type", "target_key", "target_label", "active_count", "scheduled_count", "queued_count", "remaining_capacity", "updated_at"]

    def get_remaining_capacity(self, obj) -> int:
        return max(int(obj.capacity) - int(getattr(obj, "active_count", 0)), 0)


class PromotionInventoryCapacitySerializer(serializers.Serializer):
    capacity = serializers.IntegerField(min_value=0, max_value=1000)
    reason = serializers.CharField(required=False, max_length=1000, allow_blank=True, trim_whitespace=True)


class PromotionInventoryCreateSerializer(serializers.Serializer):
    """Create one inventory only from an existing canonical marketplace target."""

    promotion_type = serializers.ChoiceField(choices=PromotionPlan._meta.get_field("promotion_type").choices)
    institution_id = serializers.PrimaryKeyRelatedField(
        source="institution",
        queryset=Institution.objects.filter(is_active=True),
        required=False,
        allow_null=True,
    )
    area_location_id = serializers.PrimaryKeyRelatedField(
        source="area_location",
        queryset=Locations.objects.all(),
        required=False,
        allow_null=True,
    )
    state_country = serializers.CharField(max_length=100, required=False, allow_blank=True, trim_whitespace=True)
    state_name = serializers.CharField(max_length=100, required=False, allow_blank=True, trim_whitespace=True)
    capacity = serializers.IntegerField(min_value=0, max_value=1000)
    reason = serializers.CharField(required=False, max_length=1000, allow_blank=True, trim_whitespace=True)

    def validate(self, attrs):
        promotion_type = attrs["promotion_type"]
        institution = attrs.get("institution")
        area_location = attrs.get("area_location")
        country = attrs.get("state_country", "").strip()
        state = attrs.get("state_name", "").strip()
        errors = {}

        if promotion_type == "INSTITUTION":
            if institution is None:
                errors["institution_id"] = "Select an active institution from the supported catalogue."
            if area_location is not None or country or state:
                errors["target"] = "Institution inventory accepts only an institution target."
        elif promotion_type == "AREA":
            if area_location is None:
                errors["area_location_id"] = "Select a supported area or locality."
            if institution is not None or country or state:
                errors["target"] = "Area inventory accepts only a supported area target."
        elif promotion_type == "STATE":
            if not country:
                errors["state_country"] = "Select a country from the supported location catalogue."
            if not state:
                errors["state_name"] = "Select a state from the supported location catalogue."
            if institution is not None or area_location is not None:
                errors["target"] = "State inventory accepts only a country and state target."
            if country and state:
                canonical = canonical_state(country, state)
                if canonical is None:
                    errors["state_name"] = "Select a country and state pair that exists in the canonical geographical catalogue."
                else:
                    attrs["state_country"] = canonical["country"]
                    attrs["state_name"] = canonical["state"]
        elif promotion_type == "HOMEPAGE":
            if institution is not None or area_location is not None or country or state:
                errors["target"] = "Homepage Feature does not use a geographical target."

        if errors:
            raise serializers.ValidationError(errors)
        return attrs


class PromotionCampaignManagementSerializer(serializers.ModelSerializer):
    artisan_name = serializers.SerializerMethodField()
    artisan_email = serializers.EmailField(source="artisan.user.email", read_only=True)
    target_label = serializers.CharField(source="inventory.target_label", read_only=True)
    payment_reference = serializers.CharField(source="verified_payment.reference", read_only=True, allow_null=True)
    price = serializers.SerializerMethodField()
    support_cases = serializers.SerializerMethodField()
    actions = serializers.SerializerMethodField()
    status_label = serializers.CharField(source="get_status_display", read_only=True)
    impressions = serializers.SerializerMethodField()
    profile_clicks = serializers.SerializerMethodField()
    profile_visits = serializers.SerializerMethodField()
    performance_data_available = serializers.SerializerMethodField()
    profile_visit_rate_percent = serializers.SerializerMethodField()

    class Meta:
        model = PromotionCampaign
        fields = ["id", "application", "artisan", "artisan_name", "artisan_email", "promotion_type", "target_label", "plan_name_snapshot", "price", "currency", "status", "status_label", "payment_reference", "payment_verified_at", "scheduled_start_at", "started_at", "expires_at", "paused_at", "last_action_reason", "impressions", "profile_clicks", "profile_visits", "performance_data_available", "profile_visit_rate_percent", "enquiries", "support_cases", "actions", "created_at"]
        read_only_fields = fields

    @extend_schema_field(PromotionCampaignAdminActionSummarySerializer(many=True))
    def get_actions(self, obj):
        actions = getattr(obj, "prefetched_campaign_actions", None)
        if actions is None:
            actions = obj.actions.select_related("actor").order_by("-created_at", "-id")[:30]
        return [
            {
                "id": str(action.pk),
                "action": action.action,
                "action_label": action.get_action_display(),
                "status_before": action.status_before,
                "status_after": action.status_after,
                "reason": action.reason,
                "evidence_summary": action.evidence_summary,
                "support_case_id": action.support_case_id,
                "actor_name": action.actor_name_snapshot or (
                    (action.actor.get_full_name() or action.actor.email) if action.actor_id else "System"
                ),
                "created_at": action.created_at,
                "metadata": action.metadata,
            }
            for action in actions
        ]

    @extend_schema_field(PromotionSupportCaseSummarySerializer(many=True))
    def get_support_cases(self, obj):
        cases = getattr(obj, "prefetched_support_cases", None)
        if cases is None:
            cases = obj.support_cases.all().order_by("-created_at")[:30]
        return [
            {"id": case.pk, "reference": case.reference, "subject": case.subject, "status": case.status, "created_at": case.created_at}
            for case in cases
        ]

    def get_artisan_name(self, obj) -> str:
        return obj.artisan.user.get_full_name() or obj.artisan.user.email

    def get_price(self, obj) -> str:
        return str(Decimal(obj.price_kobo) / Decimal(100))

    def get_impressions(self, obj) -> int | None:
        return _promotion_performance_counts(obj)[0]

    def get_profile_clicks(self, obj) -> int | None:
        return _promotion_performance_counts(obj)[1]

    def get_profile_visits(self, obj) -> int | None:
        return _promotion_performance_counts(obj)[1]

    def get_performance_data_available(self, obj) -> bool:
        return _promotion_performance_counts(obj)[0] is not None

    def get_profile_visit_rate_percent(self, obj) -> float | None:
        impressions, visits = _promotion_performance_counts(obj)
        if impressions is None or visits is None or not impressions:
            return None
        return round((visits / impressions) * 100, 2)


class PromotionCampaignManagementDetailSerializer(PromotionCampaignManagementSerializer):
    """Detailed support/manager view of one campaign and its real transactions."""

    target_snapshot = serializers.JSONField(read_only=True)
    inventory_id = serializers.UUIDField(read_only=True)
    duration_days = serializers.IntegerField(read_only=True)
    terms_snapshot = serializers.CharField(read_only=True)
    refund_policy_snapshot = serializers.CharField(read_only=True)
    application_status = serializers.CharField(source="application.status", read_only=True)
    application_submitted_at = serializers.DateTimeField(source="application.submitted_at", read_only=True)
    application_reviewed_at = serializers.DateTimeField(source="application.reviewed_at", read_only=True)
    payment_history = serializers.SerializerMethodField()

    class Meta(PromotionCampaignManagementSerializer.Meta):
        fields = PromotionCampaignManagementSerializer.Meta.fields + [
            "target_snapshot", "inventory_id", "duration_days", "terms_snapshot",
            "refund_policy_snapshot", "application_status", "application_submitted_at",
            "application_reviewed_at", "payment_history",
        ]
        read_only_fields = fields

    @extend_schema_field(serializers.ListField(child=serializers.JSONField()))
    def get_payment_history(self, obj):
        payments = getattr(obj, "prefetched_payments", None)
        if payments is None:
            payments = obj.payments.all().order_by("-created_at", "-id")[:20]
        from payments.receipts import build_promotion_receipt
        results = []
        for payment in payments:
            verified = bool(
                payment.verified_at
                and payment.status in {
                    PromotionPayment.Status.VERIFIED,
                    PromotionPayment.Status.REFUND_PENDING,
                    PromotionPayment.Status.PARTIALLY_REFUNDED,
                    PromotionPayment.Status.REFUNDED,
                }
            )
            results.append({
                "id": str(payment.pk),
                "reference": payment.reference,
                "amount": str(Decimal(payment.amount_kobo) / Decimal(100)),
                "currency": payment.currency,
                "status": payment.status,
                "status_label": payment.get_status_display(),
                "provider_reference": payment.provider_reference or "",
                "provider_transaction_id": payment.provider_transaction_id or "",
                "provider_status": payment.provider_status or "",
                "verified_at": payment.verified_at,
                "expires_at": payment.expires_at,
                "created_at": payment.created_at,
                "receipt": build_promotion_receipt(payment, viewer="support") if verified else {"available": False},
                "transaction_proof": ({
                    "verified": True,
                    "provider": "Flutterwave",
                    "platform_reference": payment.reference,
                    "provider_reference": payment.provider_reference or "",
                    "provider_transaction_id": payment.provider_transaction_id or "",
                    "provider_status": payment.provider_status or "",
                    "amount": str(Decimal(payment.amount_kobo) / Decimal(100)),
                    "currency": payment.currency,
                    "verified_at": payment.verified_at.isoformat(),
                } if verified else {"verified": False}),
            })
        return results


class PromotionCampaignActionSerializer(serializers.Serializer):
    action = serializers.ChoiceField(choices=["PAUSE", "SUSPEND", "RESTORE", "REVOKE"])
    support_case_id = serializers.IntegerField(min_value=1)
    reason = serializers.CharField(min_length=10, max_length=2000, trim_whitespace=True)
    evidence_summary = serializers.CharField(required=False, max_length=5000, allow_blank=True)
    confirmed_violation = serializers.BooleanField(required=False, default=False)

    def validate(self, attrs):
        if attrs["action"] == "REVOKE" and attrs.get("confirmed_violation") and len(attrs.get("evidence_summary", "").strip()) < 20:
            raise serializers.ValidationError({"evidence_summary": "Summarize the reviewed evidence; a complaint alone is not proof."})
        return attrs


class PromotionInventoryTypeConfigSerializer(serializers.ModelSerializer):
    eligible_targets = serializers.IntegerField(read_only=True)
    theoretical_capacity = serializers.IntegerField(read_only=True)
    reserved_capacity = serializers.IntegerField(read_only=True)
    remaining_capacity = serializers.IntegerField(read_only=True)
    class Meta:
        model = PromotionInventoryTypeConfig
        fields = ["id", "promotion_type", "capacity_per_target", "is_active", "eligible_targets", "theoretical_capacity", "reserved_capacity", "remaining_capacity", "updated_at"]
        read_only_fields = ["id", "promotion_type", "eligible_targets", "theoretical_capacity", "reserved_capacity", "remaining_capacity", "updated_at"]

class PromotionInventoryTypeConfigUpdateSerializer(serializers.Serializer):
    promotion_type = serializers.ChoiceField(choices=[("INSTITUTION", "Institution"), ("AREA", "Area"), ("STATE", "State")])
    capacity_per_target = serializers.IntegerField(min_value=0, max_value=1000)
    is_active = serializers.BooleanField(required=False, default=True)
    reason = serializers.CharField(required=False, max_length=1000, allow_blank=True)

class PromotionTargetPriceOverrideSerializer(serializers.ModelSerializer):
    price = serializers.SerializerMethodField()
    target_label = serializers.SerializerMethodField()
    class Meta:
        model = PromotionTargetPriceOverride
        fields = ["id", "promotion_type", "target_key", "target_label", "price_kobo", "price", "currency", "updated_at"]
        read_only_fields = fields
    def get_price(self, obj):
        return str(Decimal(obj.price_kobo) / Decimal(100))
    def get_target_label(self, obj):
        if obj.institution_id:
            return str(obj.institution)
        if obj.area_location_id:
            return str(obj.area_location)
        return f"{obj.state_name}, {obj.state_country}"

class PromotionTargetPriceOverrideWriteSerializer(serializers.Serializer):
    promotion_type = serializers.ChoiceField(choices=[("INSTITUTION", "Institution"), ("AREA", "Area"), ("STATE", "State")])
    institution_id = serializers.PrimaryKeyRelatedField(source="institution", queryset=Institution.objects.filter(is_active=True), required=False)
    area_location_id = serializers.PrimaryKeyRelatedField(source="area_location", queryset=Locations.objects.all(), required=False)
    state_country = serializers.CharField(max_length=100, required=False, allow_blank=True)
    state_name = serializers.CharField(max_length=100, required=False, allow_blank=True)
    price = serializers.DecimalField(max_digits=12, decimal_places=2, min_value=Decimal("0.01"))
    reason = serializers.CharField(required=False, max_length=1000, allow_blank=True)
    def validate(self, attrs):
        kind=attrs["promotion_type"]; inst=attrs.get("institution"); area=attrs.get("area_location")
        country=(attrs.get("state_country") or "").strip(); state=(attrs.get("state_name") or "").strip()
        if attrs["price"] != attrs["price"].to_integral_value():
            raise serializers.ValidationError({"price": "Promotion checkout currently supports whole-NGN amounts only."})
        if kind == "INSTITUTION" and (not inst or area or country or state):
            raise serializers.ValidationError({"target": "Select exactly one active institution."})
        if kind == "AREA":
            if not area or inst or country or state:
                raise serializers.ValidationError({"target": "Select exactly one canonical area."})
            if not canonical_location(area.country, area.state, area.area):
                raise serializers.ValidationError({"target": "The selected area is not in the canonical geographical catalogue."})
        if kind == "STATE":
            canonical=canonical_state(country, state) if country and state else None
            if not canonical or inst or area:
                raise serializers.ValidationError({"target": "Select a valid canonical country and state pair."})
            attrs["state_country"]=canonical["country"]; attrs["state_name"]=canonical["state"]
        return attrs
