from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from .models import SupportCase, SupportCaseEvent, SupportCaseReadReceipt

User = get_user_model()


class ManagerComplaintConsoleTests(TestCase):
    def setUp(self):
        self.customer = User.objects.create_user(
            email="complaint-customer@example.com",
            first_name="Amina",
            last_name="Customer",
            password="StrongPassword123!",
            is_active=True,
        )
        self.manager = User.objects.create_superuser(
            email="complaint-manager@example.com",
            first_name="Operations",
            last_name="Manager",
            password="StrongPassword123!",
        )
        self.case = SupportCase.objects.create(
            opened_by=self.customer,
            case_type=SupportCase.CaseType.TECHNICAL,
            priority=SupportCase.Priority.HIGH,
            subject="Booking page does not load",
            description="The booking page remains blank after selecting a service.",
        )
        SupportCaseEvent.objects.create(
            case=self.case,
            action="CASE_CREATED",
            performed_by=self.customer,
            note=self.case.description,
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.manager)

    def test_manager_case_inbox_uses_existing_case_and_masks_submitter_contact_details(self):
        response = self.client.get("/api/v1/manager/complaints/")
        self.assertEqual(response.status_code, 200, response.data)
        row = response.data["results"][0]
        self.assertEqual(row["id"], self.case.pk)
        self.assertEqual(row["reference"], self.case.reference)
        self.assertTrue(row["is_unread"])
        self.assertEqual(row["submitter_label"], "A.C.")
        self.assertNotIn("email", row)
        self.assertNotIn("phone_number", row)

    def test_manager_case_inbox_exposes_previous_and_next_offsets(self):
        SupportCase.objects.create(
            opened_by=self.customer,
            case_type=SupportCase.CaseType.ACCOUNT,
            priority=SupportCase.Priority.MEDIUM,
            subject="Profile details need correction",
            description="The profile location needs updating.",
        )
        first_page = self.client.get("/api/v1/manager/complaints/?limit=1&offset=0")
        self.assertEqual(first_page.status_code, 200, first_page.data)
        self.assertEqual(first_page.data["count"], 2)
        self.assertEqual(len(first_page.data["results"]), 1)
        self.assertIsNone(first_page.data["previous_offset"])
        self.assertEqual(first_page.data["next_offset"], 1)

        second_page = self.client.get("/api/v1/manager/complaints/?limit=1&offset=1")
        self.assertEqual(second_page.status_code, 200, second_page.data)
        self.assertEqual(len(second_page.data["results"]), 1)
        self.assertEqual(second_page.data["previous_offset"], 0)
        self.assertIsNone(second_page.data["next_offset"])

    def test_manager_can_mark_case_read_for_their_own_account(self):
        response = self.client.post(f"/api/v1/manager/complaints/{self.case.pk}/read/", {}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        receipt = SupportCaseReadReceipt.objects.get(case=self.case, user=self.manager)
        self.assertIsNotNone(receipt.read_at)
        listing = self.client.get("/api/v1/manager/complaints/")
        self.assertFalse(listing.data["results"][0]["is_unread"])

    def test_manager_private_note_reuses_support_case_event_history(self):
        response = self.client.post(
            f"/api/v1/manager/complaints/{self.case.pk}/actions/",
            {"action": "note", "note": "Check the JavaScript error report before replying."},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        event = SupportCaseEvent.objects.filter(case=self.case, action="CASE_NOTE_ADDED").latest("created_at")
        self.assertEqual(event.note, "Check the JavaScript error report before replying.")
        self.assertEqual(event.performed_by_id, self.manager.pk)

    def test_customer_cannot_access_manager_case_inbox(self):
        customer_client = APIClient()
        customer_client.force_authenticate(user=self.customer)
        response = customer_client.get("/api/v1/manager/complaints/")
        self.assertIn(response.status_code, (403, 404))
