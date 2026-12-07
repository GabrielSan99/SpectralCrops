from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("spectral_app", "0039_capture_mode_roi_fluorescence"),
    ]

    operations = [
        migrations.AddField(
            model_name="project",
            name="fluor_scale",
            field=models.JSONField(blank=True, default=dict),
        ),
    ]
