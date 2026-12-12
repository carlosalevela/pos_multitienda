"""El barrido de una factura: por cada línea dice si ese producto ya lo
tienes (por la libreta del proveedor o porque la orden ya lo trae), a cuál
se parece y en qué categoría podría ir.

Nunca une solo por nombre: un nombre parecido es una sugerencia que la
persona confirma («Es el mismo: unir» / «Es otro: nuevo»). Solo la libreta
(el mismo código de ese mismo proveedor) reconoce el producto sin preguntar.
"""
import difflib
import re
import unicodedata
from collections import Counter, defaultdict

from productos.models import Inventario, Producto
from tiendas.models import Tienda, bodega_de, NOMBRE_BODEGA
from .models import CodigoProveedor, normalizar_codigo

# Palabras que no dicen qué producto es.
_VACIAS = {
    "de", "del", "la", "las", "el", "los", "con", "sin", "para", "por", "en", "y", "x",
    "un", "una", "und", "unidad", "unidades", "ref", "cod", "pq", "pqt", "paq", "caja",
    "surtido", "surtida", "surtidos", "surtidas", "varios", "varias", "vario", "colores",
    "color", "multicolor", "talla", "unica", "grande", "mediano", "mediana", "pequeno",
    "pequena", "nuevo", "nueva", "mm", "cm", "ml", "gr", "kg",
}


def normal(texto):
    t = unicodedata.normalize("NFKD", str(texto or "")).encode("ascii", "ignore").decode().lower()
    return " ".join(re.findall(r"[a-z0-9]+", t))


def palabras(texto):
    """Las palabras que dicen qué es: sin vacías, sin números sueltos, en singular."""
    out = []
    for w in normal(texto).split():
        if w in _VACIAS or w.isdigit() or len(w) < 3:
            continue
        if len(w) > 4 and w.endswith("es") and w[-3] not in "aeiou":
            w = w[:-2]                       # collares → collar
        elif len(w) > 3 and w.endswith("s"):
            w = w[:-1]                       # diademas → diadema
        out.append(w)
    return out


def parecido(a, b):
    a, b = normal(a), normal(b)
    if not a or not b:
        return 0.0
    pa, pb = set(palabras(a)), set(palabras(b))
    comun = len(pa & pb) / max(len(pa | pb), 1) if pa and pb else 0.0
    return max(difflib.SequenceMatcher(None, a, b).ratio(), comun)


class Indice:
    """Los productos activos de la empresa, leídos una vez por barrido."""

    def __init__(self, empresa_id):
        qs = Producto.objects.filter(activo=True).select_related("categoria")
        qs = qs.filter(empresa_id=empresa_id) if empresa_id else qs.filter(empresa__isnull=True)
        self.productos = {p.id: p for p in qs}
        self.por_palabra = defaultdict(set)
        self.primera = defaultdict(list)          # «diadema» → productos que empiezan así
        for p in self.productos.values():
            ps = palabras(p.nombre)
            for w in set(ps):
                self.por_palabra[w].add(p.id)
            if ps:
                self.primera[ps[0]].append(p.id)
        self.existencias = defaultdict(dict)
        for pid, tid, st in (Inventario.objects.filter(producto_id__in=list(self.productos))
                             .values_list("producto_id", "tienda_id", "stock_actual")):
            self.existencias[pid][tid] = float(st or 0)

    def fila(self, p, score=None):
        d = {
            "id": p.id, "nombre": p.nombre, "codigo_barras": p.codigo_barras or "",
            "categoria_id": p.categoria_id, "categoria": p.categoria.nombre if p.categoria else None,
            "precio_venta": float(p.precio_venta or 0),
            "precio_mayoreo": float(p.precio_mayoreo) if p.precio_mayoreo else None,
            "precio_compra": float(p.precio_compra or 0),
            # {tienda_id: unidades} en cada tienda y en la bodega.
            "existencias": {str(t): v for t, v in self.existencias.get(p.id, {}).items()},
        }
        if score is not None:
            d["parecido"] = round(score, 2)
        return d

    def parecidos(self, nombre, excluir=(), cuantos=3, minimo=0.6):
        ids = set()
        for w in palabras(nombre):
            ids |= self.por_palabra.get(w, set())
        ids -= set(excluir)
        puntos = sorted(((parecido(nombre, self.productos[i].nombre), i) for i in ids), reverse=True)
        return [(self.productos[i], s) for s, i in puntos[:cuantos] if s >= minimo]

    def categoria_sugerida(self, nombre, parecidos=()):
        """La categoría que más tienen los productos de ese tipo (la primera
        palabra: «diadema», «collar»…). Si no hay, la de los parecidos."""
        ps = palabras(nombre)
        if ps:
            tipo = ps[0]
            cats = Counter(self.productos[i].categoria_id for i in self.primera.get(tipo, [])
                           if self.productos[i].categoria_id)
            if cats:
                cat_id, n = cats.most_common(1)[0]
                cat = next(self.productos[i].categoria for i in self.primera[tipo]
                           if self.productos[i].categoria_id == cat_id)
                return {"id": cat.id, "nombre": cat.nombre,
                        "razon": (f"Como {n} productos que dicen «{tipo}»" if n > 1
                                  else f"Como «{next(self.productos[i].nombre for i in self.primera[tipo] if self.productos[i].categoria_id == cat_id)}»")}
        for p, _ in parecidos:
            if p.categoria_id:
                return {"id": p.categoria_id, "nombre": p.categoria.nombre,
                        "razon": f"Como «{p.nombre}», que se parece"}
        return None


def libreta_de(proveedor_id, codigos):
    """{codigo: producto_id} de la libreta de ese proveedor."""
    codigos = [c for c in {normalizar_codigo(c) for c in codigos} if c]
    if not proveedor_id or not codigos:
        return {}
    return dict(CodigoProveedor.objects.filter(proveedor_id=proveedor_id, codigo__in=codigos)
                .values_list("codigo", "producto_id"))


def mayoreo_de(empresa):
    """¿Se pone precio por mayor? Si la empresa lo maneja o alguna de sus
    tiendas lo tiene activado. «desde»: las unidades para que aplique."""
    if empresa is None:
        return {"activo": False, "desde": None}
    from configuracion.models import ConfigTienda
    tiendas = ConfigTienda.objects.filter(tienda__empresa=empresa, habilitar_mayoreo=True)
    activo = bool(empresa.maneja_mayoreo) or tiendas.exists()
    desde = empresa.cantidad_mayoreo or None
    if desde is None:
        desde = tiendas.exclude(umbral_mayoreo__isnull=True).values_list("umbral_mayoreo", flat=True).first()
    return {"activo": activo, "desde": desde}


def destinos_de(empresa_id):
    """Las tiendas activas y la bodega central (aunque todavía no exista: la
    clave «bodega» la crea al recibir)."""
    tiendas = [{"id": str(t.id), "nombre": t.nombre, "es_bodega": False}
               for t in Tienda.objects.filter(empresa_id=empresa_id, activo=True, es_bodega=False).order_by("id")]
    b = bodega_de(empresa_id)
    tiendas.append({"id": str(b.id) if b else "bodega", "nombre": b.nombre if b else NOMBRE_BODEGA,
                    "es_bodega": True})
    return tiendas


def barrer(lineas, empresa, proveedor_id):
    """lineas: [{nombre, codigo, producto_id?}] → por cada una:
    estado «tienes» (producto) | «parecido» (parecidos) | «nuevo» (categoría)."""
    indice = Indice(empresa.id if empresa else None)
    libreta = libreta_de(proveedor_id, [l.get("codigo") for l in lineas])
    out = []
    for l in lineas:
        nombre = l.get("nombre") or ""
        codigo = normalizar_codigo(l.get("codigo"))
        pid = l.get("producto_id")
        por = "orden" if pid else None
        if not pid and codigo and libreta.get(codigo) in indice.productos:
            pid, por = libreta[codigo], "libreta"
        r = {"codigo": codigo, "producto": None, "por": por, "parecidos": [], "categoria_sugerida": None}
        if pid and pid in indice.productos:
            r["estado"] = "tienes"
            r["producto"] = indice.fila(indice.productos[pid])
        else:
            par = indice.parecidos(nombre)
            r["parecidos"] = [indice.fila(p, s) for p, s in par]
            r["estado"] = "parecido" if par else "nuevo"
            r["categoria_sugerida"] = indice.categoria_sugerida(nombre, par)
        out.append(r)
    return out
