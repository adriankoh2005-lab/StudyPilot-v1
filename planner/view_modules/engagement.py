from datetime import date, datetime, timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import DatabaseError, transaction
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone

from ..models import FocusSession, Notification, StudyPlan, StudyPreference
from ..services import (
    cleanup_expired_focus_sessions,
    cleanup_expired_notifications,
    refresh_activity_notifications,
    week_window,
)


@login_required
def notifications_view(request):
    preference, _ = StudyPreference.objects.get_or_create(user=request.user)
    refresh_activity_notifications(
        request.user,
        retention_days=getattr(preference, "notification_retention_days", 60),
        reference_dt=timezone.now(),
        lookahead_days=2,
    )
    cleanup_expired_notifications(
        request.user,
        getattr(preference, "notification_retention_days", 60),
    )

    def _redirect_to_notifications_with_query():
        return_query = (request.POST.get("return_query") or "").strip()
        if return_query.startswith("?"):
            return redirect(f"{reverse('notifications')}{return_query}")
        return redirect("notifications")

    def _selected_notification_ids():
        raw_ids = request.POST.getlist("selected_notification_ids")
        selected = set()
        for raw_id in raw_ids:
            try:
                value = int(raw_id)
                if value > 0:
                    selected.add(value)
            except (TypeError, ValueError):
                continue
        return sorted(selected)

    def _post_notification_id():
        raw = (request.POST.get("notification_id") or "").strip()
        try:
            parsed = int(raw)
            if parsed <= 0:
                raise ValueError
            return parsed
        except (TypeError, ValueError):
            return None

    if request.method == "POST":
        action = (request.POST.get("action") or "").strip()
        allowed_actions = {
            "mark_all_read",
            "mark_read",
            "mark_unread",
            "delete_notification",
            "delete_selected",
            "mark_selected_read",
            "mark_selected_unread",
            "delete_all_read",
        }
        if action not in allowed_actions:
            messages.error(request, "Invalid notification action.")
            return _redirect_to_notifications_with_query()

        if action == "mark_all_read":
            Notification.objects.filter(user=request.user, is_read=False).update(is_read=True)
            messages.success(request, "All notifications marked as read.")
            return _redirect_to_notifications_with_query()

        if action == "mark_read":
            notification_id = _post_notification_id()
            if notification_id is None:
                messages.error(request, "Invalid notification id.")
                return _redirect_to_notifications_with_query()
            notification = get_object_or_404(
                Notification,
                id=notification_id,
                user=request.user,
            )
            notification.is_read = True
            notification.save(update_fields=["is_read"])
            messages.success(request, "Notification marked as read.")
            return _redirect_to_notifications_with_query()

        if action == "mark_unread":
            notification_id = _post_notification_id()
            if notification_id is None:
                messages.error(request, "Invalid notification id.")
                return _redirect_to_notifications_with_query()
            notification = get_object_or_404(
                Notification,
                id=notification_id,
                user=request.user,
            )
            notification.is_read = False
            notification.save(update_fields=["is_read"])
            messages.success(request, "Notification marked as unread.")
            return _redirect_to_notifications_with_query()

        if action == "delete_notification":
            notification_id = _post_notification_id()
            if notification_id is None:
                messages.error(request, "Invalid notification id.")
                return _redirect_to_notifications_with_query()
            notification = get_object_or_404(
                Notification,
                id=notification_id,
                user=request.user,
            )
            notification.delete()
            messages.success(request, "Notification deleted.")
            return _redirect_to_notifications_with_query()

        if action in {"delete_selected", "mark_selected_read", "mark_selected_unread"}:
            selected_ids = _selected_notification_ids()
            if not selected_ids:
                messages.info(request, "Select at least one notification first.")
                return _redirect_to_notifications_with_query()

            if action == "delete_selected":
                deleted_count, _ = Notification.objects.filter(user=request.user, id__in=selected_ids).delete()
                if deleted_count:
                    messages.success(
                        request,
                        f"Deleted {deleted_count} notification{'s' if deleted_count != 1 else ''}.",
                    )
                else:
                    messages.info(request, "No matching notifications found.")
            elif action == "mark_selected_read":
                updated = Notification.objects.filter(
                    user=request.user,
                    id__in=selected_ids,
                    is_read=False,
                ).update(is_read=True)
                messages.success(
                    request,
                    f"Marked {updated} notification{'s' if updated != 1 else ''} as read.",
                )
            elif action == "mark_selected_unread":
                updated = Notification.objects.filter(
                    user=request.user,
                    id__in=selected_ids,
                    is_read=True,
                ).update(is_read=False)
                messages.success(
                    request,
                    f"Marked {updated} notification{'s' if updated != 1 else ''} as unread.",
                )
            return _redirect_to_notifications_with_query()

        if action == "delete_all_read":
            deleted_count, _ = Notification.objects.filter(user=request.user, is_read=True).delete()
            if deleted_count:
                messages.success(
                    request,
                    f"Deleted {deleted_count} read notification{'s' if deleted_count != 1 else ''}.",
                )
            else:
                messages.info(request, "No read notifications to delete.")
            return _redirect_to_notifications_with_query()

    selected_status = (request.GET.get("status") or "all").strip().lower()
    if selected_status not in {"all", "unread", "read"}:
        selected_status = "all"
    search_query = (request.GET.get("q") or "").strip()

    all_notifications = (
        Notification.objects.filter(user=request.user)
        .only("id", "title", "message", "level", "date", "created_at", "is_read")
        .order_by("is_read", "-created_at")
    )
    counts = all_notifications.aggregate(
        unread_count=Count("id", filter=Q(is_read=False)),
        read_count=Count("id", filter=Q(is_read=True)),
    )
    unread_count = counts.get("unread_count") or 0
    read_count = counts.get("read_count") or 0

    notifications = all_notifications
    if selected_status == "unread":
        notifications = notifications.filter(is_read=False)
    elif selected_status == "read":
        notifications = notifications.filter(is_read=True)
    if search_query:
        notifications = notifications.filter(
            Q(title__icontains=search_query) | Q(message__icontains=search_query)
        )

    page_raw = (request.GET.get("page") or "1").strip()
    try:
        page_number = int(page_raw)
    except (TypeError, ValueError):
        page_number = 1
    if page_number < 1:
        page_number = 1

    paginator = Paginator(notifications, 30)
    page_obj = paginator.get_page(page_number)

    return render(
        request,
        "planner/notifications.html",
        {
            "notifications": page_obj.object_list,
            "page_obj": page_obj,
            "unread_count": unread_count,
            "read_count": read_count,
            "selected_status": selected_status,
            "search_query": search_query,
            "filtered_count": page_obj.paginator.count,
        },
    )


@login_required
def focus_timer(request):
    preference, _ = StudyPreference.objects.get_or_create(user=request.user)
    cleanup_expired_focus_sessions(
        request.user,
        getattr(preference, "focus_log_retention_days", 90),
    )

    if request.method == "POST":
        if request.POST.get("action") == "log_session":
            total_raw = request.POST.get("total_minutes", "").strip()
            used_raw = request.POST.get("used_minutes", "").strip()
            plan_id = request.POST.get("plan_id", "").strip()
            mark_complete = request.POST.get("mark_complete") == "1"
            note = request.POST.get("session_note", "").strip()[:200]
            started_at_raw = request.POST.get("started_at", "").strip()

            try:
                total_minutes = int(total_raw)
                used_minutes = int(used_raw)
                if total_minutes <= 0 or total_minutes > 240:
                    raise ValueError
                if used_minutes <= 0 or used_minutes > total_minutes:
                    raise ValueError
            except ValueError:
                messages.error(request, "Used/total minutes are invalid. Ensure 1 <= used <= total <= 240.")
                return redirect("focus_timer")

            now_value = timezone.now()
            started_at = now_value - timedelta(minutes=used_minutes)
            if started_at_raw:
                try:
                    parsed = datetime.fromisoformat(started_at_raw.replace("Z", "+00:00"))
                    started_at = timezone.make_aware(parsed) if timezone.is_naive(parsed) else parsed
                except ValueError:
                    started_at = now_value - timedelta(minutes=used_minutes)
            try:
                with transaction.atomic():
                    plan = None
                    if plan_id:
                        plan = get_object_or_404(
                            StudyPlan.objects.select_for_update(),
                            id=plan_id,
                            user=request.user,
                            is_break=False,
                        )

                    FocusSession.objects.create(
                        user=request.user,
                        study_plan=plan,
                        started_at=started_at,
                        ended_at=now_value,
                        duration_minutes=used_minutes,
                        total_minutes=total_minutes,
                        used_minutes=used_minutes,
                        notes=note,
                    )

                    if plan:
                        current_actual = float(plan.actual_duration or 0)
                        new_actual = round(current_actual + (used_minutes / 60), 2)
                        plan.actual_duration = new_actual
                        update_fields = ["actual_duration"]
                        auto_completed = new_actual >= float(plan.duration) * 0.8
                        if mark_complete or auto_completed:
                            plan.completed = True
                            if not plan.completed_at:
                                plan.completed_at = now_value
                            update_fields.extend(["completed", "completed_at"])
                        plan.save(update_fields=update_fields)
            except DatabaseError:
                messages.error(request, "Could not log focus session right now. Please try again.")
                return redirect("focus_timer")

            messages.success(request, f"Focus session logged: {used_minutes}/{total_minutes} minutes.")
            return redirect("focus_timer")

    monday, sunday = week_window(date.today())
    tasks = (
        StudyPlan.objects.filter(
            user=request.user,
            is_break=False,
            completed=False,
            date__range=(monday, sunday),
        )
        .select_related("subject")
        .order_by("date", "display_order", "id")[:40]
    )
    recent_sessions = FocusSession.objects.filter(user=request.user).select_related("study_plan")[:12]

    return render(
        request,
        "planner/focus_timer.html",
        {
            "tasks": tasks,
            "recent_sessions": recent_sessions,
            "focus_log_retention_days": preference.focus_log_retention_days,
        },
    )
