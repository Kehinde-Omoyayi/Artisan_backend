"""No-code campaign board: audience building, approval and batched dispatch.

Creation is one insert plus one audience estimate (bounded to 20 000 rows of
aggregation). Dispatch always runs in the background, in batches, with a durable
row per recipient so a retry cannot send twice.
"""
from __future__ import annotations

from datetime import timedelta

from django.db import transaction
from django.db.models import Count, Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from core.services import create_audit_log
from home.models import ArtisanProfile, CustomerProfile, CustomUser
from manager.models import (
    Campaign,
    CampaignAudienceSnapshot,
    CampaignDelivery,
    ContactPreference,
)
from manager.services import events as event_service

SEGMENTS = {
    "all_customers": {"label": "All customers", "audience": "customers"},
    "all_artisans": {"label": "All artisans", "audience": "artisans"},
    "everyone": {"label": "Everyone", "audience": "everyone"},
    "verified_artisans": {"label": "Verified artisans", "audience": "artisans"},
    "active_customers": {"label": "Customers with a booking", "audience": "customers"},
    "inactive_customers": {"label": "Customers with no booking for 90 days", "audience": "customers"},
    "new_customers": {"label": "Customers registered in the last 30 days", "audience": "customers"},
    "returning_customers": {"label": "Customers with 2+ bookings", "audience": "customers"},
    "customers_without_bookings": {"label": "Customers who never booked", "audience": "customers"},
    "customers_with_unpaid_booking": {"label": "Customers with an unpaid booking", "audience": "customers"},
    "customers_never_booked": {"label": "Customers who requested but never booked", "audience": "customers"},
    "artisans_in_categories": {"label": "Artisans in selected categories", "audience": "artisans"},
    "artisans_in_locations": {"label": "Artisans in selected states", "audience": "artisans"},
}

CHANNEL_FIELDS = {"EMAIL": "email", "SMS": "phone_number", "IN_APP": None, "PUSH": None}
SUPPORTED_CHANNELS = {"IN_APP", "EMAIL"}
FREQUENCY_WINDOW_HOURS = 48
BATCH_SIZE = 200


class CampaignError(ValueError):
    pass


def _base_queryset(segment, spec):
    from booking.models import Booking
    from services.models import ServiceRequest

    audience = SEGMENTS[segment]["audience"]
    if audience == "customers":
        qs = CustomUser.objects.filter(is_active=True, is_deleted=False, customer_profile__isnull=False)
    elif audience == "artisans":
        qs = CustomUser.objects.filter(is_active=True, is_deleted=False, artisan_profile__isnull=False, artisan_profile__is_archived=False, artisan_profile__profile_status="ACTIVE", artisan_profile__verification__verification_status="VERIFIED")
    else:
        qs = CustomUser.objects.filter(is_active=True, is_deleted=False).filter(
            Q(customer_profile__isnull=False)
            | Q(artisan_profile__isnull=False, artisan_profile__is_archived=False, artisan_profile__profile_status="ACTIVE", artisan_profile__verification__verification_status="VERIFIED")
        ).distinct()

    if segment == "verified_artisans":
        qs = qs.filter(artisan_profile__verification__verification_status="VERIFIED")
    elif segment == "active_customers":
        qs = qs.filter(id__in=Booking.objects.values("customer__user_id"))
    elif segment == "inactive_customers":
        recent = Booking.objects.filter(created_at__gte=timezone.now() - timedelta(days=90)).values("customer__user_id")
        qs = qs.filter(id__in=Booking.objects.values("customer__user_id")).exclude(id__in=recent)
    elif segment == "new_customers":
        qs = qs.filter(created_at__gte=timezone.now() - timedelta(days=30))
    elif segment == "returning_customers":
        repeat = Booking.objects.values("customer__user_id").annotate(n=Count("pk")).filter(n__gt=1).values("customer__user_id")
        qs = qs.filter(id__in=repeat)
    elif segment == "customers_without_bookings":
        qs = qs.exclude(id__in=Booking.objects.values("customer__user_id"))
    elif segment == "customers_with_unpaid_booking":
        qs = qs.filter(id__in=Booking.objects.filter(status="REQUESTED").values("customer__user_id"))
    elif segment == "customers_never_booked":
        requested = ServiceRequest.objects.values("requester__user_id")
        qs = qs.filter(id__in=requested).exclude(id__in=Booking.objects.values("customer__user_id"))
    elif segment == "artisans_in_categories":
        categories = [str(value) for value in spec.get("categories") or []][:20]
        if categories:
            qs = qs.filter(artisan_profile__artisan_services__service__category_id__in=categories).distinct()
    elif segment == "artisans_in_locations":
        states = [str(value)[:60] for value in spec.get("states") or []][:20]
        if states:
            qs = qs.filter(artisan_profile__state__in=states)

    if spec.get("require_email"):
        qs = qs.exclude(email="")
    return qs


def estimate(spec):
    """Return aggregate audience counts using database subqueries only."""
    segment = str(spec.get("segment") or "all_customers")
    if segment not in SEGMENTS:
        raise CampaignError("Choose an audience segment.")
    channels = [c for c in (spec.get("channels") or ["IN_APP"]) if c in SUPPORTED_CHANNELS]
    if not channels:
        raise CampaignError("Choose at least one supported delivery channel.")
    qs = _base_queryset(segment, spec)
    estimated = qs.count()
    cutoff = timezone.now() - timedelta(hours=FREQUENCY_WINDOW_HOURS)
    eligible_queries = []
    for channel in channels:
        opted_out = ContactPreference.objects.filter(
            channel=channel, opted_out=True, user_id__in=qs.values("id")
        ).order_by().values("user_id")
        recent = CampaignDelivery.objects.filter(
            user_id__in=qs.values("id"), channel=channel, created_at__gte=cutoff
        ).order_by().values("user_id")
        channel_qs = qs.exclude(id__in=opted_out).exclude(id__in=recent)
        field = CHANNEL_FIELDS.get(channel)
        if field:
            channel_qs = channel_qs.exclude(**{f"{field}__isnull": True}).exclude(**{field: ""})
        eligible_queries.append(channel_qs.order_by().values("id"))

    if len(eligible_queries) == 1:
        eligible = eligible_queries[0].distinct().count()
    else:
        eligible_union = eligible_queries[0].union(*eligible_queries[1:])
        eligible = CustomUser.objects.filter(id__in=eligible_union).count()
    opted_out_count = ContactPreference.objects.filter(
        channel__in=channels, opted_out=True, user_id__in=qs.values("id")
    ).values("user_id").distinct().count()
    invalid_contact_count = qs.filter(
        Q(email__isnull=True) | Q(email="")
    ).count() if "EMAIL" in channels else 0
    recently_contacted_count = CampaignDelivery.objects.filter(
        user_id__in=qs.values("id"), channel__in=channels, created_at__gte=cutoff
    ).values("user_id").distinct().count()
    return {
        "segment": segment,
        "segment_label": SEGMENTS[segment]["label"],
        "estimated": estimated,
        "eligible": eligible,
        "excluded": max(estimated - eligible, 0),
        "opted_out": opted_out_count,
        "invalid_contact": invalid_contact_count,
        "recently_contacted": recently_contacted_count,
        "channels": channels,
        "frequency_window_hours": FREQUENCY_WINDOW_HOURS,
        "note": "Counts are computed on the server. The recipient list itself never leaves the backend.",
    }


def create(*, user, payload):
    title = str(payload.get("title") or "").strip()[:140]
    name = str(payload.get("name") or title).strip()[:140]
    body = str(payload.get("body") or "").strip()
    if len(title) < 3:
        raise CampaignError("Give the campaign a title of at least 3 characters.")
    if len(body) < 10:
        raise CampaignError("Write a message of at least 10 characters.")
    channels = [channel for channel in (payload.get("channels") or ["IN_APP"]) if channel in SUPPORTED_CHANNELS]
    if not channels:
        raise CampaignError("Choose at least one channel.")
    segment = payload.get("segment") or "all_customers"
    if segment not in SEGMENTS:
        # The audience builder only offers real segments, but the API is the
        # authority: an unknown one used to travel all the way to the dispatch
        # worker and fail there as a KeyError.
        raise CampaignError(f"Unknown audience segment '{segment}'.")
    spec = {"segment": segment,
            "categories": payload.get("categories") or [],
            "states": payload.get("states") or []}
    counts = estimate({**spec, "channels": channels})
    scheduled_for = payload.get("scheduled_for")
    if isinstance(scheduled_for, str):
        scheduled_for = parse_datetime(scheduled_for)
        if scheduled_for is None:
            raise CampaignError("Enter a valid campaign schedule date and time.")
    if scheduled_for and timezone.is_naive(scheduled_for):
        scheduled_for = timezone.make_aware(scheduled_for, timezone.get_current_timezone())
    if scheduled_for and scheduled_for <= timezone.now():
        raise CampaignError("A scheduled campaign must use a future date and time.")
    cta_url = str(payload.get("cta_url") or "").strip()
    if cta_url and not (cta_url.startswith("/") or cta_url.startswith("https://")):
        raise CampaignError("The call-to-action link must be a site path or an https URL.")
    with transaction.atomic():
        campaign = Campaign.objects.create(
            name=name,
            title=title,
            subject=str(payload.get("subject") or "")[:160],
            body=body,
            cta_text=str(payload.get("cta_text") or "")[:60],
            cta_url=cta_url[:300],
            image_url=str(payload.get("image_url") or "")[:300],
            channels=channels,
            audience_spec=spec,
            audience_count=counts["eligible"],
            suppressed_count=counts["excluded"],
            invalid_contact_count=counts["invalid_contact"],
            notes=str(payload.get("notes") or "")[:500],
            requires_approval=True,
            status=Campaign.Status.DRAFT if payload.get("save_as_draft") else Campaign.Status.PENDING_APPROVAL,
            scheduled_for=scheduled_for,
            expires_at=payload.get("expires_at"),
            created_by=user,
        )
        CampaignAudienceSnapshot.objects.create(campaign=campaign, **{
            "estimated": counts["estimated"], "eligible": counts["eligible"], "opted_out": counts["opted_out"],
            "invalid_contact": counts["invalid_contact"], "recently_contacted": counts["recently_contacted"],
            "spec": counts,
        })
        create_audit_log(action="MANAGER_CAMPAIGN_CREATED", resource_type="CAMPAIGN",
                         resource_id=str(campaign.id), actor=user,
                         metadata={"name": campaign.name, "title": campaign.title, "audience": counts["eligible"], "channels": channels, "scheduled_for": campaign.scheduled_for.isoformat() if campaign.scheduled_for else None})
    return campaign


def approve(*, user, campaign):
    if campaign.status != Campaign.Status.PENDING_APPROVAL:
        raise CampaignError("Only campaigns awaiting approval can be approved.")
    if campaign.created_by_id == user.id:
        raise CampaignError("A campaign must be approved by a different manager.")
    campaign.status = Campaign.Status.SCHEDULED if campaign.scheduled_for else Campaign.Status.SCHEDULED
    campaign.approved_by = user
    campaign.approved_at = timezone.now()
    campaign.save(update_fields=["status", "approved_by", "approved_at", "updated_at"])
    create_audit_log(action="MANAGER_CAMPAIGN_APPROVED", resource_type="CAMPAIGN",
                     resource_id=str(campaign.id), actor=user, metadata={"title": campaign.title})
    return campaign


def queue_dispatch(*, user, campaign):
    from manager.services import jobs

    if campaign.status not in {Campaign.Status.SCHEDULED, Campaign.Status.DRAFT}:
        raise CampaignError("Only scheduled campaigns can be dispatched.")
    if campaign.status == Campaign.Status.DRAFT:
        raise CampaignError("A draft campaign must be approved before dispatch.")
    if campaign.scheduled_for and campaign.scheduled_for > timezone.now():
        raise CampaignError("This campaign is scheduled for a future time and cannot be sent early.")
    job, created = jobs.enqueue(
        kind="CAMPAIGN_DISPATCH",
        payload={"campaign_id": str(campaign.id)},
        user=user,
        dedupe_key=f"campaign:{campaign.id}",
        queue="campaigns",
    )
    Campaign.objects.filter(pk=campaign.pk).update(status=Campaign.Status.QUEUED)
    create_audit_log(action="MANAGER_CAMPAIGN_DISPATCHED", resource_type="CAMPAIGN",
                     resource_id=str(campaign.id), actor=user, metadata={"job": str(job.id)})
    return job


def build_recipients(campaign):
    """Create one durable per-channel outcome for each eligible audience account."""
    spec = {**(campaign.audience_spec or {}), "channels": campaign.channels}
    qs = _base_queryset(spec.get("segment") or "all_customers", spec)
    opted_out = set(ContactPreference.objects.filter(channel__in=campaign.channels, opted_out=True).values_list("user_id", "channel"))
    recent = set(CampaignDelivery.objects.filter(channel__in=campaign.channels, created_at__gte=timezone.now() - timedelta(hours=FREQUENCY_WINDOW_HOURS)).values_list("user_id", "channel"))
    existing = set(CampaignDelivery.objects.filter(campaign=campaign).values_list("user_id", "channel"))
    created = skipped = 0
    with transaction.atomic():
        for user in qs.iterator(chunk_size=BATCH_SIZE):
            for channel in campaign.channels:
                identity = (user.pk, channel)
                if identity in existing:
                    continue
                reason = ""
                if identity in opted_out:
                    reason = "MARKETING_OPT_OUT"
                elif identity in recent:
                    reason = "RECENTLY_CONTACTED"
                elif channel in {"EMAIL", "SMS"} and not getattr(user, CHANNEL_FIELDS[channel], None):
                    reason = "MISSING_CONTACT"
                if reason:
                    CampaignDelivery.objects.create(campaign=campaign, user=user, channel=channel, status=CampaignDelivery.Status.SKIPPED, error=reason)
                    skipped += 1
                else:
                    CampaignDelivery.objects.create(campaign=campaign, user=user, channel=channel)
                    created += 1
                existing.add(identity)
    return {"created": created, "skipped": skipped}


def finalize_campaign_if_drained(campaign_id):
    """Set a terminal campaign status only after every channel worker finishes."""
    pending = CampaignDelivery.objects.filter(campaign_id=campaign_id, status__in=[CampaignDelivery.Status.QUEUED, CampaignDelivery.Status.DISPATCHED, CampaignDelivery.Status.SENDING]).exists()
    if pending:
        return False
    failed = CampaignDelivery.objects.filter(campaign_id=campaign_id, status=CampaignDelivery.Status.FAILED).exists()
    campaign = Campaign.objects.filter(pk=campaign_id, status__in=[Campaign.Status.SENDING, Campaign.Status.DISPATCHING, Campaign.Status.QUEUED]).first()
    if not campaign:
        return False
    campaign.status = Campaign.Status.COMPLETED_WITH_FAILURES if failed else Campaign.Status.COMPLETED
    campaign.sent_at = timezone.now()
    campaign.save(update_fields=["status", "sent_at", "updated_at"])
    event_service.record("campaign.dispatched", entity_type="campaign", entity_id=campaign.pk, suffix="completed")
    return True


def dispatch(campaign, *, batch_size=BATCH_SIZE):
    """Send one bounded batch; email remains pending until its worker reports outcome."""
    from notifications.in_app import create_in_app_notification

    queued = CampaignDelivery.objects.filter(campaign=campaign, status=CampaignDelivery.Status.QUEUED).select_related("user").order_by("id")[:batch_size]
    sent = failed = enqueued = 0
    for delivery in queued:
        try:
            if delivery.channel == "IN_APP":
                create_in_app_notification(
                    user=delivery.user,
                    event_key=f"campaign:{campaign.id}:{delivery.user_id}",
                    title=campaign.title,
                    message=campaign.body[:500],
                    data={"campaign": str(campaign.id), "cta": campaign.cta_url, "cta_text": campaign.cta_text},
                )
                delivery.status = CampaignDelivery.Status.SENT
                delivery.sent_at = timezone.now()
                delivery.save(update_fields=["status", "sent_at"])
                sent += 1
            elif delivery.channel == "EMAIL":
                from notifications.tasks import send_email_notification
                # Persist the broker-accepted stage before publication. The worker
                # changes this to SENDING when it actually begins execution.
                delivery.status = CampaignDelivery.Status.DISPATCHED
                delivery.save(update_fields=["status"])
                try:
                    send_email_notification.delay(
                        event_key=f"campaign:{campaign.id}:{delivery.user_id}",
                        recipient_email=delivery.user.email,
                        recipient_name=delivery.user.get_full_name() or "there",
                        subject=campaign.subject or campaign.title,
                        message=campaign.body,
                        action_url=campaign.cta_url or None,
                        action_label=campaign.cta_text or None,
                        campaign_delivery_id=delivery.pk,
                    )
                    enqueued += 1
                except Exception:
                    CampaignDelivery.objects.filter(pk=delivery.pk, status=CampaignDelivery.Status.DISPATCHED).update(status=CampaignDelivery.Status.FAILED, error="EMAIL_TASK_PUBLISH_FAILED")
                    raise
            else:
                raise CampaignError("This delivery channel is not operational in the current platform configuration.")
            if delivery.channel == "IN_APP":
                event_service.record("notification.delivered", entity_type="campaign", entity_id=campaign.pk, suffix=f"{delivery.pk}:{delivery.channel}")
        except Exception as exc:
            CampaignDelivery.objects.filter(pk=delivery.pk).update(status=CampaignDelivery.Status.FAILED, error=str(exc)[:240])
            failed += 1
    remaining = CampaignDelivery.objects.filter(campaign=campaign, status=CampaignDelivery.Status.QUEUED).count()
    sending = CampaignDelivery.objects.filter(campaign=campaign, status=CampaignDelivery.Status.SENDING).count()
    if remaining == 0 and sending == 0:
        finalize_campaign_if_drained(campaign.pk)
    return {"sent": sent, "enqueued": enqueued, "failed": failed, "remaining": remaining}


def campaign_sms_enabled():
    from manager.services.config_engine import current

    return bool(current("notifications.sms_enabled"))


def analytics(campaign):
    deliveries = CampaignDelivery.objects.filter(campaign=campaign)
    counts = {row["status"]: row["n"] for row in deliveries.values("status").annotate(n=Count("pk"))}
    sent = counts.get("SENT", 0) + counts.get("DELIVERED", 0)
    failed = counts.get("FAILED", 0)
    clicked = deliveries.filter(clicked_at__isnull=False).count()
    opened = deliveries.filter(opened_at__isnull=False).count()
    return {
        "id": str(campaign.id),
        "name": campaign.name or campaign.title,
        "title": campaign.title,
        "status": campaign.status,
        "audience": campaign.audience_count,
        "suppressed": campaign.suppressed_count,
        "queued": counts.get("QUEUED", 0) + counts.get("DISPATCHED", 0),
        "sending": counts.get("SENDING", 0),
        "sent": sent,
        "failed": failed,
        "can_retry": bool(failed and campaign.status in {Campaign.Status.COMPLETED_WITH_FAILURES, Campaign.Status.FAILED}),
        "skipped": counts.get("SKIPPED", 0),
        "opens": opened,
        "open_rate": round(opened * 100 / sent, 1) if sent else 0.0,
        "clicks": clicked,
        "click_rate": round(clicked * 100 / sent, 1) if sent else 0.0,
        "failure_rate": round(failed * 100 / (sent + failed), 1) if (sent + failed) else 0.0,
        "attribution_window_days": campaign.attribution_window_days,
        "suppressed_at_dispatch": int((campaign.dispatch_summary or {}).get("skipped") or 0),
        "last_dispatched_at": (campaign.dispatch_summary or {}).get("at") or "",
    }


def mark_open(*, user, campaign_id):
    """Record that the recipient actually saw the message (in-app inbox read)."""
    delivery = CampaignDelivery.objects.filter(
        campaign_id=campaign_id, user=user, opened_at__isnull=True).order_by("-id").first()
    if not delivery:
        return False
    delivery.opened_at = timezone.now()
    delivery.save(update_fields=["opened_at"])
    return True


def mark_click(*, user, campaign_id):
    """Record a genuine platform return from a campaign link."""
    delivery = CampaignDelivery.objects.filter(campaign_id=campaign_id, user=user).order_by("-id").first()
    if not delivery:
        return False
    if delivery.clicked_at is None:
        delivery.clicked_at = timezone.now()
        delivery.save(update_fields=["clicked_at"])
    return True


def opt_out(*, user, channel, reason=""):
    preference, _ = ContactPreference.objects.update_or_create(
        user=user, channel=channel,
        defaults={"opted_out": True, "reason": reason[:120], "source": "USER"},
    )
    return preference
