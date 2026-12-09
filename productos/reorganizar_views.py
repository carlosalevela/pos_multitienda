"""Reorganizar inventario desde la app (solo admin y superadmin).

Regla del almacén: un producto = mismo tipo + mismo diseño + mismo precio.
Venían de Eleventa con un código por precio; aquí se corrige producto por
producto, con las unidades de TODAS las tiendas de la empresa a la vista:

  GET  reorganizar/                 → productos agrupados por código + números.
  POST reorganizar/separar/         → un producto pasa a ser varios diseños.
  POST reorganizar/codigo-propio/   → código propio a uno o varios productos.
  POST reorganizar/unir/            → junta duplicados en uno solo.
  POST reorganizar/baja/            → da de baja productos sin unidades.

Lo que cambia de código vuelve en «etiquetas»: hay que ponerles etiqueta
nueva (sin ella, al escanear la vieja sale otro producto).
Las unidades contadas quedan con un movimiento «ajuste» de referencia
«reorganizar» (deja el stock en la cantidad, como el kardex y el cuadre).
"""
from collections import Counter, defaultdict
from decimal import Decimal, InvalidOperation

from django.db import transaction
from rest_framework.response import Response
from rest_framework.views import APIView

from core.permissions import EsAdmin, es_superadmin, get_empresa
from tiendas.models import Tienda

from .models import Inventario, MovimientoInventario, Producto, generar_codigo_barras_interno
from .plantilla_reorg import _comparable

CERO = Decimal(0)


def _stock(ids):
    """{producto_id: {tienda_id: unidades}} de esos productos."""
    out = defaultdict(dict)
    for i in Inventario.objects.filter(producto_id__in=ids).values("producto_id", "tienda_id", "stock_actual"):
        out[i["producto_id"]][i["tienda_id"]] = Decimal(i["stock_actual"] or 0)
    return out


def _total(st):
    return sum(st.values(), CERO)


def _dejar_en(producto, tienda_id, cantidad, empleado, obs):
    inv, _ = Inventario.objects.get_or_create(
        producto=producto, tienda_id=tienda_id,
        defaults={"stock_actual": 0, "stock_minimo": 0, "stock_maximo": 0})
    inv = Inventario.objects.select_for_update().get(pk=inv.pk)
    if inv.stock_actual == cantidad:
        return
    inv.stock_actual = cantidad
    inv.save(update_fields=["stock_actual"])
    MovimientoInventario.objects.create(
        producto=producto, tienda_id=tienda_id, empleado=empleado, tipo="ajuste", cantidad=cantidad,
        referencia_tipo="reorganizar", observacion=obs[:500])


def _etiqueta(p, stock):
    return {"id": p.id, "nombre": p.nombre, "codigo": p.codigo_barras or "",
            "precio": float(p.precio_venta or 0), "cantidad": float(_total(stock)),
            "por_tienda": {str(t): float(n) for t, n in stock.items() if n > 0}}


def _numero(v, entero=False):
    if v in (None, ""):
        return None
    try:
        d = Decimal(str(v).replace(".", "").replace(",", "") if isinstance(v, str) else str(v))
    except InvalidOperation:
        raise ValueError
    if d < 0 or (entero and d != d.to_integral_value()):
        raise ValueError
    return d


def _productos_empresa(request):
    qs = Producto.objects.filter(activo=True)
    if not es_superadmin(request):
        qs = qs.filter(empresa=get_empresa(request))
    return qs


def _duenos(prods, stock):
    """código → producto que se queda con él: el de más unidades en total."""
    d = {}
    for p in sorted(prods, key=lambda p: (-_total(stock.get(p.id, {})), p.id)):
        if (p.codigo_barras or "").strip():
            d.setdefault(p.codigo_barras, p.id)
    return d


class ReorganizarView(APIView):
    """GET → grupos por código, con las unidades de cada tienda."""
    permission_classes = [EsAdmin]

    def get(self, request):
        prods = list(_productos_empresa(request).select_related("categoria").order_by("id"))
        empresas = {p.empresa_id for p in prods}
        tiendas = list(Tienda.objects.filter(empresa_id__in=empresas).order_by("es_bodega", "id")
                       .values("id", "nombre", "es_bodega", "empresa_id"))
        stock = _stock([p.id for p in prods])
        rep = Counter((p.empresa_id, p.codigo_barras) for p in prods if (p.codigo_barras or "").strip())
        dup = Counter((p.empresa_id, p.codigo_barras or "", _comparable(p.nombre), p.precio_venta) for p in prods)
        dueno = _duenos(prods, stock)
        grupos = {}
        for p in prods:
            cod = (p.codigo_barras or "").strip()
            clave = f"{p.empresa_id}|{cod}" if cod else f"sin|{p.id}"
            g = grupos.setdefault(clave, {"codigo": cod, "productos": []})
            st = stock.get(p.id, {})
            g["productos"].append({
                "id": p.id, "nombre": p.nombre, "precio": float(p.precio_venta or 0), "empresa": p.empresa_id,
                "categoria": p.categoria.nombre if p.categoria_id else "",
                "stock": {str(t): float(n) for t, n in st.items() if n != 0},
                "total": float(_total(st)),
                "duplicado": dup[(p.empresa_id, p.codigo_barras or "", _comparable(p.nombre), p.precio_venta)] > 1,
                "se_queda_codigo": bool(cod) and dueno.get(cod) == p.id and rep[(p.empresa_id, cod)] > 1,
            })
        lista = list(grupos.values())
        for g in lista:
            g["repetido"] = len(g["productos"]) > 1 and bool(g["codigo"])
        repetidos = [g for g in lista if g["repetido"]]
        return Response({
            "tiendas": tiendas,
            "numeros": {
                "codigos_repetidos": len(repetidos),
                "productos_en_repetidos": sum(len(g["productos"]) for g in repetidos),
                "duplicados": sum(1 for g in lista for p in g["productos"] if p["duplicado"]),
                "sin_codigo": sum(1 for g in lista if not g["codigo"]),
                "sin_existencias": sum(1 for g in lista for p in g["productos"] if p["total"] <= 0),
                "codigo_propio": sum(1 for g in lista if g["codigo"] and not g["repetido"]),
            },
            "grupos": lista,
        })


class SepararDisenoView(APIView):
    """POST {producto, disenos: [{diseno, color, precio?, cantidades: {tienda_id: n}}]}

    El primer diseño se queda con el producto (y su historial); si el producto
    era el que se queda con el código, lo conserva; si no, recibe uno propio.
    Los demás diseños salen como productos nuevos con código propio. En cada
    tienda quedan las unidades que se escribieron (lo no escrito queda en 0)."""
    permission_classes = [EsAdmin]

    @transaction.atomic
    def post(self, request):
        try:
            p = _productos_empresa(request).select_for_update().get(id=int(request.data.get("producto")))
        except (TypeError, ValueError, Producto.DoesNotExist):
            return Response({"error": "Ese producto no existe o ya no está activo."}, status=404)
        disenos = request.data.get("disenos")
        if not isinstance(disenos, list) or not disenos:
            return Response({"error": "Escribe al menos un diseño."}, status=400)
        tiendas = set(Tienda.objects.filter(empresa_id=p.empresa_id).values_list("id", flat=True))
        plan, nombres = [], Counter()
        for k, d in enumerate(disenos, 1):
            d = d if isinstance(d, dict) else {}
            extra = " ".join(" ".join(str(d.get(c) or "").split()) for c in ("diseno", "color")).strip()
            nombre = " ".join(f"{p.nombre} {extra}".split()).upper()[:150]
            try:
                precio = _numero(d.get("precio")) or Decimal(p.precio_venta or 0)
                cant = {}
                for t, n in (d.get("cantidades") or {}).items():
                    q = _numero(n, entero=True)
                    if int(t) not in tiendas:
                        return Response({"error": "Una de las tiendas no es de esta empresa."}, status=400)
                    if q:
                        cant[int(t)] = q
            except (ValueError, TypeError):
                return Response({"error": f"Diseño {k}: revisa las cantidades y el precio (números enteros)."}, status=400)
            if precio <= 0:
                return Response({"error": f"Diseño {k}: el precio debe ser mayor que 0."}, status=400)
            if len(disenos) > 1 and not extra:
                return Response({"error": f"Diseño {k}: escribe el diseño o el color para diferenciarlo."}, status=400)
            nombres[(nombre, precio)] += 1
            plan.append({"nombre": nombre, "precio": precio, "cant": cant})
        for (n, _), c in nombres.items():
            if c > 1:
                return Response({"error": f"Hay {c} diseños que quedan iguales ({n}). Escribe en qué se diferencian."},
                                status=400)

        hermanos = list(Producto.objects.filter(empresa_id=p.empresa_id, activo=True, codigo_barras=p.codigo_barras)
                        ) if (p.codigo_barras or "").strip() else [p]
        st_h = _stock([h.id for h in hermanos])
        dueno = _duenos(hermanos, st_h).get(p.codigo_barras)
        conserva = bool((p.codigo_barras or "").strip()) and (len(hermanos) == 1 or dueno == p.id)

        etiquetas, creados = [], []
        antes = _stock([p.id]).get(p.id, {})
        for k, d in enumerate(plan):
            if k == 0:
                prod = p
                campos = []
                if d["nombre"] != p.nombre:
                    p.nombre = d["nombre"]
                    campos.append("nombre")
                if d["precio"] != p.precio_venta:
                    p.precio_venta = d["precio"]
                    campos.append("precio_venta")
                    if p.precio_mayoreo and p.precio_mayoreo > p.precio_venta:
                        p.precio_mayoreo = None
                        campos.append("precio_mayoreo")
                if not conserva:
                    p.codigo_barras = generar_codigo_barras_interno()
                    campos.append("codigo_barras")
                if campos:
                    p.save(update_fields=campos)
                for t in set(antes) | set(d["cant"]):
                    _dejar_en(p, t, d["cant"].get(t, CERO), request.user, "Reorganizar: separado por diseño (contado)")
            else:
                prod = Producto.objects.create(
                    empresa_id=p.empresa_id, categoria=p.categoria, nombre=d["nombre"], descripcion=p.descripcion,
                    precio_compra=p.precio_compra, precio_venta=d["precio"],
                    precio_mayoreo=p.precio_mayoreo if p.precio_mayoreo and p.precio_mayoreo <= d["precio"] else None,
                    cantidad_minima_mayoreo=p.cantidad_minima_mayoreo, unidad_medida=p.unidad_medida,
                    aplica_impuesto=p.aplica_impuesto, porcentaje_impuesto=p.porcentaje_impuesto,
                    codigo_barras=generar_codigo_barras_interno(), activo=True)
                creados.append(prod.id)
                for t, q in d["cant"].items():
                    _dejar_en(prod, t, q, request.user, f"Reorganizar: nuevo, separado de #{p.id}")
            if (k > 0 or not conserva) and d["cant"]:
                etiquetas.append(_etiqueta(prod, d["cant"]))
        return Response({"ok": True, "producto": p.id, "creados": creados, "etiquetas": etiquetas,
                         "conservo_codigo": conserva})


class CodigoPropioView(APIView):
    """POST {productos: [ids]} → cada uno recibe un código propio nuevo."""
    permission_classes = [EsAdmin]

    @transaction.atomic
    def post(self, request):
        ids = request.data.get("productos")
        if not isinstance(ids, list) or not ids:
            return Response({"error": "Elige los productos."}, status=400)
        prods = list(_productos_empresa(request).select_for_update().filter(id__in=ids).order_by("id"))
        if len(prods) != len(set(ids)):
            return Response({"error": "Alguno de esos productos ya no está activo. Vuelve a cargar."}, status=404)
        st = _stock([p.id for p in prods])
        etiquetas = []
        for p in prods:
            p.codigo_barras = generar_codigo_barras_interno()
            p.save(update_fields=["codigo_barras"])
            if _total(st.get(p.id, {})) > 0:
                etiquetas.append(_etiqueta(p, st.get(p.id, {})))
        return Response({"ok": True, "etiquetas": etiquetas})


class UnirDuplicadosView(APIView):
    """POST {conservar: id, unir: [ids]} → las unidades de los otros pasan al
    que se conserva (tienda por tienda) y los otros se dan de baja (sus
    ventas viejas quedan en los reportes). Solo productos con el mismo precio."""
    permission_classes = [EsAdmin]

    @transaction.atomic
    def post(self, request):
        try:
            keep = _productos_empresa(request).select_for_update().get(id=int(request.data.get("conservar")))
        except (TypeError, ValueError, Producto.DoesNotExist):
            return Response({"error": "Ese producto no existe o ya no está activo."}, status=404)
        ids = [int(i) for i in (request.data.get("unir") or []) if str(i).isdigit() and int(i) != keep.id]
        otros = list(_productos_empresa(request).select_for_update().filter(id__in=ids, empresa_id=keep.empresa_id))
        if not otros or len(otros) != len(set(ids)):
            return Response({"error": "Elige con cuál unirlo (y que siga activo)."}, status=400)
        if any(o.precio_venta != keep.precio_venta for o in otros):
            return Response({"error": "Solo se unen productos con el mismo precio: si el precio es otro, es otro producto."},
                            status=400)
        if any(_comparable(o.nombre) != _comparable(keep.nombre) for o in otros):
            return Response({"error": "Solo se unen productos iguales (mismo nombre y precio). Si son distintos, "
                                      "sepáralos por diseño o dales código propio."}, status=400)
        st = _stock([keep.id] + [o.id for o in otros])
        nuevo = dict(st.get(keep.id, {}))
        for o in otros:
            for t, n in st.get(o.id, {}).items():
                if n:
                    nuevo[t] = nuevo.get(t, CERO) + n
                    _dejar_en(o, t, CERO, request.user, f"Reorganizar: unido a #{keep.id}")
            o.activo = False
            o.save(update_fields=["activo"])
        for t, n in nuevo.items():
            _dejar_en(keep, t, n, request.user,
                      "Reorganizar: se le sumó " + ", ".join(f"#{o.id}" for o in otros))
        return Response({"ok": True, "conservado": keep.id, "stock": {str(t): float(n) for t, n in nuevo.items()}})


class BajaSinExistenciasView(APIView):
    """POST {productos: [ids]} → da de baja (inactivos) los que no tienen
    unidades en ninguna tienda. Sus ventas viejas quedan en los reportes."""
    permission_classes = [EsAdmin]

    @transaction.atomic
    def post(self, request):
        ids = request.data.get("productos")
        if not isinstance(ids, list) or not ids:
            return Response({"error": "Elige los productos."}, status=400)
        prods = list(_productos_empresa(request).filter(id__in=ids))
        if len(prods) != len(set(ids)):
            return Response({"error": "Alguno de esos productos ya no está activo. Vuelve a cargar."}, status=404)
        st = _stock([p.id for p in prods])
        con = [p.nombre for p in prods if _total(st.get(p.id, {})) > 0]
        if con:
            return Response({"error": f"{con[0]} todavía tiene unidades: no se puede dar de baja."}, status=400)
        Producto.objects.filter(id__in=[p.id for p in prods]).update(activo=False)
        return Response({"ok": True, "baja": len(prods)})
