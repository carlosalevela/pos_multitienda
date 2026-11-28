from django.db import migrations


def marcar_cambios_por_gusto(apps, schema_editor):
    """Los cambios viejos 'por gusto' devolvieron el producto al stock, no a
    averías. Ahora cada detalle guarda a dónde fue; se marcan bien."""
    Detalle = apps.get_model("devoluciones", "DetalleDevolucion")
    Detalle.objects.filter(devolucion__tipo="cambio").exclude(
        devolucion__motivo_cambio__in=["averia", "producto_danado"]
    ).update(a_averias=False)


class Migration(migrations.Migration):

    dependencies = [
        ("devoluciones", "0009_detalle_a_averias_abonado_credito"),
    ]

    operations = [
        migrations.RunPython(marcar_cambios_por_gusto, migrations.RunPython.noop),
    ]
