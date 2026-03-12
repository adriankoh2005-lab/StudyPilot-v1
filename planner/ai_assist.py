import json
import os
from urllib import error, request

from .models import StudyPreference


def _http_post_json(url, headers, payload, timeout_seconds=15):
    body = json.dumps(payload).encode("utf-8")
    req = request.Request(url=url, data=body, headers=headers, method="POST")
    with request.urlopen(req, timeout=timeout_seconds) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _extract_json_payload(raw_text):
    if not raw_text:
        return None
    text = raw_text.strip()
    if text.startswith("```"):
        lines = [line for line in text.splitlines() if not line.strip().startswith("```")]
        text = "\n".join(lines).strip()

    for start_char, end_char in [("[", "]"), ("{", "}")]:
        start_idx = text.find(start_char)
        end_idx = text.rfind(end_char)
        if start_idx >= 0 and end_idx > start_idx:
            candidate = text[start_idx : end_idx + 1]
            try:
                return json.loads(candidate)
            except json.JSONDecodeError:
                continue

    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None


def _extract_lines(text):
    if not text:
        return []

    lines = []
    for raw in text.splitlines():
        cleaned = raw.strip().lstrip("-").lstrip("*").strip()
        cleaned = cleaned.lstrip("0123456789.) ").strip()
        if cleaned:
            lines.append(cleaned)

    return lines[:8]


def _dedupe_lines(items, max_items=6):
    unique = []
    seen = set()
    for item in items:
        cleaned = str(item).strip()
        if not cleaned:
            continue
        key = cleaned.lower()
        if key in seen:
            continue
        seen.add(key)
        unique.append(cleaned)
        if len(unique) >= max_items:
            break
    return unique


def _extract_recommendations_from_text(text):
    parsed = _extract_json_payload(text)
    extracted = []

    if isinstance(parsed, dict):
        recs = parsed.get("recommendations", [])
        if isinstance(recs, list):
            for item in recs:
                if isinstance(item, dict):
                    value = item.get("text") or item.get("recommendation") or item.get("action")
                else:
                    value = item
                if value:
                    extracted.append(str(value).strip())
    elif isinstance(parsed, list):
        for item in parsed:
            if isinstance(item, dict):
                value = item.get("text") or item.get("recommendation") or item.get("action")
            else:
                value = item
            if value:
                extracted.append(str(value).strip())

    if not extracted:
        extracted = _extract_lines(text)
    return _dedupe_lines(extracted, max_items=6)


def _rule_based_recommendations(summary):
    recs = []
    completion_rate = float(summary.get("completion_rate", 0))
    adherence_rate = float(summary.get("adherence_rate", 0))
    total_hours = float(summary.get("total_hours", 0))
    overdue_count = int(summary.get("overdue_count", 0))
    upcoming_count = int(summary.get("upcoming_deadline_count", 0))
    high_difficulty_count = int(summary.get("high_difficulty_subject_count", 0))
    burnout_flag = bool(summary.get("burnout_warning", False))
    avg_window_utilization = float(summary.get("avg_window_utilization_pct", 0))
    heavy_day_count = int(summary.get("heavy_day_count", 0))
    empty_enabled_day_count = int(summary.get("empty_enabled_day_count", 0))
    peak_day_label = summary.get("peak_day_label", "")
    peak_day_hours = float(summary.get("peak_day_study_hours", 0))

    if completion_rate < 50 or adherence_rate < 55:
        recs.append(
            f"Performance is low (completion {completion_rate:.1f}%, adherence {adherence_rate:.1f}%). "
            "Reduce next-week load by about 15% and reserve a catch-up block every 2 days."
        )
    elif completion_rate < 75:
        recs.append(
            f"Completion is moderate ({completion_rate:.1f}%). Keep total load stable and schedule one fixed catch-up block mid-week."
        )
    else:
        recs.append(
            f"Completion is strong ({completion_rate:.1f}%). Keep baseline load and place harder subjects in earliest study windows."
        )

    if avg_window_utilization >= 90:
        recs.append(
            f"Study windows are very full (avg utilization {avg_window_utilization:.1f}%). Remove one low-priority session or extend one window by 30-45 minutes."
        )
    elif avg_window_utilization <= 50 and total_hours > 0:
        recs.append(
            f"Study windows are underused (avg utilization {avg_window_utilization:.1f}%). Cluster priority work into the first half of each window."
        )

    if heavy_day_count >= 2 and peak_day_label:
        recs.append(f"Workload is concentrated: move 1-2 tasks from {peak_day_label} ({peak_day_hours:.1f}h) to lighter days.")

    if empty_enabled_day_count >= 2 and overdue_count > 0:
        recs.append("Convert one empty enabled day into a deadline recovery block this week.")

    if overdue_count > 0:
        recs.append(f"Resolve overdue tasks first ({overdue_count} pending) before adding optional tasks.")

    if burnout_flag:
        recs.append("Add one recovery block on heavy days to reduce burnout risk.")

    if high_difficulty_count >= 2:
        recs.append(f"You have {high_difficulty_count} high-difficulty subjects; schedule deep-work blocks for them first.")

    if upcoming_count > 0:
        recs.append(f"Upcoming deadlines detected ({upcoming_count}); add daily 30-45 minute deadline-prep blocks.")

    if total_hours > 0:
        recs.append("Use focus logs to compare actual vs planned hours and rebalance next week.")

    if not recs:
        recs.append("No urgent risks detected; continue consistent daily study periods and weekly review.")

    return _dedupe_lines(recs, max_items=6)


def _build_prompt(summary):
    return (
        "You are a strict academic planner.\n"
        "Return STRICT JSON only with this schema:\n"
        '{"recommendations":[{"text":"...", "priority":"high|medium|low"}]}\n'
        "Rules:\n"
        "- 4 to 6 recommendations.\n"
        "- Must use concrete metrics from the input where possible.\n"
        "- Cover workload balancing, deadlines, and burnout prevention.\n"
        "- Keep each recommendation under 180 characters.\n\n"
        f"Summary JSON:\n{json.dumps(summary, ensure_ascii=True)}"
    )


def _call_openai(prompt):
    api_key = os.getenv("OPENAI_API_KEY")
    if not api_key:
        raise ValueError("OPENAI_API_KEY missing")

    model = os.getenv("OPENAI_MODEL", "gpt-4.1-mini")
    payload = {
        "model": model,
        "input": prompt,
        "temperature": 0.2,
    }
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    data = _http_post_json("https://api.openai.com/v1/responses", headers, payload)

    text = data.get("output_text", "")
    if text:
        return {"provider": StudyPreference.AI_PROVIDER_OPENAI, "model": model, "text": text}

    output = data.get("output", [])
    fragments = []
    for item in output:
        for content in item.get("content", []):
            part = content.get("text")
            if part:
                fragments.append(part)
    return {
        "provider": StudyPreference.AI_PROVIDER_OPENAI,
        "model": model,
        "text": "\n".join(fragments),
    }


def _call_anthropic(prompt):
    api_key = os.getenv("ANTHROPIC_API_KEY")
    if not api_key:
        raise ValueError("ANTHROPIC_API_KEY missing")

    model = os.getenv("ANTHROPIC_MODEL", "claude-3-5-haiku-latest")
    payload = {
        "model": model,
        "max_tokens": 600,
        "temperature": 0.2,
        "messages": [{"role": "user", "content": prompt}],
    }
    headers = {
        "x-api-key": api_key,
        "anthropic-version": "2023-06-01",
        "content-type": "application/json",
    }
    data = _http_post_json("https://api.anthropic.com/v1/messages", headers, payload)
    parts = data.get("content", [])
    text = "\n".join(part.get("text", "") for part in parts if part.get("type") == "text")
    return {"provider": StudyPreference.AI_PROVIDER_ANTHROPIC, "model": model, "text": text}


def _call_gemini(prompt):
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        raise ValueError("GEMINI_API_KEY missing")

    model = os.getenv("GEMINI_MODEL", "gemini-1.5-flash")
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0.2},
    }
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
    headers = {"Content-Type": "application/json"}
    data = _http_post_json(url, headers, payload)

    candidates = data.get("candidates", [])
    parts = []
    if candidates:
        content = candidates[0].get("content", {})
        parts = content.get("parts", [])
    text = "\n".join(part.get("text", "") for part in parts if part.get("text"))
    return {"provider": StudyPreference.AI_PROVIDER_GEMINI, "model": model, "text": text}


def _call_provider(provider, prompt):
    if provider == StudyPreference.AI_PROVIDER_OPENAI:
        return _call_openai(prompt)
    if provider == StudyPreference.AI_PROVIDER_ANTHROPIC:
        return _call_anthropic(prompt)
    if provider == StudyPreference.AI_PROVIDER_GEMINI:
        return _call_gemini(prompt)
    raise ValueError(f"Unsupported provider: {provider}")


def generate_study_recommendations(preference, summary):
    if not getattr(preference, "ai_assist_enabled", False):
        return {
            "used_ai": False,
            "provider": "rule_based",
            "model": "",
            "recommendations": _rule_based_recommendations(summary),
            "error": "",
        }

    preferred = getattr(preference, "ai_provider", StudyPreference.AI_PROVIDER_AUTO)
    ordered = [preferred] if preferred != StudyPreference.AI_PROVIDER_AUTO else [
        StudyPreference.AI_PROVIDER_OPENAI,
        StudyPreference.AI_PROVIDER_ANTHROPIC,
        StudyPreference.AI_PROVIDER_GEMINI,
    ]

    prompt = _build_prompt(summary)
    last_error = ""
    for provider in ordered:
        for _attempt in range(2):
            try:
                result = _call_provider(provider, prompt)
                recommendations = _extract_recommendations_from_text(result.get("text", ""))
                if recommendations:
                    return {
                        "used_ai": True,
                        "provider": result["provider"],
                        "model": result["model"],
                        "recommendations": recommendations,
                        "error": "",
                    }
                last_error = f"{provider} returned empty text"
            except (ValueError, error.HTTPError, error.URLError, TimeoutError, KeyError, json.JSONDecodeError) as exc:
                last_error = str(exc)
                continue

    return {
        "used_ai": False,
        "provider": "rule_based",
        "model": "",
        "recommendations": _rule_based_recommendations(summary),
        "error": last_error,
    }


def build_preference_updates(preference, summary):
    updates = {}
    completion_rate = float(summary.get("completion_rate", 0))
    burnout_flag = bool(summary.get("burnout_warning", False))
    overdue_count = int(summary.get("overdue_count", 0))
    upcoming_count = int(summary.get("upcoming_deadline_count", 0))
    high_difficulty_count = int(summary.get("high_difficulty_subject_count", 0))

    target_hours = int(preference.hours_available_per_day)
    if burnout_flag or completion_rate < 50:
        target_hours = max(1, target_hours - 1)
    elif completion_rate >= 85 and overdue_count == 0 and not burnout_flag:
        target_hours = min(12, target_hours + 1)
    if target_hours != preference.hours_available_per_day:
        updates["hours_available_per_day"] = target_hours

    target_days = int(preference.study_days_per_week)
    if burnout_flag and target_days > 4:
        target_days -= 1
    elif completion_rate >= 85 and overdue_count == 0 and target_days < 7:
        target_days += 1
    target_days = max(1, min(7, target_days))
    if target_days != preference.study_days_per_week:
        updates["study_days_per_week"] = target_days

    target_reminder_days = int(preference.reminder_lead_days)
    if upcoming_count > 0:
        target_reminder_days = max(target_reminder_days, 4)
    if overdue_count > 0:
        target_reminder_days = max(target_reminder_days, 6)
    target_reminder_days = min(14, target_reminder_days)
    if target_reminder_days != preference.reminder_lead_days:
        updates["reminder_lead_days"] = target_reminder_days

    if high_difficulty_count >= 2 and not preference.enable_spaced_revision:
        updates["enable_spaced_revision"] = True

    return updates


def describe_preference_updates(preference, updates):
    descriptions = []
    labels = {
        "hours_available_per_day": "Hours available per day",
        "study_days_per_week": "Study days per week",
        "reminder_lead_days": "Reminder lead days",
        "enable_spaced_revision": "Enable spaced revision",
    }
    for key in ["hours_available_per_day", "study_days_per_week", "reminder_lead_days", "enable_spaced_revision"]:
        if key not in updates:
            continue
        before = getattr(preference, key)
        after = updates[key]
        descriptions.append(f"{labels[key]}: {before} -> {after}")
    return descriptions


def _round_to_quarter(value):
    return round(float(value) * 4) / 4


def _clamp_duration_hours(value):
    value = _round_to_quarter(value)
    return max(0.25, min(4.0, value))


def _duration_reason_parts(row, adherence_rate):
    parts = []
    difficulty = int(row.get("difficulty", 3))
    if difficulty >= 4:
        parts.append("higher difficulty")
    elif difficulty <= 2:
        parts.append("lighter difficulty")

    days_to_deadline = row.get("days_to_deadline")
    if days_to_deadline is not None:
        if days_to_deadline < 0:
            parts.append("deadline passed")
        elif days_to_deadline <= 3:
            parts.append("very near deadline")
        elif days_to_deadline <= 7:
            parts.append("upcoming deadline")

    task_type = row.get("task_type", "")
    if task_type in ("assignment", "exam_prep"):
        parts.append("priority task type")

    if adherence_rate < 50:
        parts.append("lower recent adherence")
    elif adherence_rate >= 85:
        parts.append("strong recent adherence")

    if not parts:
        parts.append("balanced weekly load")

    return ", ".join(parts)


def _rule_based_duration_suggestions(task_rows, adherence_rate=0):
    if not task_rows:
        return []

    adherence_rate = float(adherence_rate or 0)
    rows = []
    for row in task_rows:
        difficulty = int(row.get("difficulty", 3))
        current = float(row.get("current_hours", 1.0))
        days_to_deadline = row.get("days_to_deadline")
        days_to_deadline = int(days_to_deadline) if days_to_deadline is not None else None
        task_type = str(row.get("task_type", ""))

        weight = 1.0 + (difficulty * 0.55)
        if days_to_deadline is not None:
            if days_to_deadline < 0:
                weight += 2.4
            elif days_to_deadline <= 2:
                weight += 2.0
            elif days_to_deadline <= 5:
                weight += 1.2
            elif days_to_deadline <= 10:
                weight += 0.6

        if task_type in ("assignment", "exam_prep"):
            weight += 0.7
        elif task_type in ("practice", "revision"):
            weight += 0.2

        min_hours = 0.5 if difficulty >= 3 else 0.25
        max_hours = 4.0 if difficulty >= 4 else 3.0

        rows.append(
            {
                "row": row,
                "weight": max(0.1, weight),
                "current": current,
                "min_hours": min_hours,
                "max_hours": max_hours,
            }
        )

    total_current = sum(item["current"] for item in rows)
    if adherence_rate < 50:
        target_total = total_current * 0.9
    elif adherence_rate >= 85:
        target_total = total_current * 1.1
    else:
        target_total = total_current

    target_total = max(sum(item["min_hours"] for item in rows), target_total)

    weight_sum = sum(item["weight"] for item in rows) or 1.0
    for item in rows:
        proportional = target_total * (item["weight"] / weight_sum)
        item["suggested"] = min(item["max_hours"], max(item["min_hours"], proportional))

    current_total = sum(item["suggested"] for item in rows)
    delta = target_total - current_total
    guard = 0
    while abs(delta) >= 0.125 and guard < 400:
        guard += 1
        if delta > 0:
            candidates = sorted(rows, key=lambda x: x["weight"], reverse=True)
            moved = False
            for item in candidates:
                if item["suggested"] + 0.25 <= item["max_hours"] + 1e-6:
                    item["suggested"] += 0.25
                    delta -= 0.25
                    moved = True
                    break
            if not moved:
                break
        else:
            candidates = sorted(rows, key=lambda x: x["weight"])
            moved = False
            for item in candidates:
                if item["suggested"] - 0.25 >= item["min_hours"] - 1e-6:
                    item["suggested"] -= 0.25
                    delta += 0.25
                    moved = True
                    break
            if not moved:
                break

    for item in rows:
        item["suggested"] = _clamp_duration_hours(item["suggested"])

    if len(rows) > 1 and all(abs(item["suggested"] - item["current"]) < 0.24 for item in rows):
        highest = max(rows, key=lambda x: x["weight"])
        lowest = min(rows, key=lambda x: x["weight"])
        if highest["suggested"] + 0.25 <= highest["max_hours"] and lowest["suggested"] - 0.25 >= lowest["min_hours"]:
            highest["suggested"] += 0.25
            lowest["suggested"] -= 0.25

    suggestions = []
    for item in rows:
        row = item["row"]
        suggestions.append(
            {
                "plan_id": int(row["plan_id"]),
                "recommended_hours": _clamp_duration_hours(item["suggested"]),
                "reason": f"{_duration_reason_parts(row, adherence_rate)}; weighted redistribution across weekly load.",
            }
        )

    return suggestions


def _build_duration_prompt(task_rows, adherence_rate):
    total_current = round(sum(float(row.get("current_hours", 0)) for row in task_rows), 2)
    schema = (
        "Return STRICT JSON array only. Each item must include "
        '{"plan_id": <int>, "recommended_hours": <number>, "reason": "<short reason>"} '
        "with recommended_hours between 0.25 and 4.0."
    )
    return (
        "You are an academic workload optimizer.\n"
        f"{schema}\n"
        "Use task difficulty, urgency, and recent adherence to suggest planned hours per task.\n"
        "Prefer quarter-hour increments and redistribute hours by priority (do not mirror all current values).\n"
        "Keep total planned hours close to current total (within +/-15%) unless deadlines are urgent.\n\n"
        f"Recent adherence_rate: {float(adherence_rate or 0):.1f}\n"
        f"Current total planned hours: {total_current}\n"
        f"Tasks JSON:\n{json.dumps(task_rows, ensure_ascii=True)}"
    )


def _sanitize_duration_suggestions(parsed, fallback_rows, adherence_rate):
    if not isinstance(parsed, list):
        return []

    valid_ids = {int(row["plan_id"]) for row in fallback_rows}
    by_id = {}
    for item in parsed:
        if not isinstance(item, dict):
            continue
        try:
            plan_id = int(item.get("plan_id"))
            hours = float(item.get("recommended_hours"))
        except (TypeError, ValueError):
            continue
        if plan_id not in valid_ids:
            continue

        reason = str(item.get("reason", "")).strip()[:180]
        by_id[plan_id] = {
            "plan_id": plan_id,
            "recommended_hours": _clamp_duration_hours(hours),
            "reason": reason or "AI-adjusted using difficulty and urgency.",
        }

    if len(by_id) != len(valid_ids):
        fallback = _rule_based_duration_suggestions(fallback_rows, adherence_rate=adherence_rate)
        for row in fallback:
            by_id.setdefault(row["plan_id"], row)

    suggestions = [by_id[row_id] for row_id in sorted(by_id.keys())]

    current_hours = {int(row["plan_id"]): float(row.get("current_hours", 0)) for row in fallback_rows}
    unchanged = sum(
        1
        for row in suggestions
        if abs(float(row["recommended_hours"]) - current_hours.get(int(row["plan_id"]), 0.0)) < 0.24
    )
    if suggestions and unchanged == len(suggestions) and len(suggestions) > 1:
        return _rule_based_duration_suggestions(fallback_rows, adherence_rate=adherence_rate)

    return suggestions


def suggest_planned_hours(preference, task_rows, adherence_rate=0):
    if not task_rows:
        return {
            "used_ai": False,
            "provider": "rule_based",
            "model": "",
            "suggestions": [],
            "error": "",
        }

    fallback = _rule_based_duration_suggestions(task_rows, adherence_rate=adherence_rate)
    if not getattr(preference, "ai_assist_enabled", False):
        return {
            "used_ai": False,
            "provider": "rule_based",
            "model": "",
            "suggestions": fallback,
            "error": "",
        }

    preferred = getattr(preference, "ai_provider", StudyPreference.AI_PROVIDER_AUTO)
    ordered = [preferred] if preferred != StudyPreference.AI_PROVIDER_AUTO else [
        StudyPreference.AI_PROVIDER_OPENAI,
        StudyPreference.AI_PROVIDER_ANTHROPIC,
        StudyPreference.AI_PROVIDER_GEMINI,
    ]

    prompt = _build_duration_prompt(task_rows, adherence_rate)
    last_error = ""

    for provider in ordered:
        for _attempt in range(2):
            try:
                result = _call_provider(provider, prompt)
                parsed = _extract_json_payload(result.get("text", ""))
                suggestions = _sanitize_duration_suggestions(parsed, task_rows, adherence_rate=adherence_rate)
                if suggestions:
                    return {
                        "used_ai": True,
                        "provider": result["provider"],
                        "model": result["model"],
                        "suggestions": suggestions,
                        "error": "",
                    }
                last_error = f"{provider} returned no valid duration JSON."
            except (ValueError, error.HTTPError, error.URLError, TimeoutError, KeyError, json.JSONDecodeError) as exc:
                last_error = str(exc)
                continue

    return {
        "used_ai": False,
        "provider": "rule_based",
        "model": "",
        "suggestions": fallback,
        "error": last_error,
    }
