from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("planner", "0010_studypreference_ai_assist_enabled_and_more"),
    ]

    operations = [
        migrations.AddField(
            model_name="studypreference",
            name="transition_gap_minutes",
            field=models.PositiveSmallIntegerField(default=15),
        ),
    ]
