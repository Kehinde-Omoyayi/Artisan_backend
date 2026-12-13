"""Read-only catalogue endpoints.

Public data, no authentication, no database: the geography and the institution
register are published JSON that the browser app fetches little by little.
"""

from django.http import JsonResponse
from django.views.decorators.http import require_GET
from rest_framework.permissions import AllowAny
from rest_framework.views import APIView

from . import sources


@require_GET
def geography(request):
    """The whole world list. Large (~2 MB): for the server, not the browser."""
    response = JsonResponse(sources.world_geography())
    response["Cache-Control"] = "public, max-age=86400"
    return response


@require_GET
def geography_index(request):
    """Publish the complete canonical country/state index with a data version."""
    payload = sources.geography_index()
    version = sources.geography_version()
    files = {
        country: (
            f"/api/v1/catalogue/geography/countries/{str(path).rsplit('/', 1)[-1].removesuffix('.json')}/"
            + (f"?v={version}" if version else "")
        )
        for country, path in (payload.get("files") or {}).items()
    }
    response = JsonResponse({"countries": payload.get("countries") or {}, "files": files})
    response["Cache-Control"] = "public, max-age=86400"
    return response


@require_GET
def geography_country(request, slug):
    """One country's areas, keyed by state."""
    payload = sources.country_areas(slug)
    if not payload:
        return JsonResponse({"detail": "Not found."}, status=404)
    response = JsonResponse(payload)
    response["Cache-Control"] = "public, max-age=86400"
    return response


@require_GET
def areas_search(request):
    """Search the canonical geography catalogue without depending on personal saved locations."""
    query = " ".join(str(request.GET.get("q") or "").split())[:80].casefold()
    country_filter = " ".join(str(request.GET.get("country") or "").split())[:100].casefold()
    state_filter = " ".join(str(request.GET.get("state") or "").split())[:100].casefold()
    limit_raw = str(request.GET.get("limit") or "100")
    try:
        limit = max(1, min(int(limit_raw), 200))
    except ValueError:
        limit = 100
    rows = []
    total = 0
    for country, states in sources.world_geography().items():
        if country_filter and country.casefold() != country_filter:
            continue
        for state, areas in states.items():
            if state_filter and state.casefold() != state_filter:
                continue
            for area in areas:
                if query and query not in area.casefold():
                    continue
                total += 1
                if len(rows) < limit:
                    rows.append({"area": area, "state": state, "country": country})
    response = JsonResponse({"count": total, "results": rows})
    response["Cache-Control"] = "public, max-age=300"
    return response


class InstitutionList(APIView):
    """The paged institution search the pickers use.

    Query: q, country, state, area, id, offset. Fifty rows per page, with
    `count` so the picker can offer "Show more (N left)".
    """

    permission_classes = [AllowAny]
    authentication_classes: list = []

    def get(self, request):
        response = JsonResponse(sources.catalogue_page(request.query_params))
        response["Cache-Control"] = "public, max-age=600"
        return response
