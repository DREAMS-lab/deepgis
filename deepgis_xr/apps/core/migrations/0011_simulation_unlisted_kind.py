from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0010_modelevaluation'),
    ]

    operations = [
        migrations.AlterField(
            model_name='simulation',
            name='kind',
            field=models.CharField(
                choices=[('lab', 'Lab twin'), ('session', 'Session'), ('course', 'Course'), ('unlisted', 'Unlisted port')],
                default='lab', max_length=10,
            ),
        ),
    ]
