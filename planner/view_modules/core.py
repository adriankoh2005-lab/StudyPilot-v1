import json
import calendar as pycalendar
import csv
import io
import math
import uuid
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone as dt_timezone
from types import SimpleNamespace

from django.contrib import messages
from django.contrib.auth import login, logout as auth_logout
from django.contrib.auth.decorators import login_required
from django.db import DatabaseError, IntegrityError, transaction
from django.db.models import Count, Max, Q, Sum
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET

from ..ai_assist import (
    build_preference_updates,
    describe_preference_updates,
    generate_study_recommendations,
    suggest_planned_hours,
)
from ..forms import BusyPeriodForm, CalendarActivityForm, RegisterForm, StudyPreferenceForm, SubjectForm
from ..models import (
    BusyPeriod,
    CalendarSyncSetting,
    ExtraStudyPeriod,
    FocusSession,
    Notification,
    StudyDayPeriod,
    StudyPlan,
    StudyPreference,
    Subject,
    SubjectTopic,
)
from ..services import (
    adaptive_tune_notes,
    burnout_warning_for_plans,
    capture_timetable_snapshot,
    clear_all_timetable_snapshots,
    clear_timetable_snapshots,
    cleanup_expired_notifications,
    cleanup_expired_focus_sessions,
    create_activity_notification,
    delete_timetable_snapshot,
    generate_study_plan,
    get_or_create_calendar_sync_setting,
    overdue_task_remaining_rows,
    refresh_deadline_notifications,
    refresh_activity_notifications,
    restore_latest_timetable_snapshot,
    smart_reschedule_missed_tasks,
    timetable_snapshot_count,
    timetable_snapshot_history,
    week_window,
    weekly_completion_streak,
    weekly_progress_summaries,
)
from .pdf_timetable import PDF_EXPORT_AVAILABLE, render_week_timetable_pdf

TRANSITION_CELL_LABEL = "Transition"


def _ics_escape(value):
    if value is None:
        return ""
    return str(value).replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")


def _unfold_ics_lines(raw_text):
    lines = str(raw_text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    unfolded = []
    for line in lines:
        if not line:
            continue
        if line.startswith((" ", "\t")) and unfolded:
            unfolded[-1] = f"{unfolded[-1]}{line[1:]}"
        else:
            unfolded.append(line)
    return unfolded


def _parse_ics_datetime_value(key, raw_value):
    key_upper = str(key or "").upper()
    value = str(raw_value or "").strip()
    if not value:
        return None

    if "VALUE=DATE" in key_upper and "T" not in value:
        parsed = datetime.strptime(value[:8], "%Y%m%d")
        return parsed

    is_utc = value.endswith("Z")
    if is_utc:
        value = value[:-1]

    for fmt in ("%Y%m%dT%H%M%S", "%Y%m%dT%H%M"):
        try:
            parsed = datetime.strptime(value, fmt)
            if is_utc and timezone.is_naive(parsed):
                parsed = timezone.make_aware(parsed, dt_timezone.utc)
                parsed = timezone.localtime(parsed, timezone.get_current_timezone())
                parsed = parsed.replace(tzinfo=None)
            return parsed
        except ValueError:
            continue
    return None


def _parse_ics_events(raw_text):
    events = []
    current = None

    for line in _unfold_ics_lines(raw_text):
        upper = line.upper()
        if upper == "BEGIN:VEVENT":
            current = {}
            continue
        if upper == "END:VEVENT":
            if current:
                start_key = next((key for key in current.keys() if key.startswith("DTSTART")), None)
                end_key = next((key for key in current.keys() if key.startswith("DTEND")), None)
                summary_key = next((key for key in current.keys() if key.startswith("SUMMARY")), None)
                start_dt = _parse_ics_datetime_value(start_key, current.get(start_key)) if start_key else None
                end_dt = _parse_ics_datetime_value(end_key, current.get(end_key)) if end_key else None
                title = str(current.get(summary_key, "External calendar"))[:100] if summary_key else "External calendar"
                if start_dt and end_dt and end_dt > start_dt:
                    events.append({"title": title or "External calendar", "start": start_dt, "end": end_dt})
            current = None
            continue
        if current is None or ":" not in line:
            continue
        key, value = line.split(":", 1)
        current[key.strip().upper()] = value.strip()

    return events


def _split_event_into_busy_rows(title, start_dt, end_dt):
    rows = []
    current_day = start_dt.date()
    final_day = end_dt.date()

    while current_day <= final_day:
        day_start = datetime.combine(current_day, time.min)
        day_end = day_start + timedelta(days=1)
        segment_start = max(start_dt, day_start)
        segment_end = min(end_dt, day_end)
        if segment_end > segment_start:
            start_value = segment_start.time().replace(second=0, microsecond=0)
            end_value = segment_end.time().replace(second=0, microsecond=0)
            if segment_end == day_end:
                end_value = time(23, 59)
            if start_value < end_value:
                rows.append(
                    {
                        "title": str(title or "External calendar")[:100],
                        "date": current_day,
                        "start_time": start_value,
                        "end_time": end_value,
                    }
                )
        current_day += timedelta(days=1)

    return rows


def _import_busy_periods_from_ics(user, uploaded_file):
    if not uploaded_file:
        return {"imported": 0, "skipped": 0, "events": 0}

    raw = uploaded_file.read()
    if isinstance(raw, bytes):
        text = raw.decode("utf-8", errors="ignore")
    else:
        text = str(raw)

    events = _parse_ics_events(text)
    if not events:
        return {"imported": 0, "skipped": 0, "events": 0}

    candidate_rows = []
    for event in events:
        candidate_rows.extend(
            _split_event_into_busy_rows(event.get("title"), event.get("start"), event.get("end"))
        )

    if not candidate_rows:
        return {"imported": 0, "skipped": len(events), "events": len(events)}

    min_day = min(row["date"] for row in candidate_rows)
    max_day = max(row["date"] for row in candidate_rows)
    existing_keys = {
        (
            row.date.isoformat(),
            row.start_time.strftime("%H:%M:%S"),
            row.end_time.strftime("%H:%M:%S"),
            row.title.strip().lower(),
        )
        for row in BusyPeriod.objects.filter(user=user, date__range=(min_day, max_day))
    }

    to_create = []
    skipped = 0
    seen_in_batch = set()
    for row in candidate_rows:
        key = (
            row["date"].isoformat(),
            row["start_time"].strftime("%H:%M:%S"),
            row["end_time"].strftime("%H:%M:%S"),
            row["title"].strip().lower(),
        )
        if key in existing_keys or key in seen_in_batch:
            skipped += 1
            continue
        seen_in_batch.add(key)
        to_create.append(
            BusyPeriod(
                user=user,
                title=row["title"],
                notes="Imported from calendar ICS",
                date=row["date"],
                start_time=row["start_time"],
                end_time=row["end_time"],
            )
        )

    if to_create:
        BusyPeriod.objects.bulk_create(to_create)

    sync_setting = get_or_create_calendar_sync_setting(user)
    sync_setting.last_imported_at = timezone.now()
    sync_setting.last_imported_events = len(to_create)
    sync_setting.save(update_fields=["last_imported_at", "last_imported_events", "updated_at"])

    return {"imported": len(to_create), "skipped": skipped, "events": len(events)}


def _build_timetable_ics_content(user, start_date, end_date):
    preference, _ = StudyPreference.objects.get_or_create(user=user)
    day_period_rows = _get_or_create_day_periods(user, preference)
    enabled_period_map = {row.weekday: row for row in day_period_rows if row.is_enabled}

    base_hour_map = {
        StudyPreference.MORNING: 8,
        StudyPreference.AFTERNOON: 13,
        StudyPreference.NIGHT: 19,
    }
    fallback_start_hour = base_hour_map.get(preference.preferred_study_time, 13)
    start_time_value = preference.preferred_start_time or time(hour=fallback_start_hour)
    base_minutes = (start_time_value.hour * 60) + start_time_value.minute

    plans = (
        StudyPlan.objects.filter(
            user=user,
            date__range=(start_date, end_date),
            is_break=False,
        )
        .select_related("subject")
        .order_by("date", "display_order", "id")
    )

    now_utc = timezone.now().strftime("%Y%m%dT%H%M%SZ")
    transition_gap_minutes = min(10, max(0, int(getattr(preference, "transition_gap_minutes", 5) or 0)))
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//StudyPilot AI//Study Timetable//EN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
    ]

    next_minute_by_day = {}
    for plan in plans:
        row = enabled_period_map.get(plan.date.weekday())
        day_base_minutes = base_minutes
        if row:
            day_base_minutes = (row.start_time.hour * 60) + row.start_time.minute

        start_minute = next_minute_by_day.get(plan.date, day_base_minutes)
        duration_minutes = max(15, int(float(plan.duration) * 60))
        end_minute = start_minute + duration_minutes
        next_minute_by_day[plan.date] = end_minute + transition_gap_minutes

        start_dt = datetime.combine(plan.date, time.min) + timedelta(minutes=start_minute)
        end_dt = datetime.combine(plan.date, time.min) + timedelta(minutes=end_minute)
        summary = _ics_escape(plan.title)
        subject_name = plan.subject.name if plan.subject else "General"
        description = _ics_escape(f"Subject: {subject_name}\nDuration: {plan.duration}h\nSource: {plan.source}")

        lines.extend(
            [
                "BEGIN:VEVENT",
                f"UID:plan-{plan.id}-user-{user.id}@studypilot.local",
                f"DTSTAMP:{now_utc}",
                f"DTSTART:{start_dt.strftime('%Y%m%dT%H%M%S')}",
                f"DTEND:{end_dt.strftime('%Y%m%dT%H%M%S')}",
                f"SUMMARY:{summary}",
                f"DESCRIPTION:{description}",
                "END:VEVENT",
            ]
        )

    lines.append("END:VCALENDAR")
    return "\r\n".join(lines) + "\r\n"


def _calendar_month_rows(month_anchor):
    cal = pycalendar.Calendar(firstweekday=6)  # Sunday-first view.
    return cal.monthdatescalendar(month_anchor.year, month_anchor.month)


def _mini_calendar_payload_for_user(user, year=None, month=None):
    now_local = timezone.localtime()
    try:
        year_value = int(year) if year is not None else now_local.year
    except (TypeError, ValueError):
        year_value = now_local.year
    try:
        month_value = int(month) if month is not None else now_local.month
    except (TypeError, ValueError):
        month_value = now_local.month
    if month_value < 1 or month_value > 12:
        month_value = now_local.month
    year_value = max(1970, min(2100, year_value))

    month_start = date(year_value, month_value, 1)
    next_month = (month_start + timedelta(days=32)).replace(day=1)
    month_end = next_month - timedelta(days=1)

    rows = BusyPeriod.objects.filter(
        user=user,
        date__range=(month_start, month_end),
    ).order_by("date", "start_time", "id")

    events_by_date = {}
    event_days = set()
    for row in rows:
        iso_day = row.date.isoformat()
        event_days.add(row.date.day)
        events_by_date.setdefault(iso_day, []).append(
            {
                "title": row.title,
                "start_at": row.start_time.strftime("%H:%M"),
                "end_at": row.end_time.strftime("%H:%M"),
                "description": row.notes or "",
            }
        )

    return {
        "mini_calendar_year": year_value,
        "mini_calendar_month": month_value,
        "mini_calendar_month_label": month_start.strftime("%B, %Y"),
        "mini_calendar_weeks": pycalendar.Calendar(firstweekday=6).monthdayscalendar(year_value, month_value),
        "mini_calendar_event_days": sorted(event_days),
        "mini_calendar_events_by_date": events_by_date,
        "mini_calendar_today_day": (
            now_local.day if (now_local.year == year_value and now_local.month == month_value) else 0
        ),
    }


def _build_course_tips(subjects, preference, day_periods=None, reference_date=None):
    reference_date = reference_date or date.today()
    time_label = dict(StudyPreference.STUDY_TIME_CHOICES).get(
        preference.preferred_study_time,
        "Afternoon",
    )

    def _format_minutes(value):
        return f"{value // 60:02d}.{value % 60:02d}"

    enabled_windows = []
    for row in day_periods or []:
        if not row.is_enabled:
            continue
        start_mins = (row.start_time.hour * 60) + row.start_time.minute
        end_mins = (row.end_time.hour * 60) + row.end_time.minute
        if end_mins <= start_mins:
            end_mins = min((23 * 60) + 59, start_mins + 60)
        enabled_windows.append(
            {
                "weekday_order": int(row.weekday),
                "day": row.get_weekday_display(),
                "start_mins": start_mins,
                "end_mins": end_mins,
                "range": f"{row.start_time.strftime('%H.%M')}-{row.end_time.strftime('%H.%M')}",
            }
        )

    if not enabled_windows:
        fallback_start = preference.preferred_start_time or time(13, 0)
        fallback_end = _default_end_time(fallback_start, float(preference.hours_available_per_day))
        start_mins = (fallback_start.hour * 60) + fallback_start.minute
        end_mins = (fallback_end.hour * 60) + fallback_end.minute
        enabled_windows.append(
            {
                "weekday_order": 7,
                "day": "Study period",
                "start_mins": start_mins,
                "end_mins": end_mins,
                "range": f"{fallback_start.strftime('%H.%M')}-{fallback_end.strftime('%H.%M')}",
            }
        )

    enabled_windows.sort(key=lambda row: (row["start_mins"], row["weekday_order"]))

    def _subject_priority(subject):
        deadlines = [d for d in [subject.assignment_deadline, subject.exam_date] if d]
        if not deadlines:
            return (2, 999, -int(subject.difficulty), subject.name.lower())
        deltas = sorted((d - reference_date).days for d in deadlines)
        if deltas and deltas[0] < 0:
            return (0, deltas[0], -int(subject.difficulty), subject.name.lower())
        return (1, deltas[0], -int(subject.difficulty), subject.name.lower())

    assignments = {}
    window_load = defaultdict(int)
    for subject in sorted(subjects, key=_subject_priority):
        urgent = False
        if subject.assignment_deadline and 0 <= (subject.assignment_deadline - reference_date).days <= 5:
            urgent = True
        if subject.exam_date and 0 <= (subject.exam_date - reference_date).days <= 10:
            urgent = True

        indices = list(range(len(enabled_windows)))
        if urgent or subject.difficulty >= 4:
            indices.sort(key=lambda idx: (enabled_windows[idx]["start_mins"], window_load[idx], idx))
        else:
            indices.sort(key=lambda idx: (window_load[idx], enabled_windows[idx]["start_mins"], idx))

        selected = indices[0]
        slot_pos = window_load[selected]
        assignments[subject.id] = (selected, slot_pos)
        window_load[selected] += 1

    tips = []
    for subject in sorted(subjects, key=lambda row: row.name.lower()):
        reason = "steady revision is likely enough."
        urgent = False
        if subject.assignment_deadline and 0 <= (subject.assignment_deadline - reference_date).days <= 5:
            reason = f"assignment pressure is likely before {subject.assignment_deadline}."
            urgent = True
        if subject.exam_date and 0 <= (subject.exam_date - reference_date).days <= 10:
            reason = f"exam pressure is likely before {subject.exam_date}."
            urgent = True
        if subject.difficulty >= 4 and reason == "steady revision is likely enough.":
            reason = "higher difficulty suggests longer deep-work blocks."

        window_idx, slot_pos = assignments.get(subject.id, (0, 0))
        window = enabled_windows[window_idx]
        latest_start = max(window["start_mins"], window["end_mins"] - 30)
        if urgent:
            base_offset = 0
        elif subject.difficulty >= 4:
            base_offset = 15
        elif subject.difficulty == 3:
            base_offset = 30
        else:
            base_offset = 45
        offset = base_offset + ((slot_pos % 3) * 15)
        suggested_minutes = min(window["start_mins"] + offset, latest_start)
        suggested_start = _format_minutes(suggested_minutes)

        if len(enabled_windows) > 1:
            lead_text = f"suggested around {suggested_start} on {window['day']} (window {window['range']})"
        else:
            lead_text = f"suggested around {suggested_start} (window {window['range']}, {time_label.lower()})"
        tips.append(f"{subject.name}: {lead_text}; {reason}")
    return tips


def _build_recommendation_summary(user, plans, burnout_info):
    upcoming_deadline_count = 0
    high_difficulty_subject_count = 0
    overdue_count = 0
    today_value = date.today()
    for subject in Subject.objects.filter(user=user):
        if subject.difficulty >= 4:
            high_difficulty_subject_count += 1
        due_dates = [d for d in [subject.assignment_deadline, subject.exam_date] if d]
        if not due_dates:
            continue
        nearest = min(due_dates)
        if nearest < today_value:
            overdue_count += 1
        elif nearest <= today_value + timedelta(days=14):
            upcoming_deadline_count += 1

    study_task_count = len([p for p in plans if not p.is_break])
    completed_task_count = len([p for p in plans if not p.is_break and p.completed])
    completion_rate = round((completed_task_count / study_task_count) * 100, 1) if study_task_count else 0
    total_hours = round(sum(float(p.duration) for p in plans if not p.is_break), 2)
    actual_hours = round(
        sum(
            float(p.actual_duration)
            if p.actual_duration is not None
            else (float(p.duration) if p.completed else 0.0)
            for p in plans
            if not p.is_break
        ),
        2,
    )
    adherence_rate = round(min((actual_hours / total_hours) * 100, 100.0), 1) if total_hours else 0
    return {
        "completion_rate": completion_rate,
        "adherence_rate": adherence_rate,
        "total_hours": total_hours,
        "actual_hours": actual_hours,
        "overdue_count": overdue_count,
        "upcoming_deadline_count": upcoming_deadline_count,
        "high_difficulty_subject_count": high_difficulty_subject_count,
        "burnout_warning": burnout_info.get("show_warning", False),
    }


def _recommendation_fingerprint(summary):
    return json.dumps(summary, sort_keys=True, separators=(",", ":"))


def _recommendation_visibility_fingerprint(user, plans, burnout_info):
    base_summary = _build_recommendation_summary(user, plans, burnout_info)
    plan_signature = [
        {
            "id": int(plan.id),
            "date": plan.date.isoformat(),
            "duration": float(plan.duration),
            "completed": bool(plan.completed),
            "is_break": bool(plan.is_break),
            "subject_id": int(plan.subject_id) if plan.subject_id else 0,
        }
        for plan in plans
    ]
    payload = {"base_summary": base_summary, "plan_signature": plan_signature}
    return _recommendation_fingerprint(payload)


def _build_timetable_profile(plans, day_window_minutes, monday):
    grouped = defaultdict(list)
    for plan in plans:
        grouped[plan.date].append(plan)

    day_breakdown = []
    utilization_values = []
    heavy_day_count = 0
    empty_enabled_day_count = 0
    peak_study_hours = 0.0
    peak_day_label = ""

    for offset in range(7):
        day_value = monday + timedelta(days=offset)
        day_plans = grouped.get(day_value, [])
        meta = day_window_minutes.get(day_value, {"enabled": False, "start": 0, "end": 0, "label": "-"})

        study_hours = round(sum(float(row.duration) for row in day_plans if not row.is_break), 2)
        break_hours = round(sum(float(row.duration) for row in day_plans if row.is_break), 2)
        task_count = len([row for row in day_plans if not row.is_break])
        window_hours = 0.0
        utilization = 0.0

        if meta["enabled"]:
            window_minutes = max(60, meta["end"] - meta["start"])
            window_hours = round(window_minutes / 60, 2)
            total_scheduled = study_hours + break_hours
            utilization = round((total_scheduled / window_hours) * 100, 1) if window_hours > 0 else 0.0
            utilization_values.append(utilization)
            if utilization >= 85:
                heavy_day_count += 1
            if task_count == 0:
                empty_enabled_day_count += 1

        if study_hours > peak_study_hours:
            peak_study_hours = study_hours
            peak_day_label = day_value.strftime("%A")

        day_breakdown.append(
            {
                "day": day_value.strftime("%A"),
                "window": meta["label"],
                "enabled": bool(meta["enabled"]),
                "study_hours": study_hours,
                "break_hours": break_hours,
                "task_count": task_count,
                "window_utilization_pct": utilization,
            }
        )

    avg_utilization = round(sum(utilization_values) / len(utilization_values), 1) if utilization_values else 0.0
    return {
        "avg_window_utilization_pct": avg_utilization,
        "heavy_day_count": heavy_day_count,
        "empty_enabled_day_count": empty_enabled_day_count,
        "peak_day_label": peak_day_label,
        "peak_day_study_hours": round(peak_study_hours, 2),
        "day_breakdown": day_breakdown,
    }


def _build_recommendation_items(recommendations, summary):
    completion_rate = float(summary.get("completion_rate", 0))
    overdue_count = int(summary.get("overdue_count", 0))
    upcoming_count = int(summary.get("upcoming_deadline_count", 0))
    avg_utilization = float(summary.get("avg_window_utilization_pct", 0))
    heavy_day_count = int(summary.get("heavy_day_count", 0))
    peak_day_label = summary.get("peak_day_label") or "this week"
    peak_day_hours = float(summary.get("peak_day_study_hours", 0))

    def _headline_for_recommendation(text, index):
        lowered = text.lower()
        keyword_map = [
            (("completion", "momentum", "consisten"), "Protect Completion Momentum"),
            (("underused", "utilization", "window"), "Use More Study Window Capacity"),
            (("workload", "concentrat", "redistribut", "balance"), "Balance Weekly Workload"),
            (("high-difficulty", "deep-work", "harder subjects"), "Prioritize Deep-Work Subjects"),
            (("focus", "actual vs planned", "actual-vs-planned"), "Improve Focus Tracking"),
            (("overdue", "deadline"), "Recover Deadline Pressure"),
            (("burnout", "recovery"), "Reduce Burnout Risk"),
        ]
        for keywords, headline in keyword_map:
            if any(keyword in lowered for keyword in keywords):
                return headline
        return f"Recommendation {index}"

    items = []
    for index, text in enumerate(recommendations, start=1):
        cleaned = str(text).strip()
        if not cleaned:
            continue
        title = _headline_for_recommendation(cleaned, index)
        signal_line = (
            f"Completion {completion_rate:.1f}%, overdue tasks {overdue_count}, "
            f"upcoming deadlines {upcoming_count}, avg window utilization {avg_utilization:.1f}%."
        )

        lowered = cleaned.lower()
        if "overdue" in lowered or "deadline" in lowered:
            action_line = (
                "Reserve a fixed 30-45 minute slot in your earliest daily window for due-date work."
            )
        elif "burnout" in lowered or "recovery" in lowered:
            action_line = (
                "Insert one low-intensity revision block after your longest deep-work session."
            )
        elif "load" in lowered or "redistribute" in lowered or "balance" in lowered:
            action_line = (
                f"Shift one task from {peak_day_label} ({peak_day_hours:.1f}h planned) to a lighter day."
            )
        elif "track" in lowered or "actual-vs-planned" in lowered or "focus" in lowered:
            action_line = (
                "Log every focus session and review variance at week end before regenerating plan."
            )
        else:
            action_line = (
                f"Apply this change first on heavy days ({heavy_day_count}) and review after 3 days."
            )

        items.append(
            {
                "id": f"rec-{index}",
                "title": title,
                "summary": cleaned,
                "signals": signal_line,
                "action": action_line,
                "detail": f"{cleaned} Current signals: {signal_line} Suggested execution: {action_line}",
            }
        )

    return items


def _build_duration_task_rows(plans, reference_date=None):
    reference_date = reference_date or date.today()
    rows = []
    for plan in plans:
        if plan.is_break:
            continue
        subject = plan.subject
        due_dates = []
        if subject:
            due_dates = [d for d in [subject.assignment_deadline, subject.exam_date] if d]
        nearest_due = min(due_dates) if due_dates else None
        rows.append(
            {
                "plan_id": int(plan.id),
                "title": plan.title,
                "task_type": plan.task_type,
                "current_hours": float(plan.duration),
                "difficulty": int(subject.difficulty) if subject else 3,
                "subject_name": subject.name if subject else "General",
                "days_to_deadline": (nearest_due - reference_date).days if nearest_due else None,
            }
        )
    return rows


def _duration_recommendation_fingerprint(plans):
    payload = [
        {
            "id": int(plan.id),
            "duration": float(plan.duration),
            "actual": float(plan.actual_duration) if plan.actual_duration is not None else None,
            "completed": bool(plan.completed),
            "date": plan.date.isoformat(),
        }
        for plan in plans
        if not plan.is_break
    ]
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def _is_duration_recommendation_actionable(plan, suggested_hours):
    try:
        current = float(plan.duration)
        suggested = float(suggested_hours)
    except (TypeError, ValueError):
        return False
    return abs(current - suggested) >= 0.24


def _default_end_time(start_time_value, hours):
    start_minutes = (start_time_value.hour * 60) + start_time_value.minute
    duration_minutes = max(60, int(hours * 60))
    end_minutes = min((23 * 60) + 59, start_minutes + duration_minutes)
    if end_minutes <= start_minutes:
        end_minutes = min((23 * 60) + 59, start_minutes + 60)
    return time(hour=end_minutes // 60, minute=end_minutes % 60)


def _get_or_create_day_periods(user, preference):
    existing = {
        row.weekday: row
        for row in StudyDayPeriod.objects.filter(user=user)
    }
    default_start = preference.preferred_start_time or time(13, 0)
    default_span_hours = max(1.0, min(float(preference.hours_available_per_day), 6.0))
    created = []
    for weekday in range(7):
        if weekday in existing:
            continue
        row = StudyDayPeriod(
            user=user,
            weekday=weekday,
            is_enabled=weekday < int(preference.study_days_per_week),
            start_time=default_start,
            end_time=_default_end_time(default_start, default_span_hours),
        )
        created.append(row)
    if created:
        StudyDayPeriod.objects.bulk_create(created)

    return list(StudyDayPeriod.objects.filter(user=user).order_by("weekday"))


def _time_to_minutes(value):
    return (value.hour * 60) + value.minute


def _merge_intervals(intervals):
    cleaned = sorted((max(0, start), min((24 * 60), end)) for start, end in intervals if end > start)
    if not cleaned:
        return []

    merged = [cleaned[0]]
    for start, end in cleaned[1:]:
        last_start, last_end = merged[-1]
        if start <= last_end:
            merged[-1] = (last_start, max(last_end, end))
        else:
            merged.append((start, end))
    return merged


def _subtract_intervals(intervals, blockers):
    remaining = list(intervals)
    for block_start, block_end in blockers:
        next_remaining = []
        for start, end in remaining:
            if block_end <= start or block_start >= end:
                next_remaining.append((start, end))
                continue
            if block_start > start:
                next_remaining.append((start, block_start))
            if block_end < end:
                next_remaining.append((block_end, end))
        remaining = next_remaining
        if not remaining:
            break
    return remaining


def _resolve_day_availability_intervals(
    user,
    preference,
    day_value,
    include_extra=True,
    extra_interval=None,
):
    period = StudyDayPeriod.objects.filter(user=user, weekday=day_value.weekday()).first()
    intervals = []
    if period and period.is_enabled:
        intervals.append((_time_to_minutes(period.start_time), _time_to_minutes(period.end_time)))
    elif period is None and day_value.weekday() < int(preference.study_days_per_week):
        fallback_start = preference.preferred_start_time or time(13, 0)
        fallback_end = _default_end_time(fallback_start, float(preference.hours_available_per_day))
        intervals.append((_time_to_minutes(fallback_start), _time_to_minutes(fallback_end)))

    if include_extra:
        for row in ExtraStudyPeriod.objects.filter(user=user, date=day_value):
            intervals.append((_time_to_minutes(row.start_time), _time_to_minutes(row.end_time)))
    if extra_interval:
        intervals.append(extra_interval)

    return _merge_intervals(intervals)


def _available_day_capacity_minutes(
    user,
    preference,
    day_value,
    include_extra=True,
    extra_interval=None,
):
    availability = _resolve_day_availability_intervals(
        user,
        preference,
        day_value,
        include_extra=include_extra,
        extra_interval=extra_interval,
    )
    if not availability:
        return 0

    busy_intervals = _merge_intervals(
        [
            (_time_to_minutes(row.start_time), _time_to_minutes(row.end_time))
            for row in BusyPeriod.objects.filter(user=user, date=day_value)
        ]
    )
    free_intervals = _subtract_intervals(availability, busy_intervals)
    return sum(max(0, end - start) for start, end in free_intervals)


def _planned_minutes_for_day(user, day_value, override_plan_id=None, override_duration=None):
    total = 0.0
    for row in StudyPlan.objects.filter(user=user, date=day_value, is_break=False):
        if override_plan_id and row.id == override_plan_id and override_duration is not None:
            total += float(override_duration) * 60
        else:
            total += float(row.duration) * 60
    return int(round(total))


def _next_display_order(user, day_value, exclude_plan_id=None):
    query = StudyPlan.objects.filter(user=user, date=day_value)
    if exclude_plan_id:
        query = query.exclude(id=exclude_plan_id)
    max_order = query.aggregate(max_order=Max("display_order")).get("max_order") or 0
    return int(max_order) + 10


def _normalize_day_display_order(user, day_value):
    rows = list(
        StudyPlan.objects.filter(user=user, date=day_value).order_by("display_order", "id")
    )
    changed = []
    for index, row in enumerate(rows, start=1):
        target = index * 10
        if int(row.display_order or 0) != target:
            row.display_order = target
            changed.append(row)
    if changed:
        StudyPlan.objects.bulk_update(changed, ["display_order"])


def _overflow_minutes_for_plan_update(
    user,
    preference,
    plan,
    target_date,
    target_duration,
    proposed_extra_interval=None,
):
    planned_minutes = _planned_minutes_for_day(
        user,
        target_date,
        override_plan_id=plan.id,
        override_duration=target_duration,
    )
    capacity_minutes = _available_day_capacity_minutes(
        user,
        preference,
        target_date,
        include_extra=True,
        extra_interval=proposed_extra_interval,
    )
    return max(0, planned_minutes - capacity_minutes)


def _minutes_to_hhmm(total_minutes):
    total_minutes = int(max(0, total_minutes))
    hours = total_minutes // 60
    minutes = total_minutes % 60
    return f"{hours:02d}:{minutes:02d}"


def _interval_label(interval):
    start, end = interval
    return f"{_minutes_to_hhmm(start)}-{_minutes_to_hhmm(end)}"


def _interval_list_label(intervals, max_items=3):
    if not intervals:
        return "none"
    labels = [_interval_label(item) for item in intervals[:max_items]]
    hidden_count = max(0, len(intervals) - max_items)
    if hidden_count:
        labels.append(f"+{hidden_count} more")
    return ", ".join(labels)


def _day_free_interval_metrics(user, preference, day_value, include_extra=True, extra_interval=None):
    availability = _resolve_day_availability_intervals(
        user,
        preference,
        day_value,
        include_extra=include_extra,
        extra_interval=extra_interval,
    )
    busy_intervals = _merge_intervals(
        [
            (_time_to_minutes(row.start_time), _time_to_minutes(row.end_time))
            for row in BusyPeriod.objects.filter(user=user, date=day_value)
        ]
    )
    free_intervals = _subtract_intervals(availability, busy_intervals)
    total_free_minutes = sum(max(0, end - start) for start, end in free_intervals)
    longest_free_minutes = max((max(0, end - start) for start, end in free_intervals), default=0)
    return {
        "availability_intervals": availability,
        "busy_intervals": busy_intervals,
        "free_intervals": free_intervals,
        "total_free_minutes": int(total_free_minutes),
        "longest_free_minutes": int(longest_free_minutes),
    }


def _suggest_move_targets_for_task(
    user,
    preference,
    plan,
    requested_hours,
    target_date,
    limit=3,
    horizon_days=14,
):
    requested_minutes = max(1, int(round(float(requested_hours) * 60)))
    horizon_days = max(1, int(horizon_days))
    limit = max(1, int(limit))

    today_value = date.today()
    candidates = []
    for offset in range(horizon_days + 1):
        day_value = today_value + timedelta(days=offset)
        if day_value == target_date:
            continue

        day_metrics = _day_free_interval_metrics(user, preference, day_value, include_extra=True)
        other_planned_minutes = _planned_minutes_for_day(
            user,
            day_value,
            override_plan_id=plan.id if plan.date == day_value else None,
            override_duration=0 if plan.date == day_value else None,
        )
        remaining_after_other_tasks = max(0, day_metrics["total_free_minutes"] - other_planned_minutes)
        overflow_minutes = max(0, requested_minutes - remaining_after_other_tasks)
        fit = overflow_minutes <= 0

        if day_metrics["total_free_minutes"] <= 0 and not fit:
            continue

        candidates.append(
            {
                "date": day_value.isoformat(),
                "weekday": day_value.strftime("%A"),
                "fit": fit,
                "requested_hours": round(requested_minutes / 60, 2),
                "remaining_hours_after_other_tasks": round(remaining_after_other_tasks / 60, 2),
                "extra_needed_hours": round(overflow_minutes / 60, 2),
                "free_windows": _interval_list_label(day_metrics["free_intervals"], max_items=3),
            }
        )

    if not candidates:
        return []

    fitted = [row for row in candidates if row["fit"]]
    if fitted:
        fitted.sort(key=lambda row: row["date"])
        return fitted[:limit]

    candidates.sort(key=lambda row: (row["extra_needed_hours"], row["date"]))
    return candidates[:limit]


def _build_plan_update_safety_report(
    user,
    preference,
    plan,
    target_date,
    target_duration,
    actual_duration=None,
):
    requested_minutes = max(1, int(round(float(target_duration) * 60)))
    day_metrics = _day_free_interval_metrics(user, preference, target_date, include_extra=True)
    other_planned_minutes = _planned_minutes_for_day(
        user,
        target_date,
        override_plan_id=plan.id,
        override_duration=0,
    )
    remaining_after_other_tasks = max(0, day_metrics["total_free_minutes"] - other_planned_minutes)
    overflow_minutes = max(0, requested_minutes - remaining_after_other_tasks)
    blocking = []
    warnings = []

    if not day_metrics["availability_intervals"]:
        blocking.append("No study period is configured for this day.")

    if day_metrics["availability_intervals"] and day_metrics["total_free_minutes"] <= 0:
        blocking.append(
            (
                "Busy activities block all available study windows for this day. "
                f"Study windows: {_interval_list_label(day_metrics['availability_intervals'])}. "
                f"Busy windows: {_interval_list_label(day_metrics['busy_intervals'])}."
            )
        )

    if overflow_minutes > 0:
        blocking.append(
            (
                f"Not enough free time: need {overflow_minutes / 60:.2f} more hour(s) "
                f"after accounting for other tasks on {target_date.isoformat()}."
            )
        )

    if day_metrics["longest_free_minutes"] > 0 and requested_minutes > day_metrics["longest_free_minutes"]:
        warnings.append(
            (
                "Longest continuous free window is "
                f"{day_metrics['longest_free_minutes'] / 60:.2f}h, but this task requests "
                f"{requested_minutes / 60:.2f}h. It may need splitting across periods."
            )
        )

    if target_date < date.today():
        warnings.append("Task is scheduled in the past. Completion/adherence may look inconsistent.")

    if actual_duration is not None and float(actual_duration) > float(target_duration):
        warnings.append(
            "Actual hours are higher than planned hours. Consider increasing planned hours for consistency."
        )

    suggestions = []
    if blocking:
        suggestions = _suggest_move_targets_for_task(
            user,
            preference,
            plan,
            requested_minutes / 60,
            target_date,
            limit=3,
            horizon_days=14,
        )

    return {
        "task": plan.title,
        "task_id": plan.id,
        "date": target_date.isoformat(),
        "requested_hours": round(requested_minutes / 60, 2),
        "other_planned_hours": round(other_planned_minutes / 60, 2),
        "free_hours": round(day_metrics["total_free_minutes"] / 60, 2),
        "remaining_hours_after_other_tasks": round(remaining_after_other_tasks / 60, 2),
        "longest_free_block_hours": round(day_metrics["longest_free_minutes"] / 60, 2),
        "availability_windows": _interval_list_label(day_metrics["availability_intervals"], max_items=4),
        "busy_windows": _interval_list_label(day_metrics["busy_intervals"], max_items=4),
        "blocking": blocking,
        "warnings": warnings,
        "suggestions": suggestions,
        "is_safe": len(blocking) == 0,
    }


def _topic_progress_snapshot(user):
    topics = list(
        SubjectTopic.objects.filter(subject__user=user)
        .select_related("subject")
        .order_by("subject__name", "title", "id")
    )
    rows = []
    by_subject = defaultdict(
        lambda: {
            "subject_id": None,
            "subject_name": "",
            "topic_count": 0,
            "done_count": 0,
            "target_hours": 0.0,
            "completed_hours": 0.0,
            "progress_pct": 0.0,
        }
    )
    total_target = 0.0
    total_completed = 0.0
    for topic in topics:
        target = float(topic.target_hours)
        completed = float(topic.completed_hours)
        progress = round(min(100.0, (completed / target) * 100), 1) if target > 0 else 0.0
        is_done = completed + 0.001 >= target
        rows.append(
            {
                "id": topic.id,
                "subject_id": topic.subject_id,
                "subject_name": topic.subject.name,
                "title": topic.title,
                "target_hours": target,
                "completed_hours": completed,
                "confidence_level": int(topic.confidence_level),
                "progress_pct": progress,
                "is_done": is_done,
            }
        )
        summary = by_subject[topic.subject_id]
        summary["subject_id"] = topic.subject_id
        summary["subject_name"] = topic.subject.name
        summary["topic_count"] += 1
        summary["done_count"] += 1 if is_done else 0
        summary["target_hours"] += target
        summary["completed_hours"] += completed
        total_target += target
        total_completed += completed

    subject_rows = []
    for _, row in sorted(by_subject.items(), key=lambda item: item[1]["subject_name"].lower()):
        if row["target_hours"] > 0:
            row["progress_pct"] = round(min(100.0, (row["completed_hours"] / row["target_hours"]) * 100), 1)
        row["target_hours"] = round(row["target_hours"], 2)
        row["completed_hours"] = round(row["completed_hours"], 2)
        subject_rows.append(row)

    overall_progress = round(min(100.0, (total_completed / total_target) * 100), 1) if total_target > 0 else 0.0
    overall = {
        "topic_count": len(rows),
        "done_count": sum(1 for row in rows if row["is_done"]),
        "target_hours": round(total_target, 2),
        "completed_hours": round(total_completed, 2),
        "progress_pct": overall_progress,
    }
    return rows, subject_rows, overall


def _auto_replan_current_week(user, preference, monday, sunday, reference_date=None):
    reference_date = reference_date or date.today()
    candidate_days = [reference_date + timedelta(days=offset) for offset in range((sunday - reference_date).days + 1)]
    if not candidate_days:
        candidate_days = [reference_date]

    moved = 0
    skipped = 0
    unchanged = 0
    unplaced = []

    with transaction.atomic():
        rows = list(
            StudyPlan.objects.select_for_update()
            .filter(
                user=user,
                date__range=(monday, sunday),
                is_break=False,
                completed=False,
            )
            .select_related("subject")
            .order_by("date", "display_order", "id")
        )

        for row in rows:
            duration_hours = float(row.duration)
            current_overflow = _overflow_minutes_for_plan_update(user, preference, row, row.date, duration_hours)
            must_move = row.date < reference_date or current_overflow > 0
            if not must_move:
                unchanged += 1
                continue

            target_day = None
            for day_value in candidate_days:
                overflow_minutes = _overflow_minutes_for_plan_update(user, preference, row, day_value, duration_hours)
                if overflow_minutes <= 0:
                    target_day = day_value
                    break

            if target_day is None:
                skipped += 1
                unplaced.append(
                    {
                        "title": row.title,
                        "date": row.date,
                        "duration": duration_hours,
                        "subject_name": row.subject.name if row.subject else "General",
                    }
                )
                continue

            if target_day == row.date:
                unchanged += 1
                continue

            old_day = row.date
            row.date = target_day
            row.display_order = _next_display_order(user, target_day, exclude_plan_id=row.id)
            row.start_slot = None
            if row.source != StudyPlan.MANUAL:
                row.source = StudyPlan.CARRYOVER
            row.notes = f"Auto-replanned from {old_day.isoformat()}. {row.notes}".strip()[:250]
            row.save(update_fields=["date", "display_order", "start_slot", "source", "notes"])
            _normalize_day_display_order(user, old_day)
            _normalize_day_display_order(user, target_day)
            moved += 1

    return {
        "moved": moved,
        "skipped": skipped,
        "unchanged": unchanged,
        "unplaced": unplaced[:8],
    }


def _period_hours_for_preference(preference):
    value = int(getattr(preference, "period_duration_minutes", 60) or 60)
    allowed = {30, 60, 90, 120}
    if value not in allowed:
        if preference.hours_available_per_day <= 4:
            return 1.0
        if preference.hours_available_per_day <= 8:
            return 1.5
        return 2.0
    return round(value / 60, 2)


def _format_period_hours_label(minutes_value):
    minutes_value = int(minutes_value or 60)
    hours = minutes_value / 60
    if abs(hours - int(hours)) < 0.001:
        return f"{int(hours)}h"
    return f"{hours:.1f}h"


def _suggest_period_length_minutes(preference, day_periods):
    allowed = [30, 60, 90, 120]
    current = int(getattr(preference, "period_duration_minutes", 60) or 60)
    if current not in allowed:
        current = 60

    enabled_rows = [row for row in (day_periods or []) if row.is_enabled]
    if enabled_rows:
        day_windows = [
            max(0, _time_to_minutes(row.end_time) - _time_to_minutes(row.start_time))
            for row in enabled_rows
        ]
        avg_window_minutes = sum(day_windows) / len(day_windows)
    else:
        avg_window_minutes = max(60, float(preference.hours_available_per_day) * 60)

    requested_minutes = max(30, float(preference.hours_available_per_day) * 60)
    utilization = requested_minutes / max(1.0, avg_window_minutes)

    if utilization >= 0.9:
        desired = 30 if avg_window_minutes <= 150 else 60
        reason = "study windows are tight"
    elif utilization >= 0.75:
        desired = 60
        reason = "study windows are moderately tight"
    elif utilization <= 0.35 and avg_window_minutes >= 180:
        desired = 120
        reason = "study windows have a lot of extra space"
    elif utilization <= 0.55 and avg_window_minutes >= 150:
        desired = 90
        reason = "study windows have extra space"
    else:
        return current, ""

    max_two_slot_option = max(
        (option for option in allowed if option * 2 <= avg_window_minutes + 0.001),
        default=30,
    )
    desired = min(desired, max_two_slot_option)
    if desired not in allowed:
        desired = min(allowed, key=lambda option: abs(option - desired))

    if desired == current:
        return current, ""
    return desired, reason


def _slot_span_for_task_duration(duration_value, period_hours):
    return max(1, math.ceil(float(duration_value) / period_hours))


def _find_free_slot(slots, span, start_idx, end_idx, preferred=None):
    start_idx = max(0, start_idx)
    end_idx = min(len(slots), end_idx)
    if span <= 0 or end_idx - start_idx < span:
        return None

    def _segment_free(pos):
        if pos < start_idx or pos + span > end_idx:
            return False
        return all(slots[idx]["kind"] == "free" for idx in range(pos, pos + span))

    if preferred is not None:
        preferred = max(start_idx, min(int(preferred), end_idx - span))
        if _segment_free(preferred):
            return preferred

    for pos in range(start_idx, end_idx - span + 1):
        if _segment_free(pos):
            return pos
    return None


def _extract_single_slot_fragment(user, plan, source_slot, period_hours):
    if source_slot is None:
        return plan
    if plan.is_break:
        return plan

    span = _slot_span_for_task_duration(plan.duration, period_hours)
    if span <= 1:
        return plan

    start = int(plan.start_slot) if plan.start_slot is not None else None

    total_hours = float(plan.duration)
    slot_hours = round(total_hours / span, 2)
    remaining_hours = round(total_hours - slot_hours, 2)
    if remaining_hours <= 0:
        return plan

    if start is not None and source_slot == start:
        plan.start_slot = start + 1
    elif start is None:
        plan.start_slot = None
    plan.duration = remaining_hours
    update_fields = ["duration", "start_slot"]
    if plan.actual_duration is not None and float(plan.actual_duration) > float(plan.duration):
        plan.actual_duration = plan.duration
        update_fields.append("actual_duration")
    plan.save(update_fields=update_fields)

    fragment = StudyPlan.objects.create(
        user=plan.user,
        subject=plan.subject,
        title=plan.title,
        task_type=plan.task_type,
        date=plan.date,
        duration=slot_hours,
        actual_duration=None,
        display_order=_next_display_order(user, plan.date, exclude_plan_id=plan.id),
        start_slot=source_slot,
        priority_score=plan.priority_score,
        is_break=False,
        completed=False,
        completed_at=None,
        source=plan.source,
        notes=plan.notes,
    )
    _normalize_day_display_order(user, plan.date)
    return fragment


def home(request):
    context = {}
    if request.user.is_authenticated:
        preference, _ = StudyPreference.objects.get_or_create(user=request.user)
        refresh_activity_notifications(
            request.user,
            retention_days=getattr(preference, "notification_retention_days", 60),
            reference_dt=timezone.now(),
            lookahead_days=2,
        )
        cleanup_expired_focus_sessions(
            request.user,
            getattr(preference, "focus_log_retention_days", 90),
        )

        trend_weeks_raw = request.GET.get("trend_weeks", "8")
        allowed_trend_weeks = [4, 8, 12]
        try:
            selected_trend_weeks = int(trend_weeks_raw)
        except ValueError:
            selected_trend_weeks = 8
        if selected_trend_weeks not in allowed_trend_weeks:
            selected_trend_weeks = 8

        today = date.today()
        monday, sunday = week_window(today)
        subjects = Subject.objects.filter(user=request.user)
        tasks = StudyPlan.objects.filter(user=request.user, is_break=False)
        week_tasks = list(
            StudyPlan.objects.filter(
                user=request.user,
                is_break=False,
                date__range=(monday, sunday),
            )
            .select_related("subject")
            .order_by("date", "display_order", "id")
        )

        weekly_task_count = len(week_tasks)
        weekly_completed = sum(1 for row in week_tasks if row.completed)
        weekly_completion_rate = round((weekly_completed / weekly_task_count) * 100, 1) if weekly_task_count else 0
        weekly_planned_hours = round(sum(float(row.duration) for row in week_tasks), 2)
        weekly_actual_hours = round(
            sum(
                float(row.actual_duration)
                if row.actual_duration is not None
                else (float(row.duration) if row.completed else 0.0)
                for row in week_tasks
            ),
            2,
        )
        weekly_adherence_rate = (
            round(min((weekly_actual_hours / weekly_planned_hours) * 100, 100.0), 1)
            if weekly_planned_hours
            else 0
        )

        today_tasks = [row for row in week_tasks if row.date == today]
        upcoming_tasks = list(
            StudyPlan.objects.filter(
                user=request.user,
                is_break=False,
                completed=False,
                date__gt=today,
                date__lte=today + timedelta(days=7),
            )
            .select_related("subject")
            .order_by("date", "display_order", "id")[:8]
        )
        overdue_count = tasks.filter(completed=False, date__lt=today).count()

        trend = weekly_progress_summaries(
            request.user,
            weeks=selected_trend_weeks,
            reference_date=today,
        )
        trend_labels = [summary["week_start"].strftime("%b %d") for summary in trend]
        trend_values = [summary["completion_rate"] for summary in trend]

        focus_day_labels = []
        focus_day_values = []
        day_range = [today - timedelta(days=offset) for offset in range(6, -1, -1)]
        minutes_by_day = {day_value: 0 for day_value in day_range}
        recent_sessions = FocusSession.objects.filter(
            user=request.user,
            started_at__date__range=(day_range[0], day_range[-1]),
        )
        for session in recent_sessions:
            day_key = timezone.localtime(session.started_at).date()
            if day_key in minutes_by_day:
                minutes_by_day[day_key] += session.used_minutes

        for day_value in day_range:
            focus_day_labels.append(day_value.strftime("%a"))
            focus_day_values.append(round(minutes_by_day[day_value] / 60, 2))

        total_focus_hours_week = round(sum(focus_day_values), 2)

        unread_notifications = Notification.objects.filter(user=request.user, is_read=False).count()
        streak = weekly_completion_streak(request.user, target_completion_rate=70, reference_date=today)

        subject_hours = defaultdict(float)
        for row in week_tasks:
            label = row.subject.name if row.subject else "General"
            subject_hours[label] += float(row.duration)
        subject_breakdown = [
            {"name": label, "hours": round(hours, 2)}
            for label, hours in sorted(subject_hours.items(), key=lambda item: item[1], reverse=True)[:6]
        ]

        context = {
            "week_start": monday,
            "week_end": sunday,
            "subject_count": subjects.count(),
            "task_count": tasks.count(),
            "completed_count": tasks.filter(completed=True).count(),
            "weekly_task_count": weekly_task_count,
            "weekly_completed": weekly_completed,
            "weekly_completion_rate": weekly_completion_rate,
            "weekly_planned_hours": weekly_planned_hours,
            "weekly_actual_hours": weekly_actual_hours,
            "weekly_adherence_rate": weekly_adherence_rate,
            "today_tasks": today_tasks[:8],
            "upcoming_tasks": upcoming_tasks,
            "overdue_count": overdue_count,
            "streak": streak,
            "total_focus_hours_week": total_focus_hours_week,
            "unread_notifications": unread_notifications,
            "trend_labels": json.dumps(trend_labels),
            "trend_values": json.dumps(trend_values),
            "focus_day_labels": json.dumps(focus_day_labels),
            "focus_day_values": json.dumps(focus_day_values),
            "subject_breakdown": subject_breakdown,
            "selected_trend_weeks": selected_trend_weeks,
            "allowed_trend_weeks": allowed_trend_weeks,
        }
    return render(request, "planner/home.html", context)


def register_view(request):
    if request.user.is_authenticated:
        return redirect("study_input")

    form = RegisterForm()
    if request.method == "POST":
        form = RegisterForm(request.POST)
        if form.is_valid():
            user = form.save()
            StudyPreference.objects.get_or_create(user=user)
            login(request, user)
            return redirect("study_input")
    return render(request, "registration/register.html", {"form": form})


def logout_view(request):
    if request.method != "POST":
        return redirect("home")

    if request.user.is_authenticated:
        try:
            clear_all_timetable_snapshots(request.user)
        except DatabaseError:
            # Logout should still complete even if cleanup fails.
            pass

    auth_logout(request)
    return redirect("home")


