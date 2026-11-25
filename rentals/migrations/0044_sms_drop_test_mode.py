from django.db import migrations


class Migration(migrations.Migration):
    """Separate from 0043 so the data copy and the column drop never share a PostgreSQL transaction."""

    dependencies = [
        ("rentals", "0043_sms_events_templates_modes"),
    ]

    operations = [
        migrations.RemoveField(
            model_name="smsconfig",
            name="test_mode",
        ),
    ]
