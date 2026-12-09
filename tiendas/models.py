from django.db import models

class Tienda(models.Model):
    empresa   = models.ForeignKey(                    # ✅ nuevo
        'empresas.Empresa', on_delete=models.CASCADE,
        null=True, blank=True, related_name='tiendas'
    )
    nombre    = models.CharField(max_length=100)
    direccion = models.CharField(max_length=200, blank=True)
    telefono  = models.CharField(max_length=20, blank=True)
    ciudad    = models.CharField(max_length=100, blank=True)
    nit       = models.CharField(max_length=30, blank=True)
    activo    = models.BooleanField(default=True)
    # La bodega central de la empresa: guarda inventario pero no vende, no
    # tiene caja ni empleados. Lo que entra aquí pasa a las tiendas con un
    # traslado. Una por empresa.
    es_bodega = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.nombre

    class Meta:
        db_table = "tiendas"
        constraints = [
            models.UniqueConstraint(
                fields=["empresa"], condition=models.Q(es_bodega=True),
                name="una_bodega_por_empresa"),
        ]


NOMBRE_BODEGA = "Bodega central"


def bodega_de(empresa_id, crear=False):
    """La bodega central de la empresa; la crea si [crear] y no hay."""
    if not empresa_id:
        return None
    b = Tienda.objects.filter(empresa_id=empresa_id, es_bodega=True).first()
    if b is None and crear:
        b, _ = Tienda.objects.get_or_create(
            empresa_id=empresa_id, es_bodega=True,
            defaults={"nombre": NOMBRE_BODEGA})
    return b