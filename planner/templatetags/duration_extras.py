from django import template

register = template.Library()


@register.filter
def duration_label(hours_value):
    try:
        value = float(hours_value)
    except (TypeError, ValueError):
        return hours_value

    sign = ""
    if value < 0:
        sign = "-"
        value = abs(value)

    total_minutes = int(round(value * 60))
    hours, minutes = divmod(total_minutes, 60)
    parts = []
    if hours:
        parts.append(f"{hours} hour{'s' if hours != 1 else ''}")
    if minutes or not parts:
        parts.append(f"{minutes} minute{'s' if minutes != 1 else ''}")
    return f"{sign}{' '.join(parts)}"


@register.filter
def hours_to_minutes(hours_value):
    try:
        value = float(hours_value)
    except (TypeError, ValueError):
        return ""
    return int(round(value * 60))
