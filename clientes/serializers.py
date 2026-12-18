from django.utils import timezone
from rest_framework import serializers

from core.permissions import get_empresa
from .models import Cliente, Separado, DetalleSeparado, AbonoSeparado, CambioSeparado, TierConfig


# ─── TierConfig ─────────────────────────────────────────────────────────────
class TierConfigSerializer(serializers.ModelSerializer):
    class Meta:
        model  = TierConfig
        fields = [
            'id', 'empresa', 'nombre', 'umbral_min', 'umbral_max',
            'descuento_pct', 'color_hex', 'activo', 'orden',
        ]
        read_only_fields = ['id', 'empresa']

    def validate_nombre(self, value):
        request = self.context.get('request')
        empresa = get_empresa(request)
        qs = TierConfig.objects.filter(empresa=empresa, nombre__iexact=value)
        if self.instance:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError('Ya existe un tier con ese nombre.')
        return value


# ─── Helper compartido ────────────────────────────────────────────────────────
def _tier_info(obj, tier_configs=None):
    """
    Calcula el tier del cliente. Si se pasa `tier_configs` (lista pre-cargada
    ordenada por -umbral_min) no dispara ninguna query adicional.
    """
    if tier_configs is not None:
        acum = obj.total_acumulado
        for tc in tier_configs:
            if tc.umbral_min <= acum:
                if tc.umbral_max is None or tc.umbral_max > acum:
                    return {
                        'id':            tc.id,
                        'nombre':        tc.nombre,
                        'descuento_pct': float(tc.descuento_pct),
                        'color_hex':     tc.color_hex,
                    }
        return None
    tier = obj.tier_actual
    if tier is None:
        return None
    return {
        'id':            tier.id,
        'nombre':        tier.nombre,
        'descuento_pct': float(tier.descuento_pct),
        'color_hex':     tier.color_hex,
    }


# ─── Cliente ────────────────────────────────────────────────────────────────
class ClienteSerializer(serializers.ModelSerializer):
    tier_info = serializers.SerializerMethodField()
    saldos    = serializers.SerializerMethodField()
    compras   = serializers.SerializerMethodField()

    class Meta:
        model  = Cliente
        fields = [
            'id', 'empresa', 'tienda', 'nombre', 'apellido', 'cedula_nit',
            'telefono', 'email', 'direccion',
            'activo', 'total_acumulado', 'limite_credito', 'tier_info', 'created_at',
            'saldos', 'compras',
        ]
        read_only_fields = ['id', 'empresa', 'total_acumulado', 'created_at']
        # DRF 3.15 vuelve obligatoria la cédula por la regla «cédula única por
        # empresa». Es opcional: la unicidad la revisa validate_cedula_nit.
        validators = []
        extra_kwargs = {
            'cedula_nit': {'required': False, 'allow_null': True, 'allow_blank': True},
        }

    def get_tier_info(self, obj):
        return _tier_info(obj, self.context.get('tier_configs'))

    def get_saldos(self, obj):
        """Lo que debe: separados activos + ventas a crédito sin pagar."""
        todos = self.context.get('saldos')
        if todos is None:
            from .views import saldos_de_clientes
            todos = saldos_de_clientes([obj.id])
        d = todos.get(obj.id)
        if not d:
            return None
        vence = d['proximo_vencimiento']
        return {
            'separados':           float(d['saldo_separados']),
            'separados_activos':   d['separados_activos'],
            'proximo_vencimiento': str(vence) if vence else None,
            'credito':             float(d['saldo_credito']),
            'total':               float(d['saldo_separados'] + d['saldo_credito']),
        }

    def get_compras(self, obj):
        """Cuándo compró por última vez, cuántas compras y cuánto este año."""
        todos = self.context.get('compras')
        if todos is None:
            from .views import compras_de_clientes
            todos = compras_de_clientes([obj.id])
        d = todos.get(obj.id)
        if not d:
            return None
        return {
            'ultima':     timezone.localtime(d['ultima']).isoformat() if d['ultima'] else None,
            'numero':     d['numero'],
            'total_anio': float(d['total_anio']),
        }

    def validate_telefono(self, value):
        if not value:
            return value
        # Normalizar: quitar espacios/guiones, agregar 57 si falta código de país
        limpio = value.strip().replace(' ', '').replace('-', '')
        if limpio.startswith('+57'):
            limpio = limpio[1:]          # quitar el +, dejar 57...
        elif not limpio.startswith('57'):
            limpio = '57' + limpio
        return limpio

    def validate_cedula_nit(self, value):
        value = (value or '').strip()
        if not value:
            return None   # vacía = sin cédula ("" chocaría con la regla de única)
        request = self.context.get('request')
        empresa = get_empresa(request)
        qs = Cliente.objects.filter(empresa=empresa, cedula_nit=value)
        if self.instance:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError(
                'Ya existe un cliente con esta cédula/NIT en tu empresa.')
        return value


class ClienteSimpleSerializer(serializers.ModelSerializer):
    tier_info = serializers.SerializerMethodField()
    saldos    = serializers.SerializerMethodField()

    class Meta:
        model  = Cliente
        fields = ['id', 'nombre', 'apellido', 'cedula_nit', 'telefono', 'limite_credito',
                  'tier_info', 'saldos']

    def get_tier_info(self, obj):
        return _tier_info(obj, self.context.get('tier_configs'))

    def get_saldos(self, obj):
        # Solo si la vista ya los calculó para toda la lista.
        todos = self.context.get('saldos')
        d = todos.get(obj.id) if todos else None
        if not d:
            return None
        vence = d['proximo_vencimiento']
        return {
            'separados':           float(d['saldo_separados']),
            'separados_activos':   d['separados_activos'],
            'proximo_vencimiento': str(vence) if vence else None,
            'credito':             float(d['saldo_credito']),
            'total':               float(d['saldo_separados'] + d['saldo_credito']),
        }


# ─── Detalle Separado ────────────────────────────────────────────────────────
class DetalleSeparadoSerializer(serializers.ModelSerializer):
    producto_nombre = serializers.CharField(source='producto.nombre', read_only=True)

    class Meta:
        model  = DetalleSeparado
        fields = ['id', 'producto', 'producto_nombre',
                  'cantidad', 'precio_unitario', 'subtotal']
        read_only_fields = ['id', 'subtotal']

    def validate_producto(self, producto):
        request = self.context.get('request')
        empresa = get_empresa(request)
        if empresa and producto.empresa != empresa:
            raise serializers.ValidationError(
                'El producto no pertenece a tu empresa.')
        return producto

    def validate(self, attrs):
        attrs['subtotal'] = attrs['cantidad'] * attrs['precio_unitario']
        return attrs


# ─── Abono Separado ──────────────────────────────────────────────────────────
def _cambio_json(c):
    e = c.empleado
    return {
        "id": c.id, "tipo": c.tipo, "antes": c.antes, "despues": c.despues,
        "motivo": c.motivo, "abono": c.abono_id, "sesion": c.sesion_id,
        "por": f"{e.nombre} {e.apellido}".strip() if e else "",
        "fecha": timezone.localtime(c.created_at).isoformat(),
    }


class AbonoSeparadoSerializer(serializers.ModelSerializer):
    empleado_nombre = serializers.SerializerMethodField()
    corregido       = serializers.SerializerMethodField()
    cliente_nombre  = serializers.SerializerMethodField()
    cuenta_nombre   = serializers.SerializerMethodField()
    cuenta_tipo     = serializers.SerializerMethodField()

    class Meta:
        model  = AbonoSeparado
        fields = ['id', 'separado', 'empleado', 'empleado_nombre',
                  'cliente_nombre', 'monto', 'metodo_pago',
                  'cuenta_nombre', 'cuenta_tipo', 'created_at', 'corregido']
        read_only_fields = ['id', 'empleado', 'created_at']

    def get_corregido(self, obj):
        """El último cambio de tipo de pago de este abono, o None."""
        cambios = [c for c in obj.cambios.all() if c.tipo == "pago"]
        if not cambios:
            return None
        return _cambio_json(max(cambios, key=lambda c: c.created_at))

    def get_cuenta_nombre(self, obj):
        return obj.cuenta_bancaria.nombre if obj.cuenta_bancaria else None

    def get_cuenta_tipo(self, obj):
        return obj.cuenta_bancaria.tipo if obj.cuenta_bancaria else None

    def get_empleado_nombre(self, obj):
        if obj.empleado:
            return f'{obj.empleado.nombre} {obj.empleado.apellido}'
        return None

    def get_cliente_nombre(self, obj):
        if obj.separado and obj.separado.cliente:
            c = obj.separado.cliente
            return f'{c.nombre} {c.apellido}'
        return '—'


# ─── Separado ────────────────────────────────────────────────────────────────
class SeparadoSerializer(serializers.ModelSerializer):
    detalles           = DetalleSeparadoSerializer(many=True)
    abonos             = AbonoSeparadoSerializer(many=True, read_only=True)
    cliente_nombre     = serializers.SerializerMethodField()
    cliente_cedula_nit = serializers.SerializerMethodField()
    cliente_telefono   = serializers.SerializerMethodField()
    tienda_nombre      = serializers.CharField(source='tienda.nombre', read_only=True)
    empleado_nombre    = serializers.SerializerMethodField()
    entregado_por_nombre = serializers.SerializerMethodField()
    bono_codigo        = serializers.SerializerMethodField()
    bono_saldo         = serializers.SerializerMethodField()
    bono_estado        = serializers.SerializerMethodField()
    bono_vence         = serializers.SerializerMethodField()
    cambios            = serializers.SerializerMethodField()

    class Meta:
        model  = Separado
        fields = [
            'id', 'tienda', 'tienda_nombre',
            'cliente', 'cliente_nombre', 'cliente_cedula_nit', 'cliente_telefono',
            'empleado', 'empleado_nombre',
            'total', 'abono_acumulado', 'saldo_pendiente',
            'fecha_limite', 'estado',
            'created_at', 'detalles', 'abonos',
            'entregado_at', 'entregado_por_nombre',
            'bono_codigo', 'bono_saldo', 'bono_estado', 'bono_vence',
            'motivo_cancelacion', 'cambios',
        ]
        read_only_fields = [
            'id', 'total', 'abono_acumulado',
            'saldo_pendiente', 'estado', 'empleado', 'created_at',
            'entregado_at', 'motivo_cancelacion',
        ]

    def get_entregado_por_nombre(self, obj):
        e = obj.entregado_por
        return f'{e.nombre} {e.apellido}'.strip() if e else None

    def get_bono_codigo(self, obj):
        return obj.bono_saldo_favor.codigo if obj.bono_saldo_favor_id else None

    def get_bono_saldo(self, obj):
        return float(obj.bono_saldo_favor.saldo) if obj.bono_saldo_favor_id else None

    def get_cambios(self, obj):
        return [_cambio_json(c) for c in sorted(obj.cambios.all(), key=lambda c: c.created_at, reverse=True)]

    def get_bono_vence(self, obj):
        b = obj.bono_saldo_favor
        return b.fecha_vencimiento.isoformat() if b else None

    def get_bono_estado(self, obj):
        return obj.bono_saldo_favor.estado if obj.bono_saldo_favor_id else None

    def get_cliente_nombre(self, obj):
        return f'{obj.cliente.nombre} {obj.cliente.apellido}'

    def get_cliente_cedula_nit(self, obj):
        return obj.cliente.cedula_nit or ''

    def get_cliente_telefono(self, obj):
        return obj.cliente.telefono or ''

    def get_empleado_nombre(self, obj):
        if obj.empleado:
            return f'{obj.empleado.nombre} {obj.empleado.apellido}'
        return None

    def validate_tienda(self, tienda):
        request = self.context.get('request')
        empresa = get_empresa(request)
        if empresa and tienda.empresa != empresa:
            raise serializers.ValidationError(
                'La tienda no pertenece a tu empresa.')
        return tienda

    def validate_cliente(self, cliente):
        request = self.context.get('request')
        empresa = get_empresa(request)
        if empresa and cliente.empresa != empresa:
            raise serializers.ValidationError(
                'El cliente no pertenece a tu empresa.')
        return cliente

    def validate_fecha_limite(self, value):
        if value is None:
            raise serializers.ValidationError('La fecha límite es obligatoria.')
        from django.utils import timezone
        if value < timezone.localdate():
            raise serializers.ValidationError('La fecha límite no puede ser en el pasado.')
        return value

    def validate(self, attrs):
        tienda   = attrs.get('tienda')
        cliente  = attrs.get('cliente')
        detalles = attrs.get('detalles', [])
        if tienda and cliente and tienda.empresa != cliente.empresa:
            raise serializers.ValidationError(
                'La tienda y el cliente deben pertenecer a la misma empresa.')
        if not detalles:
            raise serializers.ValidationError(
                {'detalles': 'El separado debe tener al menos un producto.'})
        if not attrs.get('fecha_limite'):
            raise serializers.ValidationError(
                {'fecha_limite': 'La fecha límite es obligatoria.'})
        return attrs

    def create(self, validated_data):
        detalles_data = validated_data.pop('detalles')
        total = sum(d['cantidad'] * d['precio_unitario'] for d in detalles_data)
        separado = Separado.objects.create(
            total           = total,
            saldo_pendiente = total,
            abono_acumulado = 0,
            **validated_data
        )
        for detalle in detalles_data:
            detalle['subtotal'] = detalle['cantidad'] * detalle['precio_unitario']
            DetalleSeparado.objects.create(separado=separado, **detalle)
        return separado
