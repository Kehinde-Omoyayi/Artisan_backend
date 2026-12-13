"""Publishing an offering with the location the frontend dropdowns sent.

The page owns the country/state/area choices; this path used to hand the dict
straight to a ForeignKey and answer 500, so no artisan could ever publish a
service.
"""

from decimal import Decimal

from django.test import TestCase
from rest_framework.test import APIClient

from home.models import (
    ArtisanProfile,
    ArtisanService,
    CustomUser,
    Locations,
    Service,
    ServiceCategory,
)
from services.models import ArtisanVerification

URL = "/api/v1/services/get_artisan_services/"
ASOKORO = {
    "country": "Nigeria",
    "state": "Abuja Federal Capital Territory",
    "area": "Asokoro",
}


class ArtisanServiceLocationTests(TestCase):
    def setUp(self):
        self.user = CustomUser.objects.create_user(
            email="artisan@example.com",
            first_name="Test",
            last_name="Artisan",
            password="Passw0rd!",
            is_active=True,
        )
        self.artisan = ArtisanProfile.objects.create(
            user=self.user,
            business_name="Test Artisan",
            profile_status="ACTIVE",
            country="Nigeria",
            state="Abuja Federal Capital Territory",
            area="Asokoro",
        )
        ArtisanVerification.objects.create(
            artisan=self.artisan,
            verification_status="VERIFIED",
            verification_method="NIN",
        )
        self.category = ServiceCategory.objects.create(name="Electrical")
        self.service = Service.objects.create(
            category=self.category,
            name="Socket repair",
            description="Replace or repair a wall socket.",
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)

    def publish(self, location=ASOKORO, service=None, available_anywhere=None):
        body = {
            "service_name": (service or self.service).name,
            "starting_price": "5000.00",
            "location": location,
        }
        if available_anywhere is not None:
            body["available_anywhere"] = available_anywhere
        return self.client.post(URL, body, format="json")

    def test_the_place_the_page_sent_is_saved(self):
        response = self.publish()

        self.assertEqual(response.status_code, 201, response.data)
        offering = ArtisanService.objects.get(
            artisan=self.artisan, service=self.service, location__isnull=False
        )
        self.assertEqual(offering.location.area, "Asokoro")
        self.assertEqual(response.data["location"]["country"], "Nigeria")
        self.assertEqual(response.data["location"]["state"], ASOKORO["state"])

    def test_the_same_place_is_one_record_and_a_readable_error(self):
        self.assertEqual(self.publish().status_code, 201)

        again = self.publish()

        self.assertEqual(again.status_code, 400)
        self.assertIn("already offer this service", str(again.data))
        self.assertEqual(Locations.objects.filter(area="Asokoro").count(), 1)

    def test_anywhere_and_a_named_place_coexist(self):
        self.assertEqual(self.publish(location=None).status_code, 201)

        named = self.publish()

        self.assertEqual(named.status_code, 201, named.data)
        self.assertEqual(ArtisanService.objects.filter(artisan=self.artisan).count(), 2)

    def test_an_incomplete_place_is_refused_in_words(self):
        response = self.publish(location={"country": "Nigeria", "area": "Asokoro"})

        self.assertEqual(response.status_code, 400)
        self.assertIn("Country, state and area", str(response.data))
        self.assertFalse(ArtisanService.objects.filter(artisan=self.artisan).exists())

    def test_the_everywhere_promise_rides_on_one_located_row(self):
        response = self.publish(available_anywhere=True)

        self.assertEqual(response.status_code, 201, response.data)
        rows = ArtisanService.objects.filter(
            artisan=self.artisan, service=self.service
        )
        self.assertEqual(rows.count(), 1)
        offering = rows.get()
        self.assertIsNotNone(offering.location)
        self.assertTrue(offering.available_anywhere)
        self.assertTrue(response.data["available_anywhere"])

    def test_a_null_location_row_never_carries_the_flag(self):
        # NULL location already is the anywhere contract; the flag is forced
        # off so the check constraint always holds.
        response = self.publish(location=None, available_anywhere=True)

        self.assertEqual(response.status_code, 201, response.data)
        offering = ArtisanService.objects.get(
            artisan=self.artisan, service=self.service
        )
        self.assertIsNone(offering.location)
        self.assertFalse(offering.available_anywhere)


class EverywhereFlagMatchingTests(TestCase):
    """A flagged offering serves every place, exactly like a NULL row does."""

    def setUp(self):
        self.user = CustomUser.objects.create_user(
            email="flag-artisan@example.com",
            first_name="Flag",
            last_name="Artisan",
            password="Passw0rd!",
            is_active=True,
        )
        self.artisan = ArtisanProfile.objects.create(
            user=self.user,
            business_name="Flag Artisan",
            profile_status="ACTIVE",
            country="Nigeria",
            state="Abuja Federal Capital Territory",
            area="Asokoro",
        )
        ArtisanVerification.objects.create(
            artisan=self.artisan,
            verification_status="VERIFIED",
            verification_method="NIN",
        )
        self.category = ServiceCategory.objects.create(name="Plumbing")
        self.service = Service.objects.create(
            category=self.category,
            name="Pipe repair",
            description="Fix a leaking pipe.",
        )
        self.asokoro = Locations.objects.create(**ASOKORO)
        self.lagos = Locations.objects.create(
            country="Nigeria", state="Lagos", area="Ikeja"
        )
        self.customer = CustomUser.objects.create_user(
            email="flag-customer@example.com",
            first_name="Flag",
            last_name="Customer",
            password="Passw0rd!",
            is_active=True,
        )

    def _request(self, location):
        from services.models import ServiceRequest

        return ServiceRequest.objects.create(
            requester=self.customer,
            service=self.service,
            category=self.category,
            location=location,
            description="Please fix it.",
        )

    def _publish(self, location, *, anywhere_flag):
        return ArtisanService.objects.create(
            artisan=self.artisan,
            service=self.service,
            location=location,
            available_anywhere=anywhere_flag,
        )

    def test_a_flagged_offering_matches_a_request_in_another_place(self):
        self._publish(self.asokoro, anywhere_flag=True)
        request = self._request(self.lagos)

        from services.request_matching import matched_requests_for

        self.assertIn(request, list(matched_requests_for(self.artisan)))

    def test_a_plain_offering_does_not_match_another_place(self):
        self._publish(self.asokoro, anywhere_flag=False)
        request = self._request(self.lagos)

        from services.request_matching import matched_requests_for

        self.assertNotIn(request, list(matched_requests_for(self.artisan)))

    def test_a_null_offering_still_matches_every_place(self):
        ArtisanService.objects.create(
            artisan=self.artisan,
            service=self.service,
            location=None,
        )
        request = self._request(self.lagos)

        from services.request_matching import matched_requests_for

        self.assertIn(request, list(matched_requests_for(self.artisan)))


class ArtisanMarketplaceRequestDiscoveryTests(TestCase):
    """Marketplace-wide request browsing stays privacy-safe and server-filtered."""

    def setUp(self):
        from rest_framework.test import APIClient

        self.client = APIClient()
        self.artisan_user = CustomUser.objects.create_user(
            email="marketplace-artisan@example.test",
            first_name="Market",
            last_name="Artisan",
            password="Passw0rd!",
            is_active=True,
        )
        self.artisan = ArtisanProfile.objects.create(
            user=self.artisan_user,
            business_name="Marketplace Artisan",
            profile_status="ACTIVE",
            country="Nigeria",
            state="Abuja Federal Capital Territory",
            area="Asokoro",
        )
        ArtisanVerification.objects.create(
            artisan=self.artisan,
            verification_status="VERIFIED",
            verification_method="NIN",
        )
        self.customer = CustomUser.objects.create_user(
            email="private-customer@example.test",
            first_name="Private",
            last_name="Customer",
            password="Passw0rd!",
            is_active=True,
        )
        self.other_customer = CustomUser.objects.create_user(
            email="another-private-customer@example.test",
            first_name="Another",
            last_name="Customer",
            password="Passw0rd!",
            is_active=True,
        )
        self.category = ServiceCategory.objects.create(name="Plumbing")
        self.service = Service.objects.create(
            category=self.category,
            name="Pipe repair",
            description="Repair leaking water pipes.",
            is_active=True,
        )
        self.lagos = Locations.objects.create(
            country="Nigeria", state="Lagos", area="Ikeja"
        )
        self.ogun = Locations.objects.create(
            country="Nigeria", state="Ogun", area="Abeokuta"
        )
        self.client.force_authenticate(self.artisan_user)

    def make_request(
        self,
        *,
        requester=None,
        location=None,
        description="Please repair a leaking pipe in the kitchen.",
        budget="45000.00",
        urgency="NORMAL",
        status_value="OPEN",
        service=None,
        category=None,
    ):
        from services.models import ServiceRequest

        return ServiceRequest.objects.create(
            requester=requester or self.customer,
            service=self.service if service is None else service,
            category=self.category if category is None else category,
            location=location or self.lagos,
            description=description,
            budget=budget,
            urgency=urgency,
            status=status_value,
        )

    @staticmethod
    def results_from(response):
        return response.data.get("results", response.data) if isinstance(response.data, dict) else response.data

    def test_discovery_is_marketplace_wide_open_and_does_not_expose_customer_contacts(self):
        from services.models import ArtisanRequestDismissal

        outside_saved_location = self.make_request(location=self.lagos)
        dismissed = self.make_request(
            requester=self.other_customer,
            location=self.ogun,
            description="Repair a pipe in Abeokuta.",
        )
        ArtisanRequestDismissal.objects.create(request=dismissed, artisan=self.artisan)
        closed = self.make_request(
            requester=self.other_customer,
            status_value="CLOSED",
            description="This request is closed.",
        )
        own = self.make_request(
            requester=self.artisan_user,
            description="An artisan must not see their own customer request.",
        )

        response = self.client.get("/api/v1/services/artisan/requests/discovery/")

        self.assertEqual(response.status_code, 200, response.data)
        rows = self.results_from(response)
        ids = {row["id"] for row in rows}
        self.assertIn(outside_saved_location.pk, ids)
        self.assertNotIn(dismissed.pk, ids)
        self.assertNotIn(closed.pk, ids)
        self.assertNotIn(own.pk, ids)
        row = next(item for item in rows if item["id"] == outside_saved_location.pk)
        self.assertFalse(row["can_respond"])
        serialized = str(response.data)
        self.assertNotIn("private-customer@example.test", serialized)
        self.assertNotIn("another-private-customer@example.test", serialized)

    def test_discovery_combines_geography_budget_urgency_and_search_server_side(self):
        match = self.make_request(
            location=self.lagos,
            description="Urgent kitchen pipe installation and repair.",
            budget="45000.00",
            urgency="HIGH",
        )
        self.make_request(
            location=self.lagos,
            description="Routine electrical socket replacement.",
            budget="45000.00",
            urgency="HIGH",
        )
        self.make_request(
            requester=self.other_customer,
            location=self.ogun,
            description="Urgent pipe repair in Abeokuta.",
            budget="45000.00",
            urgency="HIGH",
        )

        response = self.client.get(
            "/api/v1/services/artisan/requests/discovery/",
            {
                "location_country": "Nigeria",
                "location_state": "Lagos",
                "min_budget": "30000",
                "max_budget": "60000",
                "urgency": "HIGH",
                "q": "kitchen pipe installation",
                "ordering": "newest",
            },
        )

        self.assertEqual(response.status_code, 200, response.data)
        rows = self.results_from(response)
        self.assertEqual([item["id"] for item in rows], [match.pk])

    def test_free_text_contact_details_are_redacted_from_marketplace_results(self):
        from services.serializers import ArtisanMatchedServiceRequestSerializer

        request = self.make_request(
            description=(
                "Call 08012345678 or email customer@example.test about this pipe repair."
            ),
        )
        request.additional_details = "Alternate contact: +234 803 123 4567"
        request.preferred_time_note = "Message me at private.person@example.test"
        request.save(update_fields=["additional_details", "preferred_time_note"])

        payload = ArtisanMatchedServiceRequestSerializer(request).data

        self.assertIn("[phone hidden]", payload["description"])
        self.assertIn("[email hidden]", payload["description"])
        self.assertNotIn("08012345678", payload["description"])
        self.assertNotIn("customer@example.test", payload["description"])
        self.assertIn("[phone hidden]", payload["additional_details"])
        self.assertIn("[email hidden]", payload["preferred_time_note"])

    def test_closed_request_is_not_retrievable_through_marketplace_detail(self):
        closed = self.make_request(status_value="CLOSED")
        response = self.client.get(
            f"/api/v1/services/artisan/requests/{closed.pk}/"
        )
        self.assertEqual(response.status_code, 404)
