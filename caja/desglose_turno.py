"""
Desglose de un turno para el mensaje de cierre por WhatsApp (cierre_turno_v4).

Existe porque el mensaje v3 armaba sus números aparte y se quedaba corto:
las ventas mixtas no salían en ningún método, lo pagado con bono se sumaba
a tarjeta o transferencia, y "total a entregar" usaba lo que debía haber en
vez de lo contado. Aquí las ventas se reparten por cómo se pagaron de verdad
(efectivo + tarjeta + transferencia + bonos + a crédito = total), y el cuadre
se arma desde lo que el cierre guardó, para que siempre sume igual que él:

    base + entró en efectivo − salió en efectivo = debía haber
"""
from collections import defaultdict
from decimal import Decimal

from django.db.models import Sum
from django.utils import timezone

CERO = Decimal("0")
METODOS = ("efectivo", "tarjeta", "transferencia")


def partes_de_venta(v) -> dict:
    """
    Cuánto de una venta entró por cada medio: {efectivo, tarjeta,
    transferencia, bono}. Usa los pagos ya cargados (prefetch "pagos").

    Una venta mixta o con bono NO entró completa por un solo medio: antes los
    reportes le sumaban el total a su cuenta (Nequi recibía también la parte
    en efectivo) o dejaban por fuera la parte por transferencia.
    """
    total = v.total or CERO
    r = {"efectivo": CERO, "tarjeta": CERO, "transferencia": CERO, "bono": CERO}
    m = v.metodo_pago
    pagos = list(v.pagos.all())
    if m in METODOS:
        r[m] = total
    elif m == "bono":
        r["bono"] = total
    elif m == "mixto":
        if not pagos:              # ventas viejas sin pagos guardados
            r["efectivo"] = total
        for p in pagos:
            if p.metodo in r:
                r[p.metodo] += p.monto
    elif m.startswith("bono_"):
        parte_bono = sum((p.monto for p in pagos if p.metodo == "bono"), CERO)
        r["bono"] = parte_bono
        otro = m[len("bono_"):]
        if otro in METODOS:
            r[otro] = total - parte_bono
    return r


def _suma(qs, campo="monto"):
    return qs.aggregate(t=Sum(campo))["t"] or CERO


def desglose_turno(sesion) -> dict:
    from caja.models import contar_pagos
    from contabilidad.models import Gasto
    from devoluciones.models import Devolucion, REEMBOLSADO
    from bonos.models import Bono
    from ventas.models import PagoVenta, Venta

    todas_v = Venta.objects.filter(sesion_caja=sesion, estado="completada")

    # ── Venta de bonos: plata que entra por un bono, no por mercancía ──
    ids_bonos = Bono.objects.filter(venta_origen__in=todas_v).values("venta_origen_id")
    ventas_bono = todas_v.filter(id__in=ids_bonos)
    bonos_vendidos = {m: _suma(ventas_bono.filter(metodo_pago=m), "total") for m in METODOS}
    bonos_vendidos["otros"] = _suma(ventas_bono.exclude(metodo_pago__in=METODOS), "total")
    bonos_vendidos["cantidad"] = ventas_bono.count()

    # ── Cambios desde el POS: la venta nueva la cubre en parte lo devuelto;
    #    solo lo que se pagó encima es plata (va a "cobrado en cambios").
    ids_cambio = (PagoVenta.objects.filter(venta__in=todas_v, metodo__in=["devolucion", "nota_credito"])
                  .values("venta_id"))
    pagos_cambio_pos = {m: _suma(PagoVenta.objects.filter(venta_id__in=ids_cambio, metodo=m))
                        for m in METODOS}

    # ── Ventas de productos, por cómo se pagaron ───────────
    base_v = todas_v.exclude(id__in=ids_bonos).exclude(id__in=ids_cambio)
    pago = defaultdict(lambda: CERO)   # efectivo, tarjeta, transferencia, bono, credito

    for m in METODOS:
        pago[m] += _suma(base_v.filter(metodo_pago=m), "total")
    pago["bono"] += _suma(base_v.filter(metodo_pago="bono"), "total")
    pago["credito"] += _suma(base_v.filter(metodo_pago="credito"), "total")

    # Mixtas: según sus pagos. Las viejas sin pagos guardados cuentan como
    # efectivo, igual que en el cierre de caja.
    mixtas = base_v.filter(metodo_pago="mixto")
    con_pagos = PagoVenta.objects.filter(venta__in=mixtas).values("venta_id")
    for r in (PagoVenta.objects.filter(venta__in=mixtas)
              .values("metodo").annotate(t=Sum("monto"))):
        clave = r["metodo"] if r["metodo"] in (*METODOS, "bono") else "efectivo"
        pago[clave] += r["t"] or CERO
    pago["efectivo"] += _suma(mixtas.exclude(id__in=con_pagos), "total")

    # Bono + otro método: la parte del bono va a bonos y el resto a su método.
    for metodo in METODOS:
        qs = base_v.filter(metodo_pago=f"bono_{metodo}")
        total = _suma(qs, "total")
        parte_bono = _suma(PagoVenta.objects.filter(venta__in=qs, metodo="bono"))
        pago["bono"] += parte_bono
        pago[metodo] += total - parte_bono

    total_ventas = _suma(base_v, "total")

    # ── Abonos ─────────────────────────────────────────────
    movs = sesion.movimientos.all()

    def por_metodo(qs):
        return {m: _suma(qs.filter(metodo_pago=m)) for m in METODOS}

    # Igual que el cierre de caja: el abono con que se crea el separado es
    # "ingreso de separados"; los pagos de después son "abonos a separados".
    todos_sep = movs.filter(tipo="abono_separado")
    ingresos_sep = todos_sep.filter(descripcion__icontains="Abono inicial")
    abonos_sep = todos_sep.exclude(descripcion__icontains="Abono inicial")
    abonos_cre = movs.filter(tipo="abono_credito")

    # ── Gastos ─────────────────────────────────────────────
    gastos = Gasto.objects.filter(sesion_caja=sesion)
    gastos_m = {m: _suma(gastos.filter(metodo_pago=m)) for m in METODOS}
    gastos_otros = _suma(gastos.exclude(metodo_pago__in=METODOS))

    # ── Devoluciones y cambios (neto por método: + sale, − entra) ──
    cierre = sesion.fecha_cierre or timezone.now()
    devs = Devolucion.objects.filter(tienda=sesion.tienda, estado="procesada",
                                     created_at__gte=sesion.fecha_apertura, created_at__lte=cierre)
    dev_m, cobrado_m, devuelto_m = {}, {}, {}
    for m in METODOS:
        reembolso = (devs.filter(tipo="devolucion", metodo_devolucion=m)
                     .aggregate(t=Sum(REEMBOLSADO))["t"] or CERO)
        devolver = _suma(devs.filter(tipo="cambio", tipo_diferencia="devolver", metodo_pago_diferencia=m), "diferencia")
        cobrar = _suma(devs.filter(tipo="cambio", tipo_diferencia="cobrar", metodo_pago_diferencia=m), "diferencia")
        dev_m[m] = reembolso + devolver - cobrar
        cobrado_m[m] = cobrar + pagos_cambio_pos[m]   # el cliente pagó la diferencia
        devuelto_m[m] = reembolso + devolver  # plata que salió al cliente

    # ── Cuadre del efectivo ────────────────────────────────
    base = sesion.monto_inicial or CERO
    debia = sesion.monto_final_sistema if sesion.monto_final_sistema is not None else base
    contado = sesion.monto_final_real or CERO
    diferencia = sesion.diferencia if sesion.diferencia is not None else contado - debia
    cancel_ef = _suma(movs.filter(tipo="cancelacion_separado", metodo_pago="efectivo"))
    salio = gastos_m["efectivo"] + devuelto_m["efectivo"] + cancel_ef
    # Se deduce de lo que guardó el cierre: así la cuenta siempre da.
    entro = debia - base + salio

    return {
        "tienda": sesion.tienda.nombre,
        "fecha": timezone.localtime(cierre),
        "ventas": {
            "total": total_ventas,
            "cantidad": base_v.count(),
            "efectivo": pago["efectivo"],
            "tarjeta": pago["tarjeta"],
            "transferencia": pago["transferencia"],
            "bono": pago["bono"],
            "credito": pago["credito"],
        },
        "bonos_vendidos": bonos_vendidos,
        "ingresos_separados": {**por_metodo(ingresos_sep), "cantidad": ingresos_sep.count()},
        "abonos_separados": {**por_metodo(abonos_sep), "cantidad": contar_pagos(abonos_sep)},
        "abonos_credito": {**por_metodo(abonos_cre), "cantidad": contar_pagos(abonos_cre)},
        "gastos": {**gastos_m, "otros": gastos_otros, "cantidad": gastos.count()},
        "devoluciones": {**dev_m, "cantidad": devs.count()},
        "cambios_cobrados": cobrado_m,
        "plata_devuelta": devuelto_m,
        "cuadre": {
            "base": base,
            "entro": entro,
            "salio": salio,
            "debia": debia,
            "contado": contado,
            "diferencia": diferencia,
            "entregar": max(contado - base, CERO),
        },
    }
