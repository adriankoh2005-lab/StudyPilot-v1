from collections import defaultdict
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from django.db import transaction
from django.db.models import Max
from django.utils import timezone

from .models import (
    BusyPeriod,
    CalendarSyncSetting,
    ExtraStudyPeriod,
    FocusSession,
    Notification,
    StudyDayPeriod,
    StudyPlan,
    StudyPreference,
    TimetableSnapshot,
)


def week_window(reference_date=None):
    reference_date = reference_date or date.today()
    monday = reference_date - timedelta(days=reference_date.weekday())
    sunday = monday + timedelta(days=6)
    return monday, sunday


def cleanup_expired_focus_sessions(user, retention_days):
    try:
        retention_days = int(retention_days)
    except (TypeError, ValueError):
        retention_days = 90
    retention_days = min(max(retention_days, 1), 365)
    cutoff = timezone.now() - timedelta(days=retention_days)
    deleted, _ = FocusSession.objects.filter(user=user, started_at__lt=cutoff).delete()
    return deleted


def cleanup_expired_notifications(user, retention_days):
    try:
        retention_days = int(retention_days)
    except (TypeError, ValueError):
        retention_days = 60
    retention_days = min(max(retention_days, 1), 365)
    cutoff = timezone.now() - timedelta(days=retention_days)
    deleted, _ = Notification.objects.filter(user=user, created_at__lt=cutoff).delete()
    return deleted


def create_activity_notification(
    user,
    title,
    message,
    level=Notification.INFO,
    when=None,
    once_per_day=False,
    retention_days=None,
):
    if retention_days is not None:
        cleanup_expired_notifications(user, retention_days)
    event_date = when or date.today()
    query = Notification.objects.filter(user=user, title=title, date=event_date)
    if once_per_day and query.exists():
        return None
    return Notification.objects.create(
        user=user,
        title=title[:140],
        message=message[:300],
        level=level,
        date=event_date,
    )


def refresh_activity_notifications(user, retention_days=60, reference_dt=None, lookahead_days=2):
    now_dt = reference_dt or timezone.now()
    today_value = timezone.localdate(now_dt)
    end_day = today_value + timedelta(days=max(0, int(lookahead_days or 0)))
    timezone_value = timezone.get_current_timezone()

    rows = list(
        BusyPeriod.objects.filter(
            user=user,
            date__range=(today_value, end_day),
            reminder_sent_at__isnull=True,
        ).order_by("date", "start_time", "id")
    )

    created = 0
    to_mark = []
    for row in rows:
        start_naive = datetime.combine(row.date, row.start_time)
        end_naive = datetime.combine(row.date, row.end_time)
        start_dt = timezone.make_aware(start_naive, timezone_value)
        end_dt = timezone.make_aware(end_naive, timezone_value)

        lead_minutes = int(row.reminder_minutes_before or 0)
        lead_minutes = min(max(lead_minutes, 0), 1440)
        remind_at = start_dt - timedelta(minutes=lead_minutes)
        if not (remind_at <= now_dt <= end_dt):
            continue

        create_activity_notification(
            user=user,
            title=f"Activity Reminder: {row.title}",
            message=(
                f"{row.title} starts at {row.start_time.strftime('%H:%M')} on {row.date.isoformat()}. "
                "This activity blocks the same time in your timetable."
            ),
            level=Notification.WARNING,
            when=row.date,
            retention_days=retention_days,
        )
        row.reminder_sent_at = now_dt
        to_mark.append(row)
        created += 1

    if to_mark:
        BusyPeriod.objects.bulk_update(to_mark, ["reminder_sent_at"])
    return created


def _week_start_for_day(day_value):
    return day_value - timedelta(days=day_value.weekday())


def _days_until_deadline(subject, from_date):
    candidate_dates = [subject.assignment_deadline, subject.exam_date]
    valid_dates = [d for d in candidate_dates if d is not None]
    if not valid_dates:
        return 30
    nearest = min(valid_dates)
    delta = (nearest - from_date).days
    return max(0, delta)


def _nearest_deadline_date(subject):
    candidate_dates = [subject.assignment_deadline, subject.exam_date]
    valid_dates = [d for d in candidate_dates if d is not None]
    return min(valid_dates) if valid_dates else None


def _round_half(value):
    return round(value * 2) / 2


def _round_quarter(value):
    return round(value * 4) / 4


def _remaining_by_row_with_same_task_carryover(user, reference_date):
    rows = list(
        StudyPlan.objects.filter(
            user=user,
            is_break=False,
            date__lt=reference_date,
        )
        .select_related("subject")
        .order_by("date", "display_order", "id")
    )

    carryover_by_key = defaultdict(float)
    remaining_by_id = {}
    for row in rows:
        planned = float(row.duration)
        actual = (
            float(row.actual_duration)
            if row.actual_duration is not None
            else (planned if row.completed else 0.0)
        )
        key = (int(row.subject_id or 0), row.title.strip().lower())
        delta = actual - planned
        if delta >= 0:
            carryover_by_key[key] += delta
            remaining_by_id[row.id] = 0.0
            continue

        needed = -delta
        offset = min(carryover_by_key[key], needed)
        carryover_by_key[key] -= offset
        remaining = max(0.0, needed - offset)
        remaining_by_id[row.id] = _round_quarter(remaining)

    return rows, remaining_by_id


def overdue_task_remaining_rows(user, reference_date=None):
    reference_date = reference_date or date.today()
    rows, remaining_by_id = _remaining_by_row_with_same_task_carryover(user, reference_date)
    result = []
    for row in rows:
        remaining = float(remaining_by_id.get(row.id, 0.0))
        if remaining <= 0:
            continue
        result.append((row, remaining))
    return result


def _level_rules(preference):
    level = getattr(preference, "education_level", "university")
    if level == "high_school":
        level = "middle_school"
    rules = {
        "university": {"max_daily_cap": 10.0, "max_chunk": 2.0},
        "middle_school": {"max_daily_cap": 4.0, "max_chunk": 1.0},
    }
    return rules.get(level, rules["university"])


def _previous_week_carryover_hours(user, monday):
    previous_monday = monday - timedelta(days=7)
    previous_sunday = monday - timedelta(days=1)
    carryover = defaultdict(float)

    rows = StudyPlan.objects.filter(
        user=user,
        date__range=(previous_monday, previous_sunday),
        completed=False,
        is_break=False,
        subject__isnull=False,
    ).select_related("subject")

    for row in rows:
        planned = float(row.duration)
        actual = float(row.actual_duration) if row.actual_duration else 0
        deficit = max(0, planned - actual)
        carryover[row.subject_id] += deficit
    return carryover


def _task_type_for_subject(subject, reference_date):
    days_assignment = 999
    days_exam = 999
    if subject.assignment_deadline:
        days_assignment = max(0, (subject.assignment_deadline - reference_date).days)
    if subject.exam_date:
        days_exam = max(0, (subject.exam_date - reference_date).days)

    if days_assignment <= 14:
        return StudyPlan.ASSIGNMENT, "assignment focus"
    if days_exam <= 21:
        return StudyPlan.EXAM_PREP, "exam prep"
    if subject.difficulty >= 4:
        return StudyPlan.PRACTICE, "practice"
    return StudyPlan.GENERAL, "study"


def _subject_adaptive_factors(user, subjects, monday, strength=2):
    subject_ids = [int(subject.id) for subject in subjects if getattr(subject, "id", None) is not None]
    if not subject_ids:
        return {}, {}

    intensity_map = {1: 0.45, 2: 0.70, 3: 1.0}
    strength = int(strength or 2)
    intensity = intensity_map.get(strength, intensity_map[2])

    lookback_days = {1: 21, 2: 35, 3: 56}.get(strength, 35)
    lookback_start = monday - timedelta(days=lookback_days)
    lookback_end = monday - timedelta(days=1)
    rows = list(
        StudyPlan.objects.filter(
            user=user,
            is_break=False,
            subject_id__in=subject_ids,
            date__range=(lookback_start, lookback_end),
        ).order_by("date", "display_order", "id")
    )

    stats = defaultdict(
        lambda: {
            "planned": 0.0,
            "actual": 0.0,
            "tasks": 0,
            "completed": 0,
            "adherence": 1.0,
            "completion_rate": 1.0,
            "factor": 1.0,
        }
    )
    for row in rows:
        planned = float(row.duration)
        actual = (
            float(row.actual_duration)
            if row.actual_duration is not None
            else (planned if row.completed else 0.0)
        )
        bucket = stats[int(row.subject_id)]
        bucket["planned"] += planned
        bucket["actual"] += actual
        bucket["tasks"] += 1
        if row.completed:
            bucket["completed"] += 1

    factors = {}
    diagnostics = {}
    for subject_id in subject_ids:
        subject_stats = stats[subject_id]
        planned = float(subject_stats["planned"])
        tasks = int(subject_stats["tasks"])

        if planned <= 0 or tasks <= 0:
            factors[subject_id] = 1.0
            diagnostics[subject_id] = subject_stats
            continue

        adherence = min(1.3, max(0.0, float(subject_stats["actual"]) / planned))
        completion_rate = min(1.0, max(0.0, float(subject_stats["completed"]) / tasks))

        reliability = (adherence * 0.65) + (completion_rate * 0.35)
        baseline_factor = 0.85 + (reliability * 0.35)
        blended_factor = 1.0 + ((baseline_factor - 1.0) * intensity)
        blended_factor = min(1.25, max(0.80, blended_factor))

        factors[subject_id] = blended_factor
        subject_stats["adherence"] = adherence
        subject_stats["completion_rate"] = completion_rate
        subject_stats["factor"] = blended_factor
        diagnostics[subject_id] = subject_stats

    return factors, diagnostics


def adaptive_tune_notes(user, subjects, preference, reference_date=None):
    if not getattr(preference, "adaptive_autotune_enabled", True):
        return []

    reference_date = reference_date or date.today()
    monday, _ = week_window(reference_date)
    factors, diagnostics = _subject_adaptive_factors(
        user,
        subjects,
        monday,
        strength=getattr(preference, "adaptive_autotune_strength", 2),
    )

    notes = []
    for subject in sorted(subjects, key=lambda row: row.name.lower()):
        subject_id = int(subject.id)
        factor = float(factors.get(subject_id, 1.0))
        if abs(factor - 1.0) < 0.05:
            continue
        stat = diagnostics.get(subject_id, {})
        adherence_pct = round(float(stat.get("adherence", 1.0)) * 100, 1)
        completion_pct = round(float(stat.get("completion_rate", 1.0)) * 100, 1)
        direction = "increase" if factor > 1.0 else "decrease"
        adj_pct = abs(round((factor - 1.0) * 100, 1))
        notes.append(
            (
                f"{subject.name}: {direction} planned hours bias by {adj_pct:.1f}% "
                f"(recent adherence {adherence_pct:.1f}%, completion {completion_pct:.1f}%)."
            )
        )
    return notes[:6]


def _insert_spaced_revisions(planned_rows, day_remaining, study_dates):
    study_day_set = set(study_dates)
    existing = {(row["date"], row["subject"].id, row["task_type"]) for row in planned_rows if row["subject"]}
    revision_offsets = [1, 3, 7]
    additions = []

    for row in list(planned_rows):
        if not row["subject"] or row["is_break"]:
            continue
        for offset in revision_offsets:
            revision_day = row["date"] + timedelta(days=offset)
            key = (revision_day, row["subject"].id, StudyPlan.REVISION)
            if revision_day not in study_day_set or key in existing:
                continue
            if day_remaining.get(revision_day, 0) < 0.5:
                continue

            additions.append(
                {
                    "user": row["user"],
                    "subject": row["subject"],
                    "title": f"{row['subject'].name} spaced revision",
                    "date": revision_day,
                    "duration": Decimal("0.50"),
                    "is_break": False,
                    "task_type": StudyPlan.REVISION,
                    "source": StudyPlan.GENERATED,
                    "priority_score": row["priority_score"] * 0.7,
                }
            )
            day_remaining[revision_day] -= 0.5
            existing.add(key)

    planned_rows.extend(additions)
    return planned_rows


def _daily_emergency_buffer_hours(preference, window_hours):
    level = getattr(preference, "education_level", StudyPreference.UNIVERSITY)
    if level == "high_school":
        level = StudyPreference.MIDDLE_SCHOOL

    if window_hours <= 3.0:
        return 1.0
    if level == StudyPreference.MIDDLE_SCHOOL:
        return 2.0 if window_hours >= 6.0 else 1.5
    return 1.75 if window_hours >= 9.0 else 1.5


def _fill_remaining_with_reinforcement(planned_rows, day_remaining, subject_order, weights):
    if not subject_order:
        return planned_rows

    subject_cursor = 0
    for day_value in sorted(day_remaining.keys()):
        remaining = float(day_remaining.get(day_value, 0.0))
        while remaining >= 0.5:
            subject = subject_order[subject_cursor % len(subject_order)]
            chunk = min(1.0, remaining)
            chunk = _round_half(chunk)
            if chunk < 0.5:
                break
            planned_rows.append(
                {
                    "user": subject.user,
                    "subject": subject,
                    "title": f"{subject.name} reinforcement",
                    "date": day_value,
                    "duration": Decimal(str(chunk)),
                    "is_break": False,
                    "task_type": StudyPlan.REVISION,
                    "source": StudyPlan.GENERATED,
                    "priority_score": float(weights.get(subject.id, 0.0)) * 0.85,
                }
            )
            remaining -= chunk
            day_remaining[day_value] = max(0.0, remaining)
            subject_cursor += 1
    return planned_rows


def generate_study_plan(user, subjects, preference, reference_date=None):
    reference_date = reference_date or date.today()
    monday, sunday = week_window(reference_date)
    configured_periods = list(
        StudyDayPeriod.objects.filter(user=user, is_enabled=True).order_by("weekday")
    )
    weekday_hours = {}
    for period in configured_periods:
        start_mins = (period.start_time.hour * 60) + period.start_time.minute
        end_mins = (period.end_time.hour * 60) + period.end_time.minute
        span_hours = max(0, (end_mins - start_mins) / 60)
        if span_hours > 0:
            weekday_hours[period.weekday] = span_hours

    if weekday_hours:
        study_dates = [monday + timedelta(days=i) for i in range(7) if (monday + timedelta(days=i)).weekday() in weekday_hours]
    else:
        study_dates = [monday + timedelta(days=i) for i in range(preference.study_days_per_week)]

    if not subjects or not study_dates:
        return []

    rules = _level_rules(preference)
    base_daily_limit = min(float(preference.hours_available_per_day), rules["max_daily_cap"])
    max_chunk = float(rules["max_chunk"])
    if weekday_hours:
        day_remaining = {}
        for day in study_dates:
            window_hours = float(weekday_hours.get(day.weekday(), base_daily_limit))
            emergency_hours = _daily_emergency_buffer_hours(preference, window_hours)
            target_hours = max(0.5, window_hours - emergency_hours)
            day_remaining[day] = _round_half(target_hours)
        total_weekly_hours = sum(day_remaining.values())
    else:
        total_weekly_hours = base_daily_limit * float(preference.study_days_per_week)
        day_remaining = {day: base_daily_limit for day in study_dates}
    carryover_hours = _previous_week_carryover_hours(user, monday)

    weights = {}
    for subject in subjects:
        days_until = _days_until_deadline(subject, reference_date)
        urgency_score = 30 / (days_until + 1)
        carryover_boost = carryover_hours.get(subject.id, 0) * 1.8
        weights[subject.id] = (subject.difficulty * 2) + urgency_score + carryover_boost

    if getattr(preference, "adaptive_autotune_enabled", True):
        factors, _ = _subject_adaptive_factors(
            user,
            subjects,
            monday,
            strength=getattr(preference, "adaptive_autotune_strength", 2),
        )
        for subject in subjects:
            weights[subject.id] *= float(factors.get(subject.id, 1.0))

    weight_sum = sum(weights.values()) or 1
    raw_allocations = {
        subject.id: total_weekly_hours * (weights[subject.id] / weight_sum)
        for subject in subjects
    }
    subject_hours = {subject_id: _round_half(hours) for subject_id, hours in raw_allocations.items()}

    current_total = sum(subject_hours.values())
    while current_total + 0.001 < total_weekly_hours:
        max_subject_id = max(subject_hours, key=lambda sid: raw_allocations[sid] - subject_hours[sid])
        subject_hours[max_subject_id] += 0.5
        current_total += 0.5
    while current_total - 0.001 > total_weekly_hours:
        max_subject_id = max(subject_hours, key=subject_hours.get)
        if subject_hours[max_subject_id] <= 0:
            break
        subject_hours[max_subject_id] -= 0.5
        current_total -= 0.5

    priority_order = sorted(
        subjects,
        key=lambda s: (_days_until_deadline(s, reference_date), -s.difficulty),
    )

    planned_rows = []
    for subject in priority_order:
        remaining = subject_hours.get(subject.id, 0)
        if remaining <= 0:
            continue

        task_type, label = _task_type_for_subject(subject, reference_date)
        deadline = _nearest_deadline_date(subject)
        candidate_days = [d for d in study_dates if deadline is None or d <= deadline]
        if not candidate_days:
            candidate_days = study_dates[:]

        while remaining > 0:
            valid_days = [d for d in candidate_days if day_remaining[d] > 0]
            if not valid_days:
                valid_days = [d for d in study_dates if day_remaining[d] > 0]
            if not valid_days:
                break

            target_day = max(valid_days, key=lambda d: day_remaining[d])
            chunk = min(max_chunk, remaining, day_remaining[target_day])
            if chunk <= 0:
                break
            if 0 < chunk < 0.5:
                # Too small to be useful; skip to next day.
                day_remaining[target_day] = 0
                continue

            chunk = _round_half(chunk)
            planned_rows.append(
                {
                    "user": user,
                    "subject": subject,
                    "title": f"{subject.name} {label}",
                    "date": target_day,
                    "duration": Decimal(str(chunk)),
                    "is_break": False,
                    "task_type": task_type,
                    "source": StudyPlan.CARRYOVER if carryover_hours.get(subject.id, 0) else StudyPlan.GENERATED,
                    "priority_score": weights[subject.id],
                }
            )
            day_remaining[target_day] -= chunk
            remaining -= chunk

    if preference.enable_spaced_revision:
        planned_rows = _insert_spaced_revisions(planned_rows, day_remaining, study_dates)
    planned_rows = _fill_remaining_with_reinforcement(planned_rows, day_remaining, priority_order, weights)

    rows_by_day = defaultdict(list)
    for row in planned_rows:
        rows_by_day[row["date"]].append(row)

    rows_with_breaks = []
    for day in study_dates:
        day_rows = sorted(rows_by_day.get(day, []), key=lambda row: row["priority_score"], reverse=True)
        study_since_break = 0.0
        for idx, row in enumerate(day_rows):
            rows_with_breaks.append(row)
            study_since_break += float(row["duration"])
            should_insert_break = idx < len(day_rows) - 1 and study_since_break >= 1.5
            if should_insert_break:
                rows_with_breaks.append(
                    {
                        "user": user,
                        "subject": None,
                        "title": "Break",
                        "date": day,
                        "duration": Decimal("0.25"),
                        "is_break": True,
                        "task_type": StudyPlan.BREAK,
                        "source": StudyPlan.GENERATED,
                        "priority_score": 0,
                    }
                )
                study_since_break = 0.0

    day_order = defaultdict(int)
    objects = []
    for row in rows_with_breaks:
        day_order[row["date"]] += 10
        objects.append(
            StudyPlan(
                user=row["user"],
                subject=row["subject"],
                title=row["title"],
                task_type=row["task_type"],
                date=row["date"],
                duration=row["duration"],
                is_break=row["is_break"],
                source=row["source"],
                priority_score=row["priority_score"],
                display_order=day_order[row["date"]],
                start_slot=None,
            )
        )

    # Replace auto-generated rows for this week only after new rows are ready,
    # so failures do not leave the user with an empty timetable.
    with transaction.atomic():
        StudyPlan.objects.filter(
            user=user,
            date__range=(monday, sunday),
        ).exclude(source=StudyPlan.MANUAL).delete()
        StudyPlan.objects.bulk_create(objects)
    return objects


def _serialize_timetable_payload(user, week_start):
    week_end = week_start + timedelta(days=6)
    plans = list(
        StudyPlan.objects.filter(user=user, date__range=(week_start, week_end))
        .select_related("subject")
        .order_by("date", "display_order", "id")
    )
    busy_rows = list(
        BusyPeriod.objects.filter(user=user, date__range=(week_start, week_end)).order_by("date", "start_time", "id")
    )
    extra_rows = list(
        ExtraStudyPeriod.objects.filter(user=user, date__range=(week_start, week_end)).order_by("date", "start_time", "id")
    )

    def _format_time(value):
        if value is None:
            return None
        return value.strftime("%H:%M:%S")

    payload = {
        "week_start": week_start.isoformat(),
        "plans": [
            {
                "subject_id": int(row.subject_id) if row.subject_id else None,
                "title": row.title,
                "task_type": row.task_type,
                "date": row.date.isoformat(),
                "duration": float(row.duration),
                "actual_duration": float(row.actual_duration) if row.actual_duration is not None else None,
                "display_order": int(row.display_order or 0),
                "start_slot": int(row.start_slot) if row.start_slot is not None else None,
                "priority_score": float(row.priority_score or 0.0),
                "manual_priority": int(row.manual_priority) if row.manual_priority is not None else None,
                "is_break": bool(row.is_break),
                "completed": bool(row.completed),
                "completed_at": row.completed_at.isoformat() if row.completed_at else None,
                "source": row.source,
                "notes": row.notes or "",
            }
            for row in plans
        ],
        "busy_periods": [
            {
                "title": row.title,
                "date": row.date.isoformat(),
                "start_time": _format_time(row.start_time),
                "end_time": _format_time(row.end_time),
            }
            for row in busy_rows
        ],
        "extra_periods": [
            {
                "date": row.date.isoformat(),
                "start_time": _format_time(row.start_time),
                "end_time": _format_time(row.end_time),
            }
            for row in extra_rows
        ],
    }
    return payload


def capture_timetable_snapshot(user, reason="", reference_date=None, week_start=None, keep_limit=40):
    if week_start is None:
        reference_date = reference_date or date.today()
        week_start, _ = week_window(reference_date)

    payload = _serialize_timetable_payload(user, week_start)
    if not payload["plans"] and not payload["busy_periods"] and not payload["extra_periods"]:
        return None

    with transaction.atomic():
        snapshot = TimetableSnapshot.objects.create(
            user=user,
            week_start=week_start,
            reason=(reason or "")[:120],
            payload=payload,
        )

        keep_limit = max(1, int(keep_limit or 40))
        stale_ids = list(
            TimetableSnapshot.objects.filter(user=user, week_start=week_start)
            .order_by("-created_at", "-id")
            .values_list("id", flat=True)[keep_limit:]
        )
        if stale_ids:
            TimetableSnapshot.objects.filter(id__in=stale_ids).delete()
    return snapshot


def restore_latest_timetable_snapshot(user, reference_date=None):
    reference_date = reference_date or date.today()
    week_start, _ = week_window(reference_date)
    with transaction.atomic():
        snapshot = (
            TimetableSnapshot.objects.select_for_update()
            .filter(user=user, week_start=week_start)
            .order_by("-created_at", "-id")
            .first()
        )
        if not snapshot:
            return {"ok": False, "reason": "no_snapshot"}

        _restore_timetable_from_payload(user, week_start, snapshot.payload)
        snapshot.delete()
    return {"ok": True, "reason": "restored"}


def timetable_snapshot_history(user, reference_date=None, limit=20):
    reference_date = reference_date or date.today()
    week_start, _ = week_window(reference_date)
    limit = max(1, int(limit or 20))

    rows = list(
        TimetableSnapshot.objects.filter(user=user, week_start=week_start)
        .order_by("-created_at", "-id")[:limit]
    )
    items = []
    for row in rows:
        payload = row.payload or {}
        items.append(
            {
                "id": row.id,
                "created_at": row.created_at,
                "reason": row.reason or "Saved timetable state",
                "plan_count": len(payload.get("plans") or []),
                "busy_count": len(payload.get("busy_periods") or []),
                "extra_count": len(payload.get("extra_periods") or []),
            }
        )
    return items


def delete_timetable_snapshot(user, snapshot_id, reference_date=None):
    reference_date = reference_date or date.today()
    week_start, _ = week_window(reference_date)
    try:
        snapshot_id = int(snapshot_id)
    except (TypeError, ValueError):
        return {"ok": False, "reason": "invalid_id"}

    with transaction.atomic():
        deleted, _ = TimetableSnapshot.objects.filter(
            id=snapshot_id,
            user=user,
            week_start=week_start,
        ).delete()
    if deleted:
        return {"ok": True, "reason": "deleted"}
    return {"ok": False, "reason": "not_found"}


def clear_timetable_snapshots(user, reference_date=None):
    reference_date = reference_date or date.today()
    week_start, _ = week_window(reference_date)
    with transaction.atomic():
        deleted, _ = TimetableSnapshot.objects.filter(user=user, week_start=week_start).delete()
    return int(deleted)


def clear_all_timetable_snapshots(user):
    with transaction.atomic():
        deleted, _ = TimetableSnapshot.objects.filter(user=user).delete()
    return int(deleted)


def _restore_timetable_from_payload(user, week_start, payload):
    week_end = week_start + timedelta(days=6)
    plans_payload = payload.get("plans", [])
    busy_payload = payload.get("busy_periods", [])
    extra_payload = payload.get("extra_periods", [])

    subject_ids = {
        int(item["subject_id"])
        for item in plans_payload
        if item.get("subject_id") not in (None, "")
    }
    subject_map = {}
    if subject_ids:
        for row in user.subjects.filter(id__in=subject_ids):
            subject_map[int(row.id)] = row

    def _parse_time(raw_value):
        if raw_value in (None, ""):
            return None
        for fmt in ("%H:%M:%S", "%H:%M"):
            try:
                return datetime.strptime(str(raw_value), fmt).time()
            except ValueError:
                continue
        raise ValueError(f"Invalid time value: {raw_value}")

    def _parse_datetime(raw_value):
        if raw_value in (None, ""):
            return None
        parsed = datetime.fromisoformat(str(raw_value))
        if timezone.is_naive(parsed):
            return timezone.make_aware(parsed, timezone.get_current_timezone())
        return parsed

    with transaction.atomic():
        StudyPlan.objects.filter(user=user, date__range=(week_start, week_end)).delete()
        BusyPeriod.objects.filter(user=user, date__range=(week_start, week_end)).delete()
        ExtraStudyPeriod.objects.filter(user=user, date__range=(week_start, week_end)).delete()

        plan_rows = []
        for item in plans_payload:
            try:
                row_date = date.fromisoformat(str(item.get("date")))
            except ValueError:
                continue
            if row_date < week_start or row_date > week_end:
                continue

            subject_id = item.get("subject_id")
            subject = subject_map.get(int(subject_id)) if subject_id not in (None, "") else None
            manual_priority = None
            if item.get("manual_priority") not in (None, ""):
                try:
                    parsed_priority = int(item.get("manual_priority"))
                    if 1 <= parsed_priority <= 5:
                        manual_priority = parsed_priority
                except (TypeError, ValueError):
                    manual_priority = None

            plan_rows.append(
                StudyPlan(
                    user=user,
                    subject=subject,
                    title=str(item.get("title", "")).strip()[:150] or "Study task",
                    task_type=str(item.get("task_type", StudyPlan.GENERAL)),
                    date=row_date,
                    duration=Decimal(str(item.get("duration", 1))),
                    actual_duration=(
                        Decimal(str(item["actual_duration"]))
                        if item.get("actual_duration") not in (None, "")
                        else None
                    ),
                    display_order=int(item.get("display_order", 10) or 10),
                    start_slot=(int(item["start_slot"]) if item.get("start_slot") not in (None, "") else None),
                    priority_score=float(item.get("priority_score", 0.0) or 0.0),
                    manual_priority=manual_priority,
                    is_break=bool(item.get("is_break", False)),
                    completed=bool(item.get("completed", False)),
                    completed_at=_parse_datetime(item.get("completed_at")),
                    source=str(item.get("source", StudyPlan.GENERATED))[:20],
                    notes=str(item.get("notes", ""))[:250],
                )
            )
        if plan_rows:
            StudyPlan.objects.bulk_create(plan_rows)

        busy_rows = []
        for item in busy_payload:
            try:
                row_date = date.fromisoformat(str(item.get("date")))
                start_time = _parse_time(item.get("start_time"))
                end_time = _parse_time(item.get("end_time"))
            except ValueError:
                continue
            if not start_time or not end_time or start_time >= end_time:
                continue
            if row_date < week_start or row_date > week_end:
                continue
            busy_rows.append(
                BusyPeriod(
                    user=user,
                    title=str(item.get("title", "Busy"))[:100] or "Busy",
                    date=row_date,
                    start_time=start_time,
                    end_time=end_time,
                )
            )
        if busy_rows:
            BusyPeriod.objects.bulk_create(busy_rows)

        extra_rows = []
        for item in extra_payload:
            try:
                row_date = date.fromisoformat(str(item.get("date")))
                start_time = _parse_time(item.get("start_time"))
                end_time = _parse_time(item.get("end_time"))
            except ValueError:
                continue
            if not start_time or not end_time or start_time >= end_time:
                continue
            if row_date < week_start or row_date > week_end:
                continue
            extra_rows.append(
                ExtraStudyPeriod(
                    user=user,
                    date=row_date,
                    start_time=start_time,
                    end_time=end_time,
                )
            )
        if extra_rows:
            ExtraStudyPeriod.objects.bulk_create(extra_rows)


def timetable_snapshot_count(user, reference_date=None):
    reference_date = reference_date or date.today()
    week_start, _ = week_window(reference_date)
    return TimetableSnapshot.objects.filter(user=user, week_start=week_start).count()


def get_or_create_calendar_sync_setting(user):
    setting, _ = CalendarSyncSetting.objects.get_or_create(user=user)
    return setting


def refresh_deadline_notifications(user, subjects, preference, reference_date=None):
    reference_date = reference_date or date.today()
    lead_days = preference.reminder_lead_days
    cutoff = reference_date + timedelta(days=max(0, lead_days))

    Notification.objects.filter(
        user=user,
        date__gte=reference_date,
        title__startswith="Deadline Reminder:",
    ).delete()

    notifications = []
    for subject in subjects:
        for label, due_date in (("Assignment", subject.assignment_deadline), ("Exam", subject.exam_date)):
            if due_date and reference_date <= due_date <= cutoff:
                notifications.append(
                    Notification(
                        user=user,
                        title=f"Deadline Reminder: {subject.name}",
                        message=f"{label} due on {due_date} for {subject.name}.",
                        level=Notification.WARNING if (due_date - reference_date).days <= 1 else Notification.INFO,
                        date=due_date,
                    )
                )
    Notification.objects.bulk_create(notifications)
    return notifications


def burnout_warning_for_plans(plans):
    hours_per_day = defaultdict(float)
    heavy_subjects_per_day = defaultdict(set)

    for plan in plans:
        if plan.is_break:
            continue
        hours_per_day[plan.date] += float(plan.duration)
        if plan.subject and plan.subject.difficulty >= 4:
            heavy_subjects_per_day[plan.date].add(plan.subject_id)

    risk_days = []
    for day in hours_per_day:
        if hours_per_day[day] > 6 or len(heavy_subjects_per_day[day]) > 4:
            risk_days.append(day)

    risk_days.sort()
    return {
        "show_warning": bool(risk_days),
        "message": "Your schedule may cause burnout. Consider reducing study hours or adding breaks.",
        "risk_days": risk_days,
    }


def weekly_progress_summaries(user, weeks=8, reference_date=None):
    reference_date = reference_date or date.today()
    weeks = max(1, int(weeks))
    current_monday, _ = week_window(reference_date)
    first_monday = current_monday - timedelta(days=7 * (weeks - 1))
    current_sunday = current_monday + timedelta(days=6)

    rows = (
        StudyPlan.objects.filter(
            user=user,
            date__range=(first_monday, current_sunday),
            is_break=False,
        )
        .order_by("date", "display_order", "id")
    )

    summaries = {}
    for index in range(weeks):
        week_start = first_monday + timedelta(days=index * 7)
        summaries[week_start] = {
            "week_start": week_start,
            "week_end": week_start + timedelta(days=6),
            "task_count": 0,
            "completed_count": 0,
            "planned_hours": 0.0,
            "actual_hours": 0.0,
            "completion_rate": 0.0,
            "adherence_rate": 0.0,
        }

    for row in rows:
        week_start = _week_start_for_day(row.date)
        summary = summaries.get(week_start)
        if summary is None:
            continue

        planned = float(row.duration)
        actual = (
            float(row.actual_duration)
            if row.actual_duration is not None
            else (planned if row.completed else 0.0)
        )
        summary["task_count"] += 1
        summary["planned_hours"] += planned
        summary["actual_hours"] += actual
        if row.completed:
            summary["completed_count"] += 1

    ordered = []
    for summary in summaries.values():
        if summary["task_count"]:
            summary["completion_rate"] = round(
                (summary["completed_count"] / summary["task_count"]) * 100,
                1,
            )
        if summary["planned_hours"] > 0:
            summary["adherence_rate"] = round(
                min((summary["actual_hours"] / summary["planned_hours"]) * 100, 100.0),
                1,
            )
        summary["planned_hours"] = round(summary["planned_hours"], 2)
        summary["actual_hours"] = round(summary["actual_hours"], 2)
        ordered.append(summary)

    ordered.sort(key=lambda row: row["week_start"])
    return ordered


def weekly_completion_streak(user, target_completion_rate=70, reference_date=None):
    reference_date = reference_date or date.today()
    target_completion_rate = max(0, float(target_completion_rate))
    windows = weekly_progress_summaries(user, weeks=26, reference_date=reference_date)

    streak = 0
    for summary in reversed(windows):
        if summary["task_count"] == 0:
            break
        if summary["completion_rate"] >= target_completion_rate:
            streak += 1
            continue
        break
    return streak


def smart_reschedule_missed_tasks(user, preference=None, reference_date=None, horizon_days=14):
    reference_date = reference_date or date.today()
    horizon_days = max(1, int(horizon_days))
    preference = preference or StudyPreference.objects.filter(user=user).first()

    study_days_per_week = 7
    daily_limit = 3.0
    if preference:
        rules = _level_rules(preference)
        study_days_per_week = max(1, int(preference.study_days_per_week))
        daily_limit = min(float(preference.hours_available_per_day), rules["max_daily_cap"])

    candidate_days = []
    for offset in range(horizon_days):
        day_value = reference_date + timedelta(days=offset)
        if day_value.weekday() < study_days_per_week:
            candidate_days.append(day_value)
    if not candidate_days:
        candidate_days = [reference_date + timedelta(days=offset) for offset in range(horizon_days)]

    moved = 0
    skipped = 0
    with transaction.atomic():
        hours_by_day = {day_value: 0.0 for day_value in candidate_days}
        existing_rows = StudyPlan.objects.select_for_update().filter(
            user=user,
            date__in=candidate_days,
            is_break=False,
        )
        for row in existing_rows:
            hours_by_day[row.date] += float(row.duration)

        overdue_rows = overdue_task_remaining_rows(user, reference_date=reference_date)
        overdue_plan_ids = [int(row.id) for row, _ in overdue_rows]
        locked_overdue = {
            int(row.id): row
            for row in StudyPlan.objects.select_for_update().filter(user=user, id__in=overdue_plan_ids)
        }

        for stale_row, remaining_hours in overdue_rows:
            row = locked_overdue.get(int(stale_row.id))
            if row is None:
                skipped += 1
                continue
            planned_hours = float(row.duration)
            already_done_hours = (
                float(row.actual_duration)
                if row.actual_duration is not None
                else (planned_hours if row.completed else 0.0)
            )
            remaining_hours = _round_quarter(float(remaining_hours))
            if remaining_hours <= 0:
                skipped += 1
                continue
            remaining_hours = max(0.25, remaining_hours)

            available_days = [
                day_value
                for day_value in candidate_days
                if hours_by_day[day_value] + remaining_hours <= daily_limit + 0.001
            ]
            if not available_days:
                skipped += 1
                continue

            target_day = min(available_days, key=lambda day_value: (hours_by_day[day_value], day_value))
            old_day = row.date
            day_max_order = (
                StudyPlan.objects.filter(user=user, date=target_day)
                .exclude(id=row.id)
                .aggregate(max_order=Max("display_order"))
                .get("max_order")
                or 0
            )
            row.date = target_day
            row.duration = Decimal(str(remaining_hours))
            row.display_order = int(day_max_order) + 10
            row.start_slot = None
            if row.actual_duration is not None:
                row.actual_duration = None
            if row.source != StudyPlan.MANUAL:
                row.source = StudyPlan.CARRYOVER
            if already_done_hours > 0:
                note = (
                    f"Carryover of remaining {remaining_hours:.2f}h from {old_day.isoformat()} "
                    f"({already_done_hours:.2f}h already done)."
                )
            else:
                note = f"Rescheduled from {old_day.isoformat()}."
            row.notes = f"{note} {row.notes}".strip()[:250]
            row.save(
                update_fields=[
                    "date",
                    "duration",
                    "display_order",
                    "start_slot",
                    "actual_duration",
                    "source",
                    "notes",
                ]
            )

            moved += 1
            hours_by_day[target_day] += remaining_hours

    return {"moved": moved, "skipped": skipped}
