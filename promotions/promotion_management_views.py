from decimal import Decimal
import hashlib
import logging
import uuid
from types import SimpleNamespace

from django.conf import settings
from django.db import transaction
from django.db.models import Count, F, Prefetch, Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, extend_schema
from rest_framework import generics, status
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from core.audit import audit_request_action
from core.models import AuditLog
from core.idempotency import idempotent_action
from home.permissions import IsPlatformSuperuser
from home.models import Institution, Locations
from services.geography import world_geography, canonical_location, canonical_state
from profiles.discovery_cache import invalidate_public_discovery_cache
from support.models import SupportCase
from support.permissions import (
    SUPPORT_ADMIN,
    SUPPORT_SUPERVISOR,
    user_has_support_role,
)
from .campaign_services import (
    create_checkout_offer,
    estimate_earliest_start,
    ensure_homepage_inventory,
    _target_record,
    _norm,
    pause_or_restore_or_revoke_campaign,
    recompute_inventory_schedule,
    start_campaign_checkout,
)
from .models import (
    PromotionApplication,
    PromotionCampaign,
    PromotionCampaignAction,
    PromotionCampaignPerformanceEvent,
    PromotionInventory,
    PromotionInventoryTypeConfig,
    PromotionTargetPriceOverride,
    PromotionPayment,
    PromotionPlan,
)
from .permissions import CanReviewPromotionApplications, IsArtisanApplicant
from .placement_services import (
    PLACEMENT_TYPE_BY_CAMPAIGN,
    active_snapshotted_service_ids,
    eligible_public_active_campaigns,
    make_performance_token,
    public_active_campaign_counts_by_inventory,
)
from .promotion_management_serializers import (
    PromotionCampaignActionSerializer,
    PromotionCampaignApplicantSerializer,
    PromotionCampaignManagementSerializer,
    PromotionCampaignManagementDetailSerializer,
    PromotionHomepageArtisanSerializer,
    PromotionInventoryCapacitySerializer,
    PromotionInventoryTypeConfigSerializer,
    PromotionInventoryTypeConfigUpdateSerializer,
    PromotionTargetPriceOverrideSerializer,
    PromotionTargetPriceOverrideWriteSerializer,
    PromotionInventoryCreateSerializer,
    PromotionInventorySerializer,
    PromotionOfferSerializer,
    PromotionPaymentApplicantSerializer,
    PromotionPlanAdminSerializer,
    PromotionPlanUpdateSerializer,
    PromotionCheckoutSerializer,
)


logger = logging.getLogger(__name__)


class PromotionOfferView(APIView):
    permission_classes = [IsAuthenticated, IsArtisanApplicant]

    @extend_schema(tags=["Promotion Campaigns"], summary="Get the current manager-configured offer for one approved application", responses={200: PromotionOfferSerializer, 409: OpenApiResponse(description="The application, plan or target is not purchasable.")})
    def get(self, request, pk):
        application = get_object_or_404(
            PromotionApplication.objects.select_related("artisan", "institution__location", "area_location").filter(artisan=request.user.artisan_profile),
            pk=pk,
        )
        return Response(create_checkout_offer(application))


class PromotionCheckoutView(APIView):
    permission_classes = [IsAuthenticated, IsArtisanApplicant]

    @extend_schema(
        tags=["Promotion Campaigns"],
        summary="Accept the exact approved offer and publish payment initialization to the payments queue",
        request=PromotionCheckoutSerializer,
        responses={
            202: OpenApiTypes.OBJECT,
            200: OpenApiTypes.OBJECT,
            400: OpenApiResponse(description="The offer or terms are invalid."),
            409: OpenApiResponse(description="The application or payment is not eligible for initialization."),
            503: OpenApiResponse(description="The payment task could not be published to the broker."),
        },
        parameters=[OpenApiParameter("Idempotency-Key", OpenApiTypes.STR, OpenApiParameter.HEADER, required=True)],
    )
    # The checkout service commits its campaign/payment rows before Celery is
    # contacted. Idempotency storage is deliberately outside that transaction so
    # a broker publication failure can return 503 and be retried with the same key.
    @idempotent_action("promotion.checkout.dispatch.v2", resource_type="PromotionCampaign", atomic=False)
    def post(self, request, pk):
        request_id = str(request.headers.get("X-Request-ID") or request.headers.get("X-Correlation-ID") or uuid.uuid4().hex)
        application = get_object_or_404(
            PromotionApplication.objects.select_related("artisan", "institution__location", "area_location").filter(artisan=request.user.artisan_profile),
            pk=pk,
        )
        serializer = PromotionCheckoutSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            campaign, payment, created = start_campaign_checkout(
                application,
                user=request.user,
                quote_token=serializer.validated_data["quote_token"],
                accepted_terms=serializer.validated_data["accepted_terms"],
                accepted_terms_version=serializer.validated_data["accepted_terms_version"],
            )
        except ValidationError:
            raise

        logger.info(
            "promotion_checkout_post_payment_prepared request_id=%s application_id=%s artisan_id=%s payment_id=%s payment_status=%s created=%s amount_kobo=%s currency=%s",
            request_id, application.pk, application.artisan_id, payment.pk,
            payment.status, created, payment.amount_kobo, payment.currency,
        )

        if payment.status == PromotionPayment.Status.INITIALIZATION_PENDING:
            dispatch = _dispatch_promotion_payment_initialization(
                payment_id=str(payment.id),
                request_id=request_id,
            )
            payment.refresh_from_db()
            # The worker may receive and finish the task before the producer
            # returns from apply_async. Always trust the refreshed DB state over
            # the producer's earlier dispatch-stage snapshot.
            if payment.status == PromotionPayment.Status.INITIALIZED and _valid_promotion_checkout_url(payment.authorization_url):
                payload = _promotion_checkout_response(campaign, payment)
                payload.update({
                    "checkout_ready": True,
                    "authorization_url": payment.authorization_url,
                    "initialization_stage": "READY",
                    "task_dispatched": bool(dispatch.get("published")),
                    "task_id": payment.initialization_task_id or dispatch.get("task_id"),
                    "payment_status_url": f"/api/v1/promotions/payments/{payment.id}/",
                })
                return Response(payload, status=status.HTTP_200_OK)

            if payment.status in {PromotionPayment.Status.VERIFIED, PromotionPayment.Status.VERIFYING}:
                payload = _promotion_checkout_response(campaign, payment)
                payload.update({"initialization_stage": payment.status, "task_dispatched": bool(dispatch.get("published"))})
                return Response(payload, status=status.HTTP_200_OK)

            if payment.status == PromotionPayment.Status.REVIEW_REQUIRED:
                return Response({
                    "code": "PROMOTION_PAYMENT_REVIEW_REQUIRED",
                    "message": "This payment requires a support review. Do not start another payment attempt.",
                    "payment_id": str(payment.id),
                    "campaign_id": str(campaign.id),
                    "payment_status": payment.status,
                    "initialization_stage": "REVIEW_REQUIRED",
                }, status=status.HTTP_409_CONFLICT)

            if payment.status in {PromotionPayment.Status.FAILED, PromotionPayment.Status.EXPIRED}:
                return Response({
                    "code": "PROMOTION_PAYMENT_INITIALIZATION_FAILED",
                    "message": payment.failure_reason or "This payment attempt failed or expired. Review the approved offer before retrying.",
                    "payment_id": str(payment.id),
                    "campaign_id": str(campaign.id),
                    "payment_status": payment.status,
                    "initialization_stage": payment.status,
                    "retryable": True,
                }, status=status.HTTP_409_CONFLICT)

            if not dispatch["accepted"]:
                payload = {
                    "code": "PROMOTION_PAYMENT_DISPATCH_FAILED",
                    "message": "The payment attempt is saved, but the payment worker task could not be published. No payment has been confirmed. You can safely retry this same attempt.",
                    "payment_id": str(payment.id),
                    "campaign_id": str(campaign.id),
                    "payment_status": payment.status,
                    "initialization_stage": "DISPATCH_FAILED",
                    "retryable": True,
                }
                return Response(payload, status=status.HTTP_503_SERVICE_UNAVAILABLE)

            payload = _promotion_checkout_response(campaign, payment)
            payload.update({
                "initialization_stage": dispatch["stage"],
                "task_dispatched": dispatch["published"],
                "task_id": dispatch.get("task_id") or payment.initialization_task_id or None,
                "dispatch_attempts": payment.initialization_dispatch_attempts,
                "payment_status_url": f"/api/v1/promotions/payments/{payment.id}/",
            })
            return Response(payload, status=status.HTTP_202_ACCEPTED)

        if payment.status == PromotionPayment.Status.INITIALIZED and _valid_promotion_checkout_url(payment.authorization_url):
            payload = _promotion_checkout_response(campaign, payment)
            payload.update({
                "checkout_ready": True,
                "authorization_url": payment.authorization_url,
                "initialization_stage": "READY",
                "task_dispatched": False,
                "payment_status_url": f"/api/v1/promotions/payments/{payment.id}/",
            })
            return Response(payload, status=status.HTTP_200_OK)

        if payment.status in {PromotionPayment.Status.VERIFIED, PromotionPayment.Status.VERIFYING}:
            payload = _promotion_checkout_response(campaign, payment)
            payload.update({"initialization_stage": payment.status, "task_dispatched": False})
            return Response(payload, status=status.HTTP_200_OK)

        if payment.status == PromotionPayment.Status.REVIEW_REQUIRED:
            return Response(
                {
                    "code": "PROMOTION_PAYMENT_REVIEW_REQUIRED",
                    "message": "This payment requires a support review. Do not start another payment attempt.",
                    "payment_id": str(payment.id),
                    "campaign_id": str(campaign.id),
                    "payment_status": payment.status,
                    "initialization_stage": "REVIEW_REQUIRED",
                },
                status=status.HTTP_409_CONFLICT,
            )

        return Response(
            {
                "code": "PROMOTION_PAYMENT_NOT_INITIALIZABLE",
                "message": "This payment attempt is no longer available for checkout. Review its current status before continuing.",
                "payment_id": str(payment.id),
                "campaign_id": str(campaign.id),
                "payment_status": payment.status,
            },
            status=status.HTTP_409_CONFLICT,
        )


def _valid_promotion_checkout_url(value):
    from urllib.parse import urlsplit
    try:
        parsed = urlsplit(str(value or "").strip())
        hostname = (parsed.hostname or "").lower().rstrip(".")
        return (
            parsed.scheme == "https"
            and bool(hostname)
            and (hostname == "flutterwave.com" or hostname.endswith(".flutterwave.com"))
            and parsed.username is None
            and parsed.password is None
            and parsed.port in (None, 443)
        )
    except (TypeError, ValueError):
        return False


def _promotion_checkout_response(campaign, payment):
    return {
        "campaign_id": str(campaign.id),
        "payment_id": str(payment.id),
        "reference": payment.reference,
        "amount": str(Decimal(payment.amount_kobo) / Decimal(100)),
        "currency": payment.currency,
        "payment_status": payment.status,
        "campaign_status": campaign.status,
        "initialization_pending": payment.status == PromotionPayment.Status.INITIALIZATION_PENDING,
    }


def _dispatch_promotion_payment_initialization(*, payment_id, request_id=""):
    """Publish a real payments-queue task, including for a stranded legacy attempt.

    The payment row is the durable dispatch ledger. A task id is written before
    publication so a late/ambiguous message can be fenced when a later retry
    replaces it. A worker-received task is never blindly initialized again.
    """
    now = timezone.now()
    stale_seconds = max(30, int(getattr(settings, "PROMOTION_PAYMENT_DISPATCH_STALE_SECONDS", 180)))
    worker_lease_seconds = max(60, int(getattr(settings, "PROMOTION_PAYMENT_WORKER_LEASE_SECONDS", 240)))
    with transaction.atomic():
        payment = PromotionPayment.objects.select_for_update(of=("self",)).get(pk=payment_id)
        if payment.status != PromotionPayment.Status.INITIALIZATION_PENDING:
            return {"accepted": False, "published": False, "stage": payment.status}
        if payment.initialization_reconciliation_required:
            return {"accepted": True, "published": False, "stage": "RECONCILIATION", "task_id": payment.initialization_task_id}

        if payment.initialization_worker_received_at:
            if payment.initialization_worker_finished_at:
                return {"accepted": True, "published": False, "stage": "RECONCILIATION", "task_id": payment.initialization_task_id}
            worker_age = (now - payment.initialization_worker_received_at).total_seconds()
            if worker_age < worker_lease_seconds:
                return {"accepted": True, "published": False, "stage": "WORKER_RUNNING", "task_id": payment.initialization_task_id}
            # Once a worker has received a task, never reinitialize Flutterwave
            # blindly. A stale worker is recovered through transaction lookup.
            return {"accepted": True, "published": False, "stage": "RECONCILIATION", "task_id": payment.initialization_task_id}

        if payment.initialization_dispatched_at:
            dispatch_age = (now - payment.initialization_dispatched_at).total_seconds()
            if dispatch_age < stale_seconds and not payment.initialization_worker_received_at:
                return {"accepted": True, "published": False, "stage": "TASK_QUEUED", "task_id": payment.initialization_task_id}

        if payment.initialization_dispatch_started_at and not payment.initialization_dispatched_at:
            start_age = (now - payment.initialization_dispatch_started_at).total_seconds()
            if start_age < 30:
                return {"accepted": True, "published": False, "stage": "DISPATCHING", "task_id": payment.initialization_task_id}

        task_id = uuid.uuid4().hex
        payment.initialization_task_id = task_id
        payment.initialization_dispatch_started_at = now
        payment.initialization_dispatch_attempts = min(payment.initialization_dispatch_attempts + 1, 32767)
        payment.initialization_dispatch_error = ""
        payment.save(update_fields=[
            "initialization_task_id", "initialization_dispatch_started_at",
            "initialization_dispatch_attempts", "initialization_dispatch_error", "updated_at",
        ])
        attempt = payment.initialization_dispatch_attempts

    logger.info(
        "promotion_payment_celery_dispatch_attempt request_id=%s task_name=promotions.tasks.initialize_promotion_payment queue=payments payment_id=%s campaign_id=%s task_id=%s attempt=%s",
        request_id or "-", payment_id, payment.campaign_id, task_id, attempt,
    )
    try:
        from .tasks import initialize_promotion_payment
        async_result = initialize_promotion_payment.apply_async(
            args=[str(payment_id)],
            task_id=task_id,
            queue="payments",
            retry=False,
        )
        published_task_id = str(getattr(async_result, "id", "") or task_id)
        if published_task_id != task_id:
            raise RuntimeError("Celery returned a task id different from the persisted dispatch id.")
    except Exception as exc:
        # Broker exception strings can contain connection details. Log the
        # exception class and context, never its message or credentials.
        logger.error(
            "promotion_payment_celery_publish_failed request_id=%s task_name=promotions.tasks.initialize_promotion_payment queue=payments payment_id=%s task_id=%s attempt=%s error_type=%s",
            request_id or "-", payment_id, task_id, attempt, type(exc).__name__,
        )
        PromotionPayment.objects.filter(pk=payment_id, initialization_task_id=task_id).update(
            initialization_dispatch_error=f"{type(exc).__name__}: broker publication failed; inspect API broker diagnostics.",
            initialization_dispatch_started_at=None,
            updated_at=timezone.now(),
        )
        return {"accepted": False, "published": False, "stage": "DISPATCH_FAILED", "task_id": task_id}

    published_at = timezone.now()
    PromotionPayment.objects.filter(pk=payment_id, initialization_task_id=task_id).update(
        initialization_dispatched_at=published_at,
        initialization_dispatch_error="",
        updated_at=published_at,
    )
    logger.info(
        "promotion_payment_celery_task_published request_id=%s task_name=promotions.tasks.initialize_promotion_payment queue=payments payment_id=%s task_id=%s attempt=%s",
        request_id or "-", payment_id, task_id, attempt,
    )
    return {"accepted": True, "published": True, "stage": "TASK_QUEUED", "task_id": task_id}


class MyPromotionCampaignsView(generics.ListAPIView):
    permission_classes = [IsAuthenticated, IsArtisanApplicant]
    serializer_class = PromotionCampaignApplicantSerializer

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return PromotionCampaign.objects.none()
        return (
            PromotionCampaign.objects.filter(artisan=self.request.user.artisan_profile)
            .select_related("application", "inventory", "verified_payment", "artisan__user")
            .prefetch_related("payments", "actions")
            .order_by("-created_at", "id")
        )

    @extend_schema(tags=["Promotion Campaigns"], summary="List current-user campaigns, payment history, schedule, queue and performance stats", responses={200: PromotionCampaignApplicantSerializer(many=True)})
    def list(self, request, *args, **kwargs):
        campaigns = list(self.get_queryset())
        inventory_ids = {item.inventory_id for item in campaigns}
        waiting_by_inventory = {}
        all_waiting = PromotionCampaign.objects.filter(
            inventory_id__in=inventory_ids,
            status__in=[PromotionCampaign.Status.QUEUED, PromotionCampaign.Status.SCHEDULED],
            payment_verified_at__isnull=False,
        ).only("id", "inventory_id", "queue_reentry_at", "payment_verified_at")
        for item in all_waiting:
            waiting_by_inventory.setdefault(item.inventory_id, []).append(item)
        positions = {}
        for items in waiting_by_inventory.values():
            items.sort(key=lambda item: (item.queue_reentry_at or item.payment_verified_at, str(item.id)))
            positions.update({str(item.id): index + 1 for index, item in enumerate(items)})
        for campaign in campaigns:
            payment_rows = list(campaign.payments.all())
            campaign.latest_payment_obj = payment_rows[-1] if payment_rows else None
            campaign.prefetched_campaign_actions = list(campaign.actions.all())[:30]
        data = self.get_serializer(campaigns, many=True, context={"request": request, "queue_positions": positions}).data
        return Response(data)


class PromotionPaymentStatusView(APIView):
    permission_classes = [IsAuthenticated, IsArtisanApplicant]

    @extend_schema(tags=["Promotion Campaigns"], summary="Get current-user promotion payment initialization and trusted verification status", responses={200: OpenApiTypes.OBJECT, 404: OpenApiResponse(description="Payment not found.")})
    def get(self, request, pk):
        payment = get_object_or_404(
            PromotionPayment.objects.select_related("campaign__inventory", "campaign__artisan"),
            pk=pk,
            campaign__artisan=request.user.artisan_profile,
        )
        campaign = payment.campaign
        return Response({
            **PromotionPaymentApplicantSerializer(payment, context={"request": request}).data,
            "campaign_id": str(campaign.id),
            "campaign_status": campaign.status,
            "scheduled_start_at": campaign.scheduled_start_at,
            "started_at": campaign.started_at,
            "expires_at": campaign.expires_at,
            "target_label": campaign.inventory.target_label,
        })


class PublicHomepagePromotionsView(APIView):
    permission_classes = [AllowAny]

    @extend_schema(tags=["Public Promotions"], summary="List anonymous-visitor eligible paid homepage promotions", responses={200: PromotionHomepageArtisanSerializer(many=True)})
    def get(self, request):
        now = timezone.now()
        inventory = PromotionInventory.objects.filter(
            promotion_type=PromotionApplication.PromotionType.HOMEPAGE,
            target_key="HOMEPAGE",
        ).first()
        if not inventory or inventory.capacity <= 0:
            return Response([])
        display_limit = min(max(int(getattr(settings, "PROMOTION_HOMEPAGE_DISPLAY_LIMIT", 3)), 0), 50)
        if display_limit == 0:
            return Response([])
        campaigns = eligible_public_active_campaigns(
            now=now,
            queryset=PromotionCampaign.objects.filter(
                inventory=inventory,
                promotion_type=PromotionApplication.PromotionType.HOMEPAGE,
            ).annotate(promotion_impressions=F("performance_impressions")).order_by("payment_verified_at", "id"),
        )
        minute_bucket = int(now.timestamp() // 60)
        campaigns.sort(key=lambda campaign: (
            campaign.promotion_impressions,
            hashlib.sha256(f"homepage:{minute_bucket}:{campaign.pk}".encode()).hexdigest(),
            str(campaign.pk),
        ))
        from profiles.performance import completed_services_count_by_artisan

        completed_services_by_artisan = completed_services_count_by_artisan(
            campaign.artisan_id for campaign in campaigns
        )
        serializer_context = {
            "request": request,
            "completed_services_by_artisan": completed_services_by_artisan,
        }
        results = []
        seen_artisans = set()
        for campaign in campaigns:
            if campaign.artisan_id in seen_artisans:
                continue
            active_ids = active_snapshotted_service_ids(campaign)
            services = [
                item for item in (campaign.services_snapshot if isinstance(campaign.services_snapshot, list) else [])
                if isinstance(item, dict) and item.get("artisan_service_id") in active_ids
            ]
            row = dict(PromotionHomepageArtisanSerializer(campaign, context=serializer_context).data)
            row.update({
                "placement_type": PLACEMENT_TYPE_BY_CAMPAIGN[campaign.promotion_type],
                "promotion_label": "Sponsored",
                "main_service": services[0].get("service_name", "") if services else "",
                "services": services,
                "impression_token": make_performance_token(campaign, event_type=PromotionCampaignPerformanceEvent.EventType.IMPRESSION),
                "profile_visit_token": make_performance_token(campaign, event_type=PromotionCampaignPerformanceEvent.EventType.PROFILE_VISIT),
            })
            results.append(row)
            seen_artisans.add(campaign.artisan_id)
            if len(results) >= display_limit:
                break
        return Response(results)


@method_decorator(never_cache, name="dispatch")
class PromotionPlansManagementView(APIView):
    permission_classes = [IsAuthenticated, IsPlatformSuperuser]

    @extend_schema(
        tags=["Promotion Management"],
        operation_id="promotion_plan_list",
        summary="List configured promotion prices, durations, and terms",
        request=None,
        responses={200: PromotionPlanAdminSerializer(many=True)},
    )
    def get(self, request):
        plans = PromotionPlan.objects.select_related("updated_by").all()
        return Response(PromotionPlanAdminSerializer(plans, many=True).data)


@method_decorator(never_cache, name="dispatch")
class PromotionPlanManagementDetailView(APIView):
    permission_classes = [IsAuthenticated, IsPlatformSuperuser]

    @extend_schema(
        tags=["Promotion Management"],
        operation_id="promotion_plan_retrieve",
        summary="Retrieve one configured promotion plan",
        request=None,
        responses={
            200: PromotionPlanAdminSerializer,
            404: OpenApiResponse(description="Promotion plan not found."),
        },
    )
    def get(self, request, pk):
        plan = get_object_or_404(
            PromotionPlan.objects.select_related("updated_by"),
            pk=pk,
        )
        return Response(PromotionPlanAdminSerializer(plan).data)

    @extend_schema(
        tags=["Promotion Management"],
        operation_id="promotion_plan_partial_update",
        request=PromotionPlanUpdateSerializer,
        responses={
            200: PromotionPlanAdminSerializer,
            400: OpenApiResponse(description="Plan settings are invalid."),
            404: OpenApiResponse(description="Promotion plan not found."),
        },
    )
    @idempotent_action("promotion.plan.update", resource_type="PromotionPlan")
    def patch(self, request, pk):
        with transaction.atomic():
            plan = get_object_or_404(
                PromotionPlan.objects.select_for_update(of=("self",)),
                pk=pk,
            )
            serializer = PromotionPlanUpdateSerializer(plan, data=request.data, partial=True)
            serializer.is_valid(raise_exception=True)
            before = {
                "price_kobo": plan.price_kobo,
                "duration_days": plan.duration_days,
                "is_enabled": plan.is_enabled,
                "terms_text": plan.terms_text,
                "refund_policy": plan.refund_policy,
                "name": plan.name,
            }
            values = serializer.validated_data
            for field in ("name", "is_enabled", "duration_days", "refund_policy", "terms_text"):
                if field in values:
                    setattr(plan, field, values[field])
            if "price" in values:
                plan.price_kobo = int(values["price"] * 100)
            after = {
                "price_kobo": plan.price_kobo,
                "duration_days": plan.duration_days,
                "is_enabled": plan.is_enabled,
                "terms_text": plan.terms_text,
                "refund_policy": plan.refund_policy,
                "name": plan.name,
            }
            if before != after:
                plan.version += 1
            plan.updated_by = request.user
            plan.save()
            if before != after:
                actor_name = request.user.get_full_name() or request.user.email
                change_reason = values.get("reason") or "Authorized platform manager updated promotion plan configuration."
                audit_request_action(
                    request=request,
                    action="PROMOTION_PLAN_CONFIGURED",
                    resource_type="PromotionPlan",
                    resource_id=str(plan.id),
                    metadata={
                        "before": before,
                        "after": after,
                        "version": plan.version,
                        "actor_name_snapshot": actor_name[:160],
                        "reason": change_reason,
                    },
                )
        return Response(PromotionPlanAdminSerializer(plan).data)


def _canonical_target_rows(promotion_type):
    """Enumerate eligible canonical targets, never personal address records."""
    if promotion_type == "STATE":
        for country, states in world_geography().items():
            for state in states.keys():
                key = f"STATE:{_norm(country)}:{_norm(state)}"
                yield {"target_key": key, "promotion_type": "STATE", "state_country": country, "state_name": state, "target_label": f"{state}, {country}"}
    elif promotion_type == "AREA":
        geography = world_geography()
        canonical_areas = {
            (country.casefold(), state.casefold(), area.casefold())
            for country, states in geography.items()
            for state, areas in states.items()
            for area in areas
        }
        for location in Locations.objects.all().only("id", "country", "state", "area").order_by("country", "state", "area", "id").iterator():
            identity = (location.country.casefold(), location.state.casefold(), location.area.casefold())
            if identity not in canonical_areas:
                continue
            yield {"target_key": f"AREA:{location.pk}", "promotion_type": "AREA", "area_location": location, "target_label": str(location)}
    elif promotion_type == "INSTITUTION":
        for institution in Institution.objects.filter(is_active=True).select_related("location").iterator():
            label = institution.name + (f" — {institution.campus}" if institution.campus else "") + f" · {institution.location}"
            yield {"target_key": f"INSTITUTION:{institution.pk}", "promotion_type": "INSTITUTION", "institution": institution, "target_label": label}

def _sync_inventory_type_capacity(promotion_type, capacity):
    canonical_rows = list(_canonical_target_rows(promotion_type))
    canonical_keys = [row["target_key"] for row in canonical_rows]
    # Existing rows are the reservation ledger: update only capacity, never
    # delete or detach campaigns. New canonical targets are bulk-created.
    PromotionInventory.objects.filter(promotion_type=promotion_type).update(capacity=capacity)
    existing = set(PromotionInventory.objects.filter(target_key__in=canonical_keys).values_list("target_key", flat=True))
    missing = []
    for row in canonical_rows:
        if row["target_key"] in existing:
            continue
        values = {key: value for key, value in row.items() if key != "target_key"}
        missing.append(PromotionInventory(target_key=row["target_key"], capacity=capacity, **values))
    if missing:
        PromotionInventory.objects.bulk_create(missing, batch_size=500, ignore_conflicts=True)
    return len(canonical_rows)

class PromotionInventoryTypeConfigView(APIView):
    permission_classes = [IsAuthenticated, IsPlatformSuperuser]

    def get(self, request):
        rows = []
        for kind in ("INSTITUTION", "AREA", "STATE"):
            config, _ = PromotionInventoryTypeConfig.objects.get_or_create(promotion_type=kind)
            eligible = sum(1 for _ in _canonical_target_rows(kind))
            theoretical = eligible * config.capacity_per_target
            reserved = PromotionCampaign.objects.filter(
                inventory__promotion_type=kind,
                status__in=[
                    PromotionCampaign.Status.ACTIVE,
                    PromotionCampaign.Status.SCHEDULED,
                    PromotionCampaign.Status.QUEUED,
                ],
                payment_verified_at__isnull=False,
            ).count()
            rows.append({"id": str(config.pk), "promotion_type": kind, "capacity_per_target": config.capacity_per_target, "is_active": config.is_active, "eligible_targets": eligible, "theoretical_capacity": theoretical, "reserved_capacity": reserved, "remaining_capacity": max(theoretical-reserved, 0), "updated_at": config.updated_at})
        return Response(rows)

    @idempotent_action("promotion.inventory.type.capacity.update", resource_type="PromotionInventoryTypeConfig")
    def patch(self, request):
        serializer = PromotionInventoryTypeConfigUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        values = serializer.validated_data
        kind = values["promotion_type"]
        with transaction.atomic():
            config, _ = PromotionInventoryTypeConfig.objects.select_for_update().get_or_create(promotion_type=kind)
            before = {"capacity_per_target": config.capacity_per_target, "is_active": config.is_active}
            config.capacity_per_target = values["capacity_per_target"]
            config.is_active = values.get("is_active", True)
            config.updated_by = request.user
            config.save()
            target_count = _sync_inventory_type_capacity(kind, config.capacity_per_target)
            audit_request_action(request=request, action="PROMOTION_INVENTORY_TYPE_CONFIGURED", resource_type="PromotionInventoryTypeConfig", resource_id=str(config.pk), metadata={"promotion_type": kind, "before": before, "after": {"capacity_per_target": config.capacity_per_target, "is_active": config.is_active}, "eligible_targets": target_count, "reason": values.get("reason", "")})
            affected_inventory_ids = list(PromotionInventory.objects.filter(promotion_type=kind, campaigns__isnull=False).values_list("id", flat=True).distinct()) if before["capacity_per_target"] != config.capacity_per_target else []
            if affected_inventory_ids:
                def _recompute_changed_inventory_schedules(ids=affected_inventory_ids):
                    for inventory_id in ids:
                        try:
                            recompute_inventory_schedule(inventory_id, actor=request.user, correction_reason="Manager updated general per-target capacity for this inventory type.")
                        except Exception:
                            logger.exception("promotion_inventory_type_schedule_recompute_failed inventory_id=%s", inventory_id)
                transaction.on_commit(_recompute_changed_inventory_schedules)
            transaction.on_commit(invalidate_public_discovery_cache)
        return self.get(request)

class PromotionTargetPriceOverrideView(APIView):
    permission_classes = [IsAuthenticated, IsPlatformSuperuser]

    def get(self, request):
        qs = PromotionTargetPriceOverride.objects.select_related("institution", "area_location").order_by("promotion_type", "target_key")
        kind = request.query_params.get("promotion_type")
        if kind: qs = qs.filter(promotion_type=kind)
        return Response(PromotionTargetPriceOverrideSerializer(qs, many=True).data)

    @idempotent_action("promotion.target.price.override", resource_type="PromotionTargetPriceOverride")
    def post(self, request):
        serializer = PromotionTargetPriceOverrideWriteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        values = serializer.validated_data
        kind = values["promotion_type"]
        target = _target_record(SimpleNamespace(promotion_type=kind, institution=values.get("institution"), area_location=values.get("area_location"), state_country=values.get("state_country", ""), state_name=values.get("state_name", "")))
        override, created = PromotionTargetPriceOverride.objects.update_or_create(target_key=target["target_key"], defaults={"promotion_type": kind, "institution": target["institution"], "area_location": target["area_location"], "state_country": target["state_country"], "state_name": target["state_name"], "price_kobo": int(values["price"] * 100), "updated_by": request.user})
        audit_request_action(request=request, action="PROMOTION_TARGET_PRICE_OVERRIDE_SET", resource_type="PromotionTargetPriceOverride", resource_id=str(override.pk), metadata={"target_key": override.target_key, "promotion_type": kind, "price_kobo": override.price_kobo, "created": created, "reason": values.get("reason", "")})
        return Response(PromotionTargetPriceOverrideSerializer(override).data, status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)

    def delete(self, request):
        override_id = request.query_params.get("id")
        override = get_object_or_404(PromotionTargetPriceOverride, pk=override_id)
        snapshot = {"target_key": override.target_key, "promotion_type": override.promotion_type, "price_kobo": override.price_kobo}
        override.delete()
        audit_request_action(request=request, action="PROMOTION_TARGET_PRICE_OVERRIDE_REMOVED", resource_type="PromotionTargetPriceOverride", resource_id=str(override_id), metadata=snapshot)
        return Response({"removed": True, "target_key": snapshot["target_key"]})


@method_decorator(never_cache, name="dispatch")
class PromotionInventoryManagementView(generics.ListAPIView):
    permission_classes = [IsAuthenticated, IsPlatformSuperuser]
    serializer_class = PromotionInventorySerializer

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return PromotionInventory.objects.none()
        ensure_homepage_inventory()
        counts = {
            "scheduled_count": Count(
                "campaigns",
                filter=Q(campaigns__status=PromotionCampaign.Status.SCHEDULED, campaigns__payment_verified_at__isnull=False),
            ),
            "queued_count": Count(
                "campaigns",
                filter=Q(campaigns__status=PromotionCampaign.Status.QUEUED, campaigns__payment_verified_at__isnull=False),
            ),
        }
        queryset = PromotionInventory.objects.annotate(**counts).order_by("promotion_type", "target_label")
        promotion_type = self.request.query_params.get("promotion_type")
        return queryset.filter(promotion_type=promotion_type) if promotion_type else queryset

    @extend_schema(tags=["Promotion Management"], summary="List separately keyed target inventories and live capacity usage", responses={200: PromotionInventorySerializer(many=True)})
    def list(self, request, *args, **kwargs):
        queryset = self.filter_queryset(self.get_queryset())
        page = self.paginate_queryset(queryset)
        inventories = list(page if page is not None else queryset)
        active_counts = public_active_campaign_counts_by_inventory(now=timezone.now())
        for inventory in inventories:
            inventory.active_count = active_counts.get(inventory.pk, 0)
        serializer = self.get_serializer(inventories, many=True)
        if page is not None:
            return self.get_paginated_response(serializer.data)
        return Response(serializer.data)

    @extend_schema(
        tags=["Promotion Management"],
        summary="Create an inventory for one supported canonical institution, area, state, or homepage target",
        request=PromotionInventoryCreateSerializer,
        responses={201: PromotionInventorySerializer, 400: OpenApiResponse(description="The target is invalid or already has an inventory.")},
    )
    @idempotent_action("promotion.inventory.create", resource_type="PromotionInventory")
    def post(self, request, *args, **kwargs):
        serializer = PromotionInventoryCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        values = serializer.validated_data
        target = _target_record(SimpleNamespace(
            promotion_type=values["promotion_type"],
            institution=values.get("institution"),
            area_location=values.get("area_location"),
            state_country=values.get("state_country", ""),
            state_name=values.get("state_name", ""),
        ))
        actor_name = request.user.get_full_name() or request.user.email
        reason = values.get("reason") or "Authorized platform manager created a canonical target inventory."

        with transaction.atomic():
            inventory, created = PromotionInventory.objects.get_or_create(
                target_key=target["target_key"],
                defaults={
                    "promotion_type": target["promotion_type"],
                    "institution": target["institution"],
                    "area_location": target["area_location"],
                    "state_country": target["state_country"],
                    "state_name": target["state_name"],
                    "target_label": target["label"],
                    "capacity": values["capacity"],
                },
            )
            if not created:
                raise ValidationError({"target": "This canonical target already has an inventory. Edit its existing capacity instead."})

            audit_request_action(
                request=request,
                action="PROMOTION_INVENTORY_CREATED",
                resource_type="PromotionInventory",
                resource_id=str(inventory.id),
                metadata={
                    "target_key": inventory.target_key,
                    "promotion_type": inventory.promotion_type,
                    "target_label": inventory.target_label,
                    "capacity_after": inventory.capacity,
                    "actor_name_snapshot": actor_name[:160],
                    "reason": reason,
                },
            )
            transaction.on_commit(invalidate_public_discovery_cache)

        inventory.active_count = 0
        inventory.scheduled_count = 0
        inventory.queued_count = 0
        return Response(PromotionInventorySerializer(inventory).data, status=status.HTTP_201_CREATED)


@method_decorator(never_cache, name="dispatch")
class PromotionInventoryCapacityView(APIView):
    permission_classes = [IsAuthenticated, IsPlatformSuperuser]

    @extend_schema(tags=["Promotion Management"], request=PromotionInventoryCapacitySerializer, responses={200: PromotionInventorySerializer})
    @idempotent_action("promotion.inventory.capacity.update", resource_type="PromotionInventory")
    def patch(self, request, pk):
        serializer = PromotionInventoryCapacitySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        with transaction.atomic():
            inventory = get_object_or_404(PromotionInventory.objects.select_for_update(of=("self",)), pk=pk)
            before = inventory.capacity
            inventory.capacity = serializer.validated_data["capacity"]
            if before != inventory.capacity:
                inventory.save(update_fields=["capacity", "updated_at"])
                actor_name = request.user.get_full_name() or request.user.email
                change_reason = serializer.validated_data.get("reason") or "Authorized platform manager updated target capacity."
                audit_request_action(
                    request=request,
                    action="PROMOTION_INVENTORY_CAPACITY_CHANGED",
                    resource_type="PromotionInventory",
                    resource_id=str(inventory.id),
                    metadata={
                        "target_key": inventory.target_key,
                        "capacity_before": before,
                        "capacity_after": inventory.capacity,
                        "actor_name_snapshot": actor_name[:160],
                        "reason": change_reason,
                    },
                )
                transaction.on_commit(
                    lambda inventory_id=str(inventory.id), actor=request.user, old_capacity=before, new_capacity=inventory.capacity, name=actor_name, reason=change_reason: recompute_inventory_schedule(
                        inventory_id,
                        actor=actor,
                        correction_reason=f"{reason} Authorized target-capacity correction by {name}: capacity changed from {old_capacity} to {new_capacity}.",
                    )
                )
                transaction.on_commit(invalidate_public_discovery_cache)
        inventory = self.get_inventory(pk)
        return Response(PromotionInventorySerializer(inventory).data)

    def get_inventory(self, pk):
        inventory = PromotionInventory.objects.annotate(
            scheduled_count=Count(
                "campaigns",
                filter=Q(campaigns__status=PromotionCampaign.Status.SCHEDULED, campaigns__payment_verified_at__isnull=False),
            ),
            queued_count=Count(
                "campaigns",
                filter=Q(campaigns__status=PromotionCampaign.Status.QUEUED, campaigns__payment_verified_at__isnull=False),
            ),
        ).get(pk=pk)
        inventory.active_count = public_active_campaign_counts_by_inventory(now=timezone.now()).get(inventory.pk, 0)
        return inventory


@method_decorator(never_cache, name="dispatch")
class PromotionManagementAuditView(APIView):
    permission_classes = [IsAuthenticated, IsPlatformSuperuser]

    @extend_schema(tags=["Promotion Management"], summary="Read recent promotion plan and inventory configuration audit events", responses={200: OpenApiTypes.OBJECT})
    def get(self, request):
        events = (
            AuditLog.objects.filter(
                action__in=("PROMOTION_PLAN_CONFIGURED", "PROMOTION_INVENTORY_CAPACITY_CHANGED", "PROMOTION_INVENTORY_CREATED")
            )
            .select_related("actor")
            .order_by("-created_at", "-id")[:50]
        )
        results = []
        for event in events:
            metadata = event.metadata if isinstance(event.metadata, dict) else {}
            actor_name = metadata.get("actor_name_snapshot") or (
                (event.actor.get_full_name() or event.actor.email) if event.actor_id else "Former or system actor"
            )
            results.append({
                "id": str(event.pk),
                "action": event.action,
                "resource_type": event.resource_type,
                "resource_id": event.resource_id,
                "actor_name": str(actor_name)[:160],
                "created_at": event.created_at,
                "reason": str(metadata.get("reason") or "Configuration update recorded."),
                "details": metadata,
            })
        return Response({"count": len(results), "results": results})


@method_decorator(never_cache, name="dispatch")
class PromotionCampaignManagementListView(generics.ListAPIView):
    permission_classes = [IsAuthenticated, CanReviewPromotionApplications]
    serializer_class = PromotionCampaignManagementSerializer

    def get_queryset(self):
        case_queryset = SupportCase.objects.only("id", "promotion_campaign_id", "reference", "subject", "status", "created_at").order_by("-created_at")
        action_queryset = PromotionCampaignAction.objects.select_related("actor").order_by("-created_at", "-id")[:30]
        queryset = (
            PromotionCampaign.objects.select_related("artisan__user", "inventory", "verified_payment")
            .prefetch_related(
                Prefetch("support_cases", queryset=case_queryset, to_attr="prefetched_support_cases"),
                Prefetch("actions", queryset=action_queryset, to_attr="prefetched_campaign_actions"),
            )
            .order_by("-created_at")
        )
        state = self.request.query_params.get("status")
        promotion_type = self.request.query_params.get("promotion_type")
        if state:
            queryset = queryset.filter(status=state)
        if promotion_type:
            queryset = queryset.filter(promotion_type=promotion_type)
        return queryset

    @extend_schema(tags=["Promotion Management"], summary="Authorized campaign operations list", responses={200: PromotionCampaignManagementSerializer(many=True)})
    def list(self, request, *args, **kwargs):
        return super().list(request, *args, **kwargs)


@method_decorator(never_cache, name="dispatch")
class PromotionCampaignManagementDetailView(generics.RetrieveAPIView):
    """Authorized detail route used by linked support cases and manager review."""

    permission_classes = [IsAuthenticated, CanReviewPromotionApplications]
    serializer_class = PromotionCampaignManagementDetailSerializer
    lookup_field = "pk"

    def get_queryset(self):
        case_queryset = SupportCase.objects.only(
            "id", "promotion_campaign_id", "reference", "subject", "status", "created_at"
        ).order_by("-created_at")
        action_queryset = PromotionCampaignAction.objects.select_related("actor").order_by("-created_at", "-id")[:30]
        payment_queryset = PromotionPayment.objects.order_by("-created_at", "-id")[:20]
        return (
            PromotionCampaign.objects.select_related(
                "artisan__user", "inventory", "verified_payment", "application"
            )
            .prefetch_related(
                Prefetch("support_cases", queryset=case_queryset, to_attr="prefetched_support_cases"),
                Prefetch("actions", queryset=action_queryset, to_attr="prefetched_campaign_actions"),
                Prefetch("payments", queryset=payment_queryset, to_attr="prefetched_payments"),
            )
        )

    @extend_schema(
        tags=["Promotion Management"],
        summary="Retrieve one authorized promotion campaign and its verified transaction history",
        responses={200: PromotionCampaignManagementDetailSerializer, 403: OpenApiResponse(description="Promotion management permission required."), 404: OpenApiResponse(description="Campaign not found.")},
    )
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)


@method_decorator(never_cache, name="dispatch")
class PromotionCampaignActionView(APIView):
    permission_classes = [IsAuthenticated, CanReviewPromotionApplications]

    @extend_schema(tags=["Promotion Management"], request=PromotionCampaignActionSerializer, responses={200: PromotionCampaignManagementSerializer, 409: OpenApiResponse(description="Campaign action is not permitted in its current state.")})
    @idempotent_action("promotion.campaign.action", resource_type="PromotionCampaign")
    def post(self, request, pk):
        campaign = get_object_or_404(PromotionCampaign.objects.select_related("artisan__user", "inventory", "verified_payment"), pk=pk)
        serializer = PromotionCampaignActionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        if serializer.validated_data["action"] in {"RESTORE", "REVOKE"} and not user_has_support_role(
            request.user,
            {SUPPORT_SUPERVISOR, SUPPORT_ADMIN},
        ):
            raise PermissionDenied("Only a support supervisor, support administrator or platform superuser may restore or revoke a campaign.")
        try:
            campaign, _audit, _refund = pause_or_restore_or_revoke_campaign(
                campaign.id,
                actor=request.user,
                action=serializer.validated_data["action"],
                reason=serializer.validated_data["reason"],
                evidence_summary=serializer.validated_data.get("evidence_summary", ""),
                support_case_id=serializer.validated_data["support_case_id"],
                confirmed_violation=serializer.validated_data.get("confirmed_violation", False),
            )
        except ValidationError:
            raise
        return Response(PromotionCampaignManagementSerializer(campaign).data)
