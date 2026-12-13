from django.test import TestCase
from django.urls import reverse
from rest_framework.test import APIClient

from home.models import (
    ArtisanProfile,
    ArtisanService,
    CustomUser,
    Institution,
    Locations,
    Service,
    ServiceCategory,
)
from services.models import ArtisanVerification


class ArtisanDiscoveryFilterContractTests(TestCase):
    """Exercise the public discovery query contract through its real API view."""

    def setUp(self):
        self.client = APIClient()
        self.electrical = ServiceCategory.objects.create(name="Electrical")
        self.plumbing = ServiceCategory.objects.create(name="Plumbing")
        self.pipe_repair = Service.objects.create(
            category=self.plumbing,
            name="Pipe Repair",
            description="Repair leaking water pipes.",
        )
        self.socket_repair = Service.objects.create(
            category=self.electrical,
            name="Socket Repair",
            description="Repair electrical sockets.",
        )

        self.ikeja = Locations.objects.create(
            country="Nigeria", state="Lagos", area="Ikeja"
        )
        self.lekki = Locations.objects.create(
            country="Nigeria", state="Lagos", area="Lekki"
        )
        self.abeokuta = Locations.objects.create(
            country="Nigeria", state="Ogun", area="Abeokuta"
        )

    def make_artisan(self, email, *, country="Nigeria", state="Ogun", area="Abeokuta", business_name=""):
        user = CustomUser.objects.create_user(
            email=email,
            first_name="Test",
            last_name="Artisan",
            password="StrongPassword123!",
            is_active=True,
        )
        artisan = ArtisanProfile.objects.create(
            user=user,
            business_name=business_name or email.split("@")[0],
            profile_status="ACTIVE",
            country=country,
            state=state,
            area=area,
        )
        ArtisanVerification.objects.create(
            artisan=artisan,
            verification_status="VERIFIED",
            verification_method="NIN",
        )
        return artisan

    def results(self, **params):
        response = self.client.get(reverse("artisan-discovery-list"), params)
        self.assertEqual(response.status_code, 200, response.data)
        return {str(row["id"]) for row in response.data["results"]}

    def test_category_and_service_filters_are_applied_server_side(self):
        plumbing_artisan = self.make_artisan("plumber@example.test")
        electrical_artisan = self.make_artisan("electrician@example.test")
        ArtisanService.objects.create(
            artisan=plumbing_artisan,
            service=self.pipe_repair,
            location=self.abeokuta,
        )
        ArtisanService.objects.create(
            artisan=electrical_artisan,
            service=self.socket_repair,
            location=self.abeokuta,
        )

        category_rows = self.results(category_name="Plumbing")
        service_rows = self.results(service_name="Pipe Repair")

        self.assertIn(str(plumbing_artisan.pk), category_rows)
        self.assertNotIn(str(electrical_artisan.pk), category_rows)
        self.assertIn(str(plumbing_artisan.pk), service_rows)
        self.assertNotIn(str(electrical_artisan.pk), service_rows)

    def test_location_filters_match_registered_base_and_service_coverage(self):
        base_match = self.make_artisan(
            "lagos-base@example.test", state="Lagos", area="Ikeja"
        )
        coverage_match = self.make_artisan("ogun-base@example.test")
        no_match = self.make_artisan("abuja-base@example.test", state="Abuja", area="Wuse")
        ArtisanService.objects.create(
            artisan=base_match, service=self.pipe_repair, location=self.abeokuta
        )
        ArtisanService.objects.create(
            artisan=coverage_match, service=self.pipe_repair, location=self.lekki
        )
        ArtisanService.objects.create(
            artisan=no_match, service=self.pipe_repair, location=self.abeokuta
        )

        rows = self.results(country="Nigeria", state="Lagos")
        area_rows = self.results(country="Nigeria", state="Lagos", area="Lekki")

        self.assertIn(str(base_match.pk), rows)
        self.assertIn(str(coverage_match.pk), rows)
        self.assertNotIn(str(no_match.pk), rows)
        self.assertIn(str(coverage_match.pk), area_rows)
        self.assertNotIn(str(base_match.pk), area_rows)

    def test_combined_category_and_location_does_not_return_other_categories(self):
        base_plumber = self.make_artisan(
            "lagos-plumber@example.test", state="Lagos", area="Ikeja"
        )
        base_electrician = self.make_artisan(
            "lagos-electrician@example.test", state="Lagos", area="Ikeja"
        )
        service_coverage_plumber = self.make_artisan("ogun-plumber@example.test")

        # The first artisan's registered base matches Lagos while their service
        # is listed in Ogun. They should still match category + location.
        ArtisanService.objects.create(
            artisan=base_plumber, service=self.pipe_repair, location=self.abeokuta
        )
        # Same registered base, but no Plumbing service: this must not leak into
        # category + location results merely because the profile matches Lagos.
        ArtisanService.objects.create(
            artisan=base_electrician, service=self.socket_repair, location=self.ikeja
        )
        # The registered base is Ogun, but the Plumbing service explicitly serves Lagos.
        ArtisanService.objects.create(
            artisan=service_coverage_plumber, service=self.pipe_repair, location=self.lekki
        )

        rows = self.results(category_name="Plumbing", state="Lagos")

        self.assertIn(str(base_plumber.pk), rows)
        self.assertIn(str(service_coverage_plumber.pk), rows)
        self.assertNotIn(str(base_electrician.pk), rows)

    def test_search_matches_service_and_service_area(self):
        artisan = self.make_artisan("search-plumber@example.test")
        ArtisanService.objects.create(
            artisan=artisan, service=self.pipe_repair, location=self.abeokuta
        )

        rows = self.results(q="Pipe Abeokuta")

        self.assertIn(str(artisan.pk), rows)

    def test_institution_filter_accepts_stable_non_uuid_source_id(self):
        artisan = self.make_artisan("institution-plumber@example.test")
        Institution.objects.create(
            name="Example Technical Institute",
            source_id="catalogue:nigeria:example-technical-institute",
            location=self.ikeja,
            is_active=True,
        )
        ArtisanService.objects.create(
            artisan=artisan, service=self.pipe_repair, location=self.ikeja
        )

        rows = self.results(
            institution_id="catalogue:nigeria:example-technical-institute"
        )

        self.assertIn(str(artisan.pk), rows)


    def test_institution_filter_is_exact_when_combined_with_category(self):
        institution = Institution.objects.create(
            name="Example Technical Institute",
            source_id="catalogue:nigeria:exact-institution",
            location=self.ikeja,
            is_active=True,
        )
        registered_base_only = self.make_artisan(
            "registered-base-only@example.test", state="Lagos", area="Ikeja"
        )
        actual_institution_service = self.make_artisan("institution-service@example.test")
        wrong_category = self.make_artisan("institution-wrong-category@example.test")

        ArtisanService.objects.create(
            artisan=registered_base_only,
            service=self.pipe_repair,
            location=self.abeokuta,
        )
        ArtisanService.objects.create(
            artisan=actual_institution_service,
            service=self.pipe_repair,
            location=self.ikeja,
        )
        ArtisanService.objects.create(
            artisan=wrong_category,
            service=self.socket_repair,
            location=self.ikeja,
        )

        rows = self.results(
            category_name="Plumbing",
            institution_id=institution.source_id,
        )

        self.assertIn(str(actual_institution_service.pk), rows)
        self.assertNotIn(str(registered_base_only.pk), rows)
        self.assertNotIn(str(wrong_category.pk), rows)

    def test_unknown_institution_identifier_returns_validation_error(self):
        response = self.client.get(
            reverse("artisan-discovery-list"),
            {"institution_id": "not-a-known-catalogue-record"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("institution_id", response.data)

    def test_country_state_and_area_filters_work_individually_and_with_search(self):
        lagos = self.make_artisan("filter-lagos@example.test", state="Lagos", area="Ikeja", business_name="Lagos Electrician")
        ogun = self.make_artisan("filter-ogun@example.test", state="Ogun", area="Abeokuta", business_name="Ogun Plumber")
        ArtisanService.objects.create(artisan=lagos, service=self.socket_repair, location=self.ikeja)
        ArtisanService.objects.create(artisan=ogun, service=self.pipe_repair, location=self.abeokuta)

        self.assertEqual(self.results(country="Nigeria"), {str(lagos.pk), str(ogun.pk)})
        self.assertEqual(self.results(state="Lagos"), {str(lagos.pk)})
        self.assertEqual(self.results(area="Abeokuta"), {str(ogun.pk)})
        self.assertEqual(self.results(q="Electrician", country="Nigeria"), {str(lagos.pk)})
        self.assertEqual(self.results(q="Plumber", country="Nigeria", state="Ogun"), {str(ogun.pk)})
        self.assertEqual(self.results(q="Electrician", country="Nigeria", state="Ogun", area="Abeokuta"), set())

    def test_search_works_with_each_individual_geography_filter(self):
        lagos = self.make_artisan(
            "search-geography-lagos@example.test",
            state="Lagos", area="Ikeja", business_name="Ikeja Electrician",
        )
        ogun = self.make_artisan(
            "search-geography-ogun@example.test",
            state="Ogun", area="Abeokuta", business_name="Abeokuta Plumber",
        )
        ArtisanService.objects.create(artisan=lagos, service=self.socket_repair, location=self.ikeja)
        ArtisanService.objects.create(artisan=ogun, service=self.pipe_repair, location=self.abeokuta)

        self.assertEqual(self.results(q="Electrician", country="Nigeria"), {str(lagos.pk)})
        self.assertEqual(self.results(q="Plumber", state="Ogun"), {str(ogun.pk)})
        self.assertEqual(self.results(q="Plumber", area="Abeokuta"), {str(ogun.pk)})
        self.assertEqual(
            self.results(q="Abeokuta Plumber", country="Nigeria", state="Ogun", area="Abeokuta"),
            {str(ogun.pk)},
        )

    def test_state_and_area_can_be_used_without_country(self):
        artisan = self.make_artisan(
            "state-area-without-country@example.test", state="Ogun", area="Abeokuta"
        )
        ArtisanService.objects.create(artisan=artisan, service=self.pipe_repair, location=self.abeokuta)
        self.assertEqual(self.results(state="Ogun", area="Abeokuta"), {str(artisan.pk)})

    def test_nigeria_federal_capital_territory_uses_the_canonical_label(self):
        artisan = self.make_artisan(
            "fct-filter@example.test", state="Abuja Federal Capital Territory", area="Abuja"
        )
        self.assertEqual(
            self.results(country="Nigeria", state="Abuja Federal Capital Territory"),
            {str(artisan.pk)},
        )

    def test_incompatible_country_state_area_combination_returns_validation_error(self):
        artisan = self.make_artisan("filter-invalid-combination@example.test", state="Ogun", area="Abeokuta")
        ArtisanService.objects.create(artisan=artisan, service=self.pipe_repair, location=self.abeokuta)
        response = self.client.get(reverse("artisan-discovery-list"), {
            "country": "Nigeria", "state": "Lagos", "area": "Abeokuta",
        })
        self.assertEqual(response.status_code, 400)
        self.assertIn("area", response.data)

    def test_empty_location_values_do_not_restrict_the_directory(self):
        first = self.make_artisan("empty-filter-one@example.test", state="Lagos", area="Ikeja")
        second = self.make_artisan("empty-filter-two@example.test", state="Ogun", area="Abeokuta")
        ArtisanService.objects.create(artisan=first, service=self.socket_repair, location=self.ikeja)
        ArtisanService.objects.create(artisan=second, service=self.pipe_repair, location=self.abeokuta)

        self.assertEqual(
            self.results(country="", state="  ", area=""),
            {str(first.pk), str(second.pk)},
        )

    def test_country_matching_is_exact_not_a_partial_substring(self):
        nigeria = self.make_artisan("exact-nigeria@example.test", country="Nigeria", state="Ogun", area="Abeokuta")
        ArtisanService.objects.create(artisan=nigeria, service=self.pipe_repair, location=self.abeokuta)

        # Niger is a different canonical country from Nigeria. The old icontains
        # lookup incorrectly allowed a Nigeria match for this shorter value.
        self.assertEqual(self.results(country="Niger"), set())

    def test_unknown_country_and_state_return_validation_errors(self):
        unknown_country = self.client.get(reverse("artisan-discovery-list"), {"country": "Atlantis"})
        self.assertEqual(unknown_country.status_code, 400)
        self.assertIn("country", unknown_country.data)

        wrong_state = self.client.get(reverse("artisan-discovery-list"), {
            "country": "Nigeria", "state": "Texas",
        })
        self.assertEqual(wrong_state.status_code, 400)
        self.assertIn("state", wrong_state.data)

    def test_location_filter_with_search_and_ordering_is_paginated_after_filtering(self):
        low = self.make_artisan("ordered-low@example.test", state="Ogun", area="Abeokuta", business_name="Electrician Low")
        middle = self.make_artisan("ordered-middle@example.test", state="Ogun", area="Abeokuta", business_name="Electrician Middle")
        high = self.make_artisan("ordered-high@example.test", state="Ogun", area="Abeokuta", business_name="Electrician High")
        low.average_rating = 3.1
        middle.average_rating = 4.0
        high.average_rating = 4.8
        low.save(update_fields=["average_rating"])
        middle.save(update_fields=["average_rating"])
        high.save(update_fields=["average_rating"])
        for artisan in (low, middle, high):
            ArtisanService.objects.create(artisan=artisan, service=self.socket_repair, location=self.abeokuta)

        response = self.client.get(reverse("artisan-discovery-list"), {
            "q": "Electrician", "country": "Nigeria", "state": "Ogun", "area": "Abeokuta",
            "ordering": "average_rating", "limit": 1, "offset": 1,
        })
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["count"], 3)
        self.assertEqual([str(row["id"]) for row in response.data["results"]], [str(middle.pk)])

    def test_service_coverage_joins_do_not_duplicate_artisans(self):
        artisan = self.make_artisan("duplicate-coverage@example.test", state="Lagos", area="Ikeja")
        ArtisanService.objects.create(artisan=artisan, service=self.pipe_repair, location=self.ikeja)
        ArtisanService.objects.create(artisan=artisan, service=self.pipe_repair, location=self.lekki)

        response = self.client.get(reverse("artisan-discovery-list"), {"country": "Nigeria"})
        self.assertEqual(response.status_code, 200, response.data)
        returned_ids = [str(row["id"]) for row in response.data["results"]]
        self.assertEqual(returned_ids.count(str(artisan.pk)), 1)
