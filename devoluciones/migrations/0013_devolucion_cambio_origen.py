# Lo que se llevó en un cambio también se puede devolver o volver a cambiar.

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('devoluciones', '0012_devolucion_separado'),
    ]

    operations = [
        migrations.AddField(
            model_name='devolucion',
            name='cambio_origen',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT,
                                    related_name='devoluciones_del_cambio', to='devoluciones.devolucion'),
        ),
    ]
