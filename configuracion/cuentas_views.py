"""Contabilidad › Cuentas: extracto de cada cuenta, saldo inicial y Excel.
Solo admin (su empresa) y superadmin (la empresa que elija)."""
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from io import BytesIO

from django.db.models import Q
from django.http import HttpResponse
from django.utils import timezone
from rest_framework.response import Response
from rest_framework.views import APIView

from core.permissions import EsAdmin, es_superadmin, get_empresa
from tiendas.models import Tienda

from .cuentas_extracto import extracto
from .models import CuentaBancaria, SaldoCuenta


def _f(v):
    return None if v is None else float(v)


def _fecha(txt, nombre):
    try:
        return date.fromisoformat(str(txt)[:10])
    except (TypeError, ValueError):
        raise ValueError(f"La fecha '{nombre}' tiene que ser AAAA-MM-DD.")


def _empresa(request):
    """(empresa_id, tienda, error). Superadmin: ?empresa= o ?tienda_id=."""
    tienda = None
    tid = request.query_params.get("tienda_id")
    if tid:
        qs = Tienda.objects.all()
        if not es_superadmin(request):
            qs = qs.filter(empresa=get_empresa(request))
        tienda = qs.filter(pk=tid).first() if str(tid).isdigit() else None
        if tienda is None:
            return None, None, Response({"error": "Tienda no encontrada."}, status=404)
        return tienda.empresa_id, tienda, None
    if es_superadmin(request):
        emp = request.query_params.get("empresa")
        if not emp or not str(emp).isdigit():
            return None, None, Response({"error": "Elige una empresa o una tienda."}, status=400)
        return int(emp), None, None
    empresa = get_empresa(request)
    if empresa is None:
        return None, None, Response({"error": "Tu usuario no tiene empresa."}, status=400)
    return empresa.id, None, None


def _periodo(request):
    hoy = timezone.localdate()
    desde_txt = request.query_params.get("desde")
    hasta_txt = request.query_params.get("hasta")
    desde = _fecha(desde_txt, "desde") if desde_txt else hoy - timedelta(days=hoy.weekday())
    hasta = _fecha(hasta_txt, "hasta") if hasta_txt else hoy
    if hasta > hoy:
        hasta = hoy
    if desde > hasta:
        raise ValueError("La fecha 'desde' no puede ser después de 'hasta'.")
    if (hasta - desde).days > 366:
        raise ValueError("Elige un período de máximo un año.")
    return desde, hasta


def _cuentas(empresa_id, tienda):
    qs = CuentaBancaria.objects.filter(empresa_id=empresa_id).select_related("tienda")
    if tienda is not None:
        qs = qs.filter(Q(tienda=tienda) | Q(tienda__isnull=True))
    return list(qs.order_by("orden", "nombre"))


def _saldo_json(s):
    if s is None:
        return None
    por = s.creado_por
    return {
        "id": s.id,
        "fecha": s.fecha.isoformat(),
        "monto": float(s.monto),
        "nota": s.nota,
        "creado_por": f"{por.nombre} {por.apellido}".strip() if por else "",
        "created_at": timezone.localtime(s.created_at).isoformat(),
    }


def _mov_json(m):
    return {
        "fecha":      timezone.localtime(m["fecha"]).isoformat(),
        "tipo":       m["tipo"],
        "titulo":     m["titulo"],
        "referencia": m["referencia"],
        "detalle":    m["detalle"],
        "empleado":   m["empleado"],
        "tienda":     m["tienda"],
        "monto":      float(m["monto"]),
        "saldo":      _f(m.get("saldo")),
    }


def _datos(request):
    """(datos, error). datos = todo lo que usan la pantalla y el Excel."""
    empresa_id, tienda, err = _empresa(request)
    if err:
        return None, err
    try:
        desde, hasta = _periodo(request)
    except ValueError as e:
        return None, Response({"error": str(e)}, status=400)
    cuentas = _cuentas(empresa_id, tienda)
    resumen, movs = extracto(cuentas, desde, hasta)
    filas = []
    for c in cuentas:
        r = resumen[c.id]
        # Una cuenta desactivada sale solo si se movió o tiene saldo.
        if not c.activo and not r["movimientos"] and r["saldo"] is None:
            continue
        filas.append({
            "id": c.id,
            "nombre": c.nombre,
            "tipo": c.tipo,
            "tipo_display": c.get_tipo_display(),
            "numero": c.numero,
            "tienda": c.tienda.nombre if c.tienda_id else None,
            "activo": c.activo,
            "saldo_inicial": _saldo_json(r["saldo"]),
            "habia": _f(r["habia"]),
            "entro": float(r["entro"]),
            "salio": float(r["salio"]),
            "deberia": _f(r["deberia"]),
            "movimientos": r["movimientos"],
        })
    return {
        "desde": desde.isoformat(),
        "hasta": hasta.isoformat(),
        "entro": sum(f["entro"] for f in filas),
        "salio": sum(f["salio"] for f in filas),
        "cuentas": filas,
        "_movs": movs,
        "_cuentas": {c.id: c for c in cuentas},
    }, None


class CuentasExtractoView(APIView):
    """GET /api/config/cuentas-extracto/?desde&hasta&tienda_id|empresa&cuenta_id
    Sin cuenta_id: el resumen de todas. Con cuenta_id: también sus
    movimientos del período."""
    permission_classes = [EsAdmin]

    def get(self, request):
        datos, err = _datos(request)
        if err:
            return err
        movs = datos.pop("_movs")
        datos.pop("_cuentas")
        cid = request.query_params.get("cuenta_id")
        if cid:
            if not str(cid).isdigit() or not any(f["id"] == int(cid) for f in datos["cuentas"]):
                return Response({"error": "Cuenta no encontrada."}, status=404)
            datos["cuenta_id"] = int(cid)
            datos["movimientos"] = [_mov_json(m) for m in movs.get(int(cid), [])]
        return Response(datos)


class SaldoCuentaView(APIView):
    """GET  /api/config/cuentas-saldo/<cuenta_id>/  historial de saldos.
    POST /api/config/cuentas-saldo/<cuenta_id>/  {fecha, monto, nota}."""
    permission_classes = [EsAdmin]

    def _cuenta(self, request, cuenta_id):
        qs = CuentaBancaria.objects.all()
        if not es_superadmin(request):
            qs = qs.filter(empresa=get_empresa(request))
        return qs.filter(pk=cuenta_id).first()

    def get(self, request, cuenta_id):
        c = self._cuenta(request, cuenta_id)
        if c is None:
            return Response({"error": "Cuenta no encontrada."}, status=404)
        return Response([_saldo_json(s) for s in
                         c.saldos.select_related("creado_por").order_by("-fecha", "-created_at")])

    def post(self, request, cuenta_id):
        c = self._cuenta(request, cuenta_id)
        if c is None:
            return Response({"error": "Cuenta no encontrada."}, status=404)
        try:
            fecha = _fecha(request.data.get("fecha"), "fecha")
        except ValueError as e:
            return Response({"error": str(e)}, status=400)
        if fecha > timezone.localdate():
            return Response({"error": "La fecha no puede ser después de hoy."}, status=400)
        try:
            monto = Decimal(str(request.data.get("monto")))
        except (InvalidOperation, TypeError):
            return Response({"error": "Escribe cuánto tenía la cuenta."}, status=400)
        if not monto.is_finite() or monto < 0:
            return Response({"error": "El saldo no puede ser negativo."}, status=400)
        if monto > Decimal("999999999999"):
            return Response({"error": "El saldo es demasiado grande."}, status=400)
        nota = str(request.data.get("nota") or "").strip()[:200]
        s = SaldoCuenta.objects.create(cuenta=c, fecha=fecha, monto=monto.quantize(Decimal("1")),
                                       nota=nota, creado_por=request.user)
        return Response(_saldo_json(s), status=201)


def _texto(v):
    """Un texto que empieza con '=' se volvería fórmula y dañaría el archivo."""
    if isinstance(v, str) and v[:1] in ("=", "+", "-", "@"):
        return "'" + v
    return v


class CuentasExportarView(APIView):
    """GET /api/config/cuentas-extracto/exportar/ (mismos filtros).
    Hoja Resumen y una hoja con el extracto de cada cuenta que se movió."""
    permission_classes = [EsAdmin]

    def get(self, request):
        import openpyxl
        from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
        from openpyxl.utils import get_column_letter

        datos, err = _datos(request)
        if err:
            return err
        movs = datos["_movs"]
        verde, verde_claro, gris_claro = "006C49", "E8F5EE", "F1F3F5"
        thin = Side(style="thin", color="D0D4D8")
        borde = Border(left=thin, right=thin, top=thin, bottom=thin)
        f_tit = Font(name="Calibri", bold=True, size=14, color="FFFFFF")
        f_head = Font(name="Calibri", bold=True, size=10)
        f_norm = Font(name="Calibri", size=10)
        f_verde = Font(name="Calibri", bold=True, size=10, color="006C49")
        f_rojo = Font(name="Calibri", bold=True, size=10, color="BE123C")
        fill = lambda c: PatternFill("solid", fgColor=c)
        plata = '"$"#,##0;-"$"#,##0'
        quien = f"{request.user.nombre} {request.user.apellido}".strip()
        ahora = timezone.localtime().strftime("%d/%m/%Y %I:%M %p")
        titulo = f"Cuentas · {datos['desde']} al {datos['hasta']}"
        info = f"Generado el {ahora} por {quien}"

        def encabezado(ws, cols, tit):
            ult = get_column_letter(len(cols))
            ws.merge_cells(f"A1:{ult}1")
            ws["A1"] = _texto(tit)
            ws["A1"].font, ws["A1"].fill = f_tit, fill(verde)
            ws.row_dimensions[1].height = 26
            ws.merge_cells(f"A2:{ult}2")
            ws["A2"] = info
            ws["A2"].font = Font(name="Calibri", size=9, color="45464D")
            for i, (nombre, ancho) in enumerate(cols, 1):
                c = ws.cell(row=4, column=i, value=nombre)
                c.font, c.fill, c.border = f_head, fill(verde_claro), borde
                c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
                ws.column_dimensions[get_column_letter(i)].width = ancho
            ws.freeze_panes = "A5"
            ws.auto_filter.ref = f"A4:{ult}4"

        def celda(ws, fila, col, v, *, num=False, font=None, color=None):
            c = ws.cell(row=fila, column=col, value=_texto(v))
            c.border = borde
            c.font = font or f_norm
            if num and isinstance(v, (int, float)):
                c.number_format = plata
                c.alignment = Alignment(horizontal="right")
            if color:
                c.fill = fill(color)
            return c

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Resumen"
        encabezado(ws, [("Cuenta", 30), ("Tipo", 18), ("Tienda", 20), ("Saldo inicial", 16),
                        ("Del día", 12), ("Había al empezar", 16), ("Entró", 14),
                        ("Salió", 14), ("Debería haber", 16), ("Movimientos", 12)], titulo)
        n = 5
        for f in datos["cuentas"]:
            s = f["saldo_inicial"]
            color = gris_claro if s is None else None
            celda(ws, n, 1, f["nombre"] + (f" · {f['numero']}" if f["numero"] else ""), color=color)
            celda(ws, n, 2, f["tipo_display"], color=color)
            celda(ws, n, 3, f["tienda"] or "Todas", color=color)
            celda(ws, n, 4, s["monto"] if s else "Sin saldo inicial", num=True, color=color)
            celda(ws, n, 5, s["fecha"] if s else "—", color=color)
            celda(ws, n, 6, f["habia"] if f["habia"] is not None else "—", num=True, color=color)
            celda(ws, n, 7, f["entro"], num=True, font=f_verde, color=color)
            celda(ws, n, 8, -f["salio"], num=True, font=f_rojo, color=color)
            celda(ws, n, 9, f["deberia"] if f["deberia"] is not None else "—", num=True,
                  font=f_head, color=color)
            celda(ws, n, 10, f["movimientos"], color=color)
            n += 1
        ws.cell(row=n + 1, column=1, value=(
            "Debería haber = saldo inicial + lo que entró − lo que salió desde ese día. "
            "Las cuentas sin saldo inicial no tienen cuánto debería haber.")).font = Font(
            name="Calibri", size=9, italic=True, color="45464D")

        usados = {"Resumen"}
        for f in datos["cuentas"]:
            lista = movs.get(f["id"], [])
            if not lista and f["habia"] is None:
                continue
            nombre = "".join(ch for ch in f["nombre"] if ch not in '[]:*?/\\')[:28].strip() or "Cuenta"
            base, k = nombre, 2
            while nombre in usados:
                nombre = f"{base[:25]} {k}"
                k += 1
            usados.add(nombre)
            ws = wb.create_sheet(nombre)
            encabezado(ws, [("Fecha", 18), ("Qué fue", 30), ("Referencia", 16), ("Detalle", 34),
                            ("Tienda", 18), ("Quién", 20), ("Entró", 14), ("Salió", 14),
                            ("Saldo", 16)], f"{f['nombre']} · {datos['desde']} al {datos['hasta']}")
            n = 5
            if f["habia"] is not None:
                celda(ws, n, 1, datos["desde"], color=gris_claro)
                celda(ws, n, 2, "Había al empezar", font=f_head, color=gris_claro)
                for col in range(3, 9):
                    celda(ws, n, col, "", color=gris_claro)
                celda(ws, n, 9, f["habia"], num=True, font=f_head, color=gris_claro)
                n += 1
            for m in lista:
                monto = float(m["monto"])
                celda(ws, n, 1, timezone.localtime(m["fecha"]).strftime("%Y-%m-%d %H:%M"))
                celda(ws, n, 2, m["titulo"])
                celda(ws, n, 3, m["referencia"])
                celda(ws, n, 4, m["detalle"])
                celda(ws, n, 5, m["tienda"])
                celda(ws, n, 6, m["empleado"])
                celda(ws, n, 7, monto if monto > 0 else "", num=True, font=f_verde)
                celda(ws, n, 8, -monto if monto < 0 else "", num=True, font=f_rojo)
                celda(ws, n, 9, float(m["saldo"]) if m.get("saldo") is not None else "", num=True)
                n += 1
            if not lista:
                ws.cell(row=n, column=1, value="Sin movimientos en el período.").font = f_norm

        buf = BytesIO()
        wb.save(buf)
        resp = HttpResponse(
            buf.getvalue(),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        resp["Content-Disposition"] = (
            f'attachment; filename="cuentas_{datos["desde"]}_{datos["hasta"]}.xlsx"')
        return resp
