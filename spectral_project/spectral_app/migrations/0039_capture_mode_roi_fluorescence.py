from django.db import migrations, models


class Migration(migrations.Migration):
    """capture_mode: projetos existentes ficam em "mjpg" (as calibracoes
    deles foram feitas nesse modo); projetos novos nascem "yuyv"."""

    dependencies = [
        ("spectral_app", "0038_fluorescence"),
    ]

    operations = [
        migrations.AddField(
            model_name="project",
            name="capture_mode",
            field=models.CharField(choices=[("mjpg", "Antigo (MJPG, exposição efetiva até 10 ms)"),
                                            ("yuyv", "Sem compressão (exposição real até 40 ms)")],
                                   default="mjpg", max_length=4),
        ),
        migrations.AlterField(
            model_name="project",
            name="capture_mode",
            field=models.CharField(choices=[("mjpg", "Antigo (MJPG, exposição efetiva até 10 ms)"),
                                            ("yuyv", "Sem compressão (exposição real até 40 ms)")],
                                   default="yuyv", max_length=4),
        ),
        migrations.AddField(
            model_name="roimeasurement",
            name="fluorescence",
            field=models.JSONField(blank=True, default=dict),
        ),
    ]
