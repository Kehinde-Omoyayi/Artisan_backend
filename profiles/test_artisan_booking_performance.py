from datetime import timedelta

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from rest_framework.test import APIClient
from django.utils import timezone

from booking.models import Booking
from home.models import ArtisanProfile, CustomUser, CustomerProfile, Locations, ServiceCategory
from profiles.discovery import _public_queryset
from profiles.serializers import ArtisanDiscoveryDetailSerializer, ArtisanDiscoverySerializer, ArtisanProfileSerializer
from services.models import ArtisanVerification, ServiceRequest


class ArtisanBookingPerformanceTests(TestCase):
    def setUp(self):
        self.artisan_user = CustomUser.objects.create_user(
            email="performance-artisan@example.com",
            first_name="Performance",
            last_name="Artisan",
            password="StrongPassword123!",
            is_active=True,
        )
        self.artisan = ArtisanProfile.objects.create(
            user=self.artisan_user,
            profile_status="ACTIVE",
        )
        self.customer_user = CustomUser.objects.create_user(
            email="performance-customer@example.com",
            first_name="Performance",
            last_name="Customer",
            password="StrongPassword123!",
            is_active=True,
        )
        self.customer = CustomerProfile.objects.create(user=self.customer_user)
        self.category = ServiceCategory.objects.create(name="Repairs")
        self.location = Locations.objects.create(
            country="Nigeria", state="Ogun", area="Abeokuta"
        )
        ArtisanVerification.objects.create(
            artisan=self.artisan,
            verification_status="VERIFIED",
            verification_method="NIN",
        )

    def make_booking(self, status):
        start = timezone.now() + timedelta(days=1)
        request = ServiceRequest.objects.create(
            requester=self.customer_user,
            category=self.category,
            location=self.location,
            preferred_date=start.date(),
            description=f"Booking performance test request for {status}.",
        )
        return Booking.objects.create(
            request=request,
            artisan=self.artisan,
            customer=self.customer,
            scheduled_time_start=start,
            scheduled_time_end=start + timedelta(hours=2),
            price_agreed="15000.00",
            status=status,
        )

    def test_no_completed_or_cancelled_bookings_returns_zero_rates(self):
        self.make_booking(Booking.Status.REQUESTED)
        self.make_booking(Booking.Status.ACCEPTED)
        self.make_booking(Booking.Status.IN_PROGRESS)
        self.make_booking(Booking.Status.COMPLETION_REQUESTED)
        self.make_booking(Booking.Status.REJECTED)
        # The legacy stored fields must never override live booking outcomes.
        self.artisan.completion_rate = 95.0
        self.artisan.cancellation_rate = 2.0
        self.artisan.save(update_fields=["completion_rate", "cancellation_rate"])

        data = ArtisanProfileSerializer(self.artisan).data

        self.assertEqual(data["completion_rate"], 0.0)
        self.assertEqual(data["cancellation_rate"], 0.0)
        self.assertEqual(data["completed_services_count"], 0)

    def test_rates_use_all_booking_records_as_the_denominator(self):
        self.make_booking(Booking.Status.COMPLETED)
        self.make_booking(Booking.Status.CANCELLED)
        self.make_booking(Booking.Status.REJECTED)
        self.make_booking(Booking.Status.DISPUTED)
        self.make_booking(Booking.Status.ACCEPTED)

        data = ArtisanProfileSerializer(self.artisan).data

        self.assertEqual(data["completion_rate"], 20.0)
        self.assertEqual(data["cancellation_rate"], 20.0)
        self.assertEqual(data["completed_services_count"], 1)

    def test_public_discovery_detail_uses_the_same_live_rates(self):
        self.make_booking(Booking.Status.COMPLETED)
        self.make_booking(Booking.Status.COMPLETED)
        self.make_booking(Booking.Status.CANCELLED)

        artisan = _public_queryset().get(pk=self.artisan.pk)
        data = ArtisanDiscoveryDetailSerializer(artisan).data

        self.assertEqual(data["completion_rate"], 66.7)
        self.assertEqual(data["cancellation_rate"], 33.3)


    def test_completed_services_count_uses_unique_lifetime_completed_booking_rows(self):
        completed = self.make_booking(Booking.Status.IN_PROGRESS)
        historical = timezone.now() - timedelta(days=500)
        Booking.objects.filter(pk=completed.pk).update(
            status=Booking.Status.COMPLETED,
            finalized_at=historical,
            created_at=historical,
        )
        # Re-processing completion updates this same booking row, not a second
        # completion event; the lifetime count remains one.
        completed.refresh_from_db()
        completed.status = Booking.Status.COMPLETED
        completed.save(update_fields=["status", "updated_at"])

        self.make_booking(Booking.Status.REQUESTED)
        self.make_booking(Booking.Status.ACCEPTED)
        self.make_booking(Booking.Status.IN_PROGRESS)
        self.make_booking(Booking.Status.COMPLETION_REQUESTED)
        self.make_booking(Booking.Status.CANCELLED)
        self.make_booking(Booking.Status.REJECTED)
        self.make_booking(Booking.Status.DISPUTED)

        data = ArtisanProfileSerializer(self.artisan).data
        self.assertEqual(data["completed_services_count"], 1)

    def test_discovery_list_and_public_profile_share_the_same_count(self):
        self.make_booking(Booking.Status.COMPLETED)
        self.make_booking(Booking.Status.COMPLETED)
        self.make_booking(Booking.Status.IN_PROGRESS)

        artisan = _public_queryset().get(pk=self.artisan.pk)
        list_data = ArtisanDiscoverySerializer(artisan).data
        detail_data = ArtisanDiscoveryDetailSerializer(artisan).data

        self.assertEqual(list_data["completed_services_count"], 2)
        self.assertEqual(detail_data["completed_services_count"], 2)

    def test_completion_status_transition_updates_count_without_a_counter_increment(self):
        booking = self.make_booking(Booking.Status.IN_PROGRESS)
        self.assertEqual(ArtisanProfileSerializer(self.artisan).data["completed_services_count"], 0)

        booking.status = Booking.Status.COMPLETED
        booking.save(update_fields=["status", "updated_at"])
        self.assertEqual(ArtisanProfileSerializer(self.artisan).data["completed_services_count"], 1)

        # A retried save of the same booking row must not count it twice.
        booking.save(update_fields=["status", "updated_at"])
        self.assertEqual(ArtisanProfileSerializer(self.artisan).data["completed_services_count"], 1)

    def test_discovery_serializer_uses_the_booking_count_annotation_without_n_plus_one_queries(self):
        self.make_booking(Booking.Status.COMPLETED)
        artisan = _public_queryset().get(pk=self.artisan.pk)

        with CaptureQueriesContext(connection) as captured:
            data = ArtisanDiscoverySerializer(artisan).data

        self.assertEqual(data["completed_services_count"], 1)
        booking_table = Booking._meta.db_table
        self.assertFalse(
            any(booking_table in query["sql"] for query in captured),
            "The discovery serializer should use its queryset annotation, not issue a per-artisan booking count.",
        )

    def test_discovery_and_authenticated_profile_apis_return_the_same_count(self):
        self.make_booking(Booking.Status.COMPLETED)
        self.make_booking(Booking.Status.COMPLETED)
        self.make_booking(Booking.Status.IN_PROGRESS)

        public_client = APIClient()
        discovery_response = public_client.get(reverse("artisan-discovery-list"))
        self.assertEqual(discovery_response.status_code, 200, discovery_response.data)
        result = next(
            row for row in discovery_response.data["results"]
            if str(row["id"]) == str(self.artisan.pk)
        )
        self.assertEqual(result["completed_services_count"], 2)

        detail_response = public_client.get(
            reverse("artisan-discovery-detail", kwargs={"pk": self.artisan.pk})
        )
        self.assertEqual(detail_response.status_code, 200, detail_response.data)
        self.assertEqual(detail_response.data["completed_services_count"], 2)

        authenticated_client = APIClient()
        authenticated_client.force_authenticate(user=self.artisan_user)
        profile_response = authenticated_client.get(reverse("artisan-profile"))
        self.assertEqual(profile_response.status_code, 200, profile_response.data)
        self.assertEqual(profile_response.data["completed_services_count"], 2)

    def test_completed_booking_is_attributed_only_to_its_assigned_artisan(self):
        other_user = CustomUser.objects.create_user(
            email="other-performance-artisan@example.com",
            first_name="Other",
            last_name="Artisan",
            password="StrongPassword123!",
            is_active=True,
        )
        other_artisan = ArtisanProfile.objects.create(
            user=other_user,
            profile_status="ACTIVE",
        )
        self.make_booking(Booking.Status.COMPLETED)
        self.make_booking(Booking.Status.COMPLETED)

        from profiles.performance import (
            artisan_booking_performance,
            completed_services_count_by_artisan,
        )

        self.assertEqual(artisan_booking_performance(self.artisan)["completed_count"], 2)
        self.assertEqual(artisan_booking_performance(other_artisan)["completed_count"], 0)
        self.assertEqual(
            completed_services_count_by_artisan([self.artisan.pk, other_artisan.pk]),
            {self.artisan.pk: 2},
        )
