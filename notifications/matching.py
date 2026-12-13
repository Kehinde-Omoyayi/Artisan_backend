from django.db.models import Q, Exists, OuterRef

from home.models import ArtisanService
from profiles.performance import annotate_artisan_booking_performance

def get_matching_artisans(service_request):
    from services.models import ArtisanRequestDismissal
    hidden = ArtisanRequestDismissal.objects.filter(request=service_request, artisan_id=OuterRef('artisan_id'))
    matching_services = annotate_artisan_booking_performance(
        ArtisanService.objects,
        artisan_lookup="artisan_id",
    )
    return (
        matching_services
        .filter(
            service__category_id=service_request.category_id,
            service__is_active=True,
            artisan__profile_status="ACTIVE",
            artisan__verification__verification_status="VERIFIED",
            artisan__user__is_active=True,
        )
        .filter(
            Q(location_id=service_request.location_id)
            | Q(location__isnull=True)
            | Q(available_anywhere=True)
        )
        .filter(~Exists(hidden))
        .select_related("artisan__user")
        .order_by("-artisan__average_rating", "-performance_completion_rate")
        .distinct()
    )
