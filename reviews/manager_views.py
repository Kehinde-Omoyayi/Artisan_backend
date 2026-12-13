"""Staff-only review inbox and private improvement workflow."""
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Avg, Count, Q
from django.db.models.functions import TruncMonth
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_date
from rest_framework import serializers
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from core.services import create_audit_log
from manager.views import ManagerAPIView
from manager.models import ManagerProfile

from .models import Review, ReviewManagement

User = get_user_model()


class ReviewManagementUpdateSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=ReviewManagement.Status.choices, required=False)
    internal_notes = serializers.CharField(max_length=8000, required=False, allow_blank=True, trim_whitespace=False)
    improvement_suggestion = serializers.CharField(max_length=4000, required=False, allow_blank=True, trim_whitespace=False)
    assigned_to = serializers.IntegerField(required=False, allow_null=True)
    follow_up_at = serializers.DateTimeField(required=False, allow_null=True)


class ManagerReviewAPIView(ManagerAPIView):
    required_permission = "reviews.view"

    @staticmethod
    def _queryset():
        return Review.objects.select_related(
            "customer",
            "artisan__user",
            "booking",
            "booking__request__service",
            "booking__request__category",
            "booking__request__location",
            "management__assigned_to",
            "management__reviewed_by",
        )

    @staticmethod
    def _customer_label(user):
        first = (getattr(user, "first_name", "") or "").strip()
        last = (getattr(user, "last_name", "") or "").strip()
        initials = f"{first[:1]}.{last[:1]}." if first and last else f"{first[:1]}." if first else ""
        return initials or "Customer"

    @staticmethod
    def _artisan_label(artisan):
        business = (getattr(artisan, "business_name", "") or "").strip()
        user = getattr(artisan, "user", None)
        personal = f"{getattr(user, 'first_name', '')} {getattr(user, 'last_name', '')}".strip()
        return business or personal or "Artisan"

    @staticmethod
    def _service_label(booking):
        request = getattr(booking, "request", None)
        service = getattr(getattr(request, "service", None), "name", "")
        category = getattr(getattr(request, "category", None), "name", "")
        return service or category or "Completed service"

    @staticmethod
    def _workflow(review):
        try:
            record = review.management
        except ReviewManagement.DoesNotExist:
            record = None
        return record

    def _serialize(self, review, *, detail=False):
        record = self._workflow(review)
        booking_id = str(review.booking_id)
        artisan_user = review.artisan.user
        assigned_to = getattr(record, "assigned_to", None) if record else None
        payload = {
            "id": review.pk,
            "booking_reference": f"BK-{booking_id[-8:].upper()}",
            "booking_id": booking_id,
            "customer_label": self._customer_label(review.customer),
            "artisan_id": str(review.artisan_id),
            "artisan_name": self._artisan_label(review.artisan),
            "service_name": self._service_label(review.booking),
            "rating": review.rating,
            "comment": review.comment,
            "created_at": review.created_at.isoformat(),
            "status": record.status if record else ReviewManagement.Status.NEW,
            "status_label": record.get_status_display() if record else ReviewManagement.Status.NEW.label,
            "is_unreviewed": not bool(record and record.reviewed_at),
            "internal_notes": record.internal_notes if record else "",
            "improvement_suggestion": record.improvement_suggestion if record else "",
            "assigned_to": assigned_to.pk if assigned_to else None,
            "assigned_to_name": (assigned_to.get_full_name() or "Manager") if assigned_to else "",
            "reviewed_at": record.reviewed_at.isoformat() if record and record.reviewed_at else None,
            "reviewed_by_name": (record.reviewed_by.get_full_name() or "Manager") if record and record.reviewed_by else "",
            "follow_up_at": record.follow_up_at.isoformat() if record and record.follow_up_at else None,
            "resolved_at": record.resolved_at.isoformat() if record and record.resolved_at else None,
            "updated_at": record.updated_at.isoformat() if record else review.updated_at.isoformat(),
        }
        if detail:
            request = review.booking.request
            payload["booking"] = {
                "reference": payload["booking_reference"],
                "status": review.booking.status,
                "created_at": review.booking.created_at.isoformat(),
                "completed_at": review.booking.finalized_at.isoformat() if review.booking.finalized_at else None,
                "service_description": (request.description or "")[:3000],
                "location": ", ".join(part for part in (getattr(request.location, "area", ""), getattr(request.location, "state", "")) if part) if request.location_id else "",
            }
            payload["customer_label"] = self._customer_label(review.customer)
            payload["artisan"] = {"id": str(review.artisan_id), "name": self._artisan_label(review.artisan)}
        return payload


class ManagerReviewListView(ManagerReviewAPIView):
    """Searchable, paginated review inbox with real rating aggregates."""

    def get(self, request):
        queryset = self._queryset()
        search = str(request.query_params.get("search") or "").strip()[:100]
        if search:
            queryset = queryset.filter(
                Q(comment__icontains=search)
                | Q(booking_id__icontains=search)
                | Q(artisan__business_name__icontains=search)
                | Q(artisan__user__first_name__icontains=search)
                | Q(artisan__user__last_name__icontains=search)
            )

        rating = str(request.query_params.get("rating") or "").strip()
        if rating:
            try:
                rating_value = int(rating)
            except ValueError as exc:
                raise ValidationError({"rating": "Choose a rating from 1 to 5."}) from exc
            if rating_value not in range(1, 6):
                raise ValidationError({"rating": "Choose a rating from 1 to 5."})
            queryset = queryset.filter(rating=rating_value)

        status_filter = str(request.query_params.get("status") or "").strip().upper()
        allowed_statuses = {value for value, _label in ReviewManagement.Status.choices}
        if status_filter:
            if status_filter not in allowed_statuses:
                raise ValidationError({"status": "Choose a valid review management status."})
            if status_filter == ReviewManagement.Status.NEW:
                queryset = queryset.filter(Q(management__isnull=True) | Q(management__status=status_filter))
            else:
                queryset = queryset.filter(management__status=status_filter)

        artisan = str(request.query_params.get("artisan") or "").strip()
        if artisan:
            queryset = queryset.filter(artisan_id=artisan)

        for key, operator in (("date_from", "gte"), ("date_to", "lte")):
            raw = str(request.query_params.get(key) or "").strip()
            if raw:
                value = parse_date(raw)
                if not value:
                    raise ValidationError({key: "Enter a valid date in YYYY-MM-DD format."})
                queryset = queryset.filter(**{f"created_at__date__{operator}": value})

        queryset = queryset.order_by("-created_at", "-pk")
        aggregate = queryset.aggregate(total=Count("pk"), average_rating=Avg("rating"))
        distribution = {str(star): 0 for star in range(1, 6)}
        for row in queryset.values("rating").annotate(count=Count("pk")):
            distribution[str(row["rating"])] = row["count"]
        unreviewed_count = queryset.filter(Q(management__isnull=True) | Q(management__reviewed_at__isnull=True)).count()
        six_months_ago = timezone.now() - timedelta(days=183)
        monthly = (
            queryset.filter(created_at__gte=six_months_ago)
            .annotate(month=TruncMonth("created_at"))
            .values("month")
            .annotate(count=Count("pk"), average_rating=Avg("rating"))
            .order_by("month")
        )
        trends = [
            {"month": row["month"].date().isoformat() if row["month"] else "", "count": row["count"], "average_rating": round(float(row["average_rating"] or 0), 2)}
            for row in monthly
        ]
        rating_distribution_bars = [
            {
                "rating": star,
                "count": distribution[str(star)],
                "percent": round(distribution[str(star)] * 100 / total) if total else 0,
            }
            for star in range(5, 0, -1)
        ]

        try:
            limit = min(100, max(1, int(request.query_params.get("limit") or 25)))
            offset = max(0, int(request.query_params.get("offset") or 0))
        except (TypeError, ValueError):
            raise ValidationError({"pagination": "Limit and offset must be whole numbers."}) from None
        total = aggregate["total"] or 0
        rows = queryset[offset:offset + limit]
        results = [self._serialize(row) for row in rows]
        return Response({
            "count": total,
            "limit": limit,
            "offset": offset,
            "next_offset": offset + limit if offset + limit < total else None,
            "previous_offset": max(0, offset - limit) if offset else None,
            "summary": {
                "total_reviews": total,
                "average_rating": round(float(aggregate["average_rating"] or 0), 2),
                "unreviewed_count": unreviewed_count,
                "rating_distribution": distribution,
                "rating_distribution_bars": rating_distribution_bars,
                "monthly_trend": trends,
            },
            "eligible_assignees": [
                {"id": profile.user_id, "name": profile.user.get_full_name() or "Manager"}
                for profile in ManagerProfile.objects.select_related("user", "role").filter(
                    is_suspended=False, user__is_active=True
                )
                if "reviews.manage" in (profile.role.permissions or [])
            ],
            "results": results,
        })


class ManagerReviewDetailView(ManagerReviewAPIView):
    def get(self, request, review_id):
        review = get_object_or_404(self._queryset(), pk=review_id)
        return Response(self._serialize(review, detail=True))

    def patch(self, request, review_id):
        # Writing private notes and changing a workflow status needs the more
        # restrictive review-management permission, not merely inbox access.
        from manager.services import auth as auth_service
        auth_service.require_perm(request.user, "reviews.manage")

        serializer = ReviewManagementUpdateSerializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        values = dict(serializer.validated_data)
        assigned_to_id = values.pop("assigned_to", serializers.empty)
        with transaction.atomic():
            review = get_object_or_404(self._queryset().select_for_update(of=("self",)), pk=review_id)
            record, _ = ReviewManagement.objects.select_for_update().get_or_create(review=review)
            if assigned_to_id is not serializers.empty:
                if assigned_to_id is None:
                    record.assigned_to = None
                else:
                    assignee = User.objects.filter(pk=assigned_to_id, is_active=True).first()
                    if not assignee or not auth_service.is_manager(assignee) or not auth_service.has_perm(assignee, "reviews.manage"):
                        raise ValidationError({"assigned_to": "Choose an active manager with review-management access."})
                    record.assigned_to = assignee
            for field in ("internal_notes", "improvement_suggestion", "follow_up_at", "status"):
                if field in values:
                    setattr(record, field, values[field])
            if record.status == ReviewManagement.Status.NEW:
                record.reviewed_at = None
                record.reviewed_by = None
                record.resolved_at = None
            else:
                if record.reviewed_at is None:
                    record.reviewed_at = timezone.now()
                    record.reviewed_by = request.user
                if record.status == ReviewManagement.Status.RESOLVED:
                    if record.resolved_at is None:
                        record.resolved_at = timezone.now()
                else:
                    record.resolved_at = None
            record.updated_by = request.user
            record.save()

        create_audit_log(
            action="MANAGER_REVIEW_WORKFLOW_UPDATED",
            resource_type="Review",
            resource_id=str(review.pk),
            actor=request.user,
            metadata={"status": record.status, "assigned_to": record.assigned_to_id},
        )
        review = self._queryset().get(pk=review.pk)
        return Response(self._serialize(review, detail=True))
