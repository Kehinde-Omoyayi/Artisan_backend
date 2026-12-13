"""Live artisan booking-performance metrics shared by profile API surfaces.

The lifetime Services Completed metric counts unique Booking rows in the
authoritative COMPLETED state. Public completion/cancellation rates continue to
use every booking record for their denominator; active, disputed and rejected
rows remain in the denominator but are not misclassified as either outcome.
"""

from django.db.models import (
    Case, Count, ExpressionWrapper, F, FloatField, IntegerField, OuterRef, Q,
    Subquery, Value, When,
)
from django.db.models.functions import Coalesce

from booking.models import Booking


COMPLETED_STATUS = Booking.Status.COMPLETED
CANCELLED_STATUS = Booking.Status.CANCELLED


def annotate_artisan_booking_performance(queryset, *, artisan_lookup="pk"):
    """Add outcome counts and a sortable rate without multiplying joins.

    ``artisan_lookup`` is ``pk`` for ArtisanProfile querysets and ``artisan_id``
    for ArtisanService querysets.
    """

    def count_for(status=None):
        rows = Booking.objects.filter(artisan_id=OuterRef(artisan_lookup))
        if status is not None:
            rows = rows.filter(status=status)
        return (
            rows.order_by()
            .values("artisan_id")
            .annotate(total=Count("pk"))
            .values("total")[:1]
        )

    queryset = queryset.annotate(
        _performance_booking_count=Coalesce(
            Subquery(count_for(), output_field=IntegerField()),
            Value(0),
            output_field=IntegerField(),
        ),
        _performance_completed_count=Coalesce(
            Subquery(count_for(COMPLETED_STATUS), output_field=IntegerField()),
            Value(0),
            output_field=IntegerField(),
        ),
        _performance_cancelled_count=Coalesce(
            Subquery(count_for(CANCELLED_STATUS), output_field=IntegerField()),
            Value(0),
            output_field=IntegerField(),
        ),
    )
    return queryset.annotate(
        performance_completion_rate=Case(
            When(
                _performance_booking_count__gt=0,
                then=ExpressionWrapper(
                    F("_performance_completed_count") * Value(100.0)
                    / F("_performance_booking_count"),
                    output_field=FloatField(),
                ),
            ),
            default=Value(0.0),
            output_field=FloatField(),
        )
    )


def artisan_booking_performance(artisan):
    """Return current completion/cancellation rates from booking lifecycle rows.

    Rates match the platform's established manager analytics:
      completion rate = COMPLETED / all booking records
      cancellation rate = CANCELLED / all booking records

    REQUESTED, ACCEPTED, IN_PROGRESS, COMPLETION_REQUESTED, DISPUTED and
    REJECTED rows remain in the denominator but do not enter either numerator.
    """
    total = getattr(artisan, "_performance_booking_count", None)
    completed = getattr(artisan, "_performance_completed_count", None)
    cancelled = getattr(artisan, "_performance_cancelled_count", None)

    if total is None or completed is None or cancelled is None:
        counts = Booking.objects.filter(artisan_id=artisan.pk).aggregate(
            total=Count("pk"),
            completed=Count("pk", filter=Q(status=COMPLETED_STATUS)),
            cancelled=Count("pk", filter=Q(status=CANCELLED_STATUS)),
        )
        total = counts["total"] or 0
        completed = counts["completed"] or 0
        cancelled = counts["cancelled"] or 0

    total = max(0, int(total or 0))
    completed = max(0, int(completed or 0))
    cancelled = max(0, int(cancelled or 0))
    if not total:
        completion_rate = cancellation_rate = 0.0
    else:
        completion_rate = round(completed * 100.0 / total, 1)
        cancellation_rate = round(cancelled * 100.0 / total, 1)

    return {
        "booking_count": total,
        "completed_count": completed,
        "cancelled_count": cancelled,
        "completion_rate": completion_rate,
        "cancellation_rate": cancellation_rate,
    }


def completed_services_count_by_artisan(artisan_ids):
    """Return lifetime completed-booking totals for a bounded set of artisans.

    The authoritative unit is a unique Booking row whose status is COMPLETED.
    Grouping once avoids per-card queries in promoted discovery responses.
    """
    ids = list(dict.fromkeys(value for value in artisan_ids if value is not None))
    if not ids:
        return {}

    rows = (
        Booking.objects.filter(artisan_id__in=ids, status=COMPLETED_STATUS)
        .order_by()
        .values("artisan_id")
        .annotate(total=Count("pk"))
    )
    return {row["artisan_id"]: int(row["total"] or 0) for row in rows}
