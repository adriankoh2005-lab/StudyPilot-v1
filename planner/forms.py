from django import forms
from django.contrib.auth.forms import UserCreationForm
from django.contrib.auth.models import User

from .models import BusyPeriod, StudyPlan, StudyPreference, Subject


class RegisterForm(UserCreationForm):
    email = forms.EmailField(required=True)

    class Meta:
        model = User
        fields = ["username", "email", "password1", "password2"]


class AccountSettingsForm(forms.ModelForm):
    class Meta:
        model = User
        fields = ["username", "email"]
        widgets = {
            "username": forms.TextInput(attrs={"class": "form-control", "maxlength": 150}),
            "email": forms.EmailInput(attrs={"class": "form-control", "maxlength": 254}),
        }

    def clean_username(self):
        username = (self.cleaned_data.get("username") or "").strip()
        if not username:
            raise forms.ValidationError("Username is required.")
        exists = User.objects.filter(username__iexact=username).exclude(pk=self.instance.pk).exists()
        if exists:
            raise forms.ValidationError("This username is already taken.")
        return username

    def clean_email(self):
        email = (self.cleaned_data.get("email") or "").strip()
        if not email:
            raise forms.ValidationError("Email is required.")
        exists = User.objects.filter(email__iexact=email).exclude(pk=self.instance.pk).exists()
        if exists:
            raise forms.ValidationError("This email is already in use.")
        return email


class SubjectForm(forms.ModelForm):
    class Meta:
        model = Subject
        fields = ["name", "difficulty", "assignment_deadline", "exam_date"]
        widgets = {
            "assignment_deadline": forms.DateInput(attrs={"type": "date"}),
            "exam_date": forms.DateInput(attrs={"type": "date"}),
        }

    def clean_difficulty(self):
        difficulty = self.cleaned_data["difficulty"]
        if difficulty < 1 or difficulty > 5:
            raise forms.ValidationError("Difficulty must be between 1 and 5.")
        return difficulty


class StudyPreferenceForm(forms.ModelForm):
    class Meta:
        model = StudyPreference
        fields = [
            "education_level",
            "hours_available_per_day",
            "study_days_per_week",
            "preferred_study_time",
            "preferred_start_time",
            "period_duration_minutes",
            "ai_assist_enabled",
            "ai_provider",
            "transition_gap_minutes",
            "enable_spaced_revision",
            "reminder_lead_days",
            "focus_log_retention_days",
            "notification_retention_days",
            "adaptive_autotune_enabled",
            "adaptive_autotune_strength",
        ]
        widgets = {
            "preferred_start_time": forms.TimeInput(attrs={"type": "time"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        select_fields = {
            "education_level",
            "preferred_study_time",
            "period_duration_minutes",
            "ai_provider",
        }
        checkbox_fields = {
            "ai_assist_enabled",
            "enable_spaced_revision",
            "adaptive_autotune_enabled",
        }

        def _append_css_class(field_name, css_class):
            widget = self.fields[field_name].widget
            current = widget.attrs.get("class", "")
            classes = [item for item in str(current).split() if item]
            if css_class not in classes:
                classes.append(css_class)
            widget.attrs["class"] = " ".join(classes)

        for field_name in self.fields:
            if field_name in checkbox_fields:
                _append_css_class(field_name, "form-check-input")
            elif field_name in select_fields:
                _append_css_class(field_name, "form-select")
            else:
                _append_css_class(field_name, "form-control")

        self.fields["ai_provider"].required = False
        self.fields["period_duration_minutes"].required = False
        self.fields["period_duration_minutes"].label = "Study period length"
        self.fields["period_duration_minutes"].help_text = "Choose 30, 60, 90, or 120 minutes per period."
        self.fields["transition_gap_minutes"].required = False
        self.fields["transition_gap_minutes"].label = "Rest between periods (minutes)"
        self.fields["transition_gap_minutes"].help_text = "0 to 10 minutes."
        self.fields["transition_gap_minutes"].widget.attrs.update({"min": 0, "max": 10, "step": 1})
        self.fields["adaptive_autotune_strength"].required = False
        self.fields["adaptive_autotune_strength"].label = "Adaptive auto-tune strength"
        self.fields["adaptive_autotune_strength"].help_text = "1 = mild, 2 = balanced, 3 = aggressive."
        self.fields["adaptive_autotune_strength"].widget.attrs.update({"min": 1, "max": 3, "step": 1})

    def clean_hours_available_per_day(self):
        value = self.cleaned_data["hours_available_per_day"]
        if value < 1 or value > 12:
            raise forms.ValidationError("Hours per day must be between 1 and 12.")
        return value

    def clean_study_days_per_week(self):
        value = self.cleaned_data["study_days_per_week"]
        if value < 1 or value > 7:
            raise forms.ValidationError("Study days per week must be between 1 and 7.")
        return value

    def clean_ai_provider(self):
        value = self.cleaned_data.get("ai_provider")
        if value:
            return value
        if self.instance and self.instance.pk:
            return self.instance.ai_provider
        return StudyPreference.AI_PROVIDER_AUTO

    def clean_period_duration_minutes(self):
        value = self.cleaned_data.get("period_duration_minutes")
        if value in (None, ""):
            if self.instance and self.instance.pk:
                return self.instance.period_duration_minutes
            return StudyPreference.PERIOD_60
        try:
            value = int(value)
        except (TypeError, ValueError):
            raise forms.ValidationError("Invalid period length.")
        allowed = {
            StudyPreference.PERIOD_30,
            StudyPreference.PERIOD_60,
            StudyPreference.PERIOD_90,
            StudyPreference.PERIOD_120,
        }
        if value not in allowed:
            raise forms.ValidationError("Period length must be 30, 60, 90, or 120 minutes.")
        return value

    def clean_transition_gap_minutes(self):
        value = self.cleaned_data.get("transition_gap_minutes")
        if value is None:
            if self.instance and self.instance.pk:
                return self.instance.transition_gap_minutes
            return 5
        if value < 0 or value > 10:
            raise forms.ValidationError("Gap minutes must be between 0 and 10.")
        return value

    def clean_focus_log_retention_days(self):
        value = self.cleaned_data.get("focus_log_retention_days")
        if value is None:
            if self.instance and self.instance.pk:
                return self.instance.focus_log_retention_days
            return 90
        if value < 1 or value > 365:
            raise forms.ValidationError("Focus log retention must be between 1 and 365 days.")
        return value

    def clean_notification_retention_days(self):
        value = self.cleaned_data.get("notification_retention_days")
        if value is None:
            if self.instance and self.instance.pk:
                return self.instance.notification_retention_days
            return 60
        if value < 1 or value > 365:
            raise forms.ValidationError("Notification retention must be between 1 and 365 days.")
        return value

    def clean_adaptive_autotune_strength(self):
        value = self.cleaned_data.get("adaptive_autotune_strength")
        if value is None:
            if self.instance and self.instance.pk:
                return self.instance.adaptive_autotune_strength
            return 2
        if value < 1 or value > 3:
            raise forms.ValidationError("Adaptive auto-tune strength must be between 1 and 3.")
        return value


class StudyPlanEditForm(forms.ModelForm):
    class Meta:
        model = StudyPlan
        fields = ["title", "task_type", "date", "duration", "actual_duration", "notes", "completed"]
        widgets = {
            "date": forms.DateInput(attrs={"type": "date"}),
            "duration": forms.NumberInput(attrs={"step": "0.5", "min": "0.5"}),
            "actual_duration": forms.NumberInput(attrs={"step": "0.5", "min": "0.5"}),
        }

    def clean_duration(self):
        duration = self.cleaned_data["duration"]
        if duration <= 0:
            raise forms.ValidationError("Duration must be greater than 0.")
        return duration

    def clean_actual_duration(self):
        actual_duration = self.cleaned_data.get("actual_duration")
        if actual_duration is not None and actual_duration <= 0:
            raise forms.ValidationError("Actual duration must be greater than 0.")
        return actual_duration


class BusyPeriodForm(forms.ModelForm):
    class Meta:
        model = BusyPeriod
        fields = ["title", "date", "start_time", "end_time"]
        widgets = {
            "date": forms.DateInput(attrs={"type": "date"}),
            "start_time": forms.TimeInput(attrs={"type": "time"}),
            "end_time": forms.TimeInput(attrs={"type": "time"}),
        }

    def clean(self):
        cleaned = super().clean()
        start_time = cleaned.get("start_time")
        end_time = cleaned.get("end_time")
        if start_time and end_time and start_time >= end_time:
            raise forms.ValidationError("End time must be later than start time.")
        return cleaned


class CalendarActivityForm(forms.ModelForm):
    RECUR_NONE = "none"
    RECUR_DAILY = "daily"
    RECUR_WEEKLY = "weekly"
    RECUR_CHOICES = [
        (RECUR_NONE, "Does not repeat"),
        (RECUR_DAILY, "Daily"),
        (RECUR_WEEKLY, "Weekly"),
    ]

    recurrence_pattern = forms.ChoiceField(
        choices=RECUR_CHOICES,
        required=False,
        initial=RECUR_NONE,
        widget=forms.Select(attrs={"class": "form-select form-select-sm"}),
    )
    recurrence_until = forms.DateField(
        required=False,
        widget=forms.DateInput(attrs={"type": "date", "class": "form-control form-control-sm"}),
    )

    class Meta:
        model = BusyPeriod
        fields = ["title", "notes", "date", "start_time", "end_time", "reminder_minutes_before"]
        widgets = {
            "title": forms.TextInput(attrs={"class": "form-control form-control-sm", "maxlength": 100}),
            "date": forms.DateInput(attrs={"type": "date", "class": "form-control form-control-sm"}),
            "start_time": forms.TimeInput(attrs={"type": "time", "class": "form-control form-control-sm"}),
            "end_time": forms.TimeInput(attrs={"type": "time", "class": "form-control form-control-sm"}),
            "reminder_minutes_before": forms.NumberInput(
                attrs={"min": 0, "max": 1440, "step": 5, "class": "form-control form-control-sm"}
            ),
            "notes": forms.TextInput(attrs={"maxlength": 250, "class": "form-control form-control-sm"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["notes"].required = False
        self.fields["notes"].label = "Description (optional)"
        self.fields["recurrence_pattern"].label = "Repeat"
        self.fields["recurrence_until"].label = "Repeat until (optional)"
        self.fields["recurrence_until"].help_text = (
            "If left blank: daily repeats for 7 days, weekly repeats for 5 occurrences."
        )

    def clean_reminder_minutes_before(self):
        value = self.cleaned_data.get("reminder_minutes_before")
        if value is None:
            return 60
        if value < 0 or value > 1440:
            raise forms.ValidationError("Reminder must be between 0 and 1440 minutes.")
        return value

    def clean(self):
        cleaned = super().clean()
        start_time = cleaned.get("start_time")
        end_time = cleaned.get("end_time")
        if start_time and end_time and start_time >= end_time:
            raise forms.ValidationError("End time must be later than start time.")

        pattern = (cleaned.get("recurrence_pattern") or self.RECUR_NONE).strip().lower()
        event_date = cleaned.get("date")
        until_date = cleaned.get("recurrence_until")

        if pattern not in {self.RECUR_NONE, self.RECUR_DAILY, self.RECUR_WEEKLY}:
            self.add_error("recurrence_pattern", "Invalid recurrence option.")
            return cleaned

        if pattern == self.RECUR_NONE and until_date is not None:
            self.add_error("recurrence_until", "Remove end date or choose a repeat option.")
            return cleaned

        if pattern in {self.RECUR_DAILY, self.RECUR_WEEKLY} and until_date is not None and event_date is not None:
            if until_date < event_date:
                self.add_error("recurrence_until", "Repeat end date must be on or after activity date.")
            if (until_date - event_date).days > 365:
                self.add_error("recurrence_until", "Repeat end date must be within 365 days.")

        return cleaned
