from decimal import Decimal

from rest_framework import serializers
from .models import Categoria, Producto, Inventario, MovimientoInventario


class CategoriaSerializer(serializers.ModelSerializer):
    class Meta:
        model  = Categoria
        fields = ["id", "nombre", "descripcion"]
        read_only_fields = ["id", "empresa"]


class _ProductoInventarioMixin:
    """Métodos compartidos entre ProductoSerializer y ProductoSimpleSerializer."""

    def _get_inventario(self, obj):
        # Si el queryset ya viene con prefetch_related('inventarios'), lo usamos
        # para evitar N+1 queries (1 query total en vez de 1 por producto).
        request   = self.context.get("request")
        tienda_id = request.query_params.get("tienda_id") if request else None
        if hasattr(obj, '_prefetched_objects_cache') and 'inventarios' in obj._prefetched_objects_cache:
            invs = obj.inventarios.all()
            if tienda_id:
                invs = [i for i in invs if str(i.tienda_id) == str(tienda_id)]
            return invs[0] if invs else None
        # Fallback: query individual (sin prefetch)
        cache = self.context.setdefault("_inv_cache", {})
        if obj.pk not in cache:
            qs = Inventario.objects.filter(producto=obj)
            if tienda_id:
                qs = qs.filter(tienda_id=tienda_id)
            cache[obj.pk] = qs.first()
        return cache[obj.pk]

    def get_maneja_mayoreo(self, obj):
        if not obj.empresa:
            return False
        cfg = self._get_config_tienda()
        if cfg is not None:
            # Config de tienda explícita: ese valor manda (True o False)
            return cfg.habilitar_mayoreo
        # Sin config de tienda: heredar del setting de empresa
        return bool(obj.empresa.maneja_mayoreo)

    def get_cantidad_mayoreo(self, obj):
        return obj.empresa.cantidad_mayoreo if obj.empresa else None

    def _get_config_tienda(self):
        """Carga y cachea ConfigTienda de la tienda activa en el request."""
        cache = self.context.setdefault("_cfg_tienda_cache", {})
        if "result" not in cache:
            request   = self.context.get("request")
            tienda_id = request.query_params.get("tienda_id") if request else None
            if tienda_id:
                try:
                    from configuracion.models import ConfigTienda
                    cache["result"] = ConfigTienda.objects.get(tienda_id=tienda_id)
                except Exception:
                    cache["result"] = None
            else:
                cache["result"] = None
        return cache["result"]

    def get_umbral_mayoreo(self, obj):
        """Umbral efectivo (misma prioridad que Producto.get_precio):
        producto.cantidad_minima_mayoreo → tienda.umbral_mayoreo → empresa.cantidad_mayoreo"""
        if obj.cantidad_minima_mayoreo is not None:
            return obj.cantidad_minima_mayoreo
        cfg = self._get_config_tienda()
        if cfg and cfg.umbral_mayoreo is not None:
            return cfg.umbral_mayoreo
        return obj.empresa.cantidad_mayoreo if obj.empresa else None


class ProductoSerializer(_ProductoInventarioMixin, serializers.ModelSerializer):
    categoria_nombre = serializers.CharField(source="categoria.nombre", read_only=True)
    stock_actual     = serializers.SerializerMethodField()
    stock_minimo     = serializers.SerializerMethodField()
    maneja_mayoreo   = serializers.SerializerMethodField()
    cantidad_mayoreo = serializers.SerializerMethodField()
    umbral_mayoreo   = serializers.SerializerMethodField()

    class Meta:
        model  = Producto
        fields = [
            "id", "nombre", "descripcion", "codigo_barras",
            "imagen",
            "categoria", "categoria_nombre",
            "precio_compra", "precio_venta", "precio_mayoreo",
            "cantidad_minima_mayoreo",
            "unidad_medida", "aplica_impuesto", "porcentaje_impuesto",
            "activo", "created_at",
            "stock_actual", "stock_minimo",
            "maneja_mayoreo", "cantidad_mayoreo", "umbral_mayoreo",
        ]
        read_only_fields = ["id", "created_at", "empresa"]

    def get_stock_actual(self, obj):
        inv = self._get_inventario(obj)
        return float(inv.stock_actual) if inv else 0.0

    def get_stock_minimo(self, obj):
        inv = self._get_inventario(obj)
        return float(inv.stock_minimo) if inv else 0.0

    def validate_codigo_barras(self, value):
        """Se permiten códigos repetidos: hay almacenes que usan un mismo
        código para todos los productos de un precio (todos los de $44.900
        llevan el mismo). Al escanearlo, la caja muestra los productos con ese
        código y se elige uno. Solo se quitan los espacios de los lados."""
        v = (value or "").strip()
        return v or value

    def validate_precio_mayoreo(self, value):
        # En PATCH puede venir solo precio_mayoreo sin precio_venta:
        # se usa el precio_venta actual del objeto como referencia.
        precio_venta = self.initial_data.get("precio_venta")
        if precio_venta is None and self.instance:
            precio_venta = self.instance.precio_venta
        if value is not None and precio_venta is not None:
            if float(value) > float(precio_venta):
                raise serializers.ValidationError(
                    "El precio mayoreo no puede ser mayor al precio de venta normal."
                )
        return value


class ProductoSimpleSerializer(_ProductoInventarioMixin, serializers.ModelSerializer):
    """Para búsquedas rápidas en el POS."""

    stock_actual   = serializers.SerializerMethodField()
    precio_mayoreo = serializers.DecimalField(
        max_digits=12, decimal_places=2, read_only=True, allow_null=True)
    maneja_mayoreo = serializers.SerializerMethodField()
    umbral_mayoreo = serializers.SerializerMethodField()
    alerta_stock   = serializers.SerializerMethodField()
    # Para distinguir productos con el mismo nombre (p. ej. al escanear un
    # código que tienen varios).
    categoria_nombre = serializers.CharField(source="categoria.nombre", read_only=True, default="")

    class Meta:
        model  = Producto
        fields = [
            "id", "nombre", "codigo_barras", "categoria_nombre",
            "precio_venta", "precio_mayoreo",
            "maneja_mayoreo", "umbral_mayoreo",
            "aplica_impuesto", "porcentaje_impuesto",
            "unidad_medida", "stock_actual", "alerta_stock",
        ]
        read_only_fields = ["empresa"]

    def get_stock_actual(self, obj):
        inv = self._get_inventario(obj)
        return float(inv.stock_actual) if inv else 0.0

    def get_alerta_stock(self, obj):
        inv = self._get_inventario(obj)
        if not inv or inv.stock_actual <= 0:
            return "agotado"
        if inv.stock_actual <= inv.stock_minimo:
            return "bajo"
        return "ok"


class InventarioSerializer(serializers.ModelSerializer):
    producto_nombre  = serializers.CharField(source="producto.nombre",        read_only=True)
    producto_barcode = serializers.CharField(source="producto.codigo_barras", read_only=True)
    producto_imagen  = serializers.ImageField(source="producto.imagen",       read_only=True)
    precio_venta     = serializers.DecimalField(
        source="producto.precio_venta",  max_digits=12, decimal_places=2, read_only=True)
    precio_compra    = serializers.DecimalField(
        source="producto.precio_compra", max_digits=12, decimal_places=2, read_only=True)
    categoria_nombre = serializers.CharField(source="producto.categoria.nombre", read_only=True)
    tienda_nombre    = serializers.CharField(source="tienda.nombre",          read_only=True)
    alerta_stock     = serializers.SerializerMethodField()

    class Meta:
        model  = Inventario
        fields = [
            "id", "producto", "producto_nombre",
            "producto_barcode", "producto_imagen",
            "categoria_nombre",
            "precio_venta", "precio_compra",
            "tienda", "tienda_nombre",
            "stock_actual", "stock_averias", "stock_minimo", "stock_maximo",
            "alerta_stock", "updated_at",
        ]
        read_only_fields = ["id", "updated_at"]

    def get_alerta_stock(self, obj):
        if obj.stock_actual <= 0:
            return "agotado"
        if obj.stock_actual <= obj.stock_minimo:
            return "bajo"
        return "ok"


class AjusteInventarioSerializer(serializers.Serializer):
    tipo        = serializers.ChoiceField(
        choices=["entrada", "salida", "ajuste", "averia"],
        error_messages={"invalid_choice": "Tipo de ajuste inválido."})
    # El conteo ("ajuste") fija el stock y puede dejarlo en 0: un conteo
    # físico que no encuentra unidades. Los demás tipos mueven unidades y
    # piden más de 0.
    cantidad    = serializers.DecimalField(
        max_digits=12, decimal_places=2, min_value=Decimal("0"),
        error_messages={"min_value": "La cantidad no puede ser negativa.",
                        "invalid":   "Cantidad inválida.",
                        "required":  "Falta la cantidad."})
    observacion = serializers.CharField(required=False, allow_blank=True)

    def validate(self, data):
        if data["tipo"] != "ajuste" and data["cantidad"] <= 0:
            raise serializers.ValidationError(
                {"cantidad": "La cantidad debe ser mayor a cero."})
        return data


class MovimientoInventarioSerializer(serializers.ModelSerializer):
    producto_nombre  = serializers.CharField(source="producto.nombre", read_only=True)
    categoria_nombre = serializers.CharField(
        source="producto.categoria.nombre", read_only=True, default="")
    precio_venta     = serializers.DecimalField(
        source="producto.precio_venta", max_digits=12, decimal_places=2,
        read_only=True, default=0)
    codigo_barras    = serializers.CharField(
        source="producto.codigo_barras", read_only=True, default="")
    empleado_nombre  = serializers.SerializerMethodField()

    class Meta:
        model  = MovimientoInventario
        fields = [
            "id", "producto", "producto_nombre", "categoria_nombre",
            "precio_venta", "codigo_barras",
            "tienda", "empleado", "empleado_nombre",
            "tipo", "cantidad", "referencia_tipo",
            "observacion", "created_at",
        ]

    def get_empleado_nombre(self, obj):
        if obj.empleado:
            return f"{obj.empleado.nombre} {obj.empleado.apellido}"
        return None


class ImportarProductoItemSerializer(serializers.Serializer):
    """Valida cada fila del Excel antes de crear el producto."""

    nombre           = serializers.CharField(max_length=150)
    descripcion      = serializers.CharField(required=False, allow_blank=True, default='')
    codigo_barras    = serializers.CharField(
        required=False, allow_blank=True, allow_null=True, default=None)
    categoria_nombre = serializers.CharField(required=False, allow_blank=True, default='')
    # Ningún precio ni cantidad puede ser negativo. Antes el import por
    # archivo los dejaba pasar: un Excel con precio -9000 creaba el producto.
    precio_venta     = serializers.DecimalField(
        max_digits=12, decimal_places=2, default=0, min_value=Decimal('0'),
        error_messages={'min_value': 'No puede ser negativo.'})
    precio_compra    = serializers.DecimalField(
        max_digits=12, decimal_places=2, default=0, min_value=Decimal('0'),
        error_messages={'min_value': 'No puede ser negativo.'})
    precio_mayoreo          = serializers.DecimalField(
        max_digits=12, decimal_places=2, required=False, allow_null=True,
        default=None, min_value=Decimal('0'), error_messages={'min_value': 'No puede ser negativo.'})
    cantidad_minima_mayoreo = serializers.IntegerField(
        required=False, allow_null=True, default=None, min_value=1)
    stock_actual     = serializers.DecimalField(
        max_digits=12, decimal_places=2, default=0, min_value=Decimal('0'),
        error_messages={'min_value': 'No puede ser negativo.'})
    stock_minimo     = serializers.DecimalField(
        max_digits=12, decimal_places=2, default=0, min_value=Decimal('0'),
        error_messages={'min_value': 'No puede ser negativo.'})
    stock_maximo     = serializers.DecimalField(
        max_digits=12, decimal_places=2, required=False, allow_null=True,
        default=None, min_value=Decimal('0'), error_messages={'min_value': 'No puede ser negativo.'})
