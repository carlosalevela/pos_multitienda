"""
Cuanto entro (neto) a cada cuenta bancaria.

Existe porque la misma consulta estaba duplicada en ResumenCuentasView y en
el serializer de la sesion de caja, y las dos se quedaron cortas: sumaban
solo ventas y abonos, asi que los cambios cobrados por Nequi no aparecian
y el bloque "INGRESOS POR CUENTA" del cierre mostraba menos de lo que
realmente habia entrado.
"""
from devoluciones.models import REEMBOLSADO

from django.db.models import Sum
from django.utils import timezone


def totales_por_cuenta(tienda, sesion=None):
    """
    Devuelve {cuenta_bancaria_id: monto_neto} para [tienda].

    Con [sesion] se limita a ese turno; sin ella es el acumulado historico.

    Suma:
      + ventas completadas con cuenta destino
        (la compra de bonos ya entra aqui: se registra como una venta)
      + abonos de separado no-efectivo
      + diferencia cobrada en cambios
      - diferencia devuelta en cambios
      - devoluciones no-efectivo
    """
    from ventas.models import Venta
    from devoluciones.models import Devolucion

    tot = {}

    def add(cuenta_id, monto):
        if cuenta_id is None or monto is None:
            return
        tot[cuenta_id] = tot.get(cuenta_id, 0.0) + float(monto)

    # ── Ventas ────────────────────────────────────────────
    # A la cuenta va solo la parte pagada por transferencia o tarjeta. Antes
    # se sumaba el total: una venta mixta de $25.000 ($11.000 en efectivo y
    # $14.000 por Nequi) le cargaba los $25.000 a Nequi.
    from caja.desglose_turno import partes_de_venta
    qv = Venta.objects.filter(
        tienda=tienda, estado="completada", cuenta_destino__isnull=False,
    ).prefetch_related("pagos")
    if sesion is not None:
        qv = qv.filter(sesion_caja=sesion)
    for v in qv:
        partes = partes_de_venta(v)
        add(v.cuenta_destino_id, partes["transferencia"] + partes["tarjeta"])

    # ── Abonos de separado no-efectivo ────────────────────
    # Se leen del abono mismo y no del movimiento de caja: una transferencia
    # puede llegar sin caja abierta y igual entró a la cuenta.
    from clientes.models import AbonoSeparado
    qa = AbonoSeparado.objects.filter(
        separado__tienda=tienda,
        cuenta_bancaria__isnull=False,
        metodo_pago__in=["tarjeta", "transferencia"],
    )
    if sesion is not None:
        cierre_a = sesion.fecha_cierre or timezone.now()
        qa = qa.filter(created_at__gte=sesion.fecha_apertura, created_at__lte=cierre_a)
    for r in qa.values("cuenta_bancaria_id").annotate(t=Sum("monto")):
        add(r["cuenta_bancaria_id"], r["t"])

    # ── Devoluciones y cambios ────────────────────────────
    qd = Devolucion.objects.filter(
        tienda=tienda, estado="procesada", cuenta_destino__isnull=False,
    )
    if sesion is not None:
        cierre = sesion.fecha_cierre or timezone.now()
        qd = qd.filter(
            created_at__gte=sesion.fecha_apertura,
            created_at__lte=cierre,
        )

    # Diferencia cobrada en un cambio: entra plata.
    for r in (qd.filter(tipo="cambio", tipo_diferencia="cobrar")
                .values("cuenta_destino_id").annotate(t=Sum("diferencia"))):
        add(r["cuenta_destino_id"], r["t"])

    # Diferencia devuelta en un cambio: sale plata.
    for r in (qd.filter(tipo="cambio", tipo_diferencia="devolver")
                .values("cuenta_destino_id").annotate(t=Sum("diferencia"))):
        add(r["cuenta_destino_id"], -float(r["t"] or 0))

    # Devolucion pura pagada por cuenta: sale plata.
    for r in (qd.filter(tipo="devolucion")
                .exclude(metodo_devolucion__in=["efectivo", "nota_credito"])
                .values("cuenta_destino_id")
                .annotate(t=Sum(REEMBOLSADO))):
        add(r["cuenta_destino_id"], -float(r["t"] or 0))

    return tot


def resumen_cuentas(tienda, cuentas, sesion=None):
    """
    Arma la lista que consumen el cierre y el ticket termico.

    Omite las cuentas que no movieron nada, para no imprimir filas en $0.
    """
    del_turno = totales_por_cuenta(tienda, sesion=sesion) if sesion else {}
    acumulado = totales_por_cuenta(tienda)

    result = []
    for c in cuentas:
        sesion_t = del_turno.get(c.id, 0.0)
        acum_t = acumulado.get(c.id, 0.0)
        if sesion_t == 0 and acum_t == 0:
            continue
        result.append({
            "id":              c.id,
            "nombre":          c.nombre,
            "tipo":            c.tipo,
            "tipo_display":    c.get_tipo_display(),
            "numero":          c.numero,
            "sesion_total":    sesion_t,
            "total_acumulado": acum_t,
        })
    return result
