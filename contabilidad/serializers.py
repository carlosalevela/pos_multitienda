from decimal import Decimal

from rest_framework import serializers

from core.permissions import es_superadmin, get_empresa
from django.utils import timezone

from .models import Gasto, clave_categoria, nombre_categoria


def _hay_cuentas(tienda, metodo):
    """¿La tienda tiene cuentas activas para ese método? (tarjeta → datáfonos)."""
    from django.db.models import Q
    from configuracion.models import CuentaBancaria
    qs = CuentaBancaria.objects.filter(
        Q(tienda__isnull=True) | Q(tienda=tienda),
        empresa_id=tienda.empresa_id, activo=True)
    qs = qs.filter(tipo="tarjeta") if metodo == "tarjeta" else qs.exclude(tipo="tarjeta")
    return qs.exists()


class GastoSerializer(serializers.ModelSerializer):
    empleado_nombre = serializers.SerializerMethodField()
    tienda_nombre   = serializers.CharField(source="tienda.nombre", read_only=True)
    cuenta_nombre   = serializers.CharField(
        source="cuenta_bancaria.nombre", read_only=True, default=None)
    de_nomina       = serializers.SerializerMethodField()
    de_caja         = serializers.SerializerMethodField()
    # En nómina el monto se calcula (salario + extras − descuentos).
    monto           = serializers.DecimalField(
        max_digits=12, decimal_places=2, min_value=Decimal("0.01"),
        required=False,
        error_messages={"min_value": "El monto debe ser mayor a cero."})
    salario         = serializers.DecimalField(
        max_digits=12, decimal_places=2, min_value=Decimal("0"),
        required=False, allow_null=True,
        error_messages={"min_value": "El salario no puede ser negativo."})
    extras          = serializers.DecimalField(
        max_digits=12, decimal_places=2, min_value=Decimal("0"),
        required=False, allow_null=True,
        error_messages={"min_value": "Los extras no pueden ser negativos."})
    descuentos      = serializers.DecimalField(
        max_digits=12, decimal_places=2, min_value=Decimal("0"),
        required=False, allow_null=True,
        error_messages={"min_value": "Los descuentos no pueden ser negativos."})

    class Meta:
        model  = Gasto
        fields = [
            "id", "tienda", "tienda_nombre",
            "sesion_caja", "de_caja", "de_nomina", "empleado", "empleado_nombre",
            "categoria", "descripcion",
            "monto", "metodo_pago", "cuenta_bancaria", "cuenta_nombre",
            "visibilidad", "tipo_gasto", "fecha", "created_at",
            "beneficiario", "beneficiario_nombre", "periodo",
            "salario", "extras", "descuentos",
        ]
        read_only_fields = ["id", "empleado", "created_at", "sesion_caja"]

    def get_de_nomina(self, obj):
        """Pago hecho desde Nómina: se borra allá, no desde Gastos."""
        return getattr(obj, "pago_nomina", None) is not None

    def get_de_caja(self, obj):
        return obj.sesion_caja_id is not None

    def validate_fecha(self, fecha):
        if fecha and fecha > timezone.localdate():
            raise serializers.ValidationError("La fecha no puede ser futura.")
        return fecha

    def validate(self, attrs):
        tienda = attrs.get("tienda") or getattr(self.instance, "tienda", None)
        cat = clave_categoria(attrs.get("categoria", ""))

        if cat == "nomina":
            salario    = attrs.get("salario")
            extras     = attrs.get("extras") or Decimal("0")
            descuentos = attrs.get("descuentos") or Decimal("0")
            if salario is not None:
                total = salario + extras - descuentos
                if total <= 0:
                    raise serializers.ValidationError(
                        {"descuentos": "Los descuentos no pueden ser iguales o "
                                       "mayores que el salario más los extras."})
                attrs["monto"] = total
            if not attrs.get("beneficiario") and not (attrs.get("beneficiario_nombre") or "").strip():
                raise serializers.ValidationError(
                    {"beneficiario": "Indica a quién se le paga."})
            emp = attrs.get("beneficiario")
            if emp is not None and tienda is not None:
                emp_empresa = emp.empresa_id or (emp.tienda.empresa_id if emp.tienda_id else None)
                if emp_empresa != tienda.empresa_id:
                    raise serializers.ValidationError(
                        {"beneficiario": "El empleado no es de esta empresa."})
            if emp is not None and not (attrs.get("beneficiario_nombre") or "").strip():
                attrs["beneficiario_nombre"] = f"{emp.nombre} {emp.apellido}".strip()

        if attrs.get("monto") is None and self.instance is None:
            raise serializers.ValidationError({"monto": "Falta el monto."})

        cuenta = attrs.get("cuenta_bancaria")
        if cuenta is not None and tienda is not None:
            if cuenta.empresa_id != tienda.empresa_id or (
                    cuenta.tienda_id and cuenta.tienda_id != tienda.id):
                raise serializers.ValidationError(
                    {"cuenta_bancaria": "La cuenta no es de esta tienda."})
        metodo = attrs.get("metodo_pago", getattr(self.instance, "metodo_pago", "efectivo"))
        if metodo == "efectivo":
            attrs["cuenta_bancaria"] = None
        elif (self.instance is None and cuenta is None and tienda is not None
              and metodo in ("transferencia", "tarjeta")
              and _hay_cuentas(tienda, metodo)):
            # Sin cuenta, un gasto por transferencia o tarjeta no sale de
            # ningún lado: ni del cajón ni del extracto de una cuenta.
            raise serializers.ValidationError({"cuenta_bancaria": (
                "Elige con qué tarjeta se pagó." if metodo == "tarjeta"
                else "Elige de qué cuenta salió la plata.")})

        if "categoria" in attrs:
            attrs["categoria"] = nombre_categoria(attrs["categoria"])
        return attrs

    def validate_tienda(self, tienda):
        request = self.context.get("request")
        if request and not es_superadmin(request):
            if tienda.empresa != get_empresa(request):
                raise serializers.ValidationError(
                    "La tienda no pertenece a tu empresa.")
        return tienda

    def get_empleado_nombre(self, obj):
        if obj.empleado:
            return f"{obj.empleado.nombre} {obj.empleado.apellido}"
        return None