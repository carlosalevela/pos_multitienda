from rest_framework import serializers
from .models import Bono, UsoBono


class UsoBonoSerializer(serializers.ModelSerializer):
    tienda_nombre = serializers.CharField(source='tienda.nombre', read_only=True)

    class Meta:
        model  = UsoBono
        fields = [
            'id', 'monto_usado', 'saldo_antes', 'saldo_despues',
            'tienda_nombre', 'venta', 'created_at',
        ]


def estado_real(b, hoy=None):
    """El estado que se ve: un bono activo con la fecha pasada es "vencido"
    (antes seguía diciendo "activo" y se sumaba a lo que hay por usar)."""
    from django.utils import timezone
    hoy = hoy or timezone.localdate()
    if b.estado == 'activo' and b.fecha_vencimiento and b.fecha_vencimiento < hoy:
        return 'vencido'
    return b.estado


def origen(b):
    """'venta' (se vendió en la caja), 'separado' (saldo a favor de un
    separado cancelado), 'devolucion' (saldo a favor de una devolución o un
    cambio) u 'otra_tienda' (lo compró en una tienda sin el sistema). En los
    tres últimos no entró plata nueva."""
    if b.metodo_pago in ('separado', 'devolucion', 'otra_tienda'):
        return b.metodo_pago
    return 'venta'


def _nombre(e):
    return f"{e.nombre} {e.apellido}".strip() if e else None


class UsoBonoDetalleSerializer(UsoBonoSerializer):
    factura = serializers.CharField(source='venta.numero_factura', read_only=True)

    class Meta(UsoBonoSerializer.Meta):
        fields = UsoBonoSerializer.Meta.fields + ['factura']


class BonoSerializer(serializers.ModelSerializer):
    usos          = UsoBonoDetalleSerializer(many=True, read_only=True)
    esta_vigente  = serializers.BooleanField(read_only=True)
    tienda_origen_nombre = serializers.CharField(
        source='tienda_origen.nombre', read_only=True)
    cliente_nombre = serializers.SerializerMethodField()

    class Meta:
        model  = Bono
        fields = [
            'id', 'codigo', 'valor_original', 'saldo', 'estado',
            'esta_vigente', 'fecha_vencimiento', 'created_at',
            'tienda_origen_nombre', 'cliente_nombre',
            'venta_origen', 'usos',
            'estado_real', 'origen', 'metodo_pago', 'factura',
            'cancelado_por_nombre', 'cancelado_at', 'motivo_cancelacion',
            'tienda_externa', 'papel_numero', 'creado_por_nombre', 'autorizado_por_nombre',
            'cliente_telefono',
        ]

    estado_real = serializers.SerializerMethodField()
    # Para mandarle el bono por WhatsApp desde el detalle.
    cliente_telefono = serializers.SerializerMethodField()

    def get_cliente_telefono(self, obj):
        return (obj.cliente.telefono or '') if obj.cliente_id else ''

    origen = serializers.SerializerMethodField()
    factura = serializers.SerializerMethodField()
    cancelado_por_nombre = serializers.SerializerMethodField()
    creado_por_nombre = serializers.SerializerMethodField()
    autorizado_por_nombre = serializers.SerializerMethodField()

    def get_creado_por_nombre(self, obj):
        e = obj.creado_por or (obj.venta_origen.empleado if obj.venta_origen_id else None)
        return _nombre(e)

    def get_autorizado_por_nombre(self, obj):
        return _nombre(obj.autorizado_por)

    def get_estado_real(self, obj):
        return estado_real(obj)

    def get_origen(self, obj):
        return origen(obj)

    def get_factura(self, obj):
        return obj.venta_origen.numero_factura if obj.venta_origen_id else None

    def get_cancelado_por_nombre(self, obj):
        e = obj.cancelado_por
        return f"{e.nombre} {e.apellido}".strip() if e else None

    def get_cliente_nombre(self, obj):
        if obj.cliente:
            return f'{obj.cliente.nombre} {obj.cliente.apellido or ""}'.strip()
        return None


class BonoListSerializer(serializers.ModelSerializer):
    """Para la lista: lo que se ve en cada fila sin abrir el bono."""
    esta_vigente         = serializers.BooleanField(read_only=True)
    tienda_origen_nombre = serializers.CharField(
        source='tienda_origen.nombre', read_only=True)
    estado_real    = serializers.SerializerMethodField()
    origen         = serializers.SerializerMethodField()
    factura        = serializers.SerializerMethodField()
    cliente_nombre = serializers.SerializerMethodField()
    num_usos       = serializers.SerializerMethodField()
    ultimo_uso     = serializers.SerializerMethodField()
    ultima_factura = serializers.SerializerMethodField()

    class Meta:
        model  = Bono
        fields = [
            'id', 'codigo', 'valor_original', 'saldo', 'estado',
            'esta_vigente', 'fecha_vencimiento', 'created_at',
            'tienda_origen_nombre', 'empresa',
            'estado_real', 'origen', 'metodo_pago', 'factura',
            'cliente_nombre', 'num_usos', 'ultimo_uso',
            'tienda_externa', 'papel_numero', 'ultima_factura',
        ]

    def get_estado_real(self, obj):
        return estado_real(obj)

    def get_origen(self, obj):
        return origen(obj)

    def get_factura(self, obj):
        return obj.venta_origen.numero_factura if obj.venta_origen_id else None

    def get_cliente_nombre(self, obj):
        if obj.cliente:
            return f'{obj.cliente.nombre} {obj.cliente.apellido or ""}'.strip()
        return None

    def get_num_usos(self, obj):
        return getattr(obj, 'n_usos', None) if hasattr(obj, 'n_usos') else obj.usos.count()

    def get_ultimo_uso(self, obj):
        return getattr(obj, 'ult_uso', None)

    def get_ultima_factura(self, obj):
        """La factura de la última compra en que se usó («Usó $12.000 en
        FAC-000455» en la lista)."""
        u = obj.usos.select_related('venta').order_by('-created_at').first() \
            if getattr(obj, 'n_usos', 1) else None
        return {'factura': u.venta.numero_factura, 'monto': float(u.monto_usado)} if u else None


class ValidarBonoSerializer(serializers.Serializer):
    codigo = serializers.CharField()


class RedimirBonoSerializer(serializers.Serializer):
    codigo     = serializers.CharField()
    monto      = serializers.DecimalField(max_digits=12, decimal_places=2)
    venta_id   = serializers.IntegerField()
    tienda_id  = serializers.IntegerField()
