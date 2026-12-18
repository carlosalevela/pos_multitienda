from datetime import timedelta
from decimal import Decimal

from django.db import IntegrityError, transaction
from django.db.models import Q, Sum
from django.utils import timezone
from rest_framework import generics
from rest_framework.pagination import LimitOffsetPagination
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from bonos.models import Bono
from contabilidad.models import Gasto
from core.permissions import EsAdminOSupervisor, es_superadmin, get_empresa
from devoluciones.models import Devolucion, REEMBOLSADO
from ventas.models import PagoVenta, Venta

from .models import SesionCaja, contar_pagos
from .serializers import (
    AbrirCajaSerializer, CerrarCajaSerializer,
    SesionCajaListaSerializer, SesionCajaResumenSerializer, SesionCajaSerializer,
)


# ── Abrir caja ────────────────────────────────────────────────
class AbrirCajaView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        serializer = AbrirCajaSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=400)

        tienda_id = request.user.tienda_id
        if not tienda_id:
            return Response(
                {"error": "Este usuario no tiene una tienda asignada."}, status=400
            )

        if not es_superadmin(request):
            empresa = get_empresa(request)
            if request.user.tienda.empresa != empresa:
                return Response(
                    {"error": "La tienda asignada no pertenece a tu empresa."}, status=403
                )

        monto_inicial  = serializer.validated_data["monto_inicial"]
        sesion_abierta = SesionCaja.objects.filter(
            tienda_id=tienda_id, estado="abierta"
        ).first()

        if sesion_abierta:
            return Response({
                "error":      "Ya existe una caja abierta en esta tienda.",
                "sesion_id":  sesion_abierta.id,
                "abierta_por": (
                    f"{sesion_abierta.empleado.nombre} {sesion_abierta.empleado.apellido}"
                    if sesion_abierta.empleado else "Desconocido"
                ),
                "desde": timezone.localtime(sesion_abierta.fecha_apertura),
            }, status=400)

        try:
            sesion = SesionCaja.objects.create(
                tienda_id=tienda_id,
                empleado=request.user,
                monto_inicial=monto_inicial,
                estado="abierta",
            )
        except IntegrityError:
            return Response(
                {"error": "Ya existe una caja abierta en esta tienda."}, status=400
            )

        return Response({
            "detail":         "Caja abierta correctamente.",
            "sesion_id":      sesion.id,
            "tienda_id":      tienda_id,
            "monto_inicial":  float(monto_inicial),
            "fecha_apertura": timezone.localtime(sesion.fecha_apertura),
        }, status=201)


# ── Cerrar caja ───────────────────────────────────────────────
class CerrarCajaView(APIView):
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request, pk):
        try:
            filtro = {} if es_superadmin(request) else {"tienda__empresa": get_empresa(request)}
            sesion = SesionCaja.objects.select_for_update().get(pk=pk, **filtro)
        except SesionCaja.DoesNotExist:
            return Response({"error": "Sesión de caja no encontrada."}, status=404)

        if sesion.estado == "cerrada":
            return Response({"error": "Esta caja ya está cerrada."}, status=400)

        if not es_superadmin(request) and request.user.rol == "cajero":
            if sesion.tienda_id != request.user.tienda_id:
                return Response(
                    {"error": "No tienes permiso para cerrar esta caja."}, status=403
                )

        serializer = CerrarCajaSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=400)

        monto_real    = serializer.validated_data["monto_final_real"]
        observaciones = serializer.validated_data.get("observaciones", "")
        base_queda    = serializer.validated_data.get("base_queda")

        # Efectivo de ventas normales
        v_ef_puro = Venta.objects.filter(
            sesion_caja=sesion, estado="completada", metodo_pago="efectivo"
        ).aggregate(t=Sum("total"))["t"] or Decimal("0")
        # Efectivo de ventas mixto — usar PagoVenta si existe, total completo si no (retrocompat)
        mixto_qs_c = Venta.objects.filter(sesion_caja=sesion, estado="completada", metodo_pago="mixto")
        mixto_ids_con_pago_c = PagoVenta.objects.filter(venta__in=mixto_qs_c).values("venta_id")
        v_mixto_ef_c     = PagoVenta.objects.filter(venta__in=mixto_qs_c, metodo="efectivo").aggregate(t=Sum("monto"))["t"] or Decimal("0")
        v_mixto_legacy_c = mixto_qs_c.exclude(id__in=mixto_ids_con_pago_c).aggregate(t=Sum("total"))["t"] or Decimal("0")
        # Efectivo del faltante en ventas bono+efectivo (total - porción bono, robusto ante PagoVenta faltantes)
        bono_ef_qs_c    = Venta.objects.filter(sesion_caja=sesion, estado="completada", metodo_pago="bono_efectivo")
        bono_ef_total_c = bono_ef_qs_c.aggregate(t=Sum("total"))["t"] or Decimal("0")
        bono_ef_bono_c  = PagoVenta.objects.filter(venta__in=bono_ef_qs_c, metodo="bono").aggregate(t=Sum("monto"))["t"] or Decimal("0")
        v_bono_ef_c     = bono_ef_total_c - bono_ef_bono_c
        total_ventas = v_ef_puro + v_mixto_ef_c + v_mixto_legacy_c + v_bono_ef_c

        total_gastos = Gasto.objects.filter(
            sesion_caja=sesion, metodo_pago="efectivo",
        ).aggregate(t=Sum("monto"))["t"] or Decimal("0")

        base_a  = sesion.movimientos.filter(tipo="abono_separado")
        base_ac = sesion.movimientos.filter(tipo="abono_credito")
        base_cs = sesion.movimientos.filter(tipo="cancelacion_separado")
        base_im = sesion.movimientos.filter(tipo="ingreso_manual")
        abonos_efectivo      = base_a.filter(metodo_pago="efectivo").aggregate(t=Sum("monto"))["t"] or Decimal("0")
        abonos_tarjeta       = base_a.filter(metodo_pago="tarjeta").aggregate(t=Sum("monto"))["t"] or Decimal("0")
        abonos_transferencia = base_a.filter(metodo_pago="transferencia").aggregate(t=Sum("monto"))["t"] or Decimal("0")
        abonos_total         = abonos_efectivo + abonos_tarjeta + abonos_transferencia
        credito_efectivo       = base_ac.filter(metodo_pago="efectivo").aggregate(t=Sum("monto"))["t"] or Decimal("0")
        cancelaciones_efectivo = base_cs.filter(metodo_pago="efectivo").aggregate(t=Sum("monto"))["t"] or Decimal("0")
        ingresos_manual        = base_im.filter(metodo_pago="efectivo").aggregate(t=Sum("monto"))["t"] or Decimal("0")

        base_d = Devolucion.objects.filter(
            tienda=sesion.tienda,
            estado="procesada",
            created_at__gte=sesion.fecha_apertura,
            created_at__lte=timezone.now(),
        )
        dev_efectivo     = base_d.filter(tipo="devolucion", metodo_devolucion="efectivo").aggregate(t=Sum(REEMBOLSADO))["t"] or Decimal("0")
        cambios_cobrar   = base_d.filter(tipo="cambio", tipo_diferencia="cobrar",   metodo_pago_diferencia="efectivo").aggregate(t=Sum("diferencia"))["t"] or Decimal("0")
        cambios_devolver = base_d.filter(tipo="cambio", tipo_diferencia="devolver", metodo_pago_diferencia="efectivo").aggregate(t=Sum("diferencia"))["t"] or Decimal("0")
        neto_dev_efectivo = dev_efectivo + cambios_devolver - cambios_cobrar

        monto_sistema = (
            sesion.monto_inicial + total_ventas
            + abonos_efectivo + credito_efectivo
            + ingresos_manual
            - total_gastos - neto_dev_efectivo
            - cancelaciones_efectivo
        )
        diferencia = monto_real - monto_sistema

        sesion.monto_final_sistema = monto_sistema
        sesion.monto_final_real    = monto_real
        sesion.diferencia          = diferencia
        sesion.base_queda          = base_queda
        sesion.observaciones       = observaciones
        sesion.estado              = "cerrada"
        sesion.fecha_cierre        = timezone.now()
        sesion.save()

        # WhatsApp se envía desde Flutter al confirmar el registro físico (paso 4)
        # para que PDF y texto lleguen juntos una sola vez.

        return Response({
            "detail":               "Caja cerrada correctamente.",
            "sesion_id":            sesion.id,
            "monto_inicial":        float(sesion.monto_inicial),
            "total_ventas":         float(total_ventas),
            "total_gastos":         float(total_gastos),
            "abonos_efectivo":         float(abonos_efectivo),
            "abonos_tarjeta":          float(abonos_tarjeta),
            "abonos_transferencia":    float(abonos_transferencia),
            "abonos_total":            float(abonos_total),
            "cancelaciones_efectivo":  float(cancelaciones_efectivo),
            "ingresos_manual":         float(ingresos_manual),
            "total_devoluciones":      float(neto_dev_efectivo),
            "monto_final_sistema":  float(monto_sistema),
            "monto_final_real":     float(monto_real),
            "base_queda":           float(base_queda) if base_queda is not None else None,
            "monto_entregado":      float(monto_real - (base_queda or 0)),
            "diferencia":           float(diferencia),
            "estado_diferencia": (
                "Cuadre exacto" if diferencia == 0
                else f"Faltante ${abs(diferencia)}" if diferencia < 0
                else f"Sobrante ${diferencia}"
            ),
        })


# ── Sesión activa de una tienda ───────────────────────────────
class SesionActivaView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, tienda_id):
        filtro = {"tienda_id": tienda_id, "estado": "abierta"}
        if not es_superadmin(request):
            filtro["tienda__empresa"] = get_empresa(request)

        sesion = (
            SesionCaja.objects
            .filter(**filtro)
            .select_related("empleado", "tienda")
            .first()
        )

        if not sesion:
            return Response({"error": "No hay caja abierta en esta tienda."}, status=404)

        return Response(SesionCajaSerializer(sesion, context={"request": request}).data)


# ── Historial (lista ultra-ligera paginada) ───────────────────
class SesionCajaListView(generics.ListAPIView):
    serializer_class   = SesionCajaListaSerializer
    permission_classes = [IsAuthenticated]
    pagination_class   = LimitOffsetPagination

    def get_queryset(self):
        qs = (
            SesionCaja.objects
            .select_related("empleado", "tienda")
            .annotate(**SesionCajaListaSerializer.anotaciones())
            .order_by("-fecha_apertura")
        )

        if es_superadmin(self.request):
            empresa_id = self.request.query_params.get("empresa")
            if empresa_id:
                qs = qs.filter(tienda__empresa_id=empresa_id)
        else:
            qs = qs.filter(tienda__empresa=get_empresa(self.request))

        tienda_id    = self.request.query_params.get("tienda_id")
        fecha        = self.request.query_params.get("fecha")
        estado       = self.request.query_params.get("estado", "cerrada")
        mis_sesiones = self.request.query_params.get("mis_sesiones")
        # Formatos diarios pide un mes entero: desde=2026-12-01&hasta=2026-12-31
        desde        = self.request.query_params.get("desde")
        hasta        = self.request.query_params.get("hasta")

        if tienda_id:    qs = qs.filter(tienda_id=tienda_id)
        if fecha:        qs = qs.filter(Q(fecha_apertura__date=fecha) | Q(fecha_cierre__date=fecha))
        if desde:        qs = qs.filter(fecha_apertura__date__gte=desde)
        if hasta:        qs = qs.filter(fecha_apertura__date__lte=hasta)
        if mis_sesiones: qs = qs.filter(empleado=self.request.user)
        return qs.filter(estado=estado)


# ── Detalle completo de sesión ────────────────────────────────
class SesionCajaDetailView(generics.RetrieveAPIView):
    serializer_class   = SesionCajaSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        if es_superadmin(self.request):
            return SesionCaja.objects.select_related("empleado", "tienda")
        qs = SesionCaja.objects.filter(
            tienda__empresa=get_empresa(self.request)
        ).select_related("empleado", "tienda")
        if self.request.user.rol == "cajero":
            qs = qs.filter(tienda_id=self.request.user.tienda_id)
        return qs


# ── Resumen pre-cierre ────────────────────────────────────────
class ResumenCierreView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, pk):
        filtro = {"pk": pk, "estado": "abierta"}
        if not es_superadmin(request):
            filtro["tienda__empresa"] = get_empresa(request)

        try:
            sesion = SesionCaja.objects.select_related("tienda", "empleado").get(**filtro)
        except SesionCaja.DoesNotExist:
            return Response({"error": "Sesión no encontrada o ya cerrada."}, status=404)

        if not es_superadmin(request) and request.user.rol == "cajero":
            if sesion.tienda_id != request.user.tienda_id:
                return Response(
                    {"error": "No tienes permiso para ver esta sesión."}, status=403
                )

        def agg(qs):   return qs.aggregate(t=Sum("monto"))["t"]          or Decimal("0")
        def vsum(qs):  return qs.aggregate(t=Sum("total"))["t"]          or Decimal("0")
        def dsum(qs):  return qs.aggregate(t=Sum("total_devuelto"))["t"] or Decimal("0")
        def ddsum(qs): return qs.aggregate(t=Sum("diferencia"))["t"]     or Decimal("0")

        base_v = Venta.objects.filter(sesion_caja=sesion, estado="completada")
        base_g = Gasto.objects.filter(sesion_caja=sesion)
        _cierre_dt = sesion.fecha_cierre or timezone.now()
        base_d = Devolucion.objects.filter(
            tienda=sesion.tienda,
            estado="procesada",
            created_at__gte=sesion.fecha_apertura,
            created_at__lte=_cierre_dt,
        )

        v_efectivo      = vsum(base_v.filter(metodo_pago="efectivo"))
        v_tarjeta_puro  = vsum(base_v.filter(metodo_pago="tarjeta"))
        v_tarjeta_bono  = vsum(base_v.filter(metodo_pago="bono_tarjeta"))   # total tx para revenue
        v_tarjeta       = v_tarjeta_puro + v_tarjeta_bono
        v_transfer_puro = vsum(base_v.filter(metodo_pago="transferencia"))
        v_transfer_bono = vsum(base_v.filter(metodo_pago="bono_transferencia"))  # total tx para revenue
        v_transferencia = v_transfer_puro + v_transfer_bono
        v_mixto         = vsum(base_v.filter(metodo_pago="mixto"))
        v_bono_puro     = vsum(base_v.filter(metodo_pago="bono"))
        total_ventas    = v_efectivo + v_tarjeta + v_transferencia + v_mixto + v_bono_puro

        # Porción efectivo de ventas mixto (usando PagoVenta cuando existe,
        # contando el total completo como fallback para datos sin desglose)
        mixto_qs = base_v.filter(metodo_pago="mixto")
        mixto_ids_con_pago = PagoVenta.objects.filter(venta__in=mixto_qs).values("venta_id")
        v_mixto_ef      = PagoVenta.objects.filter(venta__in=mixto_qs, metodo="efectivo").aggregate(t=Sum("monto"))["t"] or Decimal("0")
        v_mixto_legacy  = mixto_qs.exclude(id__in=mixto_ids_con_pago).aggregate(t=Sum("total"))["t"] or Decimal("0")
        v_mixto_cash    = v_mixto_ef + v_mixto_legacy
        # Porciones reales de ventas bono-mixtas
        # Usamos total_tx - porción_bono para ser robustos ante PagoVenta faltantes
        bono_ef_qs         = base_v.filter(metodo_pago="bono_efectivo")
        bono_ef_total      = bono_ef_qs.aggregate(t=Sum("total"))["t"] or Decimal("0")
        bono_ef_bono_part  = PagoVenta.objects.filter(venta__in=bono_ef_qs,  metodo="bono").aggregate(t=Sum("monto"))["t"] or Decimal("0")
        v_bono_ef          = bono_ef_total - bono_ef_bono_part

        bono_tar_qs        = base_v.filter(metodo_pago="bono_tarjeta")
        bono_tar_total     = bono_tar_qs.aggregate(t=Sum("total"))["t"] or Decimal("0")
        bono_tar_bono_part = PagoVenta.objects.filter(venta__in=bono_tar_qs, metodo="bono").aggregate(t=Sum("monto"))["t"] or Decimal("0")
        v_bono_tar_pago    = bono_tar_total - bono_tar_bono_part

        bono_tra_qs        = base_v.filter(metodo_pago="bono_transferencia")
        bono_tra_total     = bono_tra_qs.aggregate(t=Sum("total"))["t"] or Decimal("0")
        bono_tra_bono_part = PagoVenta.objects.filter(venta__in=bono_tra_qs, metodo="bono").aggregate(t=Sum("monto"))["t"] or Decimal("0")
        v_bono_tra_pago    = bono_tra_total - bono_tra_bono_part

        v_mixto_cash      += v_bono_ef

        g_efectivo     = agg(base_g.filter(metodo_pago="efectivo"))
        g_otros        = agg(base_g.exclude(metodo_pago="efectivo"))
        detalle_gastos = list(base_g.values("categoria", "monto", "metodo_pago"))

        base_a      = sesion.movimientos.filter(tipo="abono_separado")
        base_a_ini  = base_a.filter(descripcion__icontains="Abono inicial")
        base_a_post = base_a.exclude(descripcion__icontains="Abono inicial")

        # Depósitos iniciales → INGRESOS SEPARADOS
        a_ini_ef  = agg(base_a_ini.filter(metodo_pago="efectivo"))
        a_ini_tar = agg(base_a_ini.filter(metodo_pago="tarjeta"))
        a_ini_tra = agg(base_a_ini.filter(metodo_pago="transferencia"))
        num_ingresos_sep = base_a_ini.count()

        # Abonos posteriores → ABONOS PAGOS CLIENTES
        a_post_ef  = agg(base_a_post.filter(metodo_pago="efectivo"))
        a_post_tar = agg(base_a_post.filter(metodo_pago="tarjeta"))
        a_post_tra = agg(base_a_post.filter(metodo_pago="transferencia"))
        num_abonos = contar_pagos(base_a_post)

        # Total efectivo abono_separado (para monto_esperado — invariante)
        a_efectivo = a_ini_ef + a_post_ef

        detalle_abonos = []
        for m in base_a.select_related("cuenta_bancaria").order_by("created_at"):
            hora_m = timezone.localtime(m.created_at).strftime("%H:%M") if m.created_at else ""
            detalle_abonos.append({
                "monto":         float(m.monto),
                "metodo_pago":   m.metodo_pago,
                "descripcion":   m.descripcion,
                "hora":          hora_m,
                "cuenta_nombre": m.cuenta_bancaria.nombre if m.cuenta_bancaria else None,
            })
        base_ac         = sesion.movimientos.filter(tipo="abono_credito")
        ac_efectivo     = agg(base_ac.filter(metodo_pago="efectivo"))
        base_cs         = sesion.movimientos.filter(tipo="cancelacion_separado")
        base_im         = sesion.movimientos.filter(tipo="ingreso_manual")
        cs_efectivo     = agg(base_cs.filter(metodo_pago="efectivo"))
        im_efectivo     = agg(base_im.filter(metodo_pago="efectivo"))

        dev_efectivo       = base_d.filter(tipo="devolucion", metodo_devolucion="efectivo").aggregate(t=Sum(REEMBOLSADO))["t"] or Decimal("0")
        cambios_cobrar     = ddsum(base_d.filter(tipo="cambio", tipo_diferencia="cobrar",   metodo_pago_diferencia="efectivo"))
        cambios_devolver   = ddsum(base_d.filter(tipo="cambio", tipo_diferencia="devolver", metodo_pago_diferencia="efectivo"))
        cambios_cobrar_tar = ddsum(base_d.filter(tipo="cambio", tipo_diferencia="cobrar",   metodo_pago_diferencia="tarjeta"))
        cambios_dev_tar    = ddsum(base_d.filter(tipo="cambio", tipo_diferencia="devolver", metodo_pago_diferencia="tarjeta"))
        cambios_cobrar_tra = ddsum(base_d.filter(tipo="cambio", tipo_diferencia="cobrar",   metodo_pago_diferencia="transferencia"))
        cambios_dev_tra    = ddsum(base_d.filter(tipo="cambio", tipo_diferencia="devolver", metodo_pago_diferencia="transferencia"))
        neto_dev_efectivo  = dev_efectivo + cambios_devolver - cambios_cobrar

        # Ventas detalle (productos por transacción)
        from .desglose_turno import partes_de_venta
        ventas_detalle = []
        for v in (base_v.select_related("cliente", "empleado", "cuenta_destino")
                  .prefetch_related("detalles__producto", "pagos").order_by("created_at")):
            partes = partes_de_venta(v)
            hora = timezone.localtime(v.created_at).strftime("%H:%M") if v.created_at else ""
            cliente = ""
            if v.cliente:
                cliente = f"{v.cliente.nombre} {getattr(v.cliente, 'apellido', '')}".strip()
            productos = [
                {
                    "producto": d.producto.nombre,
                    "cantidad": float(d.cantidad),
                    "precio":   float(d.precio_unitario),
                    "subtotal": float(d.subtotal),
                }
                for d in v.detalles.all()
            ]
            ventas_detalle.append({
                "id":             v.id,
                "numero_factura": v.numero_factura,
                "hora":           hora,
                "cliente":        cliente or "Consumidor Final",
                "metodo_pago":    v.metodo_pago,
                "cuenta_nombre":  v.cuenta_destino.nombre if v.cuenta_destino else None,
                "cuenta_tipo":    v.cuenta_destino.tipo if v.cuenta_destino else None,
                "total":          float(v.total),
                "monto_efectivo":      float(partes["efectivo"]),
                "monto_tarjeta":       float(partes["tarjeta"]),
                "monto_transferencia": float(partes["transferencia"]),
                "monto_bono":          float(partes["bono"]),
                "productos":      productos,
            })

        detalle_devs = []
        for d in base_d.select_related("venta", "cuenta_destino", "producto_reemplazo", "bono_favor", "autorizado_por").prefetch_related("detalles__producto", "reemplazos__producto").order_by("created_at"):
            metodo = d.metodo_pago_diferencia if (d.tipo == "cambio" and d.metodo_pago_diferencia) else d.metodo_devolucion
            reemplazos_lista = [
                {"nombre": r.producto.nombre, "cantidad": float(r.cantidad), "subtotal": float(r.subtotal)}
                for r in d.reemplazos.all()
            ]
            detalles_lista = [
                {"nombre": det.producto.nombre, "cantidad": float(det.cantidad), "subtotal": float(det.subtotal)}
                for det in d.detalles.all()
            ]
            detalle_devs.append({
                "id":                  d.id,
                "venta_numero":        d.referencia,
                "tipo":                d.tipo,
                "tipo_diferencia":     d.tipo_diferencia or "",
                "total_devuelto":      float(d.total_devuelto),
                "diferencia":          float(d.diferencia or 0),
                "metodo":              metodo,
                "cuenta_nombre":       d.cuenta_destino.nombre if d.cuenta_destino else None,
                "producto_reemplazo":  d.producto_reemplazo.nombre if d.producto_reemplazo else None,
                "reemplazos":          reemplazos_lista,
                "detalles":            detalles_lista,
                "a_bono":              float(d.a_bono or 0),
                "bono_codigo":         d.bono_favor.codigo if d.bono_favor_id else None,
                "autorizado_por":      (f"{d.autorizado_por.nombre} {d.autorizado_por.apellido}".strip()
                                        if d.autorizado_por_id else None),
                "motivo_plata":        d.motivo_plata or "",
            })

        # Ventas anuladas durante este turno
        base_anuladas   = Venta.objects.filter(sesion_caja=sesion, estado="anulada")
        total_anulado   = base_anuladas.aggregate(t=Sum("total"))["t"] or Decimal("0")
        detalle_anuladas = []
        for v in base_anuladas.select_related("empleado").order_by("created_at"):
            hora_a = timezone.localtime(v.created_at).strftime("%H:%M") if v.created_at else ""
            emp_a  = f"{v.empleado.nombre} {v.empleado.apellido}".strip() if v.empleado else ""
            detalle_anuladas.append({
                "numero_factura": v.numero_factura,
                "hora":           hora_a,
                "total":          float(v.total),
                "metodo_pago":    v.metodo_pago,
                "empleado":       emp_a,
            })

        # Compra de bonos (bonos creados/vendidos en esta sesión)
        bonos_creados_qs = Bono.objects.filter(venta_origen__sesion_caja=sesion)
        bono_compra_ef   = bonos_creados_qs.filter(metodo_pago="efectivo").aggregate(t=Sum("valor_original"))["t"] or Decimal("0")
        bono_compra_tar  = bonos_creados_qs.filter(metodo_pago="tarjeta").aggregate(t=Sum("valor_original"))["t"] or Decimal("0")
        bono_compra_tra  = bonos_creados_qs.filter(metodo_pago="transferencia").aggregate(t=Sum("valor_original"))["t"] or Decimal("0")
        num_bonos_creados = bonos_creados_qs.count()

        monto_esperado = (
            sesion.monto_inicial + v_efectivo + v_mixto_cash
            + a_efectivo + ac_efectivo
            + im_efectivo
            - g_efectivo - neto_dev_efectivo
            - cs_efectivo
        )

        nombre = (
            f"{sesion.empleado.nombre} {sesion.empleado.apellido}" if sesion.empleado else ""
        )

        return Response({
            "sesion_id":       sesion.id,
            "tienda_nombre":   sesion.tienda.nombre,
            "empleado_nombre": nombre,
            "fecha_apertura":  timezone.localtime(sesion.fecha_apertura),
            "monto_inicial":   float(sesion.monto_inicial),
            "ventas": {
                "efectivo":          float(v_efectivo),
                "tarjeta":            float(v_tarjeta_puro),
                "bono_tarjeta":       float(v_bono_tar_pago),
                "transferencia":      float(v_transfer_puro),
                "bono_transferencia": float(v_bono_tra_pago),
                "bono_efectivo":      float(v_bono_ef),
                "mixto":             float(v_mixto),
                "mixto_efectivo":    float(v_mixto_cash - v_bono_ef),
                "mixto_tarjeta":     float(PagoVenta.objects.filter(venta__in=mixto_qs, metodo="tarjeta")
                                           .aggregate(t=Sum("monto"))["t"] or Decimal("0")),
                "mixto_transferencia": float(PagoVenta.objects.filter(venta__in=mixto_qs, metodo="transferencia")
                                             .aggregate(t=Sum("monto"))["t"] or Decimal("0")),
                "bono":              float(v_bono_puro),
                "bono_num":          int(base_v.filter(metodo_pago="bono").count()),
                "bono_dif_bono_parte": float(bono_ef_bono_part + bono_tar_bono_part + bono_tra_bono_part),
                "bono_dif_num":      int(bono_ef_qs.count() + bono_tar_qs.count() + bono_tra_qs.count()),
                "total":             float(total_ventas),
                "num_transacciones": base_v.count(),
            },
            "gastos": {
                "efectivo":  float(g_efectivo),
                "otros":     float(g_otros),
                "total":     float(g_efectivo + g_otros),
                "cantidad":  base_g.count(),
                "detalle":   detalle_gastos,
            },
            "abonos": {
                # Abonos posteriores (ABONOS PAGOS CLIENTES)
                "efectivo":               float(a_post_ef),
                "transferencia":          float(a_post_tra),
                "tarjeta":                float(a_post_tar),
                "total":                  float(a_post_ef + a_post_tar + a_post_tra),
                "cantidad":               num_abonos,
                "credito_efectivo":       float(ac_efectivo),
                "cancelaciones_efectivo": float(cs_efectivo),
                "ingresos_manual":        float(im_efectivo),
                "detalle":                detalle_abonos,
                # Depósitos iniciales (INGRESOS SEPARADOS)
                "ingreso_sep_efectivo":      float(a_ini_ef),
                "ingreso_sep_tarjeta":       float(a_ini_tar),
                "ingreso_sep_transferencia": float(a_ini_tra),
                "num_ingresos_sep":          num_ingresos_sep,
            },
            "devoluciones": {
                "efectivo":           float(dev_efectivo),
                "cambios_cobrar":     float(cambios_cobrar),
                "cambios_devolver":   float(cambios_devolver),
                "neto_efectivo":      float(neto_dev_efectivo),
                "cambios_cobrar_tar": float(cambios_cobrar_tar),
                "cambios_devolver_tar": float(cambios_dev_tar),
                "cambios_cobrar_tra": float(cambios_cobrar_tra),
                "cambios_devolver_tra": float(cambios_dev_tra),
                "cantidad":           base_d.count(),
                "cambios_producto":   base_d.filter(
                    tipo="cambio", producto_reemplazo__isnull=False
                ).count(),
                "detalle":            detalle_devs,
            },
            "anulaciones": {
                "cantidad":      base_anuladas.count(),
                "total_anulado": float(total_anulado),
                "detalle":       detalle_anuladas,
            },
            "compra_bonos": {
                "efectivo":      float(bono_compra_ef),
                "tarjeta":       float(bono_compra_tar),
                "transferencia": float(bono_compra_tra),
                "total":         float(bono_compra_ef + bono_compra_tar + bono_compra_tra),
                "cantidad":      num_bonos_creados,
            },
            "monto_esperado_caja": float(monto_esperado),
            "ventas_detalle":      ventas_detalle,
        })


# ── Gastos de una sesión (cajero y superiores) ───────────────
class SesionGastosView(APIView):
    """
    GET /api/caja/{pk}/gastos/
    Devuelve los gastos registrados en una sesión de caja.
    Accesible para el cajero dueño del turno, supervisor y admin.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request, pk):
        filtro = {"pk": pk}
        if not es_superadmin(request):
            filtro["tienda__empresa"] = get_empresa(request)

        try:
            sesion = SesionCaja.objects.select_related("tienda", "empleado").get(**filtro)
        except SesionCaja.DoesNotExist:
            return Response({"error": "Sesión no encontrada."}, status=404)

        # Cajero solo puede ver su propio turno
        if request.user.rol == "cajero" and sesion.empleado_id != request.user.id:
            return Response({"error": "No tienes permiso para ver esta sesión."}, status=403)

        qs = Gasto.objects.filter(sesion_caja=sesion).order_by("-created_at")

        # Cajero solo ve gastos con visibilidad='todos'
        if request.user.rol == "cajero":
            qs = qs.filter(visibilidad="todos")

        gastos = list(qs.values(
            "id", "categoria", "descripcion",
            "monto", "metodo_pago", "visibilidad", "tipo_gasto", "created_at",
        ))
        for g in gastos:  # en hora de Colombia, no UTC
            g["created_at"] = timezone.localtime(g["created_at"])

        totales = qs.aggregate(
            total=Sum("monto"),
            efectivo=Sum("monto", filter=Q(metodo_pago="efectivo")),
            otros=Sum("monto", filter=~Q(metodo_pago="efectivo")),
        )

        return Response({
            "sesion_id": sesion.id,
            "gastos":    gastos,
            "resumen": {
                "total":    float(totales["total"]    or 0),
                "efectivo": float(totales["efectivo"] or 0),
                "otros":    float(totales["otros"]    or 0),
                "cantidad": len(gastos),
            },
        })


# ── Verificar si se puede generar reporte ─────────────────────
class VerificarReporteView(APIView):
    """
    GET /api/caja/verificar-reporte/?tienda_id={id}
    Devuelve si el usuario puede generar reportes (no hay cajas abiertas hoy).
    El frontend usa esto para habilitar / deshabilitar el botón de exportar.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        tienda_id = request.query_params.get("tienda_id")

        qs = SesionCaja.objects.filter(estado="abierta").select_related("tienda", "empleado")
        if not es_superadmin(request):
            qs = qs.filter(tienda__empresa=get_empresa(request))
        if tienda_id:
            qs = qs.filter(tienda_id=tienda_id)
        elif request.user.rol == "cajero":
            qs = qs.filter(tienda_id=request.user.tienda_id)

        cajas = [
            {
                "sesion_id": s.id,
                "tienda":    s.tienda.nombre,
                "empleado":  f"{s.empleado.nombre} {s.empleado.apellido}" if s.empleado else "—",
                "desde":     timezone.localtime(s.fecha_apertura).strftime("%H:%M"),
            }
            for s in qs
        ]

        return Response({
            "puede_reportar": len(cajas) == 0,
            "cajas_abiertas": cajas,
        })


# ── Dashboard de Caja (Admin / Superadmin) ────────────────────
class DashboardCajaView(APIView):
    permission_classes = [EsAdminOSupervisor]

    def get(self, request):
        hoy           = timezone.localdate()
        ahora_local   = timezone.localtime(timezone.now())
        inicio_mes    = ahora_local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        dia_semana    = ahora_local.weekday()
        inicio_semana = (ahora_local - timedelta(days=dia_semana)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )

        periodo       = request.query_params.get("periodo", "mensual")
        inicio_actual = inicio_semana if periodo == "semanal" else inicio_mes
        if periodo == "semanal":
            inicio_ant = inicio_actual - timedelta(days=7)
        elif inicio_actual.month > 1:
            inicio_ant = inicio_actual.replace(month=inicio_actual.month - 1)
        else:
            inicio_ant = inicio_actual.replace(year=inicio_actual.year - 1, month=12)

        tienda_id  = request.query_params.get("tienda_id")
        superadmin = es_superadmin(request)
        empresa    = None if superadmin else get_empresa(request)
        emp_param  = request.query_params.get("empresa") if superadmin else None

        def _scope(qs, campo="empresa"):
            """Aplica filtro de empresa/tienda según rol."""
            if not superadmin:
                return qs.filter(**{campo: empresa})
            if emp_param:
                return qs.filter(**{f"{campo}_id": emp_param})
            return qs

        def _tienda(qs):
            return qs.filter(tienda_id=tienda_id) if tienda_id else qs

        # ── KPIs ──────────────────────────────────────────────
        venta_qs = _tienda(_scope(
            Venta.objects.filter(estado="completada", created_at__gte=inicio_actual)
        ))
        total_cash_flow = venta_qs.aggregate(t=Sum("total"))["t"] or 0

        top_store_raw = (
            _tienda(_scope(Venta.objects.filter(estado="completada", created_at__date=hoy)))
            .values("tienda_id", "tienda__nombre")
            .annotate(total=Sum("total"))
            .order_by("-total")
            .first()
        )
        top_store = {
            "nombre":    top_store_raw["tienda__nombre"] if top_store_raw else "—",
            "total_hoy": float(top_store_raw["total"])   if top_store_raw else 0.0,
        }

        sesion_qs = _tienda(_scope(
            SesionCaja.objects.filter(
                estado="cerrada", fecha_cierre__gte=inicio_actual, diferencia__lt=0,
            ),
            "tienda__empresa",
        ))
        total_discrepancias  = sesion_qs.aggregate(t=Sum("diferencia"))["t"] or 0
        num_tiendas_con_diff = sesion_qs.values("tienda_id").distinct().count()

        ventas_mes_qs    = _tienda(_scope(Venta.objects.filter(estado="completada", created_at__gte=inicio_mes)))
        total_ventas_mes = ventas_mes_qs.aggregate(t=Sum("total"))["t"] or 0
        total_gastos_mes = (
            _tienda(_scope(Gasto.objects.filter(created_at__gte=inicio_mes), "tienda__empresa"))
            .aggregate(t=Sum("monto"))["t"] or 0
        )
        net_profit = round(float(total_ventas_mes) - float(total_gastos_mes), 2)

        # ── Sales trends + crecimiento (una sola evaluación) ──
        trends_raw = list(
            venta_qs.values("tienda_id", "tienda__nombre")
            .annotate(total=Sum("total"))
            .order_by("-total")
        )
        ventas_por_tienda = [
            {"tienda_id": r["tienda_id"], "nombre": r["tienda__nombre"], "total": float(r["total"] or 0)}
            for r in trends_raw[:10]
        ]
        actuales = {
            r["tienda_id"]: {"nombre": r["tienda__nombre"], "total": float(r["total"] or 0)}
            for r in trends_raw
        }

        anteriores = {
            r["tienda_id"]: float(r["total"] or 0)
            for r in _tienda(_scope(
                Venta.objects.filter(
                    estado="completada",
                    created_at__gte=inicio_ant,
                    created_at__lt=inicio_actual,
                )
            )).values("tienda_id").annotate(total=Sum("total"))
        }

        top_crecimiento = []
        for tid, datos in actuales.items():
            ant = anteriores.get(tid, 0)
            if ant > 0:
                pct = round(((datos["total"] - ant) / ant) * 100, 1)
            elif datos["total"] > 0:
                pct = 100.0
            else:
                pct = 0.0
            top_crecimiento.append({
                "tienda_id":       tid,
                "nombre":          datos["nombre"],
                "total_actual":    datos["total"],
                "total_anterior":  ant,
                "crecimiento_pct": pct,
            })
        top_crecimiento.sort(key=lambda x: x["crecimiento_pct"], reverse=True)
        top_crecimiento = top_crecimiento[:5]

        # ── Alertas de faltantes ──────────────────────────────
        alertas_faltantes = [
            {
                "sesion_id":    s.id,
                "tienda":       s.tienda.nombre,
                "empleado":     (
                    f"{s.empleado.nombre} {s.empleado.apellido}" if s.empleado else "—"
                ),
                "diferencia":   float(s.diferencia),
                "fecha":        timezone.localdate(s.fecha_apertura).isoformat(),
                "fecha_cierre": timezone.localtime(s.fecha_cierre).isoformat() if s.fecha_cierre else None,
            }
            for s in (
                _tienda(_scope(
                    SesionCaja.objects.filter(estado="cerrada", diferencia__lt=0)
                    .select_related("tienda", "empleado"),
                    "tienda__empresa",
                )).order_by("diferencia")[:20]
            )
        ]

        return Response({
            "periodo": periodo,
            "kpis": {
                "total_cash_flow":          float(total_cash_flow),
                "top_store":                top_store,
                "total_discrepancias":      float(total_discrepancias),
                "num_tiendas_con_faltante": num_tiendas_con_diff,
                "net_profit":               net_profit,
            },
            "ventas_por_tienda": ventas_por_tienda,
            "alertas_faltantes": alertas_faltantes,
            "top_crecimiento":   top_crecimiento,
        })


# ── Enviar Formato de Movimiento Diario por WhatsApp ─────────
class EnviarFormatoDiarioWhatsAppView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        filtro = {"pk": pk}
        if not es_superadmin(request):
            filtro["tienda__empresa"] = get_empresa(request)
        if request.user.rol == "cajero":
            filtro["tienda_id"] = request.user.tienda_id

        try:
            sesion = SesionCaja.objects.select_related("tienda").get(**filtro)
        except SesionCaja.DoesNotExist:
            return Response({"error": "Sesión no encontrada."}, status=404)

        pdf_file = request.FILES.get("pdf")
        if not pdf_file:
            return Response({"error": "Falta el archivo PDF."}, status=400)

        pdf_bytes = pdf_file.read()
        fecha     = timezone.localdate(sesion.fecha_cierre or sesion.fecha_apertura).isoformat()
        filename  = f"REGISTRO_{sesion.id}_{fecha}_{sesion.tienda.nombre.replace(' ', '_')}.pdf"

        import logging
        log = logging.getLogger(__name__)
        log.warning("[FormatoDiario] pdf_bytes=%d sesion=%s empresa=%s tienda=%s",
                    len(pdf_bytes), sesion.id, sesion.tienda.empresa_id, sesion.tienda_id)

        from configuracion.whatsapp_service import enviar_foto_registro_diario

        resultado = enviar_foto_registro_diario(
            empresa_id=sesion.tienda.empresa_id,
            tienda_id=sesion.tienda_id,
            pdf_bytes=pdf_bytes,
            filename=filename,
            tienda_nombre=sesion.tienda.nombre,
            fecha=fecha,
        )

        log.warning("[FormatoDiario] resultado=%s", resultado)

        return Response({
            "success":  resultado["enviados"] > 0,
            "enviados": resultado["enviados"],
            "errores":  resultado["errores"],
        })


# ── Enviar PDF de cierre por WhatsApp ────────────────────────
class EnviarPdfWhatsAppView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        filtro = {"pk": pk}
        if not es_superadmin(request):
            filtro["tienda__empresa"] = get_empresa(request)
        if request.user.rol == "cajero":
            filtro["tienda_id"] = request.user.tienda_id

        try:
            sesion = SesionCaja.objects.select_related("tienda").get(**filtro)
        except SesionCaja.DoesNotExist:
            return Response({"error": "Sesión no encontrada."}, status=404)

        pdf_file = request.FILES.get("pdf")
        if not pdf_file:
            return Response({"error": "Falta el archivo PDF."}, status=400)

        pdf_bytes = pdf_file.read()
        fecha     = timezone.localdate(sesion.fecha_cierre or sesion.fecha_apertura).isoformat()
        filename  = f"CIERRE_{sesion.id}_{fecha}_{sesion.tienda.nombre.replace(' ', '_')}.pdf"
        caption   = f"Cierre de Caja #{sesion.id} - {sesion.tienda.nombre} ({fecha})"

        from configuracion.whatsapp_service import (
            enviar_pdf_cierre_template,
            enviar_cierre_turno_v4,
        )
        from .desglose_turno import desglose_turno

        # 1 — PDF
        resultado = enviar_pdf_cierre_template(
            empresa_id=sesion.tienda.empresa_id,
            tienda_id=sesion.tienda_id,
            pdf_bytes=pdf_bytes,
            filename=filename,
            tienda_nombre=sesion.tienda.nombre,
            fecha=fecha,
        )

        # 2 — Texto: Cierre de Turno v3
        try:
            base_v = Venta.objects.filter(sesion_caja=sesion, estado="completada")
            # Por medio real, igual que la v5 (antes la v3 dejaba fuera las mixtas).
            from ventas.metodos import ventas_por_metodo as _vpm
            _g = _vpm(base_v).get(None, {})
            _v_ef  = _g["efectivo"]["total"] if _g else Decimal("0")
            _v_tar = _g["tarjeta"]["total"] if _g else Decimal("0")
            _v_tra = _g["transferencia"]["total"] if _g else Decimal("0")
            _v_mix = Decimal("0")
            _num_v = base_v.count()

            from django.utils import timezone as _tz
            _fecha_dt = _tz.localtime(sesion.fecha_cierre or _tz.now())
            _meses = ["", "Ene", "Feb", "Mar", "Abr", "May", "Jun",
                      "Jul", "Ago", "Sep", "Oct", "Nov", "Dic"]
            _fecha_str = (
                f"{_fecha_dt.day} {_meses[_fecha_dt.month]} {_fecha_dt.year}, "
                f"{_fecha_dt.hour:02d}:{_fecha_dt.minute:02d}"
            )
            _nombre_emp = (
                f"{sesion.empleado.nombre} {sesion.empleado.apellido}"
                if sesion.empleado else "—"
            )
            from contabilidad.models import Gasto as _Gasto
            _gastos_total = _Gasto.objects.filter(
                sesion_caja=sesion
            ).aggregate(t=Sum("monto"))["t"] or Decimal("0")

            from caja.models import MovimientoCaja as _Mov
            _abonos_ef  = _Mov.objects.filter(sesion=sesion, tipo="abono_separado", metodo_pago="efectivo").aggregate(t=Sum("monto"))["t"] or Decimal("0")
            _abonos_tot = _Mov.objects.filter(sesion=sesion, tipo="abono_separado").aggregate(t=Sum("monto"))["t"] or Decimal("0")
            _abonos_n   = contar_pagos(
                _Mov.objects.filter(sesion=sesion, tipo="abono_separado"))

            # Bonos redimidos en ventas de este turno
            _bono_puro   = base_v.filter(metodo_pago="bono").aggregate(t=Sum("total"))["t"] or Decimal("0")
            _bono_ef_qs  = base_v.filter(metodo_pago="bono_efectivo")
            _bono_tar_qs = base_v.filter(metodo_pago="bono_tarjeta")
            _bono_tra_qs = base_v.filter(metodo_pago="bono_transferencia")
            _bono_mix_ef  = PagoVenta.objects.filter(venta__in=_bono_ef_qs,  metodo="bono").aggregate(t=Sum("monto"))["t"] or Decimal("0")
            _bono_mix_tar = PagoVenta.objects.filter(venta__in=_bono_tar_qs, metodo="bono").aggregate(t=Sum("monto"))["t"] or Decimal("0")
            _bono_mix_tra = PagoVenta.objects.filter(venta__in=_bono_tra_qs, metodo="bono").aggregate(t=Sum("monto"))["t"] or Decimal("0")
            _bono_redim_total = _bono_puro + _bono_mix_ef + _bono_mix_tar + _bono_mix_tra

            # Bonos creados/vendidos en este turno
            from bonos.models import Bono as _Bono
            _bono_compra = _Bono.objects.filter(
                venta_origen__sesion_caja=sesion
            ).aggregate(t=Sum("valor_original"))["t"] or Decimal("0")

            enviar_cierre_turno_v4(
                empresa_id=sesion.tienda.empresa_id,
                tienda_id=sesion.tienda_id,
                desglose=desglose_turno(sesion),
                datos_v3={
                    "tienda_nombre":      sesion.tienda.nombre,
                    "colaborador_nombre": _nombre_emp,
                    "fecha_cierre":       _fecha_str,
                    "monto_inicial":      float(sesion.monto_inicial),
                    "monto_contado":      float(sesion.monto_final_real or 0),
                    "monto_esperado":     float(sesion.monto_final_sistema or 0),
                    "diferencia":         float(sesion.diferencia or 0),
                    "ventas": {
                        "total":             float(_v_ef + _v_tar + _v_tra + _v_mix),
                        "efectivo":          float(_v_ef),
                        "tarjeta":           float(_v_tar),
                        "transferencia":     float(_v_tra),
                        "mixto":             float(_v_mix),
                        "num_transacciones": _num_v,
                    },
                    "abonos_separados": {
                        "total":    float(_abonos_tot),
                        "efectivo": float(_abonos_ef),
                        "cantidad": _abonos_n,
                    },
                    "bonos": {
                        "redimidos": float(_bono_redim_total),
                        "compra":    float(_bono_compra),
                    },
                    "total_gastos": float(_gastos_total),
                },
            )
        except Exception as _exc:
            import logging as _log
            _log.getLogger(__name__).error("WA cierre_turno error: %s", _exc)

        return Response({
            "success":  resultado["enviados"] > 0,
            "enviados": resultado["enviados"],
            "errores":  resultado["errores"],
        })
