from collections import defaultdict
from datetime import timedelta
from decimal import Decimal

from django.db import transaction
from django.db.models import Count, F, Prefetch, Sum
from django.utils import timezone
from rest_framework import generics, status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from contabilidad.models import Gasto
from core.permissions import EsAdmin, EsAdminOSupervisor, es_superadmin, get_empresa, scope_qs
from bonos.models import UsoBono
from caja.models import SesionCaja
from devoluciones.models import Devolucion, DetalleDevolucion
from productos.models import Inventario, MovimientoInventario
from proveedores.models import Compra
from tiendas.models import Tienda
from usuarios.models import Empleado
from .models import Venta
from .serializers import VentaSerializer, CambioPOSSerializer


# ── Crear venta ───────────────────────────────────────────
class CrearVentaView(APIView):
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request):
        empresa   = get_empresa(request)
        tienda_id = request.data.get("tienda")

        if not es_superadmin(request) and request.user.rol == "cajero":
            if str(request.user.tienda_id) != str(tienda_id):
                return Response(
                    {"error": "No tienes permiso para vender en esta tienda."},
                    status=403)

        sesion = SesionCaja.objects.filter(
            tienda_id=tienda_id,
            tienda__empresa=empresa,
            estado="abierta",
        ).first()

        if not sesion:
            return Response(
                {"error": "No hay caja abierta en esta tienda. Abre la caja primero."},
                status=400)

        data = request.data.copy()
        data["sesion_caja"] = sesion.id

        serializer = VentaSerializer(
            data=data, context={"request": request})
        if not serializer.is_valid():
            return Response(serializer.errors, status=400)

        # Agregar cantidades por producto (por si el mismo producto viene
        # en varias líneas) antes de validar stock, evitando falsos positivos.
        qty_por_producto = defaultdict(Decimal)
        for item in request.data.get("detalles", []):
            qty_por_producto[int(item["producto"])] += Decimal(str(item["cantidad"]))

        for producto_id, cantidad_total in qty_por_producto.items():
            try:
                inv = Inventario.objects.select_for_update().select_related(
                    "producto"
                ).get(
                    producto_id=producto_id,
                    tienda_id=tienda_id,
                    tienda__empresa=empresa,
                )
            except Inventario.DoesNotExist:
                return Response(
                    {"error": f"Producto sin inventario en esta tienda (ID {producto_id})."},
                    status=400)

            if inv.stock_actual < cantidad_total:
                return Response({
                    "error": (
                        f"Stock insuficiente para '{inv.producto.nombre}'. "
                        f"Disponible: {inv.stock_actual}, solicitado: {cantidad_total}."
                    )
                }, status=400)

        # Validar bono ANTES de crear la venta (dentro del atomic)
        codigo_bono = request.data.get('codigo_bono')
        bono_obj = None
        if codigo_bono:
            from bonos.models import Bono, UsoBono
            try:
                bonos_qs = Bono.objects.select_for_update()
                if not es_superadmin(request):
                    bonos_qs = bonos_qs.filter(empresa=empresa)
                bono_obj = bonos_qs.get(codigo=str(codigo_bono).strip().upper())
            except Bono.DoesNotExist:
                return Response({'error': 'Código de bono no encontrado'}, status=400)
            if not bono_obj.esta_vigente:
                return Response(
                    {'error': f'El bono no está vigente (estado: {bono_obj.estado})'},
                    status=400)

        venta = serializer.save(empleado=request.user)
        empleado_obj = request.user

        # Redimir bono si aplica
        monto_bono_usado = None
        if bono_obj is not None:
            from bonos.models import UsoBono
            from decimal import Decimal as _D
            monto_bono   = min(bono_obj.saldo, _D(str(venta.total)))
            saldo_antes  = bono_obj.saldo
            bono_obj.saldo -= monto_bono
            if bono_obj.saldo == 0:
                bono_obj.estado = 'redimido'
            bono_obj.save(update_fields=['saldo', 'estado'])
            UsoBono.objects.create(
                bono=bono_obj, venta=venta, tienda_id=tienda_id,
                monto_usado=monto_bono, saldo_antes=saldo_antes,
                saldo_despues=bono_obj.saldo,
            )
            monto_bono_usado = float(monto_bono)

        for detalle in venta.detalles.all():
            inv = Inventario.objects.select_for_update().get(
                producto=detalle.producto,
                tienda_id=tienda_id,
            )
            inv.stock_actual -= detalle.cantidad
            inv.save()

            MovimientoInventario.objects.create(
                producto=detalle.producto, tienda_id=tienda_id,
                empleado=empleado_obj, tipo="salida",
                cantidad=detalle.cantidad, referencia_tipo="venta",
                referencia_id=venta.id,
                observacion=f"Venta {venta.numero_factura}",
            )

        tier_feedback = None
        if venta.cliente_id:
            from clientes.models import Cliente, TierConfig
            from django.db.models import F
            Cliente.objects.filter(pk=venta.cliente_id).update(
                total_acumulado=F('total_acumulado') + venta.total
            )
            cli = Cliente.objects.get(pk=venta.cliente_id)
            total_acum = float(cli.total_acumulado)
            tier = cli.tier_actual
            siguiente = TierConfig.objects.filter(
                empresa=cli.empresa,
                activo=True,
                umbral_min__gt=total_acum,
            ).order_by("umbral_min").first()
            tier_feedback = {
                "total_acumulado": total_acum,
                "tier_actual": {
                    "nombre":        tier.nombre,
                    "descuento_pct": float(tier.descuento_pct),
                    "color_hex":     tier.color_hex,
                } if tier else None,
                "siguiente_tier": {
                    "nombre":        siguiente.nombre,
                    "umbral_min":    float(siguiente.umbral_min),
                    "descuento_pct": float(siguiente.descuento_pct),
                    "color_hex":     siguiente.color_hex,
                } if siguiente else None,
            }

        return Response({
            "detail":         "Venta registrada correctamente.",
            "numero_factura": venta.numero_factura,
            "total":          float(venta.total),
            "vuelto":         float(venta.vuelto),
            "metodo_pago":    venta.metodo_pago,
            "cliente": (
                f"{venta.cliente.nombre} {venta.cliente.apellido}"
                if venta.cliente else "Consumidor Final"
            ),
            "productos_vendidos": [
                {
                    "producto": d.producto.nombre,
                    "cantidad": float(d.cantidad),
                    "subtotal": float(d.subtotal),
                }
                for d in venta.detalles.all()
            ],
            "tier_feedback": tier_feedback,
            "bono_usado": {
                "codigo":        bono_obj.codigo,
                "monto_usado":   monto_bono_usado,
                "saldo_despues": float(bono_obj.saldo),
            } if bono_obj else None,
        }, status=201)


# ── Listado de ventas ─────────────────────────────────────
class VentaListView(generics.ListAPIView):
    serializer_class   = VentaSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        from django.utils.timezone import localdate
        user = self.request.user
        # Todo lo que pide el serializer, de una vez (antes ~3 consultas por
        # venta: bono usado, producto/categoría de cada detalle y cuenta).
        qs   = Venta.objects.select_related(
            "cliente", "empleado", "tienda", "sesion_caja", "cuenta_destino", "bono_generado"
        ).prefetch_related(
            "detalles__producto__categoria", "pagos",
            Prefetch("usos_bono", queryset=UsoBono.objects.select_related("bono")),
        )

        qs = scope_qs(self.request, qs, campo_empresa="tienda__empresa")

        if user.rol == "cajero":
            qs    = qs.filter(tienda_id=user.tienda_id)
            # Historial de un cliente (ficha del cliente): todas sus compras
            # en esta tienda, no solo las de hoy.
            cliente = self.request.query_params.get("cliente_id")
            if cliente and not self.request.query_params.get("fecha"):
                return qs.filter(cliente_id=cliente).order_by("-created_at")[:500]
            fecha = self.request.query_params.get("fecha") or str(localdate())
            qs = qs.filter(created_at__date=fecha)
            return qs.order_by("-created_at")[:500]

        tienda_id    = self.request.query_params.get("tienda_id")
        sesion_id    = self.request.query_params.get("sesion_id")
        fecha        = self.request.query_params.get("fecha")
        cliente      = self.request.query_params.get("cliente_id")
        numero_orden = self.request.query_params.get("numero_orden")

        if tienda_id:    qs = qs.filter(tienda_id=tienda_id)
        if sesion_id:    qs = qs.filter(sesion_caja_id=sesion_id)
        if cliente:      qs = qs.filter(cliente_id=cliente)
        if numero_orden: qs = qs.filter(numero_factura__icontains=numero_orden)

        # If no specific filter provided, default to today to avoid full-table scan
        if fecha:
            qs = qs.filter(created_at__date=fecha)
        elif not any([tienda_id, sesion_id, cliente, numero_orden]):
            qs = qs.filter(created_at__date=localdate())

        return qs.order_by("-created_at")[:500]

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context["request"] = self.request
        return context


# ── Detalle de venta ──────────────────────────────────────
class VentaDetailView(generics.RetrieveAPIView):
    serializer_class   = VentaSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        if es_superadmin(self.request):
            return Venta.objects.prefetch_related("detalles__producto", "pagos")
        return Venta.objects.filter(
            tienda__empresa=get_empresa(self.request)
        ).prefetch_related("detalles__producto", "pagos")


# ── Anular venta ──────────────────────────────────────────
class AnularVentaView(APIView):
    permission_classes = [EsAdmin]

    @transaction.atomic
    def post(self, request, pk):
        try:
            qs    = Venta.objects.select_for_update()
            venta = qs.get(pk=pk) if es_superadmin(request) \
                else qs.get(pk=pk, tienda__empresa=get_empresa(request))
        except Venta.DoesNotExist:
            return Response({"error": "Venta no encontrada."}, status=404)

        if venta.estado == "anulada":
            return Response(
                {"error": "Esta venta ya está anulada."}, status=400)

        # 1) Solo mientras su turno esté abierto. Anular una venta de un turno
        #    cerrado cambiaba los reportes de ese día después del cierre.
        if venta.sesion_caja_id and venta.sesion_caja.estado != "abierta":
            return Response({"error": (
                "El turno de esta venta ya se cerró: no se puede anular. "
                "Si el cliente trae el producto, haz un cambio o una devolución.")}, status=400)

        # 5) Con devoluciones o cambios vivos, anular sumaba el stock dos veces.
        if Devolucion.objects.filter(venta=venta, estado="procesada").exists():
            return Response({"error": (
                "Esta venta tiene devoluciones o cambios. Cancélalos primero "
                "y luego anula la venta.")}, status=400)

        # 4) La venta de un bono: si ya se usó no se puede anular; si no,
        #    el bono se cancela con ella.
        from bonos.models import Bono, UsoBono
        bono_vendido = Bono.objects.select_for_update().filter(venta_origen=venta).first()
        if bono_vendido is not None:
            if bono_vendido.usos.exists() or bono_vendido.saldo < bono_vendido.valor_original:
                return Response({"error": (
                    f"El bono {bono_vendido.codigo} de esta venta ya se usó: "
                    "no se puede anular.")}, status=400)
            bono_vendido.saldo = Decimal("0")
            bono_vendido.estado = "cancelado"
            bono_vendido.save(update_fields=["saldo", "estado"])

        # 2) Venta pagada con bono: el bono recupera lo que se usó.
        for uso in UsoBono.objects.select_for_update().filter(venta=venta).select_related("bono"):
            b = uso.bono
            b.saldo += uso.monto_usado
            if b.estado == "redimido":
                b.estado = "activo"
            b.save(update_fields=["saldo", "estado"])
            uso.delete()

        empleado_obj = request.user
        for detalle in venta.detalles.select_related("producto"):
            Inventario.objects.get_or_create(
                producto=detalle.producto, tienda=venta.tienda,
                defaults={"stock_actual": 0, "stock_minimo": 0, "stock_maximo": 0}
            )
            inv = Inventario.objects.select_for_update().get(
                producto=detalle.producto, tienda=venta.tienda)
            inv.stock_actual += detalle.cantidad
            inv.save(update_fields=["stock_actual"])

            MovimientoInventario.objects.create(
                producto=detalle.producto, tienda=venta.tienda,
                empleado=empleado_obj, tipo="entrada",
                cantidad=detalle.cantidad, referencia_tipo="anulacion",
                referencia_id=venta.id,
                observacion=f"Anulación venta {venta.numero_factura}",
            )

        venta.estado = "anulada"
        venta.save()

        return Response({
            "detail":        f"Venta {venta.numero_factura} anulada. Stock restaurado."
                             + (f" El bono {bono_vendido.codigo} quedó cancelado." if bono_vendido else ""),
            "total_anulado": float(venta.total),
        })


# ── Disponibilidad para devolución ────────────────────────
class VentaDisponibleDevolucionView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, pk):
        try:
            qs    = Venta.objects.prefetch_related("detalles__producto")
            venta = qs.get(pk=pk) if es_superadmin(request) \
                else qs.get(pk=pk, tienda__empresa=get_empresa(request))
        except Venta.DoesNotExist:
            return Response(
                {"error": "Venta no encontrada."},
                status=status.HTTP_404_NOT_FOUND)

        if venta.estado == "anulada":
            return Response(
                {"error": "La venta está anulada."},
                status=status.HTTP_400_BAD_REQUEST)

        if (request.user.rol in ("supervisor", "cajero")
                and hasattr(request.user, "tienda_id")
                and venta.tienda_id != request.user.tienda_id):
            return Response(
                {"error": "Sin permiso para ver esta venta."},
                status=status.HTTP_403_FORBIDDEN)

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

        # El precio es lo que el cliente pagó de verdad (con descuentos): es
        # el mismo que usa el servidor al devolver.
        from devoluciones.reglas import precios_pagados, bono_pendiente_de_volver
        precios = precios_pagados(venta)
        vendidos, nombres = {}, {}
        for d in venta.detalles.all():
            vendidos[d.producto_id] = vendidos.get(d.producto_id, Decimal("0")) + d.cantidad
            nombres[d.producto_id] = d.producto.nombre
        productos = []
        for pid, cant in vendidos.items():
            devuelto   = ya_devuelto.get(pid, Decimal("0"))
            disponible = cant - devuelto
            if disponible > 0:
                productos.append({
                    "producto_id":      pid,
                    "producto_nombre":  nombres[pid],
                    "precio_unitario":  float(precios.get(pid, 0)),
                    "cantidad_vendida": float(cant),
                    "ya_devuelta":      float(devuelto),
                    "disponible":       float(disponible),
                })

        return Response({
            "venta_id":        venta.id,
            "numero_factura":  venta.numero_factura,
            "fecha":           timezone.localdate(venta.created_at).isoformat(),
            "total":           float(venta.total),
            "productos":       productos,
            "todos_devueltos": len(productos) == 0,
            # Para avisar en la app que lo devuelto abona primero a la deuda.
            "a_credito":       bool(venta.a_credito),
            "saldo_pendiente": float(max(venta.saldo_pendiente, 0)) if venta.a_credito else 0.0,
            "cliente_nombre":  str(venta.cliente) if venta.cliente_id else "Consumidor Final",
            "cliente_id":      venta.cliente_id,
            # Lo pagado con bono vuelve como saldo a favor, nunca en plata.
            "pagado_con_bono": float(bono_pendiente_de_volver(venta)),
        })


# ── Cambio POS ────────────────────────────────────────────
class CambioPOSView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        # Apagado: la app ya no lo usa y se saltaba las reglas de cambios
        # (el sobrante cuando lo nuevo vale menos se perdía). Los cambios se
        # hacen en /api/devoluciones/cambio/.
        return Response(
            {"error": "Los cambios se hacen en Devoluciones. Actualiza la app."},
            status=status.HTTP_410_GONE)
        serializer = CambioPOSSerializer(
            data=request.data,
            context={"request": request},
        )
        if not serializer.is_valid():
            return Response(
                serializer.errors,
                status=status.HTTP_400_BAD_REQUEST)

        venta = serializer.save()

        return Response(
            VentaSerializer(venta, context={"request": request}).data,
            status=status.HTTP_201_CREATED,
        )


# ── Abonar a crédito ──────────────────────────────────────
class AbonarCreditoView(APIView):
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request, pk):
        from .models import PagoVenta
        try:
            if es_superadmin(request):
                venta = Venta.objects.select_for_update().get(pk=pk, a_credito=True)
            else:
                empresa = get_empresa(request)
                venta = Venta.objects.select_for_update().get(
                    pk=pk, empresa=empresa, a_credito=True)
        except Venta.DoesNotExist:
            return Response({'error': 'Venta a crédito no encontrada.'}, status=404)

        if (not es_superadmin(request) and
                request.user.rol == 'cajero' and
                venta.tienda_id != request.user.tienda_id):
            return Response(
                {'error': 'No tienes permiso para abonar en esta tienda.'},
                status=403)

        if venta.estado == 'anulada':
            return Response({'error': 'La venta está anulada.'}, status=400)

        try:
            monto = Decimal(str(request.data.get('monto', 0)))
        except Exception:
            return Response({'error': 'Monto inválido.'}, status=400)

        metodo = request.data.get('metodo', 'efectivo')
        if metodo not in ('efectivo', 'tarjeta', 'transferencia'):
            return Response({'error': 'Método de pago no válido.'}, status=400)

        saldo = venta.saldo_pendiente
        if monto <= 0:
            return Response({'error': 'El monto debe ser mayor a cero.'}, status=400)
        if monto > saldo:
            return Response(
                {'error': f'El monto supera el saldo pendiente (${saldo:.0f}).'},
                status=400)

        # A qué cuenta entró (transferencia o tarjeta). Sin cuenta (apps
        # viejas) queda como siempre: no se sabe a cuál entró.
        cuenta_id = None
        if metodo != 'efectivo' and request.data.get('cuenta_destino'):
            from clientes.views import _cuenta_valida
            cuenta_id = _cuenta_valida(request.data.get('cuenta_destino'), venta.tienda)

        PagoVenta.objects.create(venta=venta, metodo=metodo, monto=monto,
                                 cuenta_bancaria_id=cuenta_id,
                                 empleado=request.user)

        # Registrar en caja para cuadre: busca la sesión abierta de la tienda
        try:
            from caja.models import SesionCaja, MovimientoCaja
            tienda_id = venta.sesion_caja.tienda_id if venta.sesion_caja_id else None
            if tienda_id:
                sesion_activa = SesionCaja.objects.filter(
                    tienda_id=tienda_id, estado="abierta"
                ).first()
                if sesion_activa:
                    with transaction.atomic():  # savepoint — fallo aquí no revierte el PagoVenta
                        MovimientoCaja.objects.create(
                            sesion=sesion_activa,
                            tipo="abono_credito",
                            metodo_pago=metodo,
                            monto=monto,
                            descripcion=f"Abono crédito {venta.numero_factura}",
                            referencia_id=venta.id,
                            empleado=request.user,
                            cuenta_bancaria_id=cuenta_id,
                        )
        except Exception:
            pass  # No bloquear el abono si falla el registro de caja

        # Recargar saldo desde DB para que saldo_pendiente sea exacto
        venta.refresh_from_db()
        venta_fresh = Venta.objects.prefetch_related('pagos').get(pk=venta.pk)
        nuevo_saldo = venta_fresh.saldo_pendiente
        return Response({
            'saldo_anterior':  float(saldo),
            'abono':           float(monto),
            'saldo_pendiente': float(nuevo_saldo),
            'pagado':          nuevo_saldo <= 0,
        })


# ── Cartera (cuentas por cobrar de créditos) ─────────────
class CarteraView(APIView):
    permission_classes = [EsAdminOSupervisor]

    def get(self, request):
        from collections import defaultdict
        tienda_id = request.query_params.get("tienda_id")

        if es_superadmin(request):
            qs = Venta.objects.filter(a_credito=True, estado="completada")
        else:
            empresa = get_empresa(request)
            qs = Venta.objects.filter(empresa=empresa, a_credito=True, estado="completada")

        if tienda_id:
            qs = qs.filter(tienda_id=tienda_id)

        qs = (
            qs
            .prefetch_related("pagos")
            .select_related("cliente", "tienda")
            .order_by("cliente_id", "-created_at")[:2000]
        )

        cartera: dict = defaultdict(lambda: {
            "cliente_id":      None,
            "cliente_nombre":  "",
            "limite_credito":  Decimal("0"),
            "telefono":        "",
            "deuda_total":     Decimal("0"),
            "ventas":          [],
        })

        for v in qs:
            if not v.cliente_id:
                continue
            saldo = v.saldo_pendiente
            if saldo <= Decimal("0"):
                continue
            cid = v.cliente_id
            row = cartera[cid]
            if row["cliente_id"] is None:
                row["cliente_id"]     = v.cliente_id
                row["cliente_nombre"] = f"{v.cliente.nombre} {v.cliente.apellido}"
                row["limite_credito"] = v.cliente.limite_credito
                row["telefono"]       = v.cliente.telefono or ""
            row["deuda_total"] += saldo
            row["ventas"].append({
                "id":              v.id,
                "numero_factura":  v.numero_factura,
                "total":           float(v.total),
                "saldo_pendiente": float(saldo),
                "fecha":           timezone.localtime(v.created_at).isoformat(),
                "tienda":          v.tienda.nombre if v.tienda else "",
                "tienda_id":       v.tienda_id,
            })

        result = []
        total_cartera = Decimal("0")
        for data in cartera.values():
            deuda = data["deuda_total"]
            total_cartera += deuda
            result.append({
                "cliente_id":        data["cliente_id"],
                "cliente_nombre":    data["cliente_nombre"],
                "limite_credito":    float(data["limite_credito"]),
                "deuda_total":       float(deuda),
                "credito_disponible": float(data["limite_credito"] - deuda),
                "num_facturas":      len(data["ventas"]),
                "telefono":          data["telefono"],
                # La factura pendiente más vieja: desde cuándo debe.
                "desde":             min((x["fecha"] for x in data["ventas"]), default=None),
                "ventas":            data["ventas"],
            })

        result.sort(key=lambda x: x["deuda_total"], reverse=True)
        return Response({
            "total_cartera": float(total_cartera),
            "num_clientes":  len(result),
            "cartera":       result,
        })


# ── Dashboard general Admin ───────────────────────────────
class DashboardAdminView(APIView):
    permission_classes = [EsAdminOSupervisor]

    def get(self, request):
        hoy          = timezone.localdate()
        ayer         = hoy - timedelta(days=1)
        ahora_local  = timezone.localtime(timezone.now())
        inicio_mes   = ahora_local.replace(
            day=1, hour=0, minute=0, second=0, microsecond=0)
        dia_semana    = ahora_local.weekday()
        inicio_semana = (ahora_local - timedelta(days=dia_semana)).replace(
            hour=0, minute=0, second=0, microsecond=0)

        periodo        = request.query_params.get("periodo", "mensual")
        inicio_periodo = inicio_semana if periodo == "semanal" else inicio_mes
        tienda_id      = request.query_params.get("tienda_id")

        # ── QuerySets base ─────────────────────────────────
        venta_qs = scope_qs(
            request,
            Venta.objects.filter(estado="completada"),
            campo_empresa="tienda__empresa",
        )
        if tienda_id:
            venta_qs = venta_qs.filter(tienda_id=tienda_id)

        # ── KPI 1: Ventas hoy + variación vs ayer ─────────
        ventas_hoy  = venta_qs.filter(
            created_at__date=hoy).aggregate(t=Sum("total"))["t"] or 0
        ventas_ayer = venta_qs.filter(
            created_at__date=ayer).aggregate(t=Sum("total"))["t"] or 0
        variacion = 0.0
        if ventas_ayer:
            variacion = round(
                ((float(ventas_hoy) - float(ventas_ayer)) / float(ventas_ayer)) * 100, 1)

        # ── KPI 2: Alertas de inventario ──────────────────
        inv_qs = scope_qs(request, Inventario.objects.filter(producto__activo=True))
        if tienda_id:
            inv_qs = inv_qs.filter(tienda_id=tienda_id)
        stock_bajo    = inv_qs.filter(
            stock_actual__lte=F("stock_minimo"), stock_actual__gt=0).count()
        stock_critico = inv_qs.filter(stock_actual__lte=0).count()

        # ── KPI 3: Balance mensual (ventas − gastos) ───────
        ventas_mes = venta_qs.filter(
            created_at__gte=inicio_mes).aggregate(t=Sum("total"))["t"] or 0
        gasto_qs   = scope_qs(request, Gasto.objects.filter(created_at__gte=inicio_mes))
        if tienda_id:
            gasto_qs = gasto_qs.filter(tienda_id=tienda_id)
        gastos_mes      = gasto_qs.aggregate(t=Sum("monto"))["t"] or 0
        balance_mensual = round(float(ventas_mes) - float(gastos_mes), 2)

        # ── KPI 4: Compras pendientes ──────────────────────
        compra_qs = scope_qs(request, Compra.objects.filter(estado__in=["pendiente", "parcial"]))
        if tienda_id:
            compra_qs = compra_qs.filter(tienda_id=tienda_id)
        compras_pendientes = compra_qs.count()

        # ── Gráfico: ventas por tienda ─────────────────────
        ventas_por_tienda = [
            {
                "tienda_id": r["tienda_id"],
                "nombre":    r["tienda__nombre"],
                "total":     float(r["total"] or 0),
            }
            for r in (
                venta_qs.filter(created_at__gte=inicio_periodo)
                .values("tienda_id", "tienda__nombre")
                .annotate(total=Sum("total"))
                .order_by("-total")[:10]
            )
        ]

        # ── Transacciones recientes (ventas + devoluciones) ─
        v_raw = list(
            venta_qs.order_by("-created_at")[:10]
            .values("numero_factura", "tienda__nombre", "total", "created_at")
        )
        dev_qs = scope_qs(request, Devolucion.objects.filter(estado="procesada"))
        if tienda_id:
            dev_qs = dev_qs.filter(tienda_id=tienda_id)
        d_raw = list(
            dev_qs.order_by("-created_at")[:10]
            .values("id", "tienda__nombre", "total_devuelto", "created_at", "tipo")
        )

        transacciones = [
            {
                "tipo":       "venta",
                "numero":     r["numero_factura"],
                "tienda":     r["tienda__nombre"],
                "monto":      float(r["total"]),
                "created_at": timezone.localtime(r["created_at"]).isoformat(),
            }
            for r in v_raw
        ] + [
            {
                "tipo":       r["tipo"],
                "numero":     f"DEV-{r['id']}",
                "tienda":     r["tienda__nombre"],
                "monto":      -float(r["total_devuelto"]),
                "created_at": timezone.localtime(r["created_at"]).isoformat(),
            }
            for r in d_raw
        ]
        transacciones.sort(key=lambda x: x["created_at"], reverse=True)
        transacciones = transacciones[:15]

        # ── Desempeño por tienda ───────────────────────────
        tienda_qs = scope_qs(
            request,
            Tienda.objects.filter(activo=True, es_bodega=False),
            campo_empresa="empresa",
        )
        if tienda_id:
            tienda_qs = tienda_qs.filter(id=tienda_id)

        tienda_ids = list(tienda_qs.values_list("id", flat=True))

        ventas_hoy_map = dict(
            Venta.objects.filter(
                tienda_id__in=tienda_ids, estado="completada", created_at__date=hoy,
            ).values("tienda_id").annotate(s=Sum("total")).values_list("tienda_id", "s")
        )
        cajas_abiertas_map = dict(
            SesionCaja.objects.filter(tienda_id__in=tienda_ids, estado="abierta")
            .values("tienda_id").annotate(c=Count("id")).values_list("tienda_id", "c")
        )
        cajas_hoy_map = dict(
            SesionCaja.objects.filter(
                tienda_id__in=tienda_ids, fecha_apertura__date=hoy,
            ).values("tienda_id").annotate(c=Count("id")).values_list("tienda_id", "c")
        )
        encargados_map: dict = {}
        for e in (
            Empleado.objects
            .filter(tienda_id__in=tienda_ids, rol__in=["admin", "supervisor"], activo=True)
            .values("tienda_id", "nombre", "apellido")
            .order_by("tienda_id")
        ):
            if e["tienda_id"] not in encargados_map:
                encargados_map[e["tienda_id"]] = f"{e['nombre']} {e['apellido']}"

        desempeno = []
        for t in tienda_qs:
            v_hoy          = float(ventas_hoy_map.get(t.id) or 0)
            cajas_abiertas = cajas_abiertas_map.get(t.id, 0)
            cajas_hoy_cnt  = cajas_hoy_map.get(t.id, 0)
            cajas_total    = max(cajas_hoy_cnt, cajas_abiertas, 1)
            eficiencia     = round((cajas_abiertas / cajas_total) * 100)
            nombre_enc     = encargados_map.get(t.id, "—")

            estado = (
                "optimo"   if eficiencia >= 90
                else "estable"  if eficiencia >= 60
                else "moderado"
            )

            desempeno.append({
                "tienda_id":      t.id,
                "nombre":         t.nombre,
                "encargado":      nombre_enc,
                "ventas_hoy":     v_hoy,
                "cajas_activas":  cajas_abiertas,
                "cajas_total":    cajas_total,
                "eficiencia_pct": eficiencia,
                "estado":         estado,
            })

        desempeno.sort(key=lambda x: x["ventas_hoy"], reverse=True)

        # ── Desglose por método de pago (período) ─────────
        metodos_raw = (
            venta_qs.filter(created_at__gte=inicio_periodo)
            .values("metodo_pago")
            .annotate(total=Sum("total"), count=Count("id"))
            .order_by("-total")
        )
        metodos_pago = [
            {
                "metodo": r["metodo_pago"],
                "total":  float(r["total"] or 0),
                "count":  r["count"],
            }
            for r in metodos_raw
        ]

        return Response({
            "kpis": {
                "ventas_hoy":               float(ventas_hoy),
                "ventas_hoy_variacion_pct": variacion,
                "inventario_bajo_sku":      stock_bajo,
                "alertas_criticas":         stock_critico,
                "balance_mensual":          balance_mensual,
                # Para el inicio del computador: hoy contra ayer y vendido contra gastos del mes.
                "ventas_ayer":              float(ventas_ayer),
                "ventas_mes":               float(ventas_mes),
                "gastos_mes":               float(gastos_mes),
                "compras_pendientes":       compras_pendientes,
            },
            "periodo":                periodo,
            "ventas_por_tienda":       ventas_por_tienda,
            "transacciones_recientes": transacciones,
            "desempeno_tiendas":       desempeno,
            "metodos_pago":            metodos_pago,
        })


# ── Lo vendido en cada día del mes (calendario de Reportes) ──
class VentasPorDiaView(APIView):
    """GET /api/ventas/por-dia/?mes=AAAA-MM&tienda_id=

    Por cada día con movimiento: lo vendido (sin anuladas ni compras de
    bono), cuántas ventas y si el cierre de caja no cuadró ese día.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from datetime import date
        from django.db.models.functions import TruncDate
        hoy = timezone.localdate()
        try:
            a, m = (request.query_params.get("mes") or hoy.strftime("%Y-%m")).split("-")
            ini = date(int(a), int(m), 1)
        except (ValueError, TypeError):
            return Response({"error": "mes inválido. Usa AAAA-MM."}, status=400)
        fin = date(ini.year + (ini.month == 12), ini.month % 12 + 1, 1)

        user = request.user
        tienda_id = request.query_params.get("tienda_id")
        if user.rol == "cajero":
            tienda_id = user.tienda_id

        ventas = scope_qs(request, Venta.objects.all(), campo_empresa="tienda__empresa")
        ventas = (ventas.filter(created_at__date__gte=ini, created_at__date__lt=fin)
                  .exclude(estado="anulada").filter(bono_generado__isnull=True))
        sesiones = scope_qs(request, SesionCaja.objects.all(), campo_empresa="tienda__empresa")
        sesiones = sesiones.filter(estado="cerrada", fecha_apertura__date__gte=ini,
                                   fecha_apertura__date__lt=fin)
        if tienda_id:
            ventas = ventas.filter(tienda_id=tienda_id)
            sesiones = sesiones.filter(tienda_id=tienda_id)

        dias = {}
        for r in (ventas.annotate(d=TruncDate("created_at")).values("d")
                  .annotate(t=Sum("total"), n=Count("id"))):
            dias[r["d"]] = {"fecha": r["d"].isoformat(), "total": float(r["t"] or 0),
                            "cantidad": r["n"], "descuadre": 0.0}
        for r in (sesiones.annotate(d=TruncDate("fecha_apertura")).values("d")
                  .annotate(dif=Sum("diferencia"))):
            e = dias.setdefault(r["d"], {"fecha": r["d"].isoformat(), "total": 0.0,
                                         "cantidad": 0, "descuadre": 0.0})
            e["descuadre"] = float(r["dif"] or 0)
        return Response({"mes": ini.strftime("%Y-%m"),
                         "dias": [dias[k] for k in sorted(dias)]})
