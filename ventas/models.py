from django.db import models, transaction
from django.utils import timezone
from django.conf import settings


class Venta(models.Model):
    METODOS_PAGO = [
        ("efectivo",           "Efectivo"),
        ("tarjeta",            "Tarjeta"),
        ("transferencia",      "Transferencia"),
        ("mixto",              "Mixto"),
        ("credito",            "Crédito"),
        ("bono",               "Bono"),
        ("bono_efectivo",      "Bono + Efectivo"),
        ("bono_tarjeta",       "Bono + Tarjeta"),
        ("bono_transferencia", "Bono + Transferencia"),
    ]
    ESTADOS = [
        ("completada", "Completada"),
        ("anulada",    "Anulada"),
    ]

    empresa = models.ForeignKey(
        "empresas.Empresa",
        on_delete=models.PROTECT,
        related_name="ventas",
    )

    numero_factura  = models.CharField(max_length=20)
    tienda          = models.ForeignKey(
        "tiendas.Tienda",
        on_delete=models.PROTECT,
        related_name="ventas",
    )
    sesion_caja     = models.ForeignKey(
        "caja.SesionCaja",
        on_delete=models.PROTECT,
        related_name="ventas",
    )
    cliente         = models.ForeignKey(
        "clientes.Cliente",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )
    empleado        = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
    )

    subtotal        = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    descuento_total = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    impuesto_total  = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    total           = models.DecimalField(max_digits=12, decimal_places=2, default=0)

    # ── Pago principal (compatibilidad hacia atrás) ──────────────────────────
    metodo_pago     = models.CharField(
        max_length=20,
        choices=METODOS_PAGO,
        default="efectivo",
    )
    monto_recibido  = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    vuelto          = models.DecimalField(max_digits=12, decimal_places=2, default=0)

    cuenta_destino  = models.ForeignKey(
        "configuracion.CuentaBancaria",
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name="ventas",
        help_text="Cuenta Nequi/DaviPlata/Datáfono que recibió el pago.",
    )

    a_credito       = models.BooleanField(default=False)

    estado          = models.CharField(
        max_length=20,
        choices=ESTADOS,
        default="completada",
    )
    observaciones   = models.TextField(blank=True, null=True)
    created_at      = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=["empresa", "tienda", "-created_at"]),
            models.Index(fields=["sesion_caja"]),
            models.Index(fields=["estado"]),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["empresa", "numero_factura"],
                name="venta_empresa_numero_factura_uniq",
            ),
        ]

    def __str__(self):
        return self.numero_factura

    # ── Helper para número de factura ────────────────────────────────────────
    @classmethod
    def generar_numero_factura(cls, empresa):
        from .models import ConsecutivoFactura  # evita referencia circular si el modelo está abajo
        nuevo_num = ConsecutivoFactura.siguiente_numero(empresa)
        return f"FAC-{nuevo_num:06d}"
    
    # ── Helpers de pagos ─────────────────────────────────────────────────────
    @property
    def total_pagado(self):
        """Suma real de todos los pagos. Usa el prefetch cache si está disponible
        para evitar N+1 en vistas de lista (CarteraView, CreditosClienteView)."""
        cache = getattr(self, '_prefetched_objects_cache', {})
        if 'pagos' in cache:
            return sum(p.monto for p in self.pagos.all())
        return self.pagos.aggregate(total=models.Sum("monto"))["total"] or 0

    @property
    def saldo_pendiente(self):
        """Diferencia entre lo que se debe y lo que se pagó."""
        from decimal import Decimal
        return Decimal(str(self.total)) - Decimal(str(self.total_pagado))


class DetalleVenta(models.Model):
    venta           = models.ForeignKey(
        Venta,
        on_delete=models.CASCADE,
        related_name="detalles",
    )
    producto        = models.ForeignKey("productos.Producto", on_delete=models.PROTECT)
    cantidad        = models.DecimalField(max_digits=10, decimal_places=2)
    precio_unitario = models.DecimalField(max_digits=12, decimal_places=2)
    costo_unitario  = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    descuento       = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    subtotal        = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    # El cajero lo cobró al por mayor sin llegar a la cantidad mínima.
    mayoreo_manual  = models.BooleanField(default=False)

    def __str__(self):
        return f"{self.venta.numero_factura} - {self.producto.nombre}"


class PagoVenta(models.Model):
    """
    Registro de cada pago aplicado a una venta.
    """

    METODOS = [
        ("efectivo",      "Efectivo"),
        ("tarjeta",       "Tarjeta"),
        ("transferencia", "Transferencia"),
        ("bono",          "Bono"),
        ("nota_credito",  "Nota Crédito"),
        ("devolucion",    "Reconocimiento por devolución"),
    ]

    venta  = models.ForeignKey(
        Venta,
        on_delete=models.CASCADE,
        related_name="pagos",
    )
    metodo = models.CharField(max_length=20, choices=METODOS)
    monto  = models.DecimalField(max_digits=12, decimal_places=2)
    # Solo en los abonos a crédito por transferencia o tarjeta: a qué cuenta
    # entró. Los pagos de la venta misma usan venta.cuenta_destino.
    cuenta_bancaria = models.ForeignKey(
        "configuracion.CuentaBancaria", on_delete=models.SET_NULL,
        null=True, blank=True, related_name="abonos_credito")
    empleado   = models.ForeignKey(
        "usuarios.Empleado", on_delete=models.SET_NULL,
        null=True, blank=True, related_name="+")
    # Null en los pagos anteriores a este campo (no se sabe cuándo fueron).
    created_at = models.DateTimeField(null=True, blank=True, default=timezone.now)

    class Meta:
        indexes = [
            models.Index(fields=["venta"]),
        ]

    def __str__(self):
        return f"{self.venta.numero_factura} | {self.metodo} | {self.monto}"
    
class ConsecutivoFactura(models.Model):
    empresa = models.OneToOneField(
        "empresas.Empresa",
        on_delete=models.CASCADE,
        related_name="consecutivo_factura",
    )
    ultimo_numero = models.PositiveIntegerField(default=0)

    def __str__(self):
        return f"{self.empresa.nombre} → {self.ultimo_numero}"

    @classmethod
    def siguiente_numero(cls, empresa):
        """
        Devuelve el siguiente número entero para la empresa.
        Si no existe el registro, lo inicializa desde el máximo real en ventas
        para evitar colisiones con facturas creadas antes de existir el contador.
        """
        with transaction.atomic():
            if not cls.objects.filter(empresa=empresa).exists():
                # Primera vez: parte del máximo existente, no de 0
                ultimo_real = 0
                for num in Venta.objects.filter(
                    empresa=empresa, numero_factura__startswith='FAC-'
                ).values_list('numero_factura', flat=True):
                    try:
                        n = int(num[4:])
                        if n > ultimo_real:
                            ultimo_real = n
                    except ValueError:
                        pass
                cls.objects.get_or_create(
                    empresa=empresa,
                    defaults={"ultimo_numero": ultimo_real},
                )

            obj = cls.objects.select_for_update().get(empresa=empresa)
            obj.ultimo_numero += 1
            obj.save(update_fields=["ultimo_numero"])
            return obj.ultimo_numero