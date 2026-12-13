"""Public artisan discovery API: normalized filters, bounded pages and shared caching."""
import logging
from decimal import Decimal, InvalidOperation
from uuid import UUID

from django.core.cache import cache
from django.db.models import Count, Exists, OuterRef, Prefetch, Q
from django.utils.text import capfirst
from drf_spectacular.utils import OpenApiParameter, OpenApiResponse, extend_schema, extend_schema_view
from rest_framework import generics, serializers
from rest_framework.exceptions import ValidationError
from rest_framework.filters import OrderingFilter
from rest_framework.pagination import LimitOffsetPagination
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

from home.models import ArtisanProfile, ArtisanService, Institution
from services.serializers import ArtisanServiceSerializer
from services.geography import world_geography
from support.permissions import SupportRolePermission

from .discovery_cache import DISCOVERY_CACHE_TTL, discovery_cache_key
from .performance import annotate_artisan_booking_performance
from .serializers import (
    ArtisanDiscoveryDetailSerializer,
    ArtisanDiscoverySerializer,
    ArtisanProfessionalLinksReviewSerializer,
)

logger = logging.getLogger(__name__)


class ArtisanDiscoveryPagination(LimitOffsetPagination):
    default_limit = 20
    max_limit = 60


class ArtisanDiscoveryOrderingFilter(OrderingFilter):
    """Preserve ``ordering=completion_rate`` while using the live computed rate."""

    def get_ordering(self, request, queryset, view):
        ordering = super().get_ordering(request, queryset, view)
        if not ordering:
            return ordering
        return [
            ("-" if item.startswith("-") else "")
            + ("performance_completion_rate" if item.lstrip("-") == "completion_rate" else item.lstrip("-"))
            for item in ordering
        ]


def _text_param(params, name, max_length):
    value = " ".join(str(params.get(name) or "").split())
    return value[:max_length]


def _boolean_param(params, name):
    raw = str(params.get(name) or "").strip().casefold()
    if not raw:
        return None
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    raise ValidationError({name: "Use true or false."})


def _uuid_param(params, name):
    raw = str(params.get(name) or "").strip()
    if not raw:
        return None
    try:
        return UUID(raw)
    except (TypeError, ValueError, AttributeError):
        raise ValidationError({name: "Select a valid catalogue record."}) from None


def _institution_param(params, name):
    """Resolve an institution by its stable catalogue source ID.

    The public catalogue uses source IDs, which are not guaranteed to be UUIDs.
    Continue accepting a UUID primary key for older shared links, but never assume
    that a valid catalogue identifier is a database primary key.
    """
    raw = _text_param(params, name, 100)
    if not raw:
        return None

    lookup = Q(source_id__iexact=raw)
    try:
        lookup |= Q(pk=UUID(raw))
    except (TypeError, ValueError, AttributeError):
        pass

    institution = (
        Institution.objects.select_related("location")
        .filter(is_active=True)
        .filter(lookup)
        .first()
    )
    if institution is None:
        raise ValidationError({name: "Select an active institution from the catalogue."})
    return institution


def _rating_param(params, name):
    raw = str(params.get(name) or "").strip()
    if not raw:
        return None
    try:
        value = Decimal(raw)
    except (InvalidOperation, TypeError, ValueError):
        raise ValidationError({name: "Enter a rating between 0 and 5."}) from None
    if not value.is_finite() or value < 0 or value > 5:
        raise ValidationError({name: "Enter a rating between 0 and 5."})
    return value


def _canonical_geography_filters(params):
    """Validate and canonicalize public discovery geography query values.

    The picker and the API share ``services.data/world-geography.json``. Profile
    base locations are text snapshots, while service coverage points to the
    marketplace ``Locations`` table; exact, canonical comparisons keep those
    two paths consistent and prevent substring matches such as Niger/Nigeria.

    State-only and area-only API filters remain supported where the selected
    label exists in the canonical catalogue. The browser adds the known parent
    country/state when a state/area is chosen from the global picker.
    """
    raw_country = _text_param(params, "country", 100)
    raw_state = _text_param(params, "state", 100)
    raw_area = _text_param(params, "area", 150)
    if not (raw_country or raw_state or raw_area):
        return {"country": "", "state": "", "area": ""}

    geography = world_geography()
    country_lookup = {str(name).casefold(): name for name in geography}

    country = ""
    if raw_country:
        country = country_lookup.get(raw_country.casefold(), "")
        if not country:
            raise ValidationError({"country": "Select a country from the geographical catalogue."})

    state_matches = []
    if raw_state:
        for candidate_country, states in geography.items():
            if country and candidate_country != country:
                continue
            for candidate_state in states:
                if str(candidate_state).casefold() == raw_state.casefold():
                    state_matches.append((candidate_country, candidate_state))
        if not state_matches:
            detail = (
                "Select a state or region belonging to the selected country."
                if country
                else "Select a state or region from the geographical catalogue."
            )
            raise ValidationError({"state": detail})

    state = state_matches[0][1] if state_matches else ""
    area = ""
    if raw_area:
        if country:
            candidate_pairs = [
                (country, state) for state in (
                    [state] if state else list(geography.get(country, {}))
                )
            ]
        elif state_matches:
            # A state label can occur in more than one country. When the country
            # is omitted, validate the locality against every canonical instance
            # of that state rather than whichever country happens to sort first.
            candidate_pairs = state_matches
        else:
            candidate_pairs = [
                (candidate_country, candidate_state)
                for candidate_country, states in geography.items()
                for candidate_state in states
            ]

        for candidate_country, candidate_state in candidate_pairs:
            areas = geography.get(candidate_country, {}).get(candidate_state, [])
            match = next(
                (item for item in areas if str(item).casefold() == raw_area.casefold()),
                None,
            )
            if match is not None:
                area = match
                break
        if not area:
            detail = "Select an area or locality belonging to the selected geographical location."
            raise ValidationError({"area": detail})
    return {"country": country, "state": state, "area": area}


def _service_filter_queryset(params, institution, *, available_anywhere, geography=None):
    """Return service rows matching catalogue and service-availability filters."""
    rows = ArtisanService.objects.filter(service__is_active=True)

    category_name = _text_param(params, "category_name", 100)
    if category_name:
        rows = rows.filter(service__category__name__icontains=category_name)

    service_name = _text_param(params, "service_name", 150)
    if service_name:
        rows = rows.filter(service__name__icontains=service_name)

    legacy_service_id = str(params.get("artisan_services__service") or "").strip()
    if legacy_service_id:
        if not legacy_service_id.isdigit():
            raise ValidationError({"artisan_services__service": "Select a valid service catalogue ID."})
        rows = rows.filter(service_id=int(legacy_service_id))

    legacy_category_id = _text_param(params, "artisan_services__service__category", 100)
    if legacy_category_id:
        rows = rows.filter(service__category_id=legacy_category_id)

    legacy_location_id = _uuid_param(params, "artisan_services__location")
    if legacy_location_id:
        rows = rows.filter(location_id=legacy_location_id)

    geography = geography if geography is not None else _canonical_geography_filters(params)
    country = geography["country"]
    state = geography["state"]
    area = geography["area"]
    has_location_filter = bool(country or state or area or institution)

    # A NULL service location is the established API contract for an offering
    # available anywhere; it is not the artisan's registered/physical location.
    local_match = Q(location__isnull=False)
    if country:
        local_match &= Q(location__country__iexact=country)
    if state:
        local_match &= Q(location__state__iexact=state)
    if area:
        local_match &= Q(location__area__iexact=area)
    if institution:
        local_match &= Q(location_id=institution.location_id)

    # A located offering flagged available_anywhere promises every place as
    # well as its own, so it answers any geography filter (and is a valid
    # "anywhere" result). Legacy NULL rows keep their strict meaning: they
    # never bypass a country/state/area filter; available_anywhere=true is how
    # a visitor asks for remote-only offers.
    everywhere_claim = Q(available_anywhere=True)

    if available_anywhere is True:
        rows = rows.filter(Q(location__isnull=True) | everywhere_claim)
    elif available_anywhere is False:
        rows = rows.filter(location__isnull=False)
        if has_location_filter:
            rows = rows.filter(everywhere_claim | local_match)
    elif has_location_filter:
        # A location filter must actually restrict: only services whose coverage
        # is *in* the requested geography qualify — plus everywhere-claiming
        # rows, which the artisan explicitly marked as serving every place.
        rows = rows.filter(everywhere_claim | local_match)

    return rows


def _registered_base_q(country, state, area):
    """Match the artisan's own registered country/state/area.

    The public profile carries the artisan's base (``ArtisanProfile.country/state/area``).
    Location filters must consider it: an artisan registered in Ikeja belongs in an
    "Ikeja" result even when none of their service rows repeat that location, and an
    artisan with no service rows yet must not become invisible to every filter.
    """
    query = Q()
    if country:
        query &= Q(country__iexact=country)
    if state:
        query &= Q(state__iexact=state)
    if area:
        query &= Q(area__iexact=area)
    return query


def _public_queryset():
    anywhere_offer = ArtisanService.objects.filter(
        artisan_id=OuterRef("pk"),
        service__is_active=True,
    ).filter(Q(location__isnull=True) | Q(available_anywhere=True))
    queryset = (
        ArtisanProfile.objects
        .select_related("user", "verification")
        .filter(
            profile_status="ACTIVE",
            verification__verification_status="VERIFIED",
            user__is_active=True,
        )
        .annotate(
            available_anywhere=Exists(anywhere_offer),
            review_count=Count("reviews_received", distinct=True),
        )
    )
    return annotate_artisan_booking_performance(queryset)


def _search_terms(search):
    """Split a search phrase into bounded tokens so "pipe ikeja" matches both words."""
    terms = [term for term in str(search or "").split() if term][:6]
    return [term[:60] for term in terms]


def _profile_search_q(search):
    """Partial (icontains) match against the artisan's public identity and registered base.

    The registered country/state/area are included because visitors search for places
    ("Ikeja", "Ogun") as often as they search for a trade or business name.
    """
    query = Q()
    for term in _search_terms(search):
        query &= (
            Q(user__first_name__icontains=term)
            | Q(user__last_name__icontains=term)
            | Q(business_name__icontains=term)
            | Q(bio__icontains=term)
            | Q(country__icontains=term)
            | Q(state__icontains=term)
            | Q(area__icontains=term)
        )
    return query


def _service_search_q(search):
    """Partial (icontains) match against service names, categories and service coverage."""
    query = Q()
    for term in _search_terms(search):
        query &= (
            Q(service__name__icontains=term)
            | Q(service__category__name__icontains=term)
            | Q(location__area__icontains=term)
            | Q(location__state__icontains=term)
            | Q(location__country__icontains=term)
        )
    return query


@extend_schema_view(
    get=extend_schema(
        tags=["Artisan Discovery"],
        operation_id="artisan_discovery_list",
        description=(
            "Returns eligible public artisans with server-side search, service and "
            "canonical country/state/area filters against registered bases and service coverage, "
            "stable institution IDs, lifetime completed-services counts, ordering "
            "and bounded pagination."
        ),
        parameters=[
            OpenApiParameter("q", str, OpenApiParameter.QUERY, description="Search artisan names, business names, services and service locations."),
            OpenApiParameter("category_name", str, OpenApiParameter.QUERY),
            OpenApiParameter("service_name", str, OpenApiParameter.QUERY),
            OpenApiParameter("country", str, OpenApiParameter.QUERY, description="Canonical country name from the shared geography catalogue; restricts results to the artisan's registered base or explicit service coverage."),
            OpenApiParameter("state", str, OpenApiParameter.QUERY, description="Canonical state or administrative-region label; without country the exact label is matched across countries."),
            OpenApiParameter("area", str, OpenApiParameter.QUERY, description="Canonical locality label; combine with country/state to scope repeated locality names."),
            OpenApiParameter("institution_id", str, OpenApiParameter.QUERY, description="Stable source ID from the active institution catalogue (legacy UUID primary keys are also accepted)."),
            OpenApiParameter("available_anywhere", str, OpenApiParameter.QUERY, description="true for anywhere offers; false for location-specific offers."),
        ],
        responses={
            200: ArtisanDiscoverySerializer(many=True),
            400: OpenApiResponse(description="A filter value is invalid."),
        },
    ),
)
class ArtisanDiscoveryListView(generics.ListAPIView):
    serializer_class = ArtisanDiscoverySerializer
    permission_classes = [AllowAny]
    pagination_class = ArtisanDiscoveryPagination
    filter_backends = [ArtisanDiscoveryOrderingFilter]
    ordering_fields = ["average_rating", "completion_rate", "years_experience", "created_at"]
    ordering = ["-average_rating", "-performance_completion_rate", "id"]
    is_discovery_list = True

    def list(self, request, *args, **kwargs):
        try:
            key = discovery_cache_key(request, self.paginator, default_ordering=self.ordering)
        except Exception:
            key = None
        if key:
            try:
                cached_data = cache.get(key)
            except Exception:
                cached_data = None
            if cached_data is not None:
                return Response(cached_data)

        response = super().list(request, *args, **kwargs)
        if key:
            try:
                cache.set(key, response.data, timeout=DISCOVERY_CACHE_TTL)
            except Exception:
                # Discovery remains available if the configured Redis service is unavailable.
                logger.warning("Artisan discovery cache write failed; serving uncached results.", exc_info=True)
        return response

    def get_queryset(self):
        params = self.request.query_params
        available_anywhere = _boolean_param(params, "available_anywhere")

        institution = _institution_param(params, "institution_id")
        geography_filters = _canonical_geography_filters(params)

        service_rows = _service_filter_queryset(
            params,
            institution,
            available_anywhere=available_anywhere,
            geography=geography_filters,
        ).order_by("service__name", "pk")
        catalogue_filter = any(
            _text_param(params, name, limit)
            for name, limit in (
                ("category_name", 100),
                ("service_name", 150),
                ("artisan_services__service", 32),
                ("artisan_services__service__category", 100),
            )
        )

        filter_country = geography_filters["country"]
        filter_state = geography_filters["state"]
        filter_area = geography_filters["area"]
        has_location_filter = bool(filter_country or filter_state or filter_area or institution)

        has_service_filter = catalogue_filter or has_location_filter or available_anywhere is not None

        queryset = _public_queryset()
        if available_anywhere is False:
            anywhere_offers = ArtisanService.objects.filter(
                artisan_id=OuterRef("pk"), service__is_active=True
            ).filter(Q(location__isnull=True) | Q(available_anywhere=True))
            queryset = queryset.filter(~Exists(anywhere_offers))
        search = _text_param(params, "q", 160)
        if has_service_filter:
            covers_filter = Exists(service_rows.filter(artisan_id=OuterRef("pk")))
            if has_location_filter:
                # Location can match either an artisan's registered base or an
                # explicitly covered service location. When a category/service is
                # also selected, the registered-base path must still prove that
                # the artisan offers that catalogue service; otherwise choosing a
                # location plus a category accidentally returns every artisan
                # registered in that place, regardless of what they offer.
                if filter_country or filter_state or filter_area:
                    base_match = _registered_base_q(filter_country, filter_state, filter_area)
                    if catalogue_filter:
                        catalogue_params = params.copy() if hasattr(params, "copy") else dict(params)
                        for key in ("country", "state", "area", "institution_id", "artisan_services__location"):
                            catalogue_params.pop(key, None)
                        catalogue_rows = _service_filter_queryset(
                            catalogue_params, None, available_anywhere=available_anywhere,
                            geography={"country": "", "state": "", "area": ""},
                        )
                        base_has_catalogue_service = Exists(
                            catalogue_rows.filter(artisan_id=OuterRef("pk"))
                        )
                        queryset = queryset.filter(
                            covers_filter | (base_match & base_has_catalogue_service)
                        )
                    else:
                        queryset = queryset.filter(base_match | covers_filter)
                else:
                    # Institution filters have no corresponding profile field and
                    # therefore must match a service's saved institution location.
                    queryset = queryset.filter(covers_filter)
            else:
                queryset = queryset.filter(covers_filter)

        if search:
            search_rows = service_rows.filter(_service_search_q(search)).filter(artisan_id=OuterRef("pk"))
            queryset = queryset.annotate(_discovery_service_search_match=Exists(search_rows)).filter(
                _profile_search_q(search) | Q(_discovery_service_search_match=True)
            )

        minimum_rating = _rating_param(params, "average_rating__gte")
        maximum_rating = _rating_param(params, "average_rating__lte")
        exact_rating = _rating_param(params, "average_rating")
        if minimum_rating is not None:
            queryset = queryset.filter(average_rating__gte=minimum_rating)
        if maximum_rating is not None:
            queryset = queryset.filter(average_rating__lte=maximum_rating)
        if exact_rating is not None:
            queryset = queryset.filter(average_rating=exact_rating)

        display_rows = service_rows.select_related("service__category", "location")
        if search:
            # Put service names/locations that match the search phrase first on the card,
            # while retaining other services when the phrase matched the artisan's name.
            from django.db.models import Case, IntegerField, Value, When
            display_rows = display_rows.annotate(
                _search_rank=Case(
                    When(_service_search_q(search), then=Value(0)),
                    default=Value(1),
                    output_field=IntegerField(),
                )
            ).order_by("_search_rank", "service__name", "pk")

        return queryset.prefetch_related(
            Prefetch("artisan_services", queryset=display_rows, to_attr="prefetched_artisan_services")
        ).order_by(*self.ordering)


@extend_schema_view(
    get=extend_schema(
        tags=["Artisan Discovery"],
        operation_id="artisan_discovery_detail",
        description=(
            "Returns a full public artisan profile. Optional professional social and portfolio "
            "links are exposed here only, never on discovery-list responses. "
            "The response includes the same lifetime completed-services count "
            "used by discovery cards and the authenticated artisan profile."
        ),
        responses={
            200: ArtisanDiscoveryDetailSerializer,
            404: OpenApiResponse(description="Artisan not found or not eligible for discovery."),
        },
    ),
)
class ArtisanDiscoveryDetailView(generics.RetrieveAPIView):
    serializer_class = ArtisanDiscoveryDetailSerializer
    permission_classes = [AllowAny]

    def get_queryset(self):
        active_services = (
            ArtisanService.objects
            .filter(service__is_active=True)
            .select_related("service__category", "location")
            .order_by("service__name", "pk")
        )
        return _public_queryset().prefetch_related(
            Prefetch("artisan_services", queryset=active_services, to_attr="prefetched_artisan_services")
        )


@extend_schema_view(
    get=extend_schema(
        tags=["Artisan Administration"],
        operation_id="artisan_professional_links_review",
        description="Restricted professional-link evidence view for authorized support staff and managers.",
        responses={200: ArtisanProfessionalLinksReviewSerializer},
    ),
)
class ArtisanProfessionalLinksReviewView(generics.RetrieveAPIView):
    serializer_class = ArtisanProfessionalLinksReviewSerializer
    permission_classes = [SupportRolePermission]
    queryset = ArtisanProfile.objects.select_related("user").all()