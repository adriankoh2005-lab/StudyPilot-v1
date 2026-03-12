from django.contrib import admin

from .models import (
    BusyPeriod,
    CalendarSyncSetting,
    ExtraStudyPeriod,
    FocusSession,
    Notification,
    ShareLink,
    StudyDayPeriod,
    StudyPlan,
    StudyPreference,
    Subject,
    SubjectTopic,
    TimetableSnapshot,
)


@admin.register(Subject)
class SubjectAdmin(admin.ModelAdmin):
    list_display = ("name", "user", "difficulty", "assignment_deadline", "exam_date")
    list_filter = ("difficulty",)
    search_fields = ("name", "user__username")


@admin.register(StudyPreference)
class StudyPreferenceAdmin(admin.ModelAdmin):
    list_display = (
        "user",
        "education_level",
        "hours_available_per_day",
        "study_days_per_week",
        "preferred_study_time",
        "ai_assist_enabled",
        "ai_provider",
        "focus_log_retention_days",
        "notification_retention_days",
        "adaptive_autotune_enabled",
        "adaptive_autotune_strength",
    )


@admin.register(SubjectTopic)
class SubjectTopicAdmin(admin.ModelAdmin):
    list_display = ("title", "subject", "target_hours", "completed_hours", "confidence_level", "created_at")
    list_filter = ("confidence_level",)
    search_fields = ("title", "subject__name", "subject__user__username")


@admin.register(StudyDayPeriod)
class StudyDayPeriodAdmin(admin.ModelAdmin):
    list_display = ("user", "weekday", "is_enabled", "start_time", "end_time")
    list_filter = ("weekday", "is_enabled")
    search_fields = ("user__username",)


@admin.register(StudyPlan)
class StudyPlanAdmin(admin.ModelAdmin):
    list_display = (
        "title",
        "user",
        "subject",
        "task_type",
        "date",
        "display_order",
        "start_slot",
        "duration",
        "actual_duration",
        "completed",
        "completed_at",
        "is_break",
        "source",
    )
    list_filter = ("date", "task_type", "completed", "is_break", "source")
    search_fields = ("title", "user__username", "subject__name")


@admin.register(Notification)
class NotificationAdmin(admin.ModelAdmin):
    list_display = ("title", "user", "level", "date", "is_read", "created_at")
    list_filter = ("level", "is_read", "date")
    search_fields = ("title", "message", "user__username")


@admin.register(ShareLink)
class ShareLinkAdmin(admin.ModelAdmin):
    list_display = ("label", "user", "token", "is_active", "expires_at", "created_at")
    list_filter = ("is_active",)
    search_fields = ("label", "user__username")


@admin.register(FocusSession)
class FocusSessionAdmin(admin.ModelAdmin):
    list_display = ("user", "study_plan", "used_minutes", "total_minutes", "started_at", "ended_at")
    list_filter = ("started_at",)
    search_fields = ("user__username", "study_plan__title", "notes")


@admin.register(BusyPeriod)
class BusyPeriodAdmin(admin.ModelAdmin):
    list_display = (
        "title",
        "user",
        "date",
        "start_time",
        "end_time",
        "reminder_minutes_before",
        "reminder_sent_at",
        "created_at",
    )
    list_filter = ("date",)
    search_fields = ("title", "user__username")


@admin.register(ExtraStudyPeriod)
class ExtraStudyPeriodAdmin(admin.ModelAdmin):
    list_display = ("user", "date", "start_time", "end_time", "created_at")
    list_filter = ("date",)
    search_fields = ("user__username",)


@admin.register(CalendarSyncSetting)
class CalendarSyncSettingAdmin(admin.ModelAdmin):
    list_display = ("user", "feed_token", "last_imported_events", "last_imported_at", "updated_at")
    search_fields = ("user__username",)


@admin.register(TimetableSnapshot)
class TimetableSnapshotAdmin(admin.ModelAdmin):
    list_display = ("user", "week_start", "reason", "created_at")
    list_filter = ("week_start",)
    search_fields = ("user__username", "reason")
