"""
Panel de contabilidad (día, mes o año) en UNA sola consulta.

La app del celular lo pide al abrir el Dashboard, al cambiar de período, de
fecha o de tienda. Trae todo lo que muestra la pantalla para que cargue rápido
y todo salga de las mismas reglas que los cierres y los demás reportes:

  • lo vendido y comparado con el período anterior equivalente;
  • la ganancia real: vendido − cambios y devoluciones − costo de la mercancía
    − gastos − averías (la misma cuenta del estado de resultados);
  • la plata que entró por medio (ventas + abonos + diferencias cobradas en
    cambios), con los bonos y el crédito aparte porque no son plata nueva;
  • los cierres de caja del período (exactos, sobrantes, faltantes);
  • por hora (día), por día (mes) o por mes (año);
  • productos que más ganancia dejan, quién vendió y los movimientos.
"""
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

from django.db.models import Count, DecimalField, F, Sum, Value
from django.db.models.functions import Coalesce, TruncDate, TruncHour, TruncMonth
from django.utils import timezone

from caja.models import MovimientoCaja, SesionCaja
from clientes.models import AbonoSeparado, Separado
from core.permissions import es_superadmin, get_empresa, scope_qs
from devoluciones.models import Devolucion, IMPACTO_VENTAS, REEMBOLSADO
from productos.models import MovimientoInventario
from ventas.metodos import resumen_bonos_vendidos, separar_bonos, ventas_por_metodo
from ventas.models import DetalleVenta, Venta

from .models import Gasto

CERO = Decimal("0")
_DEC = DecimalField(max_digits=15, decimal_places=2)
MESES = ["", "enero", "febrero", "marzo", "abril", "mayo", "junio", "julio",
         "agosto", "septiembre", "octubre", "noviembre", "diciembre"]
DIAS = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
COSTO = Coalesce(F("costo_unitario"), F("producto__precio_compra"), Value(CERO), output_field=_DEC)


def _f(v):
    return float(v or 0)


def _suma(qs, campo):
    return qs.aggregate(t=Sum(campo))["t"] or CERO


# ── Período ───────────────────────────────────────────────────

def _corta(d: date) -> str:
    return f"{d.day} {MESES[d.month][:3]}"


def rango_periodo(tipo: str, fecha: date, hoy: date, hasta_rango: date | None = None):
    """(desde, hasta, etiqueta, desde_ant, hasta_ant, etiqueta_ant).

    El período anterior se compara "a la misma altura": si el mes va en el
    día 20, se compara con el 1–20 del mes pasado, no con el mes completo.
    Semana: de lunes a domingo (hasta hoy si es la actual), contra los mismos
    días de la semana pasada. Rango: [fecha, hasta_rango] contra el mismo
    número de días justo antes.
    """
    if tipo == "semana":
        desde = fecha - timedelta(days=fecha.weekday())
        hasta = max(min(desde + timedelta(days=6), hoy), desde)
        ini_ant, fin_ant = desde - timedelta(days=7), hasta - timedelta(days=7)
        completa = hasta == desde + timedelta(days=6)
        return (desde, hasta, f"{_corta(desde)} – {_corta(desde + timedelta(days=6))}",
                ini_ant, fin_ant, "la semana pasada" + ("" if completa else " (mismos días)"))
    if tipo == "rango":
        desde, hasta = sorted([fecha, hasta_rango or fecha])
        n = (hasta - desde).days + 1
        fin_ant = desde - timedelta(days=1)
        ini_ant = fin_ant - timedelta(days=n - 1)
        return (desde, hasta, f"{_corta(desde)} – {_corta(hasta)} {hasta.year}",
                ini_ant, fin_ant, f"los {n} días anteriores" if n > 1 else "el día anterior")
    if tipo == "dia":
        ant = fecha - timedelta(days=7)
        return (fecha, fecha, f"{DIAS[fecha.weekday()]} {fecha.day} de {MESES[fecha.month]}",
                ant, ant, f"el {DIAS[ant.weekday()]} anterior")
    if tipo == "mes":
        desde = fecha.replace(day=1)
        sig = (desde + timedelta(days=32)).replace(day=1)
        hasta = min(sig - timedelta(days=1), hoy) if desde <= hoy else sig - timedelta(days=1)
        hasta = max(hasta, desde)
        ini_ant = (desde - timedelta(days=1)).replace(day=1)
        fin_mes_ant = desde - timedelta(days=1)
        fin_ant = min(ini_ant + timedelta(days=(hasta - desde).days), fin_mes_ant)
        completo = hasta == sig - timedelta(days=1)
        return (desde, hasta, f"{MESES[desde.month]} {desde.year}", ini_ant, fin_ant,
                f"{MESES[ini_ant.month]}" + ("" if completo else f" (1 al {fin_ant.day})"))
    # año
    desde = date(fecha.year, 1, 1)
    hasta = min(date(fecha.year, 12, 31), hoy) if desde <= hoy else date(fecha.year, 12, 31)
    hasta = max(hasta, desde)
    ini_ant = date(fecha.year - 1, 1, 1)
    try:
        fin_ant = hasta.replace(year=fecha.year - 1)
    except ValueError:  # 29 de febrero
        fin_ant = hasta.replace(year=fecha.year - 1, day=28)
    return (desde, hasta, str(fecha.year), ini_ant, fin_ant, str(fecha.year - 1))


# ── Consultas base ────────────────────────────────────────────

class _Base:
    def __init__(self, request, tienda_id, desde, hasta):
        r = dict(created_at__date__gte=desde, created_at__date__lte=hasta)
        self.ventas, self.dev, self.gastos, self.mov = scope_qs(
            request,
            Venta.objects.filter(estado="completada", **r),
            Devolucion.objects.filter(estado="procesada", **r),
            Gasto.objects.filter(fecha__gte=desde, fecha__lte=hasta),
            MovimientoInventario.objects.filter(**r),
            tienda_id=tienda_id,
        )
        # "ventas" = solo productos; la compra de bonos va aparte y solo
        # cuenta como plata que entró (ventas.metodos.separar_bonos).
        self.ventas_todas = self.ventas
        self.ventas, self.bonos_vendidos = separar_bonos(self.ventas_todas)
        self.detalles = DetalleVenta.objects.filter(venta__in=self.ventas)
        caja = MovimientoCaja.objects.filter(
            tipo__in=["abono_separado", "abono_credito"], **r)
        sep = Separado.objects.filter(**r)
        abs_ = AbonoSeparado.objects.filter(**r)
        ses = SesionCaja.objects.filter(estado="cerrada", fecha_cierre__date__gte=desde,
                                        fecha_cierre__date__lte=hasta)
        if not es_superadmin(request):
            emp = get_empresa(request)
            caja = caja.filter(sesion__tienda__empresa=emp)
            sep = sep.filter(tienda__empresa=emp)
            abs_ = abs_.filter(separado__tienda__empresa=emp)
            ses = ses.filter(tienda__empresa=emp)
        if tienda_id:
            caja = caja.filter(sesion__tienda_id=tienda_id)
            sep = sep.filter(tienda_id=tienda_id)
            abs_ = abs_.filter(separado__tienda_id=tienda_id)
            ses = ses.filter(tienda_id=tienda_id)
        self.abonos, self.separados, self.abonos_sep, self.sesiones = caja, sep, abs_, ses


def _resultado(b: _Base) -> dict:
    """La misma cuenta del estado de resultados."""
    vendido = _suma(b.ventas, "total")
    cambios = _suma(b.dev, IMPACTO_VENTAS)
    costo = b.detalles.aggregate(t=Sum(F("cantidad") * COSTO, output_field=_DEC))["t"] or CERO
    gastos = _suma(b.gastos, "monto")
    val = lambda qs: qs.aggregate(  # noqa: E731
        v=Sum(F("cantidad") * F("producto__precio_compra"), output_field=_DEC))["v"] or CERO
    averias = max(CERO, val(b.mov.filter(tipo="dano")) - val(b.mov.filter(referencia_tipo="recuperacion_averia")))
    ganancia = vendido - cambios - costo - gastos - averias
    return {"vendido": vendido, "cambios_devoluciones": cambios, "costo": costo,
            "gastos": gastos, "averias": averias, "ganancia": ganancia}


def _pct(actual, antes):
    if not antes:
        return None
    return round((float(actual) - float(antes)) / abs(float(antes)) * 100, 1)


# ── Panel ─────────────────────────────────────────────────────

def construir_panel(request, tipo: str, fecha: date, tienda_id, hoy: date,
                    hasta_rango: date | None = None) -> dict:
    desde, hasta, etiqueta, d_ant, h_ant, etiqueta_ant = rango_periodo(tipo, fecha, hoy, hasta_rango)
    b = _Base(request, tienda_id, desde, hasta)
    res = _resultado(b)
    num_ventas = b.ventas.count()

    # Período anterior: solo lo vendido y la ganancia, para comparar.
    ant = _Base(request, tienda_id, d_ant, h_ant)
    vendido_ant = _suma(ant.ventas, "total")

    # ── Plata que entró, por medio ──
    medios = ventas_por_metodo(b.ventas_todas).get(None, {})
    abonos_m = {r["metodo_pago"]: r["t"] for r in b.abonos.values("metodo_pago").annotate(t=Sum("monto"))}
    cambios_m = {r["metodo_pago_diferencia"]: r["t"] for r in
                 b.dev.filter(tipo="cambio", tipo_diferencia="cobrar")
                 .values("metodo_pago_diferencia").annotate(t=Sum("diferencia"))}
    bonos_m = {m: x["total"] for m, x in ventas_por_metodo(b.bonos_vendidos).get(None, {}).items()}
    plata = []
    for m in ("efectivo", "tarjeta", "transferencia"):
        todo = medios.get(m, {}).get("total", CERO)
        bv = bonos_m.get(m) or CERO          # compra de bonos por este medio
        v = todo - bv                        # ventas de productos
        a = abonos_m.get(m) or CERO
        c = cambios_m.get(m) or CERO
        if todo or a or c:
            plata.append({"medio": m, "ventas": _f(v), "bonos": _f(bv), "abonos": _f(a),
                          "cambios": _f(c), "total": _f(todo + a + c)})
    bonos = medios.get("bono", {}).get("total", CERO)
    credito = medios.get("credito", {}).get("total", CERO)

    # ── Cuadre de efectivo y cierres ──
    reembolso_ef = _suma(b.dev.filter(tipo="devolucion", metodo_devolucion="efectivo"), REEMBOLSADO)
    devolver_ef = _suma(b.dev.filter(tipo="cambio", tipo_diferencia="devolver",
                                     metodo_pago_diferencia="efectivo"), "diferencia")
    gastos_ef = _suma(b.gastos.filter(metodo_pago="efectivo"), "monto")
    ef = next((p for p in plata if p["medio"] == "efectivo"), None) or {"total": 0.0}
    cierres = []
    exactos = sobr_n = falt_n = 0
    sobr_t = falt_t = CERO
    for s in b.sesiones.select_related("empleado").order_by("fecha_cierre"):
        d = s.diferencia or CERO
        if abs(d) < 1:
            exactos += 1
        elif d > 0:
            sobr_n += 1; sobr_t += d
        else:
            falt_n += 1; falt_t += d
        if tipo == "dia" or abs(d) >= 1:
            e = s.empleado
            cierres.append({
                "id": s.id, "fecha": str(timezone.localdate(s.fecha_cierre)),
                "empleado": (f"{e.nombre} {e.apellido[:1]}.".strip() if e and e.apellido else (e.nombre if e else "—")),
                "diferencia": _f(d),
            })

    # ── Evolución: por hora / día / mes ──
    if tipo == "dia":
        from .views import TZ
        evol = [{"clave": r["h"].hour, "total": _f(r["t"]), "cantidad": r["n"]}
                for r in b.ventas.annotate(h=TruncHour("created_at", tzinfo=TZ))
                .values("h").annotate(t=Sum("total"), n=Count("id")).order_by("h")]
    elif tipo == "mes":
        from .views import TZ
        evol = [{"clave": r["d"].day, "total": _f(r["t"]), "cantidad": r["n"]}
                for r in b.ventas.annotate(d=TruncDate("created_at", tzinfo=TZ))
                .values("d").annotate(t=Sum("total"), n=Count("id")).order_by("d")]
    elif tipo in ("semana", "rango"):
        # Todos los días del período, también los que no vendieron.
        from .views import TZ
        por = {r["d"]: r for r in b.ventas.annotate(d=TruncDate("created_at", tzinfo=TZ))
               .values("d").annotate(t=Sum("total"), n=Count("id"))}
        evol = []
        d = desde
        while d <= hasta and len(evol) < 92:
            r = por.get(d)
            evol.append({"clave": d.day, "fecha": str(d), "nombre": DIAS[d.weekday()],
                         "total": _f(r["t"]) if r else 0.0, "cantidad": r["n"] if r else 0})
            d += timedelta(days=1)
    else:
        evol = _meses(b)

    # ── Productos que más dejan ──
    prods = (b.detalles.filter(producto__isnull=False)
             .values("producto__nombre")
             .annotate(cant=Sum("cantidad"), ing=Sum("subtotal"),
                       costo=Sum(F("cantidad") * COSTO, output_field=_DEC))
             .annotate(util=F("ing") - F("costo"))
             .order_by("-util")[:5])
    productos = []
    for p in prods:
        ing, util = _f(p["ing"]), _f(p["ing"]) - _f(p["costo"])
        productos.append({"nombre": p["producto__nombre"], "cantidad": _f(p["cant"]),
                          "vendido": ing, "ganancia": round(util, 2),
                          "margen": round(util / ing * 100, 1) if ing else 0.0,
                          "tiene_costo": _f(p["costo"]) > 0})

    vendedores = [
        {"nombre": f"{r['empleado__nombre'] or ''} {r['empleado__apellido'] or ''}".strip() or "—",
         "total": _f(r["t"]), "ventas": r["n"]}
        for r in b.ventas.values("empleado__nombre", "empleado__apellido")
        .annotate(t=Sum("total"), n=Count("id")).order_by("-t")[:5]
    ]

    # ── Movimientos ──
    abonos_lista = [
        {"cliente": f"{a.separado.cliente.nombre} {a.separado.cliente.apellido or ''}".strip(),
         "monto": _f(a.monto), "metodo": a.metodo_pago}
        for a in b.abonos_sep.select_related("separado__cliente").order_by("-created_at")[:20]
    ]
    gastos_cat = [{"categoria": g["categoria"], "total": _f(g["t"]), "cantidad": g["n"]}
                  for g in b.gastos.values("categoria").annotate(t=Sum("monto"), n=Count("id")).order_by("-t")]
    cambios_qs = b.dev.filter(tipo="cambio")
    devs_qs = b.dev.filter(tipo="devolucion")
    separados = [
        {"cliente": f"{s.cliente.nombre} {s.cliente.apellido or ''}".strip(), "total": _f(s.total)}
        for s in b.separados.select_related("cliente").order_by("-created_at")[:20]
    ]

    # ── Avisos (solo si algo se sale de lo normal) ──
    alertas = []
    plata_devuelta = _suma(devs_qs, REEMBOLSADO)
    if res["vendido"] and plata_devuelta / res["vendido"] > Decimal("0.05"):
        alertas.append({"nivel": "alto", "texto":
                        f"Devoluciones con plata altas: {float(plata_devuelta / res['vendido'] * 100):.0f}% "
                        f"de lo vendido. Lo normal es menos del 5%."})
    if res["ganancia"] < 0:
        alertas.append({"nivel": "alto", "texto": "El período quedó en rojo: salió más de lo que dejó."})
    if falt_n:
        alertas.append({"nivel": "medio", "texto":
                        f"{falt_n} cierre{'s' if falt_n > 1 else ''} con faltante "
                        f"(${abs(float(falt_t)):,.0f}).".replace(",", ".")})
    if tipo == "anio":
        rojos = [m["nombre"] for m in evol if m["ganancia"] < 0]
        if rojos:
            alertas.append({"nivel": "medio", "texto": "Meses en rojo: " + ", ".join(rojos) + "."})

    vendido = res["vendido"]
    return {
        "tipo": tipo,
        "desde": str(desde), "hasta": str(hasta), "etiqueta": etiqueta,
        "vendido": _f(vendido), "num_ventas": num_ventas,
        "ticket": round(_f(vendido) / num_ventas, 2) if num_ventas else 0.0,
        "comparativo": {"etiqueta": etiqueta_ant, "vendido": _f(vendido_ant),
                        "pct": _pct(vendido, vendido_ant)},
        "resultado": {k: _f(v) for k, v in res.items()},
        "por_cada_100": round(float(res["ganancia"]) / float(vendido) * 100) if vendido else 0,
        "plata": plata,
        "plata_nueva": round(sum(p["total"] for p in plata), 2),
        "bonos": _f(bonos), "bonos_redimidos": _f(bonos), "credito": _f(credito),
        "bonos_vendidos": resumen_bonos_vendidos(b.bonos_vendidos),
        "cuadre_efectivo": {
            "entro": ef["total"], "gastos": _f(gastos_ef), "devuelto": _f(reembolso_ef + devolver_ef),
            "esperado": round(ef["total"] - _f(gastos_ef) - _f(reembolso_ef + devolver_ef), 2),
        },
        "cierres": {"total": exactos + sobr_n + falt_n, "exactos": exactos,
                    "sobrantes": sobr_n, "sobrante_total": _f(sobr_t),
                    "faltantes": falt_n, "faltante_total": _f(falt_t), "lista": cierres[:15]},
        "abonos": {"total": _f(_suma(b.abonos, "monto")), "cantidad": b.abonos.count(),
                   "lista": abonos_lista},
        "separados": {"cantidad": b.separados.count(), "total": _f(_suma(b.separados, "total")),
                      "lista": separados},
        "cambios": {"cantidad": cambios_qs.count(), "efecto": -_f(_suma(cambios_qs, IMPACTO_VENTAS)),
                    "cobrado": _f(_suma(cambios_qs.filter(tipo_diferencia="cobrar"), "diferencia"))},
        "devoluciones": {"cantidad": devs_qs.count(), "total": _f(_suma(devs_qs, "total_devuelto")),
                         "plata": _f(plata_devuelta)},
        "gastos": gastos_cat,
        "evolucion": evol,
        "productos": productos,
        "vendedores": vendedores,
        "alertas": alertas,
    }


def _meses(b: _Base) -> list:
    """Mes a mes del año: vendido, cambios/devoluciones, gastos y ganancia."""
    from .views import TZ
    por = defaultdict(lambda: defaultdict(lambda: CERO))
    n = defaultdict(int)
    for r in b.ventas.annotate(m=TruncMonth("created_at", tzinfo=TZ)).values("m").annotate(t=Sum("total"), c=Count("id")):
        por[r["m"].month]["vendido"] += r["t"] or CERO
        n[r["m"].month] += r["c"]
    for r in b.dev.annotate(m=TruncMonth("created_at", tzinfo=TZ)).values("m").annotate(t=Sum(IMPACTO_VENTAS)):
        por[r["m"].month]["cambios"] += r["t"] or CERO
    for r in (b.detalles.annotate(m=TruncMonth("venta__created_at", tzinfo=TZ)).values("m")
              .annotate(t=Sum(F("cantidad") * COSTO, output_field=_DEC))):
        por[r["m"].month]["costo"] += r["t"] or CERO
    for r in b.gastos.values("fecha__month").annotate(t=Sum("monto")):
        por[r["fecha__month"]]["gastos"] += r["t"] or CERO
    for r in (b.mov.filter(tipo="dano").annotate(m=TruncMonth("created_at", tzinfo=TZ)).values("m")
              .annotate(t=Sum(F("cantidad") * F("producto__precio_compra"), output_field=_DEC))):
        por[r["m"].month]["averias"] += r["t"] or CERO
    for r in (b.mov.filter(referencia_tipo="recuperacion_averia").annotate(m=TruncMonth("created_at", tzinfo=TZ))
              .values("m").annotate(t=Sum(F("cantidad") * F("producto__precio_compra"), output_field=_DEC))):
        por[r["m"].month]["averias"] -= r["t"] or CERO
    meses = []
    for m in range(1, 13):
        x = por[m]
        gan = x["vendido"] - x["cambios"] - x["costo"] - x["gastos"] - x["averias"]
        meses.append({"clave": m, "nombre": MESES[m].capitalize(), "vendido": _f(x["vendido"]),
                      "cambios": _f(x["cambios"]), "gastos": _f(x["gastos"]),
                      "ganancia": _f(gan), "cantidad": n[m]})
    return meses
