import zoneinfo
from decimal import Decimal

from django.db.models import Case, Count, DecimalField, F, Max, Min, Q, Sum, Value, When
from django.db.models.functions import Coalesce, TruncDate, TruncHour, TruncMonth
from django.http import HttpResponse
from django.utils import timezone
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from rest_framework import generics
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from caja.models import MovimientoCaja, SesionCaja, contar_pagos
from core.permissions import (
    EsAdmin, EsAdminOSupervisor, EsAdminSupervisorOCajero,
    es_superadmin, get_empresa, scope_qs,
)
from devoluciones.models import Devolucion, IMPACTO_VENTAS, REEMBOLSADO
from productos.models import MovimientoInventario
from ventas.metodos import lista_por_metodo, resumen_bonos_vendidos, separar_bonos, ventas_por_metodo
from ventas.models import DetalleVenta, PagoVenta, Venta

from .models import CATEGORIAS_SOLO_ADMIN, Gasto, clave_categoria
from .serializers import GastoSerializer

MESES = [
    "", "Enero", "Febrero", "Marzo", "Abril", "Mayo", "Junio",
    "Julio", "Agosto", "Septiembre", "Octubre", "Noviembre", "Diciembre",
]


# Zona horaria explícita para todos los TruncDate/TruncMonth.
# No depende del contexto de la conexión PostgreSQL ni de timezone.activate().
TZ = zoneinfo.ZoneInfo('America/Bogota')

MAX_DIAS_RANGO = 366


def _validar_rango(fecha_ini, fecha_fin):
    """Returns 400 Response if fechas are invalid, inverted, or exceed MAX_DIAS_RANGO."""
    from datetime import date as _date
    try:
        fi = _date.fromisoformat(str(fecha_ini))
        ff = _date.fromisoformat(str(fecha_fin))
    except (ValueError, TypeError):
        return Response({"error": "Fechas inválidas. Usa formato YYYY-MM-DD."}, status=400)
    if fi > ff:
        return Response(
            {"error": "fecha_ini no puede ser posterior a fecha_fin."}, status=400
        )
    if (ff - fi).days > MAX_DIAS_RANGO:
        return Response(
            {"error": f"El rango no puede superar {MAX_DIAS_RANGO} días."},
            status=400,
        )
    return None


def _cajas_abiertas(request, tienda_id, fecha_fin):
    """
    Devuelve lista de SesionCaja abiertas si fecha_fin >= hoy.
    Vacía para reportes históricos (datos ya cerrados, sin riesgo).
    Usado para bloquear exports y advertir en reportes JSON.
    """
    from datetime import date as _date
    today = timezone.localdate()
    try:
        fd = _date.fromisoformat(str(fecha_fin)) if fecha_fin else today
    except (ValueError, TypeError):
        return []
    if fd < today:
        return []

    qs = SesionCaja.objects.filter(estado="abierta").select_related("tienda", "empleado")
    if not es_superadmin(request):
        qs = qs.filter(tienda__empresa=get_empresa(request))
    if tienda_id:
        qs = qs.filter(tienda_id=tienda_id)

    return [
        {
            "sesion_id": s.id,
            "tienda":    s.tienda.nombre,
            "empleado":  f"{s.empleado.nombre} {s.empleado.apellido}" if s.empleado else "—",
            "desde":     timezone.localtime(s.fecha_apertura).strftime("%H:%M"),
        }
        for s in qs
    ]


# ── Gastos ────────────────────────────────────────────────────
class GastoListCreateView(generics.ListCreateAPIView):
    serializer_class = GastoSerializer

    def get_permissions(self):
        if self.request.method == 'POST':
            return [IsAuthenticated()]
        return [EsAdminSupervisorOCajero()]

    def get_queryset(self):
        qs = Gasto.objects.select_related("tienda", "empleado", "sesion_caja")
        qs = scope_qs(self.request, qs)

        user = self.request.user
        if user.rol == 'cajero':
            fecha = self.request.query_params.get("fecha") or str(timezone.localdate())
            return qs.filter(
                tienda_id=user.tienda_id,
                fecha=fecha,
                visibilidad='todos',
            ).order_by("-fecha", "-created_at")

        fecha_ini   = self.request.query_params.get("fecha_ini")
        fecha_fin   = self.request.query_params.get("fecha_fin")
        fecha       = self.request.query_params.get("fecha")
        tienda_id   = self.request.query_params.get("tienda_id")
        categoria   = self.request.query_params.get("categoria")
        visibilidad = self.request.query_params.get("visibilidad")

        if fecha_ini and fecha_fin:
            qs = qs.filter(fecha__gte=fecha_ini, fecha__lte=fecha_fin)
        elif fecha:
            qs = qs.filter(fecha=fecha)
        else:
            qs = qs.filter(fecha=timezone.localdate())

        # El supervisor no ve sueldos, arriendos ni servicios.
        if user.rol == 'supervisor':
            qs = qs.filter(visibilidad='todos')

        if tienda_id:   qs = qs.filter(tienda_id=tienda_id)
        if categoria:   qs = qs.filter(categoria__iexact=categoria)
        if visibilidad: qs = qs.filter(visibilidad=visibilidad)

        return qs.select_related("cuenta_bancaria", "pago_nomina").order_by("-fecha", "-created_at")

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context["request"] = self.request
        return context

    def perform_create(self, serializer):
        user      = self.request.user
        tienda_id = self.request.data.get("tienda")
        empresa   = None if es_superadmin(self.request) else get_empresa(self.request)

        if not es_superadmin(self.request) and user.rol == 'cajero':
            if str(user.tienda_id) != str(tienda_id):
                raise PermissionDenied("Solo puedes registrar gastos en tu tienda.")

        categoria_val = clave_categoria(self.request.data.get("categoria", ""))
        rol           = self.request.user.rol

        # Nómina, arriendo, servicios… los registra y los ve solo el admin.
        if categoria_val in CATEGORIAS_SOLO_ADMIN:
            if rol not in ('admin', 'superadmin'):
                raise PermissionDenied(
                    "Ese tipo de gasto solo lo registra el administrador.")
            visibilidad = 'solo_admin'
        else:
            visibilidad = 'todos'

        # Va a la caja abierta solo si la plata salió de ese cajón: siempre
        # para la cajera (registra desde Caja); para admin/supervisor solo si
        # lo marcan ("de_caja"). Antes se pegaba siempre, y una nómina pagada
        # por fuera descuadraba el cierre de la cajera.
        de_caja = str(self.request.data.get("de_caja", "")).lower() in ("1", "true", "si", "sí")
        sesion = None
        if rol == 'cajero' or de_caja:
            sesion_filtro = {"tienda_id": tienda_id, "estado": "abierta"}
            if empresa:
                sesion_filtro["tienda__empresa"] = empresa
            sesion = SesionCaja.objects.filter(**sesion_filtro).first()
            if de_caja and sesion is None:
                raise ValidationError(
                    {"de_caja": "Esa tienda no tiene la caja abierta."})
            fecha = serializer.validated_data.get("fecha")
            if sesion is not None and fecha and fecha != timezone.localdate():
                raise ValidationError(
                    {"fecha": "Un gasto que sale de la caja de hoy debe tener la fecha de hoy."})

        serializer.save(
            empleado    = self.request.user,
            sesion_caja = sesion,
            visibilidad = visibilidad,
        )


class GastosPanelView(APIView):
    """Resumen de un mes para la sección "Gastos y nómina" (solo admin).

    GET ?anio=2026&mes=11[&tienda_id=1]
    """
    permission_classes = [EsAdmin]

    def get(self, request):
        hoy = timezone.localdate()
        try:
            anio = int(request.query_params.get("anio", hoy.year))
            mes  = int(request.query_params.get("mes", hoy.month))
            if not 1 <= mes <= 12:
                raise ValueError
        except (TypeError, ValueError):
            raise ValidationError({"mes": "Mes inválido."})
        tienda_id = request.query_params.get("tienda_id")

        anio_ant, mes_ant = (anio, mes - 1) if mes > 1 else (anio - 1, 12)
        actual, anterior = scope_qs(
            request,
            Gasto.objects.filter(fecha__year=anio, fecha__month=mes),
            Gasto.objects.filter(fecha__year=anio_ant, fecha__month=mes_ant),
            tienda_id=tienda_id,
        )

        total     = actual.aggregate(t=Sum("monto"))["t"] or Decimal("0")
        total_ant = anterior.aggregate(t=Sum("monto"))["t"] or Decimal("0")

        nomina = actual.filter(categoria="Nómina")
        personas = {
            (g["beneficiario_id"] or g["beneficiario_nombre"].strip().lower())
            for g in nomina.values("beneficiario_id", "beneficiario_nombre")
        }

        def suma(qs):
            return float(qs.aggregate(t=Sum("monto"))["t"] or 0)

        return Response({
            "anio": anio,
            "mes":  mes,
            "total":            float(total),
            "cantidad":         actual.count(),
            "total_mes_anterior": float(total_ant),
            "variacion_pct": (
                round((float(total) - float(total_ant)) / float(total_ant) * 100, 1)
                if total_ant else None),
            "nomina": {
                "total":    suma(nomina),
                "pagos":    nomina.count(),
                "personas": len(personas),
            },
            "arriendo_servicios": suma(
                actual.filter(categoria__in=["Arriendo", "Servicios"])),
            "de_caja": suma(actual.filter(sesion_caja__isnull=False)),
            "por_categoria": [
                {"categoria": g["categoria"] or "Otros",
                 "total": float(g["total"]), "cantidad": g["cantidad"]}
                for g in actual.values("categoria")
                .annotate(total=Sum("monto"), cantidad=Count("id"))
                .order_by("-total")
            ],
        })


class GastoDetailView(generics.RetrieveDestroyAPIView):
    serializer_class   = GastoSerializer
    permission_classes = [EsAdminOSupervisor]

    def get_queryset(self):
        if es_superadmin(self.request):
            return Gasto.objects.select_related("sesion_caja").all()
        return Gasto.objects.select_related("sesion_caja").filter(
            tienda__empresa=get_empresa(self.request)
        )

    def perform_destroy(self, instance):
        if getattr(instance, "pago_nomina", None) is not None:
            raise ValidationError(
                "Este gasto es un pago de nómina; se borra desde Nómina, en el pago."
            )
        if instance.sesion_caja and instance.sesion_caja.estado == 'cerrada':
            raise ValidationError(
                "No se puede eliminar un gasto de una sesión ya cerrada."
            )
        instance.delete()


# ── Resumen diario ────────────────────────────────────────────
def _plata_devuelta_por_sesion(sesion_ids):
    """[{venta__sesion_caja_id, total}] con la plata que salió al cliente:
    devoluciones reembolsadas (sin lo abonado a créditos) + diferencias de
    cambios devueltas. Un cambio sin diferencia, o uno desde el POS (nota
    crédito), no saca plata de la caja."""
    from collections import defaultdict
    tot = defaultdict(lambda: Decimal("0"))
    base = Devolucion.objects.filter(venta__sesion_caja_id__in=sesion_ids, estado="procesada")
    for d in (base.filter(tipo="devolucion").exclude(metodo_devolucion="nota_credito")
              .values("venta__sesion_caja_id").annotate(t=Sum(REEMBOLSADO))):
        tot[d["venta__sesion_caja_id"]] += d["t"] or 0
    for d in (base.filter(tipo="cambio", tipo_diferencia="devolver")
              .values("venta__sesion_caja_id").annotate(t=Sum("diferencia"))):
        tot[d["venta__sesion_caja_id"]] += d["t"] or 0
    return [{"venta__sesion_caja_id": k, "total": v} for k, v in tot.items()]


def _efectivo_devoluciones(dev_qs):
    """(salió, entró) en efectivo por devoluciones y cambios, con la regla del
    cierre de caja (caja.desglose_turno):
      salió = devoluciones reembolsadas en efectivo + diferencias de cambios
              que se le devolvieron al cliente en efectivo.
      entró = diferencias de cambios que el cliente pagó en efectivo.
    Un cambio sin diferencia no mueve plata: antes se restaba entero.
    """
    def suma(qs, campo):
        return qs.aggregate(t=Sum(campo))["t"] or Decimal("0")

    reembolso = suma(dev_qs.filter(tipo="devolucion", metodo_devolucion="efectivo"), REEMBOLSADO)
    cambios = dev_qs.filter(tipo="cambio", metodo_pago_diferencia="efectivo")
    devolver = suma(cambios.filter(tipo_diferencia="devolver"), "diferencia")
    cobrar = suma(cambios.filter(tipo_diferencia="cobrar"), "diferencia")
    return reembolso + devolver, cobrar


class ResumenDiarioView(APIView):
    permission_classes = [EsAdminSupervisorOCajero]

    def get(self, request):
        fecha     = request.query_params.get("fecha") or timezone.localdate()
        tienda_id = request.query_params.get("tienda_id")

        if request.user.rol == "cajero":
            tienda_id = str(request.user.tienda_id)

        ventas_qs = Venta.objects.filter(estado="completada", created_at__date=fecha)
        gastos_qs = Gasto.objects.filter(fecha=fecha)
        dev_qs    = Devolucion.objects.filter(estado="procesada", created_at__date=fecha)

        ventas_qs, gastos_qs, dev_qs = scope_qs(
            request, ventas_qs, gastos_qs, dev_qs, tienda_id=tienda_id
        )
        # Compra de bonos aparte: no es venta (ver ventas.metodos.separar_bonos).
        ventas_todas = ventas_qs
        ventas_qs, bonos_qs = separar_bonos(ventas_todas)

        if request.user.rol == "cajero":
            gastos_qs = gastos_qs.filter(visibilidad='todos')

        total_ventas       = ventas_qs.aggregate(t=Sum("total"))["t"]         or Decimal("0")
        total_gastos       = gastos_qs.aggregate(t=Sum("monto"))["t"]         or Decimal("0")
        total_devoluciones = dev_qs.aggregate(t=Sum(IMPACTO_VENTAS))["t"]   or Decimal("0")

        dev_por_metodo = dev_qs.values("metodo_devolucion").annotate(total=Sum(REEMBOLSADO), cantidad=Count("id"))

        # Por medio de pago real: las mixtas repartidas y la parte del bono
        # aparte (ventas.metodos, la misma regla de los cierres).
        por_metodo = lista_por_metodo(ventas_qs)

        gastos_por_categoria = []
        if request.user.rol != "cajero":
            gastos_por_categoria = [
                {"categoria": g["categoria"], "total": float(g["total"]), "cantidad": g["cantidad"]}
                for g in gastos_qs.values("categoria")
                .annotate(total=Sum("monto"), cantidad=Count("id"))
                .order_by("-total")
            ]

        # ── Nuevos campos para dashboard ──────────────────────
        ventas_por_hora = list(
            ventas_qs.annotate(hora=TruncHour("created_at", tzinfo=TZ))
            .values("hora")
            .annotate(total=Sum("total"), cantidad=Count("id"))
            .order_by("hora")
        )

        top_prods_dia = list(
            DetalleVenta.objects
            .filter(venta__in=ventas_qs)
            .values("producto__nombre")
            .annotate(ingresos=Sum("subtotal"), cantidad=Sum("cantidad"))
            .order_by("-ingresos")[:5]
        )

        vendedores_dia = list(
            ventas_qs
            .values("empleado__nombre", "empleado__apellido")
            .annotate(total=Sum("total"), num_ventas=Count("id"))
            .order_by("-total")[:5]
        )

        # cuadre de efectivo — incluye bono_efectivo (porción ef) y mixto (porción ef)
        ventas_ef_base = ventas_todas.filter(metodo_pago="efectivo").aggregate(t=Sum("total"))["t"] or Decimal("0")
        bono_ef  = PagoVenta.objects.filter(
            venta__in=ventas_todas.filter(metodo_pago="bono_efectivo"),
            metodo="efectivo",
        ).aggregate(t=Sum("monto"))["t"] or Decimal("0")
        mixto_qs = ventas_todas.filter(metodo_pago="mixto")
        ids_con  = PagoVenta.objects.filter(venta__in=mixto_qs).values("venta_id")
        mx_ef    = PagoVenta.objects.filter(venta__in=mixto_qs, metodo="efectivo").aggregate(t=Sum("monto"))["t"] or Decimal("0")
        mx_lg    = mixto_qs.exclude(id__in=ids_con).aggregate(t=Sum("total"))["t"] or Decimal("0")
        ventas_ef = ventas_ef_base + bono_ef + mx_ef + mx_lg
        dev_ef, cambios_ef = _efectivo_devoluciones(dev_qs)
        # Solo los gastos pagados en efectivo salen de la caja.
        gastos_ef = gastos_qs.filter(metodo_pago="efectivo").aggregate(t=Sum("monto"))["t"] or Decimal("0")

        abonos_ef_qs = MovimientoCaja.objects.filter(
            tipo__in=["abono_separado", "abono_credito"],
            metodo_pago="efectivo",
            created_at__date=fecha,
        )
        if not es_superadmin(request):
            abonos_ef_qs = abonos_ef_qs.filter(sesion__tienda__empresa=get_empresa(request))
        if tienda_id:
            abonos_ef_qs = abonos_ef_qs.filter(sesion__tienda_id=tienda_id)
        abonos_ef = abonos_ef_qs.aggregate(t=Sum("monto"))["t"] or Decimal("0")

        return Response({
            "fecha":              str(fecha),
            "total_ventas":       float(total_ventas),
            "bonos_vendidos":     resumen_bonos_vendidos(bonos_qs),
            "num_ventas":         ventas_qs.count(),
            "total_gastos":       float(total_gastos),
            "total_devoluciones": float(total_devoluciones),
            "num_devoluciones":   dev_qs.count(),
            "total_neto":         float(total_ventas - total_devoluciones),
            "utilidad_bruta":     float(total_ventas - total_devoluciones - total_gastos),
            "ventas_por_metodo_pago": [
                {"metodo": v["metodo"], "total": float(v["total"]), "cantidad": v["cantidad"]}
                for v in por_metodo
            ],
            "devoluciones_por_metodo": [
                {"metodo": d["metodo_devolucion"], "total": float(d["total"]), "cantidad": d["cantidad"]}
                for d in dev_por_metodo
            ],
            "gastos_por_categoria": gastos_por_categoria,
            "ventas_por_hora": [
                {"hora": v["hora"].hour, "total": float(v["total"]), "cantidad": v["cantidad"]}
                for v in ventas_por_hora
            ],
            "top_productos_dia": [
                {
                    "nombre":   p["producto__nombre"] or "Sin nombre",
                    "ingresos": float(p["ingresos"]),
                    "cantidad": int(p["cantidad"]),
                }
                for p in top_prods_dia
            ],
            "vendedores_dia": [
                {
                    "nombre":    (f"{v['empleado__nombre'] or ''} {v['empleado__apellido'] or ''}").strip() or "—",
                    "total":     float(v["total"]),
                    "num_ventas": v["num_ventas"],
                }
                for v in vendedores_dia
            ],
            "cuadre_efectivo": {
                "ventas_ef":        float(ventas_ef),
                "abonos_ef":        float(abonos_ef),
                "cambios_ef":       float(cambios_ef),
                "gastos_ef":        float(gastos_ef),
                "dev_ef":           float(dev_ef),
                "efectivo_esperado": float(ventas_ef + abonos_ef + cambios_ef - gastos_ef - dev_ef),
            },
            "advertencia_cajas_abiertas": _cajas_abiertas(request, tienda_id, str(fecha)),
        })


# ── Resumen mensual ───────────────────────────────────────────
class ResumenMensualView(APIView):
    permission_classes = [EsAdminOSupervisor]

    def get(self, request):
        now = timezone.localtime()
        try:
            anio = int(request.query_params.get("anio", now.year))
        except (TypeError, ValueError):
            anio = now.year
        try:
            mes = int(request.query_params.get("mes", now.month))
        except (TypeError, ValueError):
            mes = now.month
        tienda_id = request.query_params.get("tienda_id")

        ventas_qs = Venta.objects.filter(estado="completada", created_at__year=anio, created_at__month=mes)
        gastos_qs = Gasto.objects.filter(fecha__year=anio, fecha__month=mes)
        dev_qs    = Devolucion.objects.filter(estado="procesada", created_at__year=anio, created_at__month=mes)

        ventas_qs, gastos_qs, dev_qs = scope_qs(
            request, ventas_qs, gastos_qs, dev_qs, tienda_id=tienda_id
        )
        # Compra de bonos aparte: no es venta (ver ventas.metodos.separar_bonos).
        ventas_todas = ventas_qs
        ventas_qs, bonos_qs = separar_bonos(ventas_todas)

        total_mes        = ventas_qs.aggregate(t=Sum("total"))["t"]       or Decimal("0")
        gastos_mes       = gastos_qs.aggregate(t=Sum("monto"))["t"]       or Decimal("0")
        devoluciones_mes = dev_qs.aggregate(t=Sum(IMPACTO_VENTAS))["t"] or Decimal("0")

        por_dia = (
            ventas_qs.annotate(dia=TruncDate("created_at", tzinfo=TZ))
            .values("dia").annotate(total=Sum("total"), cantidad=Count("id")).order_by("dia")
        )
        gastos_por_categoria = (
            gastos_qs.values("categoria").annotate(total=Sum("monto")).order_by("-total")
        )
        gastos_por_dia = (
            gastos_qs.annotate(dia=F("fecha"))
            .values("dia").annotate(total=Sum("monto")).order_by("dia")
        )
        devoluciones_por_dia = (
            dev_qs.annotate(dia=TruncDate("created_at", tzinfo=TZ))
            .values("dia").annotate(total=Sum(IMPACTO_VENTAS), cantidad=Count("id")).order_by("dia")
        )

        # Métodos de pago del mes: por medio real (mixtas repartidas).
        metodos_pago_mes = [
            {"metodo": f["metodo"], "total": float(f["total"]), "cantidad": f["cantidad"]}
            for f in lista_por_metodo(ventas_qs)
        ]

        # Top 5 productos del mes
        top_prods_mes = (
            DetalleVenta.objects.filter(venta__in=ventas_qs)
            .values("producto__nombre")
            .annotate(ingresos=Sum("subtotal"), cantidad=Sum("cantidad"))
            .order_by("-ingresos")[:5]
        )

        # Vendedores del mes
        vendedores_mes_qs = (
            ventas_qs.values("empleado__nombre", "empleado__apellido")
            .annotate(total=Sum("total"), num_ventas=Count("id"))
            .order_by("-total")[:5]
        )

        # Mes anterior para cálculo de deltas en el cliente
        anio_ant = anio if mes > 1 else anio - 1
        mes_ant  = mes - 1 if mes > 1 else 12
        v_ant = Venta.objects.filter(
            estado="completada", created_at__year=anio_ant, created_at__month=mes_ant
        )
        g_ant = Gasto.objects.filter(fecha__year=anio_ant, fecha__month=mes_ant)
        d_ant = Devolucion.objects.filter(
            estado="procesada", created_at__year=anio_ant, created_at__month=mes_ant
        )
        v_ant, g_ant, d_ant = scope_qs(request, v_ant, g_ant, d_ant, tienda_id=tienda_id)
        v_ant = separar_bonos(v_ant)[0]
        total_ant  = v_ant.aggregate(t=Sum("total"))["t"]          or Decimal("0")
        gastos_ant = g_ant.aggregate(t=Sum("monto"))["t"]          or Decimal("0")
        dev_ant    = d_ant.aggregate(t=Sum(IMPACTO_VENTAS))["t"] or Decimal("0")

        return Response({
            "anio":               int(anio),
            "mes":                int(mes),
            "total_ventas":       float(total_mes),
            "bonos_vendidos":     resumen_bonos_vendidos(bonos_qs),
            "total_gastos":       float(gastos_mes),
            "total_devoluciones": float(devoluciones_mes),
            "total_neto":         float(total_mes - devoluciones_mes),
            "utilidad_bruta":     float(total_mes - devoluciones_mes - gastos_mes),
            "ventas_por_dia": [
                {"dia": str(v["dia"]), "total": float(v["total"]), "cantidad": v["cantidad"]}
                for v in por_dia
            ],
            "gastos_por_categoria": [
                {"categoria": g["categoria"], "total": float(g["total"])}
                for g in gastos_por_categoria
            ],
            "gastos_por_dia": [
                {"dia": str(g["dia"]), "total": float(g["total"])}
                for g in gastos_por_dia
            ],
            "devoluciones_por_dia": [
                {"dia": str(d["dia"]), "total": float(d["total"]), "cantidad": d["cantidad"]}
                for d in devoluciones_por_dia
            ],
            "metodos_pago_mes": metodos_pago_mes,
            "top_productos_mes": [
                {
                    "nombre":   p["producto__nombre"] or "Sin nombre",
                    "ingresos": float(p["ingresos"]),
                    "cantidad": int(p["cantidad"]),
                }
                for p in top_prods_mes
            ],
            "vendedores_mes": [
                {
                    "nombre":    (
                        f"{v['empleado__nombre'] or ''} {v['empleado__apellido'] or ''}"
                    ).strip() or "—",
                    "total":     float(v["total"]),
                    "num_ventas": v["num_ventas"],
                }
                for v in vendedores_mes_qs
            ],
            "mes_anterior": {
                "total_ventas":       float(total_ant),
                "total_gastos":       float(gastos_ant),
                "total_devoluciones": float(dev_ant),
                "utilidad_bruta":     float(total_ant - dev_ant - gastos_ant),
            },
        })


# ── Top productos ─────────────────────────────────────────────
class ProductosMasVendidosView(APIView):
    permission_classes = [EsAdminSupervisorOCajero]

    def get(self, request):
        tienda_id = request.query_params.get("tienda_id")
        fecha_ini = request.query_params.get("fecha_ini")
        fecha_fin = request.query_params.get("fecha_fin")

        if request.user.rol == "cajero":
            tienda_id = str(request.user.tienda_id)

        qs = DetalleVenta.objects.filter(venta__estado="completada")
        qs = scope_qs(request, qs, campo_empresa="venta__tienda__empresa")

        if tienda_id: qs = qs.filter(venta__tienda_id=tienda_id)
        if fecha_ini: qs = qs.filter(venta__created_at__date__gte=fecha_ini)
        if fecha_fin: qs = qs.filter(venta__created_at__date__lte=fecha_fin)

        top = (
            qs.values("producto__nombre")
            .annotate(total_cantidad=Sum("cantidad"), total_ingresos=Sum("subtotal"))
            .order_by("-total_cantidad")[:10]
        )

        return Response([
            {
                "producto":       t["producto__nombre"],
                "total_vendido":  float(t["total_cantidad"]),
                "total_ingresos": float(t["total_ingresos"]),
            }
            for t in top
        ])


# ── Resumen anual ─────────────────────────────────────────────
class ResumenAnualView(APIView):
    permission_classes = [EsAdminOSupervisor]

    def get(self, request):
        try:
            anio = int(request.query_params.get("anio", timezone.now().year))
        except (TypeError, ValueError):
            anio = timezone.now().year
        tienda_id = request.query_params.get("tienda_id")

        ventas_qs = Venta.objects.filter(estado="completada", created_at__year=anio)
        gastos_qs = Gasto.objects.filter(fecha__year=anio)
        dev_qs    = Devolucion.objects.filter(estado="procesada", created_at__year=anio)

        ventas_qs, gastos_qs, dev_qs = scope_qs(
            request, ventas_qs, gastos_qs, dev_qs, tienda_id=tienda_id
        )
        # Compra de bonos aparte: no es venta (ver ventas.metodos.separar_bonos).
        ventas_todas = ventas_qs
        ventas_qs, bonos_qs = separar_bonos(ventas_todas)

        total_anio        = ventas_qs.aggregate(t=Sum("total"))["t"]       or Decimal("0")
        gastos_anio       = gastos_qs.aggregate(t=Sum("monto"))["t"]       or Decimal("0")
        devoluciones_anio = dev_qs.aggregate(t=Sum(IMPACTO_VENTAS))["t"] or Decimal("0")

        por_mes_ventas = {
            v["mes"].month: v
            for v in ventas_qs.annotate(mes=TruncMonth("created_at", tzinfo=TZ))
            .values("mes").annotate(total=Sum("total"), cantidad=Count("id"))
        }
        por_mes_gastos = {
            g["mes"].month: float(g["total"])
            for g in gastos_qs.annotate(mes=TruncMonth("fecha"))
            .values("mes").annotate(total=Sum("monto"))
        }
        por_mes_devoluciones = {
            d["mes"].month: float(d["total"])
            for d in dev_qs.annotate(mes=TruncMonth("created_at", tzinfo=TZ))
            .values("mes").annotate(total=Sum(IMPACTO_VENTAS))
        }

        meses = []
        for m in range(1, 13):
            ventas_m = float(por_mes_ventas.get(m, {}).get("total", 0) or 0)
            gastos_m = por_mes_gastos.get(m, 0)
            dev_m    = por_mes_devoluciones.get(m, 0)
            meses.append({
                "mes":          m,
                "nombre":       MESES[m],
                "ventas":       ventas_m,
                "devoluciones": dev_m,
                "neto":         ventas_m - dev_m,
                "gastos":       gastos_m,
                "utilidad":     ventas_m - dev_m - gastos_m,
                "cantidad":     por_mes_ventas.get(m, {}).get("cantidad", 0) or 0,
            })

        return Response({
            "anio":               anio,
            "total_ventas":       float(total_anio),
            "bonos_vendidos":     resumen_bonos_vendidos(bonos_qs),
            "total_gastos":       float(gastos_anio),
            "total_devoluciones": float(devoluciones_anio),
            "total_neto":         float(total_anio - devoluciones_anio),
            "utilidad_bruta":     float(total_anio - devoluciones_anio - gastos_anio),
            "meses":              meses,
        })


# ── Resumen por rango (semana / mes / rango personalizado) ────
class ResumenRangoView(APIView):
    """
    Endpoint unificado para periodos arbitrarios.
    Params: fecha_ini, fecha_fin (YYYY-MM-DD), tienda_id (opcional).
    Si se omiten las fechas devuelve la semana actual (Lun–Dom).
    Incluye: totales, comparativo vs período anterior, ventas por día,
    métodos de pago, gastos, abonos, devoluciones, top productos y top clientes.
    """
    permission_classes = [EsAdminOSupervisor]

    def get(self, request):
        from datetime import date as _date, timedelta

        tienda_id = request.query_params.get("tienda_id")

        # ── Rango (default: semana actual Lun–Dom) ─────────────
        today = timezone.localdate()
        default_ini = today - timedelta(days=today.weekday())
        default_fin = default_ini + timedelta(days=6)

        fecha_ini_str = request.query_params.get("fecha_ini") or str(default_ini)
        fecha_fin_str = request.query_params.get("fecha_fin") or str(default_fin)

        err = _validar_rango(fecha_ini_str, fecha_fin_str)
        if err:
            return err

        fecha_ini = _date.fromisoformat(fecha_ini_str)
        fecha_fin = _date.fromisoformat(fecha_fin_str)
        num_dias  = (fecha_fin - fecha_ini).days + 1

        # ── QuerySets base ─────────────────────────────────────
        ventas_qs = Venta.objects.filter(
            estado="completada",
            created_at__date__gte=fecha_ini,
            created_at__date__lte=fecha_fin,
        )
        gastos_qs = Gasto.objects.filter(
            fecha__gte=fecha_ini,
            fecha__lte=fecha_fin,
        )
        dev_qs = Devolucion.objects.filter(
            estado="procesada",
            created_at__date__gte=fecha_ini,
            created_at__date__lte=fecha_fin,
        )
        ventas_qs, gastos_qs, dev_qs = scope_qs(
            request, ventas_qs, gastos_qs, dev_qs, tienda_id=tienda_id
        )
        # Compra de bonos aparte: no es venta (ver ventas.metodos.separar_bonos).
        ventas_todas = ventas_qs
        ventas_qs, bonos_qs = separar_bonos(ventas_todas)

        # ── Totales ────────────────────────────────────────────
        total_ventas       = ventas_qs.aggregate(t=Sum("total"))["t"]       or Decimal("0")
        total_gastos       = gastos_qs.aggregate(t=Sum("monto"))["t"]       or Decimal("0")
        total_devoluciones = dev_qs.aggregate(t=Sum(IMPACTO_VENTAS))["t"] or Decimal("0")
        num_ventas         = ventas_qs.count()
        ticket_promedio    = float(total_ventas / num_ventas) if num_ventas > 0 else 0.0

        # ── Comparativo período anterior (mismo largo) ─────────
        prev_fin = fecha_ini - timedelta(days=1)
        prev_ini = prev_fin  - timedelta(days=num_dias - 1)

        pv_qs = Venta.objects.filter(
            estado="completada",
            created_at__date__gte=prev_ini,
            created_at__date__lte=prev_fin,
        )
        pg_qs = Gasto.objects.filter(
            fecha__gte=prev_ini,
            fecha__lte=prev_fin,
        )
        pd_qs = Devolucion.objects.filter(
            estado="procesada",
            created_at__date__gte=prev_ini,
            created_at__date__lte=prev_fin,
        )
        pv_qs, pg_qs, pd_qs = scope_qs(
            request, pv_qs, pg_qs, pd_qs, tienda_id=tienda_id
        )
        pv_qs = separar_bonos(pv_qs)[0]

        prev_ventas    = float(pv_qs.aggregate(t=Sum("total"))["t"]       or 0)
        prev_gastos    = float(pg_qs.aggregate(t=Sum("monto"))["t"]       or 0)
        prev_devs      = float(pd_qs.aggregate(t=Sum(IMPACTO_VENTAS))["t"] or 0)
        prev_num_ventas = pv_qs.count()
        prev_ticket    = prev_ventas / prev_num_ventas if prev_num_ventas > 0 else 0.0
        prev_utilidad  = prev_ventas - prev_devs - prev_gastos

        def _pct(actual, anterior):
            if anterior == 0:
                return None
            return round((float(actual) - anterior) / anterior * 100, 1)

        # ── Ventas por día ─────────────────────────────────────
        ventas_por_dia = list(
            ventas_qs.annotate(dia=TruncDate("created_at", tzinfo=TZ))
            .values("dia")
            .annotate(total=Sum("total"), cantidad=Count("id"))
            .order_by("dia")
        )
        gastos_por_dia = list(
            gastos_qs.annotate(dia=F("fecha"))
            .values("dia")
            .annotate(total=Sum("monto"))
            .order_by("dia")
        )

        # ── Métodos de pago: por medio real (mixtas repartidas) ──
        por_metodo = [
            {"metodo": f["metodo"], "total": float(f["total"]), "cantidad": f["cantidad"]}
            for f in lista_por_metodo(ventas_qs)
        ]

        # ── Gastos por categoría ───────────────────────────────
        gastos_por_cat = list(
            gastos_qs.values("categoria")
            .annotate(total=Sum("monto"), cantidad=Count("id"))
            .order_by("-total")
        )

        # ── Devoluciones desglosadas ───────────────────────────
        def _dev_sum(qs, **filters):
            # Por método: solo la plata que salió (sin lo abonado a deudas).
            return float(qs.filter(**filters).aggregate(t=Sum(REEMBOLSADO))["t"] or 0)

        def _dif_sum(qs, **filters):
            return float(qs.filter(**filters).aggregate(t=Sum("diferencia"))["t"] or 0)

        # ── Abonos desde MovimientoCaja ────────────────────────
        abonos_qs = MovimientoCaja.objects.filter(
            tipo__in=["abono_separado", "abono_credito"],
            created_at__date__gte=fecha_ini,
            created_at__date__lte=fecha_fin,
        )
        if not es_superadmin(request):
            abonos_qs = abonos_qs.filter(sesion__tienda__empresa=get_empresa(request))
        if tienda_id:
            abonos_qs = abonos_qs.filter(sesion__tienda_id=tienda_id)

        def _ab(metodo=None, tipo=None):
            qs = abonos_qs
            if metodo: qs = qs.filter(metodo_pago=metodo)
            if tipo:   qs = qs.filter(tipo=tipo)
            return float(qs.aggregate(t=Sum("monto"))["t"] or 0)

        # ── Top 5 productos ────────────────────────────────────
        top_prod = list(
            DetalleVenta.objects
            .filter(venta__in=ventas_qs)
            .values("producto__nombre")
            .annotate(cantidad=Sum("cantidad"), ingresos=Sum("subtotal"))
            .order_by("-ingresos")[:5]
        )

        # ── Top 5 clientes ─────────────────────────────────────
        top_cli = list(
            ventas_qs
            .exclude(cliente__isnull=True)
            .values("cliente__id", "cliente__nombre", "cliente__apellido")
            .annotate(total=Sum("total"), num_compras=Count("id"))
            .order_by("-total")[:5]
        )

        utilidad_bruta = float(total_ventas - total_devoluciones - total_gastos)

        # ── Comparativo por tienda ─────────────────────────────
        tiendas_raw = list(
            ventas_qs
            .values("tienda_id", "tienda__nombre")
            .annotate(
                v_total=Sum("total"),
                v_num=Count("id"),
            )
            .order_by("-v_total")
        )
        # Gastos por tienda (solo los que tienen tienda asignada)
        gastos_tienda = {
            g["tienda_id"]: float(g["t"] or 0)
            for g in gastos_qs.values("tienda_id").annotate(t=Sum("monto"))
        }
        # Devoluciones por tienda
        dev_tienda = {
            d["tienda_id"]: float(d["t"] or 0)
            for d in dev_qs.values("tienda_id").annotate(t=Sum(IMPACTO_VENTAS))
        }
        comparativo_tiendas = []
        for t in tiendas_raw:
            tid     = t["tienda_id"]
            vtotal  = float(t["v_total"] or 0)
            vnum    = t["v_num"]
            ticket  = vtotal / vnum if vnum > 0 else 0
            gtotal  = gastos_tienda.get(tid, 0)
            dtotal  = dev_tienda.get(tid, 0)
            utilidad = vtotal - dtotal - gtotal
            margen   = round(utilidad / vtotal * 100, 1) if vtotal > 0 else 0.0
            comparativo_tiendas.append({
                "tienda_id":    tid,
                "nombre":       t["tienda__nombre"],
                "ventas":       vtotal,
                "num_ventas":   vnum,
                "ticket":       round(ticket, 2),
                "gastos":       gtotal,
                "devoluciones": dtotal,
                "utilidad":     round(utilidad, 2),
                "margen":       margen,
            })

        # ── Cuadre de efectivo ─────────────────────────────────
        ventas_ef_base = ventas_todas.filter(metodo_pago="efectivo").aggregate(t=Sum("total"))["t"] or Decimal("0")
        bono_ef  = PagoVenta.objects.filter(
            venta__in=ventas_todas.filter(metodo_pago="bono_efectivo"),
            metodo="efectivo",
        ).aggregate(t=Sum("monto"))["t"] or Decimal("0")
        mixto_qs_r = ventas_todas.filter(metodo_pago="mixto")
        ids_con_r  = PagoVenta.objects.filter(venta__in=mixto_qs_r).values("venta_id")
        mx_ef_r    = PagoVenta.objects.filter(venta__in=mixto_qs_r, metodo="efectivo").aggregate(t=Sum("monto"))["t"] or Decimal("0")
        mx_lg_r    = mixto_qs_r.exclude(id__in=ids_con_r).aggregate(t=Sum("total"))["t"] or Decimal("0")
        ventas_ef   = float(ventas_ef_base + bono_ef + mx_ef_r + mx_lg_r)
        gastos_ef   = float(gastos_qs.filter(metodo_pago="efectivo").aggregate(t=Sum("monto"))["t"] or 0)
        abonos_ef   = float(abonos_qs.filter(metodo_pago="efectivo").aggregate(t=Sum("monto"))["t"] or 0)
        _dev, _cob  = _efectivo_devoluciones(dev_qs)
        dev_ef, cambios_ef = float(_dev), float(_cob)
        efectivo_esp = ventas_ef + abonos_ef + cambios_ef - gastos_ef - dev_ef

        # ── Cierres en el período ──────────────────────────────
        cierres_qs = SesionCaja.objects.filter(
            fecha_cierre__date__gte=fecha_ini,
            fecha_cierre__date__lte=fecha_fin,
            estado="cerrada",
        ).select_related("empleado", "tienda").order_by("fecha_cierre")
        if not es_superadmin(request):
            empresa = get_empresa(request)
            if empresa:
                cierres_qs = cierres_qs.filter(tienda__empresa=empresa)
        if tienda_id:
            cierres_qs = cierres_qs.filter(tienda_id=tienda_id)

        cierres_periodo = []
        for c in cierres_qs[:20]:
            emp = c.empleado
            nombre_emp = f"{emp.nombre} {emp.apellido[0]}." if emp and emp.apellido else (emp.nombre if emp else "—")
            cierres_periodo.append({
                "id":           c.id,
                "fecha_cierre": str(timezone.localdate(c.fecha_cierre)) if c.fecha_cierre else None,
                "tienda":       c.tienda.nombre if c.tienda else "—",
                "empleado":     nombre_emp,
                "diferencia":   float(c.diferencia or 0),
            })

        return Response({
            "fecha_ini": str(fecha_ini),
            "fecha_fin": str(fecha_fin),
            "num_dias":  num_dias,
            # ── Totales ────────────────────────────────────────
            "total_ventas":       float(total_ventas),
            "num_ventas":         num_ventas,
            "bonos_vendidos":     resumen_bonos_vendidos(bonos_qs),
            "ticket_promedio":    ticket_promedio,
            "total_gastos":       float(total_gastos),
            "total_devoluciones": float(total_devoluciones),
            "num_devoluciones":   dev_qs.count(),
            "total_neto":         float(total_ventas - total_devoluciones),
            "utilidad_bruta":     utilidad_bruta,
            # ── Comparativo ────────────────────────────────────
            "comparativo": {
                "fecha_ini":        str(prev_ini),
                "fecha_fin":        str(prev_fin),
                "total_ventas":     prev_ventas,
                "num_ventas":       prev_num_ventas,
                "ticket_promedio":  prev_ticket,
                "total_gastos":     prev_gastos,
                "total_devoluciones": prev_devs,
                "utilidad_bruta":   prev_utilidad,
                "pct_ventas":       _pct(total_ventas,       prev_ventas),
                "pct_gastos":       _pct(total_gastos,       prev_gastos),
                "pct_devoluciones": _pct(total_devoluciones, prev_devs),
                "pct_utilidad":     _pct(utilidad_bruta,     prev_utilidad),
                "pct_ticket":       _pct(ticket_promedio,    prev_ticket),
            },
            # ── Por día ────────────────────────────────────────
            "ventas_por_dia": [
                {"dia": str(v["dia"]), "total": float(v["total"]), "cantidad": v["cantidad"]}
                for v in ventas_por_dia
            ],
            "gastos_por_dia": [
                {"dia": str(g["dia"]), "total": float(g["total"])}
                for g in gastos_por_dia
            ],
            # ── Desgloses ──────────────────────────────────────
            "ventas_por_metodo": por_metodo,
            "gastos_por_categoria": [
                {"categoria": g["categoria"], "total": float(g["total"]), "cantidad": g["cantidad"]}
                for g in gastos_por_cat
            ],
            "devoluciones": {
                "efectivo":                _dev_sum(dev_qs, tipo="devolucion", metodo_devolucion="efectivo"),
                "tarjeta":                 _dev_sum(dev_qs, tipo="devolucion", metodo_devolucion="tarjeta"),
                "transferencia":           _dev_sum(dev_qs, tipo="devolucion", metodo_devolucion="transferencia"),
                "cambios_cobrar":          _dif_sum(dev_qs, tipo="cambio", tipo_diferencia="cobrar"),
                "cambios_devolver":        _dif_sum(dev_qs, tipo="cambio", tipo_diferencia="devolver"),
                "num_devoluciones_directas": dev_qs.filter(tipo="devolucion").count(),
                "num_cambios":             dev_qs.filter(tipo="cambio").count(),
            },
            "abonos": {
                "efectivo":      _ab("efectivo"),
                "tarjeta":       _ab("tarjeta"),
                "transferencia": _ab("transferencia"),
                "separados":     _ab(tipo="abono_separado"),
                "creditos":      _ab(tipo="abono_credito"),
                "total":         _ab(),
                "num_abonos":    contar_pagos(abonos_qs),
            },
            # ── Rankings ───────────────────────────────────────
            "top_productos": [
                {
                    "nombre":   t["producto__nombre"],
                    "cantidad": float(t["cantidad"]),
                    "ingresos": float(t["ingresos"]),
                }
                for t in top_prod
            ],
            "top_clientes": [
                {
                    "cliente_id":  t["cliente__id"],
                    "nombre":      f"{t['cliente__nombre']} {t.get('cliente__apellido') or ''}".strip(),
                    "total":       float(t["total"]),
                    "num_compras": t["num_compras"],
                }
                for t in top_cli
            ],
            "advertencia_cajas_abiertas": _cajas_abiertas(request, tienda_id, str(fecha_fin)),
            # ── Secciones adicionales ──────────────────────────
            "comparativo_tiendas": comparativo_tiendas,
            "cuadre_efectivo": {
                "ventas_efectivo": ventas_ef,
                "abonos_efectivo": abonos_ef,
                "gastos_efectivo": gastos_ef,
                "devoluciones_efectivo": dev_ef,
                "cambios_efectivo": cambios_ef,
                "efectivo_esperado": efectivo_esp,
            },
            "cierres_periodo": cierres_periodo,
        })


# ── Gastos por rango ──────────────────────────────────────────
class GastosResumenRangoView(APIView):
    permission_classes = [EsAdminOSupervisor]

    def get(self, request):
        fecha_ini = request.query_params.get("fecha_ini")
        fecha_fin = request.query_params.get("fecha_fin")
        tienda_id = request.query_params.get("tienda_id")
        categoria = request.query_params.get("categoria")

        if not fecha_ini or not fecha_fin:
            return Response({"error": "fecha_ini y fecha_fin son requeridos"}, status=400)
        err = _validar_rango(fecha_ini, fecha_fin)
        if err:
            return err

        qs = Gasto.objects.filter(fecha__gte=fecha_ini, fecha__lte=fecha_fin)
        qs = scope_qs(request, qs, tienda_id=tienda_id)

        if categoria: qs = qs.filter(categoria__iexact=categoria)

        total = qs.aggregate(t=Sum("monto"))["t"] or Decimal("0")

        por_categoria = (
            qs.values("categoria")
            .annotate(total=Sum("monto"), cantidad=Count("id"))
            .order_by("-total")
        )
        por_dia = (
            qs.annotate(dia=TruncDate("created_at", tzinfo=TZ))
            .values("dia").annotate(total=Sum("monto"), cantidad=Count("id")).order_by("dia")
        )

        return Response({
            "fecha_ini": fecha_ini,
            "fecha_fin": fecha_fin,
            "total":     float(total),
            "cantidad":  qs.count(),
            "por_categoria": [
                {"categoria": g["categoria"], "total": float(g["total"]), "cantidad": g["cantidad"]}
                for g in por_categoria
            ],
            "por_dia": [
                {"dia": str(g["dia"]), "total": float(g["total"]), "cantidad": g["cantidad"]}
                for g in por_dia
            ],
        })


# ── Estado de Resultados (P&L) ────────────────────────────────
class EstadoResultadosView(APIView):
    """
    Devuelve un estado de resultados completo para el período indicado.
    Parámetros: fecha_ini, fecha_fin (ISO), tienda_id (opcional).
    Si no se envían fechas, usa el mes actual.
    """
    permission_classes = [EsAdminOSupervisor]

    def get(self, request):
        today     = timezone.localdate()
        fecha_ini = request.query_params.get("fecha_ini") or today.replace(day=1).isoformat()
        fecha_fin = request.query_params.get("fecha_fin") or today.isoformat()
        tienda_id = request.query_params.get("tienda_id")

        err = _validar_rango(fecha_ini, fecha_fin)
        if err:
            return err

        # ── Querysets base ────────────────────────────────────
        ventas_qs = Venta.objects.filter(
            estado="completada",
            created_at__date__gte=fecha_ini,
            created_at__date__lte=fecha_fin,
        )
        dev_qs = Devolucion.objects.filter(
            estado="procesada",
            created_at__date__gte=fecha_ini,
            created_at__date__lte=fecha_fin,
        )
        gastos_qs = Gasto.objects.filter(
            fecha__gte=fecha_ini,
            fecha__lte=fecha_fin,
        )
        detalles_qs = DetalleVenta.objects.filter(
            venta__estado="completada",
            venta__created_at__date__gte=fecha_ini,
            venta__created_at__date__lte=fecha_fin,
        )
        mov_qs = MovimientoInventario.objects.filter(
            created_at__date__gte=fecha_ini,
            created_at__date__lte=fecha_fin,
        )

        # ── Scope por empresa/tienda ──────────────────────────
        ventas_qs, dev_qs, gastos_qs, mov_qs = scope_qs(
            request, ventas_qs, dev_qs, gastos_qs, mov_qs,
            tienda_id=tienda_id,
        )
        # Compra de bonos aparte: no es venta (ver ventas.metodos.separar_bonos).
        ventas_todas = ventas_qs
        ventas_qs, bonos_qs = separar_bonos(ventas_todas)
        # DetalleVenta no tiene tienda directo, se maneja aparte
        detalles_qs = scope_qs(
            request, detalles_qs, campo_empresa="venta__tienda__empresa"
        )
        if tienda_id:
            detalles_qs = detalles_qs.filter(venta__tienda_id=tienda_id)

        # ── Ingresos ──────────────────────────────────────────
        agg_v = ventas_qs.aggregate(
            bruto=Sum("total"),
            descuentos=Sum("descuento_total"),
            impuestos=Sum("impuesto_total"),
            num=Count("id"),
        )
        ventas_brutas    = agg_v["bruto"]     or Decimal("0")
        total_descuentos = agg_v["descuentos"] or Decimal("0")
        total_impuestos  = agg_v["impuestos"]  or Decimal("0")
        num_ventas       = agg_v["num"]        or 0

        agg_d = dev_qs.aggregate(total=Sum(IMPACTO_VENTAS), num=Count("id"))
        total_devoluciones = agg_d["total"] or Decimal("0")
        num_devoluciones   = agg_d["num"]   or 0

        ingresos_netos = ventas_brutas - total_devoluciones

        # ── Costo de ventas (COGS) ────────────────────────────
        # Usa costo_unitario guardado en el momento de la venta;
        # cae en precio_compra actual para registros históricos.
        _dec = DecimalField(max_digits=15, decimal_places=2)
        cogs = detalles_qs.aggregate(
            total=Sum(
                F("cantidad") * Coalesce(
                    F("costo_unitario"), F("producto__precio_compra"),
                    output_field=_dec,
                ),
                output_field=_dec,
            )
        )["total"] or Decimal("0")

        margen_bruto     = ingresos_netos - cogs
        margen_bruto_pct = (
            round(float(margen_bruto) / float(ingresos_netos) * 100, 2)
            if ingresos_netos > 0 else 0.0
        )

        # ── Gastos operativos ─────────────────────────────────
        total_gastos = gastos_qs.aggregate(t=Sum("monto"))["t"] or Decimal("0")
        gastos_detalle = [
            {"categoria": g["categoria"], "total": float(g["total"]), "cantidad": g["cantidad"]}
            for g in gastos_qs.values("categoria")
            .annotate(total=Sum("monto"), cantidad=Count("id"))
            .order_by("-total")
        ]

        # ── Averías ───────────────────────────────────────────
        _val = lambda qs: qs.aggregate(
            v=Sum(F("cantidad") * F("producto__precio_compra"), output_field=_dec)
        )["v"] or Decimal("0")

        perdidas_brutas  = _val(mov_qs.filter(tipo="dano"))
        valor_recuperado = _val(mov_qs.filter(referencia_tipo="recuperacion_averia"))
        perdida_neta_averias = max(Decimal("0"), perdidas_brutas - valor_recuperado)

        # ── Resultado final ───────────────────────────────────
        utilidad_operativa = margen_bruto - total_gastos - perdida_neta_averias
        utilidad_operativa_pct = (
            round(float(utilidad_operativa) / float(ingresos_netos) * 100, 2)
            if ingresos_netos > 0 else 0.0
        )

        return Response({
            "periodo": {
                "desde":     str(fecha_ini),
                "hasta":     str(fecha_fin),
                "tienda_id": tienda_id,
            },
            "ingresos": {
                "ventas_brutas":      float(ventas_brutas),
                "menos_descuentos":   float(total_descuentos),
                "menos_devoluciones": float(total_devoluciones),
                "ingresos_netos":     float(ingresos_netos),
                "impuestos_cobrados": float(total_impuestos),
                "num_ventas":         num_ventas,
                "bonos_vendidos":     resumen_bonos_vendidos(bonos_qs),
                "num_devoluciones":   num_devoluciones,
            },
            "costo_ventas":    float(cogs),
            "margen_bruto":    float(margen_bruto),
            "margen_bruto_pct": margen_bruto_pct,
            "gastos_operativos": {
                "total":   float(total_gastos),
                "detalle": gastos_detalle,
            },
            "averias": {
                "perdidas_brutas":  float(perdidas_brutas),
                "valor_recuperado": float(valor_recuperado),
                "perdida_neta":     float(perdida_neta_averias),
            },
            "utilidad_operativa":          float(utilidad_operativa),
            "utilidad_operativa_pct":      utilidad_operativa_pct,
            "advertencia_cajas_abiertas":  _cajas_abiertas(request, tienda_id, fecha_fin),
        })


# ── Comparativo entre tiendas ─────────────────────────────────
class ComparativoTiendasView(APIView):
    """
    Muestra métricas P&L side-by-side para cada tienda de la empresa.
    Incluye fila de totales consolidados al final.
    Parámetros: fecha_ini, fecha_fin (ISO). Por defecto mes actual.
    """
    permission_classes = [EsAdminOSupervisor]

    def get(self, request):
        today     = timezone.localdate()
        fecha_ini = request.query_params.get("fecha_ini") or today.replace(day=1).isoformat()
        fecha_fin = request.query_params.get("fecha_fin") or today.isoformat()

        ventas_qs = Venta.objects.filter(
            estado="completada",
            created_at__date__gte=fecha_ini, created_at__date__lte=fecha_fin,
        )
        dev_qs = Devolucion.objects.filter(
            estado="procesada",
            created_at__date__gte=fecha_ini, created_at__date__lte=fecha_fin,
        )
        gastos_qs = Gasto.objects.filter(
            fecha__gte=fecha_ini, fecha__lte=fecha_fin,
        )
        detalles_qs = DetalleVenta.objects.filter(
            venta__estado="completada",
            venta__created_at__date__gte=fecha_ini, venta__created_at__date__lte=fecha_fin,
        )
        mov_qs = MovimientoInventario.objects.filter(
            created_at__date__gte=fecha_ini, created_at__date__lte=fecha_fin,
        )

        # Sin tienda_id: ver todas las tiendas de la empresa
        ventas_qs, dev_qs, gastos_qs, mov_qs = scope_qs(
            request, ventas_qs, dev_qs, gastos_qs, mov_qs,
        )
        # Compra de bonos aparte: no es venta (ver ventas.metodos.separar_bonos).
        ventas_todas = ventas_qs
        ventas_qs, bonos_qs = separar_bonos(ventas_todas)
        detalles_qs = scope_qs(request, detalles_qs, campo_empresa="venta__tienda__empresa")

        _dec = DecimalField(max_digits=15, decimal_places=2)

        ventas_map = {
            r["tienda_id"]: r
            for r in ventas_qs.values("tienda_id", "tienda__nombre").annotate(
                ventas_brutas=Sum("total"),
                total_descuentos=Sum("descuento_total"),
                num_ventas=Count("id"),
            )
        }
        dev_map = {
            r["tienda_id"]: r
            for r in dev_qs.values("tienda_id").annotate(
                total_devuelto=Sum(IMPACTO_VENTAS),
                num_devoluciones=Count("id"),
            )
        }
        gastos_map = {
            r["tienda_id"]: float(r["total"] or 0)
            for r in gastos_qs.values("tienda_id").annotate(total=Sum("monto"))
        }
        cogs_map = {
            r["venta__tienda_id"]: float(r["cogs"] or 0)
            for r in detalles_qs.values("venta__tienda_id").annotate(
                cogs=Sum(
                    F("cantidad") * Coalesce(
                        F("costo_unitario"), F("producto__precio_compra"), output_field=_dec,
                    ),
                    output_field=_dec,
                )
            )
        }
        danos_map = {
            r["tienda_id"]: float(r["v"] or 0)
            for r in mov_qs.filter(tipo="dano").values("tienda_id").annotate(
                v=Sum(F("cantidad") * F("producto__precio_compra"), output_field=_dec)
            )
        }
        recuperado_map = {
            r["tienda_id"]: float(r["v"] or 0)
            for r in mov_qs.filter(referencia_tipo="recuperacion_averia").values("tienda_id").annotate(
                v=Sum(F("cantidad") * F("producto__precio_compra"), output_field=_dec)
            )
        }

        # Compra de bonos por tienda (aparte de lo vendido).
        bonos_map = {
            r["tienda_id"]: (float(r["t"] or 0), r["n"])
            for r in bonos_qs.values("tienda_id").annotate(t=Sum("total"), n=Count("id"))
        }
        # Todas las tiendas de la empresa, también las que no vendieron: antes
        # una tienda con gastos y sin ventas no salía y su pérdida se perdía.
        from tiendas.models import Tienda
        todas = scope_qs(request, Tienda.objects.filter(es_bodega=False), campo_empresa="empresa")
        if tienda_id_f := request.query_params.get("tienda_id"):
            todas = todas.filter(id=tienda_id_f)
        nombres = dict(todas.values_list("id", "nombre"))
        ids = set(nombres) | set(ventas_map) | set(gastos_map) | set(dev_map) | set(bonos_map)

        tiendas = []
        for tid in ids:
            vd = ventas_map.get(tid, {"tienda__nombre": nombres.get(tid, "—"), "ventas_brutas": 0, "num_ventas": 0})
            ventas_brutas   = float(vd["ventas_brutas"] or 0)
            devuelto        = float(dev_map.get(tid, {}).get("total_devuelto") or 0)
            ingresos_netos  = ventas_brutas - devuelto
            cogs            = cogs_map.get(tid, 0)
            margen_bruto    = ingresos_netos - cogs
            total_gastos    = gastos_map.get(tid, 0)
            perdida_averias = max(0, danos_map.get(tid, 0) - recuperado_map.get(tid, 0))
            utilidad        = margen_bruto - total_gastos - perdida_averias

            tiendas.append({
                "tienda_id":          tid,
                "tienda_nombre":      vd["tienda__nombre"],
                "ventas_brutas":      ventas_brutas,
                "devoluciones":       devuelto,
                "ingresos_netos":     ingresos_netos,
                "costo_ventas":       cogs,
                "margen_bruto":       margen_bruto,
                "margen_bruto_pct":   round(margen_bruto / ingresos_netos * 100, 2) if ingresos_netos > 0 else 0.0,
                "gastos":             total_gastos,
                "perdida_averias":    perdida_averias,
                "utilidad_operativa": utilidad,
                "num_ventas":         vd["num_ventas"] or 0,
                "ticket":             round(ventas_brutas / vd["num_ventas"], 2) if vd["num_ventas"] else 0.0,
                "num_devoluciones":   dev_map.get(tid, {}).get("num_devoluciones") or 0,
                "bonos_vendidos":     bonos_map.get(tid, (0.0, 0))[0],
                "num_bonos_vendidos": bonos_map.get(tid, (0.0, 0))[1],
            })

        tiendas.sort(key=lambda x: (x["utilidad_operativa"], x["ventas_brutas"]), reverse=True)

        def _sum(key):
            return round(sum(t[key] for t in tiendas), 2)

        ingresos_total = _sum("ingresos_netos")
        margen_total   = _sum("margen_bruto")
        totales = {
            "ventas_brutas":      _sum("ventas_brutas"),
            "devoluciones":       _sum("devoluciones"),
            "ingresos_netos":     ingresos_total,
            "costo_ventas":       _sum("costo_ventas"),
            "margen_bruto":       margen_total,
            "margen_bruto_pct":   round(margen_total / ingresos_total * 100, 2) if ingresos_total > 0 else 0.0,
            "gastos":             _sum("gastos"),
            "perdida_averias":    _sum("perdida_averias"),
            "utilidad_operativa": _sum("utilidad_operativa"),
            "num_ventas":         _sum("num_ventas"),
            "bonos_vendidos":     _sum("bonos_vendidos"),
        }

        return Response({
            "periodo": {"desde": str(fecha_ini), "hasta": str(fecha_fin)},
            "tiendas": tiendas,
            "totales": totales,
        })


# ── Ventas por empleado ───────────────────────────────────────
class VentasPorEmpleadoView(APIView):
    """
    Ranking de ventas por empleado/cajero en el período.
    Parámetros: fecha_ini, fecha_fin, tienda_id (opcional).
    """
    permission_classes = [EsAdminOSupervisor]

    def get(self, request):
        today     = timezone.localdate()
        fecha_ini = request.query_params.get("fecha_ini") or today.replace(day=1).isoformat()
        fecha_fin = request.query_params.get("fecha_fin") or today.isoformat()
        tienda_id = request.query_params.get("tienda_id")

        ventas_qs = Venta.objects.filter(
            estado="completada",
            created_at__date__gte=fecha_ini, created_at__date__lte=fecha_fin,
        )
        ventas_qs = scope_qs(request, ventas_qs, tienda_id=tienda_id)
        # Compra de bonos aparte: no es venta (ver ventas.metodos.separar_bonos).
        ventas_todas = ventas_qs
        ventas_qs, bonos_qs = separar_bonos(ventas_todas)
        bonos_emp = {r["empleado_id"]: (float(r["t"] or 0), r["n"])
                     for r in bonos_qs.values("empleado_id").annotate(t=Sum("total"), n=Count("id"))}

        _dec = DecimalField(max_digits=12, decimal_places=2)

        data = (
            ventas_qs
            .values("empleado_id", "empleado__nombre", "empleado__apellido")
            .annotate(
                num_ventas       = Count("id"),
                total_ventas     = Sum("total"),
                total_descuentos = Sum("descuento_total"),
                venta_max        = Max("total"),
                venta_min        = Min("total"),
                ventas_efectivo  = Sum(Case(
                    When(metodo_pago="efectivo", then=F("total")),
                    default=Value(0), output_field=_dec,
                )),
                ventas_tarjeta   = Sum(Case(
                    When(metodo_pago="tarjeta", then=F("total")),
                    default=Value(0), output_field=_dec,
                )),
                ventas_transf    = Sum(Case(
                    When(metodo_pago="transferencia", then=F("total")),
                    default=Value(0), output_field=_dec,
                )),
                ventas_mixto     = Sum(Case(
                    When(metodo_pago="mixto", then=F("total")),
                    default=Value(0), output_field=_dec,
                )),
                ventas_credito   = Sum(Case(
                    When(metodo_pago="credito", then=F("total")),
                    default=Value(0), output_field=_dec,
                )),
            )
            .order_by("-total_ventas")
        )

        # Devoluciones agrupadas por empleado en el mismo período
        dev_qs = Devolucion.objects.filter(
            estado="procesada",
            created_at__date__gte=fecha_ini,
            created_at__date__lte=fecha_fin,
        )
        dev_qs = scope_qs(request, dev_qs, tienda_id=tienda_id)
        dev_map = {
            d["empleado_id"]: d
            for d in dev_qs.values("empleado_id").annotate(
                num_dev   = Count("id"),
                total_dev = Sum(IMPACTO_VENTAS),
            )
        }

        # Ventas por día por empleado (para sparkline)
        daily_map: dict = {}
        for row in (
            ventas_qs
            .values("empleado_id", dia=TruncDate("created_at", tzinfo=TZ))
            .annotate(total_dia=Sum("total"))
            .order_by("empleado_id", "dia")
        ):
            eid = row["empleado_id"]
            daily_map.setdefault(eid, []).append({
                "fecha": str(row["dia"]),
                "total": float(row["total_dia"] or 0),
            })

        # Por medio real: la parte de cada medio de las ventas mixtas y
        # con bono va a su medio (antes "mixto" era una columna aparte).
        medios_emp = ventas_por_metodo(ventas_qs, por="empleado_id")

        empleados = []
        for r in data:
            total  = float(r["total_ventas"] or 0)
            num    = r["num_ventas"] or 0
            nombre = f"{r['empleado__nombre'] or ''} {r['empleado__apellido'] or ''}".strip()
            eid    = r["empleado_id"]
            dev    = dev_map.get(eid, {})
            empleados.append({
                "empleado_id":         eid,
                "nombre":              nombre or "Sin asignar",
                "num_ventas":          num,
                "total_ventas":        total,
                "total_descuentos":    float(r["total_descuentos"] or 0),
                "promedio_venta":      round(total / num, 2) if num else 0.0,
                "venta_max":           float(r["venta_max"] or 0),
                "venta_min":           float(r["venta_min"] or 0),
                "ventas_efectivo":     float(medios_emp[eid]["efectivo"]["total"]),
                "ventas_tarjeta":      float(medios_emp[eid]["tarjeta"]["total"]),
                "ventas_transferencia":float(medios_emp[eid]["transferencia"]["total"]),
                "ventas_bono":         float(medios_emp[eid]["bono"]["total"]),
                "ventas_mixto":        0.0,   # ya repartido en los medios
                "ventas_credito":      float(medios_emp[eid]["credito"]["total"]),
                # Compra de bonos que hizo este vendedor (no entra en total_ventas).
                "bonos_vendidos_total":    bonos_emp.get(eid, (0.0, 0))[0],
                "bonos_vendidos_cantidad": bonos_emp.get(eid, (0.0, 0))[1],
                "num_devoluciones":    dev.get("num_dev") or 0,
                "total_devoluciones":  float(dev.get("total_dev") or 0),
                "ventas_por_dia":      daily_map.get(eid, []),
            })

        return Response({
            "periodo":   {"desde": str(fecha_ini), "hasta": str(fecha_fin), "tienda_id": tienda_id},
            "empleados": empleados,
        })


# ── Punto de Equilibrio ───────────────────────────────────────
class PuntoEquilibrioView(APIView):
    """
    Calcula el punto de equilibrio para el período indicado.

    Fórmula:
      Margen de contribución % = (Ingresos netos - COGS - Gastos variables) / Ingresos netos
      Punto de equilibrio      = Gastos fijos / Margen de contribución %

    El punto de equilibrio indica cuánto necesita vender la tienda/empresa
    para cubrir todos sus costos sin generar pérdidas.

    Parámetros: fecha_ini, fecha_fin (ISO), tienda_id (opcional).
    """
    permission_classes = [EsAdminOSupervisor]

    def get(self, request):
        today     = timezone.localdate()
        fecha_ini = request.query_params.get("fecha_ini") or today.replace(day=1).isoformat()
        fecha_fin = request.query_params.get("fecha_fin") or today.isoformat()
        tienda_id = request.query_params.get("tienda_id")

        ventas_qs = Venta.objects.filter(
            estado="completada",
            created_at__date__gte=fecha_ini, created_at__date__lte=fecha_fin,
        )
        dev_qs = Devolucion.objects.filter(
            estado="procesada",
            created_at__date__gte=fecha_ini, created_at__date__lte=fecha_fin,
        )
        gastos_qs = Gasto.objects.filter(
            fecha__gte=fecha_ini, fecha__lte=fecha_fin,
        )
        detalles_qs = DetalleVenta.objects.filter(
            venta__estado="completada",
            venta__created_at__date__gte=fecha_ini, venta__created_at__date__lte=fecha_fin,
        )

        ventas_qs, dev_qs, gastos_qs = scope_qs(
            request, ventas_qs, dev_qs, gastos_qs, tienda_id=tienda_id,
        )
        # Compra de bonos aparte: no es venta (ver ventas.metodos.separar_bonos).
        ventas_todas = ventas_qs
        ventas_qs, bonos_qs = separar_bonos(ventas_todas)
        detalles_qs = scope_qs(request, detalles_qs, campo_empresa="venta__tienda__empresa")
        if tienda_id:
            detalles_qs = detalles_qs.filter(venta__tienda_id=tienda_id)

        _dec = DecimalField(max_digits=15, decimal_places=2)

        # ── Ingresos netos ────────────────────────────────────
        ventas_brutas      = ventas_qs.aggregate(t=Sum("total"))["t"]          or Decimal("0")
        total_devoluciones = dev_qs.aggregate(t=Sum(IMPACTO_VENTAS))["t"]    or Decimal("0")
        ingresos_netos     = ventas_brutas - total_devoluciones

        # ── COGS ──────────────────────────────────────────────
        cogs = detalles_qs.aggregate(
            total=Sum(
                F("cantidad") * Coalesce(
                    F("costo_unitario"), F("producto__precio_compra"), output_field=_dec,
                ),
                output_field=_dec,
            )
        )["total"] or Decimal("0")

        # ── Gastos fijos y variables ──────────────────────────
        gastos_agg = gastos_qs.values("tipo_gasto").annotate(total=Sum("monto"))
        gastos_fijos     = Decimal("0")
        gastos_variables = Decimal("0")
        for g in gastos_agg:
            if g["tipo_gasto"] == "variable":
                gastos_variables += g["total"] or Decimal("0")
            else:
                gastos_fijos += g["total"] or Decimal("0")

        detalle_fijos = [
            {"categoria": g["categoria"], "total": float(g["total"])}
            for g in gastos_qs.filter(tipo_gasto="fijo")
            .values("categoria").annotate(total=Sum("monto")).order_by("-total")
        ]
        detalle_variables = [
            {"categoria": g["categoria"], "total": float(g["total"])}
            for g in gastos_qs.filter(tipo_gasto="variable")
            .values("categoria").annotate(total=Sum("monto")).order_by("-total")
        ]

        # ── Margen de contribución ────────────────────────────
        margen_contribucion = ingresos_netos - cogs - gastos_variables
        margen_contribucion_pct = (
            round(float(margen_contribucion) / float(ingresos_netos) * 100, 4)
            if ingresos_netos > 0 else 0.0
        )

        # ── Punto de equilibrio ───────────────────────────────
        if margen_contribucion_pct > 0:
            pe_ingresos = float(gastos_fijos) / (margen_contribucion_pct / 100)
        else:
            pe_ingresos = None  # no calculable: costos superan ingresos

        alcanzado  = pe_ingresos is not None and float(ingresos_netos) >= pe_ingresos
        excedente  = (
            round(float(ingresos_netos) - pe_ingresos, 2)
            if pe_ingresos is not None else None
        )

        return Response({
            "periodo": {
                "desde":     str(fecha_ini),
                "hasta":     str(fecha_fin),
                "tienda_id": tienda_id,
            },
            "ingresos_netos":           float(ingresos_netos),
            "costo_ventas":             float(cogs),
            "gastos_fijos":             float(gastos_fijos),
            "gastos_variables":         float(gastos_variables),
            "margen_contribucion":      float(margen_contribucion),
            "margen_contribucion_pct":  margen_contribucion_pct,
            "punto_equilibrio_ingresos": round(pe_ingresos, 2) if pe_ingresos is not None else None,
            "punto_equilibrio_alcanzado": alcanzado,
            "excedente_deficit":        excedente,
            "detalle_gastos_fijos":     detalle_fijos,
            "detalle_gastos_variables": detalle_variables,
        })


# ── Flujo de Caja ─────────────────────────────────────────────
class FlujoCajaView(APIView):
    """
    Flujo de caja por turno, con las mismas reglas del cierre de caja
    (caja.desglose_turno / SesionCajaSerializer):
      • Ventas de productos y compra de bonos van aparte; lo pagado con bonos
        no es plata nueva (se informa como "bonos_redimidos").
      • Abonos = a separados y a créditos; también los ingresos manuales.
      • Cambios y devoluciones cuentan en el turno en que se HICIERON (su hora
        entre la apertura y el cierre), no en el turno de la venta original.
      • Por medio: efectivo (lo que va al cajón) y otros (tarjeta, transferencia).
      • Fechas en hora de Colombia (antes un turno abierto después de las 7 p. m.
        salía con la fecha del día siguiente).
      • Faltantes y sobrantes por separado: un sobrante no tapa un faltante.
    Parámetros: fecha_ini, fecha_fin (ISO), tienda_id (opcional).
    """
    permission_classes = [EsAdminOSupervisor]

    MEDIOS = ("efectivo", "tarjeta", "transferencia")

    def get(self, request):
        today     = timezone.localdate()
        fecha_ini = request.query_params.get("fecha_ini") or today.replace(day=1).isoformat()
        fecha_fin = request.query_params.get("fecha_fin") or today.isoformat()
        tienda_id = request.query_params.get("tienda_id")

        err = _validar_rango(fecha_ini, fecha_fin)
        if err:
            return err
        return Response(self.construir(request, fecha_ini, fecha_fin, tienda_id))

    def construir(self, request, fecha_ini, fecha_fin, tienda_id):
        """Los datos del flujo (la pantalla y el Excel usan los mismos)."""
        from collections import defaultdict
        from ventas.metodos import separar_bonos

        sesiones_qs = SesionCaja.objects.filter(
            fecha_apertura__date__gte=fecha_ini,
            fecha_apertura__date__lte=fecha_fin,
        ).select_related("tienda", "empleado").order_by("fecha_apertura")
        sesiones_qs = scope_qs(request, sesiones_qs, campo_empresa="tienda__empresa", tienda_id=tienda_id)
        sesiones = list(sesiones_qs)
        ids = [s.id for s in sesiones]
        M = self.MEDIOS

        def medios():
            return {m: Decimal("0") for m in M}

        # ── Ventas: productos y compra de bonos, por medio real ──
        ventas = Venta.objects.filter(sesion_caja_id__in=ids, estado="completada")
        productos, bonos = separar_bonos(ventas)
        v_prod = ventas_por_metodo(productos, por="sesion_caja_id")
        v_bono = ventas_por_metodo(bonos, por="sesion_caja_id")

        # ── Movimientos de caja (abonos, ingresos, cancelaciones) ──
        movs = defaultdict(lambda: defaultdict(medios))
        for r in (MovimientoCaja.objects.filter(sesion_id__in=ids,
                  tipo__in=["abono_separado", "abono_credito", "ingreso_manual", "cancelacion_separado"])
                  .values("sesion_id", "tipo", "metodo_pago").annotate(t=Sum("monto"))):
            if r["metodo_pago"] in M:
                clave = {"abono_separado": "abonos", "abono_credito": "abonos",
                         "ingreso_manual": "ingresos", "cancelacion_separado": "cancelaciones"}[r["tipo"]]
                movs[r["sesion_id"]][clave][r["metodo_pago"]] += r["t"] or 0

        # ── Gastos por medio ──
        gastos = defaultdict(medios)
        gastos_otros = defaultdict(lambda: Decimal("0"))   # medios raros (no plata de caja)
        for r in (Gasto.objects.filter(sesion_caja_id__in=ids)
                  .values("sesion_caja_id", "metodo_pago").annotate(t=Sum("monto"))):
            if r["metodo_pago"] in M:
                gastos[r["sesion_caja_id"]][r["metodo_pago"]] += r["t"] or 0
            else:
                gastos_otros[r["sesion_caja_id"]] += r["t"] or 0

        # ── Cambios y devoluciones: en el turno en que se hicieron ──
        cambios = defaultdict(medios)     # diferencias que pagó el cliente
        devuelto = defaultdict(medios)    # plata que salió al cliente
        ahora = timezone.now()
        por_tienda = defaultdict(list)
        for s in sesiones:
            por_tienda[s.tienda_id].append(s)
        if sesiones:
            desde = min(s.fecha_apertura for s in sesiones)
            hasta = max((s.fecha_cierre or ahora) for s in sesiones)
            devs = (Devolucion.objects.filter(tienda_id__in=list(por_tienda), estado="procesada",
                                              created_at__gte=desde, created_at__lte=hasta)
                    .annotate(reemb=REEMBOLSADO)
                    .values("tienda_id", "created_at", "tipo", "tipo_diferencia", "diferencia",
                            "metodo_pago_diferencia", "metodo_devolucion", "reemb"))
            for d in devs:
                s = next((x for x in por_tienda[d["tienda_id"]]
                          if x.fecha_apertura <= d["created_at"] <= (x.fecha_cierre or ahora)), None)
                if s is None:
                    continue
                if d["tipo"] == "devolucion":
                    if d["metodo_devolucion"] in M:
                        devuelto[s.id][d["metodo_devolucion"]] += d["reemb"] or 0
                elif d["metodo_pago_diferencia"] in M:
                    dif = d["diferencia"] or 0
                    if d["tipo_diferencia"] == "cobrar":
                        cambios[s.id][d["metodo_pago_diferencia"]] += dif
                    elif d["tipo_diferencia"] == "devolver":
                        devuelto[s.id][d["metodo_pago_diferencia"]] += dif

        def f(x):
            return round(float(x or 0), 2)

        def de(grupo, sid):
            g = grupo.get(sid, {})
            return {m: Decimal(g.get(m, {}).get("total", 0) or 0) for m in M}

        filas = []
        tot = defaultdict(lambda: Decimal("0"))
        por_medio = medios()
        por_concepto = defaultdict(lambda: Decimal("0"))
        faltan, sobran = [], []
        for s in sesiones:
            vp, vb = de(v_prod, s.id), de(v_bono, s.id)
            redimidos = Decimal(v_prod.get(s.id, {}).get("bono", {}).get("total", 0) or 0)
            ab, ing = movs[s.id]["abonos"], movs[s.id]["ingresos"]
            canc = movs[s.id]["cancelaciones"]
            ca, dv, ga = cambios[s.id], devuelto[s.id], gastos[s.id]

            ent = {m: vp[m] + vb[m] + ab[m] + ing[m] + ca[m] for m in M}
            sal = {m: ga[m] + dv[m] + canc[m] for m in M}
            entradas_total = sum(ent.values())
            salidas_total = sum(sal.values()) + gastos_otros[s.id]
            for m in M:
                por_medio[m] += ent[m]
            for k, g in (("ventas", vp), ("bonos_vendidos", vb), ("abonos", ab),
                         ("ingresos", ing), ("cambios", ca)):
                por_concepto[k] += sum(g.values())
            por_concepto["bonos_redimidos"] += redimidos

            base = s.monto_inicial or Decimal("0")
            # Lo que debía haber en el cajón: el cierre guardado; si sigue
            # abierta, base + efectivo que entró − efectivo que salió.
            debia = (s.monto_final_sistema if s.estado == "cerrada" and s.monto_final_sistema is not None
                     else base + ent["efectivo"] - sal["efectivo"])
            dif = s.diferencia if s.estado == "cerrada" else None
            if dif is not None and dif <= -1:
                faltan.append((s.id, dif))
            elif dif is not None and dif >= 1:
                sobran.append((s.id, dif))

            ap = timezone.localtime(s.fecha_apertura)
            ci = timezone.localtime(s.fecha_cierre) if s.fecha_cierre else None
            filas.append({
                "sesion_id":     s.id,
                "fecha":         ap.date().isoformat(),
                "fecha_cierre":  ci.date().isoformat() if ci else None,
                "hora_apertura": ap.strftime("%H:%M"),
                "tienda_id":     s.tienda_id,
                "tienda_nombre": s.tienda.nombre,
                "empleado":      f"{s.empleado.nombre} {s.empleado.apellido}".strip() if s.empleado else None,
                "monto_inicial": f(base),
                "sin_base":      base == 0,
                "entradas": {
                    "total":    f(entradas_total),
                    "efectivo": f(ent["efectivo"]),
                    "otros":    f(ent["tarjeta"] + ent["transferencia"]),
                    "detalle": {
                        "ventas":         {m: f(vp[m]) for m in M},
                        "bonos_vendidos": {m: f(vb[m]) for m in M},
                        "abonos":         {m: f(ab[m]) for m in M},
                        "ingresos":       {m: f(ing[m]) for m in M},
                        "cambios":        {m: f(ca[m]) for m in M},
                    },
                    # Lo de antes (app sin actualizar).
                    "ventas_efectivo":      f(vp["efectivo"] + vb["efectivo"]),
                    "ventas_tarjeta":       f(vp["tarjeta"] + vb["tarjeta"]),
                    "ventas_transferencia": f(vp["transferencia"] + vb["transferencia"]),
                    "ventas_mixto":         0.0,
                    "abonos":               f(sum(ab.values()) + sum(ing.values())),
                    "cambios_cobrar":       f(sum(ca.values())),
                },
                "bonos_redimidos": f(redimidos),
                "salidas": {
                    "total":         f(salidas_total),
                    "efectivo":      f(sal["efectivo"]),
                    "otros":         f(sal["tarjeta"] + sal["transferencia"] + gastos_otros[s.id]),
                    "gastos":        f(sum(ga.values()) + gastos_otros[s.id]),
                    "devoluciones":  f(sum(dv.values())),
                    "cancelaciones": f(sum(canc.values())),
                    "detalle": {
                        "gastos":        {m: f(ga[m]) for m in M},
                        "devoluciones":  {m: f(dv[m]) for m in M},
                        "cancelaciones": {m: f(canc[m]) for m in M},
                    },
                },
                "flujo_sesion":        f(entradas_total - salidas_total),
                "cuadre": {
                    "base":     f(base),
                    "debia":    f(debia),
                    "contado":  f(s.monto_final_real) if s.monto_final_real is not None else None,
                },
                "monto_final_sistema": f(s.monto_final_sistema) if s.monto_final_sistema is not None else None,
                "monto_final_real":    f(s.monto_final_real) if s.monto_final_real is not None else None,
                "diferencia":          f(dif) if dif is not None else None,
                "estado":              s.estado,
            })
            tot["entradas"] += entradas_total
            tot["salidas"] += salidas_total
            tot["gastos"] += sum(ga.values()) + gastos_otros[s.id]
            tot["devoluciones"] += sum(dv.values()) + sum(canc.values())

        falt_total = sum((d for _, d in faltan), Decimal("0"))
        sobr_total = sum((d for _, d in sobran), Decimal("0"))
        return {
            "periodo": {"desde": str(fecha_ini), "hasta": str(fecha_fin), "tienda_id": tienda_id},
            "resumen": {
                "total_entradas":    f(tot["entradas"]),
                "total_salidas":     f(tot["salidas"]),
                "flujo_neto":        f(tot["entradas"] - tot["salidas"]),
                "gastos":            f(tot["gastos"]),
                "devoluciones":      f(tot["devoluciones"]),
                # Lo de antes: faltantes y sobrantes sumados (se tapan entre sí).
                "total_diferencias": f(falt_total + sobr_total),
                "faltantes": {"total": f(falt_total), "turnos": [i for i, _ in faltan]},
                "sobrantes": {"total": f(sobr_total), "turnos": [i for i, _ in sobran]},
                "por_medio":    {m: f(por_medio[m]) for m in M},
                "por_concepto": {k: f(v) for k, v in por_concepto.items()},
                "num_sesiones": len(filas),
                "abiertas":     sum(1 for s in sesiones if s.estado == "abierta"),
                "varias_tiendas": len(por_tienda) > 1,
            },
            "sesiones":                   filas,
            "advertencia_cajas_abiertas": _cajas_abiertas(request, tienda_id, fecha_fin),
        }


# ── Top Clientes ─────────────────────────────────────────────
class TopClientesView(APIView):
    """
    Ranking de los mejores clientes por monto comprado.
    Parámetros: tienda_id (opcional), fecha (para vista diaria),
                fecha_ini + fecha_fin (para vista por rango), limite (default 5).
    """
    permission_classes = [EsAdminSupervisorOCajero]

    def get(self, request):
        from clientes.models import TierConfig

        tienda_id = request.query_params.get('tienda_id')
        fecha_ini = request.query_params.get('fecha_ini')
        fecha_fin = request.query_params.get('fecha_fin')
        fecha     = request.query_params.get('fecha')
        try:
            limite = int(request.query_params.get('limite', 5))
        except (TypeError, ValueError):
            limite = 5

        if request.user.rol == 'cajero':
            tienda_id = str(request.user.tienda_id)

        qs = Venta.objects.filter(estado='completada', cliente__isnull=False)
        qs = scope_qs(request, qs, tienda_id=tienda_id)

        if fecha_ini and fecha_fin:
            qs = qs.filter(created_at__date__gte=fecha_ini, created_at__date__lte=fecha_fin)
        elif fecha:
            qs = qs.filter(created_at__date=fecha)

        top = list(
            qs.values(
                'cliente_id',
                'cliente__nombre',
                'cliente__apellido',
                'cliente__total_acumulado',
            )
            .annotate(
                total_periodo=Sum('total'),
                num_compras=Count('id'),
            )
            .order_by('-total_periodo')[:limite]
        )

        empresa = None if es_superadmin(request) else get_empresa(request)
        tiers = (
            list(TierConfig.objects.filter(empresa=empresa, activo=True).order_by('-umbral_min'))
            if empresa else []
        )

        def _tier(acum):
            for t in tiers:
                if acum >= t.umbral_min and (t.umbral_max is None or acum < t.umbral_max):
                    return {
                        'id': t.id, 'nombre': t.nombre,
                        'color_hex': t.color_hex, 'descuento_pct': float(t.descuento_pct),
                    }
            return None

        result = []
        for c in top:
            acum = float(c['cliente__total_acumulado'] or 0)
            nombre = (
                f"{c['cliente__nombre'] or ''} {c['cliente__apellido'] or ''}".strip()
                or 'Sin nombre'
            )
            result.append({
                'cliente_id':      c['cliente_id'],
                'nombre':          nombre,
                'total_periodo':   float(c['total_periodo'] or 0),
                'num_compras':     c['num_compras'],
                'total_acumulado': acum,
                'tier':            _tier(acum),
            })

        return Response(result)


# ── Exportación a Excel ───────────────────────────────────────
def _xlsx_safe(val):
    """Evita formula injection en xlsx: prefija apostrofe a strings que empiezan con =+-@."""
    if isinstance(val, str) and val and val[0] in ('=', '+', '-', '@'):
        return "'" + val
    return val


# Helpers de estilo
_NAVY    = "1E3A5F"
_BLUE    = "2E6DA4"
_GRAY    = "F2F2F2"
_GREEN   = "1E7E34"
_RED     = "B22222"
_FMT_CUR = '#,##0.00'
_FMT_PCT = '0.00%'


def _hdr(ws, row, col, value, bold=True, bg=None, color="FFFFFF", size=11, fmt=None):
    cell = ws.cell(row=row, column=col, value=_xlsx_safe(value))
    cell.font = Font(bold=bold, color=color, size=size)
    if bg:
        cell.fill = PatternFill("solid", fgColor=bg)
    cell.alignment = Alignment(horizontal="left", vertical="center")
    if fmt:
        cell.number_format = fmt
    return cell


def _val(ws, row, col, value, bold=False, color="000000", fmt=_FMT_CUR, bg=None):
    cell = ws.cell(row=row, column=col, value=value)
    cell.font = Font(bold=bold, color=color)
    cell.number_format = fmt
    cell.alignment = Alignment(horizontal="right", vertical="center")
    if bg:
        cell.fill = PatternFill("solid", fgColor=bg)
    return cell


def _build_estado_resultados_sheet(ws, data):
    ws.column_dimensions["A"].width = 38
    ws.column_dimensions["B"].width = 18

    r = 1
    ws.merge_cells(f"A{r}:B{r}")
    _hdr(ws, r, 1, "ESTADO DE RESULTADOS", bold=True, bg=_NAVY, size=13)
    r += 1
    ws.merge_cells(f"A{r}:B{r}")
    periodo = f"{data['periodo']['desde']}  →  {data['periodo']['hasta']}"
    _hdr(ws, r, 1, periodo, bold=False, bg=_NAVY, color="CCDDEE", size=10)
    r += 2

    # Ingresos
    ws.merge_cells(f"A{r}:B{r}")
    _hdr(ws, r, 1, "INGRESOS", bold=True, bg=_BLUE, size=11)
    r += 1
    ing = data["ingresos"]
    rows_ing = [
        ("Ventas brutas",          ing["ventas_brutas"],      False),
        ("(-) Descuentos",        -ing["menos_descuentos"],   False),
        ("(-) Devoluciones",      -ing["menos_devoluciones"], False),
        (">> Ingresos netos",      ing["ingresos_netos"],     True),
        ("Impuestos cobrados",     ing["impuestos_cobrados"], False),
    ]
    for label, val, bold in rows_ing:
        _hdr(ws, r, 1, label, bold=bold, bg=_GRAY if bold else None)
        color = _GREEN if val >= 0 else _RED
        _val(ws, r, 2, val, bold=bold, color=color, bg=_GRAY if bold else None)
        r += 1

    r += 1
    # Costo de ventas
    ws.merge_cells(f"A{r}:B{r}")
    _hdr(ws, r, 1, "COSTO DE VENTAS", bold=True, bg=_BLUE, size=11)
    r += 1
    _hdr(ws, r, 1, "Costo de ventas (COGS)")
    _val(ws, r, 2, -data["costo_ventas"], color=_RED)
    r += 1
    _hdr(ws, r, 1, ">> Margen bruto", bold=True, bg=_GRAY)
    _val(ws, r, 2, data["margen_bruto"], bold=True,
         color=_GREEN if data["margen_bruto"] >= 0 else _RED, bg=_GRAY)
    r += 1
    _hdr(ws, r, 1, f"  Margen bruto %", bold=False, color="555555")
    _val(ws, r, 2, data["margen_bruto_pct"] / 100, fmt=_FMT_PCT, color="555555")
    r += 2

    # Gastos operativos
    ws.merge_cells(f"A{r}:B{r}")
    _hdr(ws, r, 1, "GASTOS OPERATIVOS", bold=True, bg=_BLUE, size=11)
    r += 1
    for g in data["gastos_operativos"]["detalle"]:
        cat = g["categoria"] or "Sin categoría"
        _hdr(ws, r, 1, f"  {cat.capitalize()}")
        _val(ws, r, 2, -g["total"], color=_RED)
        r += 1
    _hdr(ws, r, 1, ">> Total gastos operativos", bold=True, bg=_GRAY)
    _val(ws, r, 2, -data["gastos_operativos"]["total"], bold=True, color=_RED, bg=_GRAY)
    r += 2

    # Averías
    ws.merge_cells(f"A{r}:B{r}")
    _hdr(ws, r, 1, "AVERÍAS / DAÑOS", bold=True, bg=_BLUE, size=11)
    r += 1
    av = data["averias"]
    _hdr(ws, r, 1, "  Pérdidas brutas por daños")
    _val(ws, r, 2, -av["perdidas_brutas"], color=_RED)
    r += 1
    _hdr(ws, r, 1, "  (+) Valor recuperado")
    _val(ws, r, 2, av["valor_recuperado"], color=_GREEN)
    r += 1
    _hdr(ws, r, 1, ">> Pérdida neta por averías", bold=True, bg=_GRAY)
    _val(ws, r, 2, -av["perdida_neta"], bold=True, color=_RED, bg=_GRAY)
    r += 2

    # Resultado
    ws.merge_cells(f"A{r}:B{r}")
    _hdr(ws, r, 1, "RESULTADO", bold=True, bg=_NAVY, size=11)
    r += 1
    uo = data["utilidad_operativa"]
    _hdr(ws, r, 1, "UTILIDAD OPERATIVA", bold=True, bg=_NAVY, color="FFFFFF", size=12)
    _val(ws, r, 2, uo, bold=True,
         color=_GREEN if uo >= 0 else _RED, bg=_NAVY, fmt=_FMT_CUR)
    ws.cell(row=r, column=2).font = Font(bold=True, color=_GREEN if uo >= 0 else _RED, size=12)
    r += 1
    _hdr(ws, r, 1, "  Margen operativo %", bold=False, color="AAAAAA")
    _val(ws, r, 2, data["utilidad_operativa_pct"] / 100, fmt=_FMT_PCT, color="AAAAAA")
    r += 1
    _hdr(ws, r, 1, f"  N° ventas: {data['ingresos']['num_ventas']}  |  "
                   f"N° devoluciones: {data['ingresos']['num_devoluciones']}")


def _build_flujo_caja_sheet(ws, data):
    """Los mismos datos y columnas de la pantalla de Flujo de caja: lo que
    entró por medio y por concepto, lo que salió, el cuadre del cajón y el
    faltante o sobrante (aparte, para que uno no tape al otro)."""
    cols = [
        ("Turno", 8), ("Fecha", 11), ("Tienda", 20), ("Cajero", 18), ("Base", 12),
        ("Entró efectivo", 14), ("Entró tarjeta", 13), ("Entró transferencia", 15),
        ("Ventas", 13), ("Compra de bonos", 14), ("Abonos", 12), ("Cobrado en cambios", 14),
        ("Salió", 12), ("Flujo", 13), ("Debía haber", 13), ("Contado", 13),
        ("Faltante / sobrante", 15), ("Sin base", 9), ("Estado", 10),
    ]
    n = len(cols)
    ultima = get_column_letter(n)
    ws.row_dimensions[1].height = 22
    ws.merge_cells(f"A1:{ultima}1")
    _hdr(ws, 1, 1, "FLUJO DE CAJA", bold=True, bg=_NAVY, size=13)
    ws.merge_cells(f"A2:{ultima}2")
    _hdr(ws, 2, 1, f"{data['periodo']['desde']}  →  {data['periodo']['hasta']}",
         bold=False, bg=_NAVY, color="CCDDEE", size=10)
    for i, (c, w) in enumerate(cols, 1):
        ws.column_dimensions[get_column_letter(i)].width = w
        _hdr(ws, 3, i, c, bold=True, bg=_BLUE, size=10)

    def suma(d):
        return round(sum(d.values()), 2)

    r = 4
    for s in data["sesiones"]:
        ent, sal, det = s["entradas"], s["salidas"], s["entradas"]["detalle"]
        porm = {m: sum(det[k][m] for k in det) for m in ("efectivo", "tarjeta", "transferencia")}
        fecha = s["fecha"] if not s["fecha_cierre"] or s["fecha_cierre"] == s["fecha"] \
            else f"{s['fecha']} → {s['fecha_cierre']}"
        fila = [
            s["sesion_id"], fecha, s["tienda_nombre"], s["empleado"] or "", s["monto_inicial"],
            porm["efectivo"], porm["tarjeta"], porm["transferencia"],
            suma(det["ventas"]), suma(det["bonos_vendidos"]),
            suma(det["abonos"]) + suma(det["ingresos"]), suma(det["cambios"]),
            -sal["total"], s["flujo_sesion"],
            s["cuadre"]["debia"], s["cuadre"]["contado"], s["diferencia"],
            "Sí" if s["sin_base"] else "", "Abierta" if s["estado"] == "abierta" else "Cerrada",
        ]
        for c_idx, val in enumerate(fila, 1):
            cell = ws.cell(row=r, column=c_idx, value=_xlsx_safe(val) if isinstance(val, str) else val)
            if 5 <= c_idx <= 17 and isinstance(val, (int, float)):
                cell.number_format = _FMT_CUR
                cell.alignment = Alignment(horizontal="right")
                if c_idx == 14:
                    cell.font = Font(color=_GREEN if val >= 0 else _RED, bold=True)
                if c_idx == 17 and abs(val) >= 1:
                    # Faltante en rojo, sobrante en ámbar: los dos son descuadres.
                    cell.font = Font(color=_RED if val < 0 else "B45309", bold=True)
        r += 1

    res = data["resumen"]
    ws.merge_cells(f"A{r}:D{r}")
    _hdr(ws, r, 1, "TOTALES", bold=True, bg=_GRAY)
    pm = res["por_medio"]
    pc = res["por_concepto"]
    tot = {6: pm["efectivo"], 7: pm["tarjeta"], 8: pm["transferencia"],
           9: pc.get("ventas", 0), 10: pc.get("bonos_vendidos", 0),
           11: pc.get("abonos", 0) + pc.get("ingresos", 0), 12: pc.get("cambios", 0),
           13: -res["total_salidas"], 14: res["flujo_neto"]}
    for c_idx, val in tot.items():
        cell = ws.cell(row=r, column=c_idx, value=val)
        cell.number_format = _FMT_CUR
        cell.font = Font(bold=True, color=_GREEN if val >= 0 else _RED)
        cell.fill = PatternFill("solid", fgColor=_GRAY)
        cell.alignment = Alignment(horizontal="right")
    r += 2
    for etiqueta, val, color in (
        ("Faltantes en cierres", res["faltantes"]["total"], _RED),
        ("Sobrantes en cierres", res["sobrantes"]["total"], "B45309"),
        ("Pagado con bonos (no es plata nueva)", pc.get("bonos_redimidos", 0), "555555"),
    ):
        ws.merge_cells(f"A{r}:D{r}")
        _hdr(ws, r, 1, etiqueta, bold=True)
        cell = ws.cell(row=r, column=5, value=val)
        cell.number_format = _FMT_CUR
        cell.font = Font(bold=True, color=color)
        r += 1


# ── Rentabilidad por Producto ─────────────────────────────────
class RentabilidadProductosView(APIView):
    """
    Margen bruto por producto en un período.
    Usa costo_unitario capturado en DetalleVenta al momento de la venta.
    Parámetros: fecha_ini, fecha_fin, tienda_id (opcional), limite (default 50).
    """
    permission_classes = [EsAdminOSupervisor]

    def get(self, request):
        from django.db.models import ExpressionWrapper, DecimalField as OrmDecimal, Value
        from django.db.models.functions import Coalesce

        today     = timezone.localdate()
        fecha_ini = request.query_params.get("fecha_ini") or today.replace(day=1).isoformat()
        fecha_fin = request.query_params.get("fecha_fin") or today.isoformat()
        tienda_id = request.query_params.get("tienda_id")
        try:
            limite = int(request.query_params.get("limite", 50))
        except (TypeError, ValueError):
            limite = 50

        qs = DetalleVenta.objects.filter(
            venta__estado="completada",
            venta__created_at__date__gte=fecha_ini,
            venta__created_at__date__lte=fecha_fin,
            producto__isnull=False,
        )
        qs = scope_qs(request, qs, campo_empresa="venta__tienda__empresa")
        if tienda_id:
            qs = qs.filter(venta__tienda_id=tienda_id)

        costo_expr = ExpressionWrapper(
            Coalesce(
                F("costo_unitario"),
                F("producto__precio_compra"),
                Value(Decimal("0")),
            ) * F("cantidad"),
            output_field=OrmDecimal(max_digits=14, decimal_places=2),
        )
        utilidad_expr = ExpressionWrapper(
            Sum("subtotal") - Sum(costo_expr),
            output_field=OrmDecimal(max_digits=14, decimal_places=2),
        )

        rows = (
            qs
            .values("producto_id", "producto__nombre", "producto__categoria__nombre")
            .annotate(
                cantidad_vendida=Sum("cantidad"),
                ingresos=Sum("subtotal"),
                costo_total=Sum(costo_expr),
                utilidad_sql=utilidad_expr,
            )
            .order_by("-utilidad_sql")[:limite]
        )

        productos = []
        for r in rows:
            ingresos    = float(r["ingresos"]    or 0)
            costo_total = float(r["costo_total"] or 0)
            utilidad    = ingresos - costo_total
            margen      = round(utilidad / ingresos * 100, 2) if ingresos else 0.0
            productos.append({
                "producto_id":       r["producto_id"],
                "nombre":            r["producto__nombre"],
                "categoria":         r["producto__categoria__nombre"] or "Sin categoría",
                "cantidad_vendida":  float(r["cantidad_vendida"] or 0),
                "ingresos":          round(ingresos, 2),
                "costo_total":       round(costo_total, 2),
                "utilidad":          round(utilidad, 2),
                "margen_pct":        margen,
                "tiene_costo":       costo_total > 0,
            })

        # Productos activos sin precio de compra: su ganancia sale igual a lo
        # vendido. Se avisa para que los corrijan en Inventario.
        from productos.models import Producto
        cat = scope_qs(request, Producto.objects.filter(activo=True), campo_empresa="empresa")
        if tienda_id:
            cat = cat.filter(inventarios__tienda_id=tienda_id).distinct()
        sin_costo = cat.filter(precio_compra__lte=0)

        return Response({
            "periodo":   {"desde": str(fecha_ini), "hasta": str(fecha_fin), "tienda_id": tienda_id},
            "productos": productos,
            "sin_costo": {
                "cantidad":        sin_costo.count(),
                "total_productos": cat.count(),
                "nombres":         list(sin_costo.order_by("nombre").values_list("nombre", flat=True)[:100]),
            },
        })


class ExportarContabilidadView(APIView):
    """
    Exporta reportes de contabilidad a Excel.
    Parámetro requerido: tipo = "estado-resultados" | "flujo-caja"
    Mismos parámetros de fecha que las vistas JSON correspondientes.
    """
    permission_classes = [EsAdminOSupervisor]

    def get(self, request):
        import traceback
        tipo      = request.query_params.get("tipo", "estado-resultados")
        today     = timezone.localdate()
        fecha_ini = request.query_params.get("fecha_ini") or today.replace(day=1).isoformat()
        fecha_fin = request.query_params.get("fecha_fin") or today.isoformat()
        tienda_id = request.query_params.get("tienda_id")

        cajas = _cajas_abiertas(request, tienda_id, fecha_fin)
        if cajas:
            nombres = ", ".join(c["tienda"] for c in cajas)
            return Response({
                "error": (
                    f"Hay cajas abiertas en: {nombres}. "
                    "Ciérralas antes de exportar el reporte para evitar datos incompletos."
                ),
                "cajas_abiertas": cajas,
            }, status=409)

        try:
            wb = Workbook()
            ws = wb.active

            if tipo == "estado-resultados":
                ws.title = "Estado de Resultados"
                data = self._get_estado_resultados(request, fecha_ini, fecha_fin, tienda_id)
                _build_estado_resultados_sheet(ws, data)
                nombre = f"estado_resultados_{fecha_ini}_{fecha_fin}.xlsx"

            elif tipo == "flujo-caja":
                ws.title = "Flujo de Caja"
                data = self._get_flujo_caja(request, fecha_ini, fecha_fin, tienda_id)
                _build_flujo_caja_sheet(ws, data)
                nombre = f"flujo_caja_{fecha_ini}_{fecha_fin}.xlsx"

            else:
                return Response({"error": "tipo inválido. Usa: estado-resultados | flujo-caja"}, status=400)

            response = HttpResponse(
                content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            )
            response["Content-Disposition"] = f'attachment; filename="{nombre}"'
            wb.save(response)
            return response

        except Exception as exc:
            return Response({"error": str(exc), "detalle": traceback.format_exc()}, status=500)


    # ── Lógica reutilizada de EstadoResultadosView ────────────
    def _get_estado_resultados(self, request, fecha_ini, fecha_fin, tienda_id):
        ventas_qs = Venta.objects.filter(
            estado="completada",
            created_at__date__gte=fecha_ini, created_at__date__lte=fecha_fin,
        )
        dev_qs = Devolucion.objects.filter(
            estado="procesada",
            created_at__date__gte=fecha_ini, created_at__date__lte=fecha_fin,
        )
        gastos_qs = Gasto.objects.filter(
            fecha__gte=fecha_ini, fecha__lte=fecha_fin,
        )
        detalles_qs = DetalleVenta.objects.filter(
            venta__estado="completada",
            venta__created_at__date__gte=fecha_ini, venta__created_at__date__lte=fecha_fin,
        )
        mov_qs = MovimientoInventario.objects.filter(
            created_at__date__gte=fecha_ini, created_at__date__lte=fecha_fin,
        )
        ventas_qs, dev_qs, gastos_qs, mov_qs = scope_qs(
            request, ventas_qs, dev_qs, gastos_qs, mov_qs, tienda_id=tienda_id,
        )
        # Compra de bonos aparte: no es venta (ver ventas.metodos.separar_bonos).
        ventas_todas = ventas_qs
        ventas_qs, bonos_qs = separar_bonos(ventas_todas)
        detalles_qs = scope_qs(request, detalles_qs, campo_empresa="venta__tienda__empresa")
        if tienda_id:
            detalles_qs = detalles_qs.filter(venta__tienda_id=tienda_id)

        _dec = DecimalField(max_digits=15, decimal_places=2)

        agg_v = ventas_qs.aggregate(
            bruto=Sum("total"), descuentos=Sum("descuento_total"),
            impuestos=Sum("impuesto_total"), num=Count("id"),
        )
        ventas_brutas    = agg_v["bruto"]     or Decimal("0")
        total_descuentos = agg_v["descuentos"] or Decimal("0")
        total_impuestos  = agg_v["impuestos"]  or Decimal("0")
        num_ventas       = agg_v["num"]        or 0

        agg_d = dev_qs.aggregate(total=Sum(IMPACTO_VENTAS), num=Count("id"))
        total_devoluciones = agg_d["total"] or Decimal("0")
        num_devoluciones   = agg_d["num"]   or 0
        ingresos_netos     = ventas_brutas - total_devoluciones

        cogs = detalles_qs.aggregate(
            total=Sum(
                F("cantidad") * Coalesce(F("costo_unitario"), F("producto__precio_compra"), output_field=_dec),
                output_field=_dec,
            )
        )["total"] or Decimal("0")

        margen_bruto     = ingresos_netos - cogs
        margen_bruto_pct = (
            round(float(margen_bruto) / float(ingresos_netos) * 100, 2)
            if ingresos_netos > 0 else 0.0
        )

        total_gastos   = gastos_qs.aggregate(t=Sum("monto"))["t"] or Decimal("0")
        gastos_detalle = [
            {"categoria": g["categoria"], "total": float(g["total"]), "cantidad": g["cantidad"]}
            for g in gastos_qs.values("categoria")
            .annotate(total=Sum("monto"), cantidad=Count("id")).order_by("-total")
        ]

        _v = lambda qs: qs.aggregate(
            v=Sum(F("cantidad") * F("producto__precio_compra"), output_field=_dec)
        )["v"] or Decimal("0")
        perdidas_brutas      = _v(mov_qs.filter(tipo="dano"))
        valor_recuperado     = _v(mov_qs.filter(referencia_tipo="recuperacion_averia"))
        perdida_neta_averias = max(Decimal("0"), perdidas_brutas - valor_recuperado)

        utilidad_operativa     = margen_bruto - total_gastos - perdida_neta_averias
        utilidad_operativa_pct = (
            round(float(utilidad_operativa) / float(ingresos_netos) * 100, 2)
            if ingresos_netos > 0 else 0.0
        )

        return {
            "periodo": {"desde": str(fecha_ini), "hasta": str(fecha_fin), "tienda_id": tienda_id},
            "ingresos": {
                "ventas_brutas": float(ventas_brutas), "menos_descuentos": float(total_descuentos),
                "menos_devoluciones": float(total_devoluciones), "ingresos_netos": float(ingresos_netos),
                "impuestos_cobrados": float(total_impuestos),
                "num_ventas": num_ventas, "num_devoluciones": num_devoluciones,
            },
            "costo_ventas": float(cogs),
            "margen_bruto": float(margen_bruto), "margen_bruto_pct": margen_bruto_pct,
            "gastos_operativos": {"total": float(total_gastos), "detalle": gastos_detalle},
            "averias": {
                "perdidas_brutas": float(perdidas_brutas), "valor_recuperado": float(valor_recuperado),
                "perdida_neta": float(perdida_neta_averias),
            },
            "utilidad_operativa": float(utilidad_operativa),
            "utilidad_operativa_pct": utilidad_operativa_pct,
        }

    # ── Lógica reutilizada de FlujoCajaView ──────────────────
    def _get_flujo_caja(self, request, fecha_ini, fecha_fin, tienda_id):
        # Los mismos datos de la pantalla: antes era una copia aparte que
        # contaba los cambios en otro turno y dejaba por fuera los abonos de
        # créditos.
        return FlujoCajaView().construir(request, fecha_ini, fecha_fin, tienda_id)


# ── Panel del Dashboard (celular): día, mes o año en una consulta ──
class PanelContabilidadView(APIView):
    """
    GET reportes/panel/?tipo=dia|semana|mes|anio&fecha=YYYY-MM-DD&tienda_id=
    GET reportes/panel/?tipo=rango&fecha=YYYY-MM-DD&hasta=YYYY-MM-DD&tienda_id=
    [fecha] es cualquier día dentro del período (por defecto hoy).
    Ver contabilidad/panel.py.
    """
    permission_classes = [EsAdminOSupervisor]

    def get(self, request):
        from datetime import date as _date
        from .panel import construir_panel

        tipo = request.query_params.get("tipo", "dia")
        if tipo not in ("dia", "semana", "mes", "anio", "rango"):
            return Response({"error": "tipo debe ser dia, semana, mes, anio o rango."}, status=400)
        hoy = timezone.localdate()
        try:
            fecha = _date.fromisoformat(request.query_params.get("fecha") or str(hoy))
        except ValueError:
            return Response({"error": "fecha inválida (YYYY-MM-DD)."}, status=400)
        hasta = None
        if tipo == "rango":
            try:
                hasta = _date.fromisoformat(request.query_params.get("hasta") or str(fecha))
            except ValueError:
                return Response({"error": "hasta inválida (YYYY-MM-DD)."}, status=400)
            if abs((hasta - fecha).days) > MAX_DIAS_RANGO:
                return Response({"error": f"El rango no puede pasar de {MAX_DIAS_RANGO} días."}, status=400)
        tienda_id = request.query_params.get("tienda_id") or None
        data = construir_panel(request, tipo, fecha, tienda_id, hoy, hasta)
        data["advertencia_cajas_abiertas"] = _cajas_abiertas(request, tienda_id, data["hasta"])
        return Response(data)
