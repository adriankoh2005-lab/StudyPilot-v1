from collections import defaultdict
from datetime import date, datetime, timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import DatabaseError, transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET

from ..forms import CalendarActivityForm
from ..models import BusyPeriod, Notification, StudyPreference
from ..services import capture_timetable_snapshot, create_activity_notification, refresh_activity_notifications
from .core import _calendar_month_rows, _mini_calendar_payload_for_user


def _recurrence_dates(start_date, pattern, until_date):
    if pattern == CalendarActivityForm.RECUR_NONE:
        return [start_date]

    if until_date is None:
        if pattern == CalendarActivityForm.RECUR_DAILY:
            until_date = start_date + timedelta(days=6)
        elif pattern == CalendarActivityForm.RECUR_WEEKLY:
            until_date = start_date + timedelta(days=28)
        else:
            until_date = start_date

    max_end = start_date + timedelta(days=365)
    effective_end = min(until_date, max_end)

    step = timedelta(days=1 if pattern == CalendarActivityForm.RECUR_DAILY else 7)
    result = []
    cursor = start_date
    while cursor <= effective_end and len(result) < 400:
        result.append(cursor)
        cursor += step
    return result


@login_required
def calendar_view(request):
    preference, _ = StudyPreference.objects.get_or_create(user=request.user)
    refresh_activity_notifications(
        request.user,
        retention_days=getattr(preference, "notification_retention_days", 60),
        reference_dt=timezone.now(),
        lookahead_days=2,
    )

    def _parse_positive_id(raw_value):
        try:
            parsed = int(str(raw_value).strip())
            if parsed <= 0:
                raise ValueError
            return parsed
        except (TypeError, ValueError):
            return None

    month_raw = request.GET.get("month", "").strip()
    selected_raw = request.GET.get("selected", "").strip()
    event_page_raw = request.GET.get("event_page", "").strip()
    today_value = timezone.localdate()

    month_anchor = date(today_value.year, today_value.month, 1)
    if month_raw:
        try:
            parsed = datetime.strptime(month_raw, "%Y-%m").date()
            month_anchor = date(parsed.year, parsed.month, 1)
        except ValueError:
            month_anchor = date(today_value.year, today_value.month, 1)

    selected_day = today_value
    if selected_raw:
        try:
            selected_day = date.fromisoformat(selected_raw)
        except ValueError:
            selected_day = today_value
    show_create_form = request.GET.get("create", "").strip() == "1"
    show_edit_activity_id = None
    bound_edit_forms = {}
    form = CalendarActivityForm(initial={"date": selected_day, "reminder_minutes_before": 60})

    if request.method == "POST":
        action = request.POST.get("action", "").strip()
        allowed_actions = {
            "create_activity",
            "update_activity",
            "delete_activity",
        }
        if action not in allowed_actions:
            messages.error(request, "Invalid calendar action.")
            return redirect(
                f"{reverse('calendar')}?month={month_anchor.strftime('%Y-%m')}&selected={selected_day.isoformat()}"
            )

        if action == "create_activity":
            form = CalendarActivityForm(request.POST)
            if form.is_valid():
                activity_template = form.save(commit=False)
                recurrence_pattern = (
                    form.cleaned_data.get("recurrence_pattern") or CalendarActivityForm.RECUR_NONE
                )
                recurrence_until = form.cleaned_data.get("recurrence_until")
                recurrence_dates = _recurrence_dates(
                    activity_template.date,
                    recurrence_pattern,
                    recurrence_until,
                )

                to_create_dates = []
                for day_value in recurrence_dates:
                    duplicate_exists = BusyPeriod.objects.filter(
                        user=request.user,
                        title=activity_template.title,
                        date=day_value,
                        start_time=activity_template.start_time,
                        end_time=activity_template.end_time,
                    ).exists()
                    if not duplicate_exists:
                        to_create_dates.append(day_value)

                if not to_create_dates:
                    messages.info(
                        request,
                        "No new activities were created because matching events already exist.",
                    )
                    return redirect(
                        f"{reverse('calendar')}?month={activity_template.date.strftime('%Y-%m')}&selected={activity_template.date.isoformat()}"
                    )

                reason = (
                    "Create recurring calendar activity"
                    if len(to_create_dates) > 1
                    else "Create calendar activity"
                )
                created_count = 0
                first_date = None
                last_date = None
                try:
                    with transaction.atomic():
                        capture_timetable_snapshot(
                            request.user,
                            reason=reason,
                            reference_date=date.today(),
                        )
                        for day_value in to_create_dates:
                            duplicate_exists = BusyPeriod.objects.select_for_update().filter(
                                user=request.user,
                                title=activity_template.title,
                                date=day_value,
                                start_time=activity_template.start_time,
                                end_time=activity_template.end_time,
                            ).exists()
                            if duplicate_exists:
                                continue
                            BusyPeriod.objects.create(
                                user=request.user,
                                title=activity_template.title,
                                notes=activity_template.notes,
                                date=day_value,
                                start_time=activity_template.start_time,
                                end_time=activity_template.end_time,
                                reminder_minutes_before=activity_template.reminder_minutes_before,
                                reminder_sent_at=None,
                            )
                            created_count += 1
                            if first_date is None:
                                first_date = day_value
                            last_date = day_value
                except DatabaseError:
                    messages.error(request, "Could not save activity right now. Please try again.")
                    return redirect(
                        f"{reverse('calendar')}?month={activity_template.date.strftime('%Y-%m')}&selected={activity_template.date.isoformat()}"
                    )

                if created_count <= 0 or first_date is None or last_date is None:
                    messages.info(
                        request,
                        "No new activities were created because matching events already exist.",
                    )
                    return redirect(
                        f"{reverse('calendar')}?month={activity_template.date.strftime('%Y-%m')}&selected={activity_template.date.isoformat()}"
                    )

                if recurrence_pattern == CalendarActivityForm.RECUR_NONE:
                    activity_message = (
                        f"{activity_template.title} on {first_date.isoformat()} "
                        f"{activity_template.start_time.strftime('%H:%M')}-{activity_template.end_time.strftime('%H:%M')} "
                        "was added and linked to timetable busy time."
                    )
                else:
                    activity_message = (
                        f"{activity_template.title} recurring activity added "
                        f"({created_count} event(s), {first_date.isoformat()} to {last_date.isoformat()})."
                    )
                create_activity_notification(
                    request.user,
                    "Calendar Activity Added",
                    activity_message,
                    level=Notification.INFO,
                    retention_days=getattr(preference, "notification_retention_days", 60),
                )

                if recurrence_pattern == CalendarActivityForm.RECUR_NONE:
                    messages.success(request, "Calendar activity saved and linked as busy time.")
                else:
                    messages.success(
                        request,
                        f"Recurring activity saved ({created_count} events created).",
                    )
                return redirect(
                    f"{reverse('calendar')}?month={first_date.strftime('%Y-%m')}&selected={first_date.isoformat()}"
                )
            messages.error(request, "Could not save activity. Please check the input values.")
            selected_day = selected_day if selected_day else today_value
            show_create_form = True
        elif action == "update_activity":
            activity_id = _parse_positive_id(request.POST.get("activity_id"))
            if activity_id is None:
                messages.error(request, "Invalid activity id.")
                return redirect(
                    f"{reverse('calendar')}?month={month_anchor.strftime('%Y-%m')}&selected={selected_day.isoformat()}"
                )
            activity = get_object_or_404(
                BusyPeriod,
                id=activity_id,
                user=request.user,
            )
            form_prefix = f"activity_{activity.id}"
            edit_form = CalendarActivityForm(request.POST, instance=activity, prefix=form_prefix)
            if edit_form.is_valid():
                try:
                    with transaction.atomic():
                        capture_timetable_snapshot(
                            request.user,
                            reason="Update calendar activity",
                            reference_date=date.today(),
                        )
                        updated_activity = edit_form.save(commit=False)
                        updated_activity.reminder_sent_at = None
                        updated_activity.save()
                except DatabaseError:
                    messages.error(request, "Could not update activity right now. Please try again.")
                    return redirect(
                        f"{reverse('calendar')}?month={activity.date.strftime('%Y-%m')}&selected={activity.date.isoformat()}"
                    )
                create_activity_notification(
                    request.user,
                    "Calendar Activity Updated",
                    (
                        f"{updated_activity.title} on {updated_activity.date.isoformat()} "
                        f"{updated_activity.start_time.strftime('%H:%M')}-{updated_activity.end_time.strftime('%H:%M')} "
                        "was updated and synced to timetable busy time."
                    ),
                    level=Notification.INFO,
                    retention_days=getattr(preference, "notification_retention_days", 60),
                )
                messages.success(request, "Calendar activity updated.")
                return redirect(
                    f"{reverse('calendar')}?month={updated_activity.date.strftime('%Y-%m')}&selected={updated_activity.date.isoformat()}"
                )

            messages.error(request, "Could not update activity. Please check the input values.")
            show_edit_activity_id = activity.id
            bound_edit_forms[activity.id] = edit_form
            posted_date = request.POST.get(f"{form_prefix}-date", "").strip()
            if posted_date:
                try:
                    selected_day = date.fromisoformat(posted_date)
                except ValueError:
                    selected_day = activity.date
            else:
                selected_day = activity.date
            month_anchor = date(selected_day.year, selected_day.month, 1)
        elif action == "delete_activity":
            activity_id = _parse_positive_id(request.POST.get("activity_id"))
            if activity_id is None:
                messages.error(request, "Invalid activity id.")
                return redirect(
                    f"{reverse('calendar')}?month={month_anchor.strftime('%Y-%m')}&selected={selected_day.isoformat()}"
                )
            activity = get_object_or_404(
                BusyPeriod,
                id=activity_id,
                user=request.user,
            )
            try:
                with transaction.atomic():
                    locked_activity = get_object_or_404(
                        BusyPeriod.objects.select_for_update(),
                        id=activity_id,
                        user=request.user,
                    )
                    capture_timetable_snapshot(
                        request.user,
                        reason="Delete calendar activity",
                        reference_date=date.today(),
                    )
                    activity_date = locked_activity.date
                    locked_activity.delete()
            except DatabaseError:
                messages.error(request, "Could not delete activity right now. Please try again.")
                return redirect(
                    f"{reverse('calendar')}?month={month_anchor.strftime('%Y-%m')}&selected={selected_day.isoformat()}"
                )
            messages.success(request, "Calendar activity removed.")
            return redirect(
                f"{reverse('calendar')}?month={activity_date.strftime('%Y-%m')}&selected={activity_date.isoformat()}"
            )

    month_rows = _calendar_month_rows(month_anchor)
    month_start = month_rows[0][0] if month_rows else month_anchor
    month_end = month_rows[-1][-1] if month_rows else month_anchor

    month_activities = list(
        BusyPeriod.objects.filter(user=request.user, date__range=(month_start, month_end))
        .only("id", "title", "notes", "date", "start_time", "end_time", "reminder_minutes_before")
        .order_by("date", "start_time", "id")
    )
    by_day = defaultdict(list)
    for row in month_activities:
        by_day[row.date].append(row)

    calendar_cells = []
    for week in month_rows:
        row = []
        for day_value in week:
            events = by_day.get(day_value, [])
            row.append(
                {
                    "date": day_value,
                    "day_number": day_value.day,
                    "is_current_month": day_value.month == month_anchor.month,
                    "is_today": day_value == today_value,
                    "is_selected": day_value == selected_day,
                    "event_count": len(events),
                }
            )
        calendar_cells.append(row)

    selected_events = list(by_day.get(selected_day, []))

    try:
        event_page_number = int(event_page_raw or "1")
    except (TypeError, ValueError):
        event_page_number = 1
    if event_page_number < 1:
        event_page_number = 1
    all_events_paginator = Paginator(month_activities, 25)
    all_events_page = all_events_paginator.get_page(event_page_number)
    all_events = list(all_events_page.object_list)

    for row in all_events:
        prefix = f"activity_{row.id}"
        row.edit_form = bound_edit_forms.get(row.id) or CalendarActivityForm(instance=row, prefix=prefix)

    prev_month_anchor = (month_anchor.replace(day=1) - timedelta(days=1)).replace(day=1)
    next_month_anchor = (month_anchor + timedelta(days=32)).replace(day=1)

    context = {
        "month_anchor": month_anchor,
        "calendar_cells": calendar_cells,
        "selected_day": selected_day,
        "selected_events": selected_events,
        "all_events": all_events,
        "all_events_page": all_events_page,
        "form": form,
        "show_create_form": show_create_form,
        "show_edit_activity_id": show_edit_activity_id,
        "prev_month": prev_month_anchor.strftime("%Y-%m"),
        "next_month": next_month_anchor.strftime("%Y-%m"),
        **_mini_calendar_payload_for_user(
            request.user,
            year=month_anchor.year,
            month=month_anchor.month,
        ),
    }
    return render(request, "planner/calendar.html", context)


@login_required
@require_GET
def mini_calendar_api(request):
    payload = _mini_calendar_payload_for_user(
        request.user,
        year=request.GET.get("year"),
        month=request.GET.get("month"),
    )
    return JsonResponse(
        {
            "year": payload["mini_calendar_year"],
            "month": payload["mini_calendar_month"],
            "month_label": payload["mini_calendar_month_label"],
            "weeks": payload["mini_calendar_weeks"],
            "event_days": payload["mini_calendar_event_days"],
            "events_by_date": payload["mini_calendar_events_by_date"],
            "today_day": payload["mini_calendar_today_day"],
        }
    )
