from devoluciones.models import REEMBOLSADO
from decimal import Decimal

from django.db.models import Count, DecimalField, OuterRef, Q, Subquery, Sum, Value
from django.utils import timezone
from django.db.models.functions import Coalesce
from rest_framework import serializers

from core.permissions import es_superadmin, get_empresa
from .models import SesionCaja, contar_pagos


# ── Serializer ultra-ligero para la lista paginada ─────────────
class SesionCajaListaSerializer(serializers.ModelSerializer):
    """Solo los campos que muestra la fila del historial. 1 query para toda la página."""

    tienda_nombre   = serializers.CharField(source="tienda.nombre", read_only=True)
    empleado_nombre = serializers.SerializerMethodField()
    saldo_inicial   = serializers.DecimalField(
        source="monto_inicial", max_digits=12, decimal_places=2, read_only=True
    )
    ventas_total    = serializers.DecimalField(
        source="ventas_total_ann", max_digits=12, decimal_places=2, read_only=True
    )
    monto_esperado  = serializers.SerializerMethodField()
    # Reportes muestra la tarjeta del turno con esta lista: sin estos dos
    # salía «0 ventas» y «Gastos -$0» aunque hubiera ventas y gastos.
    num_transacciones = serializers.IntegerField(source="num_transacciones_ann", read_only=True)
    gastos_total    = serializers.DecimalField(
        source="gastos_total_ann", max_digits=12, decimal_places=2, read_only=True
    )

    class Meta:
        model  = SesionCaja
        fields = [
            "id", "fecha_apertura", "fecha_cierre", "estado",
            "tienda", "tienda_nombre",
            "empleado", "empleado_nombre",
            "diferencia", "ventas_total",
            "monto_final_sistema", "saldo_inicial",
            "monto_esperado", "num_transacciones", "gastos_total",
            "monto_final_real", "base_queda",
        ]

    def get_empleado_nombre(self, obj):
        if obj.empleado:
            return f"{obj.empleado.nombre} {obj.empleado.apellido}"
        return None

    def get_monto_esperado(self, obj):
        # Turno cerrado: lo que el cierre guardó. Recalcularlo con las reglas
        # de hoy lo descuadra con lo contado y la diferencia (turnos #69 y #70
        # se cerraron cuando el efectivo de "bono + efectivo" no se contaba).
        if obj.estado == "cerrada" and obj.monto_final_sistema is not None:
            return float(obj.monto_final_sistema)
        from ventas.models import PagoVenta, Venta
        from contabilidad.models import Gasto
        from devoluciones.models import Devolucion
        from django.utils import timezone

        def agg(qs): return qs.aggregate(t=Sum("monto"))["t"] or Decimal("0")

        base_v     = Venta.objects.filter(sesion_caja=obj, estado="completada")
        v_ef       = base_v.filter(metodo_pago="efectivo").aggregate(t=Sum("total"))["t"] or Decimal("0")
        mixto      = base_v.filter(metodo_pago="mixto")
        ids_con    = PagoVenta.objects.filter(venta__in=mixto).values("venta_id")
        v_mx_ef    = PagoVenta.objects.filter(venta__in=mixto, metodo="efectivo").aggregate(t=Sum("monto"))["t"] or Decimal("0")
        v_mx_lg    = mixto.exclude(id__in=ids_con).aggregate(t=Sum("total"))["t"] or Decimal("0")
        v_mx       = v_mx_ef + v_mx_lg
        bono_ef_qs = base_v.filter(metodo_pago="bono_efectivo")
        bono_ef_t  = bono_ef_qs.aggregate(t=Sum("total"))["t"] or Decimal("0")
        bono_ef_b  = PagoVenta.objects.filter(venta__in=bono_ef_qs, metodo="bono").aggregate(t=Sum("monto"))["t"] or Decimal("0")
        v_bono_ef  = bono_ef_t - bono_ef_b
        g_ef   = agg(Gasto.objects.filter(sesion_caja=obj, metodo_pago="efectivo"))
        a_ef   = agg(obj.movimientos.filter(tipo="abono_separado",      metodo_pago="efectivo"))
        ac_ef  = agg(obj.movimientos.filter(tipo="abono_credito",        metodo_pago="efectivo"))
        cs_ef  = agg(obj.movimientos.filter(tipo="cancelacion_separado", metodo_pago="efectivo"))
        im_ef  = agg(obj.movimientos.filter(tipo="ingreso_manual",       metodo_pago="efectivo"))
        cierre = obj.fecha_cierre or timezone.now()
        base_d = Devolucion.objects.filter(
            tienda=obj.tienda, estado="procesada",
            created_at__gte=obj.fecha_apertura, created_at__lte=cierre,
        )
        dev_d  = base_d.filter(tipo="devolucion", metodo_devolucion="efectivo").aggregate(t=Sum(REEMBOLSADO))["t"] or Decimal("0")
        cob_d  = base_d.filter(tipo="cambio", tipo_diferencia="cobrar",   metodo_pago_diferencia="efectivo").aggregate(t=Sum("diferencia"))["t"] or Decimal("0")
        dv_d   = base_d.filter(tipo="cambio", tipo_diferencia="devolver", metodo_pago_diferencia="efectivo").aggregate(t=Sum("diferencia"))["t"] or Decimal("0")
        dev_ef = dev_d + dv_d - cob_d
        return float(obj.monto_inicial + v_ef + v_mx + v_bono_ef + a_ef + ac_ef + im_ef - g_ef - dev_ef - cs_ef)

    @staticmethod
    def anotaciones():
        _zero = Value(Decimal("0"), output_field=DecimalField())
        from contabilidad.models import Gasto
        gastos_subq = (
            Gasto.objects.filter(sesion_caja=OuterRef("pk"))
            .values("sesion_caja_id")
            .annotate(t=Sum("monto"))
            .values("t")[:1]
        )
        return {
            "ventas_total_ann": Coalesce(
                Sum("ventas__total", filter=Q(ventas__estado="completada")),
                _zero,
            ),
            "num_transacciones_ann": Count(
                "ventas", filter=Q(ventas__estado="completada"), distinct=True,
            ),
            "gastos_total_ann": Coalesce(
                Subquery(gastos_subq, output_field=DecimalField()),
                _zero,
            ),
        }


# ── Serializer ligero para listas (evita N+1) ─────────────────
class SesionCajaResumenSerializer(serializers.ModelSerializer):
    """Usado en SesionCajaListView. Totales vienen de anotaciones; desglose via SMF."""

    empleado_nombre = serializers.SerializerMethodField()
    tienda_nombre   = serializers.CharField(source="tienda.nombre", read_only=True)
    saldo_inicial   = serializers.DecimalField(
        source="monto_inicial", max_digits=12, decimal_places=2, read_only=True
    )
    ventas_total = serializers.DecimalField(
        source="ventas_total_ann", max_digits=12, decimal_places=2, read_only=True
    )
    gastos_total = serializers.DecimalField(
        source="gastos_total_ann", max_digits=12, decimal_places=2, read_only=True
    )
    num_gastos        = serializers.SerializerMethodField()
    num_transacciones = serializers.IntegerField(
        source="num_transacciones_ann", read_only=True
    )
    # Desglose ventas
    ventas_efectivo       = serializers.SerializerMethodField()
    ventas_tarjeta        = serializers.SerializerMethodField()
    ventas_transferencia  = serializers.SerializerMethodField()
    ventas_mixto              = serializers.SerializerMethodField()
    ventas_mixto_efectivo     = serializers.SerializerMethodField()
    ventas_mixto_tarjeta      = serializers.SerializerMethodField()
    ventas_mixto_transferencia = serializers.SerializerMethodField()
    ventas_bono               = serializers.SerializerMethodField()
    ventas_bono_num           = serializers.SerializerMethodField()
    ventas_bono_efectivo      = serializers.SerializerMethodField()
    ventas_bono_tarjeta       = serializers.SerializerMethodField()
    ventas_bono_transferencia = serializers.SerializerMethodField()
    # Abonos posteriores (ABONOS PAGOS CLIENTES)
    abonos_efectivo       = serializers.SerializerMethodField()
    abonos_tarjeta        = serializers.SerializerMethodField()
    abonos_transferencia  = serializers.SerializerMethodField()
    abonos_total          = serializers.SerializerMethodField()
    abonos_credito_efectivo = serializers.SerializerMethodField()
    num_abonos            = serializers.SerializerMethodField()
    # Depósitos iniciales (INGRESOS SEPARADOS)
    ingresos_sep_efectivo      = serializers.SerializerMethodField()
    ingresos_sep_tarjeta       = serializers.SerializerMethodField()
    ingresos_sep_transferencia = serializers.SerializerMethodField()
    num_ingresos_sep           = serializers.SerializerMethodField()
    # Devoluciones
    devoluciones_efectivo = serializers.SerializerMethodField()
    num_devoluciones      = serializers.SerializerMethodField()
    num_cambios_producto  = serializers.SerializerMethodField()
    cambios_cobrar_ef     = serializers.SerializerMethodField()
    cambios_cobrar_tar    = serializers.SerializerMethodField()
    cambios_devolver_tar  = serializers.SerializerMethodField()
    cambios_cobrar_tra    = serializers.SerializerMethodField()
    cambios_devolver_tra  = serializers.SerializerMethodField()
    # Cuadre
    monto_esperado        = serializers.SerializerMethodField()

    class Meta:
        model  = SesionCaja
        fields = [
            "id", "tienda", "tienda_nombre",
            "empleado", "empleado_nombre",
            "fecha_apertura", "fecha_cierre",
            "saldo_inicial",
            "monto_final_sistema", "monto_final_real", "base_queda",
            "diferencia", "observaciones", "estado",
            "ventas_total", "gastos_total", "num_gastos", "num_transacciones",
            "ventas_efectivo", "ventas_tarjeta", "ventas_transferencia",
            "ventas_mixto", "ventas_mixto_efectivo", "ventas_mixto_tarjeta", "ventas_mixto_transferencia",
            "ventas_bono", "ventas_bono_num",
            "ventas_bono_efectivo", "ventas_bono_tarjeta", "ventas_bono_transferencia",
            "abonos_efectivo", "abonos_tarjeta", "abonos_transferencia",
            "abonos_total", "abonos_credito_efectivo", "num_abonos",
            "ingresos_sep_efectivo", "ingresos_sep_tarjeta", "ingresos_sep_transferencia",
            "num_ingresos_sep",
            "devoluciones_efectivo", "num_devoluciones", "num_cambios_producto",
            "cambios_cobrar_ef", "cambios_cobrar_tar", "cambios_devolver_tar",
            "cambios_cobrar_tra", "cambios_devolver_tra",
            "monto_esperado",
        ]

    def get_empleado_nombre(self, obj):
        if obj.empleado:
            return f"{obj.empleado.nombre} {obj.empleado.apellido}"
        return None

    # ── helpers ───────────────────────────────────────────────

    def _vsum(self, obj, metodo=None):
        from ventas.models import Venta
        qs = Venta.objects.filter(sesion_caja=obj, estado="completada")
        if metodo:
            qs = qs.filter(metodo_pago=metodo)
        return float(qs.aggregate(t=Sum("total"))["t"] or 0)

    def _bono_pago_sum(self, obj, metodo_pago_venta, metodo_pago_pago):
        """Suma la porción de PagoVenta para ventas bono+mixto."""
        from ventas.models import PagoVenta
        return float(PagoVenta.objects.filter(
            venta__sesion_caja=obj,
            venta__estado="completada",
            venta__metodo_pago=metodo_pago_venta,
            metodo=metodo_pago_pago,
        ).aggregate(t=Sum("monto"))["t"] or 0)

    def _asum(self, obj, tipo, metodo=None):
        qs = obj.movimientos.filter(tipo=tipo)
        if metodo:
            qs = qs.filter(metodo_pago=metodo)
        return float(qs.aggregate(t=Sum("monto"))["t"] or 0)

    def _base_dev(self, obj):
        from devoluciones.models import Devolucion
        cierre = obj.fecha_cierre or timezone.now()
        return Devolucion.objects.filter(
            tienda=obj.tienda,
            estado="procesada",
            created_at__gte=obj.fecha_apertura,
            created_at__lte=cierre,
        )

    def _dev_neto_ef(self, obj):
        if not hasattr(obj, "_resumen_dev_ef"):
            base     = self._base_dev(obj)
            dev      = base.filter(tipo="devolucion", metodo_devolucion="efectivo").aggregate(t=Sum(REEMBOLSADO))["t"] or 0
            cobrar   = base.filter(tipo="cambio", tipo_diferencia="cobrar",   metodo_pago_diferencia="efectivo").aggregate(t=Sum("diferencia"))["t"] or 0
            devolver = base.filter(tipo="cambio", tipo_diferencia="devolver", metodo_pago_diferencia="efectivo").aggregate(t=Sum("diferencia"))["t"] or 0
            obj._resumen_dev_ef = Decimal(str(dev + devolver - cobrar))
        return obj._resumen_dev_ef

    # ── ventas ───────────────────────────────────────────────

    def get_ventas_efectivo(self, obj):
        return self._vsum(obj, "efectivo")

    def get_ventas_tarjeta(self, obj):
        return self._vsum(obj, "tarjeta")

    def get_ventas_transferencia(self, obj):
        return self._vsum(obj, "transferencia")

    def _bono_mixto_non_bono_sum(self, obj, metodo_pago_venta):
        """Total de ventas bono-mixtas menos la porción bono (robusta ante PagoVenta faltantes)."""
        from ventas.models import PagoVenta, Venta
        qs = Venta.objects.filter(sesion_caja=obj, estado="completada", metodo_pago=metodo_pago_venta)
        total     = qs.aggregate(t=Sum("total"))["t"] or Decimal("0")
        bono_part = PagoVenta.objects.filter(venta__in=qs, metodo="bono").aggregate(t=Sum("monto"))["t"] or Decimal("0")
        return float(total - bono_part)

    def get_ventas_bono_efectivo(self, obj):
        return self._bono_mixto_non_bono_sum(obj, "bono_efectivo")

    def get_ventas_bono_tarjeta(self, obj):
        return self._bono_mixto_non_bono_sum(obj, "bono_tarjeta")

    def get_ventas_bono_transferencia(self, obj):
        return self._bono_mixto_non_bono_sum(obj, "bono_transferencia")

    def get_ventas_mixto(self, obj):          return self._vsum(obj, "mixto")

    def get_ventas_bono(self, obj):
        base    = self._vsum(obj, "bono")
        parcial = (
            self._bono_pago_sum(obj, "bono_efectivo",      "bono") +
            self._bono_pago_sum(obj, "bono_tarjeta",       "bono") +
            self._bono_pago_sum(obj, "bono_transferencia", "bono")
        )
        return base + parcial

    def get_ventas_bono_num(self, obj):
        from ventas.models import Venta
        return Venta.objects.filter(
            sesion_caja=obj, estado="completada",
            metodo_pago="bono",
        ).count()

    def get_ventas_bono_dif_bono_parte(self, obj):
        from ventas.models import PagoVenta, Venta
        qs = Venta.objects.filter(
            sesion_caja=obj, estado="completada",
            metodo_pago__in=["bono_efectivo", "bono_tarjeta", "bono_transferencia"],
        )
        return float(PagoVenta.objects.filter(venta__in=qs, metodo="bono").aggregate(t=Sum("monto"))["t"] or 0)

    def get_ventas_bono_dif_num(self, obj):
        from ventas.models import Venta
        return Venta.objects.filter(
            sesion_caja=obj, estado="completada",
            metodo_pago__in=["bono_efectivo", "bono_tarjeta", "bono_transferencia"],
        ).count()

    def get_ventas_mixto_efectivo(self, obj):
        from ventas.models import PagoVenta, Venta
        mixto_qs   = Venta.objects.filter(sesion_caja=obj, estado="completada", metodo_pago="mixto")
        ids_con    = PagoVenta.objects.filter(venta__in=mixto_qs).values("venta_id")
        mx_ef      = PagoVenta.objects.filter(venta__in=mixto_qs, metodo="efectivo").aggregate(t=Sum("monto"))["t"] or Decimal("0")
        mx_legacy  = mixto_qs.exclude(id__in=ids_con).aggregate(t=Sum("total"))["t"] or Decimal("0")
        return float(mx_ef + mx_legacy)

    def get_ventas_mixto_tarjeta(self, obj):
        from ventas.models import PagoVenta, Venta
        mixto_qs = Venta.objects.filter(sesion_caja=obj, estado="completada", metodo_pago="mixto")
        return float(PagoVenta.objects.filter(venta__in=mixto_qs, metodo="tarjeta").aggregate(t=Sum("monto"))["t"] or Decimal("0"))

    def get_ventas_mixto_transferencia(self, obj):
        from ventas.models import PagoVenta, Venta
        mixto_qs = Venta.objects.filter(sesion_caja=obj, estado="completada", metodo_pago="mixto")
        return float(PagoVenta.objects.filter(venta__in=mixto_qs, metodo="transferencia").aggregate(t=Sum("monto"))["t"] or Decimal("0"))

    # ── gastos ───────────────────────────────────────────────

    def get_num_gastos(self, obj):
        from contabilidad.models import Gasto
        return Gasto.objects.filter(sesion_caja=obj).count()

    # ── abonos ───────────────────────────────────────────────

    def _abono_post_qs(self, obj):
        return obj.movimientos.filter(tipo="abono_separado").exclude(descripcion__icontains="Abono inicial")

    def _ingreso_sep_qs(self, obj):
        return obj.movimientos.filter(tipo="abono_separado", descripcion__icontains="Abono inicial")

    def get_abonos_efectivo(self, obj):
        return float(self._abono_post_qs(obj).filter(metodo_pago="efectivo").aggregate(t=Sum("monto"))["t"] or 0)
    def get_abonos_tarjeta(self, obj):
        return float(self._abono_post_qs(obj).filter(metodo_pago="tarjeta").aggregate(t=Sum("monto"))["t"] or 0)
    def get_abonos_transferencia(self, obj):
        return float(self._abono_post_qs(obj).filter(metodo_pago="transferencia").aggregate(t=Sum("monto"))["t"] or 0)
    def get_abonos_total(self, obj):
        return float(self._abono_post_qs(obj).aggregate(t=Sum("monto"))["t"] or 0)
    def get_abonos_credito_efectivo(self, obj): return self._asum(obj, "abono_credito", "efectivo")
    def get_num_abonos(self, obj):
        return contar_pagos(self._abono_post_qs(obj))

    def get_ingresos_sep_efectivo(self, obj):
        return float(self._ingreso_sep_qs(obj).filter(metodo_pago="efectivo").aggregate(t=Sum("monto"))["t"] or 0)
    def get_ingresos_sep_tarjeta(self, obj):
        return float(self._ingreso_sep_qs(obj).filter(metodo_pago="tarjeta").aggregate(t=Sum("monto"))["t"] or 0)
    def get_ingresos_sep_transferencia(self, obj):
        return float(self._ingreso_sep_qs(obj).filter(metodo_pago="transferencia").aggregate(t=Sum("monto"))["t"] or 0)
    def get_num_ingresos_sep(self, obj):
        return self._ingreso_sep_qs(obj).count()

    # ── devoluciones ─────────────────────────────────────────

    def get_devoluciones_efectivo(self, obj): return float(self._dev_neto_ef(obj))

    def _dev_cambios_por_metodo(self, obj):
        if not hasattr(obj, "_resumen_dev_metodos"):
            base = self._base_dev(obj)
            cobrar_ef  = float(base.filter(tipo="cambio", tipo_diferencia="cobrar",   metodo_pago_diferencia="efectivo").aggregate(t=Sum("diferencia"))["t"] or 0)
            cobrar_tar = float(base.filter(tipo="cambio", tipo_diferencia="cobrar",   metodo_pago_diferencia="tarjeta").aggregate(t=Sum("diferencia"))["t"] or 0)
            dev_tar    = float(base.filter(tipo="cambio", tipo_diferencia="devolver", metodo_pago_diferencia="tarjeta").aggregate(t=Sum("diferencia"))["t"] or 0)
            cobrar_tra = float(base.filter(tipo="cambio", tipo_diferencia="cobrar",   metodo_pago_diferencia="transferencia").aggregate(t=Sum("diferencia"))["t"] or 0)
            dev_tra    = float(base.filter(tipo="cambio", tipo_diferencia="devolver", metodo_pago_diferencia="transferencia").aggregate(t=Sum("diferencia"))["t"] or 0)
            obj._resumen_dev_metodos = (cobrar_ef, cobrar_tar, dev_tar, cobrar_tra, dev_tra)
        return obj._resumen_dev_metodos

    def get_cambios_cobrar_ef(self, obj):     return self._dev_cambios_por_metodo(obj)[0]
    def get_cambios_cobrar_tar(self, obj):    return self._dev_cambios_por_metodo(obj)[1]
    def get_cambios_devolver_tar(self, obj):  return self._dev_cambios_por_metodo(obj)[2]
    def get_cambios_cobrar_tra(self, obj):    return self._dev_cambios_por_metodo(obj)[3]
    def get_cambios_devolver_tra(self, obj):  return self._dev_cambios_por_metodo(obj)[4]

    def get_num_devoluciones(self, obj):
        return self._base_dev(obj).count()

    def get_num_cambios_producto(self, obj):
        return self._base_dev(obj).filter(
            tipo="cambio", producto_reemplazo__isnull=False,
        ).count()

    # ── cuadre ───────────────────────────────────────────────

    def get_monto_esperado(self, obj):
        # Turno cerrado: lo que el cierre guardó. Recalcularlo con las reglas
        # de hoy lo descuadra con lo contado y la diferencia (turnos #69 y #70
        # se cerraron cuando el efectivo de "bono + efectivo" no se contaba).
        if obj.estado == "cerrada" and obj.monto_final_sistema is not None:
            return float(obj.monto_final_sistema)
        from ventas.models import PagoVenta, Venta
        from contabilidad.models import Gasto

        def agg(qs): return qs.aggregate(t=Sum("monto"))["t"] or Decimal("0")

        v_ef      = Decimal(str(self.get_ventas_efectivo(obj)))
        v_mx      = Decimal(str(self.get_ventas_mixto_efectivo(obj)))
        v_bono_ef = Decimal(str(self.get_ventas_bono_efectivo(obj)))
        g_ef   = agg(Gasto.objects.filter(sesion_caja=obj, metodo_pago="efectivo"))
        a_ef   = agg(obj.movimientos.filter(tipo="abono_separado",      metodo_pago="efectivo"))
        ac_ef  = agg(obj.movimientos.filter(tipo="abono_credito",        metodo_pago="efectivo"))
        cs_ef  = agg(obj.movimientos.filter(tipo="cancelacion_separado", metodo_pago="efectivo"))
        im_ef  = agg(obj.movimientos.filter(tipo="ingreso_manual",       metodo_pago="efectivo"))
        dev_ef = self._dev_neto_ef(obj)
        return float(obj.monto_inicial + v_ef + v_mx + v_bono_ef + a_ef + ac_ef + im_ef - g_ef - dev_ef - cs_ef)

    @staticmethod
    def anotaciones():
        """QuerySet annotations requeridas por este serializer (solo totales bulk)."""
        from contabilidad.models import Gasto
        _zero = Value(Decimal("0"), output_field=DecimalField())
        # Subquery evita el JOIN cartesiano que multiplicaría gasto.monto
        # por el número de ventas cuando ambas tablas se unen en un solo annotate.
        gastos_subq = (
            Gasto.objects.filter(sesion_caja=OuterRef("pk"))
            .values("sesion_caja_id")
            .annotate(t=Sum("monto"))
            .values("t")[:1]
        )
        return {
            "ventas_total_ann": Coalesce(
                Sum("ventas__total", filter=Q(ventas__estado="completada")),
                _zero,
            ),
            "gastos_total_ann": Coalesce(
                Subquery(gastos_subq, output_field=DecimalField()),
                _zero,
            ),
            "num_transacciones_ann": Count(
                "ventas",
                filter=Q(ventas__estado="completada"),
                distinct=True,
            ),
        }


# ── Serializer completo para detalle / sesión activa ──────────
class SesionCajaSerializer(serializers.ModelSerializer):
    empleado_nombre       = serializers.SerializerMethodField()
    tienda_nombre         = serializers.CharField(source="tienda.nombre", read_only=True)
    saldo_inicial         = serializers.DecimalField(
        source="monto_inicial", max_digits=12, decimal_places=2, read_only=True
    )
    ventas_total             = serializers.SerializerMethodField()
    ventas_efectivo          = serializers.SerializerMethodField()
    ventas_tarjeta           = serializers.SerializerMethodField()
    ventas_transferencia     = serializers.SerializerMethodField()
    ventas_mixto              = serializers.SerializerMethodField()
    ventas_mixto_efectivo     = serializers.SerializerMethodField()
    ventas_mixto_tarjeta      = serializers.SerializerMethodField()
    ventas_mixto_transferencia = serializers.SerializerMethodField()
    ventas_bono               = serializers.SerializerMethodField()
    ventas_bono_num             = serializers.SerializerMethodField()
    ventas_bono_dif_bono_parte  = serializers.SerializerMethodField()
    ventas_bono_dif_num         = serializers.SerializerMethodField()
    ventas_bono_efectivo        = serializers.SerializerMethodField()
    ventas_bono_tarjeta         = serializers.SerializerMethodField()
    ventas_bono_transferencia   = serializers.SerializerMethodField()
    num_transacciones           = serializers.SerializerMethodField()
    gastos_total             = serializers.SerializerMethodField()
    num_gastos               = serializers.SerializerMethodField()
    gastos_detalle           = serializers.SerializerMethodField()
    devoluciones_detalle     = serializers.SerializerMethodField()
    ventas_detalle           = serializers.SerializerMethodField()
    devoluciones_efectivo    = serializers.SerializerMethodField()
    devoluciones_directas_ef = serializers.SerializerMethodField()
    cambios_cobrar_ef        = serializers.SerializerMethodField()
    cambios_devolver_ef      = serializers.SerializerMethodField()
    cambios_cobrar_tar       = serializers.SerializerMethodField()
    cambios_devolver_tar     = serializers.SerializerMethodField()
    cambios_cobrar_tra       = serializers.SerializerMethodField()
    cambios_devolver_tra     = serializers.SerializerMethodField()
    num_devoluciones         = serializers.SerializerMethodField()
    num_cambios_producto     = serializers.SerializerMethodField()
    abonos_efectivo          = serializers.SerializerMethodField()
    abonos_tarjeta           = serializers.SerializerMethodField()
    abonos_transferencia     = serializers.SerializerMethodField()
    abonos_total             = serializers.SerializerMethodField()
    abonos_credito_efectivo  = serializers.SerializerMethodField()
    abonos_detalle           = serializers.SerializerMethodField()
    cancelaciones_efectivo   = serializers.SerializerMethodField()
    ingresos_manual          = serializers.SerializerMethodField()
    num_abonos               = serializers.SerializerMethodField()
    ingresos_sep_efectivo      = serializers.SerializerMethodField()
    ingresos_sep_tarjeta       = serializers.SerializerMethodField()
    ingresos_sep_transferencia = serializers.SerializerMethodField()
    num_ingresos_sep           = serializers.SerializerMethodField()
    monto_esperado           = serializers.SerializerMethodField()
    desglose_efectivo        = serializers.SerializerMethodField()
    cuentas_resumen              = serializers.SerializerMethodField()
    compra_bonos_efectivo        = serializers.SerializerMethodField()
    compra_bonos_tarjeta         = serializers.SerializerMethodField()
    compra_bonos_transferencia   = serializers.SerializerMethodField()
    compra_bonos_total           = serializers.SerializerMethodField()
    compra_bonos_detalle         = serializers.SerializerMethodField()
    num_compra_bonos             = serializers.SerializerMethodField()

    class Meta:
        model  = SesionCaja
        fields = [
            "id", "tienda", "tienda_nombre",
            "empleado", "empleado_nombre",
            "fecha_apertura", "fecha_cierre",
            "saldo_inicial",
            "monto_final_sistema", "monto_final_real", "base_queda",
            "diferencia", "observaciones", "estado",
            "ventas_total", "ventas_efectivo", "ventas_tarjeta",
            "ventas_transferencia", "ventas_mixto", "ventas_mixto_efectivo",
            "ventas_mixto_tarjeta", "ventas_mixto_transferencia",
            "ventas_bono", "ventas_bono_num",
            "ventas_bono_dif_bono_parte", "ventas_bono_dif_num",
            "ventas_bono_efectivo", "ventas_bono_tarjeta", "ventas_bono_transferencia",
            "num_transacciones", "gastos_total", "num_gastos", "gastos_detalle",
            "ventas_detalle", "devoluciones_detalle",
            "devoluciones_efectivo", "devoluciones_directas_ef",
            "cambios_cobrar_ef", "cambios_devolver_ef",
            "cambios_cobrar_tar", "cambios_devolver_tar",
            "cambios_cobrar_tra", "cambios_devolver_tra",
            "num_devoluciones", "num_cambios_producto",
            "abonos_efectivo", "abonos_tarjeta",
            "abonos_transferencia", "abonos_total",
            "abonos_credito_efectivo", "abonos_detalle",
            "cancelaciones_efectivo", "ingresos_manual",
            "num_abonos",
            "ingresos_sep_efectivo", "ingresos_sep_tarjeta",
            "ingresos_sep_transferencia", "num_ingresos_sep",
            "monto_esperado", "desglose_efectivo", "cuentas_resumen",
            "compra_bonos_efectivo", "compra_bonos_tarjeta",
            "compra_bonos_transferencia", "compra_bonos_total", "num_compra_bonos",
            "compra_bonos_detalle",
        ]
        read_only_fields = [
            "id", "empleado", "fecha_apertura", "fecha_cierre",
            "monto_final_sistema", "diferencia", "estado", "base_queda",
        ]

    def validate_tienda(self, tienda):
        request = self.context.get("request")
        if request and not es_superadmin(request):
            if tienda.empresa != get_empresa(request):
                raise serializers.ValidationError("La tienda no pertenece a tu empresa.")
        return tienda

    def get_empleado_nombre(self, obj):
        if obj.empleado:
            return f"{obj.empleado.nombre} {obj.empleado.apellido}"
        return None

    # ── Ventas ────────────────────────────────────────────────

    def _vsum(self, obj, metodo=None):
        from ventas.models import Venta
        qs = Venta.objects.filter(sesion_caja=obj, estado="completada")
        if metodo:
            qs = qs.filter(metodo_pago=metodo)
        return float(qs.aggregate(t=Sum("total"))["t"] or 0)

    def _bono_pago_sum(self, obj, metodo_pago_venta, metodo_pago_pago):
        from ventas.models import PagoVenta
        return float(PagoVenta.objects.filter(
            venta__sesion_caja=obj,
            venta__estado="completada",
            venta__metodo_pago=metodo_pago_venta,
            metodo=metodo_pago_pago,
        ).aggregate(t=Sum("monto"))["t"] or 0)

    def get_ventas_total(self, obj):         return self._vsum(obj)

    def get_ventas_efectivo(self, obj):
        return self._vsum(obj, "efectivo")

    def get_ventas_tarjeta(self, obj):
        return self._vsum(obj, "tarjeta")

    def get_ventas_transferencia(self, obj):
        return self._vsum(obj, "transferencia")

    def _bono_mixto_non_bono_sum(self, obj, metodo_pago_venta):
        from ventas.models import PagoVenta, Venta
        qs = Venta.objects.filter(sesion_caja=obj, estado="completada", metodo_pago=metodo_pago_venta)
        total     = qs.aggregate(t=Sum("total"))["t"] or Decimal("0")
        bono_part = PagoVenta.objects.filter(venta__in=qs, metodo="bono").aggregate(t=Sum("monto"))["t"] or Decimal("0")
        return float(total - bono_part)

    def get_ventas_bono_efectivo(self, obj):
        return self._bono_mixto_non_bono_sum(obj, "bono_efectivo")

    def get_ventas_bono_tarjeta(self, obj):
        return self._bono_mixto_non_bono_sum(obj, "bono_tarjeta")

    def get_ventas_bono_transferencia(self, obj):
        return self._bono_mixto_non_bono_sum(obj, "bono_transferencia")

    def get_ventas_mixto(self, obj):         return self._vsum(obj, "mixto")

    def get_ventas_bono(self, obj):
        base    = self._vsum(obj, "bono")
        parcial = (
            self._bono_pago_sum(obj, "bono_efectivo",      "bono") +
            self._bono_pago_sum(obj, "bono_tarjeta",       "bono") +
            self._bono_pago_sum(obj, "bono_transferencia", "bono")
        )
        return base + parcial

    def get_ventas_bono_num(self, obj):
        from ventas.models import Venta
        return Venta.objects.filter(
            sesion_caja=obj, estado="completada",
            metodo_pago="bono",
        ).count()

    def get_ventas_bono_dif_bono_parte(self, obj):
        from ventas.models import PagoVenta, Venta
        qs = Venta.objects.filter(
            sesion_caja=obj, estado="completada",
            metodo_pago__in=["bono_efectivo", "bono_tarjeta", "bono_transferencia"],
        )
        return float(PagoVenta.objects.filter(venta__in=qs, metodo="bono").aggregate(t=Sum("monto"))["t"] or 0)

    def get_ventas_bono_dif_num(self, obj):
        from ventas.models import Venta
        return Venta.objects.filter(
            sesion_caja=obj, estado="completada",
            metodo_pago__in=["bono_efectivo", "bono_tarjeta", "bono_transferencia"],
        ).count()

    def get_ventas_mixto_efectivo(self, obj):
        from ventas.models import PagoVenta, Venta
        mixto  = Venta.objects.filter(sesion_caja=obj, estado="completada", metodo_pago="mixto")
        ids_c  = PagoVenta.objects.filter(venta__in=mixto).values("venta_id")
        mx_ef  = PagoVenta.objects.filter(venta__in=mixto, metodo="efectivo").aggregate(t=Sum("monto"))["t"] or Decimal("0")
        mx_lg  = mixto.exclude(id__in=ids_c).aggregate(t=Sum("total"))["t"] or Decimal("0")
        return float(mx_ef + mx_lg)

    def get_ventas_mixto_tarjeta(self, obj):
        from ventas.models import PagoVenta, Venta
        mixto = Venta.objects.filter(sesion_caja=obj, estado="completada", metodo_pago="mixto")
        return float(PagoVenta.objects.filter(venta__in=mixto, metodo="tarjeta").aggregate(t=Sum("monto"))["t"] or Decimal("0"))

    def get_ventas_mixto_transferencia(self, obj):
        from ventas.models import PagoVenta, Venta
        mixto = Venta.objects.filter(sesion_caja=obj, estado="completada", metodo_pago="mixto")
        return float(PagoVenta.objects.filter(venta__in=mixto, metodo="transferencia").aggregate(t=Sum("monto"))["t"] or Decimal("0"))

    def get_num_transacciones(self, obj):
        from ventas.models import Venta
        return Venta.objects.filter(sesion_caja=obj, estado="completada").count()

    # ── Gastos ────────────────────────────────────────────────

    def get_gastos_total(self, obj):
        from contabilidad.models import Gasto
        return float(Gasto.objects.filter(sesion_caja=obj).aggregate(t=Sum("monto"))["t"] or 0)

    def get_num_gastos(self, obj):
        from contabilidad.models import Gasto
        return Gasto.objects.filter(sesion_caja=obj).count()

    def get_gastos_detalle(self, obj):
        from contabilidad.models import Gasto
        return list(
            Gasto.objects.filter(sesion_caja=obj)
            .values("categoria", "descripcion", "monto", "metodo_pago")
        )

    def get_ventas_detalle(self, obj):
        from ventas.models import Venta
        ventas = (
            Venta.objects
            .filter(sesion_caja=obj, estado="completada")
            .select_related("cliente", "empleado", "cuenta_destino")
            .prefetch_related("detalles__producto", "pagos")
            .order_by("created_at")
        )
        from caja.desglose_turno import partes_de_venta
        result = []
        for v in ventas:
            # Hora de Colombia (antes salía en UTC, 5 horas corrida).
            hora = timezone.localtime(v.created_at).strftime("%H:%M") if v.created_at else ""
            partes = partes_de_venta(v)
            cliente = ""
            if v.cliente:
                cliente = f"{v.cliente.nombre} {getattr(v.cliente, 'apellido', '')}".strip()
            productos = [
                {
                    "producto":   det.producto.nombre,
                    "cantidad":   float(det.cantidad),
                    "precio":     float(det.precio_unitario),
                    "subtotal":   float(det.subtotal),
                }
                for det in v.detalles.all()
            ]
            result.append({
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
        return result

    def get_devoluciones_detalle(self, obj):
        from devoluciones.models import Devolucion
        cierre = obj.fecha_cierre or timezone.now()
        devs = (
            Devolucion.objects
            .filter(
                tienda=obj.tienda,
                estado="procesada",
                created_at__gte=obj.fecha_apertura,
                created_at__lte=cierre,
            )
            .select_related("venta", "cuenta_destino", "producto_reemplazo", "bono_favor", "autorizado_por")
            .prefetch_related("detalles__producto", "reemplazos__producto")
            .order_by("created_at")
        )
        result = []
        for d in devs:
            productos = [
                {"producto": det.producto.nombre, "cantidad": float(det.cantidad)}
                for det in d.detalles.all()
            ]
            reemplazos_lista = [
                {"nombre": r.producto.nombre, "cantidad": float(r.cantidad), "subtotal": float(r.subtotal)}
                for r in d.reemplazos.all()
            ]
            metodo = d.metodo_pago_diferencia if (d.tipo == "cambio" and d.metodo_pago_diferencia) else d.metodo_devolucion
            result.append({
                "id":                  d.id,
                "venta_numero":        d.referencia,
                "tipo":                d.tipo,
                "tipo_diferencia":     d.tipo_diferencia or "",
                "total_devuelto":      float(d.total_devuelto),
                "diferencia":          float(d.diferencia or 0),
                "metodo":              metodo,
                "cuenta_nombre":       d.cuenta_destino.nombre if d.cuenta_destino else None,
                "cuenta_tipo":         d.cuenta_destino.tipo if d.cuenta_destino else None,
                "producto_reemplazo":  d.producto_reemplazo.nombre if d.producto_reemplazo else None,
                "reemplazos":          reemplazos_lista,
                "productos_devueltos": productos,
                "a_bono":              float(d.a_bono or 0),
                "bono_codigo":         d.bono_favor.codigo if d.bono_favor_id else None,
                "autorizado_por":      (f"{d.autorizado_por.nombre} {d.autorizado_por.apellido}".strip()
                                        if d.autorizado_por_id else None),
                "motivo_plata":        d.motivo_plata or "",
            })
        return result

    # ── Abonos ────────────────────────────────────────────────

    def _abono_post_qs(self, obj):
        return obj.movimientos.filter(tipo="abono_separado").exclude(descripcion__icontains="Abono inicial")

    def _ingreso_sep_qs(self, obj):
        return obj.movimientos.filter(tipo="abono_separado", descripcion__icontains="Abono inicial")

    def get_abonos_efectivo(self, obj):
        return float(self._abono_post_qs(obj).filter(metodo_pago="efectivo").aggregate(t=Sum("monto"))["t"] or 0)
    def get_abonos_tarjeta(self, obj):
        return float(self._abono_post_qs(obj).filter(metodo_pago="tarjeta").aggregate(t=Sum("monto"))["t"] or 0)
    def get_abonos_transferencia(self, obj):
        return float(self._abono_post_qs(obj).filter(metodo_pago="transferencia").aggregate(t=Sum("monto"))["t"] or 0)
    def get_abonos_total(self, obj):
        return float(self._abono_post_qs(obj).aggregate(t=Sum("monto"))["t"] or 0)
    def get_ingresos_sep_efectivo(self, obj):
        return float(self._ingreso_sep_qs(obj).filter(metodo_pago="efectivo").aggregate(t=Sum("monto"))["t"] or 0)
    def get_ingresos_sep_tarjeta(self, obj):
        return float(self._ingreso_sep_qs(obj).filter(metodo_pago="tarjeta").aggregate(t=Sum("monto"))["t"] or 0)
    def get_ingresos_sep_transferencia(self, obj):
        return float(self._ingreso_sep_qs(obj).filter(metodo_pago="transferencia").aggregate(t=Sum("monto"))["t"] or 0)
    def get_num_ingresos_sep(self, obj):
        return self._ingreso_sep_qs(obj).count()
    def get_abonos_detalle(self, obj):
        from django.utils import timezone as tz
        result = []
        for m in obj.movimientos.filter(tipo="abono_separado").select_related("cuenta_bancaria").order_by("created_at"):
            hora = tz.localtime(m.created_at).strftime("%H:%M") if m.created_at else ""
            result.append({
                "monto":         float(m.monto),
                "metodo_pago":   m.metodo_pago,
                "descripcion":   m.descripcion,
                "hora":          hora,
                "cuenta_nombre": m.cuenta_bancaria.nombre if m.cuenta_bancaria else None,
                "cuenta_tipo":   m.cuenta_bancaria.tipo if m.cuenta_bancaria else None,
            })
        return result
    def get_abonos_credito_efectivo(self, obj):
        return float(obj.movimientos.filter(tipo="abono_credito", metodo_pago="efectivo").aggregate(t=Sum("monto"))["t"] or 0)
    def get_cancelaciones_efectivo(self, obj):
        return float(obj.movimientos.filter(tipo="cancelacion_separado", metodo_pago="efectivo").aggregate(t=Sum("monto"))["t"] or 0)
    def get_ingresos_manual(self, obj):
        return float(obj.movimientos.filter(tipo="ingreso_manual", metodo_pago="efectivo").aggregate(t=Sum("monto"))["t"] or 0)
    def get_num_abonos(self, obj):
        return contar_pagos(self._abono_post_qs(obj))

    # ── Devoluciones ──────────────────────────────────────────

    def _base_dev_hist(self, obj):
        from devoluciones.models import Devolucion
        cierre = obj.fecha_cierre or timezone.now()
        return Devolucion.objects.filter(
            tienda=obj.tienda,
            estado="procesada",
            created_at__gte=obj.fecha_apertura,
            created_at__lte=cierre,
        )

    def _dev_cache_all(self, obj):
        if not hasattr(self, "_dev_full_cache"):
            base         = self._base_dev_hist(obj)
            dev          = float(base.filter(tipo="devolucion", metodo_devolucion="efectivo").aggregate(t=Sum(REEMBOLSADO))["t"] or 0)
            cobrar       = float(base.filter(tipo="cambio", tipo_diferencia="cobrar",   metodo_pago_diferencia="efectivo").aggregate(t=Sum("diferencia"))["t"] or 0)
            devolver     = float(base.filter(tipo="cambio", tipo_diferencia="devolver", metodo_pago_diferencia="efectivo").aggregate(t=Sum("diferencia"))["t"] or 0)
            cobrar_tar   = float(base.filter(tipo="cambio", tipo_diferencia="cobrar",   metodo_pago_diferencia="tarjeta").aggregate(t=Sum("diferencia"))["t"] or 0)
            devolver_tar = float(base.filter(tipo="cambio", tipo_diferencia="devolver", metodo_pago_diferencia="tarjeta").aggregate(t=Sum("diferencia"))["t"] or 0)
            cobrar_tra   = float(base.filter(tipo="cambio", tipo_diferencia="cobrar",   metodo_pago_diferencia="transferencia").aggregate(t=Sum("diferencia"))["t"] or 0)
            devolver_tra = float(base.filter(tipo="cambio", tipo_diferencia="devolver", metodo_pago_diferencia="transferencia").aggregate(t=Sum("diferencia"))["t"] or 0)
            self._dev_full_cache = (dev, cobrar, devolver, cobrar_tar, devolver_tar, cobrar_tra, devolver_tra)
        return self._dev_full_cache

    def _dev_efectivo_neto(self, obj) -> Decimal:
        c = self._dev_cache_all(obj)
        dev, cobrar, devolver = c[0], c[1], c[2]
        return Decimal(str(dev + devolver - cobrar))

    def get_devoluciones_efectivo(self, obj):    return float(self._dev_efectivo_neto(obj))
    def get_devoluciones_directas_ef(self, obj): return self._dev_cache_all(obj)[0]
    def get_cambios_cobrar_ef(self, obj):        return self._dev_cache_all(obj)[1]
    def get_cambios_devolver_ef(self, obj):      return self._dev_cache_all(obj)[2]
    def get_cambios_cobrar_tar(self, obj):       return self._dev_cache_all(obj)[3]
    def get_cambios_devolver_tar(self, obj):     return self._dev_cache_all(obj)[4]
    def get_cambios_cobrar_tra(self, obj):       return self._dev_cache_all(obj)[5]
    def get_cambios_devolver_tra(self, obj):     return self._dev_cache_all(obj)[6]

    def get_num_devoluciones(self, obj):
        return self._base_dev_hist(obj).count()

    def get_num_cambios_producto(self, obj):
        return self._base_dev_hist(obj).filter(
            tipo="cambio", producto_reemplazo__isnull=False,
        ).count()

    # ── Cuentas bancarias del turno ───────────────────────────

    def get_cuentas_resumen(self, obj):
        from configuracion.models import CuentaBancaria
        from configuracion.resumen_cuentas import resumen_cuentas
        from django.db.models import Q

        cuentas = CuentaBancaria.objects.filter(
            empresa=obj.tienda.empresa,
        ).filter(
            Q(tienda=obj.tienda) | Q(tienda__isnull=True)
        )
        return resumen_cuentas(obj.tienda, cuentas, sesion=obj)

    # ── Compra de bonos ───────────────────────────────────────

    def _compra_bonos_qs(self, obj):
        from bonos.models import Bono
        return Bono.objects.filter(venta_origen__sesion_caja=obj)

    def get_compra_bonos_detalle(self, obj):
        """
        Cada bono vendido con el metodo y el tipo de cuenta que lo recibio.
        El bono no guarda cuenta propia: se toma la de su venta de origen,
        para poder separar Nequi / DaviPlata / Bancolombia en el formato.
        """
        return [
            {
                "monto":       float(b.valor_original),
                "metodo_pago": b.metodo_pago,
                "cuenta_tipo": (
                    b.venta_origen.cuenta_destino.tipo
                    if b.venta_origen and b.venta_origen.cuenta_destino
                    else None
                ),
            }
            for b in self._compra_bonos_qs(obj)
                         .select_related("venta_origen__cuenta_destino")
        ]

    def get_compra_bonos_efectivo(self, obj):
        return float(self._compra_bonos_qs(obj).filter(metodo_pago="efectivo").aggregate(t=Sum("valor_original"))["t"] or 0)

    def get_compra_bonos_tarjeta(self, obj):
        return float(self._compra_bonos_qs(obj).filter(metodo_pago="tarjeta").aggregate(t=Sum("valor_original"))["t"] or 0)

    def get_compra_bonos_transferencia(self, obj):
        return float(self._compra_bonos_qs(obj).filter(metodo_pago="transferencia").aggregate(t=Sum("valor_original"))["t"] or 0)

    def get_compra_bonos_total(self, obj):
        return float(self._compra_bonos_qs(obj).aggregate(t=Sum("valor_original"))["t"] or 0)

    def get_num_compra_bonos(self, obj):
        return self._compra_bonos_qs(obj).count()

    # ── Monto esperado ────────────────────────────────────────

    def _piezas_efectivo(self, obj) -> dict:
        """Lo que entra y sale del cajón en el turno; el esperado es su suma."""
        if not hasattr(self, "_piezas_cache"):
            from ventas.models import PagoVenta, Venta
            from contabilidad.models import Gasto

            def vsum(qs): return qs.aggregate(t=Sum("total"))["t"] or Decimal("0")
            def agg(qs):  return qs.aggregate(t=Sum("monto"))["t"]  or Decimal("0")

            base_v     = Venta.objects.filter(sesion_caja=obj, estado="completada")
            v_ef       = vsum(base_v.filter(metodo_pago="efectivo"))
            mixto      = base_v.filter(metodo_pago="mixto")
            ids_con    = PagoVenta.objects.filter(venta__in=mixto).values("venta_id")
            v_mx_ef    = PagoVenta.objects.filter(venta__in=mixto, metodo="efectivo").aggregate(t=Sum("monto"))["t"] or Decimal("0")
            v_mx_lg    = mixto.exclude(id__in=ids_con).aggregate(t=Sum("total"))["t"] or Decimal("0")
            bono_ef_qs = base_v.filter(metodo_pago="bono_efectivo")
            bono_ef_t  = bono_ef_qs.aggregate(t=Sum("total"))["t"] or Decimal("0")
            bono_ef_b  = PagoVenta.objects.filter(venta__in=bono_ef_qs, metodo="bono").aggregate(t=Sum("monto"))["t"] or Decimal("0")
            dev, cobrar, devolver = (Decimal(str(x)) for x in self._dev_cache_all(obj)[:3])
            movs = obj.movimientos
            self._piezas_cache = {
                "base":     obj.monto_inicial or Decimal("0"),
                "ventas":   v_ef + v_mx_ef + v_mx_lg + (bono_ef_t - bono_ef_b),
                "abonos":   agg(movs.filter(tipo__in=["abono_separado", "abono_credito"], metodo_pago="efectivo")),
                "ingresos": agg(movs.filter(tipo="ingreso_manual", metodo_pago="efectivo")),
                "cambios":  cobrar,
                "gastos":   agg(Gasto.objects.filter(sesion_caja=obj, metodo_pago="efectivo")),
                "devuelto": dev + devolver,
                "cancelaciones": agg(movs.filter(tipo="cancelacion_separado", metodo_pago="efectivo")),
            }
        return self._piezas_cache

    def get_monto_esperado(self, obj):
        # Turno cerrado: lo que el cierre guardó. Recalcularlo con las reglas
        # de hoy lo descuadra con lo contado y la diferencia (turnos #69 y #70
        # se cerraron cuando el efectivo de "bono + efectivo" no se contaba).
        if obj.estado == "cerrada" and obj.monto_final_sistema is not None:
            return float(obj.monto_final_sistema)
        p = self._piezas_efectivo(obj)
        return float(p["base"] + p["ventas"] + p["abonos"] + p["ingresos"] + p["cambios"]
                     - p["gastos"] - p["devuelto"] - p["cancelaciones"])

    def get_desglose_efectivo(self, obj):
        """
        De dónde sale el efectivo esperado y cómo se pagaron las ventas, para
        la tarjeta de caja: "Ventas $120.000" junto a "Esperado $144.000" no
        se entendía sin ver que solo $44.000 fueron en efectivo.
        """
        from contabilidad.models import Gasto
        from ventas.models import Venta
        from .desglose_turno import partes_de_venta

        medios = {"efectivo": Decimal("0"), "tarjeta": Decimal("0"),
                  "transferencia": Decimal("0"), "bono": Decimal("0")}
        total = Decimal("0")
        for v in Venta.objects.filter(sesion_caja=obj, estado="completada").prefetch_related("pagos"):
            total += v.total or 0
            for k, x in partes_de_venta(v).items():
                medios[k] += x
        # A crédito, o la parte cubierta con lo devuelto en un cambio.
        medios["otros"] = total - sum(medios.values())
        gastos = Gasto.objects.filter(sesion_caja=obj)
        g_total = gastos.aggregate(t=Sum("monto"))["t"] or Decimal("0")
        p = self._piezas_efectivo(obj)
        return {
            "ventas": {k: float(x) for k, x in medios.items()},
            "gastos": {"efectivo": float(p["gastos"]), "otros": float(g_total - p["gastos"])},
            "esperado": {k: float(x) for k, x in p.items()},
        }


class AbrirCajaSerializer(serializers.Serializer):
    monto_inicial = serializers.DecimalField(max_digits=12, decimal_places=2, min_value=Decimal("0"))


class CerrarCajaSerializer(serializers.Serializer):
    # Todo lo que había en el cajón: lo que se entrega + la base que se queda.
    monto_final_real = serializers.DecimalField(max_digits=12, decimal_places=2, min_value=Decimal("0"))
    observaciones    = serializers.CharField(required=False, allow_blank=True)
    # Base que se deja en el cajón para el siguiente turno (cierre nuevo).
    # Sin ella es un cierre de los de antes: se contó todo junto.
    base_queda       = serializers.DecimalField(
        max_digits=12, decimal_places=2, min_value=Decimal("0"), required=False, allow_null=True,
    )

    def validate(self, data):
        base = data.get("base_queda")
        if base is not None and base > data["monto_final_real"]:
            raise serializers.ValidationError(
                {"base_queda": "La base que queda no puede ser mayor que lo que había en el cajón."}
            )
        return data
