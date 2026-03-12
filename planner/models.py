from datetime import time as datetime_time

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Q
from django.utils import timezone

import uuid


class StudyPreference(models.Model):
    UNIVERSITY = "university"
    MIDDLE_SCHOOL = "middle_school"
    EDUCATION_LEVEL_CHOICES = [
        (UNIVERSITY, "University"),
        (MIDDLE_SCHOOL, "Middle / Primary School"),
    ]

    MORNING = "morning"
    AFTERNOON = "afternoon"
    NIGHT = "night"
    STUDY_TIME_CHOICES = [
        (MORNING, "Morning"),
        (AFTERNOON, "Afternoon"),
        (NIGHT, "Night"),
    ]

    AI_PROVIDER_AUTO = "auto"
    AI_PROVIDER_OPENAI = "openai"
    AI_PROVIDER_ANTHROPIC = "anthropic"
    AI_PROVIDER_GEMINI = "gemini"
    AI_PROVIDER_CHOICES = [
        (AI_PROVIDER_AUTO, "Auto (recommended)"),
        (AI_PROVIDER_OPENAI, "OpenAI"),
        (AI_PROVIDER_ANTHROPIC, "Anthropic"),
        (AI_PROVIDER_GEMINI, "Google Gemini"),
    ]

    PERIOD_30 = 30
    PERIOD_60 = 60
    PERIOD_90 = 90
    PERIOD_120 = 120
    PERIOD_DURATION_CHOICES = [
        (PERIOD_30, "0.5 hour"),
        (PERIOD_60, "1 hour"),
        (PERIOD_90, "1.5 hours"),
        (PERIOD_120, "2 hours"),
    ]

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="study_preference",
    )
    education_level = models.CharField(
        max_length=20,
        choices=EDUCATION_LEVEL_CHOICES,
        default=UNIVERSITY,
    )
    hours_available_per_day = models.PositiveSmallIntegerField(
        default=3,
        validators=[MinValueValidator(1), MaxValueValidator(12)],
    )
    study_days_per_week = models.PositiveSmallIntegerField(
        default=5,
        validators=[MinValueValidator(1), MaxValueValidator(7)],
    )
    preferred_study_time = models.CharField(
        max_length=20,
        choices=STUDY_TIME_CHOICES,
        default=AFTERNOON,
    )
    preferred_start_time = models.TimeField(default=datetime_time(13, 0))
    period_duration_minutes = models.PositiveSmallIntegerField(
        default=PERIOD_60,
        choices=PERIOD_DURATION_CHOICES,
        validators=[MinValueValidator(PERIOD_30), MaxValueValidator(PERIOD_120)],
    )
    ai_assist_enabled = models.BooleanField(default=False)
    ai_provider = models.CharField(
        max_length=20,
        choices=AI_PROVIDER_CHOICES,
        default=AI_PROVIDER_AUTO,
    )
    transition_gap_minutes = models.PositiveSmallIntegerField(
        default=5,
        validators=[MinValueValidator(0), MaxValueValidator(10)],
    )
    enable_spaced_revision = models.BooleanField(default=True)
    reminder_lead_days = models.PositiveSmallIntegerField(
        default=2,
        validators=[MinValueValidator(0), MaxValueValidator(14)],
    )
    focus_log_retention_days = models.PositiveSmallIntegerField(
        default=90,
        validators=[MinValueValidator(1), MaxValueValidator(365)],
    )
    notification_retention_days = models.PositiveSmallIntegerField(
        default=60,
        validators=[MinValueValidator(1), MaxValueValidator(365)],
    )
    adaptive_autotune_enabled = models.BooleanField(default=True)
    adaptive_autotune_strength = models.PositiveSmallIntegerField(
        default=2,
        validators=[MinValueValidator(1), MaxValueValidator(3)],
    )

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(hours_available_per_day__gte=1) & Q(hours_available_per_day__lte=12),
                name="preference_hours_between_1_12",
            ),
            models.CheckConstraint(
                condition=Q(study_days_per_week__gte=1) & Q(study_days_per_week__lte=7),
                name="preference_days_between_1_7",
            ),
        ]

    def __str__(self):
        return f"{self.user.username} preferences"


class StudyDayPeriod(models.Model):
    MONDAY = 0
    TUESDAY = 1
    WEDNESDAY = 2
    THURSDAY = 3
    FRIDAY = 4
    SATURDAY = 5
    SUNDAY = 6
    WEEKDAY_CHOICES = [
        (MONDAY, "Monday"),
        (TUESDAY, "Tuesday"),
        (WEDNESDAY, "Wednesday"),
        (THURSDAY, "Thursday"),
        (FRIDAY, "Friday"),
        (SATURDAY, "Saturday"),
        (SUNDAY, "Sunday"),
    ]

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="study_day_periods",
    )
    weekday = models.PositiveSmallIntegerField(choices=WEEKDAY_CHOICES)
    is_enabled = models.BooleanField(default=False)
    start_time = models.TimeField(default=datetime_time(13, 0))
    end_time = models.TimeField(default=datetime_time(16, 0))
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["weekday"]
        constraints = [
            models.UniqueConstraint(fields=["user", "weekday"], name="unique_study_day_period_per_user"),
            models.CheckConstraint(
                condition=Q(start_time__lt=models.F("end_time")),
                name="studydayperiod_start_before_end",
            ),
        ]
        indexes = [models.Index(fields=["user", "weekday"])]

    def __str__(self):
        return f"{self.user.username}: {self.get_weekday_display()} {self.start_time}-{self.end_time}"


class Subject(models.Model):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="subjects",
    )
    name = models.CharField(max_length=120)
    difficulty = models.PositiveSmallIntegerField(
        default=3,
        validators=[MinValueValidator(1), MaxValueValidator(5)],
    )
    assignment_deadline = models.DateField(blank=True, null=True)
    exam_date = models.DateField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["assignment_deadline", "exam_date", "name"]
        constraints = [
            models.CheckConstraint(
                condition=Q(difficulty__gte=1) & Q(difficulty__lte=5),
                name="subject_difficulty_between_1_5",
            ),
            models.UniqueConstraint(fields=["user", "name"], name="unique_subject_per_user"),
        ]

    def __str__(self):
        return f"{self.name} ({self.user.username})"


class SubjectTopic(models.Model):
    subject = models.ForeignKey(
        Subject,
        on_delete=models.CASCADE,
        related_name="topics",
    )
    title = models.CharField(max_length=140)
    target_hours = models.DecimalField(max_digits=5, decimal_places=2, default=2)
    completed_hours = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    confidence_level = models.PositiveSmallIntegerField(
        default=3,
        validators=[MinValueValidator(1), MaxValueValidator(5)],
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["subject__name", "title", "id"]
        constraints = [
            models.CheckConstraint(condition=Q(target_hours__gt=0), name="topic_target_hours_positive"),
            models.CheckConstraint(
                condition=Q(completed_hours__gte=0),
                name="topic_completed_hours_non_negative",
            ),
            models.CheckConstraint(
                condition=Q(confidence_level__gte=1) & Q(confidence_level__lte=5),
                name="topic_confidence_between_1_5",
            ),
            models.UniqueConstraint(fields=["subject", "title"], name="unique_topic_per_subject"),
        ]
        indexes = [models.Index(fields=["subject"])]

    def __str__(self):
        return f"{self.subject.name}: {self.title}"


class BusyPeriod(models.Model):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="busy_periods",
    )
    title = models.CharField(max_length=100, default="Busy")
    notes = models.CharField(max_length=250, blank=True)
    date = models.DateField()
    start_time = models.TimeField()
    end_time = models.TimeField()
    reminder_minutes_before = models.PositiveSmallIntegerField(
        default=60,
        validators=[MinValueValidator(0), MaxValueValidator(1440)],
    )
    reminder_sent_at = models.DateTimeField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["date", "start_time", "id"]
        indexes = [models.Index(fields=["user", "date"])]
        constraints = [
            models.CheckConstraint(
                condition=Q(start_time__lt=models.F("end_time")),
                name="busyperiod_start_before_end",
            )
        ]

    def __str__(self):
        return f"{self.user.username}: {self.title} ({self.date} {self.start_time}-{self.end_time})"


class ExtraStudyPeriod(models.Model):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="extra_study_periods",
    )
    date = models.DateField()
    start_time = models.TimeField()
    end_time = models.TimeField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["date", "start_time", "id"]
        indexes = [models.Index(fields=["user", "date"])]
        constraints = [
            models.CheckConstraint(
                condition=Q(start_time__lt=models.F("end_time")),
                name="extrastudyperiod_start_before_end",
            )
        ]

    def __str__(self):
        return f"{self.user.username}: Extra ({self.date} {self.start_time}-{self.end_time})"


class StudyPlan(models.Model):
    ASSIGNMENT = "assignment"
    EXAM_PREP = "exam_prep"
    REVISION = "revision"
    PRACTICE = "practice"
    GENERAL = "general"
    BREAK = "break"
    TASK_TYPE_CHOICES = [
        (ASSIGNMENT, "Assignment"),
        (EXAM_PREP, "Exam Prep"),
        (REVISION, "Revision"),
        (PRACTICE, "Practice"),
        (GENERAL, "General"),
        (BREAK, "Break"),
    ]

    GENERATED = "generated"
    MANUAL = "manual"
    CARRYOVER = "carryover"
    SOURCE_CHOICES = [
        (GENERATED, "Generated"),
        (MANUAL, "Manual"),
        (CARRYOVER, "Carryover"),
    ]

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="study_plans",
    )
    subject = models.ForeignKey(
        Subject,
        on_delete=models.SET_NULL,
        related_name="study_plans",
        blank=True,
        null=True,
    )
    title = models.CharField(max_length=150)
    task_type = models.CharField(max_length=20, choices=TASK_TYPE_CHOICES, default=GENERAL)
    date = models.DateField()
    duration = models.DecimalField(max_digits=4, decimal_places=2, default=1)
    actual_duration = models.DecimalField(max_digits=4, decimal_places=2, blank=True, null=True)
    display_order = models.PositiveIntegerField(default=0)
    start_slot = models.PositiveSmallIntegerField(blank=True, null=True)
    priority_score = models.FloatField(default=0)
    manual_priority = models.PositiveSmallIntegerField(
        blank=True,
        null=True,
        validators=[MinValueValidator(1), MaxValueValidator(5)],
    )
    is_break = models.BooleanField(default=False)
    completed = models.BooleanField(default=False)
    completed_at = models.DateTimeField(blank=True, null=True)
    source = models.CharField(max_length=20, choices=SOURCE_CHOICES, default=GENERATED)
    notes = models.CharField(max_length=250, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["date", "display_order", "id"]
        indexes = [
            models.Index(fields=["user", "date"]),
            models.Index(fields=["user", "date", "display_order"]),
            models.Index(fields=["user", "completed"]),
        ]
        constraints = [
            models.CheckConstraint(condition=Q(duration__gt=0), name="studyplan_duration_positive"),
            models.CheckConstraint(
                condition=Q(actual_duration__isnull=True) | Q(actual_duration__gt=0),
                name="studyplan_actual_duration_positive",
            ),
            models.CheckConstraint(
                condition=Q(manual_priority__isnull=True)
                | (Q(manual_priority__gte=1) & Q(manual_priority__lte=5)),
                name="studyplan_manual_priority_between_1_5",
            ),
        ]

    def __str__(self):
        return f"{self.user.username}: {self.title} on {self.date}"


class Notification(models.Model):
    INFO = "info"
    WARNING = "warning"
    ALERT = "alert"
    LEVEL_CHOICES = [
        (INFO, "Info"),
        (WARNING, "Warning"),
        (ALERT, "Alert"),
    ]

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="notifications",
    )
    title = models.CharField(max_length=140)
    message = models.CharField(max_length=300)
    level = models.CharField(max_length=20, choices=LEVEL_CHOICES, default=INFO)
    date = models.DateField(default=timezone.localdate)
    is_read = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["is_read", "-created_at"]
        indexes = [models.Index(fields=["user", "is_read"])]

    def __str__(self):
        return f"{self.user.username}: {self.title}"


class ShareLink(models.Model):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="share_links",
    )
    token = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    label = models.CharField(max_length=80, default="My Shared Plan")
    is_active = models.BooleanField(default=True)
    expires_at = models.DateTimeField(blank=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def is_expired(self):
        return self.expires_at is not None and timezone.now() >= self.expires_at


class FocusSession(models.Model):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="focus_sessions",
    )
    study_plan = models.ForeignKey(
        StudyPlan,
        on_delete=models.SET_NULL,
        related_name="focus_sessions",
        blank=True,
        null=True,
    )
    started_at = models.DateTimeField()
    ended_at = models.DateTimeField(blank=True, null=True)
    duration_minutes = models.PositiveSmallIntegerField(
        default=25,
        validators=[MinValueValidator(1), MaxValueValidator(240)],
    )
    total_minutes = models.PositiveSmallIntegerField(
        default=25,
        validators=[MinValueValidator(1), MaxValueValidator(240)],
    )
    used_minutes = models.PositiveSmallIntegerField(
        default=25,
        validators=[MinValueValidator(1), MaxValueValidator(240)],
    )
    notes = models.CharField(max_length=200, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-started_at"]
        indexes = [models.Index(fields=["user", "-started_at"])]
        constraints = [
            models.CheckConstraint(
                condition=Q(used_minutes__lte=models.F("total_minutes")),
                name="focussession_used_lte_total",
            ),
        ]

    def __str__(self):
        return f"{self.user.username} focus {self.used_minutes}/{self.total_minutes}m ({self.started_at})"


class CalendarSyncSetting(models.Model):
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="calendar_sync_setting",
    )
    feed_token = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    last_imported_at = models.DateTimeField(blank=True, null=True)
    last_imported_events = models.PositiveSmallIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Calendar Sync Setting"
        verbose_name_plural = "Calendar Sync Settings"

    def __str__(self):
        return f"{self.user.username} calendar sync"


class TimetableSnapshot(models.Model):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="timetable_snapshots",
    )
    week_start = models.DateField()
    reason = models.CharField(max_length=120, blank=True)
    payload = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [models.Index(fields=["user", "week_start", "-created_at"])]

    def __str__(self):
        return f"{self.user.username} snapshot {self.week_start} ({self.created_at:%Y-%m-%d %H:%M})"
