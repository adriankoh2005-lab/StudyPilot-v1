def parse_positive_int(raw_value):
    try:
        parsed = int(str(raw_value).strip())
    except (TypeError, ValueError):
        return None
    if parsed <= 0:
        return None
    return parsed


def parse_manual_priority(raw_value):
    value = str(raw_value or "").strip().lower()
    if value in {"", "auto", "none", "null"}:
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    if 1 <= parsed <= 5:
        return parsed
    return None


def hours_to_display_minutes(hours_value):
    if hours_value in (None, ""):
        return ""
    try:
        value = float(hours_value)
    except (TypeError, ValueError):
        return ""
    return str(max(1, int(round(value * 60))))


def parse_minutes_to_hours(raw_value, *, allow_blank=False):
    value = str(raw_value or "").strip()
    if value == "":
        return None if allow_blank else "invalid"
    try:
        minutes = int(value)
    except (TypeError, ValueError):
        return "invalid"
    if minutes <= 0:
        return "invalid"
    return round(minutes / 60, 2)


def parse_duration_fields(minutes_raw, hours_raw, *, allow_blank=False):
    minutes_value = str(minutes_raw or "").strip()
    hours_value = str(hours_raw or "").strip()

    if minutes_value != "":
        return parse_minutes_to_hours(minutes_value, allow_blank=allow_blank)

    if hours_value == "":
        return None if allow_blank else "invalid"

    try:
        parsed_hours = float(hours_value)
    except (TypeError, ValueError):
        return "invalid"
    if parsed_hours <= 0:
        return "invalid"
    return parsed_hours


def parse_topic_hours_value(minutes_raw, hours_raw, *, default_hours=None, allow_zero=False):
    minutes_value = str(minutes_raw or "").strip()
    hours_value = str(hours_raw or "").strip()

    if minutes_value != "":
        try:
            minutes = int(minutes_value)
        except (TypeError, ValueError) as exc:
            raise ValueError from exc
        if minutes < 0 or (minutes == 0 and not allow_zero):
            raise ValueError
        return round(minutes / 60, 2)

    if hours_value != "":
        try:
            hours = float(hours_value)
        except (TypeError, ValueError) as exc:
            raise ValueError from exc
    elif default_hours is not None:
        hours = float(default_hours)
    else:
        raise ValueError

    if hours < 0 or (hours == 0 and not allow_zero):
        raise ValueError
    return round(hours, 2)
