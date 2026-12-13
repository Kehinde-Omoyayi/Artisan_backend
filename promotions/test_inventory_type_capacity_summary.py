from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase

from promotions.models import PromotionCampaign
from promotions.promotion_management_views import PromotionInventoryTypeConfigView


class PromotionInventoryTypeCapacitySummaryTests(SimpleTestCase):
    @patch("promotions.promotion_management_views._canonical_target_rows")
    @patch("promotions.promotion_management_views.PromotionInventoryTypeConfig.objects.get_or_create")
    @patch("promotions.promotion_management_views.PromotionCampaign.objects.filter")
    def test_reserved_capacity_includes_paid_queued_campaigns(
        self, campaign_filter, get_or_create, canonical_rows
    ):
        config = SimpleNamespace(
            pk="config-id",
            capacity_per_target=5,
            is_active=True,
            updated_at=None,
        )
        get_or_create.return_value = (config, False)
        canonical_rows.side_effect = lambda _kind: iter((1, 2, 3))
        campaign_filter.return_value.count.return_value = 2

        response = PromotionInventoryTypeConfigView().get(
            SimpleNamespace(query_params={})
        )

        self.assertEqual(len(response.data), 3)
        for item, call in zip(response.data, campaign_filter.call_args_list):
            statuses = call.kwargs["status__in"]
            self.assertIn(PromotionCampaign.Status.QUEUED, statuses)
            self.assertIn(PromotionCampaign.Status.SCHEDULED, statuses)
            self.assertIn(PromotionCampaign.Status.ACTIVE, statuses)
            self.assertEqual(item["eligible_targets"], 3)
            self.assertEqual(item["theoretical_capacity"], 15)
            self.assertEqual(item["reserved_capacity"], 2)
            self.assertEqual(item["remaining_capacity"], 13)
