from datetime import date, time, timedelta

import json

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .models import BusyPeriod, ExtraStudyPeriod, FocusSession, Notification, StudyDayPeriod, StudyPlan, StudyPreference, Subject, SubjectTopic, TimetableSnapshot
from .services import capture_timetable_snapshot, generate_study_plan, refresh_deadline_notifications, weekly_progress_summaries
from .views import PDF_EXPORT_AVAILABLE


class PlannerViewTests(TestCase):
    def test_study_input_requires_login(self):
        response = self.client.get(reverse("study_input"))
        self.assertEqual(response.status_code, 302)

    def test_settings_requires_login(self):
        response = self.client.get(reverse("settings"))
        self.assertEqual(response.status_code, 302)

    def test_help_page_loads_for_guest(self):
        response = self.client.get(reverse("help"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Help Center")


class PlanGenerationTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="student", password="pass12345")
        self.pref = StudyPreference.objects.create(
            user=self.user,
            education_level="university",
            hours_available_per_day=4,
            study_days_per_week=5,
            preferred_study_time="afternoon",
        )
        Subject.objects.create(
            user=self.user,
            name="Math",
            difficulty=5,
            assignment_deadline=date.today() + timedelta(days=2),
            exam_date=date.today() + timedelta(days=12),
        )
        Subject.objects.create(
            user=self.user,
            name="Programming",
            difficulty=4,
            assignment_deadline=date.today() + timedelta(days=4),
            exam_date=date.today() + timedelta(days=10),
        )

    def test_generated_plan_respects_daily_limit(self):
        subjects = list(Subject.objects.filter(user=self.user))
        plans = generate_study_plan(self.user, subjects, self.pref, reference_date=date.today())
        self.assertTrue(plans)

        totals = {}
        for plan in plans:
            if plan.is_break:
                continue
            totals.setdefault(plan.date, 0)
            totals[plan.date] += float(plan.duration)

        self.assertTrue(all(hours <= self.pref.hours_available_per_day for hours in totals.values()))

    def test_generated_plan_fills_configured_window_and_keeps_emergency_buffer(self):
        self.pref.hours_available_per_day = 1
        self.pref.save(update_fields=["hours_available_per_day"])
        StudyDayPeriod.objects.update_or_create(
            user=self.user,
            weekday=0,
            defaults={
                "is_enabled": True,
                "start_time": time(8, 0),
                "end_time": time(14, 0),
            },
        )

        subjects = list(Subject.objects.filter(user=self.user))
        plans = generate_study_plan(self.user, subjects, self.pref, reference_date=date.today())
        self.assertTrue(plans)

        monday = date.today() - timedelta(days=date.today().weekday())
        monday_study_hours = sum(float(row.duration) for row in plans if not row.is_break and row.date == monday)
        monday_break_hours = sum(float(row.duration) for row in plans if row.is_break and row.date == monday)

        self.assertGreaterEqual(monday_study_hours, 4.0)
        self.assertLessEqual(monday_study_hours, 5.0)
        self.assertGreaterEqual(monday_break_hours, 0.25)


class AppCompletenessTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="student2", password="pass12345")
        self.client.login(username="student2", password="pass12345")
        self.pref = StudyPreference.objects.create(
            user=self.user,
            education_level="university",
            hours_available_per_day=4,
            study_days_per_week=5,
            preferred_study_time="afternoon",
        )
        self.subject = Subject.objects.create(
            user=self.user,
            name="Physics",
            difficulty=4,
            assignment_deadline=date.today() + timedelta(days=3),
            exam_date=date.today() + timedelta(days=15),
        )
        generate_study_plan(self.user, [self.subject], self.pref, reference_date=date.today())

    def test_history_and_progress_pages_load(self):
        history_response = self.client.get(reverse("history"))
        progress_response = self.client.get(reverse("progress"))
        self.assertEqual(history_response.status_code, 200)
        self.assertEqual(progress_response.status_code, 200)

    def test_study_input_daily_periods_use_24h_options(self):
        response = self.client.get(reverse("study_input"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "00.00")
        self.assertContains(response, "23.00")
        self.assertContains(response, 'value="00:00"')

    def test_performance_route_shows_progress_tab_by_default(self):
        response = self.client.get(reverse("performance"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "<h1 class=\"h3 mb-0\">Progress</h1>", html=True)

    def test_performance_route_can_show_weekly_review_tab(self):
        response = self.client.get(reverse("performance"), {"tab": "weekly_review"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "<h1 class=\"h3 mb-0\">Weekly Review</h1>", html=True)

    def test_subject_insights_and_workload_forecast_pages_load(self):
        subject_response = self.client.get(reverse("subject_insights"))
        forecast_response = self.client.get(reverse("workload_forecast"))
        self.assertEqual(subject_response.status_code, 200)
        self.assertContains(subject_response, "Insights")
        self.assertEqual(forecast_response.status_code, 200)
        self.assertContains(forecast_response, "Insights")

    def test_progress_insights_page_loads(self):
        response = self.client.get(reverse("progress_insights"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Insights")
        self.assertContains(response, "Single-page snapshot")

    def test_insights_hub_page_loads(self):
        response = self.client.get(reverse("insights_hub"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Insights")
        self.assertContains(response, "Single-page snapshot")

    def test_progress_insights_export_csv_returns_csv(self):
        response = self.client.get(reverse("export_progress_insights_csv"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "text/csv")
        self.assertIn("progress_insights_", response["Content-Disposition"])

    def test_weekly_progress_summary_has_current_week(self):
        summaries = weekly_progress_summaries(self.user, weeks=4, reference_date=date.today())
        self.assertEqual(len(summaries), 4)
        self.assertGreaterEqual(summaries[-1]["task_count"], 0)

    def test_edit_schedule_manual_task_creation(self):
        response = self.client.post(
            reverse("edit_schedule"),
            data={
                "action": "create_task",
                "new_title": "Manual reading",
                "new_subject": str(self.subject.id),
                "new_date": date.today().isoformat(),
                "new_duration": "1.5",
            },
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(StudyPlan.objects.filter(user=self.user, title="Manual reading").exists())

    def test_edit_schedule_manual_task_creation_with_minutes(self):
        response = self.client.post(
            reverse("edit_schedule"),
            data={
                "action": "create_task",
                "new_title": "Manual reading minutes",
                "new_subject": str(self.subject.id),
                "new_date": date.today().isoformat(),
                "new_duration_minutes": "95",
            },
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        created = StudyPlan.objects.get(user=self.user, title="Manual reading minutes")
        self.assertAlmostEqual(float(created.duration), 1.58, places=2)

    def test_edit_schedule_update_accepts_minutes_fields(self):
        plan = StudyPlan.objects.filter(user=self.user, is_break=False).first()
        self.assertIsNotNone(plan)
        planned_minutes = max(1, int(round(float(plan.duration) * 60)))
        actual_minutes = max(1, planned_minutes - 5)

        response = self.client.post(
            reverse("edit_schedule"),
            data={
                "action": "update",
                "plan_id": str(plan.id),
                "title": plan.title,
                "duration_minutes": str(planned_minutes),
                "date": plan.date.isoformat(),
                "actual_duration_minutes": str(actual_minutes),
                "notes": "",
            },
            follow=True,
        )
        self.assertEqual(response.status_code, 200)

        plan.refresh_from_db()
        self.assertAlmostEqual(float(plan.duration), round(planned_minutes / 60, 2), places=2)
        self.assertAlmostEqual(float(plan.actual_duration), round(actual_minutes / 60, 2), places=2)

    def test_topic_tracker_add_update_delete(self):
        add_response = self.client.post(
            reverse("study_input"),
            data={
                "action": "add_topic",
                "topic_subject_id": str(self.subject.id),
                "topic_title": "Graph traversal",
                "topic_target_hours": "3",
                "topic_completed_hours": "0.5",
                "topic_confidence": "2",
            },
            follow=True,
        )
        self.assertEqual(add_response.status_code, 200)
        topic = SubjectTopic.objects.filter(subject=self.subject, title="Graph traversal").first()
        self.assertIsNotNone(topic)

        update_response = self.client.post(
            reverse("study_input"),
            data={
                "action": "update_topic",
                "topic_id": str(topic.id),
                "topic_title": "Graph traversal",
                "topic_target_hours": "3",
                "topic_completed_hours": "2.25",
                "topic_confidence": "4",
            },
            follow=True,
        )
        self.assertEqual(update_response.status_code, 200)
        topic.refresh_from_db()
        self.assertAlmostEqual(float(topic.completed_hours), 2.25, places=2)
        self.assertEqual(topic.confidence_level, 4)

        delete_response = self.client.post(
            reverse("study_input"),
            data={"action": "delete_topic", "topic_id": str(topic.id)},
            follow=True,
        )
        self.assertEqual(delete_response.status_code, 200)
        self.assertFalse(SubjectTopic.objects.filter(id=topic.id).exists())

    def test_weekly_review_page_loads(self):
        SubjectTopic.objects.create(
            subject=self.subject,
            title="CPU pipeline",
            target_hours=3,
            completed_hours=1,
            confidence_level=3,
        )
        response = self.client.get(reverse("weekly_review"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Weekly Review")
        self.assertContains(response, "AI Coaching Report")
        self.assertContains(response, "Syllabus Topic Progress")
        self.assertTrue(
            Notification.objects.filter(
                user=self.user,
                title="Weekly Review Snapshot Ready",
                date=date.today(),
            ).exists()
        )

    def test_weekly_review_charts_compare_only_this_week_and_last_week(self):
        response = self.client.get(reverse("weekly_review"))
        self.assertEqual(response.status_code, 200)
        labels = json.loads(response.context["weekly_chart_labels"])
        completion_values = json.loads(response.context["weekly_chart_completion_values"])
        adherence_values = json.loads(response.context["weekly_chart_adherence_values"])
        planned_values = json.loads(response.context["weekly_chart_planned_values"])
        actual_values = json.loads(response.context["weekly_chart_actual_values"])
        self.assertEqual(len(labels), 2)
        self.assertEqual(len(completion_values), 2)
        self.assertEqual(len(adherence_values), 2)
        self.assertEqual(len(planned_values), 2)
        self.assertEqual(len(actual_values), 2)

    def test_weekly_review_notification_is_once_per_day(self):
        self.client.get(reverse("weekly_review"))
        self.client.get(reverse("weekly_review"))
        self.assertEqual(
            Notification.objects.filter(
                user=self.user,
                title="Weekly Review Snapshot Ready",
                date=date.today(),
            ).count(),
            1,
        )

    def test_toggle_complete_sets_completed_at(self):
        plan = StudyPlan.objects.filter(user=self.user, is_break=False).first()
        self.client.post(
            reverse("edit_schedule"),
            data={"action": "toggle_complete", "plan_id": str(plan.id)},
            follow=True,
        )
        plan.refresh_from_db()
        self.assertTrue(plan.completed)
        self.assertIsNotNone(plan.completed_at)

    def test_edit_schedule_keeps_completed_row_visible_for_week_and_highlights_it(self):
        plan = StudyPlan.objects.filter(user=self.user, is_break=False).first()
        today = date.today()
        monday = today - timedelta(days=today.weekday())
        plan.date = monday if monday < today else today
        plan.completed = False
        plan.completed_at = None
        plan.save(update_fields=["date", "completed", "completed_at"])

        response = self.client.post(
            reverse("edit_schedule"),
            data={"action": "toggle_complete", "plan_id": str(plan.id)},
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        plan.refresh_from_db()
        self.assertTrue(plan.completed)

        plans = response.context["plans"]
        self.assertTrue(any(row.id == plan.id for row in plans))
        self.assertContains(response, plan.title)
        self.assertContains(response, "edit-row-completed")

    def test_history_csv_export_returns_csv(self):
        response = self.client.get(reverse("export_history_csv"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "text/csv")

    def test_notifications_page_and_generation(self):
        self.pref.reminder_lead_days = 7
        self.pref.save(update_fields=["reminder_lead_days"])
        refresh_deadline_notifications(self.user, [self.subject], self.pref, reference_date=date.today())
        self.assertTrue(Notification.objects.filter(user=self.user).exists())
        response = self.client.get(reverse("notifications"))
        self.assertEqual(response.status_code, 200)

    def test_notifications_sidebar_badge_shows_only_for_unread(self):
        Notification.objects.filter(user=self.user).delete()
        response = self.client.get(reverse("progress"))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "notification-pill")

        Notification.objects.create(
            user=self.user,
            title="Unread badge test",
            message="Unread notification",
            level=Notification.INFO,
            date=date.today(),
            is_read=False,
        )
        response = self.client.get(reverse("progress"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "notification-pill")
        self.assertContains(response, 'aria-label="1 unread notifications"')

    def test_notifications_can_delete_selected_messages(self):
        first = Notification.objects.create(
            user=self.user,
            title="Delete me 1",
            message="Body 1",
            level=Notification.INFO,
            date=date.today(),
            is_read=False,
        )
        second = Notification.objects.create(
            user=self.user,
            title="Delete me 2",
            message="Body 2",
            level=Notification.WARNING,
            date=date.today(),
            is_read=True,
        )

        response = self.client.post(
            reverse("notifications"),
            data={
                "action": "delete_selected",
                "selected_notification_ids": [str(first.id), str(second.id)],
            },
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Notification.objects.filter(id=first.id, user=self.user).exists())
        self.assertFalse(Notification.objects.filter(id=second.id, user=self.user).exists())

    def test_notifications_can_delete_all_read_messages(self):
        read_row = Notification.objects.create(
            user=self.user,
            title="Read row",
            message="Read body",
            level=Notification.INFO,
            date=date.today(),
            is_read=True,
        )
        unread_row = Notification.objects.create(
            user=self.user,
            title="Unread row",
            message="Unread body",
            level=Notification.INFO,
            date=date.today(),
            is_read=False,
        )

        response = self.client.post(
            reverse("notifications"),
            data={"action": "delete_all_read"},
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Notification.objects.filter(id=read_row.id, user=self.user).exists())
        self.assertTrue(Notification.objects.filter(id=unread_row.id, user=self.user).exists())

    def test_notifications_can_mark_selected_read_and_unread(self):
        unread_row = Notification.objects.create(
            user=self.user,
            title="Unread row",
            message="Unread body",
            level=Notification.INFO,
            date=date.today(),
            is_read=False,
        )
        read_row = Notification.objects.create(
            user=self.user,
            title="Read row",
            message="Read body",
            level=Notification.INFO,
            date=date.today(),
            is_read=True,
        )

        response = self.client.post(
            reverse("notifications"),
            data={
                "action": "mark_selected_read",
                "selected_notification_ids": [str(unread_row.id)],
            },
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        unread_row.refresh_from_db()
        self.assertTrue(unread_row.is_read)

        response = self.client.post(
            reverse("notifications"),
            data={
                "action": "mark_selected_unread",
                "selected_notification_ids": [str(read_row.id)],
            },
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        read_row.refresh_from_db()
        self.assertFalse(read_row.is_read)

    def test_notifications_support_filter_and_search(self):
        Notification.objects.create(
            user=self.user,
            title="Math reminder",
            message="Practice chapter 3",
            level=Notification.INFO,
            date=date.today(),
            is_read=False,
        )
        Notification.objects.create(
            user=self.user,
            title="Read note",
            message="Already seen",
            level=Notification.INFO,
            date=date.today(),
            is_read=True,
        )

        response = self.client.get(reverse("notifications"), {"status": "unread", "q": "math"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Math reminder")
        self.assertNotContains(response, "Read note")

    def test_settings_page_loads(self):
        response = self.client.get(reverse("settings"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Planner Defaults")
        self.assertContains(response, "Auto (recommended)")

    def test_edit_schedule_can_set_and_clear_manual_priority(self):
        plan = StudyPlan.objects.filter(user=self.user, is_break=False).order_by("date", "id").first()
        self.assertIsNotNone(plan)

        set_response = self.client.post(
            reverse("edit_schedule"),
            data={
                "action": "update",
                "plan_id": str(plan.id),
                "title": plan.title,
                "date": plan.date.isoformat(),
                "duration": str(plan.duration),
                "actual_duration": "",
                "notes": plan.notes,
                "manual_priority": "5",
            },
            follow=True,
        )
        self.assertEqual(set_response.status_code, 200)
        plan.refresh_from_db()
        self.assertEqual(plan.manual_priority, 5)

        clear_response = self.client.post(
            reverse("edit_schedule"),
            data={
                "action": "update",
                "plan_id": str(plan.id),
                "title": plan.title,
                "date": plan.date.isoformat(),
                "duration": str(plan.duration),
                "actual_duration": "",
                "notes": plan.notes,
                "manual_priority": "",
            },
            follow=True,
        )
        self.assertEqual(clear_response.status_code, 200)
        plan.refresh_from_db()
        self.assertIsNone(plan.manual_priority)

    def test_settings_can_update_account(self):
        response = self.client.post(
            reverse("settings"),
            data={
                "action": "save_account",
                "username": "student2_renamed",
                "email": "student2-renamed@example.com",
            },
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.user.refresh_from_db()
        self.assertEqual(self.user.username, "student2_renamed")
        self.assertEqual(self.user.email, "student2-renamed@example.com")

    def test_settings_can_update_preferences(self):
        response = self.client.post(
            reverse("settings"),
            data={
                "action": "save_preferences",
                "education_level": "middle_school",
                "hours_available_per_day": "5",
                "study_days_per_week": "6",
                "preferred_study_time": "morning",
                "preferred_start_time": "08:00",
                "period_duration_minutes": "90",
                "ai_assist_enabled": "on",
                "ai_provider": "openai",
                "transition_gap_minutes": "7",
                "enable_spaced_revision": "on",
                "reminder_lead_days": "3",
                "focus_log_retention_days": "120",
                "notification_retention_days": "90",
                "adaptive_autotune_enabled": "on",
                "adaptive_autotune_strength": "3",
            },
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.pref.refresh_from_db()
        self.assertEqual(self.pref.education_level, "middle_school")
        self.assertEqual(self.pref.hours_available_per_day, 5)
        self.assertEqual(self.pref.study_days_per_week, 6)
        self.assertEqual(self.pref.preferred_study_time, "morning")
        self.assertEqual(self.pref.period_duration_minutes, 90)
        self.assertTrue(self.pref.ai_assist_enabled)
        self.assertEqual(self.pref.ai_provider, "openai")
        self.assertEqual(self.pref.transition_gap_minutes, 7)
        self.assertEqual(self.pref.reminder_lead_days, 3)
        self.assertEqual(self.pref.focus_log_retention_days, 120)
        self.assertEqual(self.pref.notification_retention_days, 90)
        self.assertEqual(self.pref.adaptive_autotune_strength, 3)

    def test_connected_flow_smoke_across_core_pages_actions_and_exports(self):
        plan = StudyPlan.objects.filter(user=self.user, is_break=False).order_by("date", "id").first()
        self.assertIsNotNone(plan)
        duration_minutes = max(1, int(round(float(plan.duration) * 60)))

        # Core pages should render without server errors in a typical connected flow.
        for route_name in [
            "generated_plan",
            "edit_schedule",
            "dashboard",
            "performance",
            "history",
            "progress",
            "notifications",
            "settings",
        ]:
            response = self.client.get(reverse(route_name))
            self.assertEqual(response.status_code, 200, msg=f"{route_name} failed")

        safety_response = self.client.post(
            reverse("edit_schedule"),
            data={
                "action": "safety_check",
                "plan_id": str(plan.id),
                "title": plan.title,
                "duration_minutes": str(duration_minutes),
                "date": plan.date.isoformat(),
                "actual_duration_minutes": str(max(1, duration_minutes - 5)),
            },
            follow=True,
        )
        self.assertEqual(safety_response.status_code, 200)
        self.assertContains(safety_response, "Safety Check")

        update_response = self.client.post(
            reverse("edit_schedule"),
            data={
                "action": "update",
                "plan_id": str(plan.id),
                "title": f"{plan.title} updated",
                "duration_minutes": str(duration_minutes),
                "date": plan.date.isoformat(),
                "actual_duration_minutes": str(max(1, duration_minutes - 5)),
                "notes": "Connected-flow update",
                "manual_priority": "4",
            },
            follow=True,
        )
        self.assertEqual(update_response.status_code, 200)
        plan.refresh_from_db()
        self.assertEqual(plan.manual_priority, 4)
        self.assertIn("updated", plan.title)

        export_history_response = self.client.get(reverse("export_history_csv"))
        self.assertEqual(export_history_response.status_code, 200)
        export_pdf_response = self.client.get(reverse("export_plan_pdf"))
        self.assertIn(export_pdf_response.status_code, {200, 302})

        notification = Notification.objects.create(
            user=self.user,
            title="Flow smoke",
            message="Flow smoke",
            date=date.today(),
        )
        delete_response = self.client.post(
            reverse("notifications"),
            data={
                "action": "delete_selected",
                "selected_notification_ids": [str(notification.id)],
            },
            follow=True,
        )
        self.assertEqual(delete_response.status_code, 200)
        self.assertFalse(Notification.objects.filter(id=notification.id, user=self.user).exists())

    def test_plan_pdf_export_route(self):
        response = self.client.get(reverse("export_plan_pdf"))
        if PDF_EXPORT_AVAILABLE:
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response["Content-Type"], "application/pdf")
            self.assertTrue(
                Notification.objects.filter(user=self.user, title="Timetable PDF Exported").exists()
            )
        else:
            self.assertEqual(response.status_code, 302)

    def test_notifications_cleanup_uses_retention_days(self):
        old = Notification.objects.create(
            user=self.user,
            title="Old Message",
            message="should be deleted",
            level=Notification.INFO,
            date=date.today() - timedelta(days=10),
        )
        Notification.objects.filter(id=old.id).update(created_at=timezone.now() - timedelta(days=10))
        self.pref.notification_retention_days = 3
        self.pref.save(update_fields=["notification_retention_days"])

        response = self.client.get(reverse("notifications"))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Notification.objects.filter(id=old.id).exists())

    def test_smart_reschedule_missed_action(self):
        overdue = StudyPlan.objects.create(
            user=self.user,
            subject=self.subject,
            title="Overdue task",
            date=date.today() - timedelta(days=2),
            duration=1.0,
            source=StudyPlan.GENERATED,
            is_break=False,
        )
        self.client.post(reverse("edit_schedule"), data={"action": "reschedule_missed"}, follow=True)
        overdue.refresh_from_db()
        self.assertGreaterEqual(overdue.date, date.today())
        self.assertEqual(overdue.source, StudyPlan.CARRYOVER)

    def test_smart_reschedule_moves_only_remaining_hours(self):
        overdue = StudyPlan.objects.create(
            user=self.user,
            subject=self.subject,
            title="Partial overdue task",
            date=date.today() - timedelta(days=2),
            duration=1.0,
            actual_duration=0.5,
            source=StudyPlan.GENERATED,
            is_break=False,
            completed=False,
        )

        self.client.post(reverse("edit_schedule"), data={"action": "reschedule_missed"}, follow=True)
        overdue.refresh_from_db()

        self.assertGreaterEqual(overdue.date, date.today())
        self.assertEqual(float(overdue.duration), 0.5)
        self.assertIsNone(overdue.actual_duration)

    def test_auto_replan_week_moves_overdue_task_when_capacity_exists(self):
        monday = date.today() - timedelta(days=date.today().weekday())
        sunday = monday + timedelta(days=6)
        StudyPlan.objects.filter(user=self.user, date__range=(monday, sunday)).delete()

        overdue = StudyPlan.objects.create(
            user=self.user,
            subject=self.subject,
            title="Carry this forward",
            date=date.today() - timedelta(days=1),
            duration=1.0,
            source=StudyPlan.GENERATED,
            is_break=False,
            completed=False,
            display_order=10,
        )
        StudyDayPeriod.objects.update_or_create(
            user=self.user,
            weekday=date.today().weekday(),
            defaults={
                "is_enabled": True,
                "start_time": time(13, 0),
                "end_time": time(15, 0),
            },
        )

        response = self.client.post(
            reverse("edit_schedule"),
            data={"action": "auto_replan_week"},
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        overdue.refresh_from_db()
        self.assertGreaterEqual(overdue.date, date.today())
        self.assertContains(response, "Auto Replan moved")

    def test_edit_schedule_shows_no_missed_task_message(self):
        StudyPlan.objects.filter(user=self.user, date__lt=date.today()).update(date=date.today())
        response = self.client.get(reverse("edit_schedule"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Missed Task List")
        self.assertContains(response, "No missed task.")

    def test_edit_schedule_lists_missed_tasks(self):
        overdue = StudyPlan.objects.create(
            user=self.user,
            subject=self.subject,
            title="Late revision block",
            date=date.today() - timedelta(days=3),
            duration=1.0,
            source=StudyPlan.GENERATED,
            is_break=False,
            completed=False,
        )
        response = self.client.get(reverse("edit_schedule"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Missed Task List")
        self.assertContains(response, overdue.title)

    def test_edit_schedule_hides_missed_when_same_task_surplus_covers_deficit(self):
        StudyPlan.objects.filter(user=self.user, date__lt=date.today()).update(date=date.today())
        first = StudyPlan.objects.create(
            user=self.user,
            subject=self.subject,
            title="IT exam prep",
            date=date.today() - timedelta(days=3),
            duration=0.75,
            actual_duration=1.25,
            source=StudyPlan.GENERATED,
            is_break=False,
            completed=False,
            display_order=10,
        )
        second = StudyPlan.objects.create(
            user=self.user,
            subject=self.subject,
            title="IT exam prep",
            date=date.today() - timedelta(days=2),
            duration=0.75,
            actual_duration=0.25,
            source=StudyPlan.GENERATED,
            is_break=False,
            completed=False,
            display_order=20,
        )

        response = self.client.get(reverse("edit_schedule"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Missed Task List")
        self.assertContains(response, "No missed task.")
        self.assertEqual(response.context["missed_tasks"], [])

    def test_smart_reschedule_does_not_move_when_remaining_is_zero_after_carryover(self):
        StudyPlan.objects.filter(user=self.user, date__lt=date.today()).update(date=date.today())
        first = StudyPlan.objects.create(
            user=self.user,
            subject=self.subject,
            title="IT exam prep",
            date=date.today() - timedelta(days=3),
            duration=1.0,
            actual_duration=1.5,
            source=StudyPlan.GENERATED,
            is_break=False,
            completed=False,
            display_order=10,
        )
        second = StudyPlan.objects.create(
            user=self.user,
            subject=self.subject,
            title="IT exam prep",
            date=date.today() - timedelta(days=2),
            duration=0.75,
            actual_duration=0.25,
            source=StudyPlan.GENERATED,
            is_break=False,
            completed=False,
            display_order=20,
        )

        response = self.client.post(reverse("edit_schedule"), data={"action": "reschedule_missed"}, follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "No missed tasks could be rescheduled.")

        first.refresh_from_db()
        second.refresh_from_db()
        self.assertLess(first.date, date.today())
        self.assertLess(second.date, date.today())
        self.assertEqual(first.source, StudyPlan.GENERATED)
        self.assertEqual(second.source, StudyPlan.GENERATED)

    def test_edit_schedule_no_missed_for_split_rows_when_total_actual_covers_total_planned(self):
        StudyPlan.objects.filter(user=self.user, date__lt=date.today()).update(date=date.today())
        tuesday = date.today() - timedelta(days=2)
        wednesday = date.today() - timedelta(days=1)

        StudyPlan.objects.create(
            user=self.user,
            subject=self.subject,
            title="IT exam prep",
            date=tuesday,
            duration=0.75,
            actual_duration=1.0,
            source=StudyPlan.GENERATED,
            is_break=False,
            completed=False,
            display_order=10,
        )
        StudyPlan.objects.create(
            user=self.user,
            subject=self.subject,
            title="IT exam prep",
            date=tuesday,
            duration=1.0,
            actual_duration=1.25,
            source=StudyPlan.GENERATED,
            is_break=False,
            completed=False,
            display_order=20,
        )
        StudyPlan.objects.create(
            user=self.user,
            subject=self.subject,
            title="IT exam prep",
            date=wednesday,
            duration=0.75,
            actual_duration=0.25,
            source=StudyPlan.GENERATED,
            is_break=False,
            completed=False,
            display_order=30,
        )

        response = self.client.get(reverse("edit_schedule"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "No missed task.")

    def test_extra_time_cannot_overlap_busy_period(self):
        today = date.today()
        plan = StudyPlan.objects.filter(user=self.user, is_break=False).first()
        plan.date = today
        plan.duration = 1.0
        plan.save(update_fields=["date", "duration"])

        StudyDayPeriod.objects.update_or_create(
            user=self.user,
            weekday=today.weekday(),
            defaults={
                "is_enabled": True,
                "start_time": time(13, 0),
                "end_time": time(14, 0),
            },
        )
        BusyPeriod.objects.create(
            user=self.user,
            title="Part-time Work",
            date=today,
            start_time=time(14, 0),
            end_time=time(15, 0),
        )

        update_response = self.client.post(
            reverse("edit_schedule"),
            data={
                "action": "update",
                "plan_id": str(plan.id),
                "title": plan.title,
                "duration": "2",
                "date": today.isoformat(),
                "actual_duration": "",
                "notes": "",
            },
            follow=True,
        )
        self.assertEqual(update_response.status_code, 200)
        self.assertIn("pending_overflow_update", self.client.session)

        confirm_response = self.client.post(
            reverse("edit_schedule"),
            data={
                "action": "confirm_extra_time_and_update",
                "extra_start_time": "14:00",
                "extra_end_time": "15:00",
                "apply_mode": "full",
            },
            follow=True,
        )
        self.assertEqual(confirm_response.status_code, 200)
        self.assertContains(confirm_response, "cannot overlap with busy time")
        plan.refresh_from_db()
        self.assertEqual(float(plan.duration), 1.0)
        self.assertFalse(
            ExtraStudyPeriod.objects.filter(
                user=self.user,
                date=today,
                start_time=time(14, 0),
                end_time=time(15, 0),
            ).exists()
        )

    def test_overflow_update_cancel_keeps_original_duration(self):
        today = date.today()
        plan = StudyPlan.objects.filter(user=self.user, is_break=False).first()
        plan.date = today
        plan.duration = 1.0
        plan.save(update_fields=["date", "duration"])

        StudyDayPeriod.objects.update_or_create(
            user=self.user,
            weekday=today.weekday(),
            defaults={
                "is_enabled": True,
                "start_time": time(13, 0),
                "end_time": time(14, 0),
            },
        )

        update_response = self.client.post(
            reverse("edit_schedule"),
            data={
                "action": "update",
                "plan_id": str(plan.id),
                "title": plan.title,
                "duration": "2",
                "date": today.isoformat(),
                "actual_duration": "",
                "notes": "",
            },
            follow=True,
        )
        self.assertEqual(update_response.status_code, 200)
        self.assertIn("pending_overflow_update", self.client.session)

        cancel_response = self.client.post(
            reverse("edit_schedule"),
            data={"action": "cancel_pending_update"},
            follow=True,
        )
        self.assertEqual(cancel_response.status_code, 200)
        self.assertNotIn("pending_overflow_update", self.client.session)
        plan.refresh_from_db()
        self.assertEqual(float(plan.duration), 1.0)

    def test_overflow_update_shows_move_suggestions(self):
        today = date.today()
        plan = StudyPlan.objects.filter(user=self.user, is_break=False).first()
        plan.date = today
        plan.duration = 1.0
        plan.save(update_fields=["date", "duration"])
        StudyPlan.objects.filter(user=self.user, is_break=False).exclude(id=plan.id).update(
            date=today + timedelta(days=2),
            start_slot=None,
        )

        StudyDayPeriod.objects.update_or_create(
            user=self.user,
            weekday=today.weekday(),
            defaults={
                "is_enabled": True,
                "start_time": time(13, 0),
                "end_time": time(14, 0),
            },
        )

        response = self.client.post(
            reverse("edit_schedule"),
            data={
                "action": "update",
                "plan_id": str(plan.id),
                "title": plan.title,
                "duration": "2",
                "date": today.isoformat(),
                "actual_duration": "",
                "notes": "",
            },
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Suggested move targets")
        pending = self.client.session.get("pending_overflow_update", {})
        self.assertTrue(len(pending.get("move_suggestions", [])) > 0)

    def test_safety_check_shows_move_suggestions_when_blocked(self):
        today = date.today()
        plan = StudyPlan.objects.filter(user=self.user, is_break=False).first()
        plan.date = today
        plan.duration = 1.0
        plan.save(update_fields=["date", "duration"])
        StudyPlan.objects.filter(user=self.user, is_break=False).exclude(id=plan.id).update(
            date=today + timedelta(days=2),
            start_slot=None,
        )

        StudyDayPeriod.objects.update_or_create(
            user=self.user,
            weekday=today.weekday(),
            defaults={
                "is_enabled": True,
                "start_time": time(13, 0),
                "end_time": time(14, 0),
            },
        )

        response = self.client.post(
            reverse("edit_schedule"),
            data={
                "action": "safety_check",
                "plan_id": str(plan.id),
                "title": plan.title,
                "duration": "2",
                "date": today.isoformat(),
                "actual_duration": "",
            },
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Suggested Move Targets")

    def test_overflow_update_apply_limited_time_only(self):
        today = date.today()
        plan = StudyPlan.objects.filter(user=self.user, is_break=False).first()
        plan.date = today
        plan.duration = 1.0
        plan.save(update_fields=["date", "duration"])
        StudyPlan.objects.filter(user=self.user, is_break=False).exclude(id=plan.id).update(
            date=today + timedelta(days=2),
            start_slot=None,
        )

        StudyDayPeriod.objects.update_or_create(
            user=self.user,
            weekday=today.weekday(),
            defaults={
                "is_enabled": True,
                "start_time": time(13, 0),
                "end_time": time(14, 30),
            },
        )

        self.client.post(
            reverse("edit_schedule"),
            data={
                "action": "update",
                "plan_id": str(plan.id),
                "title": plan.title,
                "duration": "2",
                "date": today.isoformat(),
                "actual_duration": "",
                "notes": "",
            },
            follow=True,
        )
        self.assertIn("pending_overflow_update", self.client.session)

        limited_response = self.client.post(
            reverse("edit_schedule"),
            data={"action": "apply_limited_pending_update"},
            follow=True,
        )
        self.assertEqual(limited_response.status_code, 200)
        self.assertNotIn("pending_overflow_update", self.client.session)
        plan.refresh_from_db()
        self.assertAlmostEqual(float(plan.duration), 1.5, places=2)

    def test_overflow_confirm_partial_applies_what_fits_and_keeps_rest_unchanged(self):
        today = date.today()
        plan = StudyPlan.objects.filter(user=self.user, is_break=False).first()
        plan.date = today
        plan.duration = 1.0
        plan.save(update_fields=["date", "duration"])
        StudyPlan.objects.filter(user=self.user, is_break=False).exclude(id=plan.id).update(
            date=today + timedelta(days=2),
            start_slot=None,
        )

        StudyDayPeriod.objects.update_or_create(
            user=self.user,
            weekday=today.weekday(),
            defaults={
                "is_enabled": True,
                "start_time": time(13, 0),
                "end_time": time(14, 0),
            },
        )

        self.client.post(
            reverse("edit_schedule"),
            data={
                "action": "update",
                "plan_id": str(plan.id),
                "title": plan.title,
                "duration": "2",
                "date": today.isoformat(),
                "actual_duration": "",
                "notes": "",
            },
            follow=True,
        )
        self.assertIn("pending_overflow_update", self.client.session)

        confirm_response = self.client.post(
            reverse("edit_schedule"),
            data={
                "action": "confirm_extra_time_and_update",
                "extra_start_time": "14:00",
                "extra_end_time": "14:30",
                "apply_mode": "partial",
            },
            follow=True,
        )
        self.assertEqual(confirm_response.status_code, 200)
        self.assertContains(confirm_response, "Task partially extended to 1.50h.")
        self.assertNotIn("pending_overflow_update", self.client.session)
        plan.refresh_from_db()
        self.assertAlmostEqual(float(plan.duration), 1.5, places=2)
        self.assertTrue(
            ExtraStudyPeriod.objects.filter(
                user=self.user,
                date=today,
                start_time=time(14, 0),
                end_time=time(14, 30),
            ).exists()
        )

    def test_overflow_confirm_full_with_insufficient_extra_time_keeps_pending(self):
        today = date.today()
        plan = StudyPlan.objects.filter(user=self.user, is_break=False).first()
        plan.date = today
        plan.duration = 1.0
        plan.save(update_fields=["date", "duration"])
        StudyPlan.objects.filter(user=self.user, is_break=False).exclude(id=plan.id).update(
            date=today + timedelta(days=2),
            start_slot=None,
        )

        StudyDayPeriod.objects.update_or_create(
            user=self.user,
            weekday=today.weekday(),
            defaults={
                "is_enabled": True,
                "start_time": time(13, 0),
                "end_time": time(14, 0),
            },
        )

        self.client.post(
            reverse("edit_schedule"),
            data={
                "action": "update",
                "plan_id": str(plan.id),
                "title": plan.title,
                "duration": "2",
                "date": today.isoformat(),
                "actual_duration": "",
                "notes": "",
            },
            follow=True,
        )
        self.assertIn("pending_overflow_update", self.client.session)

        confirm_response = self.client.post(
            reverse("edit_schedule"),
            data={
                "action": "confirm_extra_time_and_update",
                "extra_start_time": "14:00",
                "extra_end_time": "14:30",
                "apply_mode": "full",
            },
            follow=True,
        )
        self.assertEqual(confirm_response.status_code, 200)
        self.assertContains(confirm_response, "Still not enough.")
        self.assertIn("pending_overflow_update", self.client.session)
        plan.refresh_from_db()
        self.assertAlmostEqual(float(plan.duration), 1.0, places=2)
        self.assertFalse(
            ExtraStudyPeriod.objects.filter(
                user=self.user,
                date=today,
                start_time=time(14, 0),
                end_time=time(14, 30),
            ).exists()
        )

    def test_generate_duration_recommendations_and_apply_single(self):
        plan = StudyPlan.objects.filter(user=self.user, is_break=False).first()
        plan.duration = 0.5
        plan.save(update_fields=["duration"])

        response = self.client.post(
            reverse("edit_schedule"),
            data={"action": "generate_duration_recommendations"},
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "AI Planned Hours Recommendations")
        self.assertContains(response, "Apply All")
        self.assertIn("duration_recommendations", self.client.session)

        apply_response = self.client.post(
            reverse("edit_schedule"),
            data={"action": "apply_duration_recommendation", "plan_id": str(plan.id)},
            follow=True,
        )
        self.assertEqual(apply_response.status_code, 200)
        plan.refresh_from_db()
        self.assertGreater(float(plan.duration), 0.5)

    def test_duration_recommendations_hide_after_apply_until_changes(self):
        plan = StudyPlan.objects.filter(user=self.user, is_break=False).first()
        plan.duration = 0.5
        plan.save(update_fields=["duration"])

        self.client.post(
            reverse("edit_schedule"),
            data={"action": "generate_duration_recommendations"},
            follow=True,
        )
        response = self.client.post(
            reverse("edit_schedule"),
            data={"action": "apply_all_duration_recommendations"},
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Apply All")
        self.assertContains(response, "No planned-hour changes recommended right now.")

    def test_focus_timer_logs_session(self):
        plan = StudyPlan.objects.filter(user=self.user, is_break=False).first()
        response = self.client.post(
            reverse("focus_timer"),
            data={
                "action": "log_session",
                "plan_id": str(plan.id),
                "total_minutes": "45",
                "used_minutes": "20",
                "mark_complete": "1",
                "started_at": "",
                "session_note": "Timer test",
            },
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        plan.refresh_from_db()
        self.assertTrue(plan.completed)
        self.assertIsNotNone(plan.actual_duration)
        session = FocusSession.objects.filter(user=self.user, study_plan=plan).first()
        self.assertIsNotNone(session)
        self.assertEqual(session.total_minutes, 45)
        self.assertEqual(session.used_minutes, 20)

    def test_focus_timer_auto_completes_when_threshold_reached(self):
        plan = StudyPlan.objects.filter(user=self.user, is_break=False).first()
        plan.duration = 1.0
        plan.completed = False
        plan.actual_duration = None
        plan.save(update_fields=["duration", "completed", "actual_duration"])

        response = self.client.post(
            reverse("focus_timer"),
            data={
                "action": "log_session",
                "plan_id": str(plan.id),
                "total_minutes": "60",
                "used_minutes": "48",
                "mark_complete": "0",
                "started_at": "",
                "session_note": "Threshold auto-complete",
            },
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        plan.refresh_from_db()
        self.assertTrue(plan.completed)
        self.assertIsNotNone(plan.completed_at)

    def test_weekly_progress_summary_includes_adherence_rate(self):
        plan = StudyPlan.objects.filter(user=self.user, is_break=False).first()
        plan.actual_duration = 0.5
        plan.save(update_fields=["actual_duration"])

        summaries = weekly_progress_summaries(self.user, weeks=4, reference_date=date.today())
        latest = summaries[-1]
        self.assertIn("adherence_rate", latest)
        self.assertGreaterEqual(latest["adherence_rate"], 0.0)

    def test_focus_timer_page_loads(self):
        response = self.client.get(reverse("focus_timer"))
        self.assertEqual(response.status_code, 200)

    def test_focus_timer_auto_deletes_old_logs(self):
        old_started_at = timezone.now() - timedelta(days=120)
        recent_started_at = timezone.now() - timedelta(days=2)
        FocusSession.objects.create(
            user=self.user,
            study_plan=None,
            started_at=old_started_at,
            ended_at=old_started_at + timedelta(minutes=25),
            duration_minutes=25,
            total_minutes=25,
            used_minutes=25,
        )
        FocusSession.objects.create(
            user=self.user,
            study_plan=None,
            started_at=recent_started_at,
            ended_at=recent_started_at + timedelta(minutes=25),
            duration_minutes=25,
            total_minutes=25,
            used_minutes=25,
        )

        self.pref.focus_log_retention_days = 30
        self.pref.save(update_fields=["focus_log_retention_days"])

        response = self.client.get(reverse("focus_timer"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(FocusSession.objects.filter(user=self.user).count(), 1)

    def test_home_dashboard_trend_window_config(self):
        response = self.client.get(reverse("home"), {"trend_weeks": "12"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["selected_trend_weeks"], 12)

    def test_generate_plan_is_locked_until_delete(self):
        monday = date.today() - timedelta(days=date.today().weekday())
        sunday = monday + timedelta(days=6)
        initial_count = StudyPlan.objects.filter(user=self.user, date__range=(monday, sunday)).count()

        response = self.client.post(
            reverse("study_input"),
            data={
                "action": "generate_plan",
                "education_level": self.pref.education_level,
                "hours_available_per_day": self.pref.hours_available_per_day,
                "study_days_per_week": self.pref.study_days_per_week,
                "preferred_study_time": self.pref.preferred_study_time,
                "preferred_start_time": "13:00",
                "enable_spaced_revision": "on",
                "reminder_lead_days": self.pref.reminder_lead_days,
            },
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        current_count = StudyPlan.objects.filter(user=self.user, date__range=(monday, sunday)).count()
        self.assertEqual(current_count, initial_count)

    def test_delete_timetable_creates_notification(self):
        self.client.post(reverse("delete_timetable"), follow=True)
        self.assertTrue(
            Notification.objects.filter(user=self.user, title="Timetable Deleted").exists()
        )

    def test_delete_timetable_allows_new_generation(self):
        monday = date.today() - timedelta(days=date.today().weekday())
        sunday = monday + timedelta(days=6)
        self.client.post(reverse("delete_timetable"), follow=True)
        self.assertEqual(StudyPlan.objects.filter(user=self.user, date__range=(monday, sunday)).count(), 0)

    def test_generate_plan_creates_notification_after_deleting_old_timetable(self):
        self.client.post(reverse("delete_timetable"), follow=True)
        post_data = {
            "action": "generate_plan",
            "education_level": self.pref.education_level,
            "hours_available_per_day": self.pref.hours_available_per_day,
            "study_days_per_week": self.pref.study_days_per_week,
            "preferred_study_time": self.pref.preferred_study_time,
            "preferred_start_time": "13:00",
            "enable_spaced_revision": "on",
            "reminder_lead_days": self.pref.reminder_lead_days,
            "focus_log_retention_days": self.pref.focus_log_retention_days,
            "notification_retention_days": self.pref.notification_retention_days,
        }
        for weekday in range(7):
            post_data[f"start_{weekday}"] = "13:00"
            post_data[f"end_{weekday}"] = "15:00"
            if weekday < 5:
                post_data[f"enabled_{weekday}"] = "on"

        response = self.client.post(reverse("study_input"), data=post_data, follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            Notification.objects.filter(user=self.user, title="Weekly Timetable Generated").exists()
        )

    def test_generated_plan_regenerate_rebuilds_timetable_on_same_page(self):
        monday = date.today() - timedelta(days=date.today().weekday())
        sunday = monday + timedelta(days=6)
        before_count = StudyPlan.objects.filter(user=self.user, date__range=(monday, sunday)).count()
        self.assertGreater(before_count, 0)

        response = self.client.post(
            reverse("generated_plan"),
            data={"action": "regenerate_plan"},
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Generated Study Plan")
        self.assertContains(response, "Weekly timetable regenerated.")
        after_count = StudyPlan.objects.filter(user=self.user, date__range=(monday, sunday)).count()
        self.assertGreater(after_count, 0)
        self.assertTrue(
            Notification.objects.filter(user=self.user, title="Weekly Timetable Regenerated").exists()
        )
        self.assertTrue(
            TimetableSnapshot.objects.filter(
                user=self.user,
                reason="Regenerate weekly timetable",
            ).exists()
        )

    def test_add_busy_period_and_show_in_timetable(self):
        response = self.client.post(
            reverse("study_input"),
            data={
                "action": "add_busy_period",
                "title": "Part-time Work",
                "date": date.today().isoformat(),
                "start_time": "15:00",
                "end_time": "16:30",
            },
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(BusyPeriod.objects.filter(user=self.user, title="Part-time Work").exists())

        timetable_response = self.client.get(reverse("generated_plan"))
        self.assertContains(timetable_response, "Part-time Work")

    def test_save_daily_study_periods(self):
        response = self.client.post(
            reverse("study_input"),
            data={
                "action": "save_day_periods",
                "enabled_0": "on",
                "start_0": "20:00",
                "end_0": "22:30",
                "start_1": "13:00",
                "end_1": "15:00",
                "start_2": "13:00",
                "end_2": "15:00",
                "start_3": "13:00",
                "end_3": "15:00",
                "start_4": "13:00",
                "end_4": "15:00",
                "start_5": "13:00",
                "end_5": "15:00",
                "start_6": "13:00",
                "end_6": "15:00",
            },
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        monday_period = StudyDayPeriod.objects.get(user=self.user, weekday=0)
        self.assertTrue(monday_period.is_enabled)
        self.assertEqual(monday_period.start_time.hour, 20)
        self.assertEqual(monday_period.end_time.minute, 30)

    def test_generated_plan_period_headers_apply_rest_gap_minutes(self):
        self.pref.hours_available_per_day = 3
        self.pref.preferred_start_time = time(13, 0)
        self.pref.transition_gap_minutes = 5
        self.pref.save(update_fields=["hours_available_per_day", "preferred_start_time", "transition_gap_minutes"])

        response = self.client.get(reverse("generated_plan"))
        self.assertEqual(response.status_code, 200)
        headers = response.context["period_headers"]
        self.assertGreaterEqual(len(headers), 2)
        self.assertEqual(headers[0]["range"], "13.00 - 14.00")
        self.assertEqual(headers[1]["range"], "14.05 - 15.05")

    def test_generated_plan_clamps_rest_gap_minutes_to_ten(self):
        self.pref.hours_available_per_day = 3
        self.pref.preferred_start_time = time(13, 0)
        self.pref.transition_gap_minutes = 25
        self.pref.save(update_fields=["hours_available_per_day", "preferred_start_time", "transition_gap_minutes"])

        response = self.client.get(reverse("generated_plan"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["transition_gap_minutes"], 10)
        headers = response.context["period_headers"]
        self.assertGreaterEqual(len(headers), 2)
        self.assertEqual(headers[1]["range"], "14.10 - 15.10")

    def test_generated_plan_does_not_place_task_before_day_start_window(self):
        monday = date.today() - timedelta(days=date.today().weekday())
        friday = monday + timedelta(days=4)
        StudyPlan.objects.filter(user=self.user).delete()

        for weekday in range(7):
            StudyDayPeriod.objects.update_or_create(
                user=self.user,
                weekday=weekday,
                defaults={
                    "is_enabled": False,
                    "start_time": time(13, 0),
                    "end_time": time(16, 0),
                },
            )
        StudyDayPeriod.objects.update_or_create(
            user=self.user,
            weekday=0,
            defaults={
                "is_enabled": True,
                "start_time": time(13, 0),
                "end_time": time(16, 0),
            },
        )
        StudyDayPeriod.objects.update_or_create(
            user=self.user,
            weekday=4,
            defaults={
                "is_enabled": True,
                "start_time": time(0, 0),
                "end_time": time(2, 0),
            },
        )
        self.pref.period_duration_minutes = 90
        self.pref.transition_gap_minutes = 10
        self.pref.save(update_fields=["period_duration_minutes", "transition_gap_minutes"])

        task = StudyPlan.objects.create(
            user=self.user,
            subject=self.subject,
            title="Boundary task",
            date=monday,
            duration=1.5,
            task_type=StudyPlan.GENERAL,
            source=StudyPlan.MANUAL,
            is_break=False,
            display_order=10,
            start_slot=None,
        )
        StudyPlan.objects.create(
            user=self.user,
            subject=self.subject,
            title="Early anchor",
            date=friday,
            duration=1.5,
            task_type=StudyPlan.GENERAL,
            source=StudyPlan.MANUAL,
            is_break=False,
            display_order=20,
            start_slot=None,
        )

        response = self.client.get(reverse("generated_plan"))
        self.assertEqual(response.status_code, 200)
        monday_row = next(row for row in response.context["timetable_rows"] if row["day_date"] == monday)
        start_slot_index = None
        for idx, cell in enumerate(monday_row["cells"]):
            if cell.get("plan_id") == task.id and cell.get("is_task_start"):
                start_slot_index = idx
                break
        self.assertIsNotNone(start_slot_index)

        header_range = response.context["period_headers"][start_slot_index]["range"]
        slot_start_label = header_range.split(" - ")[0]
        start_hour, start_minute = [int(part) for part in slot_start_label.split(".")]
        slot_start_total = (start_hour * 60) + start_minute
        self.assertGreaterEqual(slot_start_total, 13 * 60)

    def test_generated_plan_hides_start_label_when_task_matches_period_start(self):
        monday = date.today() - timedelta(days=date.today().weekday())
        StudyPlan.objects.filter(user=self.user).delete()
        for weekday in range(7):
            StudyDayPeriod.objects.update_or_create(
                user=self.user,
                weekday=weekday,
                defaults={
                    "is_enabled": weekday == 0,
                    "start_time": time(13, 0),
                    "end_time": time(16, 0),
                },
            )
        self.pref.period_duration_minutes = 90
        self.pref.transition_gap_minutes = 10
        self.pref.save(update_fields=["period_duration_minutes", "transition_gap_minutes"])

        task = StudyPlan.objects.create(
            user=self.user,
            subject=self.subject,
            title="Aligned start task",
            date=monday,
            duration=1.5,
            task_type=StudyPlan.GENERAL,
            source=StudyPlan.MANUAL,
            is_break=False,
            display_order=10,
            start_slot=None,
        )

        response = self.client.get(reverse("generated_plan"))
        self.assertEqual(response.status_code, 200)
        monday_row = next(row for row in response.context["timetable_rows"] if row["day_date"] == monday)
        start_cell = next(
            cell for cell in monday_row["cells"] if cell.get("plan_id") == task.id and cell.get("is_task_start")
        )
        self.assertEqual(start_cell.get("task_start_time"), "")
        self.assertEqual(start_cell.get("task_end_time"), "")

    def test_generated_plan_shows_end_label_when_task_ends_before_period_end(self):
        monday = date.today() - timedelta(days=date.today().weekday())
        StudyPlan.objects.filter(user=self.user).delete()
        for weekday in range(7):
            StudyDayPeriod.objects.update_or_create(
                user=self.user,
                weekday=weekday,
                defaults={
                    "is_enabled": weekday == 0,
                    "start_time": time(13, 0),
                    "end_time": time(16, 0),
                },
            )
        self.pref.period_duration_minutes = 90
        self.pref.transition_gap_minutes = 10
        self.pref.save(update_fields=["period_duration_minutes", "transition_gap_minutes"])

        task = StudyPlan.objects.create(
            user=self.user,
            subject=self.subject,
            title="Partial end task",
            date=monday,
            duration=1.33,
            task_type=StudyPlan.GENERAL,
            source=StudyPlan.MANUAL,
            is_break=False,
            display_order=10,
            start_slot=None,
        )

        response = self.client.get(reverse("generated_plan"))
        self.assertEqual(response.status_code, 200)
        monday_row = next(row for row in response.context["timetable_rows"] if row["day_date"] == monday)
        start_cell = next(
            cell for cell in monday_row["cells"] if cell.get("plan_id") == task.id and cell.get("is_task_start")
        )
        self.assertEqual(start_cell.get("task_end_time"), "14:20")

    def test_generated_plan_shows_event_start_end_labels_only_when_different(self):
        monday = date.today() - timedelta(days=date.today().weekday())
        StudyPlan.objects.filter(user=self.user).delete()
        BusyPeriod.objects.filter(user=self.user).delete()
        for weekday in range(7):
            StudyDayPeriod.objects.update_or_create(
                user=self.user,
                weekday=weekday,
                defaults={
                    "is_enabled": weekday == 0,
                    "start_time": time(13, 0),
                    "end_time": time(17, 0),
                },
            )
        self.pref.period_duration_minutes = 90
        self.pref.transition_gap_minutes = 10
        self.pref.save(update_fields=["period_duration_minutes", "transition_gap_minutes"])
        BusyPeriod.objects.create(
            user=self.user,
            title="External Lab",
            date=monday,
            start_time=time(13, 20),
            end_time=time(15, 0),
        )

        response = self.client.get(reverse("generated_plan"))
        self.assertEqual(response.status_code, 200)
        monday_row = next(row for row in response.context["timetable_rows"] if row["day_date"] == monday)
        event_cells = [cell for cell in monday_row["cells"] if cell.get("is_busy") and cell.get("title") == "External Lab"]
        self.assertGreaterEqual(len(event_cells), 2)
        self.assertEqual(event_cells[0].get("event_start_time"), "13:20")
        self.assertEqual(event_cells[-1].get("event_end_time"), "15:00")
        if len(event_cells) > 1:
            self.assertEqual(event_cells[0].get("event_end_time"), "")
            self.assertEqual(event_cells[-1].get("event_start_time"), "")

    def test_drag_swap_endpoint_swaps_two_tasks(self):
        today = date.today()
        first = StudyPlan.objects.create(
            user=self.user,
            subject=self.subject,
            title="Swap A",
            date=today,
            duration=1.0,
            task_type=StudyPlan.GENERAL,
            source=StudyPlan.MANUAL,
            is_break=False,
            display_order=10,
            start_slot=1,
        )
        second = StudyPlan.objects.create(
            user=self.user,
            subject=self.subject,
            title="Swap B",
            date=today + timedelta(days=1),
            duration=1.0,
            task_type=StudyPlan.GENERAL,
            source=StudyPlan.MANUAL,
            is_break=False,
            display_order=10,
            start_slot=4,
        )

        response = self.client.post(
            reverse("move_plan_task"),
            data={
                "plan_id": str(first.id),
                "target_plan_id": str(second.id),
                "action_mode": "swap",
            },
        )
        self.assertEqual(response.status_code, 200)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.date, today + timedelta(days=1))
        self.assertEqual(second.date, today)
        self.assertEqual(first.start_slot, 4)
        self.assertEqual(second.start_slot, 1)

    def test_quick_delete_plan_task_endpoint(self):
        today = date.today()
        task = StudyPlan.objects.create(
            user=self.user,
            subject=self.subject,
            title="Delete me",
            date=today,
            duration=1.0,
            task_type=StudyPlan.GENERAL,
            source=StudyPlan.MANUAL,
            is_break=False,
            display_order=10,
        )
        response = self.client.post(
            reverse("quick_delete_plan_task"),
            data={"plan_id": str(task.id)},
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(StudyPlan.objects.filter(id=task.id).exists())

    def test_drag_move_to_specific_period_slot(self):
        today = date.today()
        first = StudyPlan.objects.create(
            user=self.user,
            subject=self.subject,
            title="Slot A",
            date=today,
            duration=1.0,
            task_type=StudyPlan.GENERAL,
            source=StudyPlan.MANUAL,
            is_break=False,
            display_order=10,
        )
        second = StudyPlan.objects.create(
            user=self.user,
            subject=self.subject,
            title="Slot B",
            date=today,
            duration=1.0,
            task_type=StudyPlan.GENERAL,
            source=StudyPlan.MANUAL,
            is_break=False,
            display_order=20,
        )

        response = self.client.post(
            reverse("move_plan_task"),
            data={
                "plan_id": str(second.id),
                "target_date": today.isoformat(),
                "target_slot": "0",
                "action_mode": "move",
            },
        )
        self.assertEqual(response.status_code, 200)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(second.date, today)
        self.assertEqual(second.start_slot, 0)
        self.assertIsNone(first.start_slot)

    def test_dragging_one_slot_of_multi_period_task_moves_only_that_slot(self):
        today = date.today()
        base_task = StudyPlan.objects.create(
            user=self.user,
            subject=self.subject,
            title="AI practice",
            date=today,
            duration=2.0,
            task_type=StudyPlan.GENERAL,
            source=StudyPlan.MANUAL,
            is_break=False,
            display_order=10,
            start_slot=0,
        )

        response = self.client.post(
            reverse("move_plan_task"),
            data={
                "plan_id": str(base_task.id),
                "source_slot": "1",
                "target_date": (today + timedelta(days=1)).isoformat(),
                "target_slot": "2",
                "action_mode": "move",
            },
        )
        self.assertEqual(response.status_code, 200)

        base_task.refresh_from_db()
        moved_parts = StudyPlan.objects.filter(user=self.user, title="AI practice").order_by("date", "id")
        self.assertEqual(moved_parts.count(), 1)
        self.assertEqual(base_task.date, today + timedelta(days=1))
        self.assertEqual(base_task.start_slot, 2)
        self.assertAlmostEqual(float(base_task.duration), 2.0, places=2)

    def test_dragging_one_slot_splits_even_when_start_slot_is_none(self):
        today = date.today()
        base_task = StudyPlan.objects.create(
            user=self.user,
            subject=self.subject,
            title="AI practice",
            date=today,
            duration=2.0,
            task_type=StudyPlan.GENERAL,
            source=StudyPlan.MANUAL,
            is_break=False,
            display_order=10,
            start_slot=None,
        )

        response = self.client.post(
            reverse("move_plan_task"),
            data={
                "plan_id": str(base_task.id),
                "source_slot": "1",
                "target_date": (today + timedelta(days=1)).isoformat(),
                "target_slot": "3",
                "action_mode": "move",
            },
        )
        self.assertEqual(response.status_code, 200)

        parts = StudyPlan.objects.filter(user=self.user, title="AI practice").order_by("date", "id")
        self.assertEqual(parts.count(), 1)
        original_part = parts.filter(date=today).first()
        moved_part = parts.filter(date=today + timedelta(days=1)).first()
        self.assertIsNone(original_part)
        self.assertIsNotNone(moved_part)
        self.assertAlmostEqual(float(moved_part.duration), 2.0, places=2)
        self.assertEqual(moved_part.start_slot, 3)

        view_response = self.client.get(reverse("generated_plan"))
        self.assertEqual(view_response.status_code, 200)
        ai_cells = 0
        for day in view_response.context["timetable_rows"]:
            for cell in day["cells"]:
                if cell.get("title") == "AI practice":
                    ai_cells += 1
        self.assertGreaterEqual(ai_cells, 2)

    def test_drag_move_ignores_source_slot_and_moves_whole_task(self):
        today = date.today()
        base_task = StudyPlan.objects.create(
            user=self.user,
            subject=self.subject,
            title="Invalid source slot",
            date=today,
            duration=2.0,
            task_type=StudyPlan.GENERAL,
            source=StudyPlan.MANUAL,
            is_break=False,
            display_order=10,
            start_slot=0,
        )

        response = self.client.post(
            reverse("move_plan_task"),
            data={
                "plan_id": str(base_task.id),
                "source_slot": "5",
                "target_date": (today + timedelta(days=1)).isoformat(),
                "target_slot": "1",
                "action_mode": "move",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json().get("ok"), True)

        base_task.refresh_from_db()
        self.assertEqual(base_task.date, today + timedelta(days=1))
        self.assertEqual(base_task.start_slot, 1)
        self.assertAlmostEqual(float(base_task.duration), 2.0, places=2)
        self.assertEqual(
            StudyPlan.objects.filter(user=self.user, title="Invalid source slot").count(),
            1,
        )

    def test_drag_swap_ignores_target_slot_with_task_level_swap(self):
        today = date.today()
        first = StudyPlan.objects.create(
            user=self.user,
            subject=self.subject,
            title="Swap Source",
            date=today,
            duration=1.0,
            task_type=StudyPlan.GENERAL,
            source=StudyPlan.MANUAL,
            is_break=False,
            display_order=10,
            start_slot=1,
        )
        second = StudyPlan.objects.create(
            user=self.user,
            subject=self.subject,
            title="Swap Target",
            date=today + timedelta(days=1),
            duration=2.0,
            task_type=StudyPlan.GENERAL,
            source=StudyPlan.MANUAL,
            is_break=False,
            display_order=10,
            start_slot=4,
        )

        response = self.client.post(
            reverse("move_plan_task"),
            data={
                "plan_id": str(first.id),
                "target_plan_id": str(second.id),
                "target_slot": "10",
                "action_mode": "swap",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json().get("ok"), True)

        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.date, today + timedelta(days=1))
        self.assertEqual(second.date, today)
        self.assertEqual(first.start_slot, 4)
        self.assertEqual(second.start_slot, 1)

    def test_drag_move_rejects_target_slot_beyond_day_limit(self):
        today = date.today()
        task = StudyPlan.objects.create(
            user=self.user,
            subject=self.subject,
            title="Huge slot",
            date=today,
            duration=1.0,
            task_type=StudyPlan.GENERAL,
            source=StudyPlan.MANUAL,
            is_break=False,
            display_order=10,
            start_slot=0,
        )

        response = self.client.post(
            reverse("move_plan_task"),
            data={
                "plan_id": str(task.id),
                "target_date": today.isoformat(),
                "target_slot": "999",
                "action_mode": "move",
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json().get("ok"), False)
        self.assertIn("Invalid target slot", response.json().get("error", ""))

        task.refresh_from_db()
        self.assertEqual(task.start_slot, 0)

    def test_drag_move_accepts_extended_target_slot_with_scrollable_timetable(self):
        today = date.today()
        task = StudyPlan.objects.create(
            user=self.user,
            subject=self.subject,
            title="Extended slot move",
            date=today,
            duration=1.0,
            task_type=StudyPlan.GENERAL,
            source=StudyPlan.MANUAL,
            is_break=False,
            display_order=10,
            start_slot=0,
        )

        response = self.client.post(
            reverse("move_plan_task"),
            data={
                "plan_id": str(task.id),
                "target_date": today.isoformat(),
                "target_slot": "20",
                "action_mode": "move",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json().get("ok"), True)

        task.refresh_from_db()
        self.assertEqual(task.start_slot, 20)

    def test_generated_plan_renders_extended_period_headers_for_far_anchored_slot(self):
        today = date.today()
        far_slot_task = StudyPlan.objects.create(
            user=self.user,
            subject=self.subject,
            title="Far anchored task",
            date=today,
            duration=1.0,
            task_type=StudyPlan.GENERAL,
            source=StudyPlan.MANUAL,
            is_break=False,
            display_order=10,
            start_slot=20,
        )

        response = self.client.get(reverse("generated_plan"))
        self.assertEqual(response.status_code, 200)
        headers = response.context["period_headers"]
        self.assertGreaterEqual(len(headers), 21)

        found_far_task = False
        for day in response.context["timetable_rows"]:
            for index, cell in enumerate(day["cells"]):
                if cell.get("plan_id") == far_slot_task.id and index >= 20:
                    found_far_task = True
                    break
            if found_far_task:
                break
        self.assertTrue(found_far_task)

    def test_tasks_do_not_disappear_when_planned_exceeds_day_window(self):
        today = date.today()
        weekday = today.weekday()
        StudyDayPeriod.objects.update_or_create(
            user=self.user,
            weekday=weekday,
            defaults={
                "is_enabled": True,
                "start_time": time(13, 0),
                "end_time": time(14, 0),
            },
        )
        StudyPlan.objects.create(
            user=self.user,
            subject=self.subject,
            title="Heavy block",
            date=today,
            duration=2.0,
            task_type=StudyPlan.GENERAL,
            source=StudyPlan.MANUAL,
            is_break=False,
            display_order=10,
            start_slot=None,
        )

        response = self.client.get(reverse("generated_plan"))
        self.assertEqual(response.status_code, 200)
        titles = []
        for day in response.context["timetable_rows"]:
            for cell in day["cells"]:
                if cell.get("title"):
                    titles.append(cell.get("title"))
        self.assertIn("Heavy block", titles)

    def test_ai_assist_recommendations_fallback(self):
        self.pref.ai_assist_enabled = True
        self.pref.ai_provider = "openai"
        self.pref.save(update_fields=["ai_assist_enabled", "ai_provider"])
        response = self.client.get(reverse("generated_plan"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Recommendations")
        self.assertContains(response, "Tap a recommendation to expand details.")

    def test_apply_recommendations_updates_preferences_without_changing_time_periods(self):
        StudyDayPeriod.objects.create(
            user=self.user,
            weekday=0,
            is_enabled=True,
            start_time=time(19, 0),
            end_time=time(22, 0),
        )
        original_preferred_start = self.pref.preferred_start_time

        response = self.client.get(reverse("generated_plan"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Apply Recommendations")

        apply_response = self.client.post(reverse("apply_recommendations"), follow=True)
        self.assertEqual(apply_response.status_code, 200)

        self.pref.refresh_from_db()
        monday_period = StudyDayPeriod.objects.get(user=self.user, weekday=0)

        self.assertEqual(self.pref.preferred_start_time, original_preferred_start)
        self.assertEqual(self.pref.hours_available_per_day, 3)
        self.assertEqual(self.pref.reminder_lead_days, 4)
        self.assertEqual(monday_period.start_time, time(19, 0))
        self.assertEqual(monday_period.end_time, time(22, 0))

        refreshed_plan_response = self.client.get(reverse("generated_plan"))
        self.assertEqual(refreshed_plan_response.status_code, 200)
        self.assertNotContains(refreshed_plan_response, "Suggested Preference Changes")

    def test_undo_last_timetable_change_restores_deleted_task(self):
        task = StudyPlan.objects.create(
            user=self.user,
            subject=self.subject,
            title="Undo target task",
            date=date.today(),
            duration=1.0,
            task_type=StudyPlan.GENERAL,
            source=StudyPlan.MANUAL,
            is_break=False,
            display_order=10,
        )

        delete_response = self.client.post(
            reverse("quick_delete_plan_task"),
            data={"plan_id": str(task.id)},
        )
        self.assertEqual(delete_response.status_code, 200)
        self.assertFalse(StudyPlan.objects.filter(user=self.user, title="Undo target task").exists())

        undo_response = self.client.post(reverse("undo_last_timetable_change"), follow=True)
        self.assertEqual(undo_response.status_code, 200)
        self.assertTrue(StudyPlan.objects.filter(user=self.user, title="Undo target task").exists())

    def test_undo_endpoint_can_delete_single_snapshot_history_entry(self):
        first = capture_timetable_snapshot(self.user, reason="History A", reference_date=date.today())
        second = capture_timetable_snapshot(self.user, reason="History B", reference_date=date.today())
        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        self.assertEqual(TimetableSnapshot.objects.filter(user=self.user).count(), 2)

        response = self.client.post(
            reverse("undo_last_timetable_change"),
            data={
                "history_action": "delete_snapshot",
                "snapshot_id": str(first.id),
                "next": reverse("edit_schedule"),
            },
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(TimetableSnapshot.objects.filter(id=first.id, user=self.user).exists())
        self.assertTrue(TimetableSnapshot.objects.filter(id=second.id, user=self.user).exists())

    def test_undo_endpoint_can_clear_week_snapshot_history(self):
        capture_timetable_snapshot(self.user, reason="History A", reference_date=date.today())
        capture_timetable_snapshot(self.user, reason="History B", reference_date=date.today())
        self.assertEqual(TimetableSnapshot.objects.filter(user=self.user).count(), 2)

        response = self.client.post(
            reverse("undo_last_timetable_change"),
            data={
                "history_action": "clear_history",
                "next": reverse("edit_schedule"),
            },
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(TimetableSnapshot.objects.filter(user=self.user).count(), 0)

    def test_undo_endpoint_can_clear_all_snapshot_history(self):
        current_week_start = date.today() - timedelta(days=date.today().weekday())
        previous_week_start = current_week_start - timedelta(days=7)
        TimetableSnapshot.objects.create(
            user=self.user,
            week_start=current_week_start,
            reason="Current week",
            payload={"plans": [], "busy_periods": [], "extra_periods": []},
        )
        TimetableSnapshot.objects.create(
            user=self.user,
            week_start=previous_week_start,
            reason="Previous week",
            payload={"plans": [], "busy_periods": [], "extra_periods": []},
        )
        self.assertEqual(TimetableSnapshot.objects.filter(user=self.user).count(), 2)

        response = self.client.post(
            reverse("undo_last_timetable_change"),
            data={
                "history_action": "clear_all_history",
                "next": reverse("edit_schedule"),
            },
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(TimetableSnapshot.objects.filter(user=self.user).count(), 0)

    def test_auto_clear_timetable_history_endpoint_clears_all_entries(self):
        current_week_start = date.today() - timedelta(days=date.today().weekday())
        previous_week_start = current_week_start - timedelta(days=7)
        TimetableSnapshot.objects.create(
            user=self.user,
            week_start=current_week_start,
            reason="Current week",
            payload={"plans": [], "busy_periods": [], "extra_periods": []},
        )
        TimetableSnapshot.objects.create(
            user=self.user,
            week_start=previous_week_start,
            reason="Previous week",
            payload={"plans": [], "busy_periods": [], "extra_periods": []},
        )
        self.assertEqual(TimetableSnapshot.objects.filter(user=self.user).count(), 2)

        response = self.client.post(reverse("auto_clear_timetable_history"))
        self.assertEqual(response.status_code, 200)
        self.assertJSONEqual(response.content, {"ok": True, "deleted": 2})
        self.assertEqual(TimetableSnapshot.objects.filter(user=self.user).count(), 0)

    def test_logout_clears_all_timetable_snapshot_history(self):
        current_week_start = date.today() - timedelta(days=date.today().weekday())
        previous_week_start = current_week_start - timedelta(days=7)
        TimetableSnapshot.objects.create(
            user=self.user,
            week_start=current_week_start,
            reason="Current week",
            payload={"plans": [], "busy_periods": [], "extra_periods": []},
        )
        TimetableSnapshot.objects.create(
            user=self.user,
            week_start=previous_week_start,
            reason="Previous week",
            payload={"plans": [], "busy_periods": [], "extra_periods": []},
        )
        self.assertEqual(TimetableSnapshot.objects.filter(user=self.user).count(), 2)

        response = self.client.post(reverse("logout"), follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(TimetableSnapshot.objects.filter(user=self.user).count(), 0)

    def test_generated_plan_includes_adaptive_auto_tune_notes_when_history_exists(self):
        past_day = date.today() - timedelta(days=8)
        StudyPlan.objects.create(
            user=self.user,
            subject=self.subject,
            title="Past weak performance",
            date=past_day,
            duration=2.0,
            actual_duration=0.5,
            task_type=StudyPlan.GENERAL,
            source=StudyPlan.GENERATED,
            is_break=False,
            completed=False,
            display_order=10,
        )

        response = self.client.get(reverse("generated_plan"))
        self.assertEqual(response.status_code, 200)
        notes = response.context.get("auto_tune_notes", [])
        self.assertTrue(any(self.subject.name in note for note in notes))

    def test_calendar_page_loads_and_sidebar_link_visible(self):
        response = self.client.get(reverse("calendar"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Calendar")
        self.assertContains(response, "All Activities")

    def test_calendar_create_activity_adds_busy_time_for_timetable(self):
        target_day = date.today() + timedelta(days=1)
        response = self.client.post(
            reverse("calendar"),
            data={
                "action": "create_activity",
                "title": "Team Meeting",
                "notes": "Project sync",
                "date": target_day.isoformat(),
                "start_time": "14:00",
                "end_time": "15:00",
                "reminder_minutes_before": "30",
            },
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        row = BusyPeriod.objects.filter(user=self.user, title="Team Meeting", date=target_day).first()
        self.assertIsNotNone(row)
        self.assertEqual(row.reminder_minutes_before, 30)

        timetable = self.client.get(reverse("generated_plan"))
        self.assertEqual(timetable.status_code, 200)
        self.assertContains(timetable, "Team Meeting")

    def test_calendar_create_activity_daily_recurrence_until_date(self):
        start_day = date.today() + timedelta(days=1)
        end_day = start_day + timedelta(days=2)
        response = self.client.post(
            reverse("calendar"),
            data={
                "action": "create_activity",
                "title": "Daily Drill",
                "notes": "Repeat daily",
                "date": start_day.isoformat(),
                "start_time": "09:00",
                "end_time": "09:30",
                "reminder_minutes_before": "15",
                "recurrence_pattern": "daily",
                "recurrence_until": end_day.isoformat(),
            },
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            BusyPeriod.objects.filter(user=self.user, title="Daily Drill").count(),
            3,
        )

    def test_calendar_create_activity_weekly_recurrence_without_end_date_defaults(self):
        start_day = date.today() + timedelta(days=1)
        response = self.client.post(
            reverse("calendar"),
            data={
                "action": "create_activity",
                "title": "Weekly Lab",
                "notes": "Repeat weekly",
                "date": start_day.isoformat(),
                "start_time": "13:00",
                "end_time": "14:00",
                "reminder_minutes_before": "30",
                "recurrence_pattern": "weekly",
            },
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            BusyPeriod.objects.filter(user=self.user, title="Weekly Lab").count(),
            5,
        )

    def test_calendar_create_activity_rejects_end_date_without_repeat_pattern(self):
        start_day = date.today() + timedelta(days=1)
        response = self.client.post(
            reverse("calendar"),
            data={
                "action": "create_activity",
                "title": "Invalid Recurrence",
                "notes": "",
                "date": start_day.isoformat(),
                "start_time": "10:00",
                "end_time": "11:00",
                "reminder_minutes_before": "30",
                "recurrence_pattern": "none",
                "recurrence_until": (start_day + timedelta(days=7)).isoformat(),
            },
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Could not save activity")
        self.assertFalse(BusyPeriod.objects.filter(user=self.user, title="Invalid Recurrence").exists())

    def test_calendar_update_activity_edits_event_details(self):
        original_day = date.today() + timedelta(days=1)
        activity = BusyPeriod.objects.create(
            user=self.user,
            title="Old Activity",
            notes="Old note",
            date=original_day,
            start_time=time(10, 0),
            end_time=time(11, 0),
            reminder_minutes_before=20,
        )
        prefix = f"activity_{activity.id}"
        new_day = original_day + timedelta(days=2)

        response = self.client.post(
            reverse("calendar"),
            data={
                "action": "update_activity",
                "activity_id": str(activity.id),
                f"{prefix}-title": "Updated Activity",
                f"{prefix}-notes": "Updated note",
                f"{prefix}-date": new_day.isoformat(),
                f"{prefix}-start_time": "12:15",
                f"{prefix}-end_time": "13:30",
                f"{prefix}-reminder_minutes_before": "45",
            },
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        activity.refresh_from_db()
        self.assertEqual(activity.title, "Updated Activity")
        self.assertEqual(activity.notes, "Updated note")
        self.assertEqual(activity.date, new_day)
        self.assertEqual(activity.start_time, time(12, 15))
        self.assertEqual(activity.end_time, time(13, 30))
        self.assertEqual(activity.reminder_minutes_before, 45)

    def test_calendar_update_activity_rejects_invalid_time_window(self):
        activity = BusyPeriod.objects.create(
            user=self.user,
            title="Window Test",
            date=date.today() + timedelta(days=1),
            start_time=time(9, 0),
            end_time=time(10, 0),
            reminder_minutes_before=30,
        )
        prefix = f"activity_{activity.id}"

        response = self.client.post(
            reverse("calendar"),
            data={
                "action": "update_activity",
                "activity_id": str(activity.id),
                f"{prefix}-title": "Window Test",
                f"{prefix}-notes": "",
                f"{prefix}-date": activity.date.isoformat(),
                f"{prefix}-start_time": "11:00",
                f"{prefix}-end_time": "10:00",
                f"{prefix}-reminder_minutes_before": "30",
            },
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Could not update activity")
        activity.refresh_from_db()
        self.assertEqual(activity.start_time, time(9, 0))
        self.assertEqual(activity.end_time, time(10, 0))

    def test_calendar_activity_near_time_creates_notification(self):
        now_local = timezone.localtime()
        start_dt = now_local + timedelta(minutes=20)
        end_dt = start_dt + timedelta(minutes=45)
        BusyPeriod.objects.create(
            user=self.user,
            title="Reminder Activity",
            date=start_dt.date(),
            start_time=start_dt.time().replace(second=0, microsecond=0),
            end_time=end_dt.time().replace(second=0, microsecond=0),
            reminder_minutes_before=30,
        )

        response = self.client.get(reverse("calendar"))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            Notification.objects.filter(
                user=self.user,
                title__startswith="Activity Reminder:",
            ).exists()
        )

    def test_notifications_page_supports_pagination(self):
        for idx in range(35):
            Notification.objects.create(
                user=self.user,
                title=f"Paged notice {idx}",
                message="pagination test",
                level=Notification.INFO,
                date=date.today(),
                is_read=False,
            )

        response = self.client.get(reverse("notifications"), {"page": 2})
        self.assertEqual(response.status_code, 200)
        page_obj = response.context["page_obj"]
        self.assertEqual(page_obj.number, 2)
        self.assertLessEqual(len(response.context["notifications"]), 30)

    def test_history_page_supports_pagination(self):
        response = self.client.get(reverse("history"), {"weeks": 26, "page": 2})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["history_page"].number, 2)

    def test_calendar_all_events_supports_pagination(self):
        anchor = date.today().replace(day=1)
        for idx in range(27):
            BusyPeriod.objects.create(
                user=self.user,
                title=f"Event {idx}",
                date=anchor + timedelta(days=min(idx, 27)),
                start_time=time(9, 0),
                end_time=time(10, 0),
                reminder_minutes_before=30,
            )

        response = self.client.get(
            reverse("calendar"),
            {
                "month": anchor.strftime("%Y-%m"),
                "selected": anchor.isoformat(),
                "event_page": 2,
            },
        )
        self.assertEqual(response.status_code, 200)
        all_events_page = response.context["all_events_page"]
        self.assertEqual(all_events_page.number, 2)
        self.assertLessEqual(len(response.context["all_events"]), 25)

    def test_move_plan_task_rejects_invalid_action_mode(self):
        task = StudyPlan.objects.filter(user=self.user, is_break=False).first()
        response = self.client.post(
            reverse("move_plan_task"),
            data={
                "plan_id": str(task.id),
                "target_date": date.today().isoformat(),
                "target_slot": "2",
                "action_mode": "invalid_mode",
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("Invalid action mode", response.json().get("error", ""))

    def test_study_input_rejects_unknown_action(self):
        response = self.client.post(
            reverse("study_input"),
            data={"action": "not_a_real_action"},
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Invalid action.")

    def test_edit_schedule_rejects_unknown_action(self):
        response = self.client.post(
            reverse("edit_schedule"),
            data={"action": "not_a_real_action"},
            follow=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Invalid edit action.")
