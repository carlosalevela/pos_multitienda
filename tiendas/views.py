from django.db.models.deletion import ProtectedError
from rest_framework import generics
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from core.permissions import EsAdmin, EsAdminOSupervisor, es_superadmin, get_empresa, scope_qs
from empresas.models import Empresa
from .models import Tienda, bodega_de
from .serializers import TiendaSerializer, TiendaSimpleSerializer
from usuarios.models import Empleado
from usuarios.serializers import EmpleadoSerializer

def _con_bodega(request):
    """La bodega central sale en las listas solo si se pide (?con_bodega=1):
    inventario y compras la usan; caja, ventas y empleados no."""
    return str(request.query_params.get("con_bodega", "")).lower() in ("1", "true", "si", "sí")


class TiendaListCreateView(generics.ListCreateAPIView):
    serializer_class = TiendaSerializer
    permission_classes = [EsAdmin]

    def get_queryset(self):
        from django.db.models import Count, Q
        qs = scope_qs(
            self.request,
            Tienda.objects.select_related("empresa").annotate(
                n_empleados=Count("empleados", filter=Q(empleados__activo=True))),
            campo_empresa="empresa",
        )
        solo_activas = self.request.query_params.get("activo")
        if solo_activas is not None:
            qs = qs.filter(activo=solo_activas.lower() == "true")
        if not _con_bodega(self.request):
            qs = qs.filter(es_bodega=False)
        return qs.order_by("es_bodega", "nombre")

    def perform_create(self, serializer):
        if es_superadmin(self.request):
            empresa_id = (
                self.request.data.get("empresa")
                or self.request.data.get("empresa_id")
                or self.request.query_params.get("empresa")
            )

            if not empresa_id:
                raise ValidationError({
                    "empresa": "Debes enviar el id de la empresa para crear la sucursal."
                })

            try:
                empresa = Empresa.objects.get(pk=empresa_id)
            except Empresa.DoesNotExist:
                raise ValidationError({
                    "empresa": "La empresa especificada no existe."
                })

            serializer.save(empresa=empresa)
        else:
            serializer.save(empresa=get_empresa(self.request))


class TiendaDetailView(generics.RetrieveUpdateDestroyAPIView):
    serializer_class = TiendaSerializer
    permission_classes = [EsAdmin]

    def get_queryset(self):
        if es_superadmin(self.request):
            return Tienda.objects.all()
        return Tienda.objects.filter(empresa=get_empresa(self.request))

    def destroy(self, request, *args, **kwargs):
        tienda = self.get_object()

        if request.query_params.get("eliminar") == "true":
            nombre = tienda.nombre
            try:
                tienda.delete()
                return Response(
                    {"detail": f"Tienda '{nombre}' eliminada permanentemente."},
                    status=200,
                )
            except ProtectedError:
                return Response(
                    {"error": (
                        "No se puede eliminar esta tienda porque tiene ventas o "
                        "devoluciones registradas. Puedes desactivarla en su lugar."
                    )},
                    status=400,
                )

        tienda.activo = False
        tienda.save(update_fields=["activo"])
        return Response(
            {"detail": f"Tienda '{tienda.nombre}' desactivada."},
            status=200,
        )


class TiendaSimpleListView(generics.ListAPIView):
    serializer_class = TiendaSimpleSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        qs = scope_qs(
            self.request,
            Tienda.objects.filter(activo=True),
            campo_empresa="empresa",
        )
        if not _con_bodega(self.request):
            qs = qs.filter(es_bodega=False)
        return qs.order_by("es_bodega", "nombre")


class EmpleadosPorTiendaView(APIView):
    permission_classes = [EsAdminOSupervisor]

    def get(self, request, pk):
        try:
            tienda = Tienda.objects.get(pk=pk) if es_superadmin(request) \
                else Tienda.objects.get(pk=pk, empresa=get_empresa(request))
        except Tienda.DoesNotExist:
            return Response({"error": "Tienda no encontrada."}, status=404)

        empleados = Empleado.objects.filter(tienda=tienda, activo=True)
        serializer = EmpleadoSerializer(empleados, many=True)

        return Response({
            "tienda": tienda.nombre,
            "empleados": serializer.data,
            "total": empleados.count(),
        })


class AsignarEmpleadoTiendaView(APIView):
    permission_classes = [EsAdmin]

    def post(self, request, pk):
        try:
            if es_superadmin(request):
                tienda = Tienda.objects.get(pk=pk)
            else:
                tienda = Tienda.objects.get(pk=pk, empresa=get_empresa(request))
        except Tienda.DoesNotExist:
            return Response({"error": "Tienda no encontrada."}, status=404)

        try:
            if es_superadmin(request):
                empleado = Empleado.objects.get(pk=request.data.get("empleado_id"))
            else:
                empleado = Empleado.objects.get(
                    pk=request.data.get("empleado_id"),
                    empresa=get_empresa(request)
                )
        except Empleado.DoesNotExist:
            return Response({"error": "Empleado no encontrado."}, status=404)

        if tienda.es_bodega:
            return Response(
                {"error": "La bodega central no tiene empleados: no vende ni tiene caja."},
                status=400,
            )

        if empleado.empresa_id != tienda.empresa_id:
            return Response(
                {"error": "El empleado y la tienda deben pertenecer a la misma empresa."},
                status=400,
            )

        empleado.tienda = tienda
        empleado.save(update_fields=["tienda"])

        return Response({
            "detail": f"{empleado.nombre} asignado a '{tienda.nombre}' correctamente."
        })


class BodegaView(APIView):
    """GET  /api/tiendas/bodega/ → la bodega central de la empresa (null si no hay).
    POST /api/tiendas/bodega/ → la crea si no existe y la devuelve.
    Superadmin: ?empresa=<id>."""
    permission_classes = [EsAdminOSupervisor]

    def _empresa_id(self, request):
        if es_superadmin(request):
            eid = request.query_params.get("empresa")
            if not eid and request.method == "POST":
                eid = request.data.get("empresa")
            if not eid or not str(eid).isdigit():
                raise ValidationError({"empresa": "Elige la empresa."})
            return int(eid)
        empresa = get_empresa(request)
        return empresa.id if empresa else None

    def get(self, request):
        b = bodega_de(self._empresa_id(request))
        return Response(TiendaSerializer(b).data if b else None)

    def post(self, request):
        eid = self._empresa_id(request)
        if not eid:
            return Response({"error": "Tu usuario no tiene empresa."}, status=400)
        b = bodega_de(eid, crear=True)
        return Response(TiendaSerializer(b).data, status=201)
