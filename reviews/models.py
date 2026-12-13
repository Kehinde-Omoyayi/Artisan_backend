from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models

class Review(models.Model):
    booking = models.OneToOneField("booking.Booking", on_delete=models.CASCADE, related_name="review")
    customer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="reviews_given")
    artisan = models.ForeignKey("home.ArtisanProfile", on_delete=models.CASCADE, related_name="reviews_received")
    rating = models.PositiveSmallIntegerField(validators=[MinValueValidator(1), MaxValueValidator(5)])
    comment = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.artisan} • {self.rating}/5 • Booking {self.booking_id}"


class PlatformFeedback(models.Model):
    """One thing the user thinks we could do better.

    Deliberately separate from Review: that one is about the artisan's work,
    this one is about the platform and is internal. Asking both in one box would
    poison the ratings with complaints about us.
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="platform_feedback",
    )
    note = models.TextField()
    page = models.CharField(max_length=80, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name_plural = "platform feedback"

    def __str__(self):
        return f"Feedback from {self.user_id}"


class ReviewManagement(models.Model):
    """Private manager workflow for an immutable customer review.

    Customer-authored rating and comment stay on ``Review``. This companion
    record holds only staff workflow information and is never exposed by the
    customer review serializers or artisan-facing API.
    """

    class Status(models.TextChoices):
        NEW = "NEW", "New"
        REVIEWED = "REVIEWED", "Reviewed"
        FOLLOW_UP = "FOLLOW_UP", "Needs follow-up"
        IMPROVEMENT_REQUIRED = "IMPROVEMENT_REQUIRED", "Improvement required"
        RESOLVED = "RESOLVED", "Resolved"

    review = models.OneToOneField(
        Review,
        on_delete=models.CASCADE,
        related_name="management",
    )
    status = models.CharField(
        max_length=24,
        choices=Status.choices,
        default=Status.NEW,
        db_index=True,
    )
    internal_notes = models.TextField(blank=True, default="")
    improvement_suggestion = models.TextField(blank=True, default="")
    assigned_to = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="artisan_review_work_items",
    )
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="artisan_reviews_reviewed",
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    follow_up_at = models.DateTimeField(null=True, blank=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="artisan_review_work_items_updated",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["status", "-updated_at"]
        indexes = [
            models.Index(fields=["status", "-updated_at"], name="review_mgr_status_time_idx"),
            models.Index(fields=["assigned_to", "status"], name="review_mgr_assignee_idx"),
            models.Index(fields=["follow_up_at"], name="review_mgr_followup_idx"),
        ]

    def __str__(self):
        return f"Review workflow {self.review_id}: {self.status}"
