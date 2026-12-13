"""Manager-console access to the existing support-case workflow.

This is an adapter over SupportCase and SupportCaseEvent, not a parallel ticket
model. It uses the manager permission catalogue and delegates all state changes
that affect booking or payment integrity to the existing support services.
"""
from datetime import timedelta

from django.db import transaction
from django.db.models import F, Max, OuterRef, Q, Subquery
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_date
from rest_framework import serializers
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from core.services import create_audit_log
from manager.views import ManagerAPIView

from . import services as support_services
from .models import SupportCase, SupportCaseEvent, SupportCaseReadReceipt


class ManagerComplaintActionSerializer(serializers.Serializer):
    action = serializers.ChoiceField(choices=(
        ("message", "Public reply"),
        ("note", "Private note"),
        ("claim", "Claim case"),
        ("priority", "Change priority"),
        ("resolve", "Resolve case"),
        ("close", "Close case"),
    ))
    message = serializers.CharField(min_length=2, max_length=5000, required=False, trim_whitespace=True)
    note = serializers.CharField(min_length=2, max_length=5000, required=False, trim_whitespace=True)
    priority = serializers.ChoiceField(choices=SupportCase.Priority.choices, required=False)
    resolution_code = serializers.ChoiceField(choices=SupportCase.ResolutionCode.choices, required=False)
    resolution_note = serializers.CharField(min_length=2, max_length=5000, required=False, trim_whitespace=True)

    def validate(self, attrs):
        action = attrs["action"]
        required = {
            "message": "message",
            "note": "note",
            "priority": "priority",
            "resolve": "resolution_code",
        }.get(action)
        if required and not attrs.get(required):
            raise serializers.ValidationError({required: "This field is required for the selected action."})
        if action == "resolve" and not attrs.get("resolution_note"):
            raise serializers.ValidationError({"resolution_note": "Enter the resolution outcome."})
        return attrs


class ManagerComplaintAPIView(ManagerAPIView):
    required_permission = "support.view"

    @staticmethod
    def _queryset():
        return SupportCase.objects.select_related(
            "opened_by",
            "assigned_to",
            "booking__customer__user",
            "booking__artisan__user",
            "booking__request",
            "conversation__customer",
            "conversation__artisan__user",
            "promotion_campaign__artisan__user",
        )

    @staticmethod
    def _person_label(user):
        if not user:
            return "Unknown participant"
        first = (getattr(user, "first_name", "") or "").strip()
        last = (getattr(user, "last_name", "") or "").strip()
        if first and last:
            return f"{first[:1]}.{last[:1]}."
        if first:
            return f"{first[:1]}."
        return "Participant"

    @classmethod
    def _submitter_label(cls, case):
        user = case.opened_by
        if case.booking_id:
            if user.pk == case.booking.customer.user_id:
                return f"Customer {cls._person_label(user)}"
            if user.pk == case.booking.artisan.user_id:
                return f"Artisan {cls._person_label(user)}"
        if case.conversation_id:
            if user.pk == case.conversation.customer_id:
                return f"Customer {cls._person_label(user)}"
            if case.conversation.artisan_id and user.pk == case.conversation.artisan.user_id:
                return f"Artisan {cls._person_label(user)}"
        if case.promotion_campaign_id:
            if user.pk == case.promotion_campaign.artisan.user_id:
                return f"Artisan {cls._person_label(user)}"
        return cls._person_label(user)

    @staticmethod
    def _booking_reference(case):
        return f"BK-{str(case.booking_id)[-8:].upper()}" if case.booking_id else ""

    @classmethod
    def _summary(cls, case):
        last_event = getattr(case, "latest_event_at", None)
        read_at = getattr(case, "manager_read_at", None)
        return {
            "id": case.pk,
            "reference": case.reference,
            "case_type": case.case_type,
            "case_type_label": case.get_case_type_display(),
            "status": case.status,
            "status_label": case.get_status_display(),
            "priority": case.priority,
            "priority_label": case.get_priority_display(),
            "subject": case.subject,
            "description_preview": (case.description or "")[:220],
            "submitter_label": cls._submitter_label(case),
            "booking_reference": cls._booking_reference(case),
            "assigned_to_name": case.assigned_to.get_full_name() if case.assigned_to else "",
            "created_at": case.created_at.isoformat(),
            "updated_at": case.updated_at.isoformat(),
            "latest_activity_at": last_event.isoformat() if last_event else None,
            "is_unread": bool(not read_at or (last_event and last_event > read_at)),
        }

    @classmethod
    def _detail(cls, case, user):
        data = cls._summary(case)
        data.update({
            "description": case.description,
            "resolution_code": case.resolution_code or "",
            "resolution_code_label": case.get_resolution_code_display() if case.resolution_code else "",
            "resolution_note": case.resolution_note,
            "resolved_at": case.resolved_at.isoformat() if case.resolved_at else None,
            "closed_at": case.closed_at.isoformat() if case.closed_at else None,
            "events": [
                {
                    "id": event.pk,
                    "action": event.action,
                    "action_label": event.action.replace("_", " ").title(),
                    "note": event.note,
                    "performed_by": cls._person_label(event.performed_by),
                    "visibility": (event.metadata or {}).get("visibility", "INTERNAL" if event.action == "CASE_NOTE_ADDED" else "SYSTEM"),
                    "sender_role": (event.metadata or {}).get("sender_role", ""),
                    "created_at": event.created_at.isoformat(),
                }
                for event in case.events.select_related("performed_by").order_by("created_at", "pk")
            ],
        })
        return data

    def get(self, request):
        read_receipt = SupportCaseReadReceipt.objects.filter(
            case_id=OuterRef("pk"), user=request.user
        ).values("read_at")[:1]
        queryset = self._queryset().annotate(
            latest_event_at=Max("events__created_at"),
            manager_read_at=Subquery(read_receipt),
        ).order_by("-updated_at", "-pk")

        search = str(request.query_params.get("search") or "").strip()[:100]
        if search:
            queryset = queryset.filter(
                Q(reference__icontains=search)
                | Q(subject__icontains=search)
                | Q(description__icontains=search)
                | Q(opened_by__first_name__icontains=search)
                | Q(opened_by__last_name__icontains=search)
            )

        for key, field, choices in (
            ("status", "status", {v for v, _ in SupportCase.Status.choices}),
            ("priority", "priority", {v for v, _ in SupportCase.Priority.choices}),
            ("case_type", "case_type", {v for v, _ in SupportCase.CaseType.choices}),
        ):
            value = str(request.query_params.get(key) or "").strip().upper()
            if value:
                if value not in choices:
                    raise ValidationError({key: "Choose a valid filter value."})
                queryset = queryset.filter(**{field: value})

        if request.query_params.get("unread") == "1":
            queryset = queryset.filter(Q(manager_read_at__isnull=True) | Q(latest_event_at__gt=F("manager_read_at")))

        for key, operator in (("date_from", "gte"), ("date_to", "lte")):
            raw = str(request.query_params.get(key) or "").strip()
            if raw:
                parsed = parse_date(raw)
                if parsed is None:
                    raise ValidationError({key: "Enter a valid date in YYYY-MM-DD format."})
                queryset = queryset.filter(**{f"created_at__date__{operator}": parsed})

        try:
            limit = min(100, max(1, int(request.query_params.get("limit") or 25)))
            offset = max(0, int(request.query_params.get("offset") or 0))
        except (TypeError, ValueError):
            raise ValidationError({"pagination": "Limit and offset must be whole numbers."}) from None

        total = queryset.count()
        rows = list(queryset[offset:offset + limit])
        return Response({
            "count": total,
            "limit": limit,
            "offset": offset,
            "next_offset": offset + limit if offset + limit < total else None,
            "previous_offset": max(0, offset - limit) if offset else None,
            "unread_count": queryset.filter(Q(manager_read_at__isnull=True) | Q(latest_event_at__gt=F("manager_read_at"))).count(),
            "results": [self._summary(case) for case in rows],
        })


class ManagerComplaintListView(ManagerComplaintAPIView):
    """Dedicated list endpoint for the manager complaints inbox."""


class ManagerComplaintDetailView(ManagerComplaintAPIView):
    def get(self, request, case_id):
        receipt = SupportCaseReadReceipt.objects.filter(case_id=case_id, user=request.user).first()
        queryset = self._queryset().annotate(
            latest_event_at=Max("events__created_at"),
            manager_read_at=Subquery(
                SupportCaseReadReceipt.objects.filter(case_id=OuterRef("pk"), user=request.user).values("read_at")[:1]
            ),
        )
        case = get_object_or_404(queryset, pk=case_id)
        if receipt:
            case.manager_read_at = receipt.read_at
        return Response(self._detail(case, request.user))


class ManagerComplaintReadView(ManagerComplaintAPIView):
    def post(self, request, case_id):
        case = get_object_or_404(SupportCase.objects.only("pk"), pk=case_id)
        SupportCaseReadReceipt.objects.update_or_create(
            case=case, user=request.user, defaults={"read_at": timezone.now()}
        )
        return Response({"detail": "Case marked as read."})


class ManagerComplaintActionView(ManagerAPIView):
    required_permission = "support.manage"
    rate_limit = "write"

    def post(self, request, case_id):
        serializer = ManagerComplaintActionSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        values = serializer.validated_data
        action = values["action"]
        with transaction.atomic():
            case = get_object_or_404(SupportCase.objects.select_for_update(of=("self",)), pk=case_id)
            try:
                if action == "message":
                    support_services.send_case_message(
                        case=case, sender=request.user, message=values["message"], manager_authorized=True
                    )
                elif action == "note":
                    support_services.add_case_note(
                        case=case, staff_user=request.user, note=values["note"], manager_authorized=True
                    )
                elif action == "claim":
                    support_services.claim_support_case(
                        case=case, staff_user=request.user, manager_authorized=True
                    )
                elif action == "priority":
                    if case.status == SupportCase.Status.CLOSED:
                        raise ValueError("A closed case cannot have its priority changed.")
                    case.priority = values["priority"]
                    case.save(update_fields=["priority", "updated_at"])
                    SupportCaseEvent.objects.create(
                        case=case, action="CASE_PRIORITY_CHANGED", performed_by=request.user,
                        note=f"Priority changed to {case.get_priority_display()}.",
                        metadata={"priority": case.priority},
                    )
                    create_audit_log(
                        action="SUPPORT_CASE_PRIORITY_CHANGED", resource_type="SupportCase",
                        resource_id=str(case.pk), actor=request.user, metadata={"priority": case.priority},
                    )
                elif action == "resolve":
                    case = support_services.resolve_support_case(
                        case=case, staff_user=request.user,
                        resolution_code=values["resolution_code"],
                        resolution_note=values["resolution_note"], manager_authorized=True,
                    )
                elif action == "close":
                    case = support_services.close_support_case(
                        case=case, staff_user=request.user, manager_authorized=True
                    )
            except ValueError as exc:
                raise ValidationError({"detail": str(exc)}) from exc

        queryset = ManagerComplaintAPIView._queryset().annotate(
            latest_event_at=Max("events__created_at"),
            manager_read_at=Subquery(
                SupportCaseReadReceipt.objects.filter(case_id=OuterRef("pk"), user=request.user).values("read_at")[:1]
            ),
        )
        case = queryset.get(pk=case_id)
        return Response(ManagerComplaintAPIView._detail(case, request.user))
