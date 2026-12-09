from rest_framework import serializers
from .models import Proveedor, Compra, DetalleCompra, DistribucionDetalle, FacturaCompra
from productos.models import Categoria
from core.permissions import es_superadmin, get_empresa, ajenos_a_empresa


# ── Helper local ───────────────────────────────────────────────
def _resolver_categoria(nombre_cat: str, empresa):
    """Busca o crea categoría DENTRO de la empresa. Nunca mezcla."""
    nombre = ' '.join((nombre_cat or '').split())
    if not nombre:
        return None
    categoria, _ = Categoria.objects.get_or_create(
        nombre__iexact=nombre,
        empresa=empresa,
        defaults={"nombre": nombre, "empresa": empresa},
    )
    return categoria


# ── Proveedores ────────────────────────────────────────────────

class ProveedorSerializer(serializers.ModelSerializer):
    empresa_nombre = serializers.CharField(
        source='empresa.nombre', read_only=True)
    # Solo en la lista (anotados): órdenes, comprado y lo que se le debe.
    n_ordenes      = serializers.IntegerField(read_only=True, default=None)
    total_comprado = serializers.DecimalField(max_digits=14, decimal_places=2, read_only=True, default=None)
    deuda          = serializers.DecimalField(max_digits=14, decimal_places=2, read_only=True, default=None)
    deuda_vencida  = serializers.DecimalField(max_digits=14, decimal_places=2, read_only=True, default=None)

    class Meta:
        model  = Proveedor
        fields = [
            "id", "nombre", "nit", "telefono",
            "email", "direccion", "ciudad",
            "empresa_id",
            "empresa_nombre",
            "activo", "created_at",
            "n_ordenes", "total_comprado", "deuda", "deuda_vencida",
        ]
        read_only_fields = ["id", "created_at"]
        extra_kwargs = {
            "nombre": {"error_messages": {
                "blank": "Escribe el nombre del proveedor.",
                "required": "Escribe el nombre del proveedor."}},
            "email": {"error_messages": {"invalid": "El correo no es válido."}},
        }

    def validate_nombre(self, v):
        v = " ".join((v or "").split())
        if not v:
            raise serializers.ValidationError("Escribe el nombre del proveedor.")
        return v

    def validate_nit(self, v):
        # Sin NIT se guarda vacío (NULL): la base no deja dos proveedores
        # con el mismo NIT en una empresa, y "" contaba como un NIT más.
        v = (v or "").strip()
        return v or None


class ProveedorSimpleSerializer(serializers.ModelSerializer):
    class Meta:
        model        = Proveedor
        fields       = ["id", "nombre", "nit"]
        read_only_fields = ["empresa"]


# ── Distribución Detalle ───────────────────────────────────────

class DistribucionDetalleSerializer(serializers.ModelSerializer):
    tienda_nombre = serializers.CharField(source="tienda.nombre", read_only=True)
    es_bodega     = serializers.BooleanField(source="tienda.es_bodega", read_only=True)

    class Meta:
        model  = DistribucionDetalle
        fields = ["id", "tienda", "tienda_nombre", "es_bodega", "cantidad", "cantidad_recibida"]
        read_only_fields = ["id", "cantidad_recibida"]
        extra_kwargs = {
            "tienda":    {"required": True},
            "cantidad":  {"required": True},
        }

    def validate_tienda(self, tienda):
        request = self.context.get("request")
        if request and not es_superadmin(request):
            if tienda.empresa != get_empresa(request):
                raise serializers.ValidationError(
                    "La tienda no pertenece a tu empresa.")
        return tienda


# ── Detalle Compra ─────────────────────────────────────────────

class DetalleCompraSerializer(serializers.ModelSerializer):
    producto_nombre  = serializers.SerializerMethodField()
    categoria_nombre = serializers.CharField(
        source="categoria.nombre", read_only=True)
    categoria_nombre_input = serializers.CharField(
        write_only=True, required=False,
        allow_blank=True, default='')
    distribuciones = DistribucionDetalleSerializer(many=True, required=False, default=list)
    pendiente      = serializers.DecimalField(max_digits=12, decimal_places=2, read_only=True)
    # Los precios que tiene hoy el producto (para sugerir y comparar al recibir).
    producto_precio_venta   = serializers.DecimalField(
        source="producto.precio_venta", max_digits=12, decimal_places=2, read_only=True, default=None)
    producto_precio_mayoreo = serializers.DecimalField(
        source="producto.precio_mayoreo", max_digits=12, decimal_places=2, read_only=True, default=None)
    producto_precio_compra  = serializers.DecimalField(
        source="producto.precio_compra", max_digits=12, decimal_places=2, read_only=True, default=None)

    class Meta:
        model  = DetalleCompra
        fields = [
            "id", "producto", "producto_nombre",
            "nombre_libre", "categoria", "categoria_nombre",
            "categoria_nombre_input",
            "cantidad", "precio_unitario", "precio_venta",
            "codigo_barras_input", "subtotal",
            "distribuciones",
            "cantidad_recibida", "pendiente", "precio_orden", "cantidad_pedida",
            "producto_precio_venta", "producto_precio_mayoreo", "producto_precio_compra",
        ]
        read_only_fields = ["id", "subtotal", "cantidad_recibida", "precio_orden", "cantidad_pedida"]
        extra_kwargs = {
            "producto":            {"required": False, "allow_null": True},
            "categoria":           {"required": False, "allow_null": True},
            "precio_venta":        {"required": False, "allow_null": True},
            "codigo_barras_input": {"required": False, "allow_blank": True},
        }

    def get_producto_nombre(self, obj):
        if obj.producto:
            return obj.producto.nombre
        return obj.nombre_libre or "Producto libre"

    def validate_producto(self, producto):
        if producto is None:
            return producto
        request = self.context.get("request")
        if request and not es_superadmin(request):
            if producto.empresa != get_empresa(request):
                raise serializers.ValidationError(
                    "El producto no pertenece a tu empresa.")
        return producto

    def validate(self, attrs):
        tiene_producto     = attrs.get("producto") is not None
        tiene_nombre_libre = attrs.get("nombre_libre", "").strip()
        if not tiene_producto and not tiene_nombre_libre:
            raise serializers.ValidationError(
                "Debes seleccionar un producto o escribir un nombre.")
        if attrs.get("cantidad", 0) <= 0:
            raise serializers.ValidationError(
                {"cantidad": "La cantidad debe ser mayor a cero."})
        if attrs.get("precio_unitario", 0) <= 0:
            raise serializers.ValidationError(
                {"precio_unitario": "El precio unitario debe ser mayor a cero."})
        attrs["subtotal"] = attrs["cantidad"] * attrs["precio_unitario"]
        return attrs

    def create(self, validated_data):
        distribuciones_data = validated_data.pop("distribuciones", [])
        nombre_cat = validated_data.pop("categoria_nombre_input", "") or ""
        if nombre_cat.strip():
            empresa = get_empresa(self.context["request"])
            validated_data["categoria"] = _resolver_categoria(
                nombre_cat, empresa)
        detalle = super().create(validated_data)
        for dist in distribuciones_data:
            DistribucionDetalle.objects.create(detalle=detalle, **dist)
        return detalle


# ── Compra ─────────────────────────────────────────────────────

class CompraSerializer(serializers.ModelSerializer):
    detalles         = DetalleCompraSerializer(many=True)
    proveedor_nombre = serializers.CharField(
        source="proveedor.nombre", read_only=True)
    tienda_nombre    = serializers.SerializerMethodField()
    tienda_es_bodega = serializers.SerializerMethodField()
    empleado_nombre  = serializers.SerializerMethodField()
    factura          = serializers.SerializerMethodField()

    class Meta:
        model  = Compra
        fields = [
            "id", "numero_orden",
            "tienda", "tienda_nombre", "tienda_es_bodega",
            "proveedor", "proveedor_nombre",
            "empleado", "empleado_nombre",
            "total", "estado",
            "fecha_orden", "fecha_recepcion",
            "observaciones", "detalles",
            "a_credito", "fecha_vencimiento", "pagado",
            "factura",
        ]
        read_only_fields = [
            "id", "total", "fecha_orden",
            "empleado", "numero_orden"
        ]
        extra_kwargs = {
            "tienda": {"required": False, "allow_null": True},
        }

    def get_tienda_nombre(self, obj):
        return obj.tienda.nombre if obj.tienda else None

    def get_tienda_es_bodega(self, obj):
        return bool(obj.tienda and obj.tienda.es_bodega)

    def get_factura(self, obj):
        """{nombre, total, size_kb} del PDF del proveedor, o null. Las vistas
        lo anotan (con_factura) para no leer el PDF entero."""
        if hasattr(obj, "factura_nombre"):
            if not obj.factura_nombre:
                return None
            return {"nombre": obj.factura_nombre,
                    "total": float(obj.factura_total) if obj.factura_total is not None else None,
                    "size_kb": obj.factura_kb}
        f = FacturaCompra.objects.filter(compra_id=obj.id).values(
            "nombre", "total", "size_kb").first()
        if not f:
            return None
        return {"nombre": f["nombre"],
                "total": float(f["total"]) if f["total"] is not None else None,
                "size_kb": f["size_kb"]}

    def get_empleado_nombre(self, obj):
        if obj.empleado:
            return f"{obj.empleado.nombre} {obj.empleado.apellido}"
        return None

    def validate_tienda(self, tienda):
        if tienda is None:
            return None
        request = self.context.get("request")
        if request and not es_superadmin(request):
            if tienda.empresa != get_empresa(request):
                raise serializers.ValidationError(
                    "La tienda no pertenece a tu empresa.")
        return tienda

    def validate_proveedor(self, proveedor):
        request = self.context.get("request")
        if request and not es_superadmin(request):
            if proveedor.empresa != get_empresa(request):
                raise serializers.ValidationError(
                    "El proveedor no pertenece a tu empresa.")
        return proveedor

    def validate(self, attrs):
        tienda   = attrs.get("tienda")
        detalles = attrs.get("detalles", [])

        # Contado o crédito: a crédito necesita la fecha para pagarle.
        if attrs.get("a_credito"):
            venc = attrs.get("fecha_vencimiento")
            if not venc:
                raise serializers.ValidationError(
                    {"fecha_vencimiento": "Elige hasta cuándo hay plazo para pagarle."})
            from django.utils import timezone as _tz
            if venc < _tz.localdate():
                raise serializers.ValidationError(
                    {"fecha_vencimiento": "La fecha para pagar no puede ser pasada."})
        else:
            attrs["fecha_vencimiento"] = None
        if tienda is None and detalles:
            for d in detalles:
                if not d.get("distribuciones"):
                    raise serializers.ValidationError(
                        "En pedidos multi-tienda, todos los productos deben "
                        "especificar la distribución por tienda.")

        # Todo de la empresa del proveedor, también para el superadmin.
        proveedor = attrs.get("proveedor") or getattr(self.instance, "proveedor", None)
        if proveedor is not None:
            ajenos = ajenos_a_empresa(
                proveedor.empresa_id,
                tienda=[tienda] + [dist.get("tienda")
                                   for d in detalles
                                   for dist in (d.get("distribuciones") or [])],
                producto=[d.get("producto") for d in detalles],
            )
            if ajenos:
                raise serializers.ValidationError(
                    "No se pueden mezclar empresas en una compra: "
                    f"{', '.join(ajenos)} no es de la empresa del proveedor.")
        return attrs

    def create(self, validated_data):
        detalles_data = validated_data.pop("detalles")
        empresa       = get_empresa(self.context["request"]) or validated_data["proveedor"].empresa
        total  = sum(
            d["cantidad"] * d["precio_unitario"]
            for d in detalles_data)
        compra = Compra.objects.create(
            total=total, **validated_data)

        for detalle in detalles_data:
            distribuciones_data = detalle.pop("distribuciones", [])
            nombre_cat = detalle.pop("categoria_nombre_input", "") or ""
            if nombre_cat.strip() and not detalle.get("categoria"):
                detalle["categoria"] = _resolver_categoria(
                    nombre_cat, empresa)
            detalle["subtotal"] = (
                detalle["cantidad"] * detalle["precio_unitario"])
            det_obj = DetalleCompra.objects.create(compra=compra, **detalle)
            for dist in distribuciones_data:
                DistribucionDetalle.objects.create(detalle=det_obj, **dist)

        return compra