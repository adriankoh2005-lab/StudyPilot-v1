import csv
import json
from collections import defaultdict
from datetime import date, timedelta

from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db.models import Count, Q, Sum
from django.http import HttpResponse
from django.shortcuts import render
from django.utils import timezone

from ..ai_assist import generate_study_recommendations, suggest_planned_hours
from ..models import BusyPeriod, Notification, StudyPlan, StudyPreference, Subject, SubjectTopic
from ..services import (
    burnout_warning_for_plans,
    create_activity_notification,
    refresh_activity_notifications,
    week_window,
    weekly_completion_streak,
    weekly_progress_summaries,
)
from .core import _available_day_capacity_minutes, _build_recommendation_items, _topic_progress_snapshot


@login_required
def dashboard(request):
    monday, sunday = week_window(date.today())
    preference, _ = StudyPreference.objects.get_or_create(user=request.user)
    refresh_activity_notifications(
        request.user,
        retention_days=getattr(preference, "notification_retention_days", 60),
        reference_dt=timezone.now(),
        lookahead_days=2,
    )
    plans = list(
        StudyPlan.objects.filter(
            user=request.user,
            date__range=(monday, sunday),
        )
        .select_related("subject")
        .order_by("date", "display_order", "id")
    )
    subjects = list(Subject.objects.filter(user=request.user))

    subject_totals = defaultdict(float)
    day_totals = {monday + date.resolution * offset: 0 for offset in range(7)}

    completed_count = 0
    total_task_count = 0
    total_planned_hours = 0.0
    total_actual_hours = 0.0
    for plan in plans:
        if plan.is_break:
            continue
        planned_hours = float(plan.duration)
        actual_hours = (
            float(plan.actual_duration)
            if plan.actual_duration is not None
            else (planned_hours if plan.completed else 0.0)
        )
        subject_label = plan.subject.name if plan.subject else "General"
        subject_totals[subject_label] += planned_hours
        day_totals[plan.date] += planned_hours
        total_task_count += 1
        total_planned_hours += planned_hours
        total_actual_hours += actual_hours
        if plan.completed:
            completed_count += 1

    upcoming = []
    today = date.today()
    for subject in subjects:
        dates = [d for d in [subject.assignment_deadline, subject.exam_date] if d and d >= today]
        if not dates:
            continue
        upcoming.append({"subject": subject, "nearest_deadline": min(dates)})
    upcoming.sort(key=lambda item: item["nearest_deadline"])

    pie_labels = list(subject_totals.keys())
    pie_values = [round(value, 2) for value in subject_totals.values()]
    bar_labels = [day.strftime("%a") for day in day_totals.keys()]
    bar_values = [round(value, 2) for value in day_totals.values()]
    completion_rate = round((completed_count / total_task_count) * 100, 1) if total_task_count else 0
    adherence_rate = round(min((total_actual_hours / total_planned_hours) * 100, 100.0), 1) if total_planned_hours else 0

    context = {
        "week_start": monday,
        "week_end": sunday,
        "upcoming_deadlines": upcoming[:8],
        "completion_rate": completion_rate,
        "adherence_rate": adherence_rate,
        "planned_hours": round(total_planned_hours, 2),
        "actual_hours": round(total_actual_hours, 2),
        "pie_labels": json.dumps(pie_labels),
        "pie_values": json.dumps(pie_values),
        "bar_labels": json.dumps(bar_labels),
        "bar_values": json.dumps(bar_values),
    }
    return render(request, "planner/dashboard.html", context)


@login_required
def weekly_review(request):
    monday, sunday = week_window(date.today())
    preference, _ = StudyPreference.objects.get_or_create(user=request.user)
    refresh_activity_notifications(
        request.user,
        retention_days=getattr(preference, "notification_retention_days", 60),
        reference_dt=timezone.now(),
        lookahead_days=2,
    )
    subjects = list(Subject.objects.filter(user=request.user).order_by("name"))
    plans = list(
        StudyPlan.objects.filter(user=request.user, date__range=(monday, sunday))
        .select_related("subject")
        .order_by("date", "display_order", "id")
    )
    study_rows = [row for row in plans if not row.is_break]

    total_planned = 0.0
    total_actual = 0.0
    completed_count = 0
    subject_stats = defaultdict(
        lambda: {
            "subject_name": "General",
            "difficulty": 3,
            "task_count": 0,
            "completed_count": 0,
            "planned_hours": 0.0,
            "actual_hours": 0.0,
        }
    )
    for row in study_rows:
        planned = float(row.duration)
        actual = float(row.actual_duration) if row.actual_duration is not None else (planned if row.completed else 0.0)
        subject_key = row.subject_id or 0
        subject_label = row.subject.name if row.subject else "General"
        subject_stats[subject_key]["subject_name"] = subject_label
        subject_stats[subject_key]["difficulty"] = int(row.subject.difficulty) if row.subject else 3
        subject_stats[subject_key]["task_count"] += 1
        subject_stats[subject_key]["completed_count"] += 1 if row.completed else 0
        subject_stats[subject_key]["planned_hours"] += planned
        subject_stats[subject_key]["actual_hours"] += actual
        total_planned += planned
        total_actual += actual
        completed_count += 1 if row.completed else 0

    completion_rate = round((completed_count / len(study_rows)) * 100, 1) if study_rows else 0.0
    adherence_rate = round(min((total_actual / total_planned) * 100, 100.0), 1) if total_planned else 0.0

    overdue_count = StudyPlan.objects.filter(
        user=request.user,
        is_break=False,
        date__lt=date.today(),
        completed=False,
    ).count()
    high_difficulty_count = len([subject for subject in subjects if int(subject.difficulty) >= 4])

    upcoming_count = 0
    subject_task_rows = []
    for subject in subjects:
        due_candidates = [item for item in [subject.assignment_deadline, subject.exam_date] if item]
        nearest_due = min(due_candidates) if due_candidates else None
        if nearest_due and nearest_due >= date.today() and (nearest_due - date.today()).days <= 14:
            upcoming_count += 1
        stats = subject_stats.get(subject.id, {})
        current_hours = float(stats.get("planned_hours", 0.0))
        if current_hours <= 0:
            current_hours = 1.0
        subject_task_rows.append(
            {
                "plan_id": int(subject.id),
                "title": f"{subject.name} weekly focus",
                "task_type": StudyPlan.GENERAL,
                "current_hours": current_hours,
                "difficulty": int(subject.difficulty),
                "subject_name": subject.name,
                "days_to_deadline": (nearest_due - date.today()).days if nearest_due else None,
            }
        )

    burnout = burnout_warning_for_plans(plans)
    summary_payload = {
        "completion_rate": completion_rate,
        "adherence_rate": adherence_rate,
        "total_hours": round(total_planned, 2),
        "overdue_count": overdue_count,
        "upcoming_deadline_count": upcoming_count,
        "high_difficulty_subject_count": high_difficulty_count,
        "burnout_warning": bool(burnout.get("show_warning", False)),
    }
    coaching_result = generate_study_recommendations(preference, summary_payload)
    coaching_items = _build_recommendation_items(coaching_result["recommendations"], summary_payload)

    subject_hour_result = suggest_planned_hours(preference, subject_task_rows, adherence_rate=adherence_rate)
    suggestions_by_subject_id = {
        int(item["plan_id"]): {"hours": float(item["recommended_hours"]), "reason": item["reason"]}
        for item in subject_hour_result["suggestions"]
    }
    subject_recommendations = []
    for subject in subjects:
        stats = subject_stats.get(subject.id, {})
        recommended = suggestions_by_subject_id.get(subject.id)
        if not recommended:
            continue
        subject_recommendations.append(
            {
                "subject_name": subject.name,
                "current_hours": round(float(stats.get("planned_hours", 0.0)), 2),
                "recommended_hours": round(float(recommended["hours"]), 2),
                "reason": recommended["reason"],
            }
        )

    subject_summary_rows = []
    for _, stats in sorted(subject_stats.items(), key=lambda item: item[1]["subject_name"].lower()):
        task_count = int(stats["task_count"])
        done_count = int(stats["completed_count"])
        stats["completion_rate"] = round((done_count / task_count) * 100, 1) if task_count else 0.0
        stats["planned_hours"] = round(float(stats["planned_hours"]), 2)
        stats["actual_hours"] = round(float(stats["actual_hours"]), 2)
        subject_summary_rows.append(stats)

    topic_rows, topic_subject_rows, topic_overall = _topic_progress_snapshot(request.user)
    weak_topics = sorted(topic_rows, key=lambda row: (row["progress_pct"], row["confidence_level"]))[:6]
    trend_rows = weekly_progress_summaries(request.user, weeks=8, reference_date=date.today())
    chart_rows = weekly_progress_summaries(request.user, weeks=2, reference_date=date.today())
    if len(chart_rows) < 2:
        this_week_start, this_week_end = week_window(date.today())
        if not chart_rows:
            chart_rows = [
                {
                    "week_start": this_week_start - timedelta(days=7),
                    "week_end": this_week_start - timedelta(days=1),
                    "task_count": 0,
                    "completed_count": 0,
                    "planned_hours": 0.0,
                    "actual_hours": 0.0,
                    "completion_rate": 0.0,
                    "adherence_rate": 0.0,
                },
                {
                    "week_start": this_week_start,
                    "week_end": this_week_end,
                    "task_count": 0,
                    "completed_count": 0,
                    "planned_hours": 0.0,
                    "actual_hours": 0.0,
                    "completion_rate": 0.0,
                    "adherence_rate": 0.0,
                },
            ]
        else:
            existing = chart_rows[-1]
            chart_rows = [
                {
                    "week_start": existing["week_start"] - timedelta(days=7),
                    "week_end": existing["week_start"] - timedelta(days=1),
                    "task_count": 0,
                    "completed_count": 0,
                    "planned_hours": 0.0,
                    "actual_hours": 0.0,
                    "completion_rate": 0.0,
                    "adherence_rate": 0.0,
                },
                existing,
            ]

    weekly_chart_labels = []
    for index, row in enumerate(chart_rows):
        prefix = "Last Week" if index == 0 else "This Week"
        weekly_chart_labels.append(
            f"{prefix} ({row['week_start'].strftime('%b %d')} - {row['week_end'].strftime('%b %d')})"
        )
    weekly_chart_completion_values = [row["completion_rate"] for row in chart_rows]
    weekly_chart_adherence_values = [row["adherence_rate"] for row in chart_rows]
    weekly_chart_planned_values = [row["planned_hours"] for row in chart_rows]
    weekly_chart_actual_values = [row["actual_hours"] for row in chart_rows]

    context = {
        "week_start": monday,
        "week_end": sunday,
        "completion_rate": completion_rate,
        "adherence_rate": adherence_rate,
        "planned_hours": round(total_planned, 2),
        "actual_hours": round(total_actual, 2),
        "overdue_count": overdue_count,
        "subject_summary_rows": subject_summary_rows,
        "subject_recommendations": subject_recommendations,
        "topic_subject_rows": topic_subject_rows,
        "topic_overall": topic_overall,
        "weak_topics": weak_topics,
        "trend_rows": trend_rows,
        "weekly_chart_labels": json.dumps(weekly_chart_labels),
        "weekly_chart_completion_values": json.dumps(weekly_chart_completion_values),
        "weekly_chart_adherence_values": json.dumps(weekly_chart_adherence_values),
        "weekly_chart_planned_values": json.dumps(weekly_chart_planned_values),
        "weekly_chart_actual_values": json.dumps(weekly_chart_actual_values),
        "coaching_items": coaching_items,
        "coaching_source": (
            f"AI Assist ({coaching_result['provider']})"
            if coaching_result["used_ai"]
            else "Rule-based"
        ),
        "coaching_error": coaching_result.get("error", ""),
    }
    create_activity_notification(
        request.user,
        "Weekly Review Snapshot Ready",
        (
            f"Weekly review for {monday.isoformat()} to {sunday.isoformat()}: "
            f"completion {completion_rate:.1f}%, adherence {adherence_rate:.1f}%."
        ),
        level=Notification.INFO,
        once_per_day=True,
        retention_days=getattr(preference, "notification_retention_days", 60),
    )
    return render(request, "planner/weekly_review.html", context)


@login_required
def performance_hub(request):
    tab = (request.GET.get("tab") or "progress").strip().lower()
    if tab == "weekly_review":
        return weekly_review(request)
    return progress(request)


@login_required
def history(request):
    weeks = request.GET.get("weeks", "12")
    try:
        weeks = int(weeks)
    except ValueError:
        weeks = 12
    weeks = min(max(weeks, 4), 26)

    summaries = weekly_progress_summaries(request.user, weeks=weeks, reference_date=date.today())
    history_weeks = []
    if summaries:
        start_date = summaries[0]["week_start"]
        end_date = summaries[-1]["week_end"]
        plans = (
            StudyPlan.objects.filter(user=request.user, date__range=(start_date, end_date))
            .select_related("subject")
            .only(
                "id",
                "date",
                "title",
                "duration",
                "actual_duration",
                "completed",
                "is_break",
                "subject__name",
            )
            .order_by("-date", "id")
        )
        plans_by_week = defaultdict(list)
        for plan in plans:
            week_start = plan.date - timedelta(days=plan.date.weekday())
            plans_by_week[week_start].append(plan)

        for summary in reversed(summaries):
            history_weeks.append(
                {
                    "summary": summary,
                    "plans": plans_by_week.get(summary["week_start"], []),
                }
            )

    page_raw = (request.GET.get("page") or "1").strip()
    try:
        page_number = int(page_raw)
    except (TypeError, ValueError):
        page_number = 1
    if page_number < 1:
        page_number = 1

    paginator = Paginator(history_weeks, 4)
    page_obj = paginator.get_page(page_number)

    return render(
        request,
        "planner/history.html",
        {
            "history_weeks": page_obj.object_list,
            "history_page": page_obj,
            "selected_weeks": weeks,
        },
    )


@login_required
def export_history_csv(request):
    plans = (
        StudyPlan.objects.filter(user=request.user, is_break=False)
        .select_related("subject")
        .order_by("-date", "id")
    )

    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = 'attachment; filename="study_history.csv"'

    writer = csv.writer(response)
    writer.writerow(
        [
            "date",
            "subject",
            "title",
            "task_type",
            "planned_hours",
            "actual_hours",
            "completed",
            "completed_at",
            "source",
            "notes",
        ]
    )
    for plan in plans:
        writer.writerow(
            [
                plan.date.isoformat(),
                plan.subject.name if plan.subject else "General",
                plan.title,
                plan.task_type,
                plan.duration,
                plan.actual_duration or "",
                "yes" if plan.completed else "no",
                plan.completed_at.isoformat() if plan.completed_at else "",
                plan.source,
                plan.notes,
            ]
        )
    return response


@login_required
def progress(request):
    weeks = request.GET.get("weeks", "12")
    try:
        weeks = int(weeks)
    except ValueError:
        weeks = 12
    weeks = min(max(weeks, 4), 26)

    summaries = weekly_progress_summaries(request.user, weeks=weeks, reference_date=date.today())
    labels = [
        f"{summary['week_start'].strftime('%b %d')} - {summary['week_end'].strftime('%b %d')}"
        for summary in summaries
    ]
    completion_values = [summary["completion_rate"] for summary in summaries]
    adherence_values = [summary["adherence_rate"] for summary in summaries]
    planned_values = [summary["planned_hours"] for summary in summaries]
    actual_values = [summary["actual_hours"] for summary in summaries]

    all_tasks = list(StudyPlan.objects.filter(user=request.user, is_break=False))
    total_tasks = len(all_tasks)
    completed_tasks = sum(1 for row in all_tasks if row.completed)
    overall_completion_rate = round((completed_tasks / total_tasks) * 100, 1) if total_tasks else 0
    overall_planned_hours = round(sum(float(row.duration) for row in all_tasks), 2)
    overall_actual_hours = round(
        sum(
            float(row.actual_duration)
            if row.actual_duration is not None
            else (float(row.duration) if row.completed else 0.0)
            for row in all_tasks
        ),
        2,
    )
    overall_adherence_rate = (
        round(min((overall_actual_hours / overall_planned_hours) * 100, 100.0), 1)
        if overall_planned_hours
        else 0
    )

    best_week = None
    non_empty_weeks = [summary for summary in summaries if summary["task_count"] > 0]
    if non_empty_weeks:
        best_week = max(non_empty_weeks, key=lambda summary: summary["completion_rate"])

    streak = weekly_completion_streak(request.user, target_completion_rate=70, reference_date=date.today())
    latest_week = summaries[-1] if summaries else None

    subject_progress = list(
        StudyPlan.objects.filter(user=request.user, is_break=False, subject__isnull=False)
        .values("subject__name")
        .annotate(
            task_count=Count("id"),
            completed_count=Count("id", filter=Q(completed=True)),
            planned_hours=Sum("duration"),
            actual_hours=Sum("actual_duration"),
        )
        .order_by("-planned_hours", "subject__name")[:8]
    )

    for row in subject_progress:
        task_count = row["task_count"] or 0
        completed_count = row["completed_count"] or 0
        row["completion_rate"] = round((completed_count / task_count) * 100, 1) if task_count else 0
        row["planned_hours"] = round(float(row["planned_hours"] or 0), 2)
        row["actual_hours"] = round(float(row["actual_hours"] or 0), 2)

    return render(
        request,
        "planner/progress.html",
        {
            "selected_weeks": weeks,
            "labels": json.dumps(labels),
            "completion_values": json.dumps(completion_values),
            "adherence_values": json.dumps(adherence_values),
            "planned_values": json.dumps(planned_values),
            "actual_values": json.dumps(actual_values),
            "total_tasks": total_tasks,
            "completed_tasks": completed_tasks,
            "overall_completion_rate": overall_completion_rate,
            "overall_adherence_rate": overall_adherence_rate,
            "overall_planned_hours": overall_planned_hours,
            "overall_actual_hours": overall_actual_hours,
            "latest_week": latest_week,
            "best_week": best_week,
            "streak": streak,
            "subject_progress": subject_progress,
        },
    )


def _task_actual_hours(row):
    planned_hours = float(row.duration)
    if row.actual_duration is not None:
        return float(row.actual_duration)
    return planned_hours if row.completed else 0.0


def _parse_progress_window(request):
    weeks_raw = request.GET.get("weeks", "12")
    try:
        weeks = int(weeks_raw)
    except (TypeError, ValueError):
        weeks = 12
    weeks = min(max(weeks, 4), 52)

    start_input = (request.GET.get("start") or "").strip()
    end_input = (request.GET.get("end") or "").strip()
    start_date = None
    end_date = None
    use_custom_range = False

    if start_input and end_input:
        try:
            parsed_start = date.fromisoformat(start_input)
            parsed_end = date.fromisoformat(end_input)
        except ValueError:
            parsed_start = None
            parsed_end = None
        if parsed_start and parsed_end:
            if parsed_start > parsed_end:
                parsed_start, parsed_end = parsed_end, parsed_start
            if (parsed_end - parsed_start).days > 365:
                parsed_end = parsed_start + timedelta(days=365)
            start_date = parsed_start
            end_date = parsed_end
            use_custom_range = True

    if not use_custom_range:
        summaries = weekly_progress_summaries(request.user, weeks=weeks, reference_date=date.today())
        if summaries:
            start_date = summaries[0]["week_start"]
            end_date = summaries[-1]["week_end"]
        else:
            start_date, end_date = week_window(date.today())

    return {
        "weeks": weeks,
        "start_input": start_input,
        "end_input": end_input,
        "start_date": start_date,
        "end_date": end_date,
        "use_custom_range": use_custom_range,
    }


def _build_progress_insight_data(user, start_date, end_date):
    rows = list(
        StudyPlan.objects.filter(
            user=user,
            is_break=False,
            date__range=(start_date, end_date),
        )
        .select_related("subject")
        .order_by("date", "display_order", "id")
    )

    monday_start = start_date - timedelta(days=start_date.weekday())
    monday_end = end_date - timedelta(days=end_date.weekday())
    week_buckets = {}
    week_cursor = monday_start
    while week_cursor <= monday_end:
        day_map = {}
        for offset in range(7):
            day_value = week_cursor + timedelta(days=offset)
            if day_value < start_date or day_value > end_date:
                continue
            day_map[day_value] = {
                "date": day_value,
                "weekday": day_value.strftime("%A"),
                "task_count": 0,
                "completed_count": 0,
                "carryover_count": 0,
                "planned_hours": 0.0,
                "actual_hours": 0.0,
                "completion_rate": 0.0,
                "adherence_rate": 0.0,
                "hours_gap": 0.0,
            }

        week_buckets[week_cursor] = {
            "week_start": week_cursor,
            "week_end": min(week_cursor + timedelta(days=6), end_date),
            "task_count": 0,
            "completed_count": 0,
            "carryover_count": 0,
            "planned_hours": 0.0,
            "actual_hours": 0.0,
            "completion_rate": 0.0,
            "adherence_rate": 0.0,
            "hours_gap": 0.0,
            "day_rows": day_map,
        }
        week_cursor += timedelta(days=7)

    subject_buckets = defaultdict(
        lambda: {
            "subject_name": "General",
            "task_count": 0,
            "completed_count": 0,
            "carryover_count": 0,
            "planned_hours": 0.0,
            "actual_hours": 0.0,
            "completion_rate": 0.0,
            "adherence_rate": 0.0,
            "hours_gap": 0.0,
        }
    )

    total_tasks = 0
    total_completed = 0
    total_planned = 0.0
    total_actual = 0.0

    carryover_task_count = 0
    carryover_open_count = 0
    carryover_planned = 0.0
    carryover_actual = 0.0

    missed_task_count = 0
    missed_planned = 0.0
    missed_actual = 0.0

    non_carryover_planned = 0.0
    non_carryover_actual = 0.0
    today = date.today()

    for row in rows:
        planned = float(row.duration)
        actual = _task_actual_hours(row)
        week_start = row.date - timedelta(days=row.date.weekday())
        week_bucket = week_buckets.get(week_start)
        if week_bucket is None:
            continue

        day_bucket = week_bucket["day_rows"].get(row.date)
        if day_bucket is None:
            continue

        is_carryover = row.source == StudyPlan.CARRYOVER
        subject_key = row.subject_id or 0
        subject_name = row.subject.name if row.subject else "General"
        subject_bucket = subject_buckets[subject_key]
        subject_bucket["subject_name"] = subject_name

        total_tasks += 1
        total_planned += planned
        total_actual += actual
        week_bucket["task_count"] += 1
        week_bucket["planned_hours"] += planned
        week_bucket["actual_hours"] += actual
        day_bucket["task_count"] += 1
        day_bucket["planned_hours"] += planned
        day_bucket["actual_hours"] += actual
        subject_bucket["task_count"] += 1
        subject_bucket["planned_hours"] += planned
        subject_bucket["actual_hours"] += actual

        if row.completed:
            total_completed += 1
            week_bucket["completed_count"] += 1
            day_bucket["completed_count"] += 1
            subject_bucket["completed_count"] += 1

        if is_carryover:
            carryover_task_count += 1
            carryover_planned += planned
            carryover_actual += actual
            week_bucket["carryover_count"] += 1
            day_bucket["carryover_count"] += 1
            subject_bucket["carryover_count"] += 1
            if not row.completed:
                carryover_open_count += 1
        else:
            non_carryover_planned += planned
            non_carryover_actual += actual

        if row.date < today and not row.completed:
            missed_task_count += 1
            missed_planned += planned
            missed_actual += actual

    for week_bucket in week_buckets.values():
        if week_bucket["task_count"] > 0:
            week_bucket["completion_rate"] = round(
                (week_bucket["completed_count"] / week_bucket["task_count"]) * 100,
                1,
            )
        if week_bucket["planned_hours"] > 0:
            week_bucket["adherence_rate"] = round(
                min((week_bucket["actual_hours"] / week_bucket["planned_hours"]) * 100, 100.0),
                1,
            )
        week_bucket["hours_gap"] = round(week_bucket["actual_hours"] - week_bucket["planned_hours"], 2)
        week_bucket["planned_hours"] = round(week_bucket["planned_hours"], 2)
        week_bucket["actual_hours"] = round(week_bucket["actual_hours"], 2)

        ordered_days = sorted(week_bucket["day_rows"].values(), key=lambda item: item["date"])
        for day_bucket in ordered_days:
            if day_bucket["task_count"] > 0:
                day_bucket["completion_rate"] = round(
                    (day_bucket["completed_count"] / day_bucket["task_count"]) * 100,
                    1,
                )
            if day_bucket["planned_hours"] > 0:
                day_bucket["adherence_rate"] = round(
                    min((day_bucket["actual_hours"] / day_bucket["planned_hours"]) * 100, 100.0),
                    1,
                )
            day_bucket["hours_gap"] = round(day_bucket["actual_hours"] - day_bucket["planned_hours"], 2)
            day_bucket["planned_hours"] = round(day_bucket["planned_hours"], 2)
            day_bucket["actual_hours"] = round(day_bucket["actual_hours"], 2)
        week_bucket["day_rows"] = ordered_days

    subject_rows = []
    for subject_bucket in subject_buckets.values():
        task_count = subject_bucket["task_count"]
        planned_hours = float(subject_bucket["planned_hours"])
        actual_hours = float(subject_bucket["actual_hours"])
        if task_count > 0:
            subject_bucket["completion_rate"] = round(
                (subject_bucket["completed_count"] / task_count) * 100,
                1,
            )
        if planned_hours > 0:
            subject_bucket["adherence_rate"] = round(min((actual_hours / planned_hours) * 100, 100.0), 1)
        subject_bucket["hours_gap"] = round(actual_hours - planned_hours, 2)
        subject_bucket["planned_hours"] = round(planned_hours, 2)
        subject_bucket["actual_hours"] = round(actual_hours, 2)
        subject_rows.append(subject_bucket)
    subject_rows.sort(key=lambda row: (-row["planned_hours"], row["subject_name"].lower()))

    weekly_rows = sorted(week_buckets.values(), key=lambda row: row["week_start"], reverse=True)
    daily_rows = []
    for week_bucket in weekly_rows:
        for day_bucket in week_bucket["day_rows"]:
            day_row = day_bucket.copy()
            day_row["week_start"] = week_bucket["week_start"]
            day_row["week_end"] = week_bucket["week_end"]
            daily_rows.append(day_row)

    overall_completion_rate = round((total_completed / total_tasks) * 100, 1) if total_tasks else 0.0
    overall_adherence_rate = round(min((total_actual / total_planned) * 100, 100.0), 1) if total_planned else 0.0
    non_carryover_adherence = (
        round(min((non_carryover_actual / non_carryover_planned) * 100, 100.0), 1)
        if non_carryover_planned
        else 0.0
    )
    carryover_adherence = round(min((carryover_actual / carryover_planned) * 100, 100.0), 1) if carryover_planned else 0.0
    carryover_share = round((carryover_planned / total_planned) * 100, 1) if total_planned else 0.0

    return {
        "start_date": start_date,
        "end_date": end_date,
        "total_tasks": total_tasks,
        "total_completed": total_completed,
        "total_planned_hours": round(total_planned, 2),
        "total_actual_hours": round(total_actual, 2),
        "overall_completion_rate": overall_completion_rate,
        "overall_adherence_rate": overall_adherence_rate,
        "weekly_rows": weekly_rows,
        "daily_rows": daily_rows,
        "subject_rows": subject_rows,
        "carryover_impact": {
            "task_count": carryover_task_count,
            "open_count": carryover_open_count,
            "planned_hours": round(carryover_planned, 2),
            "actual_hours": round(carryover_actual, 2),
            "adherence_rate": carryover_adherence,
            "share_of_total_planned_pct": carryover_share,
            "adherence_without_carryover": non_carryover_adherence,
            "adherence_delta_points": round(overall_adherence_rate - non_carryover_adherence, 1),
        },
        "missed_impact": {
            "task_count": missed_task_count,
            "planned_hours": round(missed_planned, 2),
            "actual_hours": round(missed_actual, 2),
            "remaining_gap_hours": round(max(0.0, missed_planned - missed_actual), 2),
        },
    }


@login_required
def progress_insights(request):
    return insights_hub(request)


@login_required
def export_progress_insights_csv(request):
    window = _parse_progress_window(request)
    insights = _build_progress_insight_data(
        request.user,
        window["start_date"],
        window["end_date"],
    )

    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = (
        'attachment; filename="progress_insights_'
        f'{insights["start_date"].isoformat()}_{insights["end_date"].isoformat()}.csv"'
    )
    writer = csv.writer(response)

    writer.writerow(
        [
            "section",
            "label",
            "period_start",
            "period_end",
            "task_count",
            "completed_count",
            "carryover_count",
            "planned_hours",
            "actual_hours",
            "completion_rate_pct",
            "adherence_rate_pct",
            "hours_gap",
        ]
    )

    writer.writerow(
        [
            "SUMMARY",
            "Overall",
            insights["start_date"].isoformat(),
            insights["end_date"].isoformat(),
            insights["total_tasks"],
            insights["total_completed"],
            insights["carryover_impact"]["task_count"],
            insights["total_planned_hours"],
            insights["total_actual_hours"],
            insights["overall_completion_rate"],
            insights["overall_adherence_rate"],
            round(insights["total_actual_hours"] - insights["total_planned_hours"], 2),
        ]
    )

    for week in reversed(insights["weekly_rows"]):
        writer.writerow(
            [
                "WEEKLY",
                f'{week["week_start"].isoformat()} to {week["week_end"].isoformat()}',
                week["week_start"].isoformat(),
                week["week_end"].isoformat(),
                week["task_count"],
                week["completed_count"],
                week["carryover_count"],
                week["planned_hours"],
                week["actual_hours"],
                week["completion_rate"],
                week["adherence_rate"],
                week["hours_gap"],
            ]
        )

    for day in insights["daily_rows"]:
        writer.writerow(
            [
                "DAILY",
                day["weekday"],
                day["date"].isoformat(),
                day["date"].isoformat(),
                day["task_count"],
                day["completed_count"],
                day["carryover_count"],
                day["planned_hours"],
                day["actual_hours"],
                day["completion_rate"],
                day["adherence_rate"],
                day["hours_gap"],
            ]
        )

    for subject in insights["subject_rows"]:
        writer.writerow(
            [
                "SUBJECT",
                subject["subject_name"],
                insights["start_date"].isoformat(),
                insights["end_date"].isoformat(),
                subject["task_count"],
                subject["completed_count"],
                subject["carryover_count"],
                subject["planned_hours"],
                subject["actual_hours"],
                subject["completion_rate"],
                subject["adherence_rate"],
                subject["hours_gap"],
            ]
        )

    return response


def _build_subject_insight_data(user, reference_date=None):
    today = reference_date or date.today()
    subjects = list(Subject.objects.filter(user=user).order_by("name"))
    plans = list(
        StudyPlan.objects.filter(
            user=user,
            is_break=False,
            subject__isnull=False,
        ).select_related("subject")
    )
    topics = list(
        SubjectTopic.objects.filter(subject__user=user)
        .select_related("subject")
        .order_by("subject__name", "title")
    )

    plans_by_subject = defaultdict(list)
    for row in plans:
        plans_by_subject[row.subject_id].append(row)

    topics_by_subject = defaultdict(list)
    for row in topics:
        topics_by_subject[row.subject_id].append(row)

    risk_rank = {"Overdue": 0, "High": 1, "Medium": 2, "Low": 3}
    subject_rows = []
    for subject in subjects:
        subject_plans = plans_by_subject.get(subject.id, [])
        subject_topics = topics_by_subject.get(subject.id, [])

        task_count = len(subject_plans)
        completed_count = sum(1 for row in subject_plans if row.completed)
        planned_hours = round(sum(float(row.duration) for row in subject_plans), 2)
        actual_hours = round(sum(_task_actual_hours(row) for row in subject_plans), 2)
        completion_rate = round((completed_count / task_count) * 100, 1) if task_count else 0.0
        adherence_rate = round(min((actual_hours / planned_hours) * 100, 100.0), 1) if planned_hours else 0.0

        open_tasks = task_count - completed_count
        carryover_count = sum(1 for row in subject_plans if row.source == StudyPlan.CARRYOVER)
        overdue_open_count = sum(1 for row in subject_plans if row.date < today and not row.completed)

        date_candidates = [value for value in [subject.assignment_deadline, subject.exam_date] if value]
        nearest_deadline = min(date_candidates) if date_candidates else None
        days_to_deadline = (nearest_deadline - today).days if nearest_deadline else None
        deadline_overdue = bool(days_to_deadline is not None and days_to_deadline < 0)
        deadline_days_abs = abs(days_to_deadline) if days_to_deadline is not None else None

        topic_count = len(subject_topics)
        low_confidence_count = 0
        avg_topic_progress = 0.0
        if subject_topics:
            total_progress = 0.0
            for topic in subject_topics:
                target = float(topic.target_hours or 0)
                completed = float(topic.completed_hours or 0)
                progress = min(100.0, (completed / target) * 100) if target > 0 else 0.0
                total_progress += progress
                if int(topic.confidence_level or 3) <= 2:
                    low_confidence_count += 1
            avg_topic_progress = round(total_progress / topic_count, 1)

        risk_level = "Low"
        if days_to_deadline is not None and days_to_deadline < 0 and open_tasks > 0:
            risk_level = "Overdue"
        elif days_to_deadline is not None and days_to_deadline <= 7 and completion_rate < 70:
            risk_level = "High"
        elif (
            (days_to_deadline is not None and days_to_deadline <= 14 and completion_rate < 85)
            or low_confidence_count >= 2
            or overdue_open_count > 0
        ):
            risk_level = "Medium"

        subject_rows.append(
            {
                "subject": subject,
                "task_count": task_count,
                "completed_count": completed_count,
                "open_tasks": open_tasks,
                "carryover_count": carryover_count,
                "overdue_open_count": overdue_open_count,
                "planned_hours": planned_hours,
                "actual_hours": actual_hours,
                "completion_rate": completion_rate,
                "adherence_rate": adherence_rate,
                "nearest_deadline": nearest_deadline,
                "days_to_deadline": days_to_deadline,
                "deadline_overdue": deadline_overdue,
                "deadline_days_abs": deadline_days_abs,
                "topic_count": topic_count,
                "avg_topic_progress": avg_topic_progress,
                "low_confidence_count": low_confidence_count,
                "risk_level": risk_level,
                "risk_rank": risk_rank[risk_level],
            }
        )

    subject_rows.sort(
        key=lambda row: (
            row["risk_rank"],
            9999 if row["days_to_deadline"] is None else row["days_to_deadline"],
            row["subject"].name.lower(),
        )
    )
    return {
        "subject_rows": subject_rows,
        "subject_count": len(subjects),
        "high_risk_count": sum(1 for row in subject_rows if row["risk_level"] in {"Overdue", "High"}),
        "medium_risk_count": sum(1 for row in subject_rows if row["risk_level"] == "Medium"),
        "avg_completion_rate": round(
            (sum(row["completion_rate"] for row in subject_rows) / len(subject_rows)),
            1,
        )
        if subject_rows
        else 0.0,
    }


def _build_workload_forecast_data(user, preference, start_date, days):
    days = min(max(int(days), 7), 30)
    end_date = start_date + timedelta(days=days - 1)

    planned_by_day = defaultdict(float)
    carryover_by_day = defaultdict(int)
    for row in StudyPlan.objects.filter(
        user=user,
        is_break=False,
        date__range=(start_date, end_date),
    ):
        planned_by_day[row.date] += float(row.duration)
        if row.source == StudyPlan.CARRYOVER:
            carryover_by_day[row.date] += 1

    busy_count_by_day = defaultdict(int)
    for row in BusyPeriod.objects.filter(user=user, date__range=(start_date, end_date)):
        busy_count_by_day[row.date] += 1

    rows = []
    overloaded_days = 0
    open_capacity_days = 0
    total_capacity_hours = 0.0
    total_planned_hours = 0.0
    for offset in range(days):
        day_value = start_date + timedelta(days=offset)
        capacity_minutes = _available_day_capacity_minutes(
            user,
            preference,
            day_value,
            include_extra=True,
        )
        capacity_hours = round(capacity_minutes / 60, 2)
        planned_hours = round(float(planned_by_day.get(day_value, 0.0)), 2)
        free_hours = round(capacity_hours - planned_hours, 2)

        if capacity_minutes <= 0 and planned_hours > 0:
            status = "Overbooked"
            overloaded_days += 1
        elif capacity_minutes > 0 and planned_hours > capacity_hours + 0.001:
            status = "Overbooked"
            overloaded_days += 1
        elif capacity_minutes <= 0:
            status = "No Capacity"
        elif planned_hours <= 0:
            status = "Open Capacity"
            open_capacity_days += 1
        else:
            status = "Balanced"

        utilization_pct = 0.0
        if capacity_hours > 0:
            utilization_pct = round((planned_hours / capacity_hours) * 100, 1)
        elif planned_hours > 0:
            utilization_pct = 100.0

        total_capacity_hours += capacity_hours
        total_planned_hours += planned_hours
        rows.append(
            {
                "date": day_value,
                "weekday": day_value.strftime("%A"),
                "capacity_hours": capacity_hours,
                "planned_hours": planned_hours,
                "free_hours": round(max(free_hours, 0.0), 2),
                "overload_hours": round(max(0.0, planned_hours - capacity_hours), 2),
                "carryover_count": int(carryover_by_day.get(day_value, 0)),
                "busy_count": int(busy_count_by_day.get(day_value, 0)),
                "utilization_pct": utilization_pct,
                "status": status,
            }
        )

    return {
        "selected_days": days,
        "forecast_rows": rows,
        "range_start": start_date,
        "range_end": end_date,
        "overloaded_days": overloaded_days,
        "open_capacity_days": open_capacity_days,
        "total_capacity_hours": round(total_capacity_hours, 2),
        "total_planned_hours": round(total_planned_hours, 2),
    }


@login_required
def subject_insights(request):
    return insights_hub(request)


@login_required
def workload_forecast(request):
    return insights_hub(request)


@login_required
def insights_hub(request):
    window = _parse_progress_window(request)
    progress_data = _build_progress_insight_data(
        request.user,
        window["start_date"],
        window["end_date"],
    )
    subject_data = _build_subject_insight_data(request.user, reference_date=date.today())

    days_raw = request.GET.get("days", "14")
    try:
        days = int(days_raw)
    except (TypeError, ValueError):
        days = 14
    days = min(max(days, 7), 30)
    preference, _ = StudyPreference.objects.get_or_create(user=request.user)
    workload_data = _build_workload_forecast_data(
        request.user,
        preference,
        date.today(),
        days,
    )

    context = {
        "selected_weeks": window["weeks"],
        "selected_days": workload_data["selected_days"],
        "range_start": progress_data["start_date"],
        "range_end": progress_data["end_date"],
        "overall_completion_rate": progress_data["overall_completion_rate"],
        "overall_adherence_rate": progress_data["overall_adherence_rate"],
        "total_planned_hours": progress_data["total_planned_hours"],
        "total_actual_hours": progress_data["total_actual_hours"],
        "weekly_rows": progress_data["weekly_rows"][:6],
        "high_risk_count": subject_data["high_risk_count"],
        "subject_count": subject_data["subject_count"],
        "subject_rows": subject_data["subject_rows"][:6],
        "overloaded_days": workload_data["overloaded_days"],
        "open_capacity_days": workload_data["open_capacity_days"],
        "forecast_rows": workload_data["forecast_rows"][:10],
        "forecast_range_start": workload_data["range_start"],
        "forecast_range_end": workload_data["range_end"],
    }
    return render(request, "planner/insights_hub.html", context)
