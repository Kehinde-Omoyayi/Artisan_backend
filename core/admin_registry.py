"""Safe fallback admin registration and project model inventory."""
import re

from django.apps import apps
from django.contrib import admin
from django.db import models

PROJECT_APP_LABELS = (
    "home", "services", "booking", "profiles", "payments", "notifications",
    "reviews", "support", "promotions", "risk", "conversations", "social_auth",
    "core", "manager", "catalogue",
)

SENSITIVE_NAME = re.compile(
    r"password|passwd|secret|token|otp|credential|api.?key|private.?key|"
    r"authorization|bearer|cvv|card.?number|account.?number(?:_encrypted)?|"
    r"(^|_)(nin|bvn|ssn|passport)(_|$)|identity(_name)?(_encrypted)?|"
    r"answer_hash|code_hash|session_key|signature|security_question|question_[123]|raw_payload|provider_payload|transfer_account|"
    r"verification_payload|provider_response|response_body|request_body|headers|"
    r"webhook_body|webhook_secret|payload$|receipt_data$|^args$",
    re.IGNORECASE,
)
READ_ONLY_MODELS = (
    {("home", n) for n in ("StaffSecurityProfile", "StaffSecurityChallenge", "StaffPasswordResetToken", "ManagerSnapshotSchedule", "ManagerAnalyticsSnapshot", "EmailDelivery")}
    | {("services", n) for n in ("ServiceRequest", "ArtisanRequestDismissal")}
    | {("booking", n) for n in ("Booking", "BookingAdditionalOrder", "BookingAdditionalOffer", "BookingStatusHistory")}
    | {("notifications", "InAppNotification")}
    | {("reviews", n) for n in ("Review", "PlatformFeedback", "ReviewManagement")}
    | {("payments", n) for n in ("EscrowPayment", "PaymentWebhookEvent", "PaymentBankTransfer", "PayoutWalletGate")}
    | {("support", n) for n in ("SupportCase", "SupportFinancialAction", "SupportCaseEvent", "SupportCaseReadReceipt", "SupportStaffAssignment", "SupportAccessGrant")}
    | {("promotions", n) for n in ("PromotionApplication", "PromotionApplicationRevision", "PromotionApplicationEvidence", "PromotionApplicationDecision", "PromotionPlan", "PromotionInventory", "PromotionInventoryTypeConfig", "PromotionTargetPriceOverride", "PromotionCampaign", "ArtisanMarketPick", "PromotionCampaignPerformanceDaily", "PromotionCampaignPerformanceEvent", "PromotionPayment", "PromotionCampaignAction")}
    | {("risk", n) for n in ("CustomerPaymentCancellationEvent", "CustomerRiskAdjustment", "CustomerCancellationEvent", "CustomerNetworkObservation", "CustomerNetworkBlock")}
    | {("conversations", n) for n in ("OfferMaterial", "MediaRelocation", "MediaPolicyIdentity", "OfferRevision", "MediaDerivative")}
    | {("social_auth", "SocialIdentity")}
    | {("core", n) for n in ("IdempotencyRecord", "AuditLog", "OutboxEvent")}
    | {("manager", n) for n in ("ManagerRole", "ManagerProfile", "ManagerLoginThrottle", "ManagerSession", "ManagerOTPChallenge", "StepUpGrant", "PlatformConfigVersion", "PlatformConfigLock", "ConfigChangeRequest", "AnalyticsEvent", "MetricAggregate", "OperationalSnapshot", "SnapshotIntervalSetting", "BackgroundJob", "Campaign", "CampaignDelivery", "SavedReport", "ExportArtifact", "RetentionPolicy", "DataSubjectRequest", "RiskReview", "ContactPreference", "CampaignAudienceSnapshot")}
)
DISPLAY_CANDIDATES = (
    "reference", "event_key", "event_id", "business_name", "name", "title", "status",
    "artisan", "customer", "service", "booking", "request", "payment", "priority", "subject",
    "payment_status", "verification_status", "profile_status", "promotion_type", "target_type",
    "case_type", "category", "channel", "provider", "event_type", "action", "purpose", "kind",
    "role", "amount_kobo", "total_amount_kobo", "service_amount_kobo", "price_kobo", "price_agreed",
    "amount", "currency", "capacity", "attempts", "attempt_count", "is_active", "is_enabled",
    "is_archived", "is_verified", "scheduled_time_start", "scheduled_for", "created_at", "updated_at",
    "verified_at", "sent_at", "completed_at",
)

# High-value operational models get an explicit, concise column order. Fields
# are checked against model metadata, so version-specific optional fields are
# simply omitted rather than causing an admin startup failure.
MODEL_DISPLAY_OVERRIDES = {
    ("booking", "Booking"): ("status", "artisan", "customer", "request", "scheduled_time_start", "price_agreed", "created_at"),
    ("booking", "BookingAdditionalOrder"): ("booking", "status", "created_at", "updated_at"),
    ("booking", "BookingAdditionalOffer"): ("order", "revision", "amount", "status", "created_at"),
    ("booking", "BookingStatusHistory"): ("booking", "status", "changed_by", "created_at"),
    ("payments", "EscrowPayment"): ("reference", "booking", "customer", "artisan", "total_amount_kobo", "status", "verified_at"),
    ("payments", "PaymentWebhookEvent"): ("provider", "event_key", "event_type", "received_at", "processed_at"),
    ("payments", "PaymentBankTransfer"): ("reference", "status", "amount_kobo", "created_at"),
    ("payments", "PayoutWalletGate"): ("currency", "leased_until", "scan_after_artisan_id"),
    ("notifications", "InAppNotification"): ("recipient", "event_key", "title", "read_at", "created_at"),
    ("reviews", "Review"): ("booking", "artisan", "customer", "rating", "created_at"),
    ("reviews", "PlatformFeedback"): ("page", "created_at"),
    ("reviews", "ReviewManagement"): ("review", "status", "assigned_to", "reviewed_at", "resolved_at"),
    ("support", "SupportCase"): ("reference", "case_type", "status", "priority", "subject", "created_at"),
    ("support", "SupportFinancialAction"): ("reference", "action_type", "status", "created_at"),
    ("support", "SupportCaseEvent"): ("case", "event_type", "actor", "created_at"),
    ("support", "SupportCaseReadReceipt"): ("case", "user", "read_at"),
    ("support", "SupportStaffAssignment"): ("case", "staff", "assigned_at", "released_at"),
    ("support", "SupportAccessGrant"): ("case", "status", "created_at", "code_expires_at", "session_expires_at"),
    ("promotions", "PromotionApplication"): ("artisan", "promotion_type", "status", "submitted_at", "created_at"),
    ("promotions", "PromotionPlan"): ("name", "promotion_type", "price_kobo", "is_active", "updated_at"),
    ("promotions", "PromotionInventory"): ("target_type", "target_label", "capacity", "reserved_count", "status", "updated_at"),
    ("promotions", "PromotionInventoryTypeConfig"): ("inventory_type", "capacity_per_target", "is_active", "updated_at"),
    ("promotions", "PromotionTargetPriceOverride"): ("inventory_type", "target_label", "price_kobo", "updated_at"),
    ("promotions", "PromotionCampaign"): ("artisan", "promotion_type", "status", "starts_at", "expires_at", "created_at"),
    ("promotions", "PromotionPayment"): ("reference", "amount_kobo", "currency", "status", "verified_at", "created_at"),
    ("core", "AuditLog"): ("request_id", "action", "resource_type", "resource_id", "created_at"),
    ("core", "OutboxEvent"): ("event_type", "event_key", "attempts", "available_at", "processed_at", "created_at"),
    ("core", "IdempotencyRecord"): ("operation", "key", "resource_type", "resource_id", "response_status", "created_at"),
    ("manager", "Campaign"): ("name", "title", "status", "scheduled_for", "sent_at", "created_at"),
    ("manager", "CampaignDelivery"): ("campaign", "user", "channel", "status", "sent_at", "created_at"),
}
SEARCH_CANDIDATES = (
    "reference", "event_key", "event_id", "business_name", "name", "title", "slug", "external_id",
    "provider_transaction_id", "provider_transfer_id", "request_id", "operation", "resource_type", "resource_id",
)


def sensitive_field(field):
    return bool(SENSITIVE_NAME.search(field.name)) or isinstance(field, models.FileField)


def model_field(model, name):
    try:
        return model._meta.get_field(name)
    except Exception:
        return None


def field_display_name(field):
    return field.attname if field.many_to_one else field.name


class SafeProjectModelAdmin(admin.ModelAdmin):
    """Permission-aware inspection defaults; does not grant permissions."""
    list_per_page = 50
    list_max_show_all = 200
    show_full_result_count = False
    actions = None

    def __init__(self, model, admin_site):
        super().__init__(model, admin_site)
        self.raw_id_fields = tuple(
            field.name for field in model._meta.get_fields()
            if getattr(field, "concrete", False)
            and (getattr(field, "many_to_one", False) or getattr(field, "many_to_many", False) or getattr(field, "one_to_one", False))
            and not sensitive_field(field)
        )
        for name in ("created_at", "occurred_at", "received_at", "updated_at"):
            field = model_field(model, name)
            if isinstance(field, (models.DateField, models.DateTimeField)):
                self.date_hierarchy = name
                break

    def get_list_display(self, request):
        result = [field_display_name(self.model._meta.pk)]
        candidates = MODEL_DISPLAY_OVERRIDES.get(
            (self.model._meta.app_label, self.model.__name__), DISPLAY_CANDIDATES
        )
        for name in candidates:
            field = model_field(self.model, name)
            if not field or sensitive_field(field) or field.many_to_many or field.one_to_many or field.auto_created:
                continue
            value = field_display_name(field)
            if value not in result:
                result.append(value)
            if len(result) >= 7:
                break
        return tuple(result)

    def get_search_fields(self, request):
        result = []
        for name in SEARCH_CANDIDATES:
            field = model_field(self.model, name)
            if field and not sensitive_field(field) and isinstance(field, (models.CharField, models.TextField)):
                result.append(name)
            if len(result) >= 5:
                break
        return tuple(result)

    def get_list_filter(self, request):
        result = []
        for field in self.model._meta.concrete_fields:
            if sensitive_field(field) or field.primary_key:
                continue
            if field.choices or isinstance(field, models.BooleanField):
                result.append(field.name)
            if len(result) >= 5:
                break
        return tuple(result)

    def get_ordering(self, request):
        for name in ("created_at", "updated_at", "received_at", "occurred_at"):
            if model_field(self.model, name):
                return (f"-{name}",)
        return (f"-{self.model._meta.pk.name}",)

    def get_exclude(self, request, obj=None):
        excluded = list(super().get_exclude(request, obj) or ())
        for field in self.model._meta.concrete_fields:
            if sensitive_field(field) and field.name not in excluded:
                excluded.append(field.name)
        return tuple(excluded) or None

    def get_readonly_fields(self, request, obj=None):
        result = list(super().get_readonly_fields(request, obj) or ())
        if (self.model._meta.app_label, self.model.__name__) in READ_ONLY_MODELS:
            for field in self.model._meta.get_fields():
                if getattr(field, "auto_created", False) or not getattr(field, "concrete", False):
                    continue
                if not sensitive_field(field) and field.name not in result:
                    result.append(field.name)
        else:
            for name in ("created_at", "updated_at", "received_at", "verified_at"):
                field = model_field(self.model, name)
                if field and not sensitive_field(field) and name not in result:
                    result.append(name)
        return tuple(result)

    def has_add_permission(self, request):
        if (self.model._meta.app_label, self.model.__name__) in READ_ONLY_MODELS:
            return False
        return super().has_add_permission(request)

    def has_view_permission(self, request, obj=None):
        opts = self.model._meta
        view_code = f"{opts.app_label}.view_{opts.model_name}"
        change_code = f"{opts.app_label}.change_{opts.model_name}"
        # Pass the object through so object-permission backends are honoured.
        return bool(
            request.user.has_perm(view_code, obj)
            or request.user.has_perm(change_code, obj)
        )

    def has_change_permission(self, request, obj=None):
        if (self.model._meta.app_label, self.model.__name__) in READ_ONLY_MODELS:
            return False
        return super().has_change_permission(request, obj)

    def has_delete_permission(self, request, obj=None):
        if (self.model._meta.app_label, self.model.__name__) in READ_ONLY_MODELS:
            return False
        return super().has_delete_permission(request, obj)


def register_missing_project_models(app_label):
    """Register owning-app models only; never replace custom ModelAdmin classes."""
    if app_label not in PROJECT_APP_LABELS:
        raise ValueError(f"Not a project application: {app_label}")
    registered = []
    for model in apps.get_app_config(app_label).get_models(include_auto_created=False, include_swapped=False):
        meta = model._meta
        if meta.abstract or meta.auto_created or model.__module__.split(".", 1)[0] != app_label:
            continue
        if not admin.site.is_registered(model):
            admin.site.register(model, SafeProjectModelAdmin)
            registered.append(model)
    return tuple(registered)


def discover_project_models():
    inventory = []
    for label in PROJECT_APP_LABELS:
        for model in apps.get_app_config(label).get_models(include_auto_created=False, include_swapped=False):
            if model.__module__.split(".", 1)[0] != label:
                continue
            inventory.append({
                "app_label": label,
                "model": model.__name__,
                "registered": admin.site.is_registered(model),
                "abstract": model._meta.abstract,
                "proxy": model._meta.proxy,
                "managed": model._meta.managed,
                "auto_created": bool(model._meta.auto_created),
                "readonly": (label, model.__name__) in READ_ONLY_MODELS,
            })
    return sorted(inventory, key=lambda item: (item["app_label"], item["model"]))
