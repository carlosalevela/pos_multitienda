"""Plantilla de Excel para reorganizar el inventario de una tienda.

Regla del almacén: un producto = mismo tipo + mismo diseño + mismo precio.
Venían de Eleventa con un código por precio (todos los de $44.900 con el
mismo código); con esta plantilla cuentan la tienda y separan por diseño.

Hojas:
  Cómo llenarla        instrucciones y ejemplo.
  Separar por diseño   cada producto con unidades (fila gris, con su ID
                       escondido en la columna K) y debajo filas amarillas
                       para escribir los diseños y cuántos hay.
  Agotados             productos en 0: si sí hay, cuántos; si ya no se vende.
  Productos nuevos     mercancía que no está en el sistema.

Al subirla:
  • Solo cambia lo que se llenó. Lo que no se llenó queda igual (con su
    código de hoy), para que una etiqueta vieja no lea otro producto.
  • Producto separado: el primer diseño se queda con el producto (y su
    historial). Si el producto tiene unidades en otra tienda, no se toca:
    todos los diseños salen como productos nuevos.
  • Código: de los productos que comparten un código, se lo queda el que
    tenga más unidades en esta tienda. Los demás que se llenen reciben
    código propio (hay que ponerles etiqueta nueva).
  • Las unidades quedan como se contaron: movimiento «ajuste» con
    referencia «reorganizar» (deja el stock en la cantidad, como el kardex).
"""
import io
import re
import unicodedata
from collections import Counter
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.db.models import Max, Q, Sum
from django.utils import timezone
from openpyxl import Workbook, load_workbook
from openpyxl.comments import Comment
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.worksheet.datavalidation import DataValidation

from ventas.models import DetalleVenta

from .models import Categoria, Inventario, MovimientoInventario, Producto, generar_codigo_barras_interno

MARCA = "plantilla-reorganizar"
H_SEPARAR, H_AGOTADOS, H_NUEVOS = "Separar por diseño", "Agotados", "Productos nuevos"
FILAS_DISENO = 4
QUE_HACER = ("Volver a pedir", "Ya no se vende", "Sí hay en la tienda")

_F = "Arial"
_gris = PatternFill("solid", fgColor="E8ECF1")
_amarillo = PatternFill("solid", fgColor="FFF7CC")
_verde = PatternFill("solid", fgColor="065F46")
_rojo = PatternFill("solid", fgColor="FDE2E2")
_claro = PatternFill("solid", fgColor="F7F9FB")
_linea = Side(style="thin", color="C9D0DA")
_borde = Border(left=_linea, right=_linea, top=_linea, bottom=_linea)
_pesos = "$#,##0;-$#,##0;-"


def _f(**k):
    return Font(name=_F, **k)


def _comparable(n):
    n = unicodedata.normalize("NFKD", str(n or ""))
    n = "".join(c for c in n if not unicodedata.combining(c))
    return " ".join(n.upper().split())


def _productos(tienda):
    return list(Producto.objects.filter(empresa_id=tienda.empresa_id, activo=True).select_related("categoria"))


def _parecidos_inventario(indice, nombre, cuantos=3):
    """Productos que podrían ser el mismo que [nombre]. Más estricto que en
    Compras: «BAMBAS SATIN» y «BAMBAS PANA» son diseños distintos aunque el
    texto se parezca. Cuenta si uno tiene todas las palabras que dicen qué es
    el otro (sin importar orden, tildes ni plural) o si es casi igual letra
    por letra (un error de escritura)."""
    import difflib
    from proveedores.barrido import normal, palabras
    pa = set(palabras(nombre))
    if not pa:
        return []
    ids = set()
    for w in pa:
        ids |= indice.por_palabra.get(w, set())
    out = []
    for i in ids:
        p = indice.productos[i]
        pb = set(palabras(p.nombre))
        letras = difflib.SequenceMatcher(None, normal(nombre), normal(p.nombre)).ratio()
        if pb and (pa <= pb or pb <= pa):
            score = max(letras, len(pa & pb) / len(pa | pb))
        elif letras >= 0.9:
            score = letras
        else:
            continue
        out.append((score, p))
    out.sort(key=lambda x: (-x[0], x[1].nombre))
    return out[:cuantos]


def _stock_tienda(tienda):
    return {i.producto_id: Decimal(i.stock_actual or 0) for i in Inventario.objects.filter(tienda=tienda)}


def _stock_otras(tienda, ids):
    """id → unidades del producto en las demás tiendas (y la bodega) de la empresa."""
    return {r["producto_id"]: Decimal(r["t"] or 0) for r in Inventario.objects.filter(
        producto_id__in=ids, tienda__empresa_id=tienda.empresa_id).exclude(tienda=tienda)
        .values("producto_id").annotate(t=Sum("stock_actual"))}


def _duenos(prods, stock):
    """código → id del producto que se queda con él (más unidades; empate: el más antiguo)."""
    dueno = {}
    for p in sorted(prods, key=lambda p: (-stock.get(p.id, 0), p.id)):
        if (p.codigo_barras or "").strip():
            dueno.setdefault(p.codigo_barras, p.id)
    return dueno


def _encabezado(h, cols, fila=4):
    for i, (t, w) in enumerate(cols, 1):
        c = h.cell(fila, i, t)
        c.font = _f(bold=True, color="FFFFFF", size=10)
        c.fill = _verde
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        c.border = _borde
        h.column_dimensions[c.column_letter].width = w
    h.row_dimensions[fila].height = 30
    h.freeze_panes = f"A{fila + 1}"


# ══════════════════════════════════════════════════════════════
# Descargar
# ══════════════════════════════════════════════════════════════

def generar(tienda):
    """bytes del .xlsx para esa tienda."""
    prods = _productos(tienda)
    stock = _stock_tienda(tienda)
    rep = Counter(p.codigo_barras for p in prods if (p.codigo_barras or "").strip())
    dueno = _duenos(prods, stock)
    dup = Counter((p.codigo_barras, _comparable(p.nombre), p.precio_venta) for p in prods)
    con = [p for p in prods if stock.get(p.id, 0) > 0]
    ago = [p for p in prods if stock.get(p.id, 0) <= 0]
    con.sort(key=lambda p: (rep[p.codigo_barras] <= 1, p.codigo_barras or "", dueno.get(p.codigo_barras) != p.id, p.nombre))

    otros = _stock_otras(tienda, [p.id for p in con])
    hoy = timezone.localdate()
    desde = timezone.now() - timedelta(days=90)
    vent = {r["producto_id"]: r for r in DetalleVenta.objects.filter(
        venta__tienda=tienda, venta__estado="completada", producto_id__in=[p.id for p in ago],
    ).values("producto_id").annotate(u90=Sum("cantidad", filter=Q(venta__created_at__gte=desde)),
                                     ult=Max("venta__created_at"))}

    def u90(p):
        return float((vent.get(p.id) or {}).get("u90") or 0)

    def ult(p):
        v = (vent.get(p.id) or {}).get("ult")
        return timezone.localtime(v).date() if v else None

    ago.sort(key=lambda p: (-u90(p), -(ult(p) or hoy - timedelta(days=99999)).toordinal(), p.nombre))

    wb = Workbook()
    _hoja_instrucciones(wb.active, tienda)
    _hoja_separar(wb.create_sheet(H_SEPARAR), tienda, con, stock, rep, dueno, dup, otros)
    _hoja_agotados(wb.create_sheet(H_AGOTADOS), tienda, ago, u90, ult, hoy)
    _hoja_nuevos(wb.create_sheet(H_NUEVOS), tienda)
    wb.calculation.fullCalcOnLoad = True
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def _hoja_instrucciones(h, tienda):
    h.title = "Cómo llenarla"
    h.column_dimensions["A"].width = 3
    h["B1"] = "Plantilla de inventario · separar códigos por diseño"
    h["B1"].font = _f(size=16, bold=True, color="065F46")
    h["B2"] = f"{tienda.nombre} · cada tienda llena la suya"
    h["B2"].font = _f(size=11, color="5B6170")
    pasos = [
        ("La regla", "Un producto = mismo tipo + mismo diseño + mismo precio. 4 collares iguales de $24.900 son UN producto (cantidad 4). Otro collar de $24.900 con diseño distinto es OTRO producto."),
        ("1. Hoja «Separar por diseño»", "Cada fila gris es un producto como está hoy en el sistema (con su código, precio y lo que dice el sistema). Debajo tiene filas amarillas vacías."),
        ("2. Cuenta en la tienda", "Por cada diseño distinto que encuentres de ese producto, llena una fila amarilla: el diseño, el color o detalle, y cuántos hay. Si todos son iguales, llena una sola fila con toda la cantidad."),
        ("3. Mira la columna «Revisión»", "En la fila gris dice si lo que contaste cuadra con el sistema, o cuánto sobra o falta. Al subirla, queda lo que contaste."),
        ("4. Lo que no llenes no cambia", "Si dejas todas las filas amarillas de un producto vacías, ese producto queda igual, con el mismo código."),
        ("Qué código queda", "Si varios productos comparten un código, uno solo se lo queda (el que tiene más unidades) y la columna «Código después» lo dice. Los demás que llenes reciben código propio y hay que ponerles etiqueta nueva. Al separar, el primer diseño que escribas se queda con el producto."),
        ("5. Hoja «Agotados»", "Productos que el sistema tiene en 0, ordenados por lo que más se vendía. Si en la tienda sí encuentras unidades, escribe cuántas. Si no, elige si se vuelve a pedir o ya no se vende."),
        ("6. Hoja «Productos nuevos»", "Para mercancía que no está en el sistema. No lleva código: la app le pone uno propio que no se repite."),
        ("7. Súbela a la app", "Inventario → Plantilla → Subir plantilla llena. Antes de guardar, la app muestra lo que va a hacer: qué productos se separan, los códigos nuevos y las diferencias. Después imprimes las etiquetas nuevas."),
        ("No borres ni muevas las filas grises", "Cada fila gris lleva escondido el número interno del producto: así la app sabe a qué producto pertenece cada diseño, aunque haya códigos repetidos."),
    ]
    r = 4
    for t, d in pasos:
        h.cell(r, 2, t).font = _f(size=11, bold=True)
        h.cell(r + 1, 2, d).font = _f(size=11)
        h.cell(r + 1, 2).alignment = Alignment(wrap_text=True, vertical="top")
        h.merge_cells(start_row=r + 1, start_column=2, end_row=r + 1, end_column=9)
        h.row_dimensions[r + 1].height = 30
        r += 3
    h.cell(r, 2, "Ejemplo: así queda un producto separado").font = _f(size=11, bold=True)
    r += 1
    ej = [("Código actual", "Producto hoy", "Precio venta", "En sistema", "Diseño", "Color / detalle", "Cantidad", "Revisión"),
          ("30015205", "COLLAR", 44900, 7, "", "", "", "Cuadra"),
          ("", "", "", "", "Perla corazón", "Dorado", 4, ""),
          ("", "", "", "", "Cadena eslabón", "Plateado", 2, ""),
          ("", "", "", "", "Dije trébol", "Rosa", 1, "")]
    for k, fila in enumerate(ej):
        for j, v in enumerate(fila):
            c = h.cell(r + k, 2 + j, v)
            c.border = _borde
            c.font = _f(size=10, bold=k == 0, color="FFFFFF" if k == 0 else "191C1E")
            c.fill = _verde if k == 0 else (_gris if k == 1 or j < 4 or j == 7 else _amarillo)
            if j == 2 and k > 0 and v != "":
                c.number_format = _pesos
    for j, w in enumerate([16, 16, 13, 11, 18, 16, 10, 14]):
        h.column_dimensions[chr(ord("B") + j)].width = w
    h.cell(r + 5, 2, "Resultado: el COLLAR de $44.900 pasa a ser 3 productos, cada uno con su propio código y etiqueta.").font = _f(size=10, italic=True, color="5B6170")
    r += 7
    h.cell(r, 2, "Colores").font = _f(size=11, bold=True)
    h.merge_cells(start_row=r + 1, start_column=2, end_row=r + 1, end_column=9)
    h.cell(r + 1, 2, "Amarillo = lo llenas tú · Gris = viene del sistema, no lo cambies · Rojo en el código = ese código lo comparten varios productos").font = _f(size=11)
    h.cell(r + 1, 2).fill = _amarillo


def _hoja_separar(s, tienda, con, stock, rep, dueno, dup, otros):
    s["A1"] = f"Separar por diseño · {tienda.nombre}"
    s["A1"].font = _f(size=14, bold=True, color="065F46")
    s["A2"] = "Llena solo lo amarillo. Una fila por diseño distinto. Si no llenas nada de un producto, queda igual. Los agotados están en la hoja «Agotados»."
    s["A2"].font = _f(size=10, color="5B6170")
    _encabezado(s, [("Código actual", 16), ("Producto hoy", 26), ("Precio venta", 13), ("En sistema", 11),
                    ("Diseño", 30), ("Color / detalle", 20), ("Cantidad", 11), ("Precio nuevo (si cambia)", 15),
                    ("Revisión", 24), ("Código después", 26)])
    # Marca escondida: de qué tienda es la plantilla.
    s.cell(1, 11, f"{MARCA}:{tienda.id}").font = _f(size=8, color="8A90A0")
    s.cell(4, 11, "ID (no tocar)").font = _f(size=8, color="8A90A0")
    s.column_dimensions["K"].hidden = True
    dv_cant = DataValidation(type="whole", operator="greaterThanOrEqual", formula1="0", allow_blank=True,
                             error="Escribe un número entero (0 o más).", errorTitle="Cantidad", showErrorMessage=True)
    dv_precio = DataValidation(type="decimal", operator="greaterThanOrEqual", formula1="0", allow_blank=True,
                               error="Escribe el precio sin puntos ni signos, por ejemplo 24900.", errorTitle="Precio",
                               showErrorMessage=True)
    s.add_data_validation(dv_cant)
    s.add_data_validation(dv_precio)
    fila = 5
    for p in con:
        a, b = fila, fila + FILAS_DISENO
        vals = [p.codigo_barras or "", p.nombre, float(p.precio_venta or 0), float(stock.get(p.id, 0))]
        for i, v in enumerate(vals, 1):
            c = s.cell(a, i, v)
            c.font = _f(bold=i == 2, size=10)
            c.fill = _gris
            c.border = _borde
        s.cell(a, 1).number_format = "@"
        if rep[p.codigo_barras] > 1:
            s.cell(a, 1).fill = _rojo
            s.cell(a, 1).comment = Comment(f"Este código lo comparten {rep[p.codigo_barras]} productos.", "Plantilla")
        if dup[(p.codigo_barras, _comparable(p.nombre), p.precio_venta)] > 1:
            s.cell(a, 2).comment = Comment("Hay otro producto igual (mismo código, nombre y precio). Si es lo mismo, cuéntalo en uno solo y deja el otro vacío.", "Plantilla")
        s.cell(a, 3).number_format = _pesos
        s.cell(a, 4).number_format = "0"
        for i in range(5, 9):
            c = s.cell(a, i)
            c.fill = _gris
            c.border = _borde
        suma = f"SUM(G{a + 1}:G{b})"
        rv = s.cell(a, 9, f'=IF(COUNTA(E{a + 1}:H{b})=0,"Sin separar (queda igual)",IF({suma}=D{a},"Cuadra",'
                          f'IF({suma}>D{a},"Sobran "&({suma}-D{a}),"Faltan "&(D{a}-{suma}))))')
        rv.font = _f(bold=True, size=10)
        rv.fill = _gris
        rv.border = _borde
        sin = not (p.codigo_barras or "").strip()
        en_otra = otros.get(p.id, 0) > 0
        queda = not sin and not en_otra and dueno.get(p.codigo_barras) == p.id
        texto = ("Se queda con este código" if queda else
                 "Sin código: recibe uno si lo llenas" if sin else
                 "Hay en otra tienda: lo que llenes sale con código nuevo" if en_otra else
                 "Código nuevo si lo llenas")
        cd = s.cell(a, 10, texto)
        cd.font = _f(bold=True, size=10, color="065F46" if queda else "B42318")
        cd.fill = _gris
        cd.border = _borde
        s.cell(a, 11, p.id).font = _f(size=8, color="8A90A0")
        for r2 in range(a + 1, b + 1):
            for i in range(1, 11):
                c = s.cell(r2, i)
                c.border = _borde
                c.font = _f(size=10)
                c.fill = _amarillo if 5 <= i <= 8 else _claro
            s.cell(r2, 8).number_format = _pesos
            dv_cant.add(f"G{r2}")
            dv_precio.add(f"H{r2}")
        fila = b + 2
    if not con:
        s.cell(5, 1, "No hay productos con unidades en esta tienda.").font = _f(size=10, italic=True, color="5B6170")


def _hoja_agotados(ag, tienda, ago, u90, ult, hoy):
    ag["A1"] = f"Agotados · {tienda.nombre}"
    ag["A1"].font = _f(size=14, bold=True, color="065F46")
    vendidos = sum(1 for p in ago if u90(p) > 0)
    ag["A2"] = (f"{len(ago)} productos en 0 en el sistema · {vendidos} se vendieron en los últimos 90 días "
                "(arriba, los que más se vendían). Si en la tienda sí hay, escribe cuántos encontraste.")
    ag["A2"].font = _f(size=10, color="5B6170")
    _encabezado(ag, [("Código", 16), ("Producto", 26), ("Precio venta", 13), ("Categoría", 16),
                     ("Vendidas (90 días)", 12), ("Última venta", 13), ("Días sin vender", 11),
                     ("¿Qué hacer?", 22), ("Cantidad encontrada", 13)])
    ag.cell(4, 10, "ID (no tocar)").font = _f(size=8, color="8A90A0")
    ag.column_dimensions["J"].hidden = True
    dv_que = DataValidation(type="list", formula1='"' + ",".join(QUE_HACER) + '"', allow_blank=True)
    dv_enc = DataValidation(type="whole", operator="greaterThanOrEqual", formula1="0", allow_blank=True,
                            error="Escribe un número entero (0 o más).", showErrorMessage=True)
    ag.add_data_validation(dv_que)
    ag.add_data_validation(dv_enc)
    for k, p in enumerate(ago):
        r2 = 5 + k
        u = ult(p)
        vals = [p.codigo_barras or "", p.nombre, float(p.precio_venta or 0), p.categoria.nombre if p.categoria_id else "",
                u90(p), u, (hoy - u).days if u else "Nunca"]
        for i, v in enumerate(vals, 1):
            c = ag.cell(r2, i, v)
            c.font = _f(size=10, bold=i == 2)
            c.fill = _gris
            c.border = _borde
        ag.cell(r2, 1).number_format = "@"
        ag.cell(r2, 3).number_format = _pesos
        ag.cell(r2, 5).number_format = "0"
        ag.cell(r2, 6).number_format = "dd/mm/yyyy"
        if u90(p) > 0:
            ag.cell(r2, 5).font = _f(size=10, bold=True, color="B42318")
        for i in (8, 9):
            c = ag.cell(r2, i)
            c.fill = _amarillo
            c.border = _borde
            c.font = _f(size=10)
        dv_que.add(f"H{r2}")
        dv_enc.add(f"I{r2}")
        ag.cell(r2, 10, p.id).font = _f(size=8, color="8A90A0")


def _hoja_nuevos(n, tienda):
    n["A1"] = f"Productos nuevos · {tienda.nombre}"
    n["A1"].font = _f(size=14, bold=True, color="065F46")
    n["A2"] = ("Mercancía que no está en el sistema. Una fila por diseño. La app le pone un código propio. "
               " Ejemplo: Collar · Perla corazón · Dorado · Accesorios · 12000 · 24900 · 21000 · 4")
    n["A2"].font = _f(size=10, color="5B6170")
    cats = sorted({c.nombre for c in Categoria.objects.filter(empresa_id=tienda.empresa_id)})
    _encabezado(n, [("Tipo", 16), ("Diseño", 28), ("Color / detalle", 18), ("Categoría", 18), ("Costo", 12),
                    ("Precio venta", 13), ("Precio por mayor", 14), ("Cantidad", 11), ("Ganancia", 11)])
    dv_cat = None
    if cats:
        n.column_dimensions["N"].hidden = True
        for k, nombre in enumerate(cats, 1):
            n.cell(k, 14, nombre)
        dv_cat = DataValidation(type="list", formula1=f"=$N$1:$N${len(cats)}", allow_blank=True)
        n.add_data_validation(dv_cat)
    dvc = DataValidation(type="whole", operator="greaterThanOrEqual", formula1="0", allow_blank=True,
                         error="Escribe un número entero.", showErrorMessage=True)
    dvp = DataValidation(type="decimal", operator="greaterThanOrEqual", formula1="0", allow_blank=True,
                         error="Escribe el precio sin puntos ni signos, por ejemplo 24900.", showErrorMessage=True)
    n.add_data_validation(dvc)
    n.add_data_validation(dvp)
    for r2 in range(5, 205):
        for i in range(1, 10):
            c = n.cell(r2, i)
            c.border = _borde
            c.font = _f(size=10)
            c.fill = _amarillo if i <= 8 else _claro
        for i in (5, 6, 7):
            n.cell(r2, i).number_format = _pesos
            dvp.add(n.cell(r2, i).coordinate)
        dvc.add(f"H{r2}")
        if dv_cat:
            dv_cat.add(f"D{r2}")
        g = n.cell(r2, 9, f'=IF(AND(E{r2}>0,F{r2}>0),(F{r2}-E{r2})/E{r2},"")')
        g.number_format = "0%"


# ══════════════════════════════════════════════════════════════
# Subir
# ══════════════════════════════════════════════════════════════

class PlantillaInvalida(Exception):
    pass


def _texto(v):
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return " ".join(str(v).split())


def _numero(v, campo, donde, errores, entero=False):
    """None si está vacío. Acepta 24900, '24.900', '$24.900'."""
    if v is None or (isinstance(v, str) and not v.strip()):
        return None
    if isinstance(v, (int, float)):
        d = Decimal(str(v))
    else:
        t = re.sub(r"[^\d,.\-]", "", str(v))
        # 24.900 / 24,900 son miles; 1.5 no se usa (unidades enteras, precios sin centavos).
        t = t.replace(".", "").replace(",", "")
        try:
            d = Decimal(t)
        except InvalidOperation:
            errores.append(f"{donde}: «{v}» no es un número en {campo}.")
            return None
    if d < 0:
        errores.append(f"{donde}: {campo} no puede ser negativo.")
        return None
    if entero and d != d.to_integral_value():
        errores.append(f"{donde}: {campo} debe ser un número entero.")
        return None
    return d


def _nombre(*partes):
    return " ".join(_texto(p) for p in partes if _texto(p)).upper()


def leer(archivo, tienda):
    """Lee la plantilla llena y arma el plan, sin guardar nada.
    Lanza PlantillaInvalida si el archivo no es la plantilla."""
    try:
        wb = load_workbook(archivo, data_only=True)
    except Exception:
        raise PlantillaInvalida("No se pudo abrir el archivo. Sube la plantilla en Excel (.xlsx).")
    if H_SEPARAR not in wb.sheetnames:
        raise PlantillaInvalida("Este archivo no es la plantilla de inventario: descárgala desde la app y llénala.")
    s = wb[H_SEPARAR]
    marca = _texto(s.cell(1, 11).value)
    if not marca.startswith(MARCA + ":"):
        raise PlantillaInvalida("Este archivo no es la plantilla de inventario: descárgala desde la app y llénala.")
    try:
        tienda_archivo = int(marca.split(":", 1)[1])
    except ValueError:
        raise PlantillaInvalida("La plantilla está dañada (no se sabe de qué tienda es). Descárgala otra vez.")
    if tienda_archivo != tienda.id:
        from tiendas.models import Tienda
        otra = Tienda.objects.filter(id=tienda_archivo).values_list("nombre", flat=True).first() or "otra tienda"
        raise PlantillaInvalida(f"Esta plantilla es de {otra}, no de {tienda.nombre}. Súbela en esa tienda.")

    prods = {p.id: p for p in _productos(tienda)}
    stock = _stock_tienda(tienda)
    otros = _stock_otras(tienda, list(prods))
    dueno = _duenos(list(prods.values()), stock)
    errores, avisos = [], []
    plan = {"separar": [], "encontrados": [], "baja": [], "pedir": [], "nuevos": []}

    # ── Separar por diseño ─────────────────────────────────
    grupos, actual = [], None
    for r in range(5, s.max_row + 1):
        pid = s.cell(r, 11).value
        if isinstance(pid, (int, float)) and int(pid) > 0:
            actual = {"id": int(pid), "fila": r, "disenos": []}
            grupos.append(actual)
            continue
        if actual is None:
            continue
        valores = [s.cell(r, c).value for c in (5, 6, 7, 8)]
        if not any(_texto(v) for v in valores):
            continue
        actual["disenos"].append({"fila": r, "diseno": _texto(valores[0]), "color": _texto(valores[1]),
                                  "cantidad": valores[2], "precio": valores[3]})
    for g in grupos:
        if not g["disenos"]:
            continue
        p = prods.get(g["id"])
        if p is None:
            avisos.append(f"Fila {g['fila']}: ese producto ya no está activo; se salta.")
            continue
        disenos = []
        nombres = Counter()
        for d in g["disenos"]:
            donde = f"Separar por diseño, fila {d['fila']} ({p.nombre})"
            cant = _numero(d["cantidad"], "Cantidad", donde, errores, entero=True)
            precio = _numero(d["precio"], "Precio nuevo", donde, errores)
            if d["cantidad"] in (None, "") and cant is None:
                errores.append(f"{donde}: falta la cantidad.")
                continue
            if cant is None:
                continue
            if precio is not None and precio <= 0:
                precio = None
            nombre = _nombre(p.nombre, d["diseno"], d["color"])
            nombres[nombre] += 1
            disenos.append({"nombre": nombre, "cantidad": cant, "precio": precio or Decimal(p.precio_venta or 0)})
        for n, k in nombres.items():
            if k > 1:
                errores.append(f"{p.nombre}: hay {k} diseños que quedan con el mismo nombre ({n}). "
                               "Escribe en qué se diferencian.")
        if not disenos:
            continue
        habia = stock.get(p.id, Decimal(0))
        contado = sum((d["cantidad"] for d in disenos), Decimal(0))
        cod = (p.codigo_barras or "").strip()
        es_dueno = bool(cod) and dueno.get(cod) == p.id
        tiene_otras = otros.get(p.id, Decimal(0)) > 0
        convierte = not tiene_otras
        for k, d in enumerate(disenos):
            d["es_el_producto"] = convierte and k == 0
            if d["es_el_producto"]:
                d["codigo"] = cod if es_dueno else None
            else:
                d["codigo"] = None
        if tiene_otras:
            avisos.append(f"{p.nombre} ({cod or 'sin código'}, fila {g['fila']}) también tiene unidades en otra "
                          "tienda: allá queda igual; aquí los diseños salen como productos nuevos con código propio.")
        plan["separar"].append({
            "producto": p, "habia": habia, "contado": contado, "convierte": convierte,
            "conserva_codigo": es_dueno, "disenos": disenos,
        })

    # ── Agotados ──────────────────────────────────────────
    if H_AGOTADOS in wb.sheetnames:
        a = wb[H_AGOTADOS]
        for r in range(5, a.max_row + 1):
            pid = a.cell(r, 10).value
            if not isinstance(pid, (int, float)):
                continue
            que = _texto(a.cell(r, 8).value)
            cant = _numero(a.cell(r, 9).value, "Cantidad encontrada", f"Agotados, fila {r}", errores, entero=True)
            if not que and cant is None:
                continue
            p = prods.get(int(pid))
            if p is None:
                avisos.append(f"Agotados, fila {r}: ese producto ya no está activo; se salta.")
                continue
            if cant is not None and cant > 0:
                plan["encontrados"].append({"producto": p, "habia": stock.get(p.id, Decimal(0)), "cantidad": cant})
            elif que == "Ya no se vende":
                if otros.get(p.id, Decimal(0)) > 0:
                    avisos.append(f"{p.nombre} (Agotados, fila {r}): tiene unidades en otra tienda, no se da de baja.")
                else:
                    plan["baja"].append({"producto": p})
            elif que == "Volver a pedir":
                plan["pedir"].append({"producto": p})
            elif que == "Sí hay en la tienda":
                errores.append(f"Agotados, fila {r} ({p.nombre}): dice que sí hay, pero falta cuántos.")

    # ── Productos nuevos ──────────────────────────────────
    if H_NUEVOS in wb.sheetnames:
        n = wb[H_NUEVOS]
        from proveedores.barrido import Indice
        indice = Indice(tienda.empresa_id)
        vistos = Counter()
        for r in range(5, n.max_row + 1):
            v = [n.cell(r, c).value for c in range(1, 9)]
            if not any(_texto(x) for x in v):
                continue
            donde = f"Productos nuevos, fila {r}"
            nombre = _nombre(v[0], v[1], v[2])
            costo = _numero(v[4], "Costo", donde, errores)
            venta = _numero(v[5], "Precio venta", donde, errores)
            mayor = _numero(v[6], "Precio por mayor", donde, errores)
            cant = _numero(v[7], "Cantidad", donde, errores, entero=True)
            if not nombre:
                errores.append(f"{donde}: falta el tipo o el diseño.")
                continue
            if not venta:
                errores.append(f"{donde} ({nombre}): falta el precio de venta.")
                continue
            if mayor and mayor > venta:
                errores.append(f"{donde} ({nombre}): el precio por mayor no puede ser mayor que el de venta.")
                continue
            vistos[(nombre, venta)] += 1
            if vistos[(nombre, venta)] == 2:
                errores.append(f"{nombre} {venta:,.0f} está dos veces en «Productos nuevos»: si son el mismo, "
                               "ponlo en una sola fila con la cantidad total.".replace(",", "."))
            # Los que ya existen con otro nombre parecido: la persona elige
            # en la app si es el mismo (se suma a ese) o es otro (se crea).
            parecidos = [(sc, p) for sc, p in _parecidos_inventario(indice, nombre)]
            plan["nuevos"].append({"fila": r, "nombre": nombre, "categoria": _texto(v[3]), "costo": costo or Decimal(0),
                                   "venta": venta, "mayor": mayor, "cantidad": cant or Decimal(0),
                                   "parecidos": parecidos, "unir_a": None})
    if plan["nuevos"]:
        plan["_tienda_id"] = tienda.id
        plan["_existencias"] = {pid: {t: Decimal(str(v)) for t, v in d.items()}
                                for pid, d in indice.existencias.items()}
    return plan, errores, avisos


def elegir_unir(plan, unir, empresa_id):
    """[unir]: {fila: id del producto} de los nuevos que la persona dijo que
    son uno que ya existe. Devuelve los errores (vacío si todo bien)."""
    errores = []
    por_fila = {x["fila"]: x for x in plan["nuevos"]}
    for fila, pid in (unir or {}).items():
        try:
            x = por_fila[int(fila)]
        except (KeyError, TypeError, ValueError):
            errores.append(f"Productos nuevos, fila {fila}: esa fila ya no está en la plantilla. Súbela otra vez.")
            continue
        p = Producto.objects.filter(pk=pid, empresa_id=empresa_id, activo=True).select_related("categoria").first()
        if p is None:
            errores.append(f"{x['nombre']}: el producto para unir ya no existe.")
            continue
        x["unir_a"] = p
    return errores


def _dinero(d):
    return float(d or 0)


def resumen(plan, errores, avisos, creados=None):
    """Lo que se le muestra al usuario (antes y después de guardar)."""
    sep = []
    for x in plan["separar"]:
        p = x["producto"]
        dif = x["contado"] - x["habia"]
        sep.append({
            "id": p.id, "nombre": p.nombre, "codigo": p.codigo_barras or "", "precio": _dinero(p.precio_venta),
            "habia": float(x["habia"]), "contado": float(x["contado"]),
            "diferencia": float(dif), "convierte": x["convierte"],
            "disenos": [{
                "nombre": d["nombre"], "cantidad": float(d["cantidad"]), "precio": _dinero(d["precio"]),
                "codigo": d.get("codigo_final") or d["codigo"] or "", "codigo_nuevo": not d["codigo"],
                "es_el_producto": d["es_el_producto"],
            } for d in x["disenos"]],
        })

    def simple(lista, extra=None):
        out = []
        for x in lista:
            p = x["producto"]
            item = {"id": p.id, "nombre": p.nombre, "codigo": p.codigo_barras or "", "precio": _dinero(p.precio_venta)}
            if extra:
                item.update(extra(x))
            out.append(item)
        return out

    def parecido(sc, p, tienda_id):
        ex = plan.get("_existencias", {}).get(p.id, {})
        aqui = float(ex.get(tienda_id, 0))
        return {"id": p.id, "nombre": p.nombre, "codigo": p.codigo_barras or "", "precio": _dinero(p.precio_venta),
                "categoria": p.categoria.nombre if p.categoria else None, "parecido": round(sc, 2),
                "en_tienda": aqui, "en_otras": float(sum(ex.values())) - aqui}

    tid = plan.get("_tienda_id")
    nuevos = [{"fila": x["fila"], "nombre": x["nombre"], "categoria": x["categoria"], "costo": _dinero(x["costo"]),
               "precio": _dinero(x["venta"]), "precio_mayor": _dinero(x["mayor"]) if x["mayor"] else None,
               "cantidad": float(x["cantidad"]), "codigo": x.get("codigo_final", ""),
               "parecidos": [parecido(sc, p, tid) for sc, p in x.get("parecidos", [])],
               "unido_a": ({"id": x["unir_a"].id, "nombre": x["unir_a"].nombre, "codigo": x["unir_a"].codigo_barras or "",
                            "precio": _dinero(x["unir_a"].precio_venta)} if x.get("unir_a") else None)}
              for x in plan["nuevos"]]
    codigos_nuevos = (sum(1 for x in plan["separar"] for d in x["disenos"] if not d["codigo"])
                      + sum(1 for x in plan["nuevos"] if not x.get("unir_a")))
    return {
        "errores": errores,
        "avisos": avisos,
        "puede_guardar": not errores and any(plan[k] for k in ("separar", "encontrados", "baja", "nuevos")),
        "totales": {
            "separados": len(plan["separar"]),
            "disenos": sum(len(x["disenos"]) for x in plan["separar"]),
            "codigos_nuevos": codigos_nuevos,
            "con_diferencia": sum(1 for x in plan["separar"] if x["contado"] != x["habia"]),
            "encontrados": len(plan["encontrados"]),
            "baja": len(plan["baja"]),
            "pedir": len(plan["pedir"]),
            "nuevos": len(plan["nuevos"]),
        },
        "separar": sep,
        "encontrados": simple(plan["encontrados"], lambda x: {"cantidad": float(x["cantidad"])}),
        "baja": simple(plan["baja"]),
        "pedir": simple(plan["pedir"]),
        "nuevos": nuevos,
        # Para imprimir etiquetas después de guardar.
        "etiquetas": creados or [],
    }


def _dejar_en(producto, tienda, cantidad, empleado, obs):
    inv, _ = Inventario.objects.get_or_create(
        producto=producto, tienda=tienda, defaults={"stock_actual": 0, "stock_minimo": 0, "stock_maximo": 0})
    inv = Inventario.objects.select_for_update().get(pk=inv.pk)
    if inv.stock_actual == cantidad:
        return
    inv.stock_actual = cantidad
    inv.save(update_fields=["stock_actual"])
    MovimientoInventario.objects.create(
        producto=producto, tienda=tienda, empleado=empleado, tipo="ajuste", cantidad=cantidad,
        referencia_tipo="reorganizar", observacion=obs[:500])


def _entrar(producto, tienda, cantidad, empleado, obs):
    """Mercancía que llegó (hoja «Productos nuevos»): suma al stock y queda
    como entrada en el kardex, no como ajuste."""
    if cantidad <= 0:
        return
    inv, _ = Inventario.objects.get_or_create(
        producto=producto, tienda=tienda, defaults={"stock_actual": 0, "stock_minimo": 0, "stock_maximo": 0})
    inv = Inventario.objects.select_for_update().get(pk=inv.pk)
    inv.stock_actual = Decimal(inv.stock_actual or 0) + cantidad
    inv.save(update_fields=["stock_actual"])
    MovimientoInventario.objects.create(
        producto=producto, tienda=tienda, empleado=empleado, tipo="entrada", cantidad=cantidad,
        referencia_tipo="reorganizar_nuevo", observacion=obs[:500])


@transaction.atomic
def aplicar(plan, tienda, empleado):
    """Guarda el plan. Devuelve la lista para etiquetas: productos que quedaron
    con código nuevo (o con unidades contadas) y cuántas etiquetas."""
    etiquetas = []

    def copiar(base, nombre, precio):
        return Producto.objects.create(
            empresa_id=tienda.empresa_id, categoria=base.categoria, nombre=nombre[:150],
            descripcion=base.descripcion, precio_compra=base.precio_compra, precio_venta=precio,
            precio_mayoreo=base.precio_mayoreo if base.precio_mayoreo and base.precio_mayoreo <= precio else None,
            cantidad_minima_mayoreo=base.cantidad_minima_mayoreo, unidad_medida=base.unidad_medida,
            aplica_impuesto=base.aplica_impuesto, porcentaje_impuesto=base.porcentaje_impuesto,
            codigo_barras=generar_codigo_barras_interno(), activo=True)

    for x in plan["separar"]:
        p = Producto.objects.select_for_update().get(pk=x["producto"].pk)
        if not x["convierte"]:
            _dejar_en(p, tienda, Decimal(0), empleado,
                      f"Reorganizar: separado por diseño en {len(x['disenos'])} productos nuevos")
        for d in x["disenos"]:
            if d["es_el_producto"]:
                campos = []
                if d["nombre"] != p.nombre:
                    p.nombre = d["nombre"][:150]
                    campos.append("nombre")
                if d["precio"] != p.precio_venta:
                    p.precio_venta = d["precio"]
                    campos.append("precio_venta")
                    if p.precio_mayoreo and p.precio_mayoreo > p.precio_venta:
                        p.precio_mayoreo = None
                        campos.append("precio_mayoreo")
                if not d["codigo"]:
                    p.codigo_barras = generar_codigo_barras_interno()
                    campos.append("codigo_barras")
                if campos:
                    p.save(update_fields=campos)
                prod = p
                _dejar_en(prod, tienda, d["cantidad"], empleado, "Reorganizar: contado en la tienda")
            else:
                prod = copiar(p, d["nombre"], d["precio"])
                _dejar_en(prod, tienda, d["cantidad"], empleado,
                          f"Reorganizar: nuevo, separado de {x['producto'].nombre} (#{p.id})")
            d["codigo_final"] = prod.codigo_barras
            if not d["codigo"] and d["cantidad"] > 0:
                etiquetas.append({"id": prod.id, "nombre": prod.nombre, "codigo": prod.codigo_barras,
                                  "precio": _dinero(prod.precio_venta), "cantidad": float(d["cantidad"])})

    for x in plan["encontrados"]:
        _dejar_en(x["producto"], tienda, x["cantidad"], empleado, "Reorganizar: agotado, sí había en la tienda")

    for x in plan["baja"]:
        Producto.objects.filter(pk=x["producto"].pk).update(activo=False)

    cats = {_comparable(c.nombre): c for c in Categoria.objects.filter(empresa_id=tienda.empresa_id)}
    for x in plan["nuevos"]:
        if x.get("unir_a"):
            # Es uno que ya existe: las unidades se suman a ese en esta tienda,
            # con su código y su precio de siempre.
            prod = Producto.objects.select_for_update().get(pk=x["unir_a"].pk)
            _entrar(prod, tienda, x["cantidad"], empleado,
                    f"Plantilla: llegó «{x['nombre']}», es el mismo producto")
            x["codigo_final"] = prod.codigo_barras
            if x["cantidad"] > 0:
                etiquetas.append({"id": prod.id, "nombre": prod.nombre, "codigo": prod.codigo_barras,
                                  "precio": _dinero(prod.precio_venta), "cantidad": float(x["cantidad"])})
            continue
        cat = None
        if x["categoria"]:
            cat = cats.get(_comparable(x["categoria"]))
            if cat is None:
                cat = Categoria.objects.create(empresa_id=tienda.empresa_id, nombre=x["categoria"][:100])
                cats[_comparable(x["categoria"])] = cat
        prod = Producto.objects.create(
            empresa_id=tienda.empresa_id, categoria=cat, nombre=x["nombre"][:150], precio_compra=x["costo"],
            precio_venta=x["venta"], precio_mayoreo=x["mayor"], codigo_barras=generar_codigo_barras_interno(),
            activo=True)
        if x["cantidad"] > 0:
            _entrar(prod, tienda, x["cantidad"], empleado, "Plantilla: producto nuevo")
        else:
            Inventario.objects.get_or_create(producto=prod, tienda=tienda,
                                             defaults={"stock_actual": 0, "stock_minimo": 0, "stock_maximo": 0})
        x["codigo_final"] = prod.codigo_barras
        if x["cantidad"] > 0:
            etiquetas.append({"id": prod.id, "nombre": prod.nombre, "codigo": prod.codigo_barras,
                              "precio": _dinero(prod.precio_venta), "cantidad": float(x["cantidad"])})
    return etiquetas
