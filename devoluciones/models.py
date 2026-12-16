from django.db import models
from django.conf import settings


class Devolucion(models.Model):
    METODOS = [
        ("efectivo", "Efectivo"),
        ("transferencia", "Transferencia"),
        ("tarjeta", "Tarjeta"),
        ("nota_credito", "Nota Crédito"),
        # No salió plata: todo quedó en un bono de saldo a favor.
        ("saldo_favor", "Saldo a favor"),
    ]

    ESTADOS = [
        ("procesada", "Procesada"),
        ("cancelada", "Cancelada"),
    ]

    TIPOS = [
        ("devolucion", "Devolución"),
        ("cambio", "Cambio"),
    ]

    MOTIVOS_CAMBIO = [
        ("gusto",           "Por gusto"),
        ("averia",          "Avería"),
        ("producto_danado", "Producto dañado"),
    ]

    TIPOS_DIFERENCIA = [
        ("exacto", "Exacto"),
        ("cobrar", "Cobrar"),
        ("devolver", "Devolver"),
        # Lo que se le debía quedó en un bono: no salió plata.
        ("saldo_favor", "Saldo a favor"),
    ]

    # Viene de una venta (FAC) o de un separado ya pagado (SEP). Uno de los dos.
    venta = models.ForeignKey(
        "ventas.Venta",
        on_delete=models.PROTECT,
        related_name="devoluciones",
        null=True, blank=True,
    )
    separado = models.ForeignKey(
        "clientes.Separado",
        on_delete=models.PROTECT,
        related_name="devoluciones",
        null=True, blank=True,
    )
    tienda = models.ForeignKey(
        "tiendas.Tienda",
        on_delete=models.PROTECT,
        related_name="devoluciones",
    )
    empleado = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
    )

    total_devuelto = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    metodo_devolucion = models.CharField(max_length=20, choices=METODOS, default="efectivo")
    tipo = models.CharField(max_length=20, choices=TIPOS, default="devolucion")
    estado = models.CharField(max_length=20, choices=ESTADOS, default="procesada")
    observaciones = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    # ── Campos de cambio ─────────────────────────────
    motivo_cambio = models.CharField(
        max_length=20, choices=MOTIVOS_CAMBIO, blank=True, default=""
    )
    producto_reemplazo = models.ForeignKey(
        "productos.Producto",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="cambios_como_reemplazo",
    )
    cantidad_reemplazo = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
    )

    total_reemplazo = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
    )
    diferencia = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
    )
    tipo_diferencia = models.CharField(
        max_length=20,
        choices=TIPOS_DIFERENCIA,
        blank=True,
        default="",
    )

    metodo_pago_diferencia = models.CharField(
        max_length=20,
        choices=METODOS,
        blank=True,
        default="",
    )
    cuenta_destino = models.ForeignKey(
        "configuracion.CuentaBancaria",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="devoluciones",
    )
    monto_recibido = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
    )
    # Parte de lo devuelto que abonó a la deuda de una venta a crédito (no
    # salió plata). Lo que sale de la caja o de la cuenta es
    # total_devuelto − abonado_credito.
    abonado_credito = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    cambio_entregado = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
    )

    # ── Saldo a favor y autorización ─────────────────
    # Parte de lo que se le debía al cliente que quedó en un bono (no salió
    # plata). En una devolución: total_devuelto − abonado_credito − a_bono es
    # lo que salió en plata. En un cambio: lo que sobró y quedó en el bono.
    a_bono = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    bono_favor = models.ForeignKey(
        "bonos.Bono", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="devoluciones_origen")
    # Quién autorizó que saliera plata y por qué (tiendas que lo piden).
    autorizado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="devoluciones_autorizadas")
    motivo_plata = models.CharField(max_length=200, blank=True, default="")
    # Lo que se llevó en un cambio es como una venta nueva: si después lo
    # devuelve o lo vuelve a cambiar, esta devolución apunta a ese cambio
    # (DEV-12) en lugar de una factura o un separado.
    cambio_origen = models.ForeignKey(
        "self", on_delete=models.PROTECT, null=True, blank=True,
        related_name="devoluciones_del_cambio")

    class Meta:
        indexes = [
            models.Index(fields=["tienda", "-created_at"]),
            models.Index(fields=["venta"]),
            models.Index(fields=["estado"]),
            models.Index(fields=["tipo"]),
        ]

    @property
    def referencia(self) -> str:
        """Número de lo que se cambió: FAC-000123, SEP-000058 o DEV-12."""
        if self.venta_id:
            return self.venta.numero_factura
        if self.separado_id:
            return f"SEP-{self.separado_id:06d}"
        if self.cambio_origen_id:
            return f"DEV-{self.cambio_origen_id}"
        return ""

    @property
    def cliente(self):
        if self.venta_id:
            return self.venta.cliente
        if self.separado_id:
            return self.separado.cliente
        if self.cambio_origen_id:
            return self.cambio_origen.cliente
        return None

    def __str__(self):
        return f"DEV-{self.id} | {self.referencia}"


class DetalleDevolucion(models.Model):
    devolucion = models.ForeignKey(
        Devolucion,
        on_delete=models.CASCADE,
        related_name="detalles",
    )
    producto = models.ForeignKey(
        "productos.Producto",
        on_delete=models.PROTECT,
    )
    cantidad = models.DecimalField(max_digits=10, decimal_places=2)
    precio_unitario = models.DecimalField(max_digits=12, decimal_places=2)
    subtotal = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    motivo = models.CharField(max_length=200, blank=True, default="")
    # True: va a averías (dañado). False: vuelve al stock para vender.
    a_averias = models.BooleanField(default=True)

    def save(self, *args, **kwargs):
        self.subtotal = self.cantidad * self.precio_unitario
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.devolucion} - {self.producto.nombre}"


class DetalleReemplazo(models.Model):
    devolucion = models.ForeignKey(
        Devolucion,
        on_delete=models.CASCADE,
        related_name="reemplazos",
    )
    producto = models.ForeignKey(
        "productos.Producto",
        on_delete=models.PROTECT,
    )
    cantidad = models.DecimalField(max_digits=10, decimal_places=2)
    precio_unitario = models.DecimalField(max_digits=12, decimal_places=2)
    subtotal = models.DecimalField(max_digits=12, decimal_places=2, default=0)

    def save(self, *args, **kwargs):
        self.subtotal = self.cantidad * self.precio_unitario
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.devolucion} - reemplazo {self.producto.nombre}"

# Lo que de verdad salió en plata en una devolución (sin lo que abonó a la
# deuda de una venta a crédito ni lo que quedó como saldo a favor en un bono).
# Para sumar por método de pago.
from django.db.models import DecimalField as _DecimalField, ExpressionWrapper as _EW, F as _F  # noqa: E402
REEMBOLSADO = _EW(_F("total_devuelto") - _F("abonado_credito") - _F("a_bono"),
                  output_field=_DecimalField(max_digits=12, decimal_places=2))

# Cuánto le quita una devolución o un cambio a lo vendido, para los reportes:
#   • devolución: todo lo devuelto (total_reemplazo vacío).
#   • cambio en el módulo de devoluciones: lo devuelto menos lo que el cliente
#     se llevó a cambio (total_reemplazo). Si se llevó algo más caro y pagó la
#     diferencia, queda negativo: el cambio SUMÓ a las ventas.
#   • cambio desde el POS: total_reemplazo vacío, se resta todo lo devuelto,
#     porque lo que se llevó ya quedó como una venta nueva.
# Antes los reportes restaban lo devuelto entero también en los cambios del
# módulo, como si fueran ventas perdidas.
from django.db.models import Value as _Value  # noqa: E402
from django.db.models.functions import Coalesce as _Coalesce  # noqa: E402
IMPACTO_VENTAS = _EW(
    _F("total_devuelto") - _Coalesce(_F("total_reemplazo"), _Value(0, output_field=_DecimalField())),
    output_field=_DecimalField(max_digits=12, decimal_places=2))
