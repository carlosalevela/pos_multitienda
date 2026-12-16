from decimal import Decimal

from django.db import transaction
from django.db.models import Q, Sum
from rest_framework import generics, status
from rest_framework.response import Response
from rest_framework.views import APIView

from core.permissions import (
    EsAdminOSupervisor, EsAdminSupervisorOCajero,
    es_superadmin, get_empresa, scope_qs,
)
from productos.models import Inventario, MovimientoInventario, Producto
from ventas.models import PagoVenta, Venta
from .models import Devolucion, DetalleDevolucion, DetalleReemplazo
from .serializers import DevolucionSerializer
from . import reglas
from .reglas import CERO, Rechazo


# ── Helpers ───────────────────────────────────────────────
def _es_otra_tienda(user, tienda_id) -> bool:
    return user.tienda_id is not None and user.tienda_id != tienda_id


class _Rechazo(Exception):
    def __init__(self, mensaje):
        super().__init__(mensaje)
        self.mensaje = mensaje


def _cuenta_de_tienda(cuenta_id, tienda):
    """La cuenta destino solo puede ser de la empresa y de esa tienda
    (o de todas las tiendas). Antes se aceptaba cualquiera, aun de otra
    empresa, y un id malo se ignoraba en silencio."""
    if not cuenta_id:
        return None
    from configuracion.models import CuentaBancaria
    from django.db.models import Q as _Q
    try:
        cid = int(cuenta_id)
    except (TypeError, ValueError):
        raise _Rechazo("La cuenta elegida no es válida.")
    cuenta = CuentaBancaria.objects.filter(
        _Q(tienda=tienda) | _Q(tienda__isnull=True),
        pk=cid, empresa_id=tienda.empresa_id, activo=True).first()
    if cuenta is None:
        raise _Rechazo("Esa cuenta no es de esta tienda.")
    return cuenta


def _exigir_caja(tienda):
    """La plata en efectivo sale o entra del cajón: tiene que haber una
    caja abierta para que quede en su cuadre."""
    from caja.models import SesionCaja
    if not SesionCaja.objects.filter(tienda=tienda, estado="abierta").exists():
        raise _Rechazo(f"{tienda.nombre} no tiene la caja abierta. Ábrela o "
                       "elige transferencia o tarjeta.")


def _restaurar_stock(devolucion: Devolucion, empleado, venta) -> None:
    for detalle in devolucion.detalles.select_related("producto"):
        # Asegurar que la fila existe antes de lockear (evita IntegrityError en concurrent creates)
        Inventario.objects.get_or_create(
            producto=detalle.producto,
            tienda=devolucion.tienda,
            defaults={
                "stock_actual":  Decimal("0"),
                "stock_averias": Decimal("0"),
                "stock_minimo":  Decimal("0"),
                "stock_maximo":  Decimal("0"),
            },
        )
        inv = Inventario.objects.select_for_update().get(
            producto=detalle.producto,
            tienda=devolucion.tienda,
        )
        if detalle.a_averias:
            inv.stock_averias += detalle.cantidad
            inv.save(update_fields=["stock_averias"])
        else:
            # Vino en buen estado: se puede volver a vender.
            inv.stock_actual += detalle.cantidad
            inv.save(update_fields=["stock_actual"])
        MovimientoInventario.objects.create(
            producto=detalle.producto, tienda=devolucion.tienda,
            empleado=empleado, tipo="dano" if detalle.a_averias else "entrada",
            cantidad=detalle.cantidad, referencia_tipo="devolucion",
            referencia_id=devolucion.id,
            observacion=f"Devolución DEV-{devolucion.id} | "
                        f"{venta.numero_factura} → "
                        f"{'avería' if detalle.a_averias else 'stock (buen estado)'}",
        )


def _restaurar_stock_cambio(devolucion: Devolucion, empleado, venta) -> None:
    """Cambio: el producto recibido del cliente vuelve al inventario o a averías
    según motivo_cambio ('gusto' → stock_actual; 'averia'/'producto_danado' → stock_averias).
    """
    for detalle in devolucion.detalles.select_related("producto"):
        es_averia = detalle.a_averias
        Inventario.objects.get_or_create(
            producto=detalle.producto,
            tienda=devolucion.tienda,
            defaults={
                "stock_actual":  Decimal("0"),
                "stock_averias": Decimal("0"),
                "stock_minimo":  Decimal("0"),
                "stock_maximo":  Decimal("0"),
            },
        )
        inv = Inventario.objects.select_for_update().get(
            producto=detalle.producto,
            tienda=devolucion.tienda,
        )
        if es_averia:
            inv.stock_averias += detalle.cantidad
            inv.save(update_fields=["stock_averias"])
            tipo_mov = "dano"
            obs = (f"Cambio DEV-{devolucion.id} | "
                   f"{venta.numero_factura} → avería")
        else:
            inv.stock_actual += detalle.cantidad
            inv.save(update_fields=["stock_actual"])
            tipo_mov = "entrada"
            obs = (f"Cambio DEV-{devolucion.id} | "
                   f"{venta.numero_factura} → devuelto a inventario")
        MovimientoInventario.objects.create(
            producto=detalle.producto, tienda=devolucion.tienda,
            empleado=empleado, tipo=tipo_mov,
            cantidad=detalle.cantidad, referencia_tipo="cambio",
            referencia_id=devolucion.id,
            observacion=obs,
        )


def _revertir_stock(devolucion: Devolucion, empleado) -> None:
    """Cancela una DEVOLUCIÓN: saca cada producto de donde entró (averías
    o stock) y quita el abono que hizo a la deuda de una venta a crédito."""
    for detalle in devolucion.detalles.select_related("producto"):
        inv = Inventario.objects.select_for_update().filter(
            producto=detalle.producto,
            tienda=devolucion.tienda,
        ).first()
        if inv:
            if detalle.a_averias:
                inv.stock_averias = max(
                    Decimal("0"), inv.stock_averias - detalle.cantidad)
                inv.save(update_fields=["stock_averias"])
            else:
                inv.stock_actual = max(
                    Decimal("0"), inv.stock_actual - detalle.cantidad)
                inv.save(update_fields=["stock_actual"])
        MovimientoInventario.objects.create(
            producto=detalle.producto, tienda=devolucion.tienda,
            empleado=empleado, tipo="ajuste",
            cantidad=detalle.cantidad,
            referencia_tipo="cancelacion_devolucion",
            referencia_id=devolucion.id,
            observacion=f"Cancelación DEV-{devolucion.id} | "
                        f"{'avería' if detalle.a_averias else 'stock'} revertido",
        )
    reglas.quitar_abono(devolucion)


def _revertir_stock_cambio(devolucion: Devolucion, empleado) -> None:
    """Cancela un CAMBIO:
    - Quita el producto recibido del cliente de donde fue almacenado
      (stock_actual si era 'gusto'; stock_averias si era 'averia'/'producto_danado').
    - Devuelve a stock_actual los productos entregados al cliente.
    """
    # 1) Revertir lo que el cliente trajo (cada producto de donde quedó)
    for detalle in devolucion.detalles.select_related("producto"):
        es_averia = detalle.a_averias
        inv = Inventario.objects.select_for_update().filter(
            producto=detalle.producto,
            tienda=devolucion.tienda,
        ).first()
        if inv:
            if es_averia:
                inv.stock_averias = max(
                    Decimal("0"), inv.stock_averias - detalle.cantidad)
                inv.save(update_fields=["stock_averias"])
                obs = (f"Cancelación DEV-{devolucion.id} | "
                       f"producto revertido de averías")
            else:
                inv.stock_actual = max(
                    Decimal("0"), inv.stock_actual - detalle.cantidad)
                inv.save(update_fields=["stock_actual"])
                obs = (f"Cancelación DEV-{devolucion.id} | "
                       f"producto revertido de inventario")
        else:
            obs = f"Cancelación DEV-{devolucion.id} | sin inventario"
        MovimientoInventario.objects.create(
            producto=detalle.producto, tienda=devolucion.tienda,
            empleado=empleado, tipo="ajuste",
            cantidad=detalle.cantidad,
            referencia_tipo="cancelacion_cambio",
            referencia_id=devolucion.id,
            observacion=obs,
        )
    # 2) Restaurar lo que se entregó al cliente (vuelve a stock_actual)
    for reemplazo in devolucion.reemplazos.select_related("producto"):
        Inventario.objects.get_or_create(
            producto=reemplazo.producto,
            tienda=devolucion.tienda,
            defaults={
                "stock_actual":  Decimal("0"),
                "stock_averias": Decimal("0"),
                "stock_minimo":  Decimal("0"),
                "stock_maximo":  Decimal("0"),
            },
        )
        inv = Inventario.objects.select_for_update().get(
            producto=reemplazo.producto,
            tienda=devolucion.tienda,
        )
        inv.stock_actual += reemplazo.cantidad
        inv.save(update_fields=["stock_actual"])
        MovimientoInventario.objects.create(
            producto=reemplazo.producto, tienda=devolucion.tienda,
            empleado=empleado, tipo="entrada",
            cantidad=reemplazo.cantidad,
            referencia_tipo="cancelacion_cambio",
            referencia_id=devolucion.id,
            observacion=f"Cancelación DEV-{devolucion.id} | "
                        f"producto entregado devuelto a inventario",
        )
    # 3) Lo que abonó a la deuda de una venta a crédito.
    reglas.quitar_abono(devolucion)


def _con_precios_de_venta(detalles_data, precios):
    """Copia de los detalles con el precio que el cliente pagó de verdad.
    El precio que manda la app se ignora (antes con él se podía devolver más
    plata de la que se cobró)."""
    salida = []
    for item in detalles_data or []:
        if not isinstance(item, dict):
            raise Rechazo("Datos de detalle inválidos.")
        try:
            prod_id = int(item.get("producto", 0))
        except (TypeError, ValueError):
            raise Rechazo("Datos de detalle inválidos.")
        if prod_id not in precios:
            raise Rechazo(f"Producto ID {prod_id} no pertenece a esta venta.")
        salida.append({**item, "precio_unitario": str(precios[prod_id])})
    return salida


def _datos_bono(bono):
    if bono is None:
        return {"bono_codigo": None, "bono_saldo": 0, "bono_vence": None}
    return {"bono_codigo": bono.codigo, "bono_saldo": float(bono.saldo),
            "bono_vence": bono.fecha_vencimiento.isoformat()}


# ── Mixin base ────────────────────────────────────────────
class _DevolucionMixin:
    def get_base_queryset(self):
        qs = scope_qs(
            self.request,
            Devolucion.objects.select_related(
                "venta__cliente", "separado__cliente", "tienda", "empleado",
                "autorizado_por", "bono_favor",
                "cambio_origen__venta__cliente", "cambio_origen__separado__cliente"
            ).prefetch_related("detalles__producto", "reemplazos__producto"),
        )
        if (not es_superadmin(self.request) and
                self.request.user.rol in ("supervisor", "cajero")):
            qs = qs.filter(tienda_id=self.request.user.tienda_id)
        return qs

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context["request"] = self.request
        return context


# ── Crear devolución ──────────────────────────────────────
class CrearDevolucionView(APIView):
    permission_classes = [EsAdminSupervisorOCajero]

    @transaction.atomic
    def post(self, request):
        venta_id = request.data.get("venta")
        try:
            qs    = Venta.objects.select_for_update()
            venta = qs.get(pk=venta_id) if es_superadmin(request) \
                else qs.get(pk=venta_id,
                            tienda__empresa=get_empresa(request))
        except (Venta.DoesNotExist, TypeError, ValueError):
            return Response(
                {"error": "Venta no encontrada."},
                status=status.HTTP_404_NOT_FOUND)

        if (request.user.rol in ("supervisor", "cajero") and
                _es_otra_tienda(request.user, venta.tienda_id)):
            return Response(
                {"error": "No tienes permiso para devolver "
                          "ventas de otra tienda."},
                status=status.HTTP_403_FORBIDDEN)

        try:
            detalles_srv = _con_precios_de_venta(
                request.data.get("detalles", []), reglas.precios_pagados(venta))
        except Rechazo as e:
            return Response({"error": e.mensaje}, status=e.status)
        datos = {
            "venta":             venta.id,
            "metodo_devolucion": request.data.get("metodo_devolucion", "efectivo"),
            "observaciones":     request.data.get("observaciones", ""),
            "detalles":          detalles_srv,
        }
        serializer = DevolucionSerializer(data=datos, context={"request": request})
        if not serializer.is_valid():
            return Response(
                serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        vendido = {}
        for d in venta.detalles.all():
            vendido[d.producto_id] = vendido.get(d.producto_id, Decimal("0")) + d.cantidad
        ya_devuelto = {
            dd["producto_id"]: dd["total"]
            for dd in (
                DetalleDevolucion.objects
                .filter(devolucion__venta=venta,
                        devolucion__estado="procesada")
                .values("producto_id")
                .annotate(total=Sum("cantidad"))
            )
        }

        for item in detalles_srv:
            try:
                prod_id  = int(item.get("producto", 0))
                cantidad = Decimal(str(item.get("cantidad", 0)))
            except (TypeError, ValueError):
                return Response(
                    {"error": "Datos de detalle inválidos."},
                    status=status.HTTP_400_BAD_REQUEST)

            disponible = vendido[prod_id] - ya_devuelto.get(
                prod_id, Decimal("0"))
            if cantidad > disponible:
                return Response(
                    {"error": f"Producto ID {prod_id}: solo quedan "
                              f"{disponible} unidades disponibles."},
                    status=status.HTTP_400_BAD_REQUEST)

        # Lo que se le reconoce al cliente, en este orden:
        #   1) Venta a crédito con saldo: abona primero a la deuda.
        #   2) Lo que pagó con un bono: vuelve como saldo a favor, nunca en plata.
        #   3) El resto: en plata (según la regla de la tienda) o en un bono.
        total = sum((d["subtotal"] for d in serializer.validated_data["detalles"]), Decimal("0"))
        aplicar = Decimal("0")
        if venta.a_credito:
            saldo = venta.saldo_pendiente
            if saldo > 0:
                aplicar = min(total, saldo)
        resto = total - aplicar
        forzado_bono = min(resto, reglas.bono_pendiente_de_volver(venta))
        metodo = serializer.validated_data.get("metodo_devolucion", "efectivo")
        config = reglas.config_de(venta.tienda)

        try:
            if metodo == "saldo_favor":
                if not config.favor_en_bono and resto > forzado_bono:
                    raise Rechazo("En esta tienda no se deja saldo a favor.")
                a_bono = resto
            else:
                a_bono = forzado_bono
            plata = resto - a_bono
            autorizado_por, motivo_plata = None, ""
            cuenta_destino = None
            if plata > 0:
                if metodo not in ("efectivo", "transferencia", "tarjeta"):
                    raise Rechazo("Elige cómo se devuelve la plata.")
                autorizado_por, motivo_plata = reglas.autorizar_plata(request, venta.tienda, config)
                if metodo == "efectivo":
                    _exigir_caja(venta.tienda)
                else:
                    cuenta_destino = _cuenta_de_tienda(request.data.get("cuenta_destino"), venta.tienda)
            elif a_bono > 0:
                metodo = "saldo_favor"
            else:
                metodo = "nota_credito"   # todo fue a la deuda: no salió plata
        except _Rechazo as e:
            return Response({"error": e.mensaje}, status=status.HTTP_400_BAD_REQUEST)
        except Rechazo as e:
            return Response({"error": e.mensaje}, status=e.status)

        devolucion = serializer.save(
            empleado=request.user, tienda=venta.tienda,
            cuenta_destino=cuenta_destino, metodo_devolucion=metodo,
            abonado_credito=aplicar, a_bono=a_bono,
            autorizado_por=autorizado_por, motivo_plata=motivo_plata)
        _restaurar_stock(devolucion, request.user, venta)

        if aplicar > 0:
            PagoVenta.objects.create(venta=venta, metodo="nota_credito", monto=aplicar)
        bono = None
        if a_bono > 0:
            bono = reglas.crear_bono_favor(venta, venta.tienda, a_bono, config)
            devolucion.bono_favor = bono
            devolucion.save(update_fields=["bono_favor"])

        return Response({
            "detail":          "Devolución procesada correctamente.",
            "devolucion_id":   devolucion.id,
            "venta":           venta.numero_factura,
            "total_devuelto":  float(devolucion.total_devuelto),
            "abonado_credito": float(devolucion.abonado_credito),
            "a_bono":          float(a_bono),
            "reembolsado":     float(plata),
            "metodo":          devolucion.metodo_devolucion,
            **_datos_bono(bono),
            "productos_devueltos": [
                {
                    "producto": d.producto.nombre,
                    "cantidad": float(d.cantidad),
                    "subtotal": float(d.subtotal),
                }
                for d in devolucion.detalles.select_related("producto")
            ],
        }, status=status.HTTP_201_CREATED)


# ── Cambio de producto ────────────────────────────────────
class CambioProductoView(APIView):
    permission_classes = [EsAdminSupervisorOCajero]

    @transaction.atomic
    def post(self, request):
        venta_id = request.data.get("venta")
        try:
            qs    = Venta.objects.select_for_update()
            venta = qs.get(pk=venta_id) if es_superadmin(request) \
                else qs.get(pk=venta_id,
                            tienda__empresa=get_empresa(request))
        except (Venta.DoesNotExist, TypeError, ValueError):
            return Response(
                {"error": "Venta no encontrada."},
                status=status.HTTP_404_NOT_FOUND)

        if (request.user.rol in ("supervisor", "cajero") and
                _es_otra_tienda(request.user, venta.tienda_id)):
            return Response(
                {"error": "No tienes permiso para cambiar productos "
                          "de otra tienda."},
                status=status.HTTP_403_FORBIDDEN)

        if not request.data.get("detalles"):
            return Response(
                {"error": "Debes incluir al menos un producto a devolver."},
                status=status.HTTP_400_BAD_REQUEST)
        try:
            detalles_data = _con_precios_de_venta(
                request.data.get("detalles", []), reglas.precios_pagados(venta))
        except Rechazo as e:
            return Response({"error": e.mensaje}, status=e.status)

        vendido = {}
        for d in venta.detalles.all():
            vendido[d.producto_id] = vendido.get(d.producto_id, Decimal("0")) + d.cantidad
        ya_devuelto = {
            dd["producto_id"]: dd["total"]
            for dd in (
                DetalleDevolucion.objects
                .filter(devolucion__venta=venta,
                        devolucion__estado="procesada")
                .values("producto_id")
                .annotate(total=Sum("cantidad"))
            )
        }

        total_devuelto = Decimal("0")
        for item in detalles_data:
            try:
                prod_id         = int(item.get("producto", 0))
                cantidad        = Decimal(str(item.get("cantidad", 0)))
                precio_unitario = Decimal(str(item["precio_unitario"]))
            except (TypeError, ValueError, ArithmeticError):
                return Response(
                    {"error": "Datos de detalle inválidos."},
                    status=status.HTTP_400_BAD_REQUEST)

            disponible = vendido[prod_id] - ya_devuelto.get(
                prod_id, Decimal("0"))
            if cantidad > disponible:
                return Response(
                    {"error": f"Producto ID {prod_id}: solo quedan "
                              f"{disponible} unidades disponibles."},
                    status=status.HTTP_400_BAD_REQUEST)
            total_devuelto += cantidad * precio_unitario

        # ── Productos de reemplazo (lista) ───────────────────
        productos_reemplazo_data = request.data.get("productos_reemplazo", [])
        # Compatibilidad con el campo legacy producto_reemplazo / cantidad_reemplazo
        if not productos_reemplazo_data:
            pr_id  = request.data.get("producto_reemplazo")
            pr_qty = request.data.get("cantidad_reemplazo", 0)
            if pr_id:
                productos_reemplazo_data = [{"producto": pr_id, "cantidad": pr_qty}]

        if not productos_reemplazo_data:
            return Response(
                {"error": "Debes indicar al menos un producto de reemplazo."},
                status=status.HTTP_400_BAD_REQUEST)

        reemplazos_procesados = []
        total_reemplazo = Decimal("0")

        for item_r in productos_reemplazo_data:
            try:
                prod_r_id  = int(item_r.get("producto", 0))
                cant_r     = Decimal(str(item_r.get("cantidad", 0)))
            except (TypeError, ValueError, ArithmeticError):
                return Response(
                    {"error": "Datos de producto de reemplazo inválidos."},
                    status=status.HTTP_400_BAD_REQUEST)

            if cant_r <= 0:
                return Response(
                    {"error": "La cantidad del producto de reemplazo debe ser mayor a 0."},
                    status=status.HTTP_400_BAD_REQUEST)

            try:
                filtro_prod = {"pk": prod_r_id, "activo": True}
                if not es_superadmin(request):
                    filtro_prod["empresa"] = get_empresa(request)
                prod_r = Producto.objects.get(**filtro_prod)
            except Producto.DoesNotExist:
                return Response(
                    {"error": f"Producto de reemplazo ID {prod_r_id} no encontrado."},
                    status=status.HTTP_404_NOT_FOUND)

            inv_r = Inventario.objects.select_for_update().filter(
                producto=prod_r, tienda=venta.tienda).first()

            if not inv_r:
                return Response(
                    {"error": f"'{prod_r.nombre}' no tiene inventario en esta tienda."},
                    status=status.HTTP_400_BAD_REQUEST)

            if inv_r.stock_actual < cant_r:
                return Response(
                    {"error": f"Stock insuficiente para '{prod_r.nombre}'. "
                              f"Disponible: {inv_r.stock_actual}, solicitado: {cant_r}."},
                    status=status.HTTP_400_BAD_REQUEST)

            subtotal_r = prod_r.precio_venta * cant_r
            total_reemplazo += subtotal_r
            reemplazos_procesados.append({
                "producto": prod_r,
                "inventario": inv_r,
                "cantidad": cant_r,
                "precio_unitario": prod_r.precio_venta,
                "subtotal": subtotal_r,
            })

        diferencia             = total_reemplazo - total_devuelto
        metodo_pago_diferencia = request.data.get(
            "metodo_pago_diferencia", "") or ""
        monto_recibido         = request.data.get("monto_recibido", None)

        if monto_recibido in ("", None):
            monto_recibido = None
        else:
            try:
                monto_recibido = Decimal(str(monto_recibido))
            except (TypeError, ValueError, ArithmeticError):
                return Response(
                    {"error": "El monto recibido es inválido."},
                    status=status.HTTP_400_BAD_REQUEST)

        cambio_entregado = Decimal("0")
        abonado = a_bono = plata = Decimal("0")
        autorizado_por, motivo_plata = None, ""
        config = reglas.config_de(venta.tienda)

        if diferencia > 0:
            tipo_diferencia = "cobrar"
            if not metodo_pago_diferencia:
                return Response(
                    {"error": "Debes indicar el método de pago de la diferencia."},
                    status=status.HTTP_400_BAD_REQUEST)
            if monto_recibido is None:
                return Response(
                    {"error": "Debes indicar el monto recibido para la diferencia."},
                    status=status.HTTP_400_BAD_REQUEST)
            if monto_recibido < diferencia:
                return Response(
                    {"error": f"El monto recibido no cubre la diferencia de {diferencia}."},
                    status=status.HTTP_400_BAD_REQUEST)
            if metodo_pago_diferencia == "efectivo":
                cambio_entregado = monto_recibido - diferencia
        elif diferencia < 0:
            # Lo nuevo vale menos. En este orden:
            #   1) venta a crédito con saldo: abona a la deuda;
            #   2) lo que pagó con un bono vuelve como saldo a favor;
            #   3) el resto, como diga la tienda: bono y/o plata. Si no
            #      permite ninguno, el cambio tiene que ser por igual o más.
            debe = -diferencia
            if venta.a_credito and venta.saldo_pendiente > 0:
                abonado = min(debe, venta.saldo_pendiente)
            resto = debe - abonado
            forzado = min(resto, reglas.bono_pendiente_de_volver(venta))
            libre = resto - forzado
            destino = request.data.get("destino_diferencia") or (
                "plata" if metodo_pago_diferencia else "")
            plata_permitida = config.favor_en_plata and config.politica_plata != "no"
            try:
                if libre > 0:
                    if not config.favor_en_bono and not plata_permitida:
                        raise Rechazo(
                            f"En esta tienda el cambio tiene que ser por {total_devuelto:,.0f} o más: "
                            f"faltan {libre:,.0f}.".replace(",", "."))
                    if destino == "bono":
                        if not config.favor_en_bono:
                            raise Rechazo("En esta tienda no se deja saldo a favor.")
                    elif destino == "plata":
                        if not plata_permitida:
                            raise Rechazo(
                                "En esta tienda no se devuelve la diferencia en plata."
                                + (" Déjala como saldo a favor." if config.favor_en_bono
                                   else f" El cambio tiene que ser por {total_devuelto:,.0f} o más."
                                   .replace(",", ".")))
                        if metodo_pago_diferencia not in ("efectivo", "transferencia", "tarjeta"):
                            raise Rechazo("Elige cómo se devuelve la diferencia.")
                        autorizado_por, motivo_plata = reglas.autorizar_plata(
                            request, venta.tienda, config)
                    else:
                        raise Rechazo("Elige qué hacer con la diferencia: saldo a favor o plata.")
            except Rechazo as e:
                return Response({"error": e.mensaje}, status=e.status)
            a_bono = forzado + (libre if destino == "bono" else Decimal("0"))
            plata = libre if destino == "plata" else Decimal("0")
            if plata > 0:
                tipo_diferencia = "devolver"
            else:
                tipo_diferencia = "saldo_favor" if a_bono > 0 else "exacto"
                metodo_pago_diferencia = ""
        else:
            tipo_diferencia = "exacto"
            metodo_pago_diferencia = ""

        # Usar primer reemplazo para el campo legacy en Devolucion
        primer = reemplazos_procesados[0]

        serializer = DevolucionSerializer(
            data={
                "venta":             venta.id,
                "metodo_devolucion": request.data.get("metodo_devolucion", "efectivo"),
                "observaciones":     request.data.get("observaciones", ""),
                "detalles":          detalles_data,
            },
            context={"request": request},
        )
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        try:
            cuenta_destino = None
            if diferencia > 0 or plata > 0:
                if metodo_pago_diferencia == "efectivo":
                    _exigir_caja(venta.tienda)
                elif metodo_pago_diferencia in ("transferencia", "tarjeta"):
                    cuenta_destino = _cuenta_de_tienda(
                        request.data.get("cuenta_destino"), venta.tienda)
        except _Rechazo as e:
            return Response({"error": e.mensaje}, status=status.HTTP_400_BAD_REQUEST)

        motivo_cambio = request.data.get("motivo_cambio", "averia") or "averia"
        por_producto = any(isinstance(d, dict) and d.get("estado") for d in detalles_data)
        if por_producto:
            # Si alguno viene dañado, el motivo general queda como avería.
            motivo_cambio = ("averia" if any(d.get("estado") != "bueno" for d in detalles_data)
                             else "gusto")
        # diferencia: en "cobrar" lo que pagó; en "devolver" la plata que
        # salió; en "saldo_favor" lo que quedó en el bono.
        devolucion = serializer.save(
            empleado=request.user,
            tienda=venta.tienda,
            tipo="cambio",
            motivo_cambio=motivo_cambio,
            producto_reemplazo=primer["producto"],
            cantidad_reemplazo=primer["cantidad"],
            total_reemplazo=total_reemplazo,
            diferencia=(diferencia if diferencia > 0
                        else plata if plata > 0 else a_bono),
            tipo_diferencia=tipo_diferencia,
            metodo_pago_diferencia=metodo_pago_diferencia,
            monto_recibido=monto_recibido if diferencia > 0 else None,
            cambio_entregado=cambio_entregado,
            cuenta_destino=cuenta_destino,
            abonado_credito=abonado,
            a_bono=a_bono,
            autorizado_por=autorizado_por,
            motivo_plata=motivo_plata,
        )

        if not por_producto:
            devolucion.detalles.update(
                a_averias=motivo_cambio in ("averia", "producto_danado"))
        _restaurar_stock_cambio(devolucion, request.user, venta)

        if abonado > 0:
            PagoVenta.objects.create(venta=venta, metodo="nota_credito", monto=abonado)
        bono = None
        if a_bono > 0:
            bono = reglas.crear_bono_favor(venta, venta.tienda, a_bono, config)
            devolucion.bono_favor = bono
            devolucion.save(update_fields=["bono_favor"])

        # Descontar stock y registrar movimiento por cada reemplazo
        DetalleReemplazo.objects.bulk_create([
            DetalleReemplazo(
                devolucion=devolucion,
                producto=r["producto"],
                cantidad=r["cantidad"],
                precio_unitario=r["precio_unitario"],
                subtotal=r["subtotal"],
            )
            for r in reemplazos_procesados
        ])

        for r in reemplazos_procesados:
            # Se relee: si se lleva el mismo producto que trajo, ya se le sumó.
            inv_r = r["inventario"]
            inv_r.refresh_from_db(fields=["stock_actual"])
            inv_r.stock_actual -= r["cantidad"]
            inv_r.save(update_fields=["stock_actual"])
            MovimientoInventario.objects.create(
                producto=r["producto"], tienda=venta.tienda,
                empleado=request.user, tipo="salida",
                cantidad=r["cantidad"], referencia_tipo="cambio",
                referencia_id=devolucion.id,
                observacion=f"Cambio DEV-{devolucion.id} | {venta.numero_factura}",
            )

        devolucion_data = DevolucionSerializer(devolucion, context={"request": request}).data
        return Response({
            "detail":                 "Cambio procesado correctamente.",
            "devolucion_id":          devolucion.id,
            "venta":                  venta.numero_factura,
            "tipo":                   devolucion.tipo,
            "total_devuelto":         float(total_devuelto),
            "total_reemplazo":        float(total_reemplazo),
            "diferencia":             float(devolucion.diferencia or 0),
            "tipo_diferencia":        tipo_diferencia,
            "metodo_pago_diferencia": metodo_pago_diferencia or None,
            "monto_recibido":         float(monto_recibido) if (monto_recibido is not None and diferencia > 0) else None,
            "cambio_entregado":       float(cambio_entregado),
            "abonado_credito":        float(abonado),
            "a_bono":                 float(a_bono),
            **_datos_bono(bono),
            "productos_reemplazo": [
                {
                    "id":              r["producto"].id,
                    "nombre":          r["producto"].nombre,
                    "cantidad":        float(r["cantidad"]),
                    "precio_unitario": float(r["precio_unitario"]),
                    "subtotal":        float(r["subtotal"]),
                }
                for r in reemplazos_procesados
            ],
            "data": devolucion_data,
        }, status=status.HTTP_201_CREATED)


# ── Cancelar devolución ───────────────────────────────────
class CancelarDevolucionView(APIView):
    permission_classes = [EsAdminOSupervisor]

    @transaction.atomic
    def post(self, request, pk):
        try:
            qs = Devolucion.objects.select_related("venta").prefetch_related(
                "detalles__producto", "reemplazos__producto")
            devolucion = qs.get(pk=pk) if es_superadmin(request) \
                else qs.get(pk=pk,
                            tienda__empresa=get_empresa(request))
        except Devolucion.DoesNotExist:
            return Response(
                {"error": "Devolución no encontrada."},
                status=status.HTTP_404_NOT_FOUND)

        if (request.user.rol == "supervisor" and
                _es_otra_tienda(request.user, devolucion.tienda_id)):
            return Response(
                {"error": "No tienes permiso para cancelar devoluciones "
                          "de otra tienda."},
                status=status.HTTP_403_FORBIDDEN)

        if devolucion.estado == "cancelada":
            return Response(
                {"error": "La devolución ya está cancelada."},
                status=status.HTTP_400_BAD_REQUEST)

        hijas = list(devolucion.devoluciones_del_cambio.filter(estado="procesada")
                     .values_list("id", flat=True))
        if hijas:
            return Response(
                {"error": "Lo que se llevó en este cambio ya se devolvió o se cambió "
                          f"(DEV-{', DEV-'.join(str(h) for h in hijas)}). "
                          + ("Cancela primero esa." if len(hijas) == 1 else "Cancela primero esas.")},
                status=status.HTTP_400_BAD_REQUEST)

        # El bono de saldo a favor que creó se cancela con ella; si ya se
        # usó, no se puede cancelar (antes de tocar el stock).
        try:
            reglas.cancelar_bono_favor(devolucion, request.user)
        except Rechazo as e:
            return Response({"error": e.mensaje}, status=e.status)

        if devolucion.tipo == "cambio":
            _revertir_stock_cambio(devolucion, request.user)
        else:
            _revertir_stock(devolucion, request.user)
        devolucion.estado = "cancelada"
        devolucion.save(update_fields=["estado"])

        return Response({
            "detail":        "Devolución cancelada. El stock fue revertido.",
            "devolucion_id": devolucion.id,
        }, status=status.HTTP_200_OK)


# ── Quién puede autorizar que salga plata ─────────────────
class AutorizadoresView(APIView):
    """GET /api/devoluciones/autorizadores/?tienda_id=<id>
    Supervisores de esa tienda y admins de la empresa, para el selector de
    "Quién autoriza". También dice la regla de la tienda."""
    permission_classes = [EsAdminSupervisorOCajero]

    def get(self, request):
        from tiendas.models import Tienda
        try:
            filtro = {"pk": int(request.query_params.get("tienda_id") or request.user.tienda_id or 0)}
        except (TypeError, ValueError):
            return Response({"error": "Tienda inválida."}, status=400)
        if not es_superadmin(request):
            filtro["empresa"] = get_empresa(request)
        tienda = Tienda.objects.filter(**filtro).first()
        if tienda is None:
            return Response({"error": "Tienda no encontrada."}, status=404)
        if request.user.rol in ("supervisor", "cajero") and _es_otra_tienda(request.user, tienda.id):
            return Response({"error": "Solo puedes ver tu tienda."}, status=403)
        config = reglas.config_de(tienda)
        return Response({
            "politica_plata": config.politica_plata,
            "favor_en_bono":  config.favor_en_bono,
            "favor_en_plata": config.favor_en_plata,
            "dias_saldo_favor": config.dias_saldo_favor,
            "yo_autorizo":    reglas.puede_autorizar(request.user, tienda),
            "autorizadores": [
                {"id": e.id, "nombre": f"{e.nombre} {e.apellido}".strip(), "rol": e.rol}
                for e in reglas.autorizadores(tienda)
            ],
        })


# ── Listado de devoluciones ───────────────────────────────
class DevolucionListView(_DevolucionMixin, generics.ListAPIView):
    serializer_class   = DevolucionSerializer
    permission_classes = [EsAdminSupervisorOCajero]

    def get_queryset(self):
        qs = self.get_base_queryset()
        p  = self.request.query_params

        if self.request.user.rol in ("superadmin", "admin"):
            if tienda_id := p.get("tienda_id"):
                qs = qs.filter(tienda_id=tienda_id)

        if estado    := p.get("estado"):    qs = qs.filter(estado=estado)
        # Ficha del cliente: los cambios y devoluciones de sus compras.
        if cliente   := p.get("cliente_id"):
            qs = qs.filter(Q(venta__cliente_id=cliente) | Q(separado__cliente_id=cliente)
                           | Q(cambio_origen__venta__cliente_id=cliente)
                           | Q(cambio_origen__separado__cliente_id=cliente)
                           | Q(cambio_origen__cambio_origen__venta__cliente_id=cliente)
                           | Q(cambio_origen__cambio_origen__separado__cliente_id=cliente))
        if separado  := p.get("separado_id"): qs = qs.filter(separado_id=separado)
        if fecha     := p.get("fecha"):     qs = qs.filter(created_at__date=fecha)
        if fecha_ini := p.get("fechaIni"):  qs = qs.filter(created_at__date__gte=fecha_ini)
        if fecha_fin := p.get("fechaFin"):  qs = qs.filter(created_at__date__lte=fecha_fin)

        return qs.order_by("-created_at")


# ── Detalle de devolución ─────────────────────────────────
class DevolucionDetailView(_DevolucionMixin, generics.RetrieveAPIView):
    serializer_class   = DevolucionSerializer
    permission_classes = [EsAdminSupervisorOCajero]

    def get_queryset(self):
        return self.get_base_queryset()
