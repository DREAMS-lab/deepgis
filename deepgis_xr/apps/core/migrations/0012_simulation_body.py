from django.db import migrations, models

MOON = ('lunar-south-pole', 'moonfall')


def moon_rows(apps, schema_editor):
    apps.get_model('core', 'Simulation').objects.filter(slug__in=MOON).update(body='moon')


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0011_simulation_unlisted_kind'),
    ]

    operations = [
        migrations.AddField(
            model_name='simulation',
            name='body',
            field=models.CharField(choices=[('earth', 'Earth'), ('moon', 'Moon')], default='earth', max_length=10),
        ),
        migrations.RunPython(moon_rows, migrations.RunPython.noop),
    ]
