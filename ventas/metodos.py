"""
Reparte ventas por el medio con que de verdad se pagaron.

Es la ÚNICA regla para todos los reportes (cierres, resumen del día, del mes,
por rango, por empleado y por sesión). Antes cada reporte agrupaba por
`metodo_pago` a su manera: unos mostraban "Mixto" como si fuera un medio,
otros metían la venta mixta completa en uno solo, y la venta "bono + tarjeta"
se contaba entera como tarjeta. Así los reportes no coincidían entre sí.

Reglas (las mismas de caja.desglose_turno.partes_de_venta):
  • efectivo / tarjeta / transferencia / bono / credito → todo a ese medio.
  • mixto        → según sus pagos (PagoVenta); las viejas sin pagos, efectivo.
  • bono_<medio> → la parte del bono a "bono" y el resto a <medio>.
  • Pagos "devolucion" / "nota_credito" (cambio desde el POS) no son plata:
    van a "cambio".

Devuelve, por cada grupo, {medio: {"total": Decimal, "cantidad": int}}, donde
cantidad = número de ventas que usaron ese medio (una venta mixta cuenta en
cada medio que usó). La suma de los totales = la suma de las ventas.
"""
from collections import defaultdict
from decimal import Decimal

from django.db.models import Count, Sum

CERO = Decimal("0")
MEDIOS = ("efectivo", "tarjeta", "transferencia", "bono", "credito", "cambio")
_PUROS = ("efectivo", "tarjeta", "transferencia", "bono", "credito")
_DE_PAGO = {"efectivo": "efectivo", "tarjeta": "tarjeta", "transferencia": "transferencia",
            "bono": "bono", "devolucion": "cambio", "nota_credito": "cambio"}


def _por_grupo(qs, campo, suma, cuenta) -> dict:
    """{grupo: (total, cantidad)}. Sin [campo], un solo grupo None.

    Ojo: `.values()` sin campos NO agrupa (devuelve una fila por registro), y
    al meterlas en un dict con la misma clave solo quedaba la última venta.
    Por eso sin agrupación se usa `aggregate`.
    """
    if not campo:
        r = qs.aggregate(t=Sum(suma), n=Count(cuenta, distinct=True))
        return {None: (r["t"] or CERO, r["n"] or 0)} if r["n"] else {}
    return {r[campo]: (r["t"] or CERO, r["n"])
            for r in qs.values(campo).annotate(t=Sum(suma), n=Count(cuenta, distinct=True))}


def ventas_por_metodo(ventas_qs, por: str | None = None) -> dict:
    """
    [por]: campo de Venta para agrupar ("sesion_caja_id", "empleado_id"...).
    Sin [por] devuelve un solo grupo con clave None.
    """
    from .models import PagoVenta

    res = defaultdict(lambda: {m: {"total": CERO, "cantidad": 0} for m in MEDIOS})

    def sumar(g, medio, total, cantidad):
        res[g][medio]["total"] += total or CERO
        res[g][medio]["cantidad"] += cantidad or 0

    def campos(extra=()):
        return ([por] if por else []) + list(extra)

    def grupo(row, pref=""):
        return row[pref + por] if por else None

    # 1) Pagadas enteras por un medio.
    for r in (ventas_qs.filter(metodo_pago__in=_PUROS)
              .values(*campos(["metodo_pago"])).annotate(t=Sum("total"), n=Count("id"))):
        sumar(grupo(r), r["metodo_pago"], r["t"], r["n"])

    # 2) Mixtas: según sus pagos.
    mixtas = ventas_qs.filter(metodo_pago="mixto")
    pref = "venta__"
    for r in (PagoVenta.objects.filter(venta__in=mixtas)
              .values(*([pref + por] if por else []), "metodo")
              .annotate(t=Sum("monto"), n=Count("venta_id", distinct=True))):
        sumar(grupo(r, pref), _DE_PAGO.get(r["metodo"], "efectivo"), r["t"], r["n"])
    con_pagos = PagoVenta.objects.filter(venta__in=mixtas).values("venta_id")
    for g, (t, n) in _por_grupo(mixtas.exclude(id__in=con_pagos), por, "total", "id").items():
        sumar(g, "efectivo", t, n)

    # 3) Bono + otro medio: la parte del bono a "bono", el resto a su medio.
    for medio in ("efectivo", "tarjeta", "transferencia"):
        qs = ventas_qs.filter(metodo_pago=f"bono_{medio}")
        totales = _por_grupo(qs, por, "total", "id")
        bonos = _por_grupo(PagoVenta.objects.filter(venta__in=qs, metodo="bono"),
                           pref + por if por else None, "monto", "venta_id")
        for g, (t, n) in totales.items():
            b = bonos.get(g, (CERO, 0))[0]
            sumar(g, medio, t - b, n)
            sumar(g, "bono", b, n if b else 0)

    return res


def lista_por_metodo(ventas_qs) -> list[dict]:
    """[{metodo, total, cantidad}] sin medios en cero, de mayor a menor."""
    g = ventas_por_metodo(ventas_qs).get(None, {})
    filas = [{"metodo": m, "total": v["total"], "cantidad": v["cantidad"]}
             for m, v in g.items() if v["total"]]
    return sorted(filas, key=lambda f: -f["total"])


# ── Bonos: compra de bonos vs. bonos redimidos ────────────────
#
# Vender un bono NO es una venta todavía: es plata que entra y que la clienta
# gasta después. Antes los reportes la sumaban a "vendido", y cuando la
# clienta compraba con el bono se sumaba otra vez (doble).
# Regla (la misma del cierre de caja):
#   • "Vendido" = solo productos, también los pagados con bono
#     (eso es "bonos redimidos", el medio "bono").
#   • "Compra de bonos" (bonos vendidos) va aparte: entra en la plata nueva
#     y en el efectivo de la caja, pero no en lo vendido ni en la ganancia.

def separar_bonos(ventas_qs):
    """(ventas de productos, ventas que fueron compra de un bono)."""
    return (ventas_qs.filter(bono_generado__isnull=True),
            ventas_qs.filter(bono_generado__isnull=False))


def resumen_bonos_vendidos(bonos_qs) -> dict:
    """{total, cantidad, por_metodo: [{metodo, total, cantidad}]} en float."""
    agg = bonos_qs.aggregate(t=Sum("total"), n=Count("id"))
    return {
        "total": float(agg["t"] or 0),
        "cantidad": agg["n"] or 0,
        "por_metodo": [{"metodo": f["metodo"], "total": float(f["total"]), "cantidad": f["cantidad"]}
                       for f in lista_por_metodo(bonos_qs)],
    }
