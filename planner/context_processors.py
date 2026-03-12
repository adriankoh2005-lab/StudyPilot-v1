from .models import Notification


def unread_notifications(request):
    user = getattr(request, "user", None)
    if not user or not user.is_authenticated:
        return {"unread_notification_count": 0, "unread_notification_badge": ""}

    unread_count = Notification.objects.filter(user=user, is_read=False).count()
    badge_text = "99+" if unread_count > 99 else str(unread_count)
    return {
        "unread_notification_count": unread_count,
        "unread_notification_badge": badge_text,
    }
