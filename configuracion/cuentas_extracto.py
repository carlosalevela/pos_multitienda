"""
Extracto de las cuentas (Nequi, DaviPlata, datáfono, banco): todo lo que
entró y salió de cada una, y cuánto debería haber.

Entra:
  + ventas completadas con cuenta (solo la parte por transferencia o
    tarjeta; la compra de bonos también es una venta)
  + abonos de separado por transferencia o tarjeta
  + abonos a crédito por transferencia o tarjeta (los que tienen cuenta)
  + la diferencia que se cobró en un cambio
Sale:
  − la diferencia que se devolvió en un cambio
  − lo que se devolvió en una devolución por cuenta
  − gastos pagados desde la cuenta; ahí van también los pagos a
    proveedores y la nómina, que se guardan como gasto

"Debería haber" sale del saldo inicial que se puso a mano (lo que decía el
banco al empezar un día) más lo que entró y menos lo que salió desde ese
día. Sin saldo inicial no se sabe.

Una venta anulada no cuenta (ni su entrada ni su salida): se toma como si
la plata se hubiera devuelto por el mismo medio.
"""
from datetime import datetime, time, timedelta
from decimal import Decimal

from django.db.models import Q
from django.utils import timezone

CERO = Decimal("0")

TITULOS = {
    "venta":          "Venta",
    "abono_separado": "Abono de separado",
    "abono_credito":  "Abono a crédito",
    "cambio_cobro":   "Cambio · cobró la diferencia",
    "cambio_devuelto": "Cambio · devolvió la diferencia",
    "devolucion":     "Devolución · devolvió la plata",
    "gasto":          "Gasto",
    "proveedor":      "Pago a proveedor",
    "nomina":         "Nómina",
}


def _inicio(d):
    return timezone.make_aware(datetime.combine(d, time.min))


def _nombre(e):
    if e is None:
        return ""
    return " ".join(x for x in (e.nombre, e.apellido) if x).strip()


def _mov(cuenta_id, fecha, tipo, monto, *, referencia="", detalle="",
         empleado="", tienda=None, id_origen=None):
    return {
        "cuenta_id":  cuenta_id,
        "fecha":      fecha,
        "tipo":       tipo,
        "titulo":     TITULOS[tipo],
        "referencia": referencia,
        "detalle":    detalle,
        "empleado":   empleado,
        "tienda_id":  tienda.id if tienda else None,
        "tienda":     tienda.nombre if tienda else "",
        "monto":      monto,          # Decimal con signo: + entra, − sale
        "id_origen":  id_origen,
    }


def movimientos(cuenta_ids, desde, hasta):
    """Movimientos de [cuenta_ids] con fecha en [desde, hasta) (aware),
    en orden. `monto` va con signo."""
    from caja.desglose_turno import partes_de_venta
    from clientes.models import AbonoSeparado
    from contabilidad.models import Gasto
    from devoluciones.models import Devolucion, REEMBOLSADO
    from ventas.models import PagoVenta, Venta

    ids = list(cuenta_ids)
    if not ids:
        return []
    out = []

    # ── Ventas ────────────────────────────────────────────
    for v in (Venta.objects
              .filter(cuenta_destino_id__in=ids, estado="completada",
                      created_at__gte=desde, created_at__lt=hasta)
              .select_related("tienda", "empleado", "cliente")
              .prefetch_related("pagos")):
        partes = partes_de_venta(v)
        monto = partes["transferencia"] + partes["tarjeta"]
        if not monto:
            continue
        detalle = ""
        if monto != (v.total or CERO):
            detalle = f"parte por cuenta de ${v.total:,.0f}".replace(",", ".")
        out.append(_mov(v.cuenta_destino_id, v.created_at, "venta", monto,
                        referencia=v.numero_factura, detalle=detalle,
                        empleado=_nombre(v.empleado), tienda=v.tienda,
                        id_origen=v.id))

    # ── Abonos de separado ────────────────────────────────
    for a in (AbonoSeparado.objects
              .filter(cuenta_bancaria_id__in=ids,
                      metodo_pago__in=["tarjeta", "transferencia"],
                      created_at__gte=desde, created_at__lt=hasta)
              .select_related("separado__tienda", "separado__cliente", "empleado")):
        c = a.separado.cliente
        cliente = f"{c.nombre} {c.apellido}".strip() if c else ""
        out.append(_mov(a.cuenta_bancaria_id, a.created_at, "abono_separado", a.monto,
                        referencia=f"SEP-{a.separado_id}", detalle=cliente,
                        empleado=_nombre(a.empleado), tienda=a.separado.tienda,
                        id_origen=a.separado_id))

    # ── Abonos a crédito ──────────────────────────────────
    for p in (PagoVenta.objects
              .filter(cuenta_bancaria_id__in=ids,
                      metodo__in=["tarjeta", "transferencia"],
                      created_at__gte=desde, created_at__lt=hasta)
              .exclude(venta__estado="anulada")
              .select_related("venta__tienda", "venta__cliente", "empleado")):
        c = p.venta.cliente
        cliente = f"{c.nombre} {c.apellido}".strip() if c else ""
        out.append(_mov(p.cuenta_bancaria_id, p.created_at, "abono_credito", p.monto,
                        referencia=p.venta.numero_factura, detalle=cliente,
                        empleado=_nombre(p.empleado), tienda=p.venta.tienda,
                        id_origen=p.venta_id))

    # ── Cambios y devoluciones ────────────────────────────
    qd = (Devolucion.objects
          .filter(cuenta_destino_id__in=ids, estado="procesada",
                  created_at__gte=desde, created_at__lt=hasta)
          .select_related("tienda", "empleado", "venta")
          .annotate(_reembolsado=REEMBOLSADO))
    for d in qd:
        ref = f"DEV-{d.id}"
        factura = d.venta.numero_factura if d.venta_id else ""
        if d.tipo == "cambio":
            dif = d.diferencia or CERO
            if not dif:
                continue
            if d.tipo_diferencia == "cobrar":
                tipo, monto = "cambio_cobro", dif
            elif d.tipo_diferencia == "devolver":
                tipo, monto = "cambio_devuelto", -dif
            else:
                continue
        elif d.tipo == "devolucion":
            if d.metodo_devolucion in ("efectivo", "nota_credito"):
                continue
            monto = -(d._reembolsado or CERO)
            if not monto:
                continue
            tipo = "devolucion"
        else:
            continue
        out.append(_mov(d.cuenta_destino_id, d.created_at, tipo, monto,
                        referencia=ref, detalle=f"de {factura}" if factura else "",
                        empleado=_nombre(d.empleado), tienda=d.tienda,
                        id_origen=d.id))

    # ── Gastos (y pagos a proveedores y nómina) ───────────
    # El gasto se cuenta en su fecha (puede ser de otro día que su registro).
    for g in (Gasto.objects
              .filter(cuenta_bancaria_id__in=ids,
                      fecha__gte=timezone.localtime(desde).date(),
                      fecha__lte=timezone.localtime(hasta - timedelta(microseconds=1)).date())
              .select_related("tienda", "empleado")):
        hora = timezone.localtime(g.created_at).time() if g.created_at else time(12)
        fecha = timezone.make_aware(datetime.combine(g.fecha, hora))
        if not (desde <= fecha < hasta):
            continue
        cat = (g.categoria or "").strip()
        tiene_nomina = _tiene_pago_nomina(g)
        if cat.lower() == "proveedor":
            tipo = "proveedor"
            ref, _, prov = (g.descripcion or "").partition(" — ")
            referencia, detalle = ref.strip(), prov.strip()
        elif tiene_nomina or cat.lower() in ("nómina", "nomina"):
            tipo = "nomina"
            referencia, detalle = "", (g.descripcion or "").strip()
        else:
            tipo = "gasto"
            referencia = cat
            detalle = (g.descripcion or "").strip()
        out.append(_mov(g.cuenta_bancaria_id, fecha, tipo, -(g.monto or CERO),
                        referencia=referencia, detalle=detalle,
                        empleado=_nombre(g.empleado), tienda=g.tienda,
                        id_origen=g.id))

    out.sort(key=lambda m: (m["fecha"], m["tipo"], m["id_origen"] or 0))
    return out


def _tiene_pago_nomina(g):
    try:
        return g.pago_nomina is not None
    except Exception:
        return False


def saldo_vigente(cuenta, hasta_dia):
    """El saldo inicial más reciente que no pasa de [hasta_dia]."""
    return (cuenta.saldos.filter(fecha__lte=hasta_dia)
            .select_related("creado_por").order_by("-fecha", "-created_at").first())


def _neto(lista):
    return sum((m["monto"] for m in lista), CERO)


def extracto(cuentas, desde_dia, hasta_dia):
    """Resumen de cada cuenta en el período [desde_dia, hasta_dia] (fechas,
    ambas incluidas) y los movimientos de cada una.

    Devuelve (resumen_por_cuenta, movimientos_por_cuenta). En cada
    movimiento del período va `saldo` (lo que debería haber después de él)
    si la cuenta tiene saldo inicial."""
    desde = _inicio(desde_dia)
    hasta = _inicio(hasta_dia + timedelta(days=1))

    cuentas = list(cuentas)
    saldos = {c.id: saldo_vigente(c, hasta_dia) for c in cuentas}
    # Hace falta mirar desde el saldo inicial si es anterior al período.
    inicio = min([desde] + [_inicio(s.fecha) for s in saldos.values() if s])
    todos = movimientos([c.id for c in cuentas], inicio, hasta)

    por_cuenta = {c.id: [] for c in cuentas}
    for m in todos:
        por_cuenta[m["cuenta_id"]].append(m)

    resumen, del_periodo = {}, {}
    for c in cuentas:
        lista = por_cuenta[c.id]
        periodo = [m for m in lista if m["fecha"] >= desde]
        entro = sum((m["monto"] for m in periodo if m["monto"] > 0), CERO)
        salio = -sum((m["monto"] for m in periodo if m["monto"] < 0), CERO)
        s = saldos[c.id]
        habia = deberia = None
        if s is not None:
            ini_s = _inicio(s.fecha)
            if ini_s <= desde:
                habia = s.monto + _neto(m for m in lista if ini_s <= m["fecha"] < desde)
            else:
                # El saldo es de un día dentro del período: hacia atrás.
                habia = s.monto - _neto(m for m in lista if desde <= m["fecha"] < ini_s)
            deberia = habia + entro - salio
            corrido = habia
            for m in periodo:
                corrido += m["monto"]
                m["saldo"] = corrido
        resumen[c.id] = {
            "saldo": s, "habia": habia, "entro": entro, "salio": salio,
            "deberia": deberia, "movimientos": len(periodo),
        }
        del_periodo[c.id] = periodo
    return resumen, del_periodo
