import unicodedata

from django.db import models
from django.utils import timezone


# Categorías conocidas: clave sin tildes ni mayúsculas → nombre que se
# guarda y se muestra. Así "nómina", "Nomina" y "NÓMINA" quedan iguales y
# no se parten en los reportes.
CATEGORIAS_GASTO = {
    "arriendo":      "Arriendo",
    "nomina":        "Nómina",
    "servicios":     "Servicios",
    "aseo":          "Aseo",
    "insumos":       "Insumos",
    "transporte":    "Transporte",
    "mantenimiento": "Mantenimiento",
    "publicidad":    "Publicidad",
    "impuestos":     "Impuestos",
    "mercancia":     "Mercancía",
    "proveedor":     "Proveedor",
    "otros":         "Otros",
}

# Solo las ve y las registra el admin (la cajera no ve sueldos ni arriendos).
CATEGORIAS_SOLO_ADMIN = {
    "arriendo", "nomina", "servicios", "mercancia",
    "recibo", "proveedor", "impuesto", "impuestos", "administrativo",
}


def clave_categoria(texto):
    """'Nómina ' → 'nomina'."""
    t = unicodedata.normalize("NFKD", (texto or "").strip().lower())
    return "".join(c for c in t if not unicodedata.combining(c))


def nombre_categoria(texto):
    """Nombre con el que se guarda: el conocido si existe, si no el texto
    con mayúscula inicial ('peajes' → 'Peajes')."""
    clave = clave_categoria(texto)
    if clave in CATEGORIAS_GASTO:
        return CATEGORIAS_GASTO[clave]
    t = (texto or "").strip()
    return t[:1].upper() + t[1:] if t else "Otros"


class Gasto(models.Model):
    VISIBILIDAD = [
        ('todos',      'Todos'),
        ('solo_admin', 'Solo Admin'),
    ]
    TIPO_GASTO = [
        ('fijo',     'Fijo'),
        ('variable', 'Variable'),
    ]

    tienda       = models.ForeignKey("tiendas.Tienda", on_delete=models.CASCADE)
    empleado     = models.ForeignKey("usuarios.Empleado", on_delete=models.SET_NULL, null=True)
    # Solo si la plata salió del cajón de esa caja: así cuenta en su cierre.
    sesion_caja  = models.ForeignKey("caja.SesionCaja", on_delete=models.SET_NULL, null=True, blank=True)
    categoria    = models.CharField(max_length=80, blank=True)
    descripcion  = models.TextField(blank=True)
    monto        = models.DecimalField(max_digits=12, decimal_places=2)
    metodo_pago  = models.CharField(max_length=20, default="efectivo")
    cuenta_bancaria = models.ForeignKey(
        "configuracion.CuentaBancaria", on_delete=models.SET_NULL,
        null=True, blank=True, related_name="gastos")
    visibilidad  = models.CharField(
        max_length=20,
        choices=VISIBILIDAD,
        default='todos',
    )
    tipo_gasto   = models.CharField(
        max_length=10,
        choices=TIPO_GASTO,
        default='fijo',
    )
    # Fecha del gasto (se puede elegir: el recibo que se pagó ayer). Los
    # reportes usan esta fecha, no la de creación.
    fecha        = models.DateField(default=timezone.localdate, db_index=True)
    created_at   = models.DateTimeField(auto_now_add=True)

    # ── Nómina ───────────────────────────────────────────────
    beneficiario = models.ForeignKey(
        "usuarios.Empleado", on_delete=models.SET_NULL,
        null=True, blank=True, related_name="pagos_nomina")
    beneficiario_nombre = models.CharField(max_length=120, blank=True)
    periodo      = models.CharField(max_length=60, blank=True)
    salario      = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    extras       = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    descuentos   = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)

    class Meta:
        db_table = "gastos"
