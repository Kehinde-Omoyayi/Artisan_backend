from datetime import timedelta

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIRequestFactory

from home.models import ArtisanProfile, CustomUser, CustomerProfile, Locations, Service, ServiceCategory
from services.models import ServiceRequest
from booking.models import Booking
from .models import Review
from .serializers import ReviewSerializer


class ReviewRulesTests(TestCase):
    def setUp(self):
        self.user = CustomUser.objects.create_user(
            email="customer@example.com",
            first_name="Customer",
            last_name="User",
            password="StrongPassword123!",
            is_active=True,
        )
        artisan_user = CustomUser.objects.create_user(
            email="artisan@example.com",
            first_name="Artisan",
            last_name="User",
            password="StrongPassword123!",
            is_active=True,
        )
        self.user.phone_number = "+2348012345678"
        self.user.save(update_fields=["phone_number"])
        self.customer = CustomerProfile.objects.create(user=self.user, country="Nigeria", state="Ogun", area="Alabata")
        self.artisan = ArtisanProfile.objects.create(user=artisan_user, profile_status="ACTIVE")
        category = ServiceCategory.objects.create(name="Cleaning")
        Service.objects.create(category=category, name="Home Cleaning")
        location = Locations.objects.create(country="Nigeria", state="Ogun", area="Alabata")
        request = ServiceRequest.objects.create(
            requester=self.user,
            category=category,
            location=location,
            preferred_date=(timezone.now() + timedelta(days=1)).date(),
            description="Clean the home.",
        )
        self.booking = Booking.objects.create(
            request=request,
            artisan=self.artisan,
            customer=self.customer,
            scheduled_time_start=timezone.now() + timedelta(days=1),
            scheduled_time_end=timezone.now() + timedelta(days=1, hours=2),
            price_agreed="15000.00",
            status=Booking.Status.COMPLETED,
        )
        request_factory = APIRequestFactory()
        self.request = request_factory.post("/api/v1/reviews/", {})
        self.request.user = self.user

    def test_review_accepts_completed_booking_status_enum(self):
        serializer = ReviewSerializer(
            data={"booking": self.booking.pk, "rating": 5, "comment": "Good work."},
            context={"request": self.request},
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)

    def test_duplicate_review_is_rejected(self):
        Review.objects.create(
            booking=self.booking,
            customer=self.user,
            artisan=self.artisan,
            rating=5,
            comment="Good work.",
        )
        serializer = ReviewSerializer(
            data={"booking": self.booking.pk, "rating": 4, "comment": "Another review."},
            context={"request": self.request},
        )
        self.assertFalse(serializer.is_valid())
        self.assertIn("booking", serializer.errors)


class PlatformFeedbackTests(TestCase):
    """The improvement note is ours, and it is never mixed with the rating."""

    def setUp(self):
        self.user = CustomUser.objects.create_user(
            email="feedback@example.com", first_name="Kehinde", last_name="Omoyayi",
            password="StrongPassword123!", is_active=True,
        )

    def test_a_signed_in_user_can_send_one_note(self):
        from rest_framework.test import APIClient
        from .models import PlatformFeedback

        client = APIClient()
        client.force_authenticate(user=self.user)
        response = client.post(
            "/api/v1/reviews/platform-feedback/",
            {"note": "The offer screen scrolls past the accept button.", "page": "review"},
            format="json",
        )

        self.assertEqual(response.status_code, 201)
        saved = PlatformFeedback.objects.get(user=self.user)
        self.assertIn("accept button", saved.note)
        self.assertEqual(saved.page, "review")

    def test_an_empty_note_is_refused(self):
        from rest_framework.test import APIClient

        client = APIClient()
        client.force_authenticate(user=self.user)
        response = client.post(
            "/api/v1/reviews/platform-feedback/", {"note": "   "}, format="json"
        )

        self.assertEqual(response.status_code, 400)

    def test_an_anonymous_note_is_refused(self):
        from rest_framework.test import APIClient

        response = APIClient().post(
            "/api/v1/reviews/platform-feedback/", {"note": "hello"}, format="json"
        )

        self.assertIn(response.status_code, (401, 403))

    def test_authorized_support_can_retrieve_the_exact_saved_note(self):
        from rest_framework.test import APIClient
        from .models import PlatformFeedback
        note = "The checkout confirmation should show the booking reference."
        PlatformFeedback.objects.create(user=self.user, note=note, page="payment")
        operator = CustomUser.objects.create_superuser(
            email="support@example.com", first_name="Support", last_name="Lead",
            password="StrongPassword123!",
        )
        client = APIClient()
        client.force_authenticate(user=operator)
        response = client.get("/api/v1/support/platform-feedback/")
        self.assertEqual(response.status_code, 200, response.data)
        rows = response.data.get("results", response.data) if isinstance(response.data, dict) else response.data
        self.assertEqual(rows[0]["note"], note)
        self.assertEqual(rows[0]["customer_email"], self.user.email)


class MandatoryReviewLifecycleTests(ReviewRulesTests):
    def test_pending_review_blocks_new_service_request_but_review_submission_finalizes(self):
        from rest_framework.test import APIClient
        from services.models import ServiceRequest
        from payments.models import EscrowPayment, EscrowRelease
        from payments.services import mark_payment_release_pending
        from django.utils import timezone
        from datetime import timedelta
        self.booking.artisan_completed_at = timezone.now()
        self.booking.customer_completed_at = timezone.now()
        self.booking.save(update_fields=["artisan_completed_at", "customer_completed_at", "updated_at"])
        payment = EscrowPayment.objects.create(
            booking=self.booking, customer=self.user, artisan=self.artisan,
            reference="REVIEW-GATE-PAYMENT", service_amount_kobo=11200,
            customer_fee_kobo=15000, total_amount_kobo=26200,
            commission_rate="0.1000", platform_commission_kobo=1120,
            artisan_payout_kobo=10080, status=EscrowPayment.Status.HELD,
            verified_at=timezone.now(), held_at=timezone.now(),
            provider_transaction_id="review-gate-tx", provider_status="successful",
        )
        with self.assertRaisesRegex(ValueError, "mandatory artisan review"):
            mark_payment_release_pending(payment.pk)
        payment.refresh_from_db()
        self.assertEqual(payment.status, EscrowPayment.Status.HELD)
        client = APIClient()
        client.force_authenticate(user=self.user)
        blocked = client.post("/api/v1/services/requests/", {}, format="json")
        self.assertEqual(blocked.status_code, 403)
        self.assertIn("Submit your required artisan review", str(blocked.data))
        submitted = client.post(
            "/api/v1/reviews/",
            {"booking": str(self.booking.pk), "rating": 5, "comment": "Work was completed well."},
            format="json", HTTP_IDEMPOTENCY_KEY="review-lifecycle-test-1",
        )
        self.assertEqual(submitted.status_code, 201, submitted.data)
        self.booking.refresh_from_db()
        self.assertIsNotNone(self.booking.payout_eligible_at)
        self.assertIsNotNone(self.booking.finalized_at)
        self.booking.request.refresh_from_db()
        self.assertEqual(self.booking.request.status, ServiceRequest.Status.CLOSED)
        payment.refresh_from_db()
        self.assertEqual(payment.status, EscrowPayment.Status.RELEASE_PENDING)
        self.assertTrue(EscrowRelease.objects.filter(payment=payment).exists())

    def test_customer_completion_keeps_escrow_held_until_review(self):
        from rest_framework.test import APIClient
        from payments.models import EscrowPayment, EscrowRelease

        now = timezone.now()
        self.booking.status = Booking.Status.COMPLETION_REQUESTED
        self.booking.artisan_completed_at = now
        self.booking.customer_completed_at = None
        self.booking.payout_eligible_at = None
        self.booking.save(update_fields=[
            "status", "artisan_completed_at", "customer_completed_at",
            "payout_eligible_at", "updated_at",
        ])
        payment = EscrowPayment.objects.create(
            booking=self.booking,
            customer=self.user,
            artisan=self.artisan,
            reference="REVIEW-COMPLETION-HELD",
            service_amount_kobo=11200,
            customer_fee_kobo=15000,
            total_amount_kobo=26200,
            commission_rate="0.1000",
            platform_commission_kobo=1120,
            artisan_payout_kobo=10080,
            status=EscrowPayment.Status.HELD,
            verified_at=now,
            held_at=now,
            provider_transaction_id="review-completion-confirm-tx",
            provider_status="successful",
        )
        client = APIClient()
        client.force_authenticate(user=self.user)
        response = client.post(
            f"/api/v1/booking/{self.booking.pk}/confirm-completion/",
            {}, format="json",
            HTTP_IDEMPOTENCY_KEY="review-completion-held-test",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(response.data["payout_initiated"])
        self.booking.refresh_from_db()
        payment.refresh_from_db()
        self.assertEqual(self.booking.status, Booking.Status.COMPLETED)
        self.assertIsNone(self.booking.payout_eligible_at)
        self.assertEqual(payment.status, EscrowPayment.Status.HELD)
        self.assertFalse(EscrowRelease.objects.filter(payment=payment).exists())
        self.booking.request.refresh_from_db()
        self.assertEqual(self.booking.request.status, ServiceRequest.Status.COMPLETED)

    def test_completed_service_chat_is_locked_before_and_after_review_finalization(self):
        from conversations.models import Conversation
        from conversations.services import send_message
        from rest_framework.exceptions import PermissionDenied
        conversation = Conversation.objects.create(
            customer=self.user, artisan=self.artisan, service_request=self.booking.request,
        )
        with self.assertRaises(PermissionDenied):
            send_message(conversation=conversation, user=self.user, body="One more thing")
        review = Review.objects.create(
            booking=self.booking, customer=self.user, artisan=self.artisan,
            rating=5, comment="Completed.",
        )
        self.booking.request.status = "CLOSED"
        self.booking.request.save(update_fields=["status", "updated_at"])
        conversation.refresh_from_db()
        with self.assertRaises(PermissionDenied):
            send_message(conversation=conversation, user=self.artisan.user, body="Thanks")
        from conversations.services import hydrate_conversation

        hydrate_conversation(conversation, user=self.user, unread_count=True)
        self.assertEqual(conversation._booking.pk, self.booking.pk)
        self.assertEqual(conversation._available_actions, [])

    def test_non_support_user_cannot_read_platform_feedback(self):
        from rest_framework.test import APIClient
        client = APIClient()
        client.force_authenticate(user=self.user)
        response = client.get("/api/v1/support/platform-feedback/")
        self.assertIn(response.status_code, (401, 403))

    def test_active_support_agent_can_read_platform_feedback(self):
        from django.contrib.auth.models import Group
        from rest_framework.test import APIClient
        from .models import PlatformFeedback
        PlatformFeedback.objects.create(user=self.user, note="Feedback visible to Support.", page="home")
        agent = CustomUser.objects.create_user(
            email="agent@example.com", first_name="Support", last_name="Agent",
            password="StrongPassword123!", is_staff=True, is_active=True,
        )
        role, _ = Group.objects.get_or_create(name="CUSTOMER_SUPPORT_AGENT")
        agent.groups.add(role)
        client = APIClient()
        client.force_authenticate(user=agent)
        response = client.get("/api/v1/support/platform-feedback/")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIn("Feedback visible to Support.", [row["note"] for row in response.data])


class ManagerReviewWorkflowTests(ReviewRulesTests):
    def setUp(self):
        super().setUp()
        from rest_framework.test import APIClient
        self.review = Review.objects.create(
            booking=self.booking, customer=self.user, artisan=self.artisan,
            rating=4, comment="The work was good, communication could improve.",
        )
        self.manager = CustomUser.objects.create_superuser(
            email="manager@example.com", first_name="Manager", last_name="Account",
            password="StrongPassword123!",
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.manager)

    def test_manager_inbox_returns_real_reviews_without_customer_contact_details(self):
        response = self.client.get("/api/v1/manager/reviews/")
        self.assertEqual(response.status_code, 200, response.data)
        row = response.data["results"][0]
        self.assertEqual(row["id"], self.review.pk)
        self.assertEqual(row["comment"], self.review.comment)
        self.assertNotIn("customer_email", row)
        self.assertNotIn("phone_number", row)
        self.assertEqual(row["customer_label"], "C.U.")
        self.assertTrue(row["is_unreviewed"])

    def test_manager_private_notes_do_not_modify_customer_review(self):
        from reviews.models import ReviewManagement
        response = self.client.patch(
            f"/api/v1/manager/reviews/{self.review.pk}/",
            {
                "status": "IMPROVEMENT_REQUIRED",
                "internal_notes": "Discuss response-time expectations with the artisan.",
                "improvement_suggestion": "Provide clearer arrival-time updates.",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.review.refresh_from_db()
        self.assertEqual(self.review.comment, "The work was good, communication could improve.")
        self.assertEqual(self.review.rating, 4)
        workflow = ReviewManagement.objects.get(review=self.review)
        self.assertEqual(workflow.internal_notes, "Discuss response-time expectations with the artisan.")
        self.assertEqual(workflow.status, ReviewManagement.Status.IMPROVEMENT_REQUIRED)

    def test_customer_cannot_open_manager_review_inbox(self):
        from rest_framework.test import APIClient
        customer_client = APIClient()
        customer_client.force_authenticate(user=self.user)
        response = customer_client.get("/api/v1/manager/reviews/")
        self.assertIn(response.status_code, (403, 404))
