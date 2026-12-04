"""Cuadre de inventario contra ventas: pantalla (JSON) y reporte (Excel).
Solo admin (su empresa) y superadmin (cualquiera)."""
from io import BytesIO

from django.http import HttpResponse
from django.utils import timezone
from rest_framework.response import Response
from rest_framework.views import APIView

from core.permissions import EsAdmin, es_superadmin, get_empresa
from tiendas.models import Tienda

from . import cuadre

HOJAS = ("stock", "ventas", "revisar")


def _tienda(request):
    """(tienda, error Response)."""
    tid = request.query_params.get("tienda_id")
    if not tid or not str(tid).isdigit():
        return None, Response({"error": "Elige una tienda."}, status=400)
    qs = Tienda.objects.select_related("empresa")
    if not es_superadmin(request):
        qs = qs.filter(empresa=get_empresa(request))
    t = qs.filter(id=int(tid)).first()
    if t is None:
        return None, Response({"error": "Tienda no encontrada."}, status=404)
    return t, None


def _datos(request):
    tienda, err = _tienda(request)
    if err:
        return None, err
    try:
        desde = cuadre.inicio_periodo(request.query_params.get("desde"))
    except ValueError as e:
        return None, Response({"error": str(e)}, status=400)
    return cuadre.calcular(tienda, desde), None


class CuadreInventarioView(APIView):
    permission_classes = [EsAdmin]

    def get(self, request):
        datos, err = _datos(request)
        return err or Response(datos)


def _texto(v):
    """Un texto que empieza con '=' se volvería fórmula y dañaría el archivo."""
    if isinstance(v, str) and v[:1] in ("=", "+", "-", "@"):
        return "'" + v
    return v


class ExportarCuadreView(APIView):
    permission_classes = [EsAdmin]

    def get(self, request):
        import openpyxl
        from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
        from openpyxl.utils import get_column_letter

        datos, err = _datos(request)
        if err:
            return err
        param = request.query_params.get("hojas")
        hojas = set(HOJAS) if param is None else {h.strip() for h in param.split(",") if h.strip()}
        malas = hojas - set(HOJAS)
        if malas:
            return Response({"error": f"Hoja desconocida: {', '.join(sorted(malas))}."}, status=400)
        solo_dif = request.query_params.get("solo_diferencias") in ("1", "true")

        r = datos["resumen"]
        verde, verde_claro = "006C49", "E8F5EE"
        rojo_claro, gris_claro, ambar_claro = "FDECEF", "F1F3F5", "FFF7E0"
        thin = Side(style="thin", color="D0D4D8")
        borde = Border(left=thin, right=thin, top=thin, bottom=thin)
        f_tit = Font(name="Calibri", bold=True, size=14, color="FFFFFF")
        f_head = Font(name="Calibri", bold=True, size=10)
        f_norm = Font(name="Calibri", size=10)
        f_bold = Font(name="Calibri", bold=True, size=10)
        f_rojo = Font(name="Calibri", bold=True, size=10, color="BE123C")
        fill = lambda c: PatternFill("solid", fgColor=c)
        der = Alignment(horizontal="right", vertical="center")
        izq = Alignment(horizontal="left", vertical="center", wrap_text=True)
        quien = f"{request.user.nombre} {request.user.apellido}".strip()
        ahora = timezone.localtime().strftime("%d/%m/%Y %I:%M %p")
        titulo = f"Cuadre de inventario · {datos['tienda']} · {datos['desde']} al {datos['hasta']}"

        def encabezado(ws, columnas, fila_info):
            n = len(columnas)
            ult = get_column_letter(n)
            ws.merge_cells(f"A1:{ult}1")
            ws["A1"] = titulo
            ws["A1"].font, ws["A1"].fill = f_tit, fill(verde)
            ws["A1"].alignment = Alignment(horizontal="left", vertical="center")
            ws.row_dimensions[1].height = 26
            ws.merge_cells(f"A2:{ult}2")
            ws["A2"] = fila_info
            ws["A2"].font = Font(name="Calibri", size=9, color="45464D")
            for i, (nombre, ancho) in enumerate(columnas, 1):
                c = ws.cell(row=4, column=i, value=nombre)
                c.font, c.fill, c.border = f_head, fill(verde_claro), borde
                c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
                ws.column_dimensions[get_column_letter(i)].width = ancho
            ws.freeze_panes = "A5"
            ws.auto_filter.ref = f"A4:{ult}4"

        def fila(ws, n, valores, color=None, rojo_col=None):
            for i, v in enumerate(valores, 1):
                c = ws.cell(row=n, column=i, value=_texto(v))
                c.font = f_rojo if rojo_col == i else f_norm
                c.border = borde
                c.alignment = der if isinstance(v, (int, float)) else izq
                if isinstance(v, (int, float)):
                    c.number_format = "#,##0.##"
                if color:
                    c.fill = fill(color)

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Resumen"
        info = f"Generado el {ahora} por {quien}"
        ws.merge_cells("A1:B1")
        ws["A1"] = titulo
        ws["A1"].font, ws["A1"].fill = f_tit, fill(verde)
        ws.row_dimensions[1].height = 26
        ws["A2"] = info
        ws["A2"].font = Font(name="Calibri", size=9, color="45464D")
        ws.column_dimensions["A"].width = 44
        ws.column_dimensions["B"].width = 22
        lineas = [
            ("Faltante a precio de costo", r["faltante_costo"], True),
            ("Unidades que faltan", r["unidades_faltantes"], False),
            ("Productos revisados", r["productos"], False),
            ("Cuadran", r["cuadran"], False),
            ("Faltan", r["faltan"], False),
            ("Sobran (puede ser stock inicial sin registrar)", r["sobran"], False),
            ("Sin stock inicial registrado (no se cuentan)", r["sin_stock_inicial"], False),
            ("Facturas que no cuadran con las salidas", r["ventas_sin_cuadrar"], False),
            ("Unidades vendidas sin descontar", r["unidades_sin_descontar"], False),
            ("Movimientos para revisar", r["movimientos_revisar"], False),
        ]
        for i, (k, v, fuerte) in enumerate(lineas, 4):
            a = ws.cell(row=i, column=1, value=k)
            b = ws.cell(row=i, column=2, value=v)
            a.font = f_bold if fuerte else f_norm
            b.font = f_rojo if fuerte and v else f_bold
            b.number_format = "$#,##0" if fuerte else "#,##0.##"
            a.border = b.border = borde
        n = 4 + len(lineas) + 1
        ws.cell(row=n, column=1,
                value="Debería haber = había al empezar + entró − vendido − otras salidas ± averías y ajustes."
                ).font = Font(name="Calibri", size=9, italic=True, color="45464D")

        if "stock" in hojas:
            ws = wb.create_sheet("Stock que debería haber")
            encabezado(ws, [("Producto", 34), ("Código", 16), ("Había", 10), ("Entró", 10),
                            ("Vendido", 10), ("Otras salidas", 12), ("Averías y ajustes", 13),
                            ("Debería haber", 12), ("Hay", 10), ("Diferencia", 11),
                            ("Costo", 12), ("Diferencia a costo", 16), ("Nota", 34)], info)
            n = 5
            for p in datos["productos"]:
                if solo_dif and p["diferencia"] == 0:
                    continue
                if p["sin_stock_inicial"]:
                    color, nota = gris_claro, "Sin stock inicial registrado: no se cuenta como faltante"
                elif p["diferencia"] < 0:
                    color, nota = rojo_claro, "Falta"
                elif p["diferencia"] > 0:
                    color, nota = ambar_claro, "Sobra: puede ser stock inicial sin registrar"
                else:
                    color, nota = None, ""
                if p["ventas_sin_descontar"]:
                    nota = (nota + " · " if nota else "") + \
                        f"{cuadre._u(p['ventas_sin_descontar'])} vendidas sin descontar"
                fila(ws, n, [p["nombre"], p["codigo"],
                             "—" if p["habia"] is None else p["habia"], p["entro"], p["vendido"],
                             p["otras_salidas"], p["ajustes"],
                             "—" if p["deberia"] is None else p["deberia"], p["hay"],
                             "—" if p["diferencia"] is None else p["diferencia"], p["costo"],
                             "—" if p["valor"] is None else p["valor"], nota],
                     color, rojo_col=12 if (p["valor"] or 0) < 0 else None)
                ws.cell(row=n, column=11).number_format = "$#,##0"
                ws.cell(row=n, column=12).number_format = "$#,##0"
                n += 1

        if "ventas" in hojas:
            ws = wb.create_sheet("Ventas contra salidas")
            encabezado(ws, [("Factura", 14), ("Fecha", 18), ("Producto", 34), ("Facturado", 11),
                            ("Salió del inventario", 14), ("Diferencia", 11), ("Nota", 44)], info)
            n = 5
            for v in datos["ventas"]:
                nota = ("Anulada y no volvió al inventario" if v["anulada"] and v["diferencia"] < 0
                        else "Se vendió y no se descontó: en la estantería hay menos"
                        if v["diferencia"] > 0 else "Salió más de lo facturado")
                fila(ws, n, [v["factura"], v["fecha"][:16].replace("T", " "), v["producto"],
                             v["facturado"], v["salio"], v["diferencia"], nota],
                     ambar_claro, rojo_col=6)
                n += 1
            if n == 5:
                ws.cell(row=5, column=1, value="Todas las facturas del período cuadran.").font = f_norm

        if "revisar" in hojas:
            ws = wb.create_sheet("Movimientos para revisar")
            encabezado(ws, [("Fecha", 18), ("Producto", 34), ("Qué pasó", 24), ("Detalle", 28),
                            ("Quién", 22), ("Observación", 40)], info)
            n = 5
            for m in datos["revisar"]:
                fila(ws, n, [(m["fecha"] or "")[:16].replace("T", " "), m["producto"], m["tipo"],
                             m["detalle"], m["empleado"], m["observacion"]])
                n += 1
            if n == 5:
                ws.cell(row=5, column=1, value="Nada para revisar en el período.").font = f_norm

        buf = BytesIO()
        wb.save(buf)
        nombre = f"cuadre_{datos['tienda'].replace(' ', '_')}_{datos['desde']}_{datos['hasta']}.xlsx"
        resp = HttpResponse(
            buf.getvalue(),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        resp["Content-Disposition"] = f'attachment; filename="{nombre}"'
        return resp
