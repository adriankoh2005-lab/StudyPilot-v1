from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("planner", "0022_busyperiod_notes_busyperiod_reminder_minutes_before_and_more"),
    ]

    operations = [
        migrations.AddField(
            model_name="studypreference",
            name="period_duration_minutes",
            field=models.PositiveSmallIntegerField(
                choices=[(30, "0.5 hour"), (60, "1 hour"), (90, "1.5 hours"), (120, "2 hours")],
                default=60,
                validators=[MinValueValidator(30), MaxValueValidator(120)],
            ),
        ),
    ]
