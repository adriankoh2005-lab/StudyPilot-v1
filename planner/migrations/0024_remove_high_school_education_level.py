from django.db import migrations, models


def migrate_high_school_to_middle_school(apps, schema_editor):
    StudyPreference = apps.get_model("planner", "StudyPreference")
    StudyPreference.objects.filter(education_level="high_school").update(
        education_level="middle_school"
    )


class Migration(migrations.Migration):
    dependencies = [
        ("planner", "0023_studypreference_period_duration_minutes"),
    ]

    operations = [
        migrations.RunPython(
            migrate_high_school_to_middle_school,
            reverse_code=migrations.RunPython.noop,
        ),
        migrations.AlterField(
            model_name="studypreference",
            name="education_level",
            field=models.CharField(
                choices=[
                    ("university", "University"),
                    ("middle_school", "Middle School"),
                ],
                default="university",
                max_length=20,
            ),
        ),
    ]
