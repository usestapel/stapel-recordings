# workspace_id is null under STAPEL_RECORDINGS["OWNERSHIP"] = "user".
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("recordings", "0009_recording_stt_models"),
    ]

    operations = [
        migrations.AlterField(
            model_name="recording",
            name="workspace_id",
            field=models.UUIDField(blank=True, db_index=True, null=True),
        ),
        migrations.AlterField(
            model_name="job",
            name="workspace_id",
            field=models.UUIDField(blank=True, db_index=True, null=True),
        ),
    ]
