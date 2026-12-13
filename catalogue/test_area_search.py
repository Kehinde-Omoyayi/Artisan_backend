from django.test import TestCase
from django.urls import reverse

from .sources import world_geography


class CanonicalAreaSearchTests(TestCase):
    def test_area_search_works_without_personal_location_or_parent_filters(self):
        geography = world_geography()
        country, states = next((country, states) for country, states in geography.items() if states)
        state, areas = next((state, areas) for state, areas in states.items() if areas)
        area = areas[0]

        response = self.client.get(reverse("catalogue-areas-search"), {"q": area})

        self.assertEqual(response.status_code, 200)
        self.assertTrue(any(
            row["area"] == area and row["state"] == state and row["country"] == country
            for row in response.json()["results"]
        ))

    def test_area_search_respects_country_and_state_hierarchy(self):
        geography = world_geography()
        country, states = next((country, states) for country, states in geography.items() if states)
        state, areas = next((state, areas) for state, areas in states.items() if areas)
        area = areas[0]

        response = self.client.get(reverse("catalogue-areas-search"), {
            "q": area, "country": country, "state": state,
        })

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["results"])
        self.assertTrue(all(row["country"] == country and row["state"] == state for row in response.json()["results"]))

    def test_nigeria_index_includes_the_canonical_federal_capital_territory_label(self):
        response = self.client.get(reverse("catalogue-geography-index"))
        self.assertEqual(response.status_code, 200)
        nigeria_states = response.json()["countries"]["Nigeria"]
        self.assertIn("Abuja Federal Capital Territory", nigeria_states)
