from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("planner", "0024_remove_high_school_education_level"),
    ]

    operations = [
        migrations.AlterField(
            model_name="studypreference",
            name="education_level",
            field=models.CharField(
                choices=[
                    ("university", "University"),
                    ("middle_school", "Middle / Primary School"),
                ],
                default="university",
                max_length=20,
            ),
        ),
    ]
