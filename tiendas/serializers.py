from rest_framework import serializers
from .models import Tienda


class TiendaSerializer(serializers.ModelSerializer):
    total_empleados = serializers.SerializerMethodField()
    empresa_nombre = serializers.CharField(source="empresa.nombre", read_only=True)

    class Meta:
        model = Tienda
        fields = [
            "id",
            "nombre",
            "direccion",
            "telefono",
            "ciudad",
            "nit",
            "activo",
            "es_bodega",
            "empresa",
            "empresa_nombre",
            "total_empleados",
            "created_at",
        ]
        read_only_fields = [
            "id",
            "created_at",
            "es_bodega",
            "empresa",
            "empresa_nombre",
            "total_empleados",
        ]

    def get_total_empleados(self, obj):
        # La lista lo trae contado en la misma consulta (n_empleados).
        n = getattr(obj, "n_empleados", None)
        return n if n is not None else obj.empleados.filter(activo=True).count()


class TiendaSimpleSerializer(serializers.ModelSerializer):
    class Meta:
        model = Tienda
        fields = ["id", "nombre", "ciudad", "es_bodega"]