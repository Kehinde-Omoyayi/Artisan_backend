import logging
from datetime import date, time as datetime_time, timedelta
from decimal import Decimal, InvalidOperation

from django.db import IntegrityError, transaction
from django.db.models import OuterRef, Q, Subquery
from django.conf import settings
from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError

from booking.models import Booking, BookingStatusHistory
from home.models import (
    ArtisanProfile,
    ArtisanService,
    CustomerProfile,
    Service,
    ServiceCategory,
    Locations,
)
from payments.services import COMMITTED_PAYMENT_STATUSES, prepare_booking_payment
from support.services import create_support_case
from support.models import SupportCase
from services.models import ServiceRequest

from notifications.events import (
    notify_offer_edited,
    notify_offer_received,
    notify_offer_resolved,
    notify_offer_revision_requested,
    notify_offer_withdrawn,
)

from .events import money_text, record_booking_event, record_conversation_event
from .models import (
    Conversation,
    ConversationAttachment,
    ConversationReadState,
    Message,
    Offer,
    OfferMaterial,
    OfferRevision,
)
from .security import MAX_ATTACHMENTS_PER_MESSAGE, validate_attachment
from .state import derive_conversation_state
from core.audit import audit_request_action
from core.pricing import (
    MIN_INDIVIDUAL_PRICE,
    MIN_INDIVIDUAL_PRICE_MESSAGE,
)
from core.state import BOOKING_ACTIVE_STATUSES

logger = logging.getLogger(__name__)


REQUEST_FIELDS = {
    "service_id",
    "category_id",
    "description",
    "location_id",
    "preferred_date",
    "preferred_time_start",
    "preferred_time_end",
    "preferred_time_note",
    "urgency",
    "budget",
    "budget_unknown",
    "additional_details",
    "country",
    "state",
    "area",
}


def get_conversation_for_user(*, user, conversation_id, lock=False):
    queryset = Conversation.objects.select_related(
        "customer",
        "artisan__user",
        "service_request__category",
        "service_request__location",
        "service_request__service",
    ).prefetch_related("participants__artisan_profile")
    if lock:
        queryset = queryset.select_for_update(of=("self",))
    conversation = (
        queryset.filter(id=conversation_id)
        .filter(Q(participants=user) | Q(customer=user) | Q(artisan__user=user))
        .distinct()
        .first()
    )
    if not conversation:
        raise NotFound("Conversation not found.")
    return conversation


def get_artisan_or_403(user, artisan_id, allow_self=False):
    def _load():
        try:
            artisan = (
                ArtisanProfile.objects.select_related("user", "verification")
                .select_for_update(of=("self",))
                .get(pk=artisan_id)
            )
        except ArtisanProfile.DoesNotExist as exc:
            raise NotFound("Artisan not found.") from exc
        if not allow_self and artisan.user_id == user.id:
            raise PermissionDenied(
                "You cannot start a service conversation with yourself."
            )
        if (
            not artisan.user.is_active
            or artisan.profile_status != "ACTIVE"
            or getattr(artisan, "verification", None) is None
            or artisan.verification.verification_status != "VERIFIED"
        ):
            raise PermissionDenied(
                "The artisan is not currently available for a service conversation."
            )
        return artisan

    if transaction.get_autocommit():
        with transaction.atomic():
            return _load()
    return _load()


def validate_service_for_artisan(*, artisan, service_id):
    try:
        service = Service.objects.select_related("category").get(
            pk=service_id, is_active=True
        )
    except Service.DoesNotExist as exc:
        raise ValidationError(
            {"service_id": "Selected service is not available."}
        ) from exc
    if (
        artisan is not None
        and not ArtisanService.objects.filter(artisan=artisan, service=service).exists()
    ):
        raise ValidationError(
            {"service_id": "The selected artisan does not provide this service."}
        )
    return service


def default_service_for_artisan(artisan):
    if artisan is None:
        return None
    service_ids = list(
        artisan.artisan_services.filter(service__is_active=True)
        .order_by("service_id")
        .values_list("service_id", flat=True)
        .distinct()[:2]
    )
    if len(service_ids) != 1:
        return None
    return (
        Service.objects.select_related("category")
        .filter(pk=service_ids[0], is_active=True)
        .first()
    )


def validate_artisan_location(*, artisan, service, location_id):
    if artisan is None:
        try:
            return Locations.objects.get(pk=location_id)
        except (Locations.DoesNotExist, ValueError):
            raise ValidationError({"location_id": "Choose a real service locality."})
    try:
        location = Locations.objects.get(pk=location_id)
    except Locations.DoesNotExist as exc:
        raise ValidationError(
            {"location_id": "Selected location was not found."}
        ) from exc
    if (
        not ArtisanService.objects.filter(artisan=artisan, service=service)
        .filter(
            Q(location=location)
            | Q(location__isnull=True)
            | Q(available_anywhere=True)
        )
        .exists()
    ):
        raise ValidationError(
            {
                "location_id": "The artisan does not offer this service in the selected location."
            }
        )
    return location


def _normalize_date(value):
    if value in (None, ""):
        return None
    try:
        parsed = date.fromisoformat(str(value))
    except ValueError as exc:
        raise ValidationError(
            {"preferred_date": "Use YYYY-MM-DD for preferred_date."}
        ) from exc
    if parsed < timezone.localdate():
        raise ValidationError(
            {"preferred_date": "Preferred date cannot be in the past."}
        )
    return parsed


def _normalize_money(value):
    if value in (None, ""):
        return None
    try:
        amount = Decimal(str(value)).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValidationError({"budget": "Budget must be a valid amount."}) from exc
    if not amount.is_finite():
        raise ValidationError({"budget": "Budget must be a finite amount."})
    if amount < 0:
        raise ValidationError({"budget": "Budget cannot be negative."})
    from manager.services.fees import transaction_limit_kobo
    if int(amount * 100) > transaction_limit_kobo():
        raise ValidationError(
            {"budget": "Budget exceeds the platform transaction limit."}
        )
    return amount


def _normalize_time(value, field):
    if value in (None, ""):
        return None
    if isinstance(value, datetime_time):
        parsed = value
    else:
        try:
            parsed = datetime_time.fromisoformat(str(value))
        except (TypeError, ValueError) as exc:
            raise ValidationError({field: "Use a valid 24-hour time."}) from exc
    if parsed.tzinfo is not None:
        raise ValidationError({field: "A preferred time must not include a time zone."})
    return parsed.isoformat(timespec="minutes")


def _time_for_model(value):
    if value in (None, ""):
        return None
    return datetime_time.fromisoformat(str(value))


def _request_ready(draft):
    """A request is ready the moment the customer asks for one: nothing is demanded.

    The customer is already talking to one artisan, so there is no catalogue to
    match against and nothing to search. Pressing "Request service" opens the
    request and the chat; the work gets described in the conversation that
    follows, and the artisan answers with an itemised offer carrying the priced
    lines and the schedule -- that offer is what the customer accepts.

    A service, category, place, date, budget or description the customer does
    supply is still validated and stored; none of it is required up front.
    """
    return True


def _draft_from_request(service_request):
    location = service_request.location
    return {
        "description": service_request.description,
        "additional_details": service_request.additional_details or "",
        "service_id": (
            str(service_request.service_id) if service_request.service_id else None
        ),
        # A request sent straight from the chat carries no place of its own: the
        # artisan and the customer settle where the work happens in the
        # conversation. Rebuilding the draft from such a request must not invent
        # a location or write the string "None" into it.
        "location_id": (
            str(service_request.location_id) if service_request.location_id else None
        ),
        "country": location.country if location else "",
        "state": location.state if location else "",
        "area": location.area if location else "",
        "preferred_date": (
            service_request.preferred_date.isoformat()
            if service_request.preferred_date
            else None
        ),
        "preferred_time_start": (
            service_request.preferred_time_start.isoformat(timespec="minutes")
            if service_request.preferred_time_start
            else None
        ),
        "preferred_time_end": (
            service_request.preferred_time_end.isoformat(timespec="minutes")
            if service_request.preferred_time_end
            else None
        ),
        "preferred_time_note": service_request.preferred_time_note or "",
        "category_id": (
            str(service_request.category_id) if service_request.category_id else None
        ),
        "urgency": service_request.urgency,
        "budget": (
            str(service_request.budget) if service_request.budget is not None else None
        ),
        "budget_unknown": service_request.budget is None,
    }


def _request_missing_errors(draft):
    """What still blocks a submit. Nothing does -- the chat carries the detail.

    Kept as the single place a future required field would be declared, so the
    submit path has one gate instead of checks scattered through the patch.
    """
    errors = {}
    return errors


def apply_request_patch(*, conversation, user, payload):
    """Save an explicit draft; only submit_request=True submits a real request."""
    if conversation.conversation_type != Conversation.ConversationType.SERVICE:
        raise ValidationError(
            {"request": "Direct conversations do not have a service request."}
        )
    if conversation.customer_id != user.id:
        raise PermissionDenied("Only the customer can update the service request.")

    payload = dict(payload or {})
    submit_request = payload.pop("submit_request", False)
    close_request = payload.pop("close_request", False)
    if submit_request not in (None, True, False):
        raise ValidationError({"submit_request": "Expected a boolean value."})
    unknown = set(payload) - REQUEST_FIELDS
    if unknown:
        raise ValidationError(
            {
                field: "This field is not accepted by the conversation request API."
                for field in sorted(unknown)
            }
        )

    with transaction.atomic():
        if conversation.service_request_id:
            ServiceRequest.objects.select_for_update().get(
                pk=conversation.service_request_id
            )
        conversation = (
            Conversation.objects.select_for_update(of=("self",))
            .select_related(
                "customer",
                "artisan__user",
                "service_request__location",
                "service_request__service",
                "service_request__category",
            )
            .get(pk=conversation.pk)
        )
        if (
            conversation.service_request_id
            and Booking.objects.filter(
                request_id=conversation.service_request_id
            ).exists()
        ):
            raise ValidationError(
                {
                    "request": "The service request cannot be changed after a booking exists."
                }
            )

        if close_request:
            if submit_request:
                raise ValidationError("Close and submit are separate actions.")
            req = conversation.service_request
            if Booking.objects.filter(request=req).exists():
                raise ValidationError(
                    "Use the booking cancellation/completion workflow."
                )
            if req.status not in ("DRAFT", "OPEN", "ARCHIVED", "CLOSED"):
                raise ValidationError("This request cannot be closed here.")
            if req.status != "CLOSED":
                was_open = req.status == "OPEN"
                req.status = "CLOSED"
                req.closed_at = timezone.now()
                req.save(update_fields=["status", "closed_at", "updated_at"])
                conversation.direct_key = None
                conversation.save(update_fields=["direct_key", "updated_at"])
                if was_open:
                    from notifications.events import notify_service_request_withdrawn

                    notify_service_request_withdrawn(req)
                record_conversation_event(
                    conversation=conversation,
                    event_code="REQUEST_CLOSED",
                    event_key=f"request:{req.pk}:closed",
                    body="Unbooked request closed. Recordings are retained for seven days unless a preservation hold applies.",
                )
            return None, conversation
        if conversation.service_request.status == "CLOSED":
            raise ValidationError(
                "This request is closed. Start a new service request."
            )
        draft = dict(conversation.draft or {})
        if conversation.request_submitted and not draft:
            # Partial edits merge into the real request, without discarding saved values.
            draft = _draft_from_request(conversation.service_request)

        budget_was_supplied = "budget" in payload
        budget_unknown_was_supplied = "budget_unknown" in payload
        normalized_budget = None
        normalized_budget_unknown = None

        for key, value in payload.items():
            if key == "description":
                # Optional: the customer may describe the job in the chat
                # instead. Only the length is enforced.
                value = str(value or "").strip()
                if len(value) > 10000:
                    raise ValidationError(
                        {
                            "description": "Description must be 10,000 characters or fewer."
                        }
                    )
            elif key == "additional_details":
                value = str(value or "").strip()
                if len(value) > 5000:
                    raise ValidationError(
                        {
                            "additional_details": "Additional details must be 5,000 characters or fewer."
                        }
                    )
            elif key == "preferred_date":
                parsed = _normalize_date(value)
                value = parsed.isoformat() if parsed else None
            elif key in {"preferred_time_start", "preferred_time_end"}:
                value = _normalize_time(value, key)
            elif key == "preferred_time_note":
                value = str(value or "").strip()
                if len(value) > 100:
                    raise ValidationError({key: "Use 100 characters or fewer."})
            elif key == "budget":
                normalized_budget = (
                    str(_normalize_money(value)) if value not in (None, "") else None
                )
                value = normalized_budget
            elif key == "budget_unknown":
                normalized_budget_unknown = bool(value)
                value = normalized_budget_unknown
            elif key in {"country", "state", "area"}:
                value = str(value or "").strip()
                max_length = {"country": 100, "state": 100, "area": 150}[key]
                if len(value) > max_length:
                    raise ValidationError(
                        {key: f"Use {max_length} characters or fewer."}
                    )
            elif key == "service_id":
                value = str(int(value)) if value not in (None, "") else None
            elif key == "category_id":
                value = str(value).strip() if value not in (None, "") else None
            elif key == "location_id":
                value = str(value).strip() if value not in (None, "") else None
            draft[key] = value

        if budget_unknown_was_supplied:
            draft["budget_unknown"] = normalized_budget_unknown
            if normalized_budget_unknown:
                draft["budget"] = None
        elif budget_was_supplied and normalized_budget is not None:
            draft["budget_unknown"] = False

        artisan = conversation.artisan
        service = None
        category_id = draft.get("category_id")
        if "service_id" in payload:
            if draft.get("service_id"):
                service = validate_service_for_artisan(
                    artisan=artisan, service_id=draft["service_id"]
                )
                if category_id and str(service.category_id) != str(category_id):
                    raise ValidationError(
                        {
                            "category_id": "The selected service does not belong to this category."
                        }
                    )
            else:
                draft.pop("service_id", None)
        elif "category_id" in payload:
            if draft.get("service_id"):
                existing = validate_service_for_artisan(
                    artisan=artisan, service_id=draft["service_id"]
                )
                if str(existing.category_id) == str(category_id):
                    service = existing
                else:
                    draft.pop("service_id", None)
            if service is None and category_id and artisan is not None:
                offered = list(
                    ArtisanService.objects.filter(
                        artisan=artisan,
                        service__category_id=category_id,
                        service__is_active=True,
                    )
                    .select_related("service__category")
                    .order_by("service_id")[:2]
                )
                if not offered:
                    raise ValidationError(
                        {
                            "category_id": "The selected artisan does not provide a service in this category."
                        }
                    )
                if len(offered) == 1:
                    service = offered[0].service
                    draft["service_id"] = str(service.pk)
                else:
                    # Keep the category selection, but never pick an arbitrary service.
                    draft.pop("service_id", None)
        elif draft.get("service_id"):
            service = validate_service_for_artisan(
                artisan=artisan, service_id=draft["service_id"]
            )
        else:
            service = default_service_for_artisan(artisan)
            if service:
                draft["service_id"] = str(service.pk)
                draft["category_id"] = str(service.category_id)

        if category_id and not ServiceCategory.objects.filter(pk=category_id).exists():
            raise ValidationError({"category_id": "Unknown category."})
        if service:
            draft["category_id"] = str(service.category_id)
        elif category_id:
            draft["category_id"] = str(category_id)

        location = None
        if draft.get("location_id"):
            try:
                location = Locations.objects.get(pk=draft["location_id"])
            except (Locations.DoesNotExist, ValueError, TypeError) as exc:
                raise ValidationError(
                    {"location_id": "Selected location was not found in the catalogue."}
                ) from exc
            if service:
                location = validate_artisan_location(
                    artisan=artisan, service=service, location_id=location.pk
                )
            for key, actual in (
                ("country", location.country),
                ("state", location.state),
                ("area", location.area),
            ):
                supplied = str(payload.get(key) or "").strip() if key in payload else ""
                if supplied and supplied.casefold() != actual.casefold():
                    raise ValidationError(
                        {
                            key: "This value does not match the selected catalogue location."
                        }
                    )
                draft[key] = actual

        start_time = draft.get("preferred_time_start")
        end_time = draft.get("preferred_time_end")
        if start_time and end_time:
            if datetime_time.fromisoformat(end_time) <= datetime_time.fromisoformat(
                start_time
            ):
                raise ValidationError(
                    {"preferred_time_end": "End time must be later than start time."}
                )

        conversation.draft = draft
        service_request = None
        complete = _request_ready(draft)
        should_submit = submit_request is True
        if submit_request is True and not complete:
            raise ValidationError(_request_missing_errors(draft))
        if should_submit:
            # The artisan itemises the work in the offer, so a request never
            # needs the artisan's catalogue: a description alone is enough.
            if location is None and draft.get("location_id"):
                location = validate_artisan_location(
                    artisan=artisan, service=service, location_id=draft["location_id"]
                )
            service_request = conversation.service_request
            request_values = {
                "service": service,
                "category": service.category if service is not None else None,
                "location": location,
                "preferred_date": _normalize_date(draft.get("preferred_date")),
                "preferred_time_start": _time_for_model(start_time),
                "preferred_time_end": _time_for_model(end_time),
                "preferred_time_note": draft.get("preferred_time_note") or "",
                "urgency": draft.get("urgency") or "NORMAL",
                "budget": (
                    None
                    if draft.get("budget_unknown")
                    else _normalize_money(draft.get("budget"))
                ),
                "description": str(draft.get("description") or "").strip(),
                "additional_details": draft.get("additional_details") or "",
            }
            if service_request is None or service_request.status == "DRAFT":
                try:
                    if service_request is None:
                        service_request = ServiceRequest.objects.create(
                            requester=user, **request_values
                        )
                    else:
                        for field, value in request_values.items():
                            setattr(service_request, field, value)
                        service_request.status = "OPEN"
                        service_request.save(
                            update_fields=[*request_values, "status", "updated_at"]
                        )
                except IntegrityError as exc:
                    raise ValidationError(
                        {
                            "request": "Unable to create the service request due to a concurrent update."
                        }
                    ) from exc
                conversation.service_request = service_request
                conversation.draft = {}
                conversation.direct_key = None
                conversation.save(
                    update_fields=[
                        "service_request",
                        "draft",
                        "direct_key",
                        "updated_at",
                    ]
                )
                record_conversation_event(
                    conversation=conversation,
                    event_code="REQUEST_SUBMITTED",
                    event_key=f"request:{service_request.id}:submitted",
                    metadata={"service_request_id": service_request.id},
                    body="Request submitted. An artisan can discuss the work and prepare a formal quote. No booking or payment has been confirmed.",
                )
                try:
                    from notifications.events import notify_service_request_created

                    notify_service_request_created(service_request)
                except ImportError:
                    pass
            else:
                changed = any(
                    getattr(service_request, field) != value
                    for field, value in request_values.items()
                )
                for field, value in request_values.items():
                    setattr(service_request, field, value)
                service_request.save(
                    update_fields=[*request_values.keys(), "updated_at"]
                )
                if changed:
                    from notifications.events import notify_service_request_updated

                    notify_service_request_updated(service_request)
                conversation.draft = {}
                conversation.save(update_fields=["draft", "updated_at"])
        else:
            conversation.save(update_fields=["draft", "updated_at"])

        from core.services import create_audit_log

        create_audit_log(
            action="SERVICE_REQUEST_DRAFT_UPDATED",
            resource_type="Conversation",
            resource_id=str(conversation.id),
            actor=user,
            metadata={
                "fields": sorted(payload.keys()),
                "submitted": bool(service_request),
            },
        )

    return service_request, conversation


def _greeting_text(customer):
    """Opening line for a freshly opened room.

    The chat is usable from the first render: the customer is welcomed, not
    interrogated. Describing the job is still a separate, explicit step
    (Request service) because only that step submits a service request.
    """
    name = str(getattr(customer, "first_name", "") or "").strip() or "there"
    return (
        f"Good day {name}. Your chat is open — say hello, ask a question or send a "
        "photo of the job whenever you like. When you are ready, choose Request "
        "service so the artisan can send you a formal itemised offer."
    )


def ensure_conversation_greeting(*, conversation):
    """Insert the single server-generated opening greeting once per room.

    This is a system message authored by the marketplace, not by the artisan,
    and it is deliberately excluded from workflow notifications (the customer
    already has the room open).

    It is idempotent: the greeting is keyed by ``event_key`` so a page refresh,
    a reconnect, a re-opened room or a legacy room opened for the first time
    after this change can never produce a second greeting.
    """
    if conversation.conversation_type != Conversation.ConversationType.SERVICE:
        return None
    customer = conversation.customer
    try:
        with transaction.atomic():
            message, created = Message.objects.get_or_create(
                event_key=f"conversation:{conversation.pk}:greeting",
                defaults={
                    "conversation": conversation,
                    "sender": None,
                    "message_type": Message.MessageType.SYSTEM,
                    "event_code": "REQUEST_GREETING",
                    "body": _greeting_text(customer) if customer else "Good day there, can you describe what you need.",
                    "metadata": {"greeting": True},
                },
            )
    except IntegrityError:
        return Message.objects.filter(
            event_key=f"conversation:{conversation.pk}:greeting",
            conversation=conversation,
        ).first()
    if message.conversation_id != conversation.id:
        return None
    return message


def start_conversation(*, user, artisan_id, service_id=None):
    if not hasattr(user, "customer_profile"):
        raise PermissionDenied("Only a customer can start a service conversation.")
    with transaction.atomic():
        from django.contrib.auth import get_user_model

        get_user_model().objects.select_for_update().get(pk=user.pk)
        artisan = get_artisan_or_403(user, artisan_id)
        candidates = (
            Conversation.objects.select_for_update(of=("self",))
            .select_related("artisan__user", "customer")
            .filter(customer=user, artisan=artisan)
            .order_by("-updated_at")
        )
        # One table per customer-artisan pair, for good.
        #
        # A finished or cancelled job used to retire the room, so the next
        # "Message this artisan" carved out a brand new one and the pair ended
        # up with several threads -- each holding part of the same
        # conversation, and no single place that had all of it. The room is now
        # the pair's one record: everything they ever say to each other lives in
        # it, with the messages (and their attachments) as subsets underneath.
        # Starting a new piece of work happens inside that room, not beside it.
        conversation = candidates.first()
        created = False
        if conversation is None:
            try:
                with transaction.atomic():
                    conversation = Conversation.objects.create(
                        customer=user,
                        artisan=artisan,
                        conversation_type=Conversation.ConversationType.SERVICE,
                    )
                    conversation.participants.set([user, artisan.user])
                created = True
            except IntegrityError:
                conversation = (
                    Conversation.objects.select_for_update(of=("self",))
                    .filter(
                        customer=user, artisan=artisan, service_request__isnull=True
                    )
                    .order_by("-updated_at")
                    .first()
                )
                if conversation is None:
                    raise ValidationError(
                        "Unable to start a service conversation due to a concurrent update."
                    ) from None
        conversation.participants.set([user, artisan.user])
        if not conversation.request_submitted:
            draft = dict(conversation.draft or {})
            service = (
                validate_service_for_artisan(artisan=artisan, service_id=service_id)
                if service_id is not None
                else default_service_for_artisan(artisan)
            )
            if service is not None:
                draft.update(
                    {"service_id": str(service.id), "category_id": service.category_id}
                )
                conversation.draft = draft
                conversation.save(update_fields=["draft", "updated_at"])
        if created:
            record_conversation_event(
                conversation=conversation,
                event_code="CONVERSATION_STARTED",
                event_key=f"conversation:{conversation.id}:started",
            )
            ensure_conversation_greeting(conversation=conversation)
    # Rooms created before this change (or created by any other path) still get
    # exactly one greeting the first time they are opened.
    if not created:
        ensure_conversation_greeting(conversation=conversation)
    return conversation, created


def start_new_service_conversation(*, user, source_conversation_id):
    if not hasattr(user, "customer_profile"):
        raise PermissionDenied("Only a customer can start a new service.")

    with transaction.atomic():
        from django.contrib.auth import get_user_model

        get_user_model().objects.select_for_update().get(pk=user.pk)

        source = (
            Conversation.objects.select_for_update(of=("self",))
            .select_related("artisan__user", "customer", "service_request")
            .filter(pk=source_conversation_id)
            .first()
        )

        if not source:
            raise NotFound("The previous conversation could not be found.")

        if source.customer_id != user.pk:
            raise PermissionDenied(
                "You cannot restart another customer's service."
            )

        if source.conversation_type != Conversation.ConversationType.SERVICE:
            raise ValidationError(
                "Only service conversations can be restarted."
            )

        if (
            not source.service_request_id
            or source.service_request.status != "CLOSED"
        ):
            raise ValidationError(
                "Only a closed service request can be restarted."
            )

        if not source.artisan_id:
            raise ValidationError(
                "The original artisan could not be identified."
            )

        artisan = get_artisan_or_403(
            user=user,
            artisan_id=source.artisan_id,
        )

        # Resume an existing fresh draft instead of creating duplicates
        # when the customer submits the same start action repeatedly.
        existing = (
            Conversation.objects.select_for_update(of=("self",))
            .select_related("service_request")
            .filter(
                customer=user,
                artisan=artisan,
                conversation_type=Conversation.ConversationType.SERVICE,
                service_request__status="DRAFT",
            )
            .order_by("-updated_at")
            .first()
        )

        if existing:
            existing.participants.set([user, artisan.user])
            ensure_conversation_greeting(conversation=existing)
            return existing, False

        # Conversation.save() automatically creates a new DRAFT
        # ServiceRequest because this is a new SERVICE conversation.
        conversation = Conversation.objects.create(
            customer=user,
            artisan=artisan,
            conversation_type=Conversation.ConversationType.SERVICE,
        )

        conversation.participants.set([user, artisan.user])

        # Start with the artisan's default service classification.
        # Do not copy the previous description, location, messages,
        # attachments, offers or transaction information.
        service = default_service_for_artisan(artisan)

        if service:
            conversation.draft = {
                "service_id": str(service.id),
                "category_id": service.category_id,
            }
            conversation.save(update_fields=["draft", "updated_at"])

        record_conversation_event(
            conversation=conversation,
            event_code="CONVERSATION_STARTED",
            event_key=f"conversation:{conversation.id}:started",
        )

        ensure_conversation_greeting(conversation=conversation)

    return conversation, True
    
# Historical name kept so any existing caller/import keeps working.
insert_request_greeting = ensure_conversation_greeting


def _direct_key(user_id, target_user_id):
    left, right = sorted((int(user_id), int(target_user_id)))
    return f"{left}:{right}"


def start_direct_conversation(*, user, target_user=None, artisan_id=None):
    """Direct customer↔artisan chats are retired.

    Existing DIRECT rooms remain readable history; new conversations must be
    service-request conversations created through start_conversation / the
    `Request Artisan` action. This service function therefore always rejects.
    """
    raise PermissionDenied(
        "Unrestricted direct artisan messaging is no longer available. "
        "Use Request Artisan to open a service-request conversation."
    )


def ensure_participants(conversation):
    ids = []
    if conversation.customer_id:
        ids.append(conversation.customer_id)
    if (
        conversation.artisan_id
        and conversation.artisan
        and conversation.artisan.user_id
    ):
        ids.append(conversation.artisan.user_id)
    if ids:
        conversation.participants.set(ids)
    return ids


def send_message(*, conversation, user, body, attachments=None, idempotency_key=None):
    participant = conversation.participants.filter(pk=user.id).exists()
    legacy_participant = conversation.customer_id == user.id or (
        conversation.artisan_id and conversation.artisan.user_id == user.id
    )
    if not participant and not legacy_participant:
        raise PermissionDenied("You are not a participant in this conversation.")
    if not participant:
        ensure_participants(conversation)
    if conversation.service_request_id:
        from services.models import ServiceRequest
        request_state = ServiceRequest.objects.only("status").get(pk=conversation.service_request_id).status
        if request_state == ServiceRequest.Status.CLOSED:
            raise PermissionDenied("This completed service conversation is read-only. Start a new service request to contact the artisan again.")
        from booking.models import Booking
        pending_review = Booking.objects.filter(
            request_id=conversation.service_request_id,
            status=Booking.Status.COMPLETED,
            review__isnull=True,
            customer__user_id=user.pk,
        ).exists()
        if pending_review and conversation.customer_id == user.pk:
            raise PermissionDenied("Submit your required artisan review before continuing in the marketplace.")
    body = str(body or "").strip()
    attachments = list(attachments or [])
    if not body and not attachments:
        raise ValidationError(
            {"body": "Message body or at least one attachment is required."}
        )
    if len(body) > 5000:
        raise ValidationError({"body": "Message is too long."})
    if len(attachments) > MAX_ATTACHMENTS_PER_MESSAGE:
        raise ValidationError(
            {
                "attachments": f"At most {MAX_ATTACHMENTS_PER_MESSAGE} files are allowed per message."
            }
        )
    key = str(idempotency_key).strip() if idempotency_key is not None else None
    if key is not None and (not key or len(key) > 255):
        raise ValidationError(
            {"Idempotency-Key": "Idempotency-Key must be 1 to 255 characters."}
        )
    if key:
        existing = Message.objects.filter(
            conversation=conversation, sender=user, idempotency_key=key
        ).first()
        if existing:
            existing_count = existing.attachments.count()
            if existing.body != body or existing_count != len(attachments):
                raise ValidationError(
                    {
                        "Idempotency-Key": "The idempotency key was already used for a different message payload."
                    }
                )
            return existing
    validated_attachments = [
        (upload, validate_attachment(upload)) for upload in attachments
    ]
    has_recording = any(
        mime.startswith(("audio/", "video/")) for _, mime in validated_attachments
    )
    if has_recording and (
        conversation.conversation_type != "SERVICE"
        or not conversation.service_request_id
    ):
        raise ValidationError(
            {"attachments": "Recordings require a request-linked service room."}
        )
    with transaction.atomic():
        if has_recording:
            from .retention import eligible
            from .models import MediaPurge

            req = ServiceRequest.objects.select_for_update().get(
                pk=conversation.service_request_id
            )
            if (
                req.status == "CLOSED"
                or eligible(req)
                or MediaPurge.objects.filter(
                    service_request=req, blocked_at__isnull=False
                ).exists()
            ):
                raise ValidationError(
                    {
                        "attachments": "Recording uploads are closed for this completed service."
                    }
                )
        try:
            with transaction.atomic():
                message = Message.objects.create(
                    conversation=conversation,
                    sender=user,
                    message_type=Message.MessageType.USER,
                    body=body,
                    idempotency_key=key,
                )
        except IntegrityError:
            if not key:
                raise
            existing = Message.objects.filter(
                conversation=conversation, sender=user, idempotency_key=key
            ).first()
            if not existing:
                raise
            if existing.body != body or existing.attachments.count() != len(
                attachments
            ):
                raise ValidationError(
                    {
                        "Idempotency-Key": "The idempotency key was already used for a different message payload."
                    }
                ) from None
            return existing
        from core.services import enqueue_outbox

        # Scanning is opt-in. Every upload is already signature-validated by
        # validate_attachment(), so unless a scanner is explicitly configured the
        # file is stored CLEAN and is immediately previewable/downloadable.
        # (Scanning is never an AI step; it only exists for deployments that run
        # ClamAV via CLAMAV_SCAN_URL.)
        from django.conf import settings as django_settings

        scan_required = bool(
            str(getattr(django_settings, "CLAMAV_SCAN_URL", "") or "").strip()
        ) or bool(getattr(django_settings, "REQUIRE_MEDIA_SCAN", False))
        for upload, content_type in validated_attachments:
            attachment = ConversationAttachment.objects.create(
                message=message,
                file=upload,
                content_type=content_type,
                size=upload.size,
            )
            if scan_required:
                enqueue_outbox(
                    event_type="media.scan",
                    event_key=f"media-scan:{attachment.id}",
                    payload={"attachment_id": str(attachment.id)},
                )
            else:
                attachment.scan_status = "CLEAN"
                attachment.scan_reason = "signature_validation_only"
                attachment.save(update_fields=["scan_status", "scan_reason"])
        conversation.save(update_fields=["updated_at"])
        from .notifications import notify_room_message

        notify_room_message(message)
        transaction.on_commit(
            lambda: __import__(
                "core.tasks", fromlist=["dispatch_outbox_events"]
            ).dispatch_outbox_events.delay(),
            robust=True,
        )
    # The retired rule-based assistant used to parse chat text into the request
    # draft here. Structured request data now only changes through the explicit,
    # validated request form (apply_request_patch); chat is plain messaging.
    if (
        conversation.service_request_id
        and conversation.artisan_id
        and user.id == conversation.artisan.user_id
    ):
        booking = _booking_for_conversation(conversation)
        if booking and booking.status == Booking.Status.IN_PROGRESS:
            record_conversation_event(
                conversation=conversation,
                event_code="SERVICE_PROGRESS_UPDATED",
                event_key=f"message:{message.id}:progress",
                metadata={"message_id": str(message.id)},
            )
    return message


def _description_signature(conversation):
    """Digest of the effective request description and additional details.

    While the request is still a draft these values live in conversation.draft;
    after submission they live on the ServiceRequest. Either way the artisan can
    only confirm the scope the customer currently has on record — a later
    material edit changes the digest and invalidates the confirmation.
    """
    import hashlib

    if conversation.conversation_type != Conversation.ConversationType.SERVICE:
        return ""
    if conversation.request_submitted and conversation.service_request_id:
        description = getattr(conversation.service_request, "description", "") or ""
        details = getattr(conversation.service_request, "additional_details", "") or ""
    else:
        draft = conversation.draft if isinstance(conversation.draft, dict) else {}
        description = str(draft.get("description") or "")
        details = str(draft.get("additional_details") or "")
    normalized = "|".join(
        " ".join(str(part).split()) for part in (description, details)
    )
    return hashlib.sha256(normalized.encode()).hexdigest()


def description_currently_confirmed(conversation):
    if not getattr(conversation, "description_confirmed_at", None):
        return False
    if not getattr(conversation, "description_confirmed_hash", ""):
        return False
    return conversation.description_confirmed_hash == _description_signature(
        conversation
    )


def _effective_description(conversation):
    if conversation.request_submitted and conversation.service_request_id:
        return str(conversation.service_request.description or "").strip()
    draft = conversation.draft if isinstance(conversation.draft, dict) else {}
    return str(draft.get("description") or "").strip()


def confirm_description(*, conversation, user):
    """Artisan's explicit 'Description Done' action.

    Confirms the artisan agrees the scope described so far is understood. This is
    persisted on the conversation; offer creation requires this confirmation to
    match the current description (materially revised descriptions must be
    re-confirmed before a new offer may be sent).
    """
    if conversation.conversation_type != Conversation.ConversationType.SERVICE:
        raise ValidationError(
            {"conversation": "Only service-request conversations have a scope confirmation."}
        )
    with transaction.atomic():
        if conversation.service_request_id:
            ServiceRequest.objects.select_for_update().get(
                pk=conversation.service_request_id
            )
        conversation = (
            Conversation.objects.select_for_update(of=("self",))
            .select_related("artisan__user", "customer", "service_request")
            .get(pk=conversation.pk)
        )
        if (
            not conversation.artisan_id
            or conversation.artisan.user_id != user.id
        ):
            raise PermissionDenied(
                "Only the assigned artisan can confirm the description."
            )
        service_request = conversation.service_request
        if service_request is None:
            raise ValidationError(
                {"request": "This conversation has no service request to confirm."}
            )
        if service_request.status == "CLOSED":
            raise ValidationError(
                {"request": "This request is closed; start a new service request."}
            )
        if Booking.objects.filter(request_id=service_request.pk).exists():
            raise ValidationError(
                {"request": "A booking already exists for this request; scope should be handled through add-on orders."}
            )
        description = _effective_description(conversation)
        if len(description) < 10 or len(description.split()) < 3:
            raise ValidationError(
                {
                    "description": "The request needs a meaningful description before it can be confirmed."
                }
            )
        signature = _description_signature(conversation)
        already_current = (
            conversation.description_confirmed_at is not None
            and conversation.description_confirmed_hash == signature
        )
        if not already_current:
            conversation.description_confirmed_at = timezone.now()
            conversation.description_confirmed_hash = signature
            conversation.save(
                update_fields=[
                    "description_confirmed_at",
                    "description_confirmed_hash",
                    "updated_at",
                ]
            )
            record_conversation_event(
                conversation=conversation,
                event_code="DESCRIPTION_CONFIRMED",
                event_key=(
                    f"conversation:{conversation.pk}:description-confirmed:"
                    f"{signature[:16]}"
                ),
                metadata={"confirmed_by": user.id},
                body=(
                    "The artisan confirmed the described scope of work. "
                    "A formal quote can now be prepared from the described scope."
                ),
            )
    return conversation


def get_current_offer(conversation, *, lock=False):
    queryset = conversation.offers.filter(
        status__in=[Offer.Status.PROPOSED, Offer.Status.REVISION_REQUESTED]
    ).order_by("-created_at")
    if lock:
        queryset = queryset.select_for_update(of=("self",))
    offer = queryset.first()
    if offer and offer.expires_at <= timezone.now():
        return None
    return offer


def _quantize_money(value, field):
    try:
        parsed = Decimal(str(value)).quantize(Decimal("0.01"))
    except (TypeError, InvalidOperation, ValueError) as exc:
        raise ValidationError({field: "Enter a valid monetary amount."}) from exc
    if not parsed.is_finite():
        raise ValidationError({field: "Enter a finite monetary amount."})
    return parsed


def _validate_material_items(items):
    """Validate the itemized material rows and compute the subtotal.

    The backend never trusts client-computed totals: quantity × unit price is
    recomputed per row and summed here.
    """
    if not isinstance(items, list):
        raise ValidationError({"materials": "Materials must be a list of rows."})
    if len(items) > 100:
        raise ValidationError({"materials": "At most 100 material rows are allowed."})
    normalized = []
    subtotal = Decimal("0.00")
    for index, row in enumerate(items):
        if not isinstance(row, dict):
            raise ValidationError({"materials": "Each material row must be an object."})
        name = str(row.get("name", "")).strip()
        unit = str(row.get("unit", "")).strip()[:40]
        if not (1 <= len(name) <= 120):
            raise ValidationError(
                {"materials": f"Material row {index + 1} needs a non-empty name (max 120 characters)."}
            )
        quantity = _quantize_money(row.get("quantity"), "materials")
        if quantity <= 0 or quantity > Decimal("99999999.99"):
            raise ValidationError(
                {"materials": f"Material row {index + 1}: quantity must be greater than zero."}
            )
        unit_price = _quantize_money(row.get("unit_price"), "materials")
        if unit_price < MIN_INDIVIDUAL_PRICE:
            raise ValidationError(
                {"materials": f"Material row {index + 1}: {MIN_INDIVIDUAL_PRICE_MESSAGE}"}
            )
        line_total = (quantity * unit_price).quantize(Decimal("0.01"))
        subtotal += line_total
        normalized.append(
            {
                "position": index,
                "name": name,
                "unit": unit,
                "quantity": quantity,
                "unit_price": unit_price,
                "line_total": line_total,
            }
        )
    return normalized, subtotal


DURATION_UNITS = ("HOURS", "DAYS", "WEEKS")
_MAX_DURATION = {"HOURS": 8760, "DAYS": 730, "WEEKS": 104}


def _duration_delta(duration_value, duration_unit):
    from datetime import timedelta

    if duration_unit == "HOURS":
        return timedelta(hours=duration_value)
    if duration_unit == "WEEKS":
        return timedelta(weeks=duration_value)
    return timedelta(days=duration_value)


def duration_label(value, unit):
    unit_label = {"HOURS": "hour", "DAYS": "day", "WEEKS": "week"}[unit]
    return f"{value} {unit_label}{'' if value == 1 else 's'}"


# How long a sent quote stays acceptable when the artisan did not (and is no
# longer asked to) state an expiry. It is always capped by the scheduled start.
OFFER_VALIDITY = timedelta(hours=72)


def _resolve_offer_duration(payload, scheduled_start):
    """Resolve the stated duration and the scheduled end.

    The interface asks only for a duration value and unit (for example 3 Days).
    scheduled_end and expires_at are derived here; neither is client input.
    """
    raw_value = payload.get("duration_value")
    raw_unit = payload.get("duration_unit")
    if raw_value in (None, ""):
        raise ValidationError({"duration_value": "State how long the work will take."})
    try:
        duration_value = int(str(raw_value))
    except (TypeError, ValueError) as exc:
        raise ValidationError(
            {"duration_value": "Duration must be a whole number."}
        ) from exc
    duration_unit = str(raw_unit or "").strip().upper()
    if duration_unit not in DURATION_UNITS:
        raise ValidationError(
            {"duration_unit": "Duration unit must be hours, days or weeks."}
        )
    if duration_value < 1 or duration_value > _MAX_DURATION[duration_unit]:
        raise ValidationError(
            {"duration_value": "This duration is outside the allowed range."}
        )
    computed_end = scheduled_start + _duration_delta(duration_value, duration_unit)
    return duration_value, duration_unit, computed_end


def offer_expiry(*, scheduled_start, now=None):
    """Server-derived quote expiry: never later than the work is due to start."""
    now = now or timezone.now()
    candidate = now + OFFER_VALIDITY
    return candidate if candidate <= scheduled_start else scheduled_start


def offer_summary(offer):
    """One-line description used wherever the removed scope field was shown."""
    parts = [f"Labour {money_text(int(offer.labour_amount * 100))}"]
    items = list(offer.materials.all()) if offer.pk else []
    if items:
        parts.append(
            f"{len(items)} item{'s' if len(items) != 1 else ''} "
            f"({money_text(int(offer.materials_amount * 100))})"
        )
    elif offer.materials_included:
        parts.append("materials included")
    if offer.transport_amount:
        parts.append(f"transport {money_text(int(offer.transport_amount * 100))}")
    if offer.additional_amount:
        parts.append(f"additional {money_text(int(offer.additional_amount * 100))}")
    parts.append(f"total {money_text(int(offer.total_amount * 100))}")
    return " · ".join(parts)


def _validate_offer_common(
    *, conversation, user, payload, parent_offer=None, editing_offer=None
):
    # The artisan owns the agreement: quoting never waits for the customer to
    # fill in a separate request form. The request row is completed from the
    # offer itself (see _ensure_request_for_offer).
    if not conversation.artisan_id:
        raise ValidationError("This conversation has no artisan to quote the work.")
    if conversation.customer_id != user.id and conversation.artisan.user_id != user.id:
        raise PermissionDenied("You are not a participant in this conversation.")
    # Quoting is never gated on a separate "description confirmed" step: the chat
    # and the request summary are the description. The artisan can price the work
    # at any point in the conversation.
    material_rows = payload.get("materials")
    normalized_items = None
    labour = _quantize_money(payload.get("labour_amount"), "labour_amount")
    if material_rows is not None:
        normalized_items, materials = _validate_material_items(material_rows)
        if (
            payload.get("materials_amount") not in (None, "")
            and _quantize_money(payload.get("materials_amount"), "materials_amount")
            != materials
        ):
            raise ValidationError(
                {
                    "materials_amount": "Materials subtotal does not match the itemized material rows."
                }
            )
    else:
        materials = _quantize_money(payload.get("materials_amount"), "materials_amount")
    raw_total = payload.get("total_amount")
    total = None if raw_total in (None, "") else _quantize_money(
        raw_total, "total_amount"
    )
    if labour < MIN_INDIVIDUAL_PRICE:
        if labour <= 0:
            raise ValidationError(
                {"labour_amount": "Enter the labour price for this work."}
            )
        raise ValidationError({"labour_amount": MIN_INDIVIDUAL_PRICE_MESSAGE})
    if materials < 0:
        raise ValidationError("Labour and materials amounts cannot be negative.")
    if material_rows is None and materials and materials < MIN_INDIVIDUAL_PRICE:
        # A client-supplied materials subtotal is a real artisan charge; a
        # subtotal derived from validated rows may legitimately land below the
        # minimum (quantity × unit price), so it is not re-checked here.
        raise ValidationError({"materials_amount": MIN_INDIVIDUAL_PRICE_MESSAGE})
    if total is not None and total <= 0:
        raise ValidationError(
            {"total_amount": "Total amount must be greater than zero."}
        )
    transport = Decimal(str(payload.get("transport_amount", 0) or 0)).quantize(
        Decimal("0.01")
    )
    additional = Decimal(str(payload.get("additional_amount", 0) or 0)).quantize(
        Decimal("0.01")
    )
    if (
        not transport.is_finite()
        or not additional.is_finite()
        or transport < 0
        or additional < 0
    ):
        raise ValidationError("Extra charges must be finite and nonnegative.")
    if transport and transport < MIN_INDIVIDUAL_PRICE:
        raise ValidationError({"transport_amount": MIN_INDIVIDUAL_PRICE_MESSAGE})
    if additional and additional < MIN_INDIVIDUAL_PRICE:
        raise ValidationError({"additional_amount": MIN_INDIVIDUAL_PRICE_MESSAGE})
    if additional and not str(payload.get("additional_charge_details", "")).strip():
        raise ValidationError(
            {"additional_charge_details": "Describe what the additional charge covers."}
        )
    # "Materials included in this price" means the materials are supplied from
    # inside the labour price: the itemised subtotal is recorded for disclosure
    # but is not charged a second time. Unchecked, materials are charged on top.
    materials_included = bool(payload.get("materials_included", False))
    expected_total = labour + transport + additional
    if not materials_included:
        expected_total += materials
    if total is None:
        # The payable total is a computed row, never a separate input: when the
        # client does not send one the server derives it from the parts.
        total = expected_total
    elif expected_total != total:
        raise ValidationError(
            {
                "total_amount": (
                    "Payable total must equal labour + transport + additional "
                    "because the materials are included in the price."
                    if materials_included
                    else "Payable total must equal labour + materials + transport + additional."
                )
            }
        )
    if total <= 0:
        raise ValidationError(
            {"total_amount": "Total amount must be greater than zero."}
        )
    if total != total.quantize(Decimal("1")):
        raise ValidationError(
            {
                "total_amount": "Offer totals must be whole NGN amounts for the current Flutterwave payment integration."
            }
        )
    from manager.services.fees import transaction_limit_kobo
    if int(total * 100) > transaction_limit_kobo():
        raise ValidationError(
            {"total_amount": "Offer exceeds the current platform transaction limit."}
        )
    if payload.get("scheduled_start") in (None, ""):
        raise ValidationError({"scheduled_start": "This field is required."})
    scheduled_start = payload["scheduled_start"]
    if scheduled_start.tzinfo is None:
        raise ValidationError("Offer datetimes must be timezone-aware.")
    duration_value, duration_unit, scheduled_end = _resolve_offer_duration(
        payload, scheduled_start
    )
    now = timezone.now()
    if scheduled_start < now or scheduled_end <= scheduled_start:
        raise ValidationError(
            {"scheduled_start": "Schedule must be in the future and end after start."}
        )
    expires_at = offer_expiry(scheduled_start=scheduled_start, now=now)
    if parent_offer:
        if (
            parent_offer.conversation_id != conversation.id
            or parent_offer.status
            not in {Offer.Status.PROPOSED, Offer.Status.REVISION_REQUESTED}
            or parent_offer.expires_at <= now
        ):
            raise ValidationError(
                {"parent_offer_id": "The parent offer is no longer active."}
            )
        if (
            parent_offer.created_by_id == user.id
            and parent_offer.status != Offer.Status.REVISION_REQUESTED
        ):
            raise PermissionDenied(
                "A counter offer must be created by the other participant."
            )
    else:
        if user.id != conversation.artisan.user_id:
            raise PermissionDenied("Only the artisan can create the initial offer.")
        # An edit rewrites the offer already on the table, so the "one live
        # quote" rule is satisfied by that very row. Only a *new* offer has to
        # clear the way first.
        if editing_offer is None and get_current_offer(conversation):
            raise ValidationError(
                "An active offer already exists. Counter or decline it instead."
            )
    return (
        labour,
        materials,
        total,
        scheduled_start,
        scheduled_end,
        expires_at,
        materials_included,
        transport,
        additional,
        str(payload.get("additional_charge_details", "")).strip(),
        normalized_items,
        duration_value,
        duration_unit,
    )



def _ensure_request_for_offer(conversation, *, scheduled_start):
    """Complete the conversation's request row from the artisan's offer.

    Customers no longer fill a request form: the chat is the request and the
    itemised offer is the agreement. This fills the stored request with what is
    already known (service/category chosen when the chat started) so acceptance,
    booking and reporting keep working.
    """
    from services.models import ServiceRequest

    request = ServiceRequest.objects.select_for_update().filter(
        pk=conversation.service_request_id
    ).first()
    if request is None:
        return None
    draft = conversation.draft or {}
    changed = []
    if request.service_id is None and draft.get("service_id"):
        request.service_id = draft["service_id"]
        changed.append("service")
    if request.category_id is None and draft.get("category_id"):
        request.category_id = draft["category_id"]
        changed.append("category")
    if not request.description:
        service = getattr(request, "service", None)
        label = getattr(service, "service_name", "") or getattr(
            getattr(request, "category", None), "name", ""
        )
        request.description = (
            f"{label or 'Service work'} agreed with the artisan in chat."
        )
        changed.append("description")
    if request.preferred_date is None and scheduled_start is not None:
        request.preferred_date = timezone.localtime(scheduled_start).date()
        changed.append("preferred_date")
    if request.status == ServiceRequest.Status.DRAFT:
        request.status = ServiceRequest.Status.OPEN
        changed.append("status")
    if changed:
        request.save(update_fields=[*changed, "updated_at"])
    return request

def _quote_financial_snapshot(total, conversation):
    """Calculate a quote's authoritative commission/net from current manager settings."""
    from manager.services.fees import quote as fee_quote

    try:
        category = getattr(getattr(conversation, "service_request", None), "category", None)
        values = fee_quote(
            int((total * Decimal("100")).quantize(Decimal("1"))),
            category_slug=getattr(category, "pricing_id", None),
            legacy_category_key=getattr(category, "pk", None),
        )
    except Exception as exc:
        raise ValidationError({"financial_terms": "Current platform commission settings are unavailable or invalid. The quotation was not saved; please retry or contact support."}) from exc
    net_kobo = int(values["artisan_payout_kobo"])
    from payments.payout_eligibility import minimum_kobo
    if net_kobo < minimum_kobo():
        net_naira = Decimal(net_kobo) / Decimal("100")
        raise ValidationError({"financial_terms": f"Your service quotation must provide at least ₦100.00 in earnings after the platform commission. Current estimated net: ₦{net_naira:.2f}. Please adjust your service price before sending."})
    return {
        "commission_rate": values["commission_rate"],
        "platform_commission_kobo": values["platform_commission_kobo"],
        "artisan_net_kobo": net_kobo,
        "customer_fee_kobo": values["customer_fee_kobo"],
    }


def create_offer(
    *, conversation, user, payload, parent_offer_id=None, idempotency_key=None
):
    key = str(idempotency_key).strip() if idempotency_key is not None else None
    if key is not None and (not key or len(key) > 255):
        raise ValidationError(
            {"Idempotency-Key": "Idempotency-Key must be 1 to 255 characters."}
        )
    with transaction.atomic():
        if conversation.service_request_id:
            ServiceRequest.objects.select_for_update().get(
                pk=conversation.service_request_id
            )
        conversation = (
            Conversation.objects.select_for_update(of=("self",))
            .select_related("artisan__user", "customer")
            .get(pk=conversation.pk)
        )
        if key:
            existing = Offer.objects.filter(
                created_by=user, idempotency_key=key
            ).first()
            if existing:
                if (
                    existing.payload_hash
                    and existing.payload_hash != quote_payload_hash(payload)
                ):
                    raise ValidationError(
                        "This offer key was already used for different terms."
                    )
                if existing.conversation_id != conversation.id:
                    raise ValidationError(
                        "This idempotency key is already associated with another conversation."
                    )
                normalized_existing_parent = (
                    str(existing.parent_offer_id)
                    if existing.parent_offer_id is not None
                    else None
                )
                requested_parent_id = (
                    str(parent_offer_id) if parent_offer_id is not None else None
                )
                if normalized_existing_parent != requested_parent_id:
                    raise ValidationError(
                        "This idempotency key was already used for a different offer operation."
                    )
                return existing
        parent = None
        if parent_offer_id:
            try:
                parent = Offer.objects.select_for_update(of=("self",)).get(
                    pk=parent_offer_id
                )
            except Offer.DoesNotExist as exc:
                raise NotFound("Parent offer not found.") from exc
        values = _validate_offer_common(
            conversation=conversation, user=user, payload=payload, parent_offer=parent
        )
        (
            labour,
            materials,
            total,
            scheduled_start,
            scheduled_end,
            expires_at,
            materials_included,
            transport,
            additional,
            additional_charge_details,
            normalized_items,
            duration_value,
            duration_unit,
        ) = values
        if parent:
            parent.status = Offer.Status.COUNTERED
            parent.save(update_fields=["status", "updated_at"])
        _ensure_request_for_offer(conversation, scheduled_start=scheduled_start)
        financial = _quote_financial_snapshot(total, conversation)
        try:
            with transaction.atomic():
                from django.db.models import Max

                version = (
                    Offer.objects.filter(conversation=conversation).aggregate(
                        value=Max("version")
                    )["value"]
                    or 0
                ) + 1
                offer = Offer.objects.create(
                    version=version,
                    conversation=conversation,
                    created_by=user,
                    parent_offer=parent,
                    labour_amount=labour,
                    materials_amount=materials,
                    total_amount=total,
                    **financial,
                    materials_included=materials_included,
                    payload_hash=quote_payload_hash(payload),
                    transport_amount=transport,
                    additional_amount=additional,
                    additional_charge_details=additional_charge_details,
                    scheduled_start=scheduled_start,
                    scheduled_end=scheduled_end,
                    duration_value=duration_value,
                    duration_unit=duration_unit,
                    expires_at=expires_at,
                    idempotency_key=key,
                )
                if normalized_items:
                    OfferMaterial.objects.bulk_create(
                        [
                            OfferMaterial(offer=offer, **item)
                            for item in normalized_items
                        ]
                    )
        except IntegrityError as exc:
            if idempotency_key:
                existing = Offer.objects.filter(
                    created_by=user, idempotency_key=key
                ).first()
                if existing:
                    if (
                        existing.payload_hash
                        and existing.payload_hash != quote_payload_hash(payload)
                    ):
                        raise ValidationError(
                            "This offer key was already used for different terms."
                        )
                    normalized_existing_parent = (
                        str(existing.parent_offer_id)
                        if existing.parent_offer_id is not None
                        else None
                    )
                    requested_parent_id = (
                        str(parent_offer_id) if parent_offer_id is not None else None
                    )
                    if (
                        existing.conversation_id != conversation.id
                        or normalized_existing_parent != requested_parent_id
                    ):
                        raise ValidationError(
                            "This idempotency key was already used for a different offer operation."
                        ) from exc
                    return existing
            raise ValidationError(
                "Unable to create offer due to a concurrent update."
            ) from exc
        record_conversation_event(
            conversation=conversation,
            event_code="OFFER_COUNTERED" if parent else "OFFER_CREATED",
            event_key=f"offer:{offer.id}:created",
            metadata={
                "offer_id": str(offer.id),
                "total_amount": str(total),
                "currency": "NGN",
            },
            body=(
                f"Offer created for {money_text(int(total * 100))}."
                if not parent
                else f"Counter offer created for {money_text(int(total * 100))}."
            ),
        )
        conversation.save(update_fields=["updated_at"])
        offer = (
            Offer.objects.select_related(
                "conversation__customer",
                "conversation__artisan__user",
                "conversation__service_request__category",
                "created_by",
            )
            .prefetch_related("materials")
            .get(pk=offer.pk)
        )
        notify_counter = bool(parent)
    # Delivered after the offer is committed: a notification failure must never
    # roll back a saved quote, and the caller can see whether it actually went.
    notify_offer_received(offer, counter=notify_counter)
    return offer


#: The itemised fields an artisan may still change while a quote is pending,
#: unexpired and unseen. The id, the version, the author and the parent link are
#: deliberately absent: an edit never rewrites the identity of the quote.
EDITABLE_OFFER_FIELDS = (
    "labour_amount",
    "materials_amount",
    "transport_amount",
    "additional_amount",
    "additional_charge_details",
    "materials_included",
    "total_amount",
    "scheduled_start",
    "scheduled_end",
    "duration_value",
    "duration_unit",
    "expires_at",
)


def _load_editable_offer(*, conversation, user, offer_id):
    """Fetch an offer the caller may still edit or withdraw, or explain why not."""
    try:
        offer = Offer.objects.select_for_update(of=("self",)).get(
            pk=offer_id, conversation=conversation
        )
    except (Offer.DoesNotExist, ValueError):
        raise NotFound("Offer not found.") from None
    if offer.created_by_id != user.id:
        raise PermissionDenied("Only the artisan who sent this offer can change it.")
    allowed, reason = offer.edit_window_state()
    if not allowed:
        raise ValidationError(reason or "This offer can no longer be changed.")
    latest = (
        Offer.objects.filter(conversation=conversation, status=Offer.Status.PROPOSED)
        .order_by("-created_at")
        .first()
    )
    if latest is not None and latest.id != offer.id:
        raise ValidationError(
            "A newer version of this offer is already with the customer. Send "
            "another version instead of changing the superseded one."
        )
    return offer


def mark_offer_seen(*, offer, user):
    """Close the edit window once the customer has been shown the quote.

    Called when the customer opens the conversation: from that moment the price
    can only be answered, never silently changed underneath them.
    """
    if offer.conversation.customer_id != user.id:
        return False
    return offer.mark_seen_by_customer()


def edit_offer(*, conversation, user, offer_id, payload, idempotency_key=None):
    """Rewrite the itemised terms of a quote the customer has not seen yet.

    Ownership, the pending status, the expiry and the unread state are all
    enforced here on locked rows, so a stale page, a second tab or a replayed
    request cannot change a price the customer is already looking at. The terms
    as they were are written to the revision history first.
    """
    key = str(idempotency_key).strip() if idempotency_key is not None else None
    with transaction.atomic():
        if conversation.service_request_id:
            ServiceRequest.objects.select_for_update().get(
                pk=conversation.service_request_id
            )
        conversation = (
            Conversation.objects.select_for_update(of=("self",))
            .select_related("artisan__user", "customer")
            .get(pk=conversation.pk)
        )
        offer = _load_editable_offer(
            conversation=conversation, user=user, offer_id=offer_id
        )
        previous_snapshot = offer.snapshot()
        if key:
            already = offer.revisions.filter(action=OfferRevision.Action.EDITED, reason=key).first()
            if already is not None:
                return offer
        values = _validate_offer_common(
            conversation=conversation,
            user=user,
            payload=payload,
            editing_offer=offer,
        )
        (
            labour,
            materials,
            total,
            scheduled_start,
            scheduled_end,
            expires_at,
            materials_included,
            transport,
            additional,
            additional_charge_details,
            normalized_items,
            duration_value,
            duration_unit,
        ) = values
        _ensure_request_for_offer(conversation, scheduled_start=scheduled_start)
        financial = _quote_financial_snapshot(total, conversation)

        updates = {
            "labour_amount": labour,
            "materials_amount": materials,
            "transport_amount": transport,
            "additional_amount": additional,
            "additional_charge_details": additional_charge_details,
            "materials_included": materials_included,
            "total_amount": total,
            **financial,
            "scheduled_start": scheduled_start,
            "scheduled_end": scheduled_end,
            "duration_value": duration_value,
            "duration_unit": duration_unit,
            "expires_at": expires_at,
        }
        changed_fields = [
            field
            for field in updates
            if getattr(offer, field) != updates[field]
        ]
        materials_changed = normalized_items is not None and previous_snapshot.get(
            "materials"
        ) != [
            {
                "name": item.get("name"),
                "unit": item.get("unit", ""),
                "quantity": str(item.get("quantity")),
                "unit_price": str(item.get("unit_price")),
                "line_total": str(item.get("line_total")),
            }
            for item in normalized_items
        ]
        if materials_changed:
            changed_fields.append("materials")
        if not changed_fields:
            return offer
        for field, value in updates.items():
            setattr(offer, field, value)
        offer.payload_hash = quote_payload_hash(payload)
        offer.save(update_fields=[*updates, "payload_hash", "updated_at"])
        if normalized_items is not None:
            offer.materials.all().delete()
            OfferMaterial.objects.bulk_create(
                [OfferMaterial(offer=offer, **item) for item in normalized_items]
            )
        OfferRevision.objects.create(
            offer=offer,
            action=OfferRevision.Action.EDITED,
            actor=user,
            version=offer.version,
            snapshot=previous_snapshot,
            reason=(key or "")[:500],
        )
        record_conversation_event(
            conversation=conversation,
            event_code="OFFER_EDITED",
            event_key=f"offer:{offer.id}:edited:{offer.updated_at.timestamp()}",
            metadata={
                "offer_id": str(offer.id),
                "total_amount": str(total),
                "changed_fields": changed_fields,
                "currency": "NGN",
            },
            body=f"Quote updated. Payable total is now {money_text(int(total * 100))}.",
        )
        conversation.save(update_fields=["updated_at"])
        offer = (
            Offer.objects.select_related(
                "conversation__customer",
                "conversation__artisan__user",
                "conversation__service_request__category",
                "created_by",
            )
            .prefetch_related("materials")
            .get(pk=offer.pk)
        )
        changed = tuple(changed_fields)
        transaction.on_commit(
            lambda offer=offer: notify_offer_edited(offer, changed_fields=changed)
        )
    return offer


def withdraw_offer(*, conversation, user, offer_id, reason=""):
    """Take a quote back. A soft delete: nothing is destroyed.

    The row is marked withdrawn rather than removed, so the conversation can
    still show what was offered, the customer gets a clear in-app and email
    notice, and the terms are preserved in the revision history for any later
    dispute. A withdrawn offer can never be accepted or superseded.
    """
    clean_reason = str(reason or "").strip()[:500]
    with transaction.atomic():
        if conversation.service_request_id:
            ServiceRequest.objects.select_for_update().get(
                pk=conversation.service_request_id
            )
        conversation = (
            Conversation.objects.select_for_update(of=("self",))
            .select_related("artisan__user", "customer")
            .get(pk=conversation.pk)
        )
        offer = _load_editable_offer(
            conversation=conversation, user=user, offer_id=offer_id
        )
        previous_snapshot = offer.snapshot()
        now = timezone.now()
        OfferRevision.objects.create(
            offer=offer,
            action=OfferRevision.Action.WITHDRAWN,
            actor=user,
            version=offer.version,
            snapshot=previous_snapshot,
            reason=clean_reason,
        )
        offer.status = Offer.Status.CANCELLED
        offer.withdrawn_at = now
        offer.withdrawn_by = user
        offer.withdrawal_reason = clean_reason
        offer.save(
            update_fields=[
                "status",
                "withdrawn_at",
                "withdrawn_by",
                "withdrawal_reason",
                "updated_at",
            ]
        )
        record_conversation_event(
            conversation=conversation,
            event_code="OFFER_WITHDRAWN",
            event_key=f"offer:{offer.id}:withdrawn",
            metadata={
                "offer_id": str(offer.id),
                "total_amount": str(offer.total_amount),
                "reason": clean_reason,
                "currency": "NGN",
            },
            body=(
                f"Quote of {money_text(int(offer.total_amount * 100))} withdrawn."
                + (f" Reason: {clean_reason}." if clean_reason else "")
            ),
        )
        conversation.save(update_fields=["updated_at"])
        transaction.on_commit(
            lambda offer=offer: notify_offer_withdrawn(offer, reason=clean_reason)
        )
    return offer


def decline_offer(*, conversation, user, offer_id):
    with transaction.atomic():
        if conversation.service_request_id:
            ServiceRequest.objects.select_for_update().get(
                pk=conversation.service_request_id
            )
        conversation = (
            Conversation.objects.select_for_update(of=("self",))
            .select_related("artisan__user", "customer")
            .get(pk=conversation.pk)
        )
        try:
            offer = Offer.objects.select_for_update(of=("self",)).get(
                pk=offer_id, conversation=conversation
            )
        except Offer.DoesNotExist as exc:
            raise NotFound("Offer not found.") from exc
        if conversation.customer_id != user.id:
            raise PermissionDenied("Only the customer can decline an offer.")
        if offer.created_by_id == user.id:
            raise PermissionDenied("You cannot decline your own offer.")
        if offer.status != Offer.Status.PROPOSED or offer.expires_at <= timezone.now():
            raise ValidationError("Only the current active offer can be declined.")
        offer.status = Offer.Status.DECLINED
        offer.save(update_fields=["status", "updated_at"])
        record_conversation_event(
            conversation=conversation,
            event_code="OFFER_DECLINED",
            event_key=f"offer:{offer.id}:declined",
            metadata={"offer_id": str(offer.id)},
        )
        conversation.save(update_fields=["updated_at"])
        transaction.on_commit(lambda offer=offer: notify_offer_resolved(offer, accepted=False))
    return offer


def accept_offer(*, conversation, user, offer_id):
    if conversation.customer_id != user.id:
        raise PermissionDenied("Only the customer can accept an artisan offer.")
    with transaction.atomic():
        if conversation.service_request_id:
            ServiceRequest.objects.select_for_update().get(
                pk=conversation.service_request_id
            )
        conversation = (
            Conversation.objects.select_for_update(of=("self",))
            .select_related(
                "customer",
                "artisan__user",
                "service_request__category",
                "service_request__location",
            )
            .get(pk=conversation.pk)
        )
        offer = (
            Offer.objects.select_for_update(of=("self",))
            .filter(pk=offer_id, conversation=conversation)
            .first()
        )
        if offer is None:
            raise NotFound("Offer not found.")
        if offer.status == Offer.Status.ACCEPTED:
            existing_booking = (
                Booking.objects.filter(request_id=conversation.service_request_id)
                .select_related("customer__user", "artisan__user")
                .order_by("-created_at")
                .first()
                if conversation.service_request_id
                else None
            )
            from core.state import BOOKING_TERMINAL_STATUSES

            if (
                existing_booking
                and existing_booking.customer.user_id
                == conversation.service_request.requester_id
                # Re-accepting an already accepted offer is idempotent only while
                # that booking is still live. Once it is cancelled, rejected or
                # completed the agreement is spent: the artisan must send it
                # again and the customer decides on the new version.
                and existing_booking.status not in BOOKING_TERMINAL_STATUSES
            ):
                existing_payment = getattr(existing_booking, "escrow_payment", None)
                return existing_booking, existing_payment, offer
            raise ValidationError(
                "This offer has already been accepted. Ask the artisan to send the "
                "agreement again, then accept the new version."
            )
        if offer.created_by_id == user.id:
            raise PermissionDenied("You cannot accept your own offer.")
        if offer.status != Offer.Status.PROPOSED or offer.expires_at <= timezone.now():
            raise ValidationError("This offer is no longer acceptable.")
        latest = (
            Offer.objects.select_for_update(of=("self",))
            .filter(conversation=conversation, status=Offer.Status.PROPOSED)
            .order_by("-created_at")
            .first()
        )
        if latest is None or latest.id != offer.id:
            raise ValidationError("Only the current active offer can be accepted.")
        service_request = conversation.service_request
        if service_request is None:
            raise ValidationError(
                "Complete the service request before accepting an offer."
            )
        if service_request.status == ServiceRequest.Status.DRAFT:
            service_request.status = ServiceRequest.Status.OPEN
            service_request.save(update_fields=["status", "updated_at"])
        if service_request.status != ServiceRequest.Status.OPEN:
            raise ValidationError("This request is no longer open for booking.")
        artisan = conversation.artisan
        if (
            artisan.profile_status != "ACTIVE"
            or not artisan.user.is_active
            or getattr(artisan, "verification", None) is None
            or artisan.verification.verification_status != "VERIFIED"
        ):
            raise PermissionDenied("The artisan is no longer eligible for booking.")
        # Only check the catalogue when the request actually named a category and
        # a location; a chat-first agreement carries neither, and the artisan has
        # already quoted the work in this conversation.
        if service_request.category_id and service_request.location_id:
            if (
                not ArtisanService.objects.filter(
                    artisan=artisan,
                    service__category=service_request.category,
                    service__is_active=True,
                )
                .filter(
                    Q(location=service_request.location)
                    | Q(location__isnull=True)
                    | Q(available_anywhere=True)
                )
                .exists()
            ):
                raise PermissionDenied(
                    "The artisan no longer provides this service in the requested location."
                )
        if Booking.objects.filter(
            request=service_request,
            status__in=[
                Booking.Status.REQUESTED,
                Booking.Status.ACCEPTED,
                Booking.Status.IN_PROGRESS,
                Booking.Status.COMPLETION_REQUESTED,
                Booking.Status.DISPUTED,
            ],
        ).exists():
            raise ValidationError("This service request already has an active booking.")
        if (offer.commission_rate is None or offer.platform_commission_kobo is None
                or offer.artisan_net_kobo is None or offer.customer_fee_kobo is None):
            raise ValidationError("This quotation is missing its accepted financial snapshot and needs finance reconciliation before booking. No payment was created.")
        from payments.payout_eligibility import minimum_kobo
        if offer.artisan_net_kobo < minimum_kobo():
            raise ValidationError("This quotation does not meet the per-booking minimum artisan net entitlement.")
        customer_profile = CustomerProfile.objects.filter(user=user).first()
        if not customer_profile:
            raise PermissionDenied("A customer profile is required before booking.")
        booking_created = True
        try:
            with transaction.atomic():
                booking = Booking.objects.create(
                    request=service_request,
                    artisan=artisan,
                    customer=customer_profile,
                    scheduled_time_start=offer.scheduled_start,
                    scheduled_time_end=offer.scheduled_end,
                    price_agreed=offer.total_amount,
                    # Snapshot the agreed duration from the accepted offer: this is
                    # what the service countdown measures once work truly starts.
                    service_duration_value=offer.duration_value,
                    service_duration_unit=offer.duration_unit,
                    status=Booking.Status.ACCEPTED,
                    source="WEB",
                )
        except IntegrityError:
            booking_created = False
            booking = (
                Booking.objects.filter(
                    request=service_request,
                    status__in=[
                        Booking.Status.REQUESTED,
                        Booking.Status.ACCEPTED,
                        Booking.Status.IN_PROGRESS,
                        Booking.Status.COMPLETION_REQUESTED,
                        Booking.Status.DISPUTED,
                    ],
                )
                .select_related("customer__user", "artisan__user")
                .order_by("-created_at")
                .first()
            )
            if (
                booking is None
                or booking.customer_id != customer_profile.id
                or booking.artisan_id != artisan.id
            ):
                raise ValidationError(
                    "This service request already has an active booking."
                ) from None
            existing_offer = (
                Offer.objects.filter(
                    conversation=conversation, status=Offer.Status.ACCEPTED
                )
                .order_by("-updated_at")
                .first()
            )
            if existing_offer:
                offer = existing_offer
            existing_payment = getattr(booking, "escrow_payment", None)
            if existing_payment:
                return booking, existing_payment, offer
        if booking_created:
            BookingStatusHistory.objects.create(
                booking=booking,
                status=Booking.Status.ACCEPTED,
                changed_by="CUSTOMER",
                changed_by_user=user,
                notes="Booking created automatically from accepted offer.",
            )
            # The request has been attended to: it leaves the customer's request
            # list, but the row stays for bookings, history and reporting.
            service_request.mark_attended()
        offer.status = Offer.Status.ACCEPTED
        offer.save(update_fields=["status", "updated_at"])
        Offer.objects.filter(
            conversation=conversation, status=Offer.Status.PROPOSED
        ).exclude(pk=offer.pk).update(status=Offer.Status.CANCELLED)
        payment = prepare_booking_payment(booking=booking)
        record_conversation_event(
            conversation=conversation,
            event_code="OFFER_ACCEPTED",
            event_key=f"offer:{offer.id}:accepted",
            metadata={
                "offer_id": str(offer.id),
                "total_amount": str(offer.total_amount),
                "currency": "NGN",
            },
        )
        record_conversation_event(
            conversation=conversation,
            event_code="BOOKING_CREATED",
            event_key=f"booking:{booking.id}:created",
            metadata={"booking_id": str(booking.id)},
        )
        record_conversation_event(
            conversation=conversation,
            event_code="BOOKING_ACCEPTED",
            event_key=f"booking:{booking.id}:accepted",
            metadata={"booking_id": str(booking.id)},
        )
        record_conversation_event(
            conversation=conversation,
            event_code="PAYMENT_PENDING",
            event_key=f"payment:{payment.id}:pending",
            metadata={
                "payment_id": str(payment.id),
                "amount_kobo": payment.total_amount_kobo,
                "currency": "NGN",
            },
        )
        transaction.on_commit(
            lambda payment_id=str(payment.id): __import__(
                "payments.tasks", fromlist=["initialize_prepared_payment"]
            ).initialize_prepared_payment.delay(payment_id),
            robust=True,
        )
        conversation.save(update_fields=["updated_at"])
        transaction.on_commit(
            lambda offer=offer: notify_offer_resolved(offer, accepted=True), robust=True
        )
    return booking, payment, offer


def expire_offers(*, batch_size=500):
    now = timezone.now()
    expired = []
    ids = list(
        Offer.objects.filter(
            status=Offer.Status.PROPOSED, expires_at__lte=now
        ).values_list("id", flat=True)[:batch_size]
    )
    for offer_id in ids:
        with transaction.atomic():
            offer = (
                Offer.objects.select_for_update(of=("self",))
                .filter(
                    pk=offer_id,
                    status=Offer.Status.PROPOSED,
                    expires_at__lte=timezone.now(),
                )
                .select_related("conversation")
                .first()
            )
            if not offer:
                continue
            offer.status = Offer.Status.EXPIRED
            offer.save(update_fields=["status", "updated_at"])
            record_conversation_event(
                conversation=offer.conversation,
                event_code="OFFER_EXPIRED",
                event_key=f"offer:{offer.id}:expired",
                metadata={"offer_id": str(offer.id)},
            )
            expired.append(str(offer.id))
    return expired


def delete_message(*, conversation, user, message_id):
    """Remove what a message said, for everyone, and keep the record.

    Either side may withdraw something they wrote. The message does not vanish:
    the row, its sender and its timestamps stay, because a marketplace chat is
    evidence when a booking is disputed. What goes is the content, and both
    people are shown the same plain line where the text used to be, so nobody
    is left reading words the other side believes are gone.

    Guarded server-side, exactly as the button is guarded in the browser: only
    the author, only their own chat message, and never a system event -- those
    are the audit trail of the booking itself.
    """
    message = (
        Message.objects.select_for_update()
        .filter(conversation=conversation, pk=message_id)
        .first()
    )
    if message is None:
        raise ValidationError({"detail": "That message is no longer available."})
    if message.message_type != Message.MessageType.USER:
        raise ValidationError(
            {"detail": "Service updates cannot be deleted: they are the record of the job."}
        )
    if not message.sender_id:
        raise ValidationError({"detail": "That message cannot be deleted."})
    if message.sender_id != user.id:
        raise PermissionDenied("You can only delete messages you sent.")
    if message.deleted_at:
        # Already gone. Reporting success keeps a double tap from looking like
        # a failure without letting a second delete touch the record again.
        return message
    now = timezone.now()
    message.body = ""
    message.metadata = {
        **(message.metadata if isinstance(message.metadata, dict) else {}),
        "deleted": {
            "at": now.isoformat(),
            "by": str(user.id),
            "had_attachments": message.attachments.exists(),
        },
    }
    message.deleted_at = now
    message.deleted_by = user
    message.save(update_fields=["body", "metadata", "deleted_at", "deleted_by"])
    # The files stay on disk for the audit window; only the chat stops showing
    # them, so a deleted message is no longer a way to reach the media.
    return message


def mark_conversation_read(*, conversation, user, last_message_id=None):
    """Advance ``user``'s read marker to ``last_message_id`` (default: now).

    Idempotent and monotonic by construction:

    * the (conversation, user) row is created exactly once, ever -- concurrent
      first reads race on the unique constraint and the loser re-reads the
      winner's row instead of raising;
    * the marker advances with one conditional ``UPDATE ... WHERE last_read_at
      IS NULL OR last_read_at < seen_at`` -- the marker can never move
      backwards, and a repeated or out-of-order request performs no write at
      all;
    * no ``select_for_update()`` is used: on SQLite it is a no-op that only
      serialises writers further, and the conditional update gives the same
      guarantee with one statement.

    Returns the number of messages still unread for ``user``.
    """
    seen_at = timezone.now()
    if last_message_id:
        seen = Message.objects.filter(
            conversation=conversation, pk=last_message_id
        ).values("created_at").first()
        if not seen:
            raise ValidationError(
                "The read marker must identify a message in this conversation."
            )
        seen_at = seen["created_at"]
    now = timezone.now()
    with transaction.atomic():
        # Create-if-absent behind a SAVEPOINT: a concurrent first read that
        # loses the insert raises IntegrityError, and only the savepoint is
        # rolled back -- the outer transaction stays usable and the loser
        # proceeds with the conditional advance like everyone else.
        try:
            with transaction.atomic():
                ConversationReadState.objects.create(
                    conversation=conversation, user=user, last_read_at=None
                )
        except IntegrityError:
            pass
        ConversationReadState.objects.filter(
            conversation=conversation, user=user
        ).filter(
            Q(last_read_at__isnull=True) | Q(last_read_at__lt=seen_at)
        ).update(last_read_at=seen_at, updated_at=now)
        state = (
            ConversationReadState.objects.filter(conversation=conversation, user=user)
            .only("last_read_at")
            .first()
        )
    last_read_at = state.last_read_at if state else now
    return (
        Message.objects.filter(
            conversation=conversation, created_at__gt=last_read_at
        )
        .exclude(sender=user)
        .count()
    )


def unread_message_total(*, user):
    """Total unread messages addressed to ``user`` across every conversation.

    This is the message badge only: it never includes workflow notifications.
    It uses exactly the same per-user read watermark as the inbox list and as
    ``mark_conversation_read``, so polling cannot double count and a read can
    only clear the same messages it marked.
    """
    conversation_ids = list(
        Conversation.objects.filter(Q(customer=user) | Q(artisan__user=user))
        .values_list("id", flat=True)
    )
    if not conversation_ids:
        return 0
    read_map = {
        row.conversation_id: row.last_read_at
        for row in ConversationReadState.objects.filter(
            user=user, conversation_id__in=conversation_ids
        )
    }
    unread_filter = Q()
    for conversation_id in conversation_ids:
        read_at = read_map.get(conversation_id)
        message_filter = Q(conversation_id=conversation_id)
        if read_at is not None:
            message_filter &= Q(created_at__gt=read_at)
        unread_filter |= message_filter
    return (
        Message.objects.filter(unread_filter)
        .exclude(sender=user)
        .values("id")
        .count()
    )


def open_conversation_dispute(*, conversation, user, reason):
    if (
        conversation.conversation_type != Conversation.ConversationType.SERVICE
        or conversation.customer_id != user.id
    ):
        raise PermissionDenied(
            "Only the customer in this service conversation can dispute its booking."
        )
    if not conversation.service_request_id or not conversation.artisan_id:
        raise ValidationError("There is no booking to dispute.")
    with transaction.atomic():
        booking = (
            Booking.objects.select_for_update(of=("self",))
            .select_related("request", "customer__user", "artisan__user")
            .filter(
                request_id=conversation.service_request_id,
                customer__user_id=conversation.customer_id,
                artisan_id=conversation.artisan_id,
                request__requester_id=conversation.customer_id,
            )
            .filter(
                status__in=[
                    Booking.Status.ACCEPTED,
                    Booking.Status.IN_PROGRESS,
                    Booking.Status.COMPLETION_REQUESTED,
                ]
            )
            .first()
        )
        if not booking:
            raise ValidationError(
                "This booking cannot be disputed in its current state."
            )
        existing_case = SupportCase.objects.filter(
            booking=booking,
            case_type=SupportCase.CaseType.DISPUTE,
            status__in=[SupportCase.Status.OPEN, SupportCase.Status.UNDER_REVIEW],
        ).first()
        if existing_case:
            raise ValidationError("An active dispute already exists for this booking.")
        from core.state import BOOKING_TRANSITIONS, require_transition

        booking_status_before_dispute = booking.status
        require_transition(
            BOOKING_TRANSITIONS,
            booking.status,
            Booking.Status.DISPUTED,
            resource="booking",
        )
        booking.status = Booking.Status.DISPUTED
        booking.save(update_fields=["status", "updated_at"])
        try:
            from payments.models import EscrowPayment

            payments = (
                EscrowPayment.objects.select_for_update(of=("self",))
                .filter(booking=booking)
                .order_by("pk")
            )
            for payment in payments:
                if payment.status in [
                    EscrowPayment.Status.HELD,
                    EscrowPayment.Status.RELEASE_PENDING,
                ]:
                    payment.status = EscrowPayment.Status.DISPUTED
                    payment.failure_reason = reason
                    payment.save(
                        update_fields=["status", "failure_reason", "updated_at"]
                    )
        except ImportError:
            pass
        BookingStatusHistory.objects.create(
            booking=booking,
            status=Booking.Status.DISPUTED,
            changed_by="CUSTOMER",
            changed_by_user=user,
            notes=reason,
        )
        from django.db import IntegrityError

        try:
            with transaction.atomic():
                case = create_support_case(
                    opened_by=user,
                    booking=booking,
                    conversation=conversation,
                    case_type=SupportCase.CaseType.DISPUTE,
                    priority=SupportCase.Priority.HIGH,
                    subject=f"Booking dispute: {booking.pk}",
                    description=reason,
                    booking_status_before_dispute=booking_status_before_dispute,
                )
        except IntegrityError as exc:
            existing_case = SupportCase.objects.filter(
                booking=booking,
                case_type=SupportCase.CaseType.DISPUTE,
                status__in=[SupportCase.Status.OPEN, SupportCase.Status.UNDER_REVIEW],
            ).first()
            if existing_case:
                raise ValidationError(
                    "An active dispute already exists for this booking."
                ) from exc
            raise
        record_conversation_event(
            conversation=conversation,
            event_code="DISPUTE_OPENED",
            event_key=f"booking:{booking.id}:disputed",
            metadata={"booking_id": str(booking.id), "case_id": case.id},
        )
        conversation.save(update_fields=["updated_at"])
    return booking, case


def _booking_for_conversation(conversation):
    if (
        conversation.conversation_type != Conversation.ConversationType.SERVICE
        or not conversation.service_request_id
        or conversation.service_request.status == "DRAFT"
        or not conversation.customer_id
        or not conversation.artisan_id
    ):
        return None
    return (
        Booking.objects.filter(
            request_id=conversation.service_request_id,
            customer__user_id=conversation.customer_id,
            artisan_id=conversation.artisan_id,
            request__requester_id=conversation.customer_id,
        )
        .select_related("request", "customer__user", "artisan__user")
        .order_by("-created_at")
        .first()
    )


def _available_actions(*, conversation, user, booking=None, offer=None):
    now = timezone.now()
    actions = ["SEND_MESSAGE"]
    if conversation.conversation_type == Conversation.ConversationType.DIRECT:
        return actions if conversation.participants.filter(pk=user.id).exists() else []
    is_customer = conversation.customer_id == user.id
    is_artisan = bool(
        conversation.artisan_id and conversation.artisan.user_id == user.id
    )
    if not is_customer and not is_artisan:
        return []
    if (
        conversation.service_request_id
        and conversation.service_request.status == "CLOSED"
    ):
        # Closed conversations are read-only archives, not active chat rooms.
        return []
    # A cancelled, declined or completed booking is closed history. It is still
    # displayed, but it must not own the room's controls: the artisan can put a
    # new (or the same) agreement in front of the customer and the customer gets
    # their ACCEPT / DECLINE decision back on that new version.
    closed_booking = (
        booking
        if booking is not None
        and booking.status
        in {
            Booking.Status.CANCELLED,
            Booking.Status.REJECTED,
            Booking.Status.COMPLETED,
        }
        else None
    )
    if closed_booking is not None:
        booking = None
        if closed_booking.status == Booking.Status.COMPLETED and is_customer:
            from reviews.models import Review

            if not Review.objects.filter(booking=closed_booking).exists():
                actions.append("REVIEW")
        if closed_booking.status in {
            Booking.Status.CANCELLED,
            Booking.Status.REJECTED,
        } and is_artisan:
            actions.append("SEND_OFFER")
            if conversation.offers.filter(status=Offer.Status.ACCEPTED).exists():
                actions.append("RESEND_AGREEMENT")
    if not booking:
        if is_artisan:
            if offer and offer.status == Offer.Status.REVISION_REQUESTED:
                actions.append("REVISE_OFFER")
            if (
                offer
                and offer.created_by_id == conversation.customer_id
                and offer.status == Offer.Status.PROPOSED
                and offer.expires_at > now
            ):
                actions.append("COUNTER_OFFER")
            elif not offer:
                # Booking is the artisan's job: they can always quote, with no
                # customer-filled request form in the way.
                actions.append("SEND_OFFER")
        if (
            is_customer
            and offer
            and conversation.artisan_id
            and offer.created_by_id == conversation.artisan.user_id
            and offer.status == Offer.Status.PROPOSED
            and offer.expires_at > now
        ):
            actions.extend(["ACCEPT_OFFER", "DECLINE_OFFER", "COUNTER_OFFER"])
        if is_customer and not conversation.request_submitted:
            actions.append("EDIT_REQUEST")
        return actions
    if booking.status == Booking.Status.ACCEPTED:
        if (
            is_customer
            and getattr(booking, "escrow_payment", None)
            and booking.escrow_payment.status == "PAYMENT_PENDING"
            and not booking.escrow_payment.link_voided_at
        ):
            actions.append("PAY")
        if (
            is_artisan
            and getattr(booking, "escrow_payment", None)
            and booking.escrow_payment.status == "HELD"
        ):
            actions.append("START_BOOKING")
    if booking.status == Booking.Status.IN_PROGRESS and is_artisan:
        # Keep the completion action out of the conversation UI until every open add-on
        # negotiation is resolved and every approved add-on has provider-confirmed escrow.
        from booking.additional_orders import approved_addon_funding
        from booking.models import BookingAdditionalOrder

        has_open_addon = BookingAdditionalOrder.objects.filter(
            booking=booking, status=BookingAdditionalOrder.Status.NEGOTIATING
        ).exists()
        all_approved_addons_funded, _funded_payments, _unpaid_orders = (
            approved_addon_funding(booking)
        )
        if not has_open_addon and all_approved_addons_funded:
            actions.append("SUBMIT_COMPLETION")
    if booking.status == Booking.Status.COMPLETION_REQUESTED and is_customer:
        actions.extend(["CONFIRM_COMPLETION", "DISPUTE"])
    if (
        booking.status
        in {
            Booking.Status.ACCEPTED,
            Booking.Status.IN_PROGRESS,
            Booking.Status.COMPLETION_REQUESTED,
        }
        and is_customer
    ):
        if "DISPUTE" not in actions:
            actions.append("DISPUTE")
        # Cancelling is only offered while no money is committed: once escrow
        # holds funds the refund/dispute process owns the booking and the API
        # would reject a plain cancellation anyway.
        payment = getattr(booking, "escrow_payment", None)
        committed = bool(
            payment and payment.status in COMMITTED_PAYMENT_STATUSES
        )
        if booking.status in {Booking.Status.REQUESTED, Booking.Status.ACCEPTED} and not committed:
            actions.append("CANCEL")
    if booking.status == Booking.Status.COMPLETED and is_customer:
        from reviews.models import Review

        if not Review.objects.filter(booking=booking).exists():
            actions.append("REVIEW")
    if booking.status == Booking.Status.CANCELLED and is_artisan:
        # The request is reopened by the cancellation, so the artisan can put the
        # same agreement (or an edited one) back in front of the customer.
        actions.append("SEND_OFFER")
        if conversation.offers.filter(status=Offer.Status.ACCEPTED).exists():
            actions.append("RESEND_AGREEMENT")
    return list(dict.fromkeys(actions))


def hydrate_conversation(conversation, *, user, unread_count=False):
    booking = getattr(conversation, "_booking", None) or _booking_for_conversation(
        conversation
    )
    offer = getattr(conversation, "_active_offer", None) or get_current_offer(
        conversation
    )
    conversation._booking = booking
    conversation._active_offer = offer
    payment = getattr(booking, "escrow_payment", None) if booking else None
    conversation._conversation_state = derive_conversation_state(
        conversation=conversation, booking=booking, offer=offer, payment=payment
    )
    conversation._available_actions = _available_actions(
        conversation=conversation, user=user, booking=booking, offer=offer
    )
    conversation._description_confirmed_at = getattr(
        conversation, "description_confirmed_at", None
    )
    conversation._description_confirmed = description_currently_confirmed(conversation)
    read_state = getattr(conversation, "_read_state", None)
    unread_qs = Message.objects.filter(conversation=conversation).exclude(sender=user)
    if read_state and read_state.last_read_at:
        unread_qs = unread_qs.filter(created_at__gt=read_state.last_read_at)
    conversation._unread_count = (
        unread_qs.count() if unread_count else int(unread_qs.exists())
    )
    conversation._unread = bool(conversation._unread_count)
    conversation._last_message_at = (
        Message.objects.filter(conversation=conversation)
        .order_by("-created_at")
        .values_list("created_at", flat=True)
        .first()
    )
    return conversation


def start_category_request(*, user, category_id=None, service_id=None):
    if not hasattr(user, "customer_profile"):
        raise PermissionDenied("A customer profile is required.")
    service = (
        Service.objects.select_related("category")
        .filter(pk=service_id, is_active=True)
        .first()
        if service_id
        else None
    )
    if service_id and not service:
        raise ValidationError({"service_id": "Choose an active service."})
    category = (
        service.category
        if service
        else ServiceCategory.objects.filter(pk=category_id).first()
    )
    if not category:
        raise ValidationError({"category_id": "Choose a real service category."})
    # Lock the owner, not presence state, to serialize identical draft starts.
    from django.contrib.auth import get_user_model

    with transaction.atomic():
        get_user_model().objects.select_for_update().get(pk=user.pk)
        import hashlib

        key = (
            "category-draft:"
            + hashlib.sha256(
                f'{user.pk}:{category.pk}:{service.pk if service else "all"}'.encode()
            ).hexdigest()
        )
        room = (
            Conversation.objects.select_for_update()
            .filter(direct_key=key, service_request__status="DRAFT")
            .first()
        )
        created = room is None
        if created:
            room = Conversation.objects.create(
                conversation_type="SERVICE",
                customer=user,
                direct_key=key,
                draft={
                    "category_id": str(category.pk),
                    **({"service_id": str(service.pk)} if service else {}),
                },
            )
            room.participants.add(user)
            record_conversation_event(
                conversation=room,
                event_code="CONVERSATION_STARTED",
                event_key=f"conversation:{room.pk}:started",
                body=(
                    "This chat is open. Ask a question, send a photo or a voice note; "
                    "when you are ready, choose Request service so an artisan can reply "
                    "with a formal itemised offer."
                ),
            )
        # Every room shows a greeting the moment it is opened, including a room
        # that already existed from an earlier draft.
        ensure_conversation_greeting(conversation=room)
        return room, created


def claim_request_room(*, user, request_id):
    artisan = getattr(user, "artisan_profile", None)
    if not artisan:
        raise PermissionDenied("Only an eligible artisan can respond.")
    with transaction.atomic():
        get_artisan_or_403(user=user, artisan_id=artisan.pk, allow_self=True)
        req = (
            ServiceRequest.objects.select_for_update()
            .filter(pk=request_id, status="OPEN")
            .first()
        )
        if not req:
            raise NotFound("An open service request was not found.")
        if req.requester_id == user.pk:
            raise PermissionDenied("You cannot respond to your own request.")
        if not req.service_id:
            raise ValidationError(
                "The customer must select a service before submission."
            )
        validate_service_for_artisan(artisan=artisan, service_id=req.service_id)
        validate_artisan_location(
            artisan=artisan, service=req.service, location_id=req.location_id
        )
        room = (
            Conversation.objects.select_for_update().filter(service_request=req).first()
        )
        if room and room.artisan_id and room.artisan_id != artisan.pk:
            raise ValidationError("This request already has an assigned service room.")
        if room is None:
            room = Conversation.objects.create(
                conversation_type="SERVICE",
                customer_id=req.requester_id,
                artisan=artisan,
                service_request=req,
            )
        else:
            room.artisan = artisan
            room.save(update_fields=["artisan", "updated_at"])
        room.participants.set([req.requester_id, user.pk])
        ensure_conversation_greeting(conversation=room)
        record_conversation_event(
            conversation=room,
            event_code="ARTISAN_RESPONDED",
            event_key=f"request:{req.pk}:artisan:{artisan.pk}:responded",
            body="An eligible artisan has joined this request to discuss the work and prepare a formal quote.",
        )
        return room, False


def request_quote_revision(*, conversation, user, offer_id):
    if conversation.customer_id != user.pk:
        raise PermissionDenied("Only the customer may request a quote revision.")
    with transaction.atomic():
        offer = (
            Offer.objects.select_for_update()
            .filter(pk=offer_id, conversation=conversation)
            .first()
        )
        if (
            not offer
            or offer.created_by_id == user.pk
            or offer.status not in ("PROPOSED", "REVISION_REQUESTED")
            or offer.expires_at <= timezone.now()
        ):
            raise ValidationError("This quote cannot be revised.")
        offer.status = "REVISION_REQUESTED"
        offer.save(update_fields=["status", "updated_at"])
        record_conversation_event(
            conversation=conversation,
            event_code="QUOTE_REVISION_REQUESTED",
            event_key=f"offer:{offer.pk}:revision-requested",
            body="The customer requested a revised formal quote. No new amount has been accepted.",
        )
        transaction.on_commit(
            lambda offer=offer: notify_offer_revision_requested(offer), robust=True
        )
        return offer


def quote_payload_hash(payload):
    import hashlib, json
    from django.core.serializers.json import DjangoJSONEncoder

    data = {
        k: str(Decimal(str(payload.get(k, 0))).quantize(Decimal("0.01")))
        for k in (
            "labour_amount",
            "materials_amount",
            "transport_amount",
            "additional_amount",
            "total_amount",
        )
    }
    data["additional_charge_details"] = str(
        payload.get("additional_charge_details", "")
    ).strip()
    # Only the fields the interface still collects take part in the hash, so the
    # same key with the same terms is always recognised as the same submission.
    data["scheduled_start"] = payload.get("scheduled_start")
    data["duration_value"] = str(payload.get("duration_value") or "")
    data["duration_unit"] = str(payload.get("duration_unit") or "").upper()
    items = payload.get("materials") or []
    data["materials"] = [
        {
            "name": str(item.get("name", "")).strip(),
            "unit": str(item.get("unit", "")).strip(),
            "quantity": str(item.get("quantity", "")),
            "unit_price": str(item.get("unit_price", "")),
        }
        for item in items
        if isinstance(item, dict)
    ]
    data["materials_included"] = bool(payload.get("materials_included", False))
    return hashlib.sha256(
        json.dumps(data, sort_keys=True, cls=DjangoJSONEncoder).encode()
    ).hexdigest()
