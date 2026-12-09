"""Cuadre de inventario contra ventas.

Para una tienda y un período (desde una fecha hasta hoy):

1. Stock que debería haber: se repasa el kardex completo de cada producto
   (todos sus movimientos, en orden) y se compara lo que debería haber con
   el stock que dice el sistema. Si no coinciden, algo cambió el stock sin
   dejar movimiento.
2. Ventas contra salidas: por cada factura del período, lo facturado contra
   lo que salió del inventario por esa factura (menos lo que volvió al
   anularla).
3. Movimientos para revisar: salidas manuales sin motivo, ajustes a mano,
   cambios de stock al editar y averías repetidas.

Cómo afecta el stock cada movimiento (igual que el kardex de la app):
  entrada                      +cantidad
  salida                       −cantidad
  transferencia                +cantidad (la salida viene en negativo)
  dano  manual                 −cantidad (pasa del stock a averías)
  dano  otros                  no toca el stock (va directo a averías o sale de ellas)
  entrada edicion              +cantidad (stock subido al editar el producto)
  ajuste manual / edicion      el stock queda en `cantidad` (bajado al editar)
  ajuste cancelacion_*         −cantidad si salió del stock, nada si salió de averías
"""
from collections import defaultdict
from datetime import datetime, time, timedelta
from decimal import Decimal

from django.utils import timezone

from ventas.models import DetalleVenta, Venta

from .models import Inventario, MovimientoInventario

CERO = Decimal("0")
VENTA_REFS = ("venta", "cambio_pos")
# Ajustes que dejan el stock en un valor (no suman ni restan).
AJUSTE_ABSOLUTO = ("manual", "edicion")


def _efecto(m, antes):
    """(nuevo stock, columna) de un movimiento. Columna: habia no aplica;
    'entro' | 'vendido' | 'otras' | 'ajustes' | None (no toca el stock)."""
    tipo, ref, c = m["tipo"], m["referencia_tipo"] or "", m["cantidad"]
    obs = m["observacion"] or ""
    if tipo == "entrada":
        if ref == "anulacion":
            return antes + c, "vendido"
        if ref == "recuperacion_averia":
            return antes + c, "ajustes"
        return antes + c, "entro"
    if tipo == "salida":
        return antes - c, "vendido" if ref in VENTA_REFS else "otras"
    if tipo == "transferencia":
        return antes + c, "entro" if c > 0 else "otras"
    if tipo == "dano":
        if ref == "manual":
            return antes - c, "ajustes"
        return antes, None
    if tipo == "ajuste":
        if ref == "cancelacion_devolucion":
            return (max(CERO, antes - c), "ajustes") if "stock revertido" in obs else (antes, None)
        if ref == "cancelacion_cambio":
            return (max(CERO, antes - c), "ajustes") if "de inventario" in obs else (antes, None)
        return c, "ajustes"
    return antes, None


def _ancla(m):
    """Un movimiento desde el que el kardex se puede creer: una entrada, algo
    que llega de otra tienda, o un ajuste que deja el stock en un valor."""
    if m["tipo"] == "entrada":
        return True
    if m["tipo"] == "transferencia":
        return m["cantidad"] > 0
    return m["tipo"] == "ajuste" and (m["referencia_tipo"] or "") not in (
        "cancelacion_devolucion", "cancelacion_cambio")


def inicio_periodo(desde_txt):
    """Fecha de inicio (aware). Sin fecha: el lunes de esta semana."""
    hoy = timezone.localdate()
    try:
        d = datetime.strptime(desde_txt, "%Y-%m-%d").date() if desde_txt else None
    except ValueError:
        raise ValueError("La fecha 'desde' tiene que ser AAAA-MM-DD.")
    if d is None:
        d = hoy - timedelta(days=hoy.weekday())
    if d > hoy:
        raise ValueError("La fecha 'desde' no puede ser después de hoy.")
    return timezone.make_aware(datetime.combine(d, time.min))


def calcular(tienda, desde):
    """Todo el cuadre de una tienda desde `desde` (aware) hasta ahora."""
    inventarios = {
        i.producto_id: i for i in Inventario.objects
        .filter(tienda=tienda, producto__activo=True)
        .select_related("producto")
    }

    movs = (MovimientoInventario.objects
            .filter(tienda=tienda, producto_id__in=inventarios.keys())
            .order_by("producto_id", "created_at", "id")
            .values("id", "producto_id", "tipo", "referencia_tipo", "referencia_id",
                    "cantidad", "observacion", "created_at",
                    "empleado__nombre", "empleado__apellido"))

    por_producto = defaultdict(list)
    for m in movs:
        por_producto[m["producto_id"]].append(m)

    productos = []
    revisar = []
    for pid, inv in inventarios.items():
        p = inv.producto
        lista = por_producto.get(pid, [])
        stock = CERO
        confiable = False
        habia = None
        col = {"entro": CERO, "vendido": CERO, "otras": CERO, "ajustes": CERO}
        averias_periodo = 0
        for i, m in enumerate(lista):
            if i == 0:
                confiable = _ancla(m)
            elif not confiable and m["tipo"] == "ajuste" and \
                    (m["referencia_tipo"] or "") in AJUSTE_ABSOLUTO:
                confiable = True
            en_periodo = m["created_at"] >= desde
            if en_periodo and habia is None:
                habia = stock
            antes = stock
            stock, columna = _efecto(m, stock)
            if not en_periodo or columna is None:
                continue
            col[columna] += stock - antes
            # Movimientos para revisar
            ref = m["referencia_tipo"] or ""
            quien = " ".join(x for x in (m["empleado__nombre"], m["empleado__apellido"]) if x) or "Sistema"
            obs = (m["observacion"] or "").strip()
            if m["tipo"] == "salida" and ref == "manual" and not obs:
                revisar.append(_rev(m, p, "Salida manual sin motivo",
                                    f"{_u(m['cantidad'])} und", quien))
            elif m["tipo"] == "dano" and ref == "manual":
                averias_periodo += 1
                if not obs:
                    revisar.append(_rev(m, p, "Avería sin motivo", f"{_u(m['cantidad'])} und", quien))
            elif m["tipo"] == "ajuste" and ref == "manual":
                revisar.append(_rev(m, p, "Ajuste manual",
                                    f"quedó en {_u(stock)} (antes {_u(antes)})", quien, obs))
            elif m["tipo"] == "ajuste" and ref == "edicion":
                revisar.append(_rev(m, p, "Cambiado al editar",
                                    f"quedó en {_u(stock)} (antes {_u(antes)})", quien))
            elif m["tipo"] == "entrada" and ref == "edicion":
                revisar.append(_rev(m, p, "Agregado al editar",
                                    f"+{_u(m['cantidad'])} und, quedó en {_u(stock)}", quien))
        if habia is None:
            habia = stock  # sin movimientos en el período
        if averias_periodo >= 2:
            revisar.append({
                "fecha": None, "producto_id": pid, "producto": p.nombre,
                "tipo": "Averías repetidas", "detalle": f"{averias_periodo} en el período",
                "empleado": "", "observacion": "",
            })

        hay = inv.stock_actual
        sin_inicial = (not lista and hay != 0) or (lista and not confiable)
        deberia = None if sin_inicial else stock
        diferencia = None if sin_inicial else hay - stock
        costo = p.precio_compra or CERO
        productos.append({
            "producto_id": pid,
            "nombre": p.nombre,
            "codigo": p.codigo_barras or "",
            "costo": float(costo),
            "habia": None if sin_inicial else float(habia),
            "entro": float(col["entro"]),
            "vendido": float(-col["vendido"]),
            "otras_salidas": float(-col["otras"]),
            "ajustes": float(col["ajustes"]),
            "deberia": None if deberia is None else float(deberia),
            "hay": float(hay),
            "diferencia": None if diferencia is None else float(diferencia),
            "valor": None if diferencia is None else float(diferencia * costo),
            "sin_stock_inicial": bool(sin_inicial),
        })

    ventas = _ventas_contra_salidas(tienda, desde, inventarios)
    sin_descontar = defaultdict(lambda: CERO)
    for v in ventas:
        sin_descontar[v["producto_id"]] += Decimal(str(v["diferencia"]))
    for p in productos:
        p["ventas_sin_descontar"] = float(sin_descontar.get(p["producto_id"], CERO))

    # Primero los que faltan (más plata primero), luego sobrantes, sin
    # stock inicial y al final los que cuadran.
    def orden(p):
        if p["diferencia"] is None:
            return (2, 0, p["nombre"])
        if p["diferencia"] < 0:
            return (0, p["valor"], p["nombre"])
        if p["diferencia"] > 0:
            return (1, -p["diferencia"], p["nombre"])
        return (3, 0, p["nombre"])
    productos.sort(key=orden)
    revisar.sort(key=lambda r: r["fecha"] or "", reverse=True)

    faltan = [p for p in productos if (p["diferencia"] or 0) < 0]
    return {
        "tienda_id": tienda.id,
        "tienda": tienda.nombre,
        "desde": timezone.localtime(desde).date().isoformat(),
        "hasta": timezone.localdate().isoformat(),
        "resumen": {
            "productos": len(productos),
            "cuadran": sum(1 for p in productos if p["diferencia"] == 0),
            "faltan": len(faltan),
            "sobran": sum(1 for p in productos if (p["diferencia"] or 0) > 0),
            "sin_stock_inicial": sum(1 for p in productos if p["sin_stock_inicial"]),
            "unidades_faltantes": float(-sum(Decimal(str(p["diferencia"])) for p in faltan)),
            "faltante_costo": float(-sum(Decimal(str(p["valor"])) for p in faltan)),
            "ventas_sin_cuadrar": len(ventas),
            "unidades_sin_descontar": float(sum(Decimal(str(v["diferencia"])) for v in ventas)),
            "movimientos_revisar": len(revisar),
        },
        "productos": productos,
        "ventas": ventas,
        "revisar": revisar,
    }


def _ventas_contra_salidas(tienda, desde, inventarios):
    """Facturas del período cuyo facturado no coincide con lo que salió."""
    ventas = {v.id: v for v in Venta.objects.filter(tienda=tienda, created_at__gte=desde)}
    if not ventas:
        return []
    facturado = defaultdict(lambda: CERO)
    for d in DetalleVenta.objects.filter(venta_id__in=ventas.keys()).values(
            "venta_id", "producto_id", "cantidad"):
        if ventas[d["venta_id"]].estado != "anulada":
            facturado[(d["venta_id"], d["producto_id"])] += d["cantidad"]
    salio = defaultdict(lambda: CERO)
    for m in MovimientoInventario.objects.filter(
            tienda=tienda, referencia_id__in=ventas.keys(),
            referencia_tipo__in=VENTA_REFS + ("anulacion",),
            tipo__in=("salida", "entrada")).values(
            "referencia_id", "producto_id", "tipo", "referencia_tipo", "cantidad"):
        if m["tipo"] == "salida" and m["referencia_tipo"] in VENTA_REFS:
            salio[(m["referencia_id"], m["producto_id"])] += m["cantidad"]
        elif m["tipo"] == "entrada" and m["referencia_tipo"] == "anulacion":
            salio[(m["referencia_id"], m["producto_id"])] -= m["cantidad"]
    nombres = {pid: inv.producto.nombre for pid, inv in inventarios.items()}
    malas = []
    for clave in set(facturado) | set(salio):
        f, s = facturado.get(clave, CERO), salio.get(clave, CERO)
        if f == s:
            continue
        v = ventas[clave[0]]
        malas.append({
            "venta_id": v.id,
            "factura": v.numero_factura,
            "fecha": timezone.localtime(v.created_at).isoformat(),
            "anulada": v.estado == "anulada",
            "producto_id": clave[1],
            "producto": nombres.get(clave[1], f"Producto #{clave[1]}"),
            "facturado": float(f),
            "salio": float(s),
            # > 0: se vendió y no salió del inventario (en la estantería hay menos).
            "diferencia": float(f - s),
        })
    malas.sort(key=lambda x: (x["producto"], x["factura"]))
    return malas


def _rev(m, p, tipo, detalle, quien, obs=""):
    return {
        "fecha": timezone.localtime(m["created_at"]).isoformat(),
        "producto_id": p.id,
        "producto": p.nombre,
        "tipo": tipo,
        "detalle": detalle,
        "empleado": quien,
        "observacion": obs,
    }


def _u(n):
    n = Decimal(str(n))
    return f"{n:.0f}" if n == n.to_integral_value() else f"{n.normalize()}"
