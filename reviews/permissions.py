from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import BasePermission, SAFE_METHODS


class RequireMandatoryArtisanReview(BasePermission):
    """Gate protected customer writes while a completed booking awaits its review.

    Read-only navigation, account security and the review API remain accessible.
    Apply to marketplace write endpoints that initiate or mutate service work.
    """
    message = "Submit your required artisan review before starting or changing another service."
    code = "MANDATORY_ARTISAN_REVIEW_REQUIRED"

    def has_permission(self, request, view):
        user = getattr(request, "user", None)
        if not user or not user.is_authenticated or request.method in SAFE_METHODS:
            return True
        from booking.models import Booking
        pending = Booking.objects.filter(
            customer__user_id=user.pk,
            status=Booking.Status.COMPLETED,
        ).filter(review__isnull=True).order_by("created_at").values("pk").first()
        if not pending:
            return True
        raise PermissionDenied(
            detail=f"{self.message} Booking {pending['pk']} is awaiting your review.",
            code=self.code,
        )
