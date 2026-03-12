from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("planner", "0025_rename_middle_school_label"),
    ]

    operations = [
        migrations.AddField(
            model_name="studyplan",
            name="manual_priority",
            field=models.PositiveSmallIntegerField(
                blank=True,
                null=True,
                validators=[MinValueValidator(1), MaxValueValidator(5)],
            ),
        ),
        migrations.AlterField(
            model_name="studypreference",
            name="ai_provider",
            field=models.CharField(
                choices=[
                    ("auto", "Auto (recommended)"),
                    ("openai", "OpenAI"),
                    ("anthropic", "Anthropic"),
                    ("gemini", "Google Gemini"),
                ],
                default="auto",
                max_length=20,
            ),
        ),
        migrations.AddConstraint(
            model_name="studyplan",
            constraint=models.CheckConstraint(
                condition=models.Q(manual_priority__isnull=True)
                | (models.Q(manual_priority__gte=1) & models.Q(manual_priority__lte=5)),
                name="studyplan_manual_priority_between_1_5",
            ),
        ),
    ]
