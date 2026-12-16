# Los separados pagados también se pueden cambiar o devolver.

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('clientes', '0011_separado_motivo_cancelacion'),
        ('devoluciones', '0011_saldo_favor_y_autorizacion'),
        ('ventas', '0001_initial'),
    ]

    operations = [
        migrations.AlterField(
            model_name='devolucion',
            name='venta',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT,
                                    related_name='devoluciones', to='ventas.venta'),
        ),
        migrations.AddField(
            model_name='devolucion',
            name='separado',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT,
                                    related_name='devoluciones', to='clientes.separado'),
        ),
    ]
