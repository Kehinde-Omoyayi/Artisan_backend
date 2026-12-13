from django.test import TestCase

from home.models import ArtisanProfile, CustomerProfile, CustomUser
from services.models import ArtisanVerification
from manager.services.campaigns import SEGMENTS, _base_queryset


class SupportMarketingAudienceTests(TestCase):
    def make_user(self, email):
        return CustomUser.objects.create_user(
            email=email,
            first_name="Campaign",
            last_name="Recipient",
            password="StrongTestPassword123!",
            is_active=True,
        )

    def make_artisan(self, user, *, status="ACTIVE", verification="VERIFIED"):
        artisan = ArtisanProfile.objects.create(
            user=user,
            business_name="Eligible Artisan",
            profile_status=status,
        )
        ArtisanVerification.objects.create(
            artisan=artisan,
            verification_status=verification,
            verification_method="NIN" if verification == "VERIFIED" else "",
        )
        return artisan

    def test_everyone_is_a_distinct_union_of_eligible_artisans_and_customers(self):
        shared = self.make_user("shared@example.test")
        CustomerProfile.objects.create(user=shared)
        self.make_artisan(shared)
        customer = self.make_user("customer@example.test")
        CustomerProfile.objects.create(user=customer)
        artisan_user = self.make_user("artisan@example.test")
        self.make_artisan(artisan_user)
        inactive_artisan_user = self.make_user("inactive@example.test")
        self.make_artisan(inactive_artisan_user, status="INACTIVE")

        self.assertIn("everyone", SEGMENTS)
        recipients = list(_base_queryset("everyone", {}).values_list("id", flat=True))
        self.assertEqual(len(recipients), len(set(recipients)))
        self.assertEqual(set(recipients), {shared.pk, customer.pk, artisan_user.pk})

    def test_all_artisans_excludes_inactive_and_unverified_profiles(self):
        eligible_user = self.make_user("eligible@example.test")
        self.make_artisan(eligible_user)
        unverified_user = self.make_user("unverified@example.test")
        self.make_artisan(unverified_user, verification="UNVERIFIED")
        inactive_user = self.make_user("inactive-artisan@example.test")
        self.make_artisan(inactive_user, status="INACTIVE")

        recipients = set(_base_queryset("all_artisans", {}).values_list("id", flat=True))
        self.assertEqual(recipients, {eligible_user.pk})
