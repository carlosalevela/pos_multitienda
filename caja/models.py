from django.db import models
from django.db.models import Q, UniqueConstraint


class SesionCaja(models.Model):
    ESTADO_CHOICES = [("abierta", "Abierta"), ("cerrada", "Cerrada")]

    tienda               = models.ForeignKey("tiendas.Tienda", on_delete=models.CASCADE)
    empleado             = models.ForeignKey("usuarios.Empleado", on_delete=models.SET_NULL, null=True)
    fecha_apertura       = models.DateTimeField(auto_now_add=True)
    fecha_cierre         = models.DateTimeField(null=True, blank=True)
    monto_inicial        = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    monto_final_sistema  = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    monto_final_real     = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    diferencia           = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    # Cierre con base fija: el cajero deja la base en el cajón y cuenta solo
    # lo que entrega. monto_final_real sigue siendo TODO lo que había (lo
    # entregado + esta base), así la diferencia y los reportes no cambian.
    # Nulo en los cierres de antes (contaban todo, también la base).
    base_queda           = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    observaciones        = models.TextField(blank=True)
    estado               = models.CharField(max_length=15, choices=ESTADO_CHOICES, default="abierta")

    def __str__(self):
        return f"Caja {self.tienda} - {self.fecha_apertura.date()} [{self.estado}]"

    class Meta:
        db_table = "sesiones_caja"
        constraints = [
            UniqueConstraint(
                fields=["tienda"],
                condition=Q(estado="abierta"),
                name="una_sesion_abierta_por_tienda",
            )
        ]


# ✅ NUEVO
class MovimientoCaja(models.Model):
    TIPO_CHOICES = [
        ("venta",                "Venta"),
        ("abono_separado",       "Abono separado"),
        ("abono_credito",        "Abono crédito"),
        ("cancelacion_separado", "Cancelación separado"),
        ("gasto",                "Gasto"),
        ("ingreso_manual",       "Ingreso manual"),
    ]
    METODO_CHOICES = [
        ("efectivo",      "Efectivo"),
        ("transferencia", "Transferencia"),
        ("tarjeta",       "Tarjeta"),
    ]

    sesion      = models.ForeignKey(
                    SesionCaja, on_delete=models.CASCADE,
                    related_name="movimientos")
    tipo        = models.CharField(max_length=20, choices=TIPO_CHOICES)
    metodo_pago = models.CharField(max_length=20, choices=METODO_CHOICES,
                    default="efectivo")
    monto       = models.DecimalField(max_digits=12, decimal_places=2)
    descripcion = models.TextField(blank=True)
    referencia_id = models.IntegerField(null=True, blank=True)  # id del separado
    empleado    = models.ForeignKey(
                    "usuarios.Empleado", on_delete=models.SET_NULL,
                    null=True, blank=True)
    cuenta_bancaria = models.ForeignKey(
                    "configuracion.CuentaBancaria", on_delete=models.SET_NULL,
                    null=True, blank=True, related_name="movimientos")
    grupo_pago  = models.CharField(
                    max_length=36, null=True, blank=True, db_index=True,
                    help_text="Agrupa las filas de un mismo pago mixto. "
                              "Null en los movimientos anteriores a esta "
                              "funcionalidad.")
    created_at  = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.tipo} ${self.monto} [{self.metodo_pago}]"

    class Meta:
        db_table = "movimientos_caja"
        ordering = ["-created_at"]


def contar_pagos(qs):
    """
    Cuenta pagos del cliente, no filas de MovimientoCaja.

    Un abono mixto se guarda como varias filas que comparten grupo_pago
    (una por metodo de pago), pero para el cajero y para el cliente fue
    UN solo pago. Sin esto, abonar $3.000 en efectivo y $7.000 por Nequi
    se reportaba como 2 abonos.

    Los movimientos anteriores a esta funcionalidad tienen grupo_pago
    nulo y cuentan uno por uno, como siempre.
    """
    sueltos = qs.filter(grupo_pago__isnull=True).count()
    grupos  = (qs.filter(grupo_pago__isnull=False)
                 .values("grupo_pago").distinct().count())
    return sueltos + grupos