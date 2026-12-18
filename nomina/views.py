"""Nómina por quincenas, liquidación de salida y documentos del trabajador.

Solo admin y superadmin. Todo queda dentro de la empresa del usuario; el
superadmin trabaja sobre la empresa de la tienda que manda.
"""
import calendar
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.db.models import Max, Sum
from django.http import HttpResponse
from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from configuracion.models import CuentaBancaria
from contabilidad.models import Gasto
from core.permissions import EsAdmin, es_superadmin, get_empresa
from empresas.models import Empresa
from tiendas.models import Tienda

from . import calculos as C
from .models import (
    ArchivoDocumento, DocumentoTrabajador, LineaQuincena, LiquidacionSalida,
    PagoNomina, Quincena, Trabajador, ValoresNomina, TIPOS_DOCUMENTO, FIRMAS,
    CONTRATOS,
)

MESES = ["", "enero", "febrero", "marzo", "abril", "mayo", "junio", "julio",
         "agosto", "septiembre", "octubre", "noviembre", "diciembre"]
MAX_ARCHIVO_MB = 8
TIPOS_ARCHIVO = {"image/jpeg", "image/png", "image/webp", "application/pdf"}


# ── Ayudas ────────────────────────────────────────────────────

def _num(valor, campo, *, minimo=0, maximo=None, entero=False, medio=False):
    try:
        n = Decimal(str(valor).strip().replace(",", "."))
    except (InvalidOperation, AttributeError):
        raise ValidationError({campo: "Escribe solo números."})
    if not n.is_finite():
        raise ValidationError({campo: "Escribe solo números."})
    if n < minimo:
        raise ValidationError({campo: "No puede ser negativo." if minimo == 0
                               else f"Debe ser mayor o igual a {minimo}."})
    if maximo is not None and n > maximo:
        raise ValidationError({campo: f"No puede ser mayor a {maximo}."})
    if entero and n != n.to_integral_value():
        raise ValidationError({campo: "Escribe un número entero."})
    if medio and (n * 2) != (n * 2).to_integral_value():
        raise ValidationError({campo: "Los días van de medio en medio (ej. 14,5)."})
    return n


def _fecha(valor, campo, *, requerido=True):
    if not valor:
        if requerido:
            raise ValidationError({campo: "Elige la fecha."})
        return None
    try:
        return date.fromisoformat(str(valor)[:10])
    except ValueError:
        raise ValidationError({campo: "Fecha no válida."})


def _tienda(request, tienda_id):
    if not tienda_id or not str(tienda_id).isdigit():
        raise ValidationError({"tienda_id": "Elige la tienda."})
    t = Tienda.objects.filter(pk=tienda_id).first()
    if t is None:
        raise NotFound("La tienda no existe.")
    if not es_superadmin(request) and t.empresa_id != get_empresa(request).id:
        raise PermissionDenied("Esa tienda no es de tu empresa.")
    return t


def _empresa(request):
    """Empresa del usuario; el superadmin la manda (?empresa= o ?tienda_id=)."""
    if not es_superadmin(request):
        return get_empresa(request)
    def dato(k):
        v = request.query_params.get(k)
        if v is None and hasattr(request.data, "get"):
            v = request.data.get(k)
        return str(v or "")
    if dato("empresa").isdigit():
        e = Empresa.objects.filter(pk=dato("empresa")).first()
        if e:
            return e
    if dato("tienda_id").isdigit():
        return _tienda(request, dato("tienda_id")).empresa
    raise ValidationError({"empresa": "Elige la empresa o la tienda."})


def _trabajador(request, pk):
    qs = Trabajador.objects.select_related("tienda", "empresa")
    if not es_superadmin(request):
        qs = qs.filter(empresa=get_empresa(request))
    t = qs.filter(pk=pk).first()
    if t is None:
        raise NotFound("No se encontró la persona.")
    return t


def valores_de(empresa, anio):
    v = ValoresNomina.objects.filter(empresa=empresa, anio=anio).first()
    if v:
        return v
    sm, aux = C.VALORES_CONOCIDOS.get(anio) or C.VALORES_CONOCIDOS[max(C.VALORES_CONOCIDOS)]
    # Sin guardar: el admin los confirma en "Valores del año".
    return ValoresNomina(empresa=empresa, anio=anio, salario_minimo=Decimal(sm),
                         auxilio_transporte=Decimal(aux))


def _valores_json(v):
    return {
        "anio": v.anio, "salario_minimo": int(v.salario_minimo),
        "auxilio_transporte": int(v.auxilio_transporte), "arl_pct": float(v.arl_pct),
        "exonerado": v.exonerado, "redondear_mil": v.redondear_mil,
        "guardado": v.pk is not None,
    }


def _rango_quincena(anio, mes, numero):
    ultimo = calendar.monthrange(anio, mes)[1]
    return (date(anio, mes, 1), date(anio, mes, 15)) if numero == 1 else \
        (date(anio, mes, 16), date(anio, mes, ultimo))


def _texto_periodo(anio, mes, numero):
    ini, fin = _rango_quincena(anio, mes, numero)
    return f"{ini.day} al {fin.day} de {MESES[mes]} de {anio}"


def _siguiente_comprobante(empresa):
    a = LineaQuincena.objects.filter(quincena__empresa=empresa).aggregate(m=Max("comprobante"))["m"] or 0
    b = LiquidacionSalida.objects.filter(trabajador__empresa=empresa).aggregate(m=Max("comprobante"))["m"] or 0
    return max(a, b) + 1


def _ultimo_empleador(tienda):
    q = Quincena.objects.filter(tienda=tienda).exclude(empleador="").order_by("-anio", "-mes", "-numero").first()
    return q.empleador if q else ""


def trabajador_json(t):
    return {
        "id": t.id, "tienda": t.tienda_id, "tienda_nombre": t.tienda.nombre,
        "nombres": t.nombres, "cedula": t.cedula, "cargo": t.cargo, "tipo": t.tipo,
        "tipo_contrato": t.tipo_contrato,
        "fecha_ingreso": t.fecha_ingreso, "fecha_fin_contrato": t.fecha_fin_contrato,
        "valor_dia": float(t.valor_dia), "gana_minimo": t.gana_minimo,
        "recibe_auxilio": t.recibe_auxilio, "cuenta_pago": t.cuenta_pago,
        "vacaciones_tomadas": float(t.vacaciones_tomadas),
        "prima_pagada_hasta": t.prima_pagada_hasta,
        "activo": t.activo, "fecha_retiro": t.fecha_retiro,
    }


def pago_json(p):
    return {
        "id": p.id, "fecha": p.fecha, "metodo_pago": p.metodo_pago,
        "cuenta_bancaria": p.cuenta_bancaria_id,
        "cuenta_nombre": p.cuenta_bancaria.nombre if p.cuenta_bancaria else None,
        "valor": p.valor,
    }


def linea_json(l):
    pagos = list(l.pagos.select_related("cuenta_bancaria").all())
    return {
        "id": l.id, "trabajador": l.trabajador_id, "nombres": l.trabajador.nombres,
        "cedula": l.trabajador.cedula, "cargo": l.trabajador.cargo,
        "cuenta_pago": l.trabajador.cuenta_pago, "comprobante": l.comprobante,
        "tipo": l.tipo, "valor_dia": float(l.valor_dia), "gana_minimo": l.gana_minimo,
        "dias": float(l.dias), "fechas": l.fechas,
        "sueldo": l.sueldo, "auxilio": l.auxilio, "salud": l.salud, "pension": l.pension,
        "danos": l.danos, "adelantos": l.adelantos,
        "devengado": l.sueldo + l.auxilio,
        "deducido": l.salud + l.pension + l.danos + l.adelantos,
        "neto": l.neto, "pagar": l.pagar,
        "pagos": [pago_json(p) for p in pagos], "pagado": sum(p.valor for p in pagos),
        "guardada": True,
    }


def _crear_pago(request, *, tienda, valor, datos, beneficiario, periodo, linea=None,
                liquidacion=None, salario=None):
    metodo = str(datos.get("metodo_pago") or "efectivo")
    if metodo not in ("efectivo", "transferencia"):
        raise ValidationError({"metodo_pago": "Elige efectivo o transferencia."})
    cuenta = None
    if metodo == "transferencia":
        cid = datos.get("cuenta_bancaria")
        if not str(cid or "").isdigit():
            raise ValidationError({"cuenta_bancaria": "Elige de qué cuenta salió."})
        cuenta = CuentaBancaria.objects.filter(pk=cid, empresa_id=tienda.empresa_id).first()
        if cuenta is None or (cuenta.tienda_id and cuenta.tienda_id != tienda.id):
            raise ValidationError({"cuenta_bancaria": "Esa cuenta no es de esta tienda."})
    fecha = _fecha(datos.get("fecha"), "fecha", requerido=False) or timezone.localdate()
    gasto = Gasto.objects.create(
        tienda=tienda, empleado=request.user, categoria="Nómina",
        descripcion=f"{periodo} · {beneficiario}", monto=Decimal(valor),
        metodo_pago=metodo, cuenta_bancaria=cuenta, visibilidad="solo_admin",
        tipo_gasto="fijo", fecha=fecha, beneficiario_nombre=beneficiario[:120],
        periodo=periodo[:60], salario=salario,
    )
    return PagoNomina.objects.create(
        linea=linea, liquidacion=liquidacion, fecha=fecha, metodo_pago=metodo,
        cuenta_bancaria=cuenta, valor=valor, gasto=gasto, creado_por=request.user)


# ── Valores del año ───────────────────────────────────────────

class ValoresView(APIView):
    permission_classes = [EsAdmin]

    def get(self, request):
        anio = request.query_params.get("anio") or timezone.localdate().year
        anio = int(_num(anio, "anio", minimo=2000, maximo=2100, entero=True))
        return Response(_valores_json(valores_de(_empresa(request), anio)))

    def put(self, request):
        empresa = _empresa(request)
        d = request.data
        anio = int(_num(d.get("anio"), "anio", minimo=2000, maximo=2100, entero=True))
        sm = _num(d.get("salario_minimo"), "salario_minimo", minimo=1, entero=True)
        aux = _num(d.get("auxilio_transporte"), "auxilio_transporte", entero=True)
        arl = _num(d.get("arl_pct", "0.522"), "arl_pct", maximo=10)
        v, _ = ValoresNomina.objects.update_or_create(
            empresa=empresa, anio=anio,
            defaults=dict(salario_minimo=sm, auxilio_transporte=aux, arl_pct=arl,
                          exonerado=bool(d.get("exonerado", True)),
                          redondear_mil=bool(d.get("redondear_mil", True))))
        return Response(_valores_json(v))


# ── Trabajadores ──────────────────────────────────────────────

def _datos_trabajador(request, d, actual=None):
    r = {}
    if actual is None or "tienda" in d:
        r["tienda"] = _tienda(request, d.get("tienda"))
    if actual is None or "nombres" in d:
        nombres = " ".join(str(d.get("nombres") or "").split())
        if len(nombres) < 3:
            raise ValidationError({"nombres": "Escribe nombres y apellidos."})
        r["nombres"] = nombres[:120]
    for campo, largo in (("cedula", 20), ("cargo", 80), ("cuenta_pago", 80)):
        if campo in d:
            r[campo] = str(d.get(campo) or "").strip()[:largo]
    if "cedula" in r and r["cedula"] and not r["cedula"].replace(".", "").isdigit():
        raise ValidationError({"cedula": "La cédula lleva solo números."})
    if "cedula" in r:
        r["cedula"] = r["cedula"].replace(".", "")
    if "tipo" in d:
        if d["tipo"] not in ("nomina", "temporal"):
            raise ValidationError({"tipo": "Elige Nómina o Temporal."})
        r["tipo"] = d["tipo"]
    if "tipo_contrato" in d:
        if d["tipo_contrato"] not in dict(CONTRATOS):
            raise ValidationError({"tipo_contrato": "Tipo de contrato no válido."})
        r["tipo_contrato"] = d["tipo_contrato"]
    for campo in ("fecha_ingreso", "fecha_fin_contrato", "prima_pagada_hasta"):
        if campo in d:
            r[campo] = _fecha(d.get(campo), campo, requerido=False)
    if "valor_dia" in d:
        r["valor_dia"] = _num(d.get("valor_dia") or 0, "valor_dia")
    if "vacaciones_tomadas" in d:
        r["vacaciones_tomadas"] = _num(d.get("vacaciones_tomadas") or 0, "vacaciones_tomadas", maximo=999)
    for campo in ("gana_minimo", "recibe_auxilio"):
        if campo in d:
            r[campo] = str(d.get(campo)).lower() in ("1", "true", "si", "sí")
    return r


class TrabajadoresView(APIView):
    permission_classes = [EsAdmin]

    def get(self, request):
        qs = Trabajador.objects.select_related("tienda")
        if es_superadmin(request):
            if str(request.query_params.get("empresa", "")).isdigit():
                qs = qs.filter(empresa_id=request.query_params["empresa"])
        else:
            qs = qs.filter(empresa=get_empresa(request))
        tienda_id = request.query_params.get("tienda_id")
        if tienda_id and str(tienda_id).isdigit():
            qs = qs.filter(tienda_id=tienda_id)
        estado = request.query_params.get("estado", "activos")
        if estado == "activos":
            qs = qs.filter(activo=True)
        elif estado == "retirados":
            qs = qs.filter(activo=False)
        return Response([trabajador_json(t) for t in qs])

    def post(self, request):
        datos = _datos_trabajador(request, request.data)
        if datos.get("cedula") and Trabajador.objects.filter(
                empresa=datos["tienda"].empresa, cedula=datos["cedula"], activo=True).exists():
            raise ValidationError({"cedula": "Ya hay una persona activa con esa cédula."})
        t = Trabajador.objects.create(empresa=datos["tienda"].empresa, **datos)
        return Response(trabajador_json(t), status=201)


class TrabajadorDetalleView(APIView):
    permission_classes = [EsAdmin]

    def get(self, request, pk):
        return Response(trabajador_json(_trabajador(request, pk)))

    def patch(self, request, pk):
        t = _trabajador(request, pk)
        datos = _datos_trabajador(request, request.data, actual=t)
        if "tienda" in datos and datos["tienda"].empresa_id != t.empresa_id:
            raise ValidationError({"tienda": "La tienda debe ser de la misma empresa."})
        for k, v in datos.items():
            setattr(t, k, v)
        t.save()
        return Response(trabajador_json(t))

    def delete(self, request, pk):
        t = _trabajador(request, pk)
        if t.lineas.exists() or hasattr(t, "liquidacion"):
            raise ValidationError(
                "Ya tiene pagos registrados; no se borra. Si se fue, hazle la liquidación de salida.")
        t.delete()
        return Response(status=204)


# ── Quincena ──────────────────────────────────────────────────

class QuincenaView(APIView):
    """GET: la quincena guardada o el borrador con las personas activas.
    POST: guarda (o actualiza) la quincena; el servidor hace las cuentas."""
    permission_classes = [EsAdmin]

    def _params(self, d):
        anio = int(_num(d.get("anio"), "anio", minimo=2000, maximo=2100, entero=True))
        mes = int(_num(d.get("mes"), "mes", minimo=1, maximo=12, entero=True))
        numero = int(_num(d.get("numero"), "numero", minimo=1, maximo=2, entero=True))
        return anio, mes, numero

    def _respuesta(self, tienda, anio, mes, numero):
        q = Quincena.objects.filter(tienda=tienda, anio=anio, mes=mes, numero=numero).first()
        ini, fin = _rango_quincena(anio, mes, numero)
        if q:
            valores = {"salario_minimo": int(q.salario_minimo),
                       "auxilio_transporte": int(q.auxilio_transporte)}
        else:
            v = valores_de(tienda.empresa, anio)
            valores = {"salario_minimo": int(v.salario_minimo),
                       "auxilio_transporte": int(v.auxilio_transporte)}
        v_anio = valores_de(tienda.empresa, anio)
        filas, con_linea = [], set()
        if q:
            for l in q.lineas.select_related("trabajador").order_by("trabajador__nombres"):
                filas.append(linea_json(l))
                con_linea.add(l.trabajador_id)
        activos = Trabajador.objects.filter(tienda=tienda, activo=True).exclude(id__in=con_linea)
        for t in activos:
            if t.fecha_ingreso and t.fecha_ingreso > fin:
                continue
            filas.append({
                "id": None, "trabajador": t.id, "nombres": t.nombres, "cedula": t.cedula,
                "cargo": t.cargo, "cuenta_pago": t.cuenta_pago, "comprobante": None,
                "tipo": t.tipo, "valor_dia": float(t.valor_dia), "gana_minimo": t.gana_minimo,
                "dias": 0, "fechas": "", "pagos": [], "pagado": 0, "guardada": False,
            })
        filas.sort(key=lambda f: (f["tipo"] != "nomina", f["nombres"]))
        return {
            "id": q.id if q else None, "tienda": tienda.id, "tienda_nombre": tienda.nombre,
            "ciudad": tienda.ciudad, "anio": anio, "mes": mes, "numero": numero,
            "desde": ini, "hasta": fin, "periodo": _texto_periodo(anio, mes, numero),
            "empleador": q.empleador if q else _ultimo_empleador(tienda),
            **valores, "redondear_mil": v_anio.redondear_mil,
            "valores_guardados": v_anio.pk is not None, "filas": filas,
        }

    def get(self, request):
        tienda = _tienda(request, request.query_params.get("tienda_id"))
        anio, mes, numero = self._params(request.query_params)
        return Response(self._respuesta(tienda, anio, mes, numero))

    @transaction.atomic
    def post(self, request):
        d = request.data
        tienda = _tienda(request, d.get("tienda_id"))
        anio, mes, numero = self._params(d)
        lineas = d.get("lineas")
        if not isinstance(lineas, list):
            raise ValidationError({"lineas": "Faltan las personas."})
        v = valores_de(tienda.empresa, anio)
        q = Quincena.objects.select_for_update().filter(
            tienda=tienda, anio=anio, mes=mes, numero=numero).first()
        empleador = " ".join(str(d.get("empleador") or "").split())[:120]
        if q is None:
            q = Quincena.objects.create(
                empresa=tienda.empresa, tienda=tienda, anio=anio, mes=mes, numero=numero,
                empleador=empleador, salario_minimo=v.salario_minimo,
                auxilio_transporte=v.auxilio_transporte, creado_por=request.user)
        else:
            q.empleador = empleador
            q.save(update_fields=["empleador", "updated_at"])
        existentes = {l.trabajador_id: l for l in q.lineas.all()}
        vistos = set()
        for i, item in enumerate(lineas):
            if not isinstance(item, dict) or not str(item.get("trabajador", "")).isdigit():
                raise ValidationError({"lineas": f"Fila {i + 1}: falta la persona."})
            t = Trabajador.objects.filter(pk=item["trabajador"], tienda=tienda).first()
            if t is None:
                raise ValidationError({"lineas": f"Fila {i + 1}: esa persona no es de esta tienda."})
            if t.id in vistos:
                raise ValidationError({"lineas": f"{t.nombres} está repetida."})
            vistos.add(t.id)
            nombre = t.nombres
            tipo = item.get("tipo") or t.tipo
            if tipo not in ("nomina", "temporal"):
                raise ValidationError({"lineas": f"{nombre}: elige Nómina o Temporal."})
            dias = _num(item.get("dias") or 0, f"{nombre}: días", maximo=16, medio=True)
            gana_minimo = tipo == "nomina" and bool(item.get("gana_minimo"))
            valor_dia = _num(item.get("valor_dia") or 0, f"{nombre}: valor del día")
            if gana_minimo:
                valor_dia = (q.salario_minimo / 30).quantize(Decimal("0.01"))
            danos = _num(item.get("danos") or 0, f"{nombre}: robos/daños", entero=True)
            adelantos = _num(item.get("adelantos") or 0, f"{nombre}: adelantos", entero=True)
            previa = existentes.get(t.id)
            if dias == 0:
                if previa is not None:
                    if previa.pagos.exists():
                        raise ValidationError({"lineas": f"{nombre} ya tiene pagos en esta quincena; "
                                               "borra los pagos antes de quitarle los días."})
                    previa.delete()
                continue
            if valor_dia <= 0:
                raise ValidationError({"lineas": f"{nombre}: escribe el valor del día."})
            r = C.liquidar_linea(
                tipo=tipo, valor_dia=valor_dia, dias=dias, gana_minimo=gana_minimo,
                recibe_auxilio=t.recibe_auxilio, salario_minimo=q.salario_minimo,
                auxilio_transporte=q.auxilio_transporte, danos=danos, adelantos=adelantos,
                redondear_mil=v.redondear_mil)
            if r["neto"] < 0:
                raise ValidationError({"lineas": f"{nombre}: los descuentos superan lo que ganó."})
            campos = dict(tipo=tipo, valor_dia=valor_dia, gana_minimo=gana_minimo, dias=dias,
                          fechas=str(item.get("fechas") or "")[:200],
                          sueldo=r["sueldo"], auxilio=r["auxilio"], salud=r["salud"],
                          pension=r["pension"], danos=r["danos"], adelantos=r["adelantos"],
                          neto=r["neto"], pagar=r["pagar"])
            if previa is None:
                LineaQuincena.objects.create(quincena=q, trabajador=t,
                                             comprobante=_siguiente_comprobante(tienda.empresa), **campos)
            else:
                pagado = previa.pagos.aggregate(s=Sum("valor"))["s"] or 0
                if r["pagar"] < pagado:
                    raise ValidationError({"lineas": f"{nombre}: ya se le pagaron {pagado:,} y el nuevo "
                                           "total es menor. Borra un pago primero.".replace(",", ".")})
                for k, val in campos.items():
                    setattr(previa, k, val)
                previa.save()
            # Lo que se escribió queda para la próxima quincena.
            t.tipo = tipo
            t.gana_minimo = gana_minimo
            if not gana_minimo:
                t.valor_dia = valor_dia
            t.save(update_fields=["tipo", "gana_minimo", "valor_dia"])
        if not q.lineas.exists():
            q.delete()
        return Response(self._respuesta(tienda, anio, mes, numero))


class PagosLineaView(APIView):
    permission_classes = [EsAdmin]

    @transaction.atomic
    def post(self, request, pk):
        qs = LineaQuincena.objects.select_for_update().select_related(
            "quincena__tienda", "trabajador")
        if not es_superadmin(request):
            qs = qs.filter(quincena__empresa=get_empresa(request))
        l = qs.filter(pk=pk).first()
        if l is None:
            raise NotFound("No se encontró esa línea de la quincena.")
        valor = int(_num(request.data.get("valor"), "valor", minimo=1, entero=True))
        pagado = l.pagos.aggregate(s=Sum("valor"))["s"] or 0
        if pagado + valor > l.pagar:
            falta = l.pagar - pagado
            raise ValidationError({"valor": "Ya se le pagó todo." if falta <= 0 else
                                   f"Solo falta pagarle {falta:,}.".replace(",", ".")})
        q = l.quincena
        _crear_pago(request, tienda=q.tienda, valor=valor, datos=request.data,
                    beneficiario=l.trabajador.nombres,
                    periodo=f"{'1.ª' if q.numero == 1 else '2.ª'} quincena {MESES[q.mes][:3]} {q.anio}",
                    linea=l, salario=Decimal(l.sueldo))
        return Response(linea_json(l), status=201)


class PagoDetalleView(APIView):
    permission_classes = [EsAdmin]

    @transaction.atomic
    def delete(self, request, pk):
        qs = PagoNomina.objects.select_related("gasto")
        p = qs.filter(pk=pk).first()
        if p is None:
            raise NotFound("No se encontró el pago.")
        empresa_id = (p.linea.quincena.empresa_id if p.linea_id
                      else p.liquidacion.trabajador.empresa_id)
        if not es_superadmin(request) and empresa_id != get_empresa(request).id:
            raise NotFound("No se encontró el pago.")
        if p.gasto:
            p.gasto.delete()
        p.delete()
        return Response(status=204)


# ── Mes completo ──────────────────────────────────────────────

class MesView(APIView):
    permission_classes = [EsAdmin]

    def get(self, request):
        anio = int(_num(request.query_params.get("anio"), "anio", minimo=2000, maximo=2100, entero=True))
        mes = int(_num(request.query_params.get("mes"), "mes", minimo=1, maximo=12, entero=True))
        tienda_id = request.query_params.get("tienda_id")
        if tienda_id:
            tienda = _tienda(request, tienda_id)
            empresa = tienda.empresa
            lineas = LineaQuincena.objects.filter(quincena__tienda=tienda)
        else:
            empresa = _empresa(request)
            lineas = LineaQuincena.objects.filter(quincena__empresa=empresa)
        lineas = lineas.filter(quincena__anio=anio, quincena__mes=mes).select_related(
            "trabajador", "quincena__tienda").prefetch_related("pagos").order_by("trabajador__nombres")
        v = valores_de(empresa, anio)
        personas = {}
        for l in lineas:
            p = personas.setdefault(l.trabajador_id, {
                "trabajador": l.trabajador_id, "nombres": l.trabajador.nombres,
                "cedula": l.trabajador.cedula, "tipo": l.tipo,
                "tienda_nombre": l.quincena.tienda.nombre, "q1": None, "q2": None,
                "dias": 0.0, "sueldo": 0, "auxilio": 0, "salud": 0, "pension": 0,
                "danos": 0, "adelantos": 0, "neto": 0, "pagar": 0, "pagado": 0})
            if l.tipo == "nomina":
                p["tipo"] = "nomina"
            pagado = sum(x.valor for x in l.pagos.all())
            p[f"q{l.quincena.numero}"] = {"dias": float(l.dias), "pagar": l.pagar, "pagado": pagado}
            p["dias"] += float(l.dias)
            for k in ("sueldo", "auxilio", "salud", "pension", "danos", "adelantos", "neto", "pagar"):
                p[k] += getattr(l, k)
            p["pagado"] += pagado
        filas = []
        tot = {k: 0 for k in ("sueldo", "auxilio", "devengado", "salud", "pension", "danos",
                              "adelantos", "neto", "pagar", "pagado", "aportes", "provisiones",
                              "costo")}
        for p in personas.values():
            p["devengado"] = p["sueldo"] + p["auxilio"]
            p["deducido"] = p["salud"] + p["pension"] + p["danos"] + p["adelantos"]
            if p["tipo"] == "nomina":
                c = C.costo_empleador(sueldo=p["sueldo"], auxilio=p["auxilio"],
                                      exonerado=v.exonerado, arl_pct=v.arl_pct)
            else:
                c = {"aportes": 0, "provisiones": 0}
            p["costo_detalle"] = c
            # Lo que sale de la empresa: lo pagado + lo retenido (va a la PILA)
            # + aportes y provisiones.
            p["costo"] = p["pagar"] + p["salud"] + p["pension"] + c["aportes"] + c["provisiones"]
            for k in tot:
                if k in ("aportes", "provisiones"):
                    tot[k] += c[k]
                else:
                    tot[k] += p[k]
            filas.append(p)
        tot["redondeo"] = tot["pagar"] - tot["neto"]
        return Response({"anio": anio, "mes": mes, "valores": _valores_json(v),
                         "personas": filas, "totales": tot})


# ── Liquidación de salida ─────────────────────────────────────

def liquidacion_json(lq):
    pagos = list(lq.pagos.select_related("cuenta_bancaria").all())
    t = lq.trabajador
    return {
        "id": lq.id, "trabajador": trabajador_json(t), "comprobante": lq.comprobante,
        "empleador": lq.empleador, "fecha_retiro": lq.fecha_retiro, "motivo": lq.motivo,
        "motivo_texto": C.MOTIVOS_SALIDA.get(lq.motivo, lq.motivo),
        "tipo_contrato": lq.tipo_contrato, "mensual": int(lq.mensual),
        "detalle": lq.detalle, "neto": lq.neto, "pagar": lq.pagar,
        "anexos": [documento_json(d) for d in lq.anexos.all()],
        "pagos": [pago_json(p) for p in pagos], "pagado": sum(p.valor for p in pagos),
        "tienda_nombre": t.tienda.nombre, "ciudad": t.tienda.ciudad,
        "created_at": timezone.localtime(lq.created_at),
    }


class SalidaView(APIView):
    """POST con guardar=false: solo calcula. Con guardar=true: guarda y
    deja a la persona como retirada."""
    permission_classes = [EsAdmin]

    def get(self, request, pk):
        t = _trabajador(request, pk)
        lq = getattr(t, "liquidacion", None)
        if lq is None:
            raise NotFound("Esta persona no tiene liquidación de salida.")
        return Response(liquidacion_json(lq))

    def _calcular(self, t, d):
        if t.tipo != "nomina":
            raise ValidationError("A los temporales no se les hace liquidación: "
                                  "págales los días pendientes en la quincena.")
        if not t.fecha_ingreso:
            raise ValidationError({"fecha_ingreso": "Primero escribe la fecha de ingreso de la persona."})
        retiro = _fecha(d.get("fecha_retiro"), "fecha_retiro")
        if retiro < t.fecha_ingreso:
            raise ValidationError({"fecha_retiro": "La fecha de retiro es antes de la de ingreso."})
        motivo = d.get("motivo")
        if motivo not in C.MOTIVOS_SALIDA:
            raise ValidationError({"motivo": "Elige el motivo de la salida."})
        v = valores_de(t.empresa, retiro.year)
        mensual = v.salario_minimo if t.gana_minimo else t.valor_dia * 30
        if mensual <= 0:
            raise ValidationError({"valor_dia": "La persona no tiene valor del día."})
        # Días sin pagar: desde el día siguiente a la última quincena pagada.
        ultima = LineaQuincena.objects.filter(trabajador=t).select_related("quincena").order_by(
            "-quincena__anio", "-quincena__mes", "-quincena__numero").first()
        if ultima:
            fin = _rango_quincena(ultima.quincena.anio, ultima.quincena.mes, ultima.quincena.numero)[1]
            pend_def = C.dias360(fin + timedelta(days=1), retiro)
        else:
            ini = date(retiro.year, retiro.month, 1 if retiro.day <= 15 else 16)
            pend_def = C.dias360(max(ini, t.fecha_ingreso), retiro)
        pendientes = d.get("dias_pendientes")
        pendientes = _num(pendientes, "dias_pendientes", maximo=60, medio=True) \
            if pendientes not in (None, "") else Decimal(pend_def)
        prima_desde = _fecha(d.get("prima_desde"), "prima_desde", requerido=False)
        if prima_desde is None and t.prima_pagada_hasta:
            prima_desde = t.prima_pagada_hasta + timedelta(days=1)
        vac = d.get("vacaciones_tomadas")
        vac = _num(vac, "vacaciones_tomadas", maximo=999) if vac not in (None, "") else t.vacaciones_tomadas
        r = C.liquidar_salida(
            fecha_ingreso=t.fecha_ingreso, fecha_retiro=retiro, motivo=motivo,
            tipo_contrato=d.get("tipo_contrato") or t.tipo_contrato, mensual=mensual,
            salario_minimo=v.salario_minimo, auxilio_transporte=v.auxilio_transporte,
            recibe_auxilio=t.recibe_auxilio, dias_pendientes=pendientes,
            vacaciones_tomadas=vac, prima_desde=prima_desde,
            cesantias_desde=_fecha(d.get("cesantias_desde"), "cesantias_desde", requerido=False),
            fecha_fin_contrato=_fecha(d.get("fecha_fin_contrato"), "fecha_fin_contrato",
                                      requerido=False) or t.fecha_fin_contrato,
            otros_descuentos=_num(d.get("otros_descuentos") or 0, "otros_descuentos", entero=True),
            redondear_mil=v.redondear_mil)
        if r["neto"] < 0:
            raise ValidationError({"otros_descuentos": "Los descuentos superan la liquidación."})
        r.update({"fecha_retiro": retiro, "motivo": motivo,
                  "motivo_texto": C.MOTIVOS_SALIDA[motivo],
                  "tipo_contrato": d.get("tipo_contrato") or t.tipo_contrato,
                  "mensual": int(mensual), "vacaciones_tomadas": float(vac),
                  "fecha_ingreso": t.fecha_ingreso,
                  "ultima_quincena": (_rango_quincena(ultima.quincena.anio, ultima.quincena.mes,
                                                      ultima.quincena.numero)[1] if ultima else None),
                  "empleador": _ultimo_empleador(t.tienda)})
        return r

    @transaction.atomic
    def post(self, request, pk):
        t = _trabajador(request, pk)
        if hasattr(t, "liquidacion"):
            raise ValidationError("Esta persona ya tiene liquidación de salida.")
        r = self._calcular(t, request.data)
        if str(request.data.get("guardar", "")).lower() not in ("1", "true"):
            return Response(r)
        anexos = request.data.get("anexos") or []
        docs = list(DocumentoTrabajador.objects.filter(trabajador=t, id__in=[
            a for a in anexos if str(a).isdigit()]))
        detalle = {k: (str(v) if isinstance(v, date) else v) for k, v in r.items()}
        lq = LiquidacionSalida.objects.create(
            trabajador=t, comprobante=_siguiente_comprobante(t.empresa),
            empleador=" ".join(str(request.data.get("empleador") or r["empleador"]).split())[:120],
            fecha_retiro=r["fecha_retiro"], motivo=r["motivo"], tipo_contrato=r["tipo_contrato"],
            mensual=r["mensual"], dias_pendientes=Decimal(str(r["dias_pendientes"])),
            vacaciones_tomadas=Decimal(str(r["vacaciones_tomadas"])),
            prima_desde=r["prima_desde"], cesantias_desde=r["cesantias_desde"],
            detalle=detalle, neto=r["neto"], pagar=r["pagar"], creado_por=request.user)
        lq.anexos.set(docs)
        t.activo = False
        t.fecha_retiro = r["fecha_retiro"]
        t.save(update_fields=["activo", "fecha_retiro"])
        return Response(liquidacion_json(lq), status=201)

    @transaction.atomic
    def delete(self, request, pk):
        t = _trabajador(request, pk)
        lq = getattr(t, "liquidacion", None)
        if lq is None:
            raise NotFound("Esta persona no tiene liquidación de salida.")
        if lq.pagos.exists():
            raise ValidationError("La liquidación ya tiene pagos; bórralos primero.")
        lq.delete()
        t.activo = True
        t.fecha_retiro = None
        t.save(update_fields=["activo", "fecha_retiro"])
        return Response(status=204)


class PagosSalidaView(APIView):
    permission_classes = [EsAdmin]

    @transaction.atomic
    def post(self, request, pk):
        t = _trabajador(request, pk)
        lq = LiquidacionSalida.objects.select_for_update().filter(trabajador=t).first()
        if lq is None:
            raise NotFound("Esta persona no tiene liquidación de salida.")
        valor = int(_num(request.data.get("valor"), "valor", minimo=1, entero=True))
        pagado = lq.pagos.aggregate(s=Sum("valor"))["s"] or 0
        if pagado + valor > lq.pagar:
            falta = lq.pagar - pagado
            raise ValidationError({"valor": "Ya se le pagó todo." if falta <= 0 else
                                   f"Solo falta pagarle {falta:,}.".replace(",", ".")})
        _crear_pago(request, tienda=t.tienda, valor=valor, datos=request.data,
                    beneficiario=t.nombres, periodo="Liquidación de salida", liquidacion=lq,
                    salario=Decimal(lq.detalle.get("sueldo", 0)))
        return Response(liquidacion_json(lq), status=201)


# ── Documentos ────────────────────────────────────────────────

def documento_json(d):
    return {
        "id": d.id, "trabajador": d.trabajador_id, "tipo": d.tipo,
        "tipo_texto": dict(TIPOS_DOCUMENTO).get(d.tipo, d.tipo), "fecha": d.fecha,
        "detalle": d.detalle, "firma": d.firma, "testigos": d.testigos,
        "motivo": d.motivo, "hechos": d.hechos, "numero": d.numero,
        "asunto": d.asunto, "lugar": d.lugar, "cuerpo": d.cuerpo, "solicitudes": d.solicitudes,
        "archivos": [{"id": a.id, "nombre": a.nombre, "content_type": a.content_type,
                      "size_kb": a.size_kb} for a in d.archivos.all()],
    }


def _guardar_archivos(doc, archivos):
    for f in archivos:
        tipo = (f.content_type or "").lower()
        if tipo not in TIPOS_ARCHIVO:
            raise ValidationError({"archivos": f"{f.name}: sube una foto (JPG o PNG) o un PDF."})
        if f.size > MAX_ARCHIVO_MB * 1024 * 1024:
            raise ValidationError({"archivos": f"{f.name} pesa más de {MAX_ARCHIVO_MB} MB."})
        datos = f.read()
        ArchivoDocumento.objects.create(documento=doc, nombre=f.name[:150], content_type=tipo,
                                        contenido=datos, size_kb=max(1, len(datos) // 1024))


def _datos_documento(d, parcial=False):
    r = {}
    if not parcial or "tipo" in d:
        if d.get("tipo") not in dict(TIPOS_DOCUMENTO):
            raise ValidationError({"tipo": "Elige el tipo de documento."})
        r["tipo"] = d["tipo"]
    if not parcial or "fecha" in d:
        r["fecha"] = _fecha(d.get("fecha"), "fecha", requerido=False) or timezone.localdate()
    if "firma" in d:
        if d["firma"] not in dict(FIRMAS):
            raise ValidationError({"firma": "Estado de firma no válido."})
        r["firma"] = d["firma"]
    for campo, largo in (("detalle", 255), ("testigos", 200), ("motivo", 80),
                         ("asunto", 200), ("lugar", 150)):
        if campo in d:
            r[campo] = " ".join(str(d.get(campo) or "").split())[:largo]
    for campo, largo in (("hechos", 4000), ("cuerpo", 8000), ("solicitudes", 2000)):
        if campo in d:
            r[campo] = str(d.get(campo) or "").replace("\r\n", "\n").strip()[:largo]
    if r.get("firma") == "negado" and len([x for x in r.get("testigos", "").split(",") if x.strip()]) < 2:
        raise ValidationError({"testigos": "Si se negó a firmar, escribe los nombres de dos testigos."})
    return r


def _documento(request, pk):
    qs = DocumentoTrabajador.objects.select_related("trabajador")
    if not es_superadmin(request):
        qs = qs.filter(trabajador__empresa=get_empresa(request))
    d = qs.filter(pk=pk).first()
    if d is None:
        raise NotFound("No se encontró el documento.")
    return d


class DocumentosView(APIView):
    permission_classes = [EsAdmin]
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def get(self, request, pk):
        t = _trabajador(request, pk)
        return Response([documento_json(d) for d in t.documentos.prefetch_related("archivos")])

    @transaction.atomic
    def post(self, request, pk):
        t = _trabajador(request, pk)
        datos = _datos_documento(request.data)
        if datos["tipo"] == "memorando" and not datos.get("firma"):
            datos["firma"] = "pendiente"
        numero = 0
        if datos["tipo"] == "memorando":
            numero = (DocumentoTrabajador.objects.filter(
                trabajador__empresa=t.empresa, tipo="memorando").aggregate(m=Max("numero"))["m"] or 0) + 1
        doc = DocumentoTrabajador.objects.create(trabajador=t, numero=numero,
                                                 creado_por=request.user, **datos)
        _guardar_archivos(doc, request.FILES.getlist("archivos"))
        if not doc.archivos.exists() and not doc.hechos:
            raise ValidationError({"archivos": "Sube la foto o el PDF del documento."})
        return Response(documento_json(doc), status=201)


class DocumentoDetalleView(APIView):
    permission_classes = [EsAdmin]
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    @transaction.atomic
    def patch(self, request, pk):
        doc = _documento(request, pk)
        datos = _datos_documento(request.data, parcial=True)
        if "firma" in datos and datos["firma"] == "negado" and "testigos" not in datos \
                and len([x for x in doc.testigos.split(",") if x.strip()]) < 2:
            raise ValidationError({"testigos": "Si se negó a firmar, escribe los nombres de dos testigos."})
        for k, v in datos.items():
            setattr(doc, k, v)
        doc.save()
        _guardar_archivos(doc, request.FILES.getlist("archivos"))
        return Response(documento_json(doc))

    def delete(self, request, pk):
        doc = _documento(request, pk)
        if LiquidacionSalida.objects.filter(anexos=doc).exists():
            raise ValidationError("Este documento es anexo de una liquidación; no se borra.")
        doc.delete()
        return Response(status=204)


class ArchivoView(APIView):
    permission_classes = [EsAdmin]

    def _archivo(self, request, pk):
        qs = ArchivoDocumento.objects.select_related("documento__trabajador")
        if not es_superadmin(request):
            qs = qs.filter(documento__trabajador__empresa=get_empresa(request))
        a = qs.filter(pk=pk).first()
        if a is None:
            raise NotFound("No se encontró el archivo.")
        return a

    def get(self, request, pk):
        a = self._archivo(request, pk)
        r = HttpResponse(bytes(a.contenido), content_type=a.content_type)
        r["Content-Disposition"] = f'inline; filename="{a.nombre}"'
        return r

    def delete(self, request, pk):
        a = self._archivo(request, pk)
        doc = a.documento
        if doc.archivos.count() == 1 and not doc.hechos:
            raise ValidationError("Es el único archivo del documento; borra el documento completo.")
        a.delete()
        return Response(status=204)
