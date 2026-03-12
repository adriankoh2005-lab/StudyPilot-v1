from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render

from ..forms import AccountSettingsForm, StudyPreferenceForm
from ..models import StudyPreference
from ..services import (
    cleanup_expired_focus_sessions,
    cleanup_expired_notifications,
)


@login_required
def settings_view(request):
    preference, _ = StudyPreference.objects.get_or_create(user=request.user)
    account_form = AccountSettingsForm(instance=request.user)
    preference_form = StudyPreferenceForm(instance=preference)

    if request.method == "POST":
        action = (request.POST.get("action") or "").strip()
        allowed_actions = {
            "save_account",
            "save_preferences",
            "run_cleanup_now",
        }
        if action not in allowed_actions:
            messages.error(request, "Invalid settings action.")
            return redirect("settings")

        if action == "save_account":
            account_form = AccountSettingsForm(request.POST, instance=request.user)
            if account_form.is_valid():
                account_form.save()
                messages.success(request, "Account settings saved.")
                return redirect("settings")
            messages.error(request, "Unable to save account settings. Please check the fields.")

        elif action == "save_preferences":
            preference_form = StudyPreferenceForm(request.POST, instance=preference)
            if preference_form.is_valid():
                saved_preference = preference_form.save()
                cleanup_expired_focus_sessions(
                    request.user,
                    getattr(saved_preference, "focus_log_retention_days", 90),
                )
                cleanup_expired_notifications(
                    request.user,
                    getattr(saved_preference, "notification_retention_days", 60),
                )
                messages.success(request, "Planner preferences saved.")
                return redirect("settings")
            messages.error(request, "Unable to save preferences. Please check the fields.")

        elif action == "run_cleanup_now":
            deleted_focus = cleanup_expired_focus_sessions(
                request.user,
                getattr(preference, "focus_log_retention_days", 90),
            )
            deleted_notifications = cleanup_expired_notifications(
                request.user,
                getattr(preference, "notification_retention_days", 60),
            )
            messages.success(
                request,
                f"Cleanup complete. Removed {deleted_focus} focus sessions and {deleted_notifications} notifications.",
            )
            return redirect("settings")

    return render(
        request,
        "planner/settings.html",
        {
            "account_form": account_form,
            "preference_form": preference_form,
        },
    )


def help_view(request):
    return render(request, "planner/help.html")
