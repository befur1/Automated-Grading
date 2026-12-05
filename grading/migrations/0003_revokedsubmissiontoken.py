import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('grading', '0002_student_school'),
    ]

    operations = [
        migrations.CreateModel(
            name='RevokedSubmissionToken',
            fields=[
                ('request_id', models.UUIDField(editable=False, primary_key=True, serialize=False)),
                ('exam', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, to='grading.exam')),
            ],
        ),
    ]
