from decimal import Decimal
from rest_framework import serializers
from django.db import transaction
from .models import Venta, DetalleVenta, PagoVenta
from productos.models import Producto, Inventario, MovimientoInventario
from caja.models import SesionCaja
from clientes.models import Cliente
from core.permissions import es_superadmin, get_empresa, ajenos_a_empresa
from devoluciones.models import Devolucion, DetalleDevolucion


def _primera_mayuscula(t):
    """"el producto ARETES PLATA" → "El producto ARETES PLATA" (capitalize()
    pasaría el nombre a minúsculas)."""
    return t[:1].upper() + t[1:]


class PagoVentaSerializer(serializers.ModelSerializer):
    class Meta:
        model  = PagoVenta
        fields = ["metodo", "monto"]

    def validate_monto(self, value):
        if value <= 0:
            raise serializers.ValidationError("El monto del pago debe ser mayor a 0.")
        return value


class DetalleVentaSerializer(serializers.ModelSerializer):
    producto_nombre  = serializers.CharField(source="producto.nombre", read_only=True)
    categoria_nombre = serializers.CharField(
        source="producto.categoria.nombre", read_only=True, default="")

    class Meta:
        model  = DetalleVenta
        fields = [
            "id", "producto", "producto_nombre", "categoria_nombre",
            "cantidad", "precio_unitario",
            "descuento", "subtotal", "mayoreo_manual"
        ]
        read_only_fields = ["id", "subtotal"]

    def validate_producto(self, producto):
        request = self.context.get("request")
        if request and not es_superadmin(request):
            if producto.empresa != get_empresa(request):
                raise serializers.ValidationError("El producto no pertenece a tu empresa.")
        return producto

    def validate(self, attrs):
        precio    = attrs["precio_unitario"]
        cantidad  = attrs["cantidad"]
        descuento = attrs.get("descuento", Decimal("0"))
        if descuento < Decimal("0"):
            raise serializers.ValidationError(
                {"descuento": "El descuento no puede ser negativo."})
        if descuento > precio:
            raise serializers.ValidationError(
                {"descuento": "El descuento no puede superar el precio unitario."})
        attrs["subtotal"] = (precio - descuento) * cantidad
        return attrs


class VentaSerializer(serializers.ModelSerializer):
    detalles              = DetalleVentaSerializer(many=True)
    pagos                 = PagoVentaSerializer(many=True, required=False, default=list)
    cliente_nombre        = serializers.SerializerMethodField()
    # Para enviarle el recibo por WhatsApp desde Reportes.
    cliente_telefono      = serializers.SerializerMethodField()
    empleado_nombre       = serializers.SerializerMethodField()
    tienda_nombre         = serializers.CharField(source="tienda.nombre", read_only=True)
    cuenta_destino_nombre = serializers.SerializerMethodField()
    cuenta_destino_tipo   = serializers.SerializerMethodField()
    bono_info             = serializers.SerializerMethodField()
    # Si la venta fue la compra de un bono: su código (no es venta de productos).
    bono_vendido          = serializers.SerializerMethodField()
    # "abierta" / "cerrada": con la caja cerrada ya no se puede anular.
    sesion_estado         = serializers.SerializerMethodField()

    class Meta:
        model  = Venta
        fields = [
            "id", "numero_factura",
            "tienda", "tienda_nombre",
            "sesion_caja", "sesion_estado", "cliente", "cliente_nombre", "cliente_telefono",
            "empleado", "empleado_nombre",
            "subtotal", "descuento_total", "impuesto_total",
            "total", "metodo_pago",
            "cuenta_destino", "cuenta_destino_nombre", "cuenta_destino_tipo",
            "a_credito",
            "monto_recibido", "vuelto",
            "estado", "observaciones",
            "created_at", "detalles", "pagos", "bono_info", "bono_vendido",
        ]
        read_only_fields = [
            "id", "numero_factura", "empleado",
            "subtotal", "impuesto_total",
            "total", "vuelto", "estado", "created_at"
        ]

    def get_cliente_nombre(self, obj):
        if obj.cliente:
            return f"{obj.cliente.nombre} {obj.cliente.apellido}"
        return "Consumidor Final"

    def get_cliente_telefono(self, obj):
        return (obj.cliente.telefono or "") if obj.cliente else ""

    def get_empleado_nombre(self, obj):
        if obj.empleado:
            return f"{obj.empleado.nombre} {obj.empleado.apellido}"
        return None

    def get_cuenta_destino_nombre(self, obj):
        return obj.cuenta_destino.nombre if obj.cuenta_destino else None

    def get_cuenta_destino_tipo(self, obj):
        return obj.cuenta_destino.get_tipo_display() if obj.cuenta_destino else None

    def get_bono_vendido(self, obj):
        from django.core.exceptions import ObjectDoesNotExist
        try:
            b = obj.bono_generado
        except ObjectDoesNotExist:
            return None
        return {"codigo": b.codigo} if b else None

    def get_sesion_estado(self, obj):
        return obj.sesion_caja.estado if obj.sesion_caja_id else None

    def get_bono_info(self, obj):
        # .all() aprovecha el prefetch de la lista (antes: 2 consultas por venta).
        uso = min(obj.usos_bono.all(), key=lambda u: u.pk, default=None)
        if not uso:
            return None
        return {
            'codigo':        uso.bono.codigo,
            'monto_usado':   float(uso.monto_usado),
            'saldo_despues': float(uso.saldo_despues),
        }

    def validate_tienda(self, tienda):
        request = self.context.get("request")
        if request and not es_superadmin(request):
            if tienda.empresa != get_empresa(request):
                raise serializers.ValidationError("La tienda no pertenece a tu empresa.")
        return tienda

    def validate_cliente(self, cliente):
        if cliente is None:
            return cliente
        request = self.context.get("request")
        if request and not es_superadmin(request):
            if cliente.empresa != get_empresa(request):
                raise serializers.ValidationError("El cliente no pertenece a tu empresa.")
        return cliente

    def validate_sesion_caja(self, sesion):
        if sesion is None:
            return sesion
        request = self.context.get("request")
        if request and not es_superadmin(request):
            if sesion.tienda.empresa != get_empresa(request):
                raise serializers.ValidationError("La sesión de caja no pertenece a tu empresa.")
        return sesion

    def validate(self, attrs):
        sesion = attrs.get("sesion_caja")
        if sesion and sesion.estado != "abierta":
            raise serializers.ValidationError("La sesión de caja no está abierta.")

        # Solo productos de la empresa de la tienda (también el superadmin).
        tienda = attrs.get("tienda") or (sesion.tienda if sesion else None)
        if tienda is not None:
            ajenos = ajenos_a_empresa(
                tienda.empresa_id,
                producto=[d.get("producto") for d in attrs.get("detalles", [])],
                cliente=[attrs.get("cliente")])
            if ajenos:
                raise serializers.ValidationError(
                    f"{_primera_mayuscula(', '.join(ajenos))} no es de la empresa de "
                    "esta tienda.")

        if attrs.get("a_credito"):
            cliente = attrs.get("cliente")
            if not cliente:
                raise serializers.ValidationError(
                    "Debes seleccionar un cliente para una venta a crédito.")
            if cliente.limite_credito <= 0:
                raise serializers.ValidationError(
                    f"{cliente.nombre} no tiene crédito habilitado.")
        return attrs

    def create(self, validated_data):
        detalles_data    = validated_data.pop("detalles")
        pagos_data       = validated_data.pop("pagos", [])
        a_credito        = validated_data.get("a_credito", False)
        metodo_pago      = validated_data.get("metodo_pago", "efectivo")
        monto_recibido   = validated_data.get("monto_recibido", Decimal("0"))
        descuento_global = validated_data.pop("descuento_total", Decimal("0"))

        subtotal       = Decimal("0")
        descuento_item = Decimal("0")
        impuesto_total = Decimal("0")

        for d in detalles_data:
            subtotal       += d["precio_unitario"] * d["cantidad"]
            descuento_item += d.get("descuento", Decimal("0")) * d["cantidad"]
            producto = d["producto"]
            if producto.aplica_impuesto:
                base = (d["precio_unitario"] - d.get("descuento", Decimal("0"))) * d["cantidad"]
                impuesto_total += base * (producto.porcentaje_impuesto / Decimal("100"))

        descuento_total = descuento_item + descuento_global
        total  = subtotal - descuento_total + impuesto_total

        if a_credito:
            # Calcular deuda actual con dos queries directas y sin riesgo de
            # multiplicación por JOIN (annotate + aggregate sobre el mismo join
            # puede inflar Sum("total") si hay múltiples pagos por venta).
            cliente = validated_data["cliente"]
            from clientes.models import Cliente as ClienteModel
            from django.db.models import Sum
            # Lock en el cliente para serializar validaciones de crédito concurrentes
            cliente = ClienteModel.objects.select_for_update().get(pk=cliente.pk)
            validated_data["cliente"] = cliente
            base = dict(cliente=cliente, a_credito=True, estado="completada")
            total_vendido = Venta.objects.filter(**base).aggregate(
                t=Sum("total"))["t"] or Decimal("0")
            total_abonado = PagoVenta.objects.filter(
                venta__cliente=cliente, venta__a_credito=True,
                venta__estado="completada",
            ).aggregate(t=Sum("monto"))["t"] or Decimal("0")
            deuda_actual  = max(total_vendido - total_abonado, Decimal("0"))

            if deuda_actual + total > cliente.limite_credito:
                disponible = cliente.limite_credito - deuda_actual
                raise serializers.ValidationError(
                    f"Supera el límite de crédito. Disponible: ${disponible:.0f}")

            validated_data["metodo_pago"]    = "credito"
            validated_data["monto_recibido"] = Decimal("0")
            vuelto = Decimal("0")
        else:
            if metodo_pago == "efectivo" and monto_recibido < total:
                raise serializers.ValidationError(
                    {"monto_recibido": "El monto recibido no cubre el total de la venta."})
            vuelto = monto_recibido - total if metodo_pago == "efectivo" else Decimal("0")

        empresa = get_empresa(self.context["request"])
        numero  = Venta.generar_numero_factura(empresa)

        venta = Venta.objects.create(
            empresa         = empresa,
            numero_factura  = numero,
            subtotal        = subtotal,
            descuento_total = descuento_total,
            impuesto_total  = impuesto_total,
            total           = total,
            vuelto          = vuelto if vuelto >= 0 else Decimal("0"),
            estado          = "completada",
            **validated_data
        )

        for d in detalles_data:
            DetalleVenta.objects.create(
                venta=venta,
                costo_unitario=d["producto"].precio_compra,
                **d,
            )

        for p in pagos_data:
            PagoVenta.objects.create(venta=venta, metodo=p["metodo"], monto=p["monto"])

        return venta


# ─────────────────────────────────────────────────────────────────────────────
# CAMBIO POS
# ─────────────────────────────────────────────────────────────────────────────

class DetalleDevueltoSerializer(serializers.Serializer):
    producto = serializers.PrimaryKeyRelatedField(queryset=Producto.objects.all())
    cantidad = serializers.DecimalField(max_digits=10, decimal_places=2, min_value=Decimal("0.01"))

    def validate_producto(self, producto):
        request = self.context.get("request")
        if request and not es_superadmin(request):
            if producto.empresa != get_empresa(request):
                raise serializers.ValidationError("El producto no pertenece a tu empresa.")
        return producto


class CambioPOSSerializer(serializers.Serializer):
    sesion_caja        = serializers.PrimaryKeyRelatedField(queryset=SesionCaja.objects.all())
    cliente            = serializers.PrimaryKeyRelatedField(
                             queryset=Cliente.objects.all(),
                             required=False, allow_null=True, default=None)
    detalles_devueltos = DetalleDevueltoSerializer(many=True, min_length=1)
    productos_nuevos   = DetalleVentaSerializer(many=True, min_length=1)
    pagos              = PagoVentaSerializer(many=True, required=False, default=list)
    observaciones      = serializers.CharField(required=False, allow_blank=True, default="")

    # ── Validaciones de campo ─────────────────────────────────────────────────

    def validate_sesion_caja(self, sesion):
        if sesion.estado != "abierta":
            raise serializers.ValidationError("La sesión de caja no está abierta.")
        request = self.context.get("request")
        if request and not es_superadmin(request):
            if sesion.tienda.empresa != get_empresa(request):
                raise serializers.ValidationError("La sesión de caja no pertenece a tu empresa.")
            if request.user.rol == "cajero" and sesion.tienda_id != request.user.tienda_id:
                raise serializers.ValidationError("No tienes permiso para operar en esta tienda.")
        return sesion

    def validate_cliente(self, cliente):
        if cliente is None:
            return cliente
        request = self.context.get("request")
        if request and not es_superadmin(request):
            if cliente.empresa != get_empresa(request):
                raise serializers.ValidationError("El cliente no pertenece a tu empresa.")
        return cliente

    # ── Validación cruzada ────────────────────────────────────────────────────

    def validate(self, attrs):
        # Lo devuelto y lo nuevo, de la empresa de la tienda de la caja.
        ajenos = ajenos_a_empresa(
            attrs["sesion_caja"].tienda.empresa_id,
            producto=[i["producto"] for i in attrs["detalles_devueltos"]]
                     + [d["producto"] for d in attrs["productos_nuevos"]])
        if ajenos:
            raise serializers.ValidationError(
                f"{_primera_mayuscula(', '.join(ajenos))} no es de la empresa de "
                "esta tienda.")

        total_devuelto = Decimal("0")
        for item in attrs["detalles_devueltos"]:
            total_devuelto += item["producto"].precio_venta * item["cantidad"]

        total_nuevo = Decimal("0")
        for d in attrs["productos_nuevos"]:
            precio    = d["precio_unitario"]
            cantidad  = d["cantidad"]
            descuento = d.get("descuento", Decimal("0"))
            subtotal  = (precio - descuento) * cantidad
            producto  = d["producto"]
            if producto.aplica_impuesto:
                subtotal += subtotal * (producto.porcentaje_impuesto / Decimal("100"))
            total_nuevo += subtotal

        total_pagado_caja = sum(p["monto"] for p in attrs.get("pagos", []))
        saldo_cubierto    = total_devuelto + total_pagado_caja

        if saldo_cubierto < total_nuevo:
            raise serializers.ValidationError({
                "pagos": (
                    f"Saldo insuficiente. "
                    f"Nuevo total: {total_nuevo:.2f}, "
                    f"Reconocido por devolución: {total_devuelto:.2f}, "
                    f"Pagado en caja: {total_pagado_caja:.2f}, "
                    f"Faltante: {(total_nuevo - saldo_cubierto):.2f}."
                )
            })

        attrs["_total_devuelto"]    = total_devuelto
        attrs["_total_nuevo"]       = total_nuevo
        attrs["_total_pagado_caja"] = total_pagado_caja
        return attrs

    # ── Creación atómica ──────────────────────────────────────────────────────

    def create(self, validated_data):
        request       = self.context["request"]
        sesion        = validated_data["sesion_caja"]
        cliente       = validated_data.get("cliente")
        devueltos     = validated_data["detalles_devueltos"]
        nuevos        = validated_data["productos_nuevos"]
        pagos_data    = validated_data.get("pagos", [])
        observaciones = validated_data.get("observaciones", "")
        tienda        = sesion.tienda

        total_devuelto = validated_data["_total_devuelto"]
        total_nuevo    = validated_data["_total_nuevo"]

        with transaction.atomic():

            # ── PASO 1: Número de factura ─────────────────────────────────────
            empresa = get_empresa(request)
            numero  = Venta.generar_numero_factura(empresa)

            # ── PASO 2: Calcular totales de la nueva venta ────────────────────
            subtotal_venta        = Decimal("0")
            descuento_total_venta = Decimal("0")
            impuesto_total_venta  = Decimal("0")

            for d in nuevos:
                precio    = d["precio_unitario"]
                cantidad  = d["cantidad"]
                descuento = d.get("descuento", Decimal("0"))
                subtotal_venta        += precio * cantidad
                descuento_total_venta += descuento * cantidad
                producto = d["producto"]
                if producto.aplica_impuesto:
                    base = (precio - descuento) * cantidad
                    impuesto_total_venta += base * (producto.porcentaje_impuesto / Decimal("100"))

            # ── PASO 3: Crear Venta ───────────────────────────────────────────
            # Siempre mixto: parte la cubre lo devuelto (PagoVenta "devolucion")
            # y la caja solo debe contar los pagos en plata. Con un solo pago
            # quedaba "efectivo" por el total y el cierre daba un faltante falso.
            metodo = "mixto"
            venta = Venta.objects.create(
                empresa         = empresa,
                numero_factura  = numero,
                tienda          = tienda,
                sesion_caja     = sesion,
                cliente         = cliente,
                empleado        = request.user,
                subtotal        = subtotal_venta,
                descuento_total = descuento_total_venta,
                impuesto_total  = impuesto_total_venta,
                total           = total_nuevo,
                metodo_pago     = metodo,
                monto_recibido  = sum(p["monto"] for p in pagos_data),
                vuelto          = Decimal("0"),
                estado          = "completada",
                observaciones   = observaciones,
            )

            # ── PASO 4: DetalleVenta y descontar stock ────────────────────────
            empleado_obj = request.user
            for d in nuevos:
                producto = d["producto"]
                cantidad = d["cantidad"]

                DetalleVenta.objects.create(
                    venta           = venta,
                    producto        = producto,
                    cantidad        = cantidad,
                    precio_unitario = d["precio_unitario"],
                    costo_unitario  = producto.precio_compra,
                    descuento       = d.get("descuento", Decimal("0")),
                    subtotal        = (d["precio_unitario"] - d.get("descuento", Decimal("0"))) * cantidad,
                )

                try:
                    inv = Inventario.objects.select_for_update().get(
                        producto=producto, tienda=tienda)
                except Inventario.DoesNotExist:
                    raise serializers.ValidationError(
                        f"El producto '{producto.nombre}' no tiene inventario en esta tienda.")
                if inv.stock_actual < cantidad:
                    raise serializers.ValidationError(
                        f"Stock insuficiente para '{producto.nombre}'. "
                        f"Disponible: {inv.stock_actual}, solicitado: {cantidad}.")
                inv.stock_actual -= cantidad
                inv.save(update_fields=["stock_actual"])

                MovimientoInventario.objects.create(
                    producto        = producto,
                    tienda          = tienda,
                    empleado        = empleado_obj,
                    tipo            = "salida",
                    cantidad        = cantidad,
                    referencia_tipo = "cambio_pos",
                    referencia_id   = venta.id,
                    observacion     = "Salida por cambio POS",
                )

            # ── PASO 5: Crear Devolucion (ya existe la venta) ─────────────────
            devolucion = Devolucion.objects.create(
                venta             = venta,
                tienda            = tienda,
                empleado          = request.user,
                tipo              = "cambio",
                total_devuelto    = total_devuelto,
                metodo_devolucion = "nota_credito",
                observaciones     = observaciones,
            )

            # ── PASO 6: DetalleDevolucion y reponer stock ─────────────────────
            for item in devueltos:
                producto = item["producto"]
                cantidad = item["cantidad"]

                DetalleDevolucion.objects.create(
                    devolucion      = devolucion,
                    producto        = producto,
                    cantidad        = cantidad,
                    precio_unitario = producto.precio_venta,
                    subtotal        = producto.precio_venta * cantidad,
                )

                Inventario.objects.get_or_create(
                    producto=producto, tienda=tienda,
                    defaults={
                        "stock_actual":  Decimal("0"),
                        "stock_averias": Decimal("0"),
                        "stock_minimo":  Decimal("0"),
                        "stock_maximo":  Decimal("0"),
                    },
                )
                inv = Inventario.objects.select_for_update().get(
                    producto=producto, tienda=tienda)
                inv.stock_averias += cantidad
                inv.save(update_fields=["stock_averias"])

                MovimientoInventario.objects.create(
                    producto        = producto,
                    tienda          = tienda,
                    empleado        = empleado_obj,
                    tipo            = "dano",
                    cantidad        = cantidad,
                    referencia_tipo = "cambio_pos",
                    referencia_id   = devolucion.id,
                    observacion     = "Avería por cambio POS",
                )

            # ── PASO 7: PagoVenta ─────────────────────────────────────────────
            PagoVenta.objects.create(venta=venta, metodo="devolucion", monto=total_devuelto)
            for p in pagos_data:
                PagoVenta.objects.create(venta=venta, metodo=p["metodo"], monto=p["monto"])

        return venta
