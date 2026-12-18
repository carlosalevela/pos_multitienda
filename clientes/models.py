from django.db import models
from tiendas.models import Tienda


class TierConfig(models.Model):
    empresa       = models.ForeignKey('empresas.Empresa', on_delete=models.CASCADE, related_name='tiers')
    nombre        = models.CharField(max_length=50)
    umbral_min    = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    # null = sin límite superior (tier más alto)
    umbral_max    = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    descuento_pct = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    color_hex     = models.CharField(max_length=7, default='#76777D')
    activo        = models.BooleanField(default=True)
    orden         = models.PositiveSmallIntegerField(default=0)

    class Meta:
        db_table = 'tier_configs'
        ordering = ['orden', 'umbral_min']
        constraints = [
            models.UniqueConstraint(
                fields=['empresa', 'nombre'],
                name='tier_nombre_empresa_uniq'
            )
        ]

    def __str__(self):
        return f"{self.empresa.nombre} – {self.nombre}"


class Cliente(models.Model):
    empresa  = models.ForeignKey('empresas.Empresa', on_delete=models.CASCADE)
    tienda   = models.ForeignKey(
        Tienda,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='clientes'
    )
    nombre          = models.CharField(max_length=100)
    apellido        = models.CharField(max_length=100, blank=True)
    cedula_nit      = models.CharField(max_length=30, blank=True, null=True)
    telefono        = models.CharField(max_length=20, blank=True)
    email           = models.EmailField(blank=True)
    direccion       = models.CharField(max_length=200, blank=True)
    activo          = models.BooleanField(default=True)
    total_acumulado = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    limite_credito  = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    created_at      = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.nombre} {self.apellido}"

    @property
    def tier_actual(self):
        return TierConfig.objects.filter(
            empresa=self.empresa,
            activo=True,
            umbral_min__lte=self.total_acumulado,
        ).filter(
            models.Q(umbral_max__isnull=True) | models.Q(umbral_max__gt=self.total_acumulado)
        ).order_by('-umbral_min').first()

    class Meta:
        db_table = "clientes"
        constraints = [
            models.UniqueConstraint(
                fields=["empresa", "cedula_nit"],
                condition=models.Q(cedula_nit__isnull=False),
                name="unique_cedula_por_empresa"
            )
        ]


class Separado(models.Model):
    ESTADO_CHOICES = [
        ("activo",    "Activo"),
        ("pagado",    "Pagado"),
        ("cancelado", "Cancelado"),
    ]
    tienda          = models.ForeignKey("tiendas.Tienda", on_delete=models.CASCADE)
    cliente         = models.ForeignKey(Cliente, on_delete=models.CASCADE)
    empleado        = models.ForeignKey("usuarios.Empleado", on_delete=models.SET_NULL, null=True)
    total           = models.DecimalField(max_digits=12, decimal_places=2)
    abono_acumulado = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    saldo_pendiente = models.DecimalField(max_digits=12, decimal_places=2)
    fecha_limite    = models.DateField(null=True, blank=True)
    estado          = models.CharField(max_length=15, choices=ESTADO_CHOICES, default="activo")
    created_at      = models.DateTimeField(auto_now_add=True)

    # Cuándo se llevó el producto (solo separados pagados).
    entregado_at    = models.DateTimeField(null=True, blank=True)
    entregado_por   = models.ForeignKey(
        "usuarios.Empleado", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="separados_entregados")
    # Al cancelar no se devuelve plata: lo abonado queda como bono a nombre
    # del cliente para usarlo en otra compra.
    bono_saldo_favor = models.OneToOneField(
        "bonos.Bono", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="separado_origen")
    motivo_cancelacion = models.CharField(max_length=200, blank=True, default="")

    class Meta:
        db_table = "separados"


class DetalleSeparado(models.Model):
    separado        = models.ForeignKey(Separado, on_delete=models.CASCADE, related_name="detalles")
    producto        = models.ForeignKey("productos.Producto", on_delete=models.CASCADE)
    cantidad        = models.DecimalField(max_digits=12, decimal_places=2)
    precio_unitario = models.DecimalField(max_digits=12, decimal_places=2)
    subtotal        = models.DecimalField(max_digits=12, decimal_places=2)

    class Meta:
        db_table = "detalle_separados"


class AbonoSeparado(models.Model):
    separado    = models.ForeignKey(Separado, on_delete=models.CASCADE, related_name="abonos")
    empleado    = models.ForeignKey("usuarios.Empleado", on_delete=models.SET_NULL, null=True)
    monto       = models.DecimalField(max_digits=12, decimal_places=2)
    metodo_pago = models.CharField(max_length=20, default="efectivo")
    cuenta_bancaria = models.ForeignKey(
        "configuracion.CuentaBancaria", on_delete=models.SET_NULL,
        null=True, blank=True, related_name="abonos_separados",
        help_text="A que cuenta entro el pago. Null en efectivo y en los "
                  "abonos anteriores a este campo.")
    created_at  = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "abonos_separados"


class CambioSeparado(models.Model):
    """Lo que se le cambió a un separado: cómo se pagó un abono, el producto
    o la fecha límite. Queda quién, cuándo, qué había antes y por qué."""
    TIPOS = [
        ("pago",     "Tipo de pago de un abono"),
        ("producto", "Producto"),
        ("fecha",    "Fecha límite"),
    ]

    separado   = models.ForeignKey(Separado, on_delete=models.CASCADE, related_name="cambios")
    tipo       = models.CharField(max_length=10, choices=TIPOS)
    empleado   = models.ForeignKey("usuarios.Empleado", on_delete=models.SET_NULL, null=True)
    antes      = models.CharField(max_length=200)
    despues    = models.CharField(max_length=200)
    motivo     = models.CharField(max_length=200, blank=True, default="")
    # Solo en los cambios de pago: el abono y el turno de caja que se arregló.
    abono      = models.ForeignKey(AbonoSeparado, on_delete=models.SET_NULL,
                                   null=True, blank=True, related_name="cambios")
    sesion     = models.ForeignKey("caja.SesionCaja", on_delete=models.SET_NULL,
                                   null=True, blank=True, related_name="cambios_separados")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "cambios_separados"
        ordering = ["-created_at"]
