from datetime import date

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse
from django.shortcuts import redirect

from ..models import Notification, StudyPlan, StudyPreference
from ..services import create_activity_notification, week_window
from .pdf_timetable import PDF_EXPORT_AVAILABLE, render_week_timetable_pdf


@login_required
def export_plan_pdf(request):
    if not PDF_EXPORT_AVAILABLE:
        messages.error(request, "PDF export needs reportlab. Install it with: python -m pip install reportlab")
        return redirect("generated_plan")

    monday, sunday = week_window(date.today())
    preference, _ = StudyPreference.objects.get_or_create(user=request.user)
    plans = list(
        StudyPlan.objects.filter(user=request.user, date__range=(monday, sunday))
        .select_related("subject")
        .order_by("date", "display_order", "id")
    )
    pdf_bytes = render_week_timetable_pdf(
        username=request.user.username,
        monday=monday,
        sunday=sunday,
        plans=plans,
    )

    response = HttpResponse(pdf_bytes, content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="study_plan_{monday.isoformat()}.pdf"'
    create_activity_notification(
        request.user,
        "Timetable PDF Exported",
        f"Exported weekly timetable PDF for {monday.isoformat()} to {sunday.isoformat()}.",
        level=Notification.INFO,
        retention_days=getattr(preference, "notification_retention_days", 60),
    )
    return response
