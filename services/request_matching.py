"""One source of truth for artisan request visibility and response eligibility."""
from django.db.models import Exists, OuterRef, Q
from home.models import ArtisanService
from .models import ArtisanRequestDismissal, ServiceRequest


def matching_offerings_for(artisan):
    """Active, verified service offerings capable of responding to a request."""
    return ArtisanService.objects.filter(
        artisan=artisan,
        artisan__profile_status="ACTIVE",
        artisan__verification__verification_status="VERIFIED",
        artisan__user__is_active=True,
        service__is_active=True,
        service__category_id=OuterRef("category_id"),
    ).filter(
        Q(location_id=OuterRef("location_id"))
        | Q(location__isnull=True)
        | Q(available_anywhere=True)
    )


def _exclude_dismissed(queryset, artisan, include_dismissed):
    if include_dismissed:
        return queryset
    hidden = ArtisanRequestDismissal.objects.filter(artisan=artisan, request_id=OuterRef("pk"))
    return queryset.filter(~Exists(hidden))


def matched_requests_for(artisan, *, include_dismissed=False):
    """Requests matching this artisan's active service and its coverage rules."""
    queryset = ServiceRequest.objects.filter(
        Exists(matching_offerings_for(artisan)),
        status=ServiceRequest.Status.OPEN,
    ).select_related("requester", "service", "category", "location")
    return _exclude_dismissed(queryset, artisan, include_dismissed)


def marketplace_requests_for(artisan, *, include_dismissed=False):
    """All open marketplace requests, annotated with the existing response gate.

    Browsing is intentionally marketplace-wide. The existing conversation claim
    service remains the authority for service/location eligibility; ``can_respond``
    lets the UI show that distinction without exposing requester contact details.
    """
    queryset = (
        ServiceRequest.objects.filter(status=ServiceRequest.Status.OPEN)
        .exclude(requester_id=artisan.user_id)
        .annotate(can_respond=Exists(matching_offerings_for(artisan)))
        .select_related("requester", "service", "category", "location")
    )
    return _exclude_dismissed(queryset, artisan, include_dismissed)
