from django.db import DatabaseError, transaction

from .core import *  # noqa: F401,F403
from .core import (  # noqa: F401
    _auto_replan_current_week,
    _available_day_capacity_minutes,
    _build_course_tips,
    _build_duration_task_rows,
    _build_plan_update_safety_report,
    _build_recommendation_items,
    _build_recommendation_summary,
    _build_timetable_profile,
    _default_end_time,
    _duration_recommendation_fingerprint,
    _extract_single_slot_fragment,
    _find_free_slot,
    _format_period_hours_label,
    _get_or_create_day_periods,
    _is_duration_recommendation_actionable,
    _merge_intervals,
    _next_display_order,
    _normalize_day_display_order,
    _overflow_minutes_for_plan_update,
    _period_hours_for_preference,
    _planned_minutes_for_day,
    _recommendation_visibility_fingerprint,
    _slot_span_for_task_duration,
    _suggest_move_targets_for_task,
    _suggest_period_length_minutes,
    _time_to_minutes,
    _topic_progress_snapshot,
)
from .input_parsers import (
    hours_to_display_minutes as _hours_to_display_minutes,
    parse_duration_fields as _parse_duration_fields,
    parse_manual_priority as _parse_manual_priority,
    parse_positive_int as _parse_positive_int,
    parse_topic_hours_value as _parse_topic_hours_value,
)

MAX_TIMETABLE_PERIOD_COLUMNS = 48


def _apply_day_priority_order(user, day_value):
    rows = list(
        StudyPlan.objects.filter(user=user, date=day_value)
        .order_by("display_order", "id")
    )
    if not rows:
        return

    rows.sort(
        key=lambda row: (
            1 if row.is_break else 0,
            -(int(row.manual_priority) if row.manual_priority is not None else 0),
            -(float(row.priority_score or 0.0)),
            int(row.display_order or 0),
            int(row.id or 0),
        )
    )
    for index, row in enumerate(rows, start=1):
        row.display_order = index * 10
    StudyPlan.objects.bulk_update(rows, ["display_order"])


@login_required
def study_input(request):
    preference, _ = StudyPreference.objects.get_or_create(user=request.user)
    refresh_activity_notifications(
        request.user,
        retention_days=getattr(preference, "notification_retention_days", 60),
        reference_dt=timezone.now(),
        lookahead_days=2,
    )
    day_periods = _get_or_create_day_periods(request.user, preference)
    day_period_hour_choices = [
        {"value": f"{hour:02d}:00", "label": f"{hour:02d}.00"}
        for hour in range(24)
    ]
    subject_form = SubjectForm()
    preference_form = StudyPreferenceForm(instance=preference)
    busy_form = BusyPeriodForm()

    def _save_day_periods(post_data):
        updates = []
        any_enabled = False
        period_map = {row.weekday: row for row in _get_or_create_day_periods(request.user, preference)}
        for weekday in range(7):
            row = period_map.get(weekday)
            if row is None:
                continue
            enabled = post_data.get(f"enabled_{weekday}") == "on"
            start_raw = post_data.get(f"start_{weekday}", "").strip()
            end_raw = post_data.get(f"end_{weekday}", "").strip()
            try:
                start_value = time.fromisoformat(start_raw)
                end_value = time.fromisoformat(end_raw)
            except ValueError:
                messages.error(request, f"Invalid time format for {row.get_weekday_display()}.")
                return False
            if start_value >= end_value:
                messages.error(request, f"End time must be later than start time for {row.get_weekday_display()}.")
                return False

            row.is_enabled = enabled
            row.start_time = start_value
            row.end_time = end_value
            any_enabled = any_enabled or enabled
            updates.append(row)

        if not any_enabled:
            messages.error(request, "Enable at least one study day period.")
            return False

        StudyDayPeriod.objects.bulk_update(updates, ["is_enabled", "start_time", "end_time"])
        return True

    if request.method == "POST":
        action = (request.POST.get("action") or "").strip()
        allowed_actions = {
            "add_subject",
            "delete_subject",
            "add_topic",
            "update_topic",
            "delete_topic",
            "add_busy_period",
            "delete_busy_period",
            "save_preferences",
            "generate_plan",
            "save_day_periods",
        }
        if action not in allowed_actions:
            messages.error(request, "Invalid action.")
            return redirect("study_input")

        if action == "add_subject":
            subject_form = SubjectForm(request.POST)
            if subject_form.is_valid():
                subject = subject_form.save(commit=False)
                subject.user = request.user
                subject.save()
                refresh_deadline_notifications(
                    request.user,
                    list(Subject.objects.filter(user=request.user)),
                    preference,
                    reference_date=date.today(),
                )
                messages.success(request, "Subject added.")
                return redirect("study_input")

        if action == "delete_subject":
            subject_id = _parse_positive_int(request.POST.get("subject_id"))
            if subject_id is None:
                messages.error(request, "Invalid subject id.")
                return redirect("study_input")
            subject = get_object_or_404(
                Subject,
                id=subject_id,
                user=request.user,
            )
            subject.delete()
            refresh_deadline_notifications(
                request.user,
                list(Subject.objects.filter(user=request.user)),
                preference,
                reference_date=date.today(),
            )
            messages.success(request, "Subject removed.")
            return redirect("study_input")

        if action == "add_topic":
            topic_subject_id = _parse_positive_int(request.POST.get("topic_subject_id"))
            if topic_subject_id is None:
                messages.error(request, "Invalid subject id.")
                return redirect("study_input")
            subject = get_object_or_404(
                Subject,
                id=topic_subject_id,
                user=request.user,
            )
            title = request.POST.get("topic_title", "").strip()
            target_minutes_raw = request.POST.get("topic_target_minutes", "").strip()
            completed_minutes_raw = request.POST.get("topic_completed_minutes", "").strip()
            target_raw = request.POST.get("topic_target_hours", "").strip()
            completed_raw = request.POST.get("topic_completed_hours", "").strip()
            confidence_raw = request.POST.get("topic_confidence", "").strip() or "3"

            if not title:
                messages.error(request, "Topic title cannot be empty.")
                return redirect("study_input")

            try:
                target_hours = _parse_topic_hours_value(
                    target_minutes_raw,
                    target_raw,
                    allow_zero=False,
                )
                completed_hours = _parse_topic_hours_value(
                    completed_minutes_raw,
                    completed_raw,
                    default_hours=0.0,
                    allow_zero=True,
                )
                confidence_level = int(confidence_raw)
                if confidence_level < 1 or confidence_level > 5:
                    raise ValueError
            except ValueError:
                messages.error(
                    request,
                    "Invalid topic values. Target must be >0, completed >=0, and confidence 1-5.",
                )
                return redirect("study_input")

            try:
                SubjectTopic.objects.create(
                    subject=subject,
                    title=title,
                    target_hours=round(target_hours, 2),
                    completed_hours=round(completed_hours, 2),
                    confidence_level=confidence_level,
                )
            except IntegrityError:
                messages.error(request, "Topic already exists for this subject.")
                return redirect("study_input")

            messages.success(request, "Syllabus topic added.")
            return redirect("study_input")

        if action == "update_topic":
            topic_id = _parse_positive_int(request.POST.get("topic_id"))
            if topic_id is None:
                messages.error(request, "Invalid topic id.")
                return redirect("study_input")
            topic = get_object_or_404(
                SubjectTopic,
                id=topic_id,
                subject__user=request.user,
            )
            title = request.POST.get("topic_title", "").strip() or topic.title
            target_minutes_raw = request.POST.get("topic_target_minutes", "").strip()
            completed_minutes_raw = request.POST.get("topic_completed_minutes", "").strip()
            target_raw = request.POST.get("topic_target_hours", "").strip()
            completed_raw = request.POST.get("topic_completed_hours", "").strip()
            confidence_raw = request.POST.get("topic_confidence", "").strip()

            try:
                target_hours = _parse_topic_hours_value(
                    target_minutes_raw,
                    target_raw,
                    default_hours=topic.target_hours,
                    allow_zero=False,
                )
                completed_hours = _parse_topic_hours_value(
                    completed_minutes_raw,
                    completed_raw,
                    default_hours=topic.completed_hours,
                    allow_zero=True,
                )
                confidence_level = int(confidence_raw if confidence_raw != "" else topic.confidence_level)
                if confidence_level < 1 or confidence_level > 5:
                    raise ValueError
            except ValueError:
                messages.error(
                    request,
                    "Invalid topic values. Target must be >0, completed >=0, and confidence 1-5.",
                )
                return redirect("study_input")

            topic.title = title
            topic.target_hours = round(target_hours, 2)
            topic.completed_hours = round(completed_hours, 2)
            topic.confidence_level = confidence_level
            topic.save(update_fields=["title", "target_hours", "completed_hours", "confidence_level"])
            messages.success(request, "Syllabus topic updated.")
            return redirect("study_input")

        if action == "delete_topic":
            topic_id = _parse_positive_int(request.POST.get("topic_id"))
            if topic_id is None:
                messages.error(request, "Invalid topic id.")
                return redirect("study_input")
            topic = get_object_or_404(
                SubjectTopic,
                id=topic_id,
                subject__user=request.user,
            )
            topic.delete()
            messages.success(request, "Syllabus topic removed.")
            return redirect("study_input")

        if action == "add_busy_period":
            busy_form = BusyPeriodForm(request.POST)
            if busy_form.is_valid():
                busy_period = busy_form.save(commit=False)
                busy_period.user = request.user
                busy_period.save()
                messages.success(request, "Busy period added.")
                return redirect("study_input")

        if action == "delete_busy_period":
            busy_period_id = _parse_positive_int(request.POST.get("busy_period_id"))
            if busy_period_id is None:
                messages.error(request, "Invalid busy period id.")
                return redirect("study_input")
            busy_period = get_object_or_404(
                BusyPeriod,
                id=busy_period_id,
                user=request.user,
            )
            busy_period.delete()
            messages.success(request, "Busy period removed.")
            return redirect("study_input")

        if action in {"save_preferences", "generate_plan"}:
            preference_form = StudyPreferenceForm(request.POST, instance=preference)
            if preference_form.is_valid():
                preference = preference_form.save()
                if not _save_day_periods(request.POST):
                    day_periods = _get_or_create_day_periods(request.user, preference)
                    # Stay on page and show validation message.
                    action = None

                if action is None:
                    pass
                elif action == "save_preferences":
                    day_periods = _get_or_create_day_periods(request.user, preference)
                    refresh_deadline_notifications(
                        request.user,
                        list(Subject.objects.filter(user=request.user)),
                        preference,
                        reference_date=date.today(),
                    )
                    messages.success(request, "Preferences saved.")
                    return redirect("study_input")

                elif action == "generate_plan":
                    subjects = list(Subject.objects.filter(user=request.user))
                    if not subjects:
                        messages.error(request, "Add at least one subject before generating a plan.")
                        return redirect("study_input")

                    monday, sunday = week_window(date.today())
                    if StudyPlan.objects.filter(user=request.user, date__range=(monday, sunday)).exists():
                        messages.error(
                            request,
                            "A timetable for this week already exists. Delete the old timetable before generating a new one.",
                        )
                        return redirect("generated_plan")

                    if getattr(preference, "adaptive_autotune_enabled", True):
                        latest_day_periods = _get_or_create_day_periods(request.user, preference)
                        suggested_minutes, reason = _suggest_period_length_minutes(preference, latest_day_periods)
                        current_minutes = int(getattr(preference, "period_duration_minutes", 60) or 60)
                        if suggested_minutes != current_minutes:
                            preference.period_duration_minutes = suggested_minutes
                            preference.save(update_fields=["period_duration_minutes"])
                            messages.info(
                                request,
                                (
                                    "AI adjusted period length from "
                                    f"{_format_period_hours_label(current_minutes)} to "
                                    f"{_format_period_hours_label(suggested_minutes)} "
                                    f"because {reason}."
                                ),
                            )

                    generated_rows = generate_study_plan(request.user, subjects, preference, reference_date=date.today())
                    capture_timetable_snapshot(
                        request.user,
                        reason="Generated weekly timetable",
                        reference_date=date.today(),
                    )
                    refresh_deadline_notifications(
                        request.user,
                        subjects,
                        preference,
                        reference_date=date.today(),
                    )
                    study_task_count = len([row for row in generated_rows if not row.is_break])
                    create_activity_notification(
                        request.user,
                        "Weekly Timetable Generated",
                        (
                            f"Generated timetable for {monday.isoformat()} to {sunday.isoformat()} "
                            f"with {study_task_count} study task(s)."
                        ),
                        level=Notification.INFO,
                        retention_days=getattr(preference, "notification_retention_days", 60),
                    )
                    if getattr(preference, "adaptive_autotune_enabled", True):
                        tune_notes = adaptive_tune_notes(request.user, subjects, preference, reference_date=date.today())
                        if tune_notes:
                            messages.info(
                                request,
                                (
                                    "Adaptive auto-tune applied based on recent performance. "
                                    f"Top update: {tune_notes[0]}"
                                ),
                            )
                    messages.success(request, "New weekly study plan generated.")
                    return redirect("generated_plan")

        if action == "save_day_periods":
            if _save_day_periods(request.POST):
                messages.success(request, "Daily study periods saved.")
                return redirect("study_input")

    subjects = list(Subject.objects.filter(user=request.user))
    busy_periods = BusyPeriod.objects.filter(user=request.user).order_by("date", "start_time", "id")[:20]
    topic_rows, topic_subject_rows, topic_overall = _topic_progress_snapshot(request.user)
    monday, sunday = week_window(date.today())
    has_current_timetable = StudyPlan.objects.filter(user=request.user, date__range=(monday, sunday)).exists()
    enabled_day_period_count = sum(1 for row in day_periods if row.is_enabled)
    upcoming_activity_count = BusyPeriod.objects.filter(
        user=request.user,
        date__gte=date.today(),
        date__lte=date.today() + timedelta(days=7),
    ).count()
    course_tips = (
        _build_course_tips(subjects, preference, day_periods=day_periods, reference_date=date.today())
        if subjects
        else []
    )
    context = {
        "subject_form": subject_form,
        "preference_form": preference_form,
        "busy_form": busy_form,
        "subjects": subjects,
        "busy_periods": busy_periods,
        "topic_rows": topic_rows,
        "topic_subject_rows": topic_subject_rows,
        "topic_overall": topic_overall,
        "day_periods": day_periods,
        "course_tips": course_tips,
        "preference": preference,
        "has_current_timetable": has_current_timetable,
        "enabled_day_period_count": enabled_day_period_count,
        "upcoming_activity_count": upcoming_activity_count,
        "day_period_hour_choices": day_period_hour_choices,
    }
    return render(request, "planner/study_input.html", context)


@login_required

def generated_plan(request):
    monday, sunday = week_window(date.today())
    preference, _ = StudyPreference.objects.get_or_create(user=request.user)
    if request.method == "POST":
        action = (request.POST.get("action") or "").strip()
        if action != "regenerate_plan":
            messages.error(request, "Invalid action.")
            return redirect("generated_plan")

        subjects = list(Subject.objects.filter(user=request.user))
        if not subjects:
            messages.error(request, "Add at least one subject before regenerating a plan.")
            return redirect("generated_plan")

        try:
            with transaction.atomic():
                existing_week_qs = StudyPlan.objects.select_for_update().filter(
                    user=request.user,
                    date__range=(monday, sunday),
                )
                had_existing = existing_week_qs.exists()
                if had_existing:
                    capture_timetable_snapshot(
                        request.user,
                        reason="Regenerate weekly timetable",
                        reference_date=date.today(),
                    )
                    existing_week_qs.delete()

                if getattr(preference, "adaptive_autotune_enabled", True):
                    latest_day_periods = _get_or_create_day_periods(request.user, preference)
                    suggested_minutes, reason = _suggest_period_length_minutes(preference, latest_day_periods)
                    current_minutes = int(getattr(preference, "period_duration_minutes", 60) or 60)
                    if suggested_minutes != current_minutes:
                        preference.period_duration_minutes = suggested_minutes
                        preference.save(update_fields=["period_duration_minutes"])
                        messages.info(
                            request,
                            (
                                "AI adjusted period length from "
                                f"{_format_period_hours_label(current_minutes)} to "
                                f"{_format_period_hours_label(suggested_minutes)} "
                                f"because {reason}."
                            ),
                        )

                generated_rows = generate_study_plan(
                    request.user,
                    subjects,
                    preference,
                    reference_date=date.today(),
                )
        except DatabaseError:
            messages.error(request, "Could not regenerate timetable right now. Please try again.")
            return redirect("generated_plan")

        refresh_deadline_notifications(
            request.user,
            subjects,
            preference,
            reference_date=date.today(),
        )
        study_task_count = len([row for row in generated_rows if not row.is_break])
        create_activity_notification(
            request.user,
            "Weekly Timetable Regenerated",
            (
                f"Regenerated timetable for {monday.isoformat()} to {sunday.isoformat()} "
                f"with {study_task_count} study task(s)."
            ),
            level=Notification.INFO,
            retention_days=getattr(preference, "notification_retention_days", 60),
        )
        messages.success(request, "Weekly timetable regenerated.")
        return redirect("generated_plan")

    plans = list(
        StudyPlan.objects.filter(
            user=request.user,
            date__range=(monday, sunday),
        )
        .select_related("subject")
        .order_by("date", "display_order", "id")
    )

    grouped = defaultdict(list)
    total_hours = 0.0
    subject_notes = {}
    for plan in plans:
        grouped[plan.date].append(plan)
        if not plan.is_break:
            total_hours += float(plan.duration)
            if plan.subject:
                subject_notes[plan.subject.id] = plan.subject

    burnout_info = burnout_warning_for_plans(plans)
    refresh_activity_notifications(
        request.user,
        retention_days=getattr(preference, "notification_retention_days", 60),
        reference_dt=timezone.now(),
        lookahead_days=2,
    )
    day_period_rows = _get_or_create_day_periods(request.user, preference)
    course_tips = _build_course_tips(
        list(subject_notes.values()),
        preference,
        day_periods=day_period_rows,
        reference_date=date.today(),
    )
    auto_tune_notes = adaptive_tune_notes(
        request.user,
        list(subject_notes.values()),
        preference,
        reference_date=date.today(),
    )
    snapshot_count = timetable_snapshot_count(request.user, reference_date=date.today())
    total_snapshot_count = request.user.timetable_snapshots.count()
    snapshot_history = timetable_snapshot_history(request.user, reference_date=date.today(), limit=20)
    period_by_weekday = {row.weekday: row for row in day_period_rows}
    extra_rows = list(
        ExtraStudyPeriod.objects.filter(user=request.user, date__range=(monday, sunday)).order_by(
            "date", "start_time", "id"
        )
    )
    extras_by_day = defaultdict(list)
    for row in extra_rows:
        extras_by_day[row.date].append(row)

    base_hour_map = {
        StudyPreference.MORNING: 8,
        StudyPreference.AFTERNOON: 13,
        StudyPreference.NIGHT: 19,
    }
    fallback_start_hour = base_hour_map.get(preference.preferred_study_time, 13)
    fallback_start = preference.preferred_start_time or time(hour=fallback_start_hour)
    fallback_end = _default_end_time(fallback_start, float(preference.hours_available_per_day))

    day_window_minutes = {}
    for day in (monday + timedelta(days=offset) for offset in range(7)):
        row = period_by_weekday.get(day.weekday())
        availability = []
        labels = []
        if row and row.is_enabled:
            start_mins = _time_to_minutes(row.start_time)
            end_mins = _time_to_minutes(row.end_time)
            if end_mins > start_mins:
                availability.append((start_mins, end_mins))
                labels.append(f"{row.start_time.strftime('%H.%M')}-{row.end_time.strftime('%H.%M')}")

        for extra in extras_by_day.get(day, []):
            start_mins = _time_to_minutes(extra.start_time)
            end_mins = _time_to_minutes(extra.end_time)
            if end_mins > start_mins:
                availability.append((start_mins, end_mins))
                labels.append(f"extra {extra.start_time.strftime('%H.%M')}-{extra.end_time.strftime('%H.%M')}")

        merged = _merge_intervals(availability)
        if merged:
            day_start = merged[0][0]
            day_end = merged[-1][1]
            label = " + ".join(labels)
            enabled = True
        else:
            day_start = _time_to_minutes(fallback_start)
            day_end = _time_to_minutes(fallback_end)
            if day_end <= day_start:
                day_end = day_start + 60
            label = f"{fallback_start.strftime('%H.%M')} - {fallback_end.strftime('%H.%M')}"
            enabled = False
        day_window_minutes[day] = {
            "enabled": enabled,
            "start": day_start,
            "end": day_end,
            "label": label,
        }

    period_hours = _period_hours_for_preference(preference)
    period_minutes = int(period_hours * 60)
    transition_gap_minutes = min(10, max(0, int(getattr(preference, "transition_gap_minutes", 5) or 0)))
    slot_stride_minutes = period_minutes + transition_gap_minutes

    base_minutes = min(day_window_minutes[day]["start"] for day in day_window_minutes)
    busy_rows = BusyPeriod.objects.filter(user=request.user, date__range=(monday, sunday)).order_by("date", "start_time", "id")
    busy_by_day = defaultdict(list)
    for busy in busy_rows:
        busy_by_day[busy.date].append(busy)

    max_period_needed = 0
    for day in (monday + timedelta(days=offset) for offset in range(7)):
        day_start = day_window_minutes[day]["start"]
        day_end = day_window_minutes[day]["end"]
        window_start_slot = max(0, math.ceil((day_start - base_minutes) / slot_stride_minutes))
        window_end_slot = max(
            window_start_slot + 1,
            math.floor((day_end - base_minutes + transition_gap_minutes) / slot_stride_minutes),
        )

        day_plan_slots = sum(max(1, math.ceil(float(row.duration) / period_hours)) for row in grouped.get(day, []))
        busy_slots = 0
        for busy in busy_by_day.get(day, []):
            start_mins = busy.start_time.hour * 60 + busy.start_time.minute
            end_mins = busy.end_time.hour * 60 + busy.end_time.minute
            busy_slots += max(1, math.ceil((end_mins - start_mins) / slot_stride_minutes))

        anchored_required = 0
        for row in grouped.get(day, []):
            span = _slot_span_for_task_duration(row.duration, period_hours)
            if row.start_slot is not None:
                anchored_required = max(anchored_required, int(row.start_slot) + span)

        required = max(window_end_slot, window_start_slot + day_plan_slots + busy_slots, anchored_required)
        max_period_needed = max(max_period_needed, required)

    period_count = max(4, min(MAX_TIMETABLE_PERIOD_COLUMNS, max_period_needed if max_period_needed else 4))

    period_headers = []
    for index in range(period_count):
        slot_start_minutes = base_minutes + (index * slot_stride_minutes)
        slot_end_minutes = slot_start_minutes + period_minutes
        slot_start = (datetime.combine(monday, time.min) + timedelta(minutes=slot_start_minutes)).time()
        slot_end = (datetime.combine(monday, time.min) + timedelta(minutes=slot_end_minutes)).time()
        period_headers.append(
            {
                "label": f"P{index + 1}",
                "range": f"{slot_start.strftime('%H.%M')} - {slot_end.strftime('%H.%M')}",
            }
        )

    timetable_rows = []
    for day in (monday + timedelta(days=offset) for offset in range(7)):
        day_plans = grouped.get(day, [])
        day_busy = busy_by_day.get(day, [])
        day_meta = day_window_minutes[day]
        day_start_slot = max(0, math.ceil((day_meta["start"] - base_minutes) / slot_stride_minutes))
        day_end_slot = max(
            day_start_slot + 1,
            math.floor((day_meta["end"] - base_minutes + transition_gap_minutes) / slot_stride_minutes),
        )
        day_end_slot = min(period_count, day_end_slot)

        slots = [{"kind": "free"} for _ in range(period_count)]

        for busy in day_busy:
            busy_start = busy.start_time.hour * 60 + busy.start_time.minute
            busy_end = busy.end_time.hour * 60 + busy.end_time.minute
            start_slot = math.floor((busy_start - base_minutes) / slot_stride_minutes)
            end_slot = math.ceil((busy_end - base_minutes) / slot_stride_minutes)
            end_slot = max(start_slot + 1, end_slot)
            visible_start_slot = max(0, start_slot)
            visible_end_slot = min(period_count, end_slot)
            if visible_start_slot >= visible_end_slot:
                continue
            end_slot_index = visible_end_slot - 1
            start_slot_start_minutes = base_minutes + (visible_start_slot * slot_stride_minutes)
            end_slot_end_minutes = base_minutes + (end_slot_index * slot_stride_minutes) + period_minutes
            event_start_label = (
                f"{busy_start // 60:02d}:{busy_start % 60:02d}"
                if busy_start != start_slot_start_minutes
                else ""
            )
            event_end_label = (
                f"{busy_end // 60:02d}:{busy_end % 60:02d}"
                if busy_end != end_slot_end_minutes
                else ""
            )
            for idx in range(visible_start_slot, visible_end_slot):
                slots[idx] = {
                    "kind": "busy",
                    "title": busy.title,
                    "is_start": idx == visible_start_slot,
                    "is_end": idx == end_slot_index,
                    "event_start_time": event_start_label if idx == visible_start_slot else "",
                    "event_end_time": event_end_label if idx == end_slot_index else "",
                }

        ordered_plans = sorted(
            day_plans,
            key=lambda row: (
                row.start_slot is None,
                row.start_slot if row.start_slot is not None else 10**6,
                row.display_order,
                row.id,
            ),
        )

        for plan in ordered_plans:
            span = _slot_span_for_task_duration(plan.duration, period_hours)
            preferred = plan.start_slot if plan.start_slot is not None else None
            start_slot = None
            if preferred is not None:
                preferred = int(preferred)
                if preferred < day_start_slot:
                    preferred = day_start_slot
                if preferred >= day_end_slot:
                    start_slot = _find_free_slot(
                        slots,
                        span,
                        day_end_slot,
                        period_count,
                        preferred=preferred,
                    )
                else:
                    start_slot = _find_free_slot(
                        slots,
                        span,
                        day_start_slot,
                        day_end_slot,
                        preferred=preferred,
                    )
            if start_slot is None:
                start_slot = _find_free_slot(slots, span, day_start_slot, day_end_slot, preferred=None)
            if start_slot is None and day_end_slot < period_count:
                start_slot = _find_free_slot(slots, span, day_end_slot, period_count, preferred=None)
            if start_slot is None:
                continue

            kind = "break" if plan.is_break else "task"
            slot_start_minutes = base_minutes + (start_slot * slot_stride_minutes)
            task_start_minutes = max(slot_start_minutes, day_meta["start"])
            task_start_time = f"{task_start_minutes // 60:02d}:{task_start_minutes % 60:02d}"
            task_end_minutes = task_start_minutes
            task_end_slot = start_slot
            remaining_study_minutes = max(1, int(round(float(plan.duration) * 60)))
            cursor_slot = start_slot
            cursor_minutes = task_start_minutes
            while cursor_slot < period_count and remaining_study_minutes > 0:
                cursor_slot_start = base_minutes + (cursor_slot * slot_stride_minutes)
                cursor_slot_end = cursor_slot_start + period_minutes
                segment_start = cursor_minutes if cursor_slot == start_slot else cursor_slot_start
                available_minutes = max(0, cursor_slot_end - segment_start)
                if available_minutes <= 0:
                    cursor_slot += 1
                    cursor_minutes = base_minutes + (cursor_slot * slot_stride_minutes)
                    continue
                consumed_minutes = min(remaining_study_minutes, available_minutes)
                task_end_minutes = segment_start + consumed_minutes
                task_end_slot = cursor_slot
                remaining_study_minutes -= consumed_minutes
                if remaining_study_minutes <= 0:
                    break
                cursor_slot += 1
                cursor_minutes = base_minutes + (cursor_slot * slot_stride_minutes)
            for offset_idx in range(span):
                slot_idx = start_slot + offset_idx
                if slot_idx >= period_count:
                    break
                slot_end_minutes = base_minutes + (slot_idx * slot_stride_minutes) + period_minutes
                slots[slot_idx] = {
                    "kind": kind,
                    "title": "Break" if plan.is_break else plan.title,
                    "plan_id": plan.id if not plan.is_break else None,
                    "is_start": offset_idx == 0,
                    "is_end": slot_idx == task_end_slot,
                    "task_subject": plan.subject.name if plan.subject else "General",
                    "task_date": plan.date.isoformat(),
                    "task_duration": float(plan.duration),
                    "task_notes": plan.notes or "",
                    "task_completed": bool(plan.completed),
                    "task_start_time": (
                        task_start_time
                        if (
                            offset_idx == 0
                            and kind == "task"
                            and task_start_minutes != slot_start_minutes
                        )
                        else ""
                    ),
                    "task_end_time": (
                        f"{task_end_minutes // 60:02d}:{task_end_minutes % 60:02d}"
                        if (
                            kind == "task"
                            and slot_idx == task_end_slot
                            and task_end_minutes != slot_end_minutes
                        )
                        else ""
                    ),
                }

        for idx in range(period_count):
            if day_start_slot <= idx < day_end_slot:
                continue
            if slots[idx]["kind"] == "free":
                slots[idx] = {"kind": "outside"}

        cells = []
        for slot_idx in range(period_count):
            slot = slots[slot_idx]
            kind = slot["kind"]
            cells.append(
                {
                    "title": slot.get("title", ""),
                    "colspan": 1,
                    "slot_start": slot_idx,
                    "plan_id": slot.get("plan_id"),
                    "task_subject": slot.get("task_subject", ""),
                    "task_date": slot.get("task_date", ""),
                    "task_duration": slot.get("task_duration", ""),
                    "task_notes": slot.get("task_notes", ""),
                    "task_completed": slot.get("task_completed", False),
                    "task_start_time": slot.get("task_start_time", ""),
                    "task_end_time": slot.get("task_end_time", ""),
                    "is_task_start": kind == "task" and slot.get("is_start", False),
                    "is_task_end": kind == "task" and slot.get("is_end", False),
                    "event_start_time": slot.get("event_start_time", ""),
                    "event_end_time": slot.get("event_end_time", ""),
                    "is_event_start": kind == "busy" and slot.get("is_start", False),
                    "is_event_end": kind == "busy" and slot.get("is_end", False),
                    "is_break": kind == "break",
                    "is_busy": kind == "busy",
                    "is_completed": bool(slot.get("task_completed", False)) and kind == "task",
                    "is_gap": kind == "transition",
                    "is_empty": kind in {"outside", "free"},
                    "is_outside": kind == "outside",
                    "is_task_continuation": kind == "task" and not slot.get("is_start", False),
                }
            )

        timetable_rows.append(
            {
                "day_label": day.strftime("%A"),
                "day_date": day,
                "day_period_label": day_meta["label"],
                "day_period_enabled": day_meta["enabled"],
                "cells": cells,
            }
        )

    has_timetable_content = bool(plans or busy_rows)
    recommendation_summary = _build_recommendation_summary(request.user, plans, burnout_info)
    recommendation_summary.update(_build_timetable_profile(plans, day_window_minutes, monday))
    recommendation_result = generate_study_recommendations(preference, recommendation_summary)
    recommendation_items = _build_recommendation_items(recommendation_result["recommendations"], recommendation_summary)
    summary_fingerprint = _recommendation_visibility_fingerprint(request.user, plans, burnout_info)
    applied_fingerprint = request.session.get("applied_recommendation_fingerprint")

    if applied_fingerprint == summary_fingerprint:
        suggested_updates = {}
        suggested_update_descriptions = []
    else:
        suggested_updates = build_preference_updates(preference, recommendation_summary)
        suggested_update_descriptions = describe_preference_updates(preference, suggested_updates)
    recommendation_source = (
        f"AI Assist ({recommendation_result['provider']})"
        if recommendation_result["used_ai"]
        else "Rule-based"
    )

    context = {
        "week_start": monday,
        "week_end": sunday,
        "total_hours": round(total_hours, 2),
        "burnout": burnout_info,
        "course_tips": course_tips,
        "period_headers": period_headers,
        "timetable_rows": timetable_rows,
        "period_duration_hours": round(period_hours, 2),
        "transition_gap_minutes": transition_gap_minutes,
        "has_timetable_content": has_timetable_content,
        "recommendations": recommendation_result["recommendations"],
        "recommendation_items": recommendation_items,
        "recommendation_source": recommendation_source,
        "recommendation_error": recommendation_result["error"],
        "has_suggested_updates": bool(suggested_updates),
        "suggested_update_descriptions": suggested_update_descriptions,
        "auto_tune_notes": auto_tune_notes,
        "snapshot_count": snapshot_count,
        "total_snapshot_count": total_snapshot_count,
        "snapshot_history": snapshot_history,
    }
    return render(request, "planner/generated_plan.html", context)


@login_required

def apply_recommendations(request):
    if request.method != "POST":
        return redirect("generated_plan")

    preference, _ = StudyPreference.objects.get_or_create(user=request.user)
    monday, sunday = week_window(date.today())
    plans = list(
        StudyPlan.objects.filter(
            user=request.user,
            date__range=(monday, sunday),
        )
        .select_related("subject")
        .order_by("date", "display_order", "id")
    )
    burnout_info = burnout_warning_for_plans(plans)
    summary = _build_recommendation_summary(request.user, plans, burnout_info)
    summary_fingerprint = _recommendation_visibility_fingerprint(request.user, plans, burnout_info)
    updates = build_preference_updates(preference, summary)
    allowed_fields = {
        "hours_available_per_day",
        "study_days_per_week",
        "reminder_lead_days",
        "enable_spaced_revision",
    }
    blocked_fields = [field for field in updates.keys() if field not in allowed_fields]
    updates = {field: value for field, value in updates.items() if field in allowed_fields}

    if blocked_fields:
        messages.info(
            request,
            "Time preference changes were not auto-applied. Review and confirm those manually in Preferences.",
        )

    if not updates:
        messages.info(request, "No preference changes needed based on current recommendations.")
        return redirect("generated_plan")

    for field, value in updates.items():
        setattr(preference, field, value)
    preference.save(update_fields=list(updates.keys()))
    request.session["applied_recommendation_fingerprint"] = summary_fingerprint

    messages.success(
        request,
        "Recommendations applied to your preferences. Your study time periods were kept unchanged.",
    )
    return redirect("study_input")


@login_required

def move_plan_task(request):
    if request.method != "POST":
        return JsonResponse({"ok": False, "error": "POST only."}, status=405)

    plan_id_raw = request.POST.get("plan_id", "").strip()
    target_plan_id_raw = request.POST.get("target_plan_id", "").strip()
    target_date_raw = request.POST.get("target_date", "").strip()
    target_slot_raw = request.POST.get("target_slot", "").strip()
    action_mode = request.POST.get("action_mode", "move").strip().lower()
    if action_mode not in {"move", "swap"}:
        return JsonResponse({"ok": False, "error": "Invalid action mode."}, status=400)

    plan_id = _parse_positive_int(plan_id_raw)
    if plan_id is None:
        return JsonResponse({"ok": False, "error": "Invalid task id."}, status=400)

    monday, sunday = week_window(date.today())
    # Keep move validation aligned with generated timetable column capacity.
    max_slot_index = MAX_TIMETABLE_PERIOD_COLUMNS - 1
    try:
        with transaction.atomic():
            plan = (
                StudyPlan.objects.select_for_update()
                .filter(user=request.user, id=plan_id, is_break=False)
                .first()
            )
            if not plan:
                return JsonResponse({"ok": False, "error": "Task not found."}, status=404)
            if not (monday <= plan.date <= sunday):
                return JsonResponse({"ok": False, "error": "Only current-week tasks are draggable."}, status=400)

            if action_mode == "swap":
                target_plan_id = _parse_positive_int(target_plan_id_raw)
                if target_plan_id is None:
                    return JsonResponse({"ok": False, "error": "Invalid target task id."}, status=400)
                if target_plan_id == plan.id:
                    return JsonResponse({"ok": False, "error": "Cannot swap a task with itself."}, status=400)

                target_plan = (
                    StudyPlan.objects.select_for_update()
                    .filter(user=request.user, id=target_plan_id, is_break=False)
                    .first()
                )
                if not target_plan:
                    return JsonResponse({"ok": False, "error": "Drop target not found."}, status=404)
                if not (monday <= target_plan.date <= sunday):
                    return JsonResponse({"ok": False, "error": "Target task is outside current week."}, status=400)

                if target_slot_raw:
                    try:
                        target_slot = int(target_slot_raw)
                    except ValueError:
                        return JsonResponse({"ok": False, "error": "Invalid target slot."}, status=400)
                    if target_slot < 0 or target_slot > max_slot_index:
                        return JsonResponse({"ok": False, "error": "Invalid target slot."}, status=400)

                capture_timetable_snapshot(
                    request.user,
                    reason="Drag swap timetable tasks",
                    reference_date=date.today(),
                )

                source_date = plan.date
                source_slot_value = int(plan.start_slot) if plan.start_slot is not None else 0
                target_date = target_plan.date
                target_slot_value = int(target_plan.start_slot) if target_plan.start_slot is not None else 0

                plan.date = target_date
                plan.start_slot = target_slot_value
                plan.display_order = _next_display_order(request.user, target_date, exclude_plan_id=plan.id)
                target_plan.date = source_date
                target_plan.start_slot = source_slot_value
                target_plan.display_order = _next_display_order(request.user, source_date, exclude_plan_id=target_plan.id)

                plan.save(update_fields=["date", "start_slot", "display_order"])
                target_plan.save(update_fields=["date", "start_slot", "display_order"])
                _apply_day_priority_order(request.user, source_date)
                _apply_day_priority_order(request.user, target_date)
                return JsonResponse({"ok": True, "message": "Tasks swapped."})

            if not target_date_raw:
                return JsonResponse({"ok": False, "error": "Missing target date."}, status=400)

            try:
                target_date = date.fromisoformat(target_date_raw)
            except ValueError:
                return JsonResponse({"ok": False, "error": "Invalid target date."}, status=400)
            if not (monday <= target_date <= sunday):
                return JsonResponse({"ok": False, "error": "Drop target must be in current week."}, status=400)

            target_slot = None
            if target_slot_raw:
                try:
                    target_slot = int(target_slot_raw)
                except ValueError:
                    return JsonResponse({"ok": False, "error": "Invalid target slot."}, status=400)
                if target_slot < 0 or target_slot > max_slot_index:
                    return JsonResponse({"ok": False, "error": "Invalid target slot."}, status=400)

            capture_timetable_snapshot(
                request.user,
                reason="Drag move timetable task",
                reference_date=date.today(),
            )
            old_date = plan.date
            if target_slot is None:
                plan.date = target_date
                plan.display_order = _next_display_order(request.user, target_date, exclude_plan_id=plan.id)
                plan.start_slot = None
                plan.save(update_fields=["date", "display_order", "start_slot"])
            else:
                plan.date = target_date
                plan.start_slot = max(0, target_slot)
                plan.display_order = _next_display_order(request.user, target_date, exclude_plan_id=plan.id)
                plan.save(update_fields=["date", "start_slot", "display_order"])

            _apply_day_priority_order(request.user, old_date)
            if old_date != target_date:
                _apply_day_priority_order(request.user, target_date)

            return JsonResponse({"ok": True, "message": "Task moved."})
    except DatabaseError:
        return JsonResponse(
            {"ok": False, "error": "Could not update timetable right now. Please refresh and try again."},
            status=409,
        )


@login_required

def quick_delete_plan_task(request):
    if request.method != "POST":
        return JsonResponse({"ok": False, "error": "POST only."}, status=405)

    plan_id_raw = request.POST.get("plan_id", "").strip()
    plan_id = _parse_positive_int(plan_id_raw)
    if plan_id is None:
        return JsonResponse({"ok": False, "error": "Invalid task id."}, status=400)
    monday, sunday = week_window(date.today())
    try:
        with transaction.atomic():
            plan = (
                StudyPlan.objects.select_for_update()
                .filter(user=request.user, id=plan_id, is_break=False)
                .first()
            )
            if not plan:
                return JsonResponse({"ok": False, "error": "Task not found."}, status=404)
            if not (monday <= plan.date <= sunday):
                return JsonResponse({"ok": False, "error": "Only current-week tasks can be deleted here."}, status=400)

            capture_timetable_snapshot(
                request.user,
                reason="Quick delete timetable task",
                reference_date=date.today(),
            )
            plan_date = plan.date
            plan.delete()
            _apply_day_priority_order(request.user, plan_date)
            return JsonResponse({"ok": True, "message": "Task deleted."})
    except DatabaseError:
        return JsonResponse(
            {"ok": False, "error": "Could not delete task right now. Please refresh and try again."},
            status=409,
        )


@login_required

def delete_timetable(request):
    if request.method != "POST":
        return redirect("generated_plan")

    monday, sunday = week_window(date.today())
    preference, _ = StudyPreference.objects.get_or_create(user=request.user)
    try:
        with transaction.atomic():
            list(
                StudyPlan.objects.select_for_update().filter(
                    user=request.user,
                    date__range=(monday, sunday),
                )
            )
            capture_timetable_snapshot(
                request.user,
                reason="Delete weekly timetable",
                reference_date=date.today(),
            )
            deleted, _ = StudyPlan.objects.filter(user=request.user, date__range=(monday, sunday)).delete()
    except DatabaseError:
        messages.error(request, "Could not delete timetable right now. Please try again.")
        return redirect("study_input")

    if deleted:
        create_activity_notification(
            request.user,
            "Timetable Deleted",
            f"Deleted current timetable for {monday.isoformat()} to {sunday.isoformat()}.",
            level=Notification.WARNING,
            retention_days=getattr(preference, "notification_retention_days", 60),
        )
        messages.success(request, "Old timetable deleted. You can generate a new one now.")
    else:
        messages.info(request, "No timetable found for this week.")
    return redirect("study_input")


@login_required

def undo_last_timetable_change(request):
    if request.method != "POST":
        return redirect("generated_plan")

    next_url = request.POST.get("next", "").strip()
    if not next_url.startswith("/"):
        next_url = reverse("generated_plan")

    history_action = request.POST.get("history_action", "undo").strip().lower()
    if history_action not in {"undo", "delete_snapshot", "clear_history", "clear_all_history"}:
        messages.error(request, "Invalid history action.")
        return redirect(next_url)
    if history_action == "delete_snapshot":
        snapshot_id = _parse_positive_int(request.POST.get("snapshot_id"))
        if snapshot_id is None:
            messages.error(request, "Invalid history entry.")
            return redirect(next_url)
        try:
            result = delete_timetable_snapshot(
                request.user,
                snapshot_id,
                reference_date=date.today(),
            )
        except DatabaseError:
            messages.error(request, "Could not delete this history entry right now.")
            return redirect(next_url)
        if result.get("ok"):
            messages.success(request, "History entry deleted.")
        elif result.get("reason") == "invalid_id":
            messages.error(request, "Invalid history entry.")
        else:
            messages.info(request, "History entry not found.")
        return redirect(next_url)

    if history_action == "clear_history":
        try:
            deleted_count = clear_timetable_snapshots(request.user, reference_date=date.today())
        except DatabaseError:
            messages.error(request, "Could not clear history right now.")
            return redirect(next_url)
        if deleted_count:
            messages.success(request, f"Cleared {deleted_count} history entr{'y' if deleted_count == 1 else 'ies'}.")
        else:
            messages.info(request, "No history entries to clear.")
        return redirect(next_url)

    if history_action == "clear_all_history":
        try:
            deleted_count = clear_all_timetable_snapshots(request.user)
        except DatabaseError:
            messages.error(request, "Could not delete all history right now.")
            return redirect(next_url)
        if deleted_count:
            messages.success(
                request,
                f"Deleted all history ({deleted_count} entr{'y' if deleted_count == 1 else 'ies'}).",
            )
        else:
            messages.info(request, "No history entries to delete.")
        return redirect(next_url)

    try:
        result = restore_latest_timetable_snapshot(request.user, reference_date=date.today())
    except DatabaseError:
        messages.error(request, "Could not undo timetable right now. Please try again.")
        return redirect(next_url)
    preference, _ = StudyPreference.objects.get_or_create(user=request.user)
    if not result.get("ok"):
        messages.info(request, "No saved timetable version to undo.")
        return redirect(next_url)

    create_activity_notification(
        request.user,
        "Timetable Undo Applied",
        "Restored the most recent saved timetable version for this week.",
        level=Notification.INFO,
        retention_days=getattr(preference, "notification_retention_days", 60),
    )
    messages.success(request, "Restored previous timetable version.")
    return redirect(next_url)


@login_required
def auto_clear_timetable_history(request):
    if request.method != "POST":
        return JsonResponse({"ok": False, "error": "POST only."}, status=405)

    try:
        deleted_count = clear_all_timetable_snapshots(request.user)
    except DatabaseError:
        return JsonResponse(
            {"ok": False, "error": "Could not clear snapshot history right now."},
            status=409,
        )
    return JsonResponse({"ok": True, "deleted": deleted_count})


@login_required

def edit_schedule(request):
    pending_session_key = "pending_overflow_update"
    replan_feedback_session_key = "auto_replan_unplaced_tasks"
    safety_feedback_session_key = "schedule_safety_feedback"
    today_value = date.today()
    editable_week_start, editable_week_end = week_window(today_value)
    editable_overdue_rows = overdue_task_remaining_rows(request.user, reference_date=today_value)
    editable_unresolved_past_plan_ids = {row.id for row, _ in editable_overdue_rows}
    pref_for_reminders, _ = StudyPreference.objects.get_or_create(user=request.user)
    refresh_activity_notifications(
        request.user,
        retention_days=getattr(pref_for_reminders, "notification_retention_days", 60),
        reference_dt=timezone.now(),
        lookahead_days=2,
    )
    snapshot_state = {"taken": False}

    def _capture_snapshot(reason):
        if snapshot_state["taken"]:
            return
        capture_timetable_snapshot(
            request.user,
            reason=reason,
            reference_date=date.today(),
        )
        snapshot_state["taken"] = True

    def _clear_duration_recommendations_cache(clear_applied=False):
        if "duration_recommendations" in request.session:
            request.session.pop("duration_recommendations", None)
        if clear_applied and "duration_recommendations_applied_fingerprint" in request.session:
            request.session.pop("duration_recommendations_applied_fingerprint", None)

    def _set_safety_feedback(payload):
        request.session[safety_feedback_session_key] = payload

    def _clear_safety_feedback():
        request.session.pop(safety_feedback_session_key, None)

    def _apply_plan_update(
        plan_obj,
        title,
        duration_value,
        parsed_date,
        actual_duration_value,
        notes,
        manual_priority_value,
    ):
        plan_obj.title = title
        plan_obj.duration = duration_value
        plan_obj.date = parsed_date
        plan_obj.actual_duration = actual_duration_value
        plan_obj.notes = notes[:250]
        plan_obj.manual_priority = manual_priority_value
        update_fields = ["title", "duration", "date", "actual_duration", "notes", "manual_priority"]
        if plan_obj.completed and plan_obj.actual_duration is None:
            plan_obj.actual_duration = plan_obj.duration
            update_fields.append("actual_duration")
        if plan_obj.actual_duration is not None and not plan_obj.completed:
            if float(plan_obj.actual_duration) >= float(plan_obj.duration) * 0.8:
                plan_obj.completed = True
                plan_obj.completed_at = timezone.now()
                update_fields.extend(["completed", "completed_at"])
        plan_obj.save(update_fields=update_fields)

    def _load_pending_update():
        pending = request.session.get(pending_session_key)
        if not pending:
            return None
        try:
            pending_plan_id = int(pending.get("plan_id"))
            pending_date = date.fromisoformat(pending.get("date"))
            pending_duration = float(pending.get("duration"))
            pending_title = str(pending.get("title", "")).strip()
            pending_notes = str(pending.get("notes", ""))
            pending_actual_raw = pending.get("actual_duration")
            pending_actual = float(pending_actual_raw) if pending_actual_raw not in (None, "") else None
            pending_manual_priority = _parse_manual_priority(pending.get("manual_priority"))
            if pending.get("manual_priority") not in (None, "", "auto", "none", "null") and pending_manual_priority is None:
                raise ValueError
        except (TypeError, ValueError):
            request.session.pop(pending_session_key, None)
            return None

        plan = StudyPlan.objects.filter(id=pending_plan_id, user=request.user).first()
        if not plan:
            request.session.pop(pending_session_key, None)
            return None

        return {
            "plan": plan,
            "date": pending_date,
            "duration": pending_duration,
            "title": pending_title,
            "notes": pending_notes,
            "actual": pending_actual,
            "manual_priority": pending_manual_priority,
        }

    def _resolve_editable_plan(raw_plan_id, *, allow_break=True):
        plan_id = _parse_positive_int(raw_plan_id)
        if plan_id is None:
            return None, "invalid_id"
        plan_qs = StudyPlan.objects.filter(id=plan_id, user=request.user)
        if not allow_break:
            plan_qs = plan_qs.filter(is_break=False)
        plan = plan_qs.first()
        if not plan:
            return None, "not_found"
        if not (
            editable_week_start <= plan.date <= editable_week_end
            or plan.id in editable_unresolved_past_plan_ids
        ):
            return None, "outside_edit_scope"
        return plan, None

    if request.method == "POST":
        action = (request.POST.get("action") or "").strip()
        allowed_actions = {
            "clear_safety_feedback",
            "safety_check_week",
            "safety_check_apply_all_recommendations",
            "cancel_pending_update",
            "delete_extra_period",
            "apply_limited_pending_update",
            "confirm_extra_time_and_update",
            "generate_duration_recommendations",
            "apply_all_duration_recommendations",
            "apply_duration_recommendation",
            "reschedule_missed",
            "auto_replan_week",
            "create_task",
            "toggle_complete",
            "delete",
            "safety_check",
            "update",
        }
        if action not in allowed_actions:
            messages.error(request, "Invalid edit action.")
            return redirect("edit_schedule")

        if action == "clear_safety_feedback":
            _clear_safety_feedback()
            return redirect("edit_schedule")

        if action == "safety_check_week":
            preference, _ = StudyPreference.objects.get_or_create(user=request.user)
            monday, sunday = week_window(date.today())
            week_plans = list(
                StudyPlan.objects.filter(user=request.user, date__range=(monday, sunday), is_break=False)
                .order_by("date", "display_order", "id")
            )
            row_results = []
            blocking_count = 0
            warning_count = 0
            for row in week_plans:
                report = _build_plan_update_safety_report(
                    request.user,
                    preference,
                    row,
                    row.date,
                    float(row.duration),
                    actual_duration=float(row.actual_duration) if row.actual_duration is not None else None,
                )
                if not report["blocking"] and not report["warnings"]:
                    continue
                blocking_count += len(report["blocking"])
                warning_count += len(report["warnings"])
                row_results.append(
                    {
                        "task": row.title,
                        "date": row.date.isoformat(),
                        "requested_hours": report["requested_hours"],
                        "blocking": report["blocking"],
                        "warnings": report["warnings"],
                    }
                )
            _set_safety_feedback(
                {
                    "mode": "week_scan",
                    "title": "Schedule Safety Scan (This Week)",
                    "is_safe": blocking_count == 0,
                    "summary": (
                        "No conflicts found for current weekly tasks."
                        if not row_results
                        else (
                            f"{len(row_results)} task(s) flagged, "
                            f"{blocking_count} blocking issue(s), {warning_count} warning(s)."
                        )
                    ),
                    "rows": row_results,
                }
            )
            return redirect("edit_schedule")

        if action == "safety_check_apply_all_recommendations":
            monday, _ = week_window(date.today())
            state = request.session.get("duration_recommendations", {})
            by_plan_id = {}
            if state.get("week_start") == monday.isoformat():
                by_plan_id = state.get("by_plan_id", {})

            if not by_plan_id:
                messages.info(request, "Generate recommendations first before running safety check.")
                return redirect("edit_schedule")

            preference, _ = StudyPreference.objects.get_or_create(user=request.user)
            week_end = monday + timedelta(days=6)
            week_plans = list(
                StudyPlan.objects.filter(
                    user=request.user,
                    date__range=(monday, week_end),
                    is_break=False,
                ).order_by("date", "display_order", "id")
            )
            planned_by_day_minutes = defaultdict(int)
            for row in week_plans:
                suggested = by_plan_id.get(str(row.id))
                try:
                    simulated_duration = float(suggested["hours"]) if suggested else float(row.duration)
                except (TypeError, ValueError):
                    simulated_duration = float(row.duration)
                planned_by_day_minutes[row.date] += int(round(simulated_duration * 60))

            day_rows = []
            blocking_count = 0
            for day_value in [monday + timedelta(days=offset) for offset in range(7)]:
                total_planned = planned_by_day_minutes.get(day_value, 0)
                if total_planned <= 0:
                    continue
                capacity = _available_day_capacity_minutes(
                    request.user,
                    preference,
                    day_value,
                    include_extra=True,
                )
                overflow = max(0, total_planned - capacity)
                if overflow > 0:
                    blocking_count += 1
                day_rows.append(
                    {
                        "day": day_value.isoformat(),
                        "planned_hours": round(total_planned / 60, 2),
                        "capacity_hours": round(capacity / 60, 2),
                        "overflow_hours": round(overflow / 60, 2),
                    }
                )

            _set_safety_feedback(
                {
                    "mode": "apply_all_preview",
                    "title": "Safety Preview: Apply All Recommendations",
                    "is_safe": blocking_count == 0,
                    "summary": (
                        "All recommended planned-hour changes fit current available time."
                        if blocking_count == 0
                        else f"{blocking_count} day(s) would overflow if all recommendations are applied."
                    ),
                    "day_rows": day_rows,
                }
            )
            return redirect("edit_schedule")

        if action == "cancel_pending_update":
            if request.session.pop(pending_session_key, None):
                messages.info(request, "No extra free time added. Planned hours stay unchanged.")
            return redirect("edit_schedule")

        if action == "delete_extra_period":
            extra_period_id = _parse_positive_int(request.POST.get("extra_period_id"))
            if extra_period_id is None:
                messages.error(request, "Invalid extra period id.")
                return redirect("edit_schedule")
            try:
                with transaction.atomic():
                    period = get_object_or_404(
                        ExtraStudyPeriod.objects.select_for_update(),
                        id=extra_period_id,
                        user=request.user,
                    )
                    _capture_snapshot("Delete extra free-time period")
                    period.delete()
            except DatabaseError:
                messages.error(request, "Could not remove extra free-time period right now.")
                return redirect("edit_schedule")
            _clear_safety_feedback()
            messages.success(request, "Extra free-time period removed.")
            return redirect("edit_schedule")

        if action == "apply_limited_pending_update":
            pending_data = _load_pending_update()
            if not pending_data:
                messages.info(request, "No pending update found.")
                return redirect("edit_schedule")

            pending_plan_id = int(pending_data["plan"].id)
            pending_date = pending_data["date"]
            pending_duration = float(pending_data["duration"])
            preference, _ = StudyPreference.objects.get_or_create(user=request.user)

            try:
                with transaction.atomic():
                    plan = (
                        StudyPlan.objects.select_for_update()
                        .filter(id=pending_plan_id, user=request.user)
                        .first()
                    )
                    if not plan:
                        request.session.pop(pending_session_key, None)
                        messages.info(request, "Pending task is no longer available.")
                        return redirect("edit_schedule")

                    capacity_minutes = _available_day_capacity_minutes(
                        request.user,
                        preference,
                        pending_date,
                        include_extra=True,
                        extra_interval=None,
                    )
                    other_planned_minutes = _planned_minutes_for_day(
                        request.user,
                        pending_date,
                        override_plan_id=plan.id,
                        override_duration=0,
                    )
                    requested_minutes = int(round(pending_duration * 60))
                    current_minutes = int(round(float(plan.duration) * 60))
                    max_fit_minutes = max(0, capacity_minutes - other_planned_minutes)

                    if max_fit_minutes <= current_minutes:
                        messages.info(request, "No additional free time available. No changes made.")
                        return redirect("edit_schedule")

                    applied_minutes = min(requested_minutes, max_fit_minutes)
                    applied_duration = round(applied_minutes / 60, 2)
                    _capture_snapshot("Apply limited pending task update")
                    old_date = plan.date
                    _apply_plan_update(
                        plan,
                        pending_data["title"],
                        applied_duration,
                        pending_date,
                        pending_data["actual"],
                        pending_data["notes"],
                        pending_data["manual_priority"],
                    )
                    if old_date != pending_date:
                        plan.display_order = _next_display_order(request.user, pending_date, exclude_plan_id=plan.id)
                        plan.start_slot = None
                        plan.save(update_fields=["display_order", "start_slot"])
                        _normalize_day_display_order(request.user, old_date)
                        _apply_day_priority_order(request.user, pending_date)
                    else:
                        _apply_day_priority_order(request.user, pending_date)
            except DatabaseError:
                messages.error(request, "Could not apply pending update right now. Please try again.")
                return redirect("edit_schedule")

            request.session.pop(pending_session_key, None)
            _clear_duration_recommendations_cache(clear_applied=True)
            _clear_safety_feedback()
            messages.success(
                request,
                f"Task partially updated to {applied_duration:.2f}h using currently available free time.",
            )
            return redirect("edit_schedule")

        if action == "confirm_extra_time_and_update":
            pending_data = _load_pending_update()
            if not pending_data:
                messages.info(request, "No pending update needs extra free time.")
                return redirect("edit_schedule")
            pending_plan_id = int(pending_data["plan"].id)
            pending_date = pending_data["date"]
            pending_duration = float(pending_data["duration"])

            start_raw = request.POST.get("extra_start_time", "").strip()
            end_raw = request.POST.get("extra_end_time", "").strip()
            try:
                extra_start = time.fromisoformat(start_raw)
                extra_end = time.fromisoformat(end_raw)
            except ValueError:
                messages.error(request, "Please provide a valid extra free-time range.")
                return redirect("edit_schedule")

            if extra_start >= extra_end:
                messages.error(request, "Extra free-time end must be later than start.")
                return redirect("edit_schedule")

            preference, _ = StudyPreference.objects.get_or_create(user=request.user)
            apply_mode = request.POST.get("apply_mode", "full").strip().lower()
            proposed_interval = (_time_to_minutes(extra_start), _time_to_minutes(extra_end))
            try:
                with transaction.atomic():
                    plan = (
                        StudyPlan.objects.select_for_update()
                        .filter(id=pending_plan_id, user=request.user)
                        .first()
                    )
                    if not plan:
                        request.session.pop(pending_session_key, None)
                        messages.info(request, "Pending task is no longer available.")
                        return redirect("edit_schedule")

                    busy_overlap_exists = BusyPeriod.objects.select_for_update().filter(
                        user=request.user,
                        date=pending_date,
                        start_time__lt=extra_end,
                        end_time__gt=extra_start,
                    ).exists()
                    if busy_overlap_exists:
                        messages.error(request, "Extra free time cannot overlap with busy time.")
                        return redirect("edit_schedule")

                    overflow_remaining = _overflow_minutes_for_plan_update(
                        request.user,
                        preference,
                        plan,
                        pending_date,
                        pending_duration,
                        proposed_extra_interval=proposed_interval,
                    )

                    capacity_with_extra = _available_day_capacity_minutes(
                        request.user,
                        preference,
                        pending_date,
                        include_extra=True,
                        extra_interval=proposed_interval,
                    )
                    other_planned_minutes = _planned_minutes_for_day(
                        request.user,
                        pending_date,
                        override_plan_id=plan.id,
                        override_duration=0,
                    )
                    requested_duration_minutes = int(round(float(pending_duration) * 60))
                    current_duration_minutes = int(round(float(plan.duration) * 60))
                    max_fit_minutes = max(0, capacity_with_extra - other_planned_minutes)
                    applied_duration = float(pending_duration)
                    partial_applied = False

                    if overflow_remaining > 0:
                        if apply_mode != "partial":
                            remaining_hours = round(overflow_remaining / 60, 2)
                            messages.error(
                                request,
                                (
                                    f"Still not enough. Add extra time until at least {remaining_hours} more hour(s), "
                                    "or use Apply What Fits."
                                ),
                            )
                            return redirect("edit_schedule")

                        if max_fit_minutes <= current_duration_minutes:
                            messages.error(request, "No adding available with this extra free-time range.")
                            return redirect("edit_schedule")

                        applied_minutes = min(requested_duration_minutes, max_fit_minutes)
                        applied_duration = round(applied_minutes / 60, 2)
                        partial_applied = applied_minutes < requested_duration_minutes

                    _capture_snapshot("Confirm extra time and update task")
                    ExtraStudyPeriod.objects.create(
                        user=request.user,
                        date=pending_date,
                        start_time=extra_start,
                        end_time=extra_end,
                    )
                    old_date = plan.date
                    _apply_plan_update(
                        plan,
                        pending_data["title"],
                        applied_duration,
                        pending_date,
                        pending_data["actual"],
                        pending_data["notes"],
                        pending_data["manual_priority"],
                    )
                    if old_date != pending_date:
                        plan.display_order = _next_display_order(request.user, pending_date, exclude_plan_id=plan.id)
                        plan.start_slot = None
                        plan.save(update_fields=["display_order", "start_slot"])
                        _normalize_day_display_order(request.user, old_date)
                        _apply_day_priority_order(request.user, pending_date)
                    else:
                        _apply_day_priority_order(request.user, pending_date)
            except DatabaseError:
                messages.error(request, "Could not apply extra-time update right now. Please try again.")
                return redirect("edit_schedule")
            request.session.pop(pending_session_key, None)
            _clear_duration_recommendations_cache(clear_applied=True)
            _clear_safety_feedback()
            if partial_applied:
                messages.success(
                    request,
                    (
                        f"Task partially extended to {applied_duration:.2f}h. "
                        f"Added extra free time on {pending_date.isoformat()} "
                        f"({extra_start.strftime('%H:%M')} - {extra_end.strftime('%H:%M')})."
                    ),
                )
            else:
                messages.success(
                    request,
                    (
                        f"Task updated. Added extra free time on {pending_date.isoformat()} "
                        f"({extra_start.strftime('%H:%M')} - {extra_end.strftime('%H:%M')})."
                    ),
                )
            return redirect("edit_schedule")

        if action == "generate_duration_recommendations":
            preference, _ = StudyPreference.objects.get_or_create(user=request.user)
            monday, sunday = week_window(date.today())
            week_plans = list(
                StudyPlan.objects.filter(user=request.user, date__range=(monday, sunday))
                .select_related("subject")
                .order_by("date", "display_order", "id")
            )
            task_rows = _build_duration_task_rows(week_plans, reference_date=date.today())
            if not task_rows:
                messages.info(request, "No study tasks available for duration recommendations.")
                return redirect("edit_schedule")

            summaries = weekly_progress_summaries(request.user, weeks=1, reference_date=date.today())
            adherence_rate = summaries[-1]["adherence_rate"] if summaries else 0
            result = suggest_planned_hours(preference, task_rows, adherence_rate=adherence_rate)
            by_plan_id = {
                str(item["plan_id"]): {
                    "hours": float(item["recommended_hours"]),
                    "reason": item["reason"],
                }
                for item in result["suggestions"]
            }

            request.session["duration_recommendations"] = {
                "week_start": monday.isoformat(),
                "provider": result["provider"],
                "model": result["model"],
                "used_ai": bool(result["used_ai"]),
                "error": result["error"],
                "by_plan_id": by_plan_id,
            }
            request.session.pop("duration_recommendations_applied_fingerprint", None)

            source = f"AI ({result['provider']})" if result["used_ai"] else "rule-based engine"
            actionable_count = 0
            for plan in week_plans:
                suggestion = by_plan_id.get(str(plan.id))
                if suggestion and _is_duration_recommendation_actionable(plan, suggestion.get("hours")):
                    actionable_count += 1

            if actionable_count:
                messages.success(
                    request,
                    f"Planned-hour recommendations generated using {source} ({actionable_count} actionable task(s)).",
                )
            else:
                messages.info(
                    request,
                    f"{source} recommends keeping current planned hours for all tasks.",
                )
            if result["error"]:
                messages.info(request, f"Fallback note: {result['error']}")
            return redirect("edit_schedule")

        if action == "apply_all_duration_recommendations":
            monday, _ = week_window(date.today())
            state = request.session.get("duration_recommendations", {})
            by_plan_id = {}
            if state.get("week_start") == monday.isoformat():
                by_plan_id = state.get("by_plan_id", {})

            if not by_plan_id:
                messages.info(request, "Generate recommendations first before applying.")
                return redirect("edit_schedule")

            changed = 0
            try:
                with transaction.atomic():
                    snapshot_taken = False
                    for plan_id_raw, suggestion in by_plan_id.items():
                        try:
                            plan_id = int(plan_id_raw)
                            recommended_hours = float(suggestion.get("hours"))
                        except (TypeError, ValueError):
                            continue
                        plan = (
                            StudyPlan.objects.select_for_update()
                            .filter(
                                id=plan_id,
                                user=request.user,
                                is_break=False,
                                date__range=(monday, monday + timedelta(days=6)),
                            )
                            .first()
                        )
                        if not plan:
                            continue
                        if not _is_duration_recommendation_actionable(plan, recommended_hours):
                            continue
                        if not snapshot_taken:
                            _capture_snapshot("Apply all planned-hour recommendations")
                            snapshot_taken = True
                        plan.duration = round(recommended_hours, 2)
                        update_fields = ["duration"]
                        if (
                            plan.actual_duration is not None
                            and not plan.completed
                            and float(plan.actual_duration) >= float(plan.duration) * 0.8
                        ):
                            plan.completed = True
                            plan.completed_at = timezone.now()
                            update_fields.extend(["completed", "completed_at"])
                        plan.save(update_fields=update_fields)
                        changed += 1
            except DatabaseError:
                messages.error(request, "Could not apply recommendations right now. Please try again.")
                return redirect("edit_schedule")

            if changed:
                messages.success(request, f"Applied planned-hour recommendations to {changed} task(s).")
            else:
                messages.info(request, "No task was updated from recommendations.")
            refreshed_plans = list(
                StudyPlan.objects.filter(
                    user=request.user,
                    date__range=(monday, monday + timedelta(days=6)),
                ).order_by("date", "display_order", "id")
            )
            request.session["duration_recommendations_applied_fingerprint"] = _duration_recommendation_fingerprint(
                refreshed_plans
            )
            _clear_duration_recommendations_cache(clear_applied=False)
            _clear_safety_feedback()
            return redirect("edit_schedule")

        if action == "apply_duration_recommendation":
            plan, plan_error = _resolve_editable_plan(request.POST.get("plan_id"), allow_break=False)
            if plan_error == "invalid_id":
                messages.error(request, "Invalid task id.")
                return redirect("edit_schedule")
            if plan_error == "outside_edit_scope":
                messages.error(request, "Task is outside editable schedule scope.")
                return redirect("edit_schedule")
            if plan_error:
                messages.error(request, "Task not found.")
                return redirect("edit_schedule")
            monday, _ = week_window(date.today())
            if not (monday <= plan.date <= monday + timedelta(days=6)):
                messages.error(request, "Duration recommendations can be applied only to this week.")
                return redirect("edit_schedule")
            state = request.session.get("duration_recommendations", {})
            suggestion = None
            if state.get("week_start") == monday.isoformat():
                suggestion = state.get("by_plan_id", {}).get(str(plan.id))

            if not suggestion:
                preference, _ = StudyPreference.objects.get_or_create(user=request.user)
                one_row = _build_duration_task_rows([plan], reference_date=date.today())
                summaries = weekly_progress_summaries(request.user, weeks=1, reference_date=date.today())
                adherence_rate = summaries[-1]["adherence_rate"] if summaries else 0
                result = suggest_planned_hours(preference, one_row, adherence_rate=adherence_rate)
                if result["suggestions"]:
                    item = result["suggestions"][0]
                    suggestion = {"hours": item["recommended_hours"], "reason": item["reason"]}

            if not suggestion:
                messages.error(request, "No recommendation found for this task. Generate recommendations first.")
                return redirect("edit_schedule")

            recommended_hours = round(float(suggestion["hours"]), 2)
            if not _is_duration_recommendation_actionable(plan, recommended_hours):
                messages.info(request, "This task already matches the recommendation.")
                return redirect("edit_schedule")
            try:
                with transaction.atomic():
                    locked_plan = (
                        StudyPlan.objects.select_for_update()
                        .filter(id=plan.id, user=request.user, is_break=False)
                        .first()
                    )
                    if not locked_plan:
                        messages.error(request, "Task not found.")
                        return redirect("edit_schedule")
                    _capture_snapshot("Apply single planned-hour recommendation")
                    locked_plan.duration = recommended_hours
                    update_fields = ["duration"]
                    if (
                        locked_plan.actual_duration is not None
                        and not locked_plan.completed
                        and float(locked_plan.actual_duration) >= float(locked_plan.duration) * 0.8
                    ):
                        locked_plan.completed = True
                        locked_plan.completed_at = timezone.now()
                        update_fields.extend(["completed", "completed_at"])
                    locked_plan.save(update_fields=update_fields)
            except DatabaseError:
                messages.error(request, "Could not apply recommendation right now. Please try again.")
                return redirect("edit_schedule")
            monday, _ = week_window(date.today())
            refreshed_plans = list(
                StudyPlan.objects.filter(
                    user=request.user,
                    date__range=(monday, monday + timedelta(days=6)),
                ).order_by("date", "display_order", "id")
            )
            request.session["duration_recommendations_applied_fingerprint"] = _duration_recommendation_fingerprint(
                refreshed_plans
            )
            _clear_duration_recommendations_cache(clear_applied=False)
            _clear_safety_feedback()
            messages.success(request, f"Updated planned hours to {recommended_hours:.2f}h.")
            return redirect("edit_schedule")

        if action == "reschedule_missed":
            preference, _ = StudyPreference.objects.get_or_create(user=request.user)
            try:
                with transaction.atomic():
                    _capture_snapshot("Smart reschedule missed tasks")
                    result = smart_reschedule_missed_tasks(
                        request.user,
                        preference=preference,
                        reference_date=date.today(),
                        horizon_days=14,
                    )
            except DatabaseError:
                messages.error(request, "Could not reschedule missed tasks right now. Please try again.")
                return redirect("edit_schedule")
            if result["moved"]:
                messages.success(
                    request,
                    f"Rescheduled {result['moved']} missed task(s).",
                )
            else:
                messages.info(request, "No missed tasks could be rescheduled.")
            if result["skipped"]:
                messages.warning(
                    request,
                    f"{result['skipped']} task(s) skipped due to limited capacity.",
                )
            _clear_duration_recommendations_cache(clear_applied=True)
            _clear_safety_feedback()
            return redirect("edit_schedule")

        if action == "auto_replan_week":
            preference, _ = StudyPreference.objects.get_or_create(user=request.user)
            monday, sunday = week_window(date.today())
            try:
                with transaction.atomic():
                    _capture_snapshot("Auto replan week")
                    result = _auto_replan_current_week(
                        request.user,
                        preference,
                        monday,
                        sunday,
                        reference_date=date.today(),
                    )
            except DatabaseError:
                messages.error(request, "Could not auto replan this week right now. Please try again.")
                return redirect("edit_schedule")
            request.session[replan_feedback_session_key] = result.get("unplaced", [])
            if result["moved"]:
                messages.success(
                    request,
                    f"Auto Replan moved {result['moved']} task(s) into available time.",
                )
            else:
                messages.info(request, "Auto Replan found no movable tasks.")
            if result["skipped"]:
                messages.warning(request, f"{result['skipped']} task(s) still need manual extra time.")
            _clear_duration_recommendations_cache(clear_applied=True)
            _clear_safety_feedback()
            return redirect("edit_schedule")

        if action == "create_task":
            title = request.POST.get("new_title", "").strip()
            date_value = request.POST.get("new_date", "").strip()
            duration_minutes_value = request.POST.get("new_duration_minutes", "").strip()
            duration_value = request.POST.get("new_duration", "").strip()
            subject_id = request.POST.get("new_subject", "").strip()
            manual_priority_raw = request.POST.get("new_manual_priority", "").strip()
            manual_priority = _parse_manual_priority(manual_priority_raw)
            if manual_priority_raw and manual_priority is None:
                messages.error(request, "Priority must be Auto or a value from 1 to 5.")
                return redirect("edit_schedule")

            if not title:
                messages.error(request, "Task title cannot be empty.")
                return redirect("edit_schedule")

            try:
                parsed_date = date.fromisoformat(date_value)
            except ValueError:
                messages.error(request, "Please choose a valid date.")
                return redirect("edit_schedule")

            parsed_duration = _parse_duration_fields(duration_minutes_value, duration_value, allow_blank=False)
            if parsed_duration == "invalid":
                messages.error(request, "Duration must be a positive value.")
                return redirect("edit_schedule")

            subject = None
            if subject_id:
                parsed_subject_id = _parse_positive_int(subject_id)
                if parsed_subject_id is None:
                    messages.error(request, "Invalid subject id.")
                    return redirect("edit_schedule")
                subject = get_object_or_404(Subject, id=parsed_subject_id, user=request.user)

            try:
                with transaction.atomic():
                    _capture_snapshot("Create manual task")
                    StudyPlan.objects.create(
                        user=request.user,
                        subject=subject,
                        title=title,
                        task_type=StudyPlan.GENERAL,
                        date=parsed_date,
                        duration=parsed_duration,
                        display_order=_next_display_order(request.user, parsed_date),
                        manual_priority=manual_priority,
                        source=StudyPlan.MANUAL,
                        is_break=False,
                    )
                    _apply_day_priority_order(request.user, parsed_date)
            except DatabaseError:
                messages.error(request, "Could not create task right now. Please try again.")
                return redirect("edit_schedule")
            _clear_duration_recommendations_cache(clear_applied=True)
            _clear_safety_feedback()
            messages.success(request, "Manual task added.")
            return redirect("edit_schedule")

        plan, plan_error = _resolve_editable_plan(request.POST.get("plan_id"))
        if plan_error == "invalid_id":
            messages.error(request, "Invalid task id.")
            return redirect("edit_schedule")
        if plan_error == "outside_edit_scope":
            messages.error(request, "Task is outside editable schedule scope.")
            return redirect("edit_schedule")
        if plan_error:
            messages.error(request, "Task not found.")
            return redirect("edit_schedule")

        if action == "toggle_complete":
            try:
                with transaction.atomic():
                    locked_plan = (
                        StudyPlan.objects.select_for_update()
                        .filter(id=plan.id, user=request.user)
                        .first()
                    )
                    if not locked_plan:
                        messages.error(request, "Task not found.")
                        return redirect("edit_schedule")
                    _capture_snapshot("Toggle task completion")
                    locked_plan.completed = not locked_plan.completed
                    update_fields = ["completed"]
                    if locked_plan.completed:
                        if locked_plan.actual_duration is None:
                            locked_plan.actual_duration = locked_plan.duration
                            update_fields.append("actual_duration")
                        locked_plan.completed_at = timezone.now()
                    else:
                        locked_plan.completed_at = None
                    update_fields.append("completed_at")
                    locked_plan.save(update_fields=update_fields)
            except DatabaseError:
                messages.error(request, "Could not update task status right now. Please try again.")
                return redirect("edit_schedule")
            _clear_duration_recommendations_cache(clear_applied=True)
            _clear_safety_feedback()
            messages.success(request, "Task status updated.")
            return redirect("edit_schedule")

        if action == "delete":
            try:
                with transaction.atomic():
                    locked_plan = (
                        StudyPlan.objects.select_for_update()
                        .filter(id=plan.id, user=request.user)
                        .first()
                    )
                    if not locked_plan:
                        messages.error(request, "Task not found.")
                        return redirect("edit_schedule")
                    _capture_snapshot("Delete task from edit schedule")
                    deleted_day = locked_plan.date
                    locked_plan.delete()
                    _apply_day_priority_order(request.user, deleted_day)
            except DatabaseError:
                messages.error(request, "Could not delete task right now. Please try again.")
                return redirect("edit_schedule")
            _clear_duration_recommendations_cache(clear_applied=True)
            _clear_safety_feedback()
            messages.success(request, "Task removed.")
            return redirect("edit_schedule")

        if action == "safety_check":
            title = request.POST.get("title", "").strip()
            duration_minutes = request.POST.get("duration_minutes", "").strip()
            duration = request.POST.get("duration", "").strip()
            date_value = request.POST.get("date", "").strip()
            actual_duration_minutes = request.POST.get("actual_duration_minutes", "").strip()
            actual_duration = request.POST.get("actual_duration", "").strip()

            if not title:
                messages.error(request, "Task title cannot be empty.")
                return redirect("edit_schedule")

            duration_value = _parse_duration_fields(duration_minutes, duration, allow_blank=False)
            if duration_value == "invalid":
                messages.error(request, "Duration must be a positive value.")
                return redirect("edit_schedule")

            try:
                parsed_date = date.fromisoformat(date_value)
            except ValueError:
                messages.error(request, "Invalid date format.")
                return redirect("edit_schedule")

            actual_duration_value = _parse_duration_fields(
                actual_duration_minutes,
                actual_duration,
                allow_blank=True,
            )
            if actual_duration_value == "invalid":
                messages.error(request, "Actual duration must be a positive value.")
                return redirect("edit_schedule")

            preference, _ = StudyPreference.objects.get_or_create(user=request.user)
            report = _build_plan_update_safety_report(
                request.user,
                preference,
                plan,
                parsed_date,
                duration_value,
                actual_duration=actual_duration_value,
            )
            _set_safety_feedback(
                {
                    "mode": "single_check",
                    "title": f"Safety Check: {title}",
                    "is_safe": report["is_safe"],
                    "summary": (
                        "No blocking issue detected. You can save this update."
                        if report["is_safe"]
                        else "Blocking issue detected. Fix the items below before saving."
                    ),
                    "report": report,
                }
            )
            return redirect("edit_schedule")

        if action == "update":
            title = request.POST.get("title", "").strip()
            duration_minutes = request.POST.get("duration_minutes", "").strip()
            duration = request.POST.get("duration", "").strip()
            date_value = request.POST.get("date", "").strip()
            actual_duration_minutes = request.POST.get("actual_duration_minutes", "").strip()
            actual_duration = request.POST.get("actual_duration", "").strip()
            notes = request.POST.get("notes", "").strip()
            manual_priority_raw = request.POST.get("manual_priority", "").strip()
            manual_priority_value = _parse_manual_priority(manual_priority_raw)
            if manual_priority_raw and manual_priority_value is None:
                messages.error(request, "Priority must be Auto or a value from 1 to 5.")
                return redirect("edit_schedule")

            if not title:
                messages.error(request, "Task title cannot be empty.")
                return redirect("edit_schedule")

            duration_value = _parse_duration_fields(duration_minutes, duration, allow_blank=False)
            if duration_value == "invalid":
                messages.error(request, "Duration must be a positive value.")
                return redirect("edit_schedule")

            try:
                parsed_date = date.fromisoformat(date_value)
            except ValueError:
                messages.error(request, "Invalid date format.")
                return redirect("edit_schedule")

            actual_duration_value = _parse_duration_fields(
                actual_duration_minutes,
                actual_duration,
                allow_blank=True,
            )
            if actual_duration_value == "invalid":
                messages.error(request, "Actual duration must be a positive value.")
                return redirect("edit_schedule")

            preference, _ = StudyPreference.objects.get_or_create(user=request.user)
            overflow_minutes = _overflow_minutes_for_plan_update(
                request.user,
                preference,
                plan,
                parsed_date,
                duration_value,
            )
            if overflow_minutes > 0:
                needed_hours = round(overflow_minutes / 60, 2)
                move_suggestions = _suggest_move_targets_for_task(
                    request.user,
                    preference,
                    plan,
                    duration_value,
                    parsed_date,
                    limit=3,
                    horizon_days=14,
                )
                request.session[pending_session_key] = {
                    "plan_id": plan.id,
                    "title": title,
                    "duration": duration_value,
                    "date": parsed_date.isoformat(),
                    "actual_duration": actual_duration_value,
                    "notes": notes[:250],
                    "manual_priority": manual_priority_value,
                    "required_extra_hours": needed_hours,
                    "move_suggestions": move_suggestions,
                }
                messages.warning(
                    request,
                    (
                        f"Not enough free time on {parsed_date.isoformat()} for this extension. "
                        f"Add at least {needed_hours} extra hour(s) below, then apply."
                    ),
                )
                return redirect("edit_schedule")

            try:
                with transaction.atomic():
                    locked_plan = (
                        StudyPlan.objects.select_for_update()
                        .filter(id=plan.id, user=request.user)
                        .first()
                    )
                    if not locked_plan:
                        messages.error(request, "Task not found.")
                        return redirect("edit_schedule")
                    _capture_snapshot("Update task in edit schedule")
                    old_date = locked_plan.date
                    _apply_plan_update(
                        locked_plan,
                        title,
                        duration_value,
                        parsed_date,
                        actual_duration_value,
                        notes,
                        manual_priority_value,
                    )
                    if old_date != parsed_date:
                        locked_plan.display_order = _next_display_order(
                            request.user,
                            parsed_date,
                            exclude_plan_id=locked_plan.id,
                        )
                        locked_plan.start_slot = None
                        locked_plan.save(update_fields=["display_order", "start_slot"])
                        _normalize_day_display_order(request.user, old_date)
                        _apply_day_priority_order(request.user, parsed_date)
                    else:
                        _apply_day_priority_order(request.user, parsed_date)
            except DatabaseError:
                messages.error(request, "Could not update task right now. Please try again.")
                return redirect("edit_schedule")
            request.session.pop(pending_session_key, None)
            _clear_duration_recommendations_cache(clear_applied=True)
            _clear_safety_feedback()
            messages.success(request, "Task updated.")
            return redirect("edit_schedule")

    monday, sunday = editable_week_start, editable_week_end
    overdue_rows = editable_overdue_rows
    plans = list(
        StudyPlan.objects.filter(user=request.user, date__range=(monday, sunday))
        .select_related("subject")
        .order_by("date", "display_order", "id")
    )
    for row in plans:
        row.duration_minutes_display = _hours_to_display_minutes(row.duration)
        row.actual_duration_minutes_display = _hours_to_display_minutes(row.actual_duration)
    current_fingerprint = _duration_recommendation_fingerprint(plans)
    state = request.session.get("duration_recommendations", {})
    applied_fingerprint = request.session.get("duration_recommendations_applied_fingerprint")
    duration_recommendation_source = ""
    duration_recommendation_error = ""
    recommendation_map = {}
    if state.get("week_start") == monday.isoformat():
        recommendation_map = state.get("by_plan_id", {})
        source = state.get("provider", "rule_based")
        duration_recommendation_source = f"AI ({source})" if state.get("used_ai") else "Rule-based"
        duration_recommendation_error = state.get("error", "")
    elif state:
        request.session.pop("duration_recommendations", None)

    duration_recommendations = []
    for plan in plans:
        item = recommendation_map.get(str(plan.id))
        if not item:
            continue
        if not _is_duration_recommendation_actionable(plan, item.get("hours")):
            continue
        duration_recommendations.append(
            {
                "plan": plan,
                "hours": item.get("hours"),
                "reason": item.get("reason", ""),
            }
        )

    if not recommendation_map and applied_fingerprint != current_fingerprint:
        preference, _ = StudyPreference.objects.get_or_create(user=request.user)
        task_rows = _build_duration_task_rows(plans, reference_date=date.today())
        if task_rows:
            summaries = weekly_progress_summaries(request.user, weeks=1, reference_date=date.today())
            adherence_rate = summaries[-1]["adherence_rate"] if summaries else 0
            auto_pref = preference if getattr(preference, "ai_assist_enabled", False) else SimpleNamespace(
                ai_assist_enabled=False,
                ai_provider=StudyPreference.AI_PROVIDER_AUTO,
            )
            result = suggest_planned_hours(auto_pref, task_rows, adherence_rate=adherence_rate)
            by_plan_id = {
                str(item["plan_id"]): {
                    "hours": float(item["recommended_hours"]),
                    "reason": item["reason"],
                }
                for item in result["suggestions"]
            }
            request.session["duration_recommendations"] = {
                "week_start": monday.isoformat(),
                "provider": result["provider"],
                "model": result["model"],
                "used_ai": bool(result["used_ai"]),
                "error": result["error"],
                "by_plan_id": by_plan_id,
            }
            duration_recommendation_source = (
                f"Auto AI ({result['provider']})"
                if result["used_ai"]
                else "Auto (rule-based)"
            )
            recommendation_map = by_plan_id
            duration_recommendations = [
                {
                    "plan": plan,
                    "hours": recommendation_map[str(plan.id)]["hours"],
                    "reason": recommendation_map[str(plan.id)]["reason"],
                }
                for plan in plans
                if str(plan.id) in recommendation_map
                and _is_duration_recommendation_actionable(plan, recommendation_map[str(plan.id)]["hours"])
            ]

    if not duration_recommendations and applied_fingerprint == current_fingerprint:
        duration_recommendation_source = "Latest recommendations already applied"

    subjects = Subject.objects.filter(user=request.user).order_by("name")
    extra_periods = list(
        ExtraStudyPeriod.objects.filter(user=request.user, date__range=(monday, sunday)).order_by(
            "date", "start_time", "id"
        )
    )
    pending_overflow_update = None
    pending_raw = request.session.get(pending_session_key)
    if pending_raw:
        try:
            pending_plan = StudyPlan.objects.filter(id=int(pending_raw.get("plan_id")), user=request.user).first()
            pending_date = date.fromisoformat(str(pending_raw.get("date")))
            pending_required_hours = float(pending_raw.get("required_extra_hours", 0))
            move_suggestions = pending_raw.get("move_suggestions", [])
            if pending_plan:
                pending_overflow_update = {
                    "plan": pending_plan,
                    "date": pending_date,
                    "required_extra_hours": pending_required_hours,
                    "move_suggestions": move_suggestions if isinstance(move_suggestions, list) else [],
                }
        except (TypeError, ValueError):
            request.session.pop(pending_session_key, None)

    missed_tasks = [
        {
            "date": row.date,
            "title": row.title,
            "subject_name": row.subject.name if row.subject else "General",
            "planned": float(row.duration),
            "remaining": float(remaining),
        }
        for row, remaining in overdue_rows[:20]
    ]
    unplaced_replan_tasks = request.session.pop(replan_feedback_session_key, [])
    safety_feedback = request.session.get(safety_feedback_session_key)
    snapshot_count = timetable_snapshot_count(request.user, reference_date=date.today())
    total_snapshot_count = request.user.timetable_snapshots.count()
    snapshot_history = timetable_snapshot_history(request.user, reference_date=date.today(), limit=20)
    return render(
        request,
        "planner/edit_schedule.html",
        {
            "plans": plans,
            "subjects": subjects,
            "missed_tasks": missed_tasks,
            "week_start": monday,
            "week_end": sunday,
            "duration_recommendations": duration_recommendations,
            "duration_recommendation_source": duration_recommendation_source,
            "duration_recommendation_error": duration_recommendation_error,
            "pending_overflow_update": pending_overflow_update,
            "extra_periods": extra_periods,
            "unplaced_replan_tasks": unplaced_replan_tasks,
            "snapshot_count": snapshot_count,
            "total_snapshot_count": total_snapshot_count,
            "snapshot_history": snapshot_history,
            "safety_feedback": safety_feedback,
        },
    )



