from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('caja', '0008_movimientocaja_grupo_pago'),
    ]

    operations = [
        migrations.AddField(
            model_name='sesioncaja',
            name='base_queda',
            field=models.DecimalField(blank=True, decimal_places=2, max_digits=12, null=True),
        ),
    ]
