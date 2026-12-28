from datetime import datetime, time

from django.db import migrations, models
from django.utils import timezone


def copy_dates_to_datetimes(apps, schema_editor):
    """舊的「開放日」(0051)轉成當天 00:00(台北時間)的開放時間。"""
    Semester = apps.get_model("tutoring", "Semester")
    for row in Semester.objects.exclude(hours_download_opens_on=None):
        row.hours_download_opens_at = timezone.make_aware(
            datetime.combine(row.hours_download_opens_on, time.min), timezone.get_current_timezone()
        )
        row.save(update_fields=["hours_download_opens_at"])


def copy_datetimes_to_dates(apps, schema_editor):
    Semester = apps.get_model("tutoring", "Semester")
    for row in Semester.objects.exclude(hours_download_opens_at=None):
        row.hours_download_opens_on = timezone.localtime(row.hours_download_opens_at).date()
        row.save(update_fields=["hours_download_opens_on"])


class Migration(migrations.Migration):

    dependencies = [
        ("tutoring", "0051_semester_hours_download_opens_on"),
    ]

    operations = [
        migrations.AddField(
            model_name="semester",
            name="hours_download_opens_at",
            field=models.DateTimeField(
                blank=True, null=True,
                help_text="選填。指定後,證明從該時間起開放;空白則於學期結束後第 3 天 00:00 開放。 / Optional. Certificates open at this time; blank = 00:00 three days after the end date.",
                verbose_name="證明開放下載時間 / Certificate download opens at",
            ),
        ),
        migrations.RunPython(copy_dates_to_datetimes, copy_datetimes_to_dates),
        migrations.RemoveField(model_name="semester", name="hours_download_opens_on"),
    ]
