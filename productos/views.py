from decimal import Decimal

from django.db import transaction
from django.db.models import Case, Count, F, IntegerField, Q, Sum, Value, When
from django.http import HttpResponse
from django.utils import timezone
from rest_framework import generics, status
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from configuracion.models import ConfigTienda
from core.permissions import EsAdmin, EsAdminOSupervisor, EsAdminSupervisorOCajero, ajenos_a_empresa, es_superadmin, get_empresa, scope_qs
from empresas.models import Empresa
from tiendas.models import Tienda
from ventas.models import DetalleVenta
from .models import (
    Categoria, Producto, Inventario,
    MovimientoInventario, generar_codigo_barras_interno,
)
from .serializers import (
    CategoriaSerializer, ProductoSerializer, ProductoSimpleSerializer,
    InventarioSerializer, AjusteInventarioSerializer,
    MovimientoInventarioSerializer, ImportarProductoItemSerializer,
)



def _mayoreo_habilitado(empresa) -> bool:
    """True si empresa o alguna de sus tiendas tiene mayoreo activo."""
    if not empresa:
        return False
    if empresa.maneja_mayoreo:
        return True
    return ConfigTienda.objects.filter(
        tienda__empresa=empresa, habilitar_mayoreo=True
    ).exists()


def _resolver_categoria(raw_nombre: str, empresa):
    nombre = ' '.join((raw_nombre or '').split())
    if not nombre:
        return None
    categoria = Categoria.objects.filter(
        nombre__iexact=nombre, empresa=empresa
    ).first()
    if not categoria:
        categoria = Categoria.objects.create(nombre=nombre, empresa=empresa)
    return categoria


def _registrar_stock_inicial(producto, tienda_id, cantidad, empleado,
                             referencia, observacion):
    """El stock con que entra un producto nuevo queda como entrada en el kardex."""
    try:
        cantidad = Decimal(str(cantidad or 0))
    except Exception:
        return
    if cantidad <= 0:
        return
    MovimientoInventario.objects.create(
        producto=producto, tienda_id=tienda_id, empleado=empleado,
        tipo="entrada", cantidad=cantidad,
        referencia_tipo=referencia, observacion=observacion,
    )


# ── Categorías ────────────────────────────────────────────
class CategoriaListCreateView(generics.ListCreateAPIView):
    serializer_class = CategoriaSerializer

    def get_permissions(self):
        if self.request.method == "GET":
            return [IsAuthenticated()]
        return [EsAdminOSupervisor()]

    def get_queryset(self):
        tienda_id = self.request.query_params.get("tienda_id")
        if es_superadmin(self.request):
            empresa_id = self.request.query_params.get("empresa")
            qs = Categoria.objects.all()
            if empresa_id:
                qs = qs.filter(empresa_id=empresa_id)
        else:
            qs = Categoria.objects.filter(empresa=get_empresa(self.request))
        if tienda_id:
            qs = qs.filter(
                productos__inventarios__tienda_id=tienda_id
            ).distinct()
        return qs.order_by("nombre")

    def perform_create(self, serializer):
        if es_superadmin(self.request):
            if not self.request.data.get("empresa"):
                raise PermissionDenied("El superadmin debe especificar una empresa.")
            serializer.save()
        else:
            serializer.save(empresa=get_empresa(self.request))


class CategoriaDetailView(generics.RetrieveUpdateDestroyAPIView):
    serializer_class   = CategoriaSerializer
    permission_classes = [EsAdmin]

    def get_queryset(self):
        if es_superadmin(self.request):
            return Categoria.objects.all()
        return Categoria.objects.filter(empresa=get_empresa(self.request))


# ── Productos ─────────────────────────────────────────────
class _ProductoPagination(PageNumberPagination):
    page_size            = 100
    page_size_query_param = 'page_size'
    max_page_size        = 500


class ProductoListCreateView(generics.ListCreateAPIView):
    serializer_class   = ProductoSerializer
    pagination_class   = _ProductoPagination

    def get_permissions(self):
        if self.request.method == 'GET':
            return [IsAuthenticated()]
        return [EsAdminOSupervisor()]

    def get_queryset(self):
        if es_superadmin(self.request):
            empresa_id = self.request.query_params.get("empresa")
            qs = Producto.objects.select_related("categoria", "empresa").prefetch_related("inventarios")
            if empresa_id:
                qs = qs.filter(empresa_id=empresa_id)
        else:
            qs = Producto.objects.select_related(
                "categoria", "empresa"
            ).prefetch_related("inventarios").filter(empresa=get_empresa(self.request))

        activo = self.request.query_params.get("activo", "true")
        if activo == "true":
            qs = qs.filter(activo=True)
        elif activo == "false":
            qs = qs.filter(activo=False)

        categoria  = self.request.query_params.get("categoria")
        buscar     = self.request.query_params.get("q")
        tienda_id  = self.request.query_params.get("tienda_id")
        precio_min = self.request.query_params.get("precio_min")
        precio_max = self.request.query_params.get("precio_max")

        alerta = self.request.query_params.get("alerta")

        if categoria:  qs = qs.filter(categoria_id=categoria)
        if precio_min: qs = qs.filter(precio_venta__gte=precio_min)
        if precio_max: qs = qs.filter(precio_venta__lte=precio_max)
        if buscar:
            q_filter = (Q(nombre__icontains=buscar) |
                        Q(codigo_barras__icontains=buscar) |
                        Q(categoria__nombre__icontains=buscar))
            try:
                q_filter |= Q(precio_venta=float(buscar))
            except ValueError:
                pass
            qs = qs.filter(q_filter)

        # tienda_id y alerta se aplican juntos en un solo filter() para
        # evitar el doble JOIN de Django sobre la misma tabla relacionada
        if tienda_id or alerta:
            inv = {}
            if tienda_id:
                inv['inventarios__tienda_id'] = tienda_id
                if not es_superadmin(self.request):
                    inv['inventarios__tienda__empresa'] = get_empresa(self.request)
            if alerta == "agotado":
                inv['inventarios__stock_actual__lte'] = 0
            elif alerta == "bajo":
                inv['inventarios__stock_actual__lte'] = F('inventarios__stock_minimo')
                inv['inventarios__stock_actual__gt']  = 0
            elif alerta == "con_averias":
                inv['inventarios__stock_averias__gt'] = 0
            if inv:
                qs = qs.filter(**inv).distinct()

        return qs.order_by('nombre')

    @transaction.atomic
    def perform_create(self, serializer):
        if es_superadmin(self.request):
            empresa_id = self.request.data.get("empresa")
            if not empresa_id:
                raise PermissionDenied("El superadmin debe especificar una empresa.")
            empresa = Empresa.objects.get(id=empresa_id)
        else:
            empresa = get_empresa(self.request)

        categoria = _resolver_categoria(
            self.request.data.get('categoria_nombre', ''), empresa)

        extra = {}
        if _mayoreo_habilitado(empresa):
            precio_mayoreo = self.request.data.get('precio_mayoreo')
            if precio_mayoreo is not None:
                extra['precio_mayoreo'] = Decimal(str(precio_mayoreo))

        producto = serializer.save(
            empresa=empresa, categoria=categoria, **extra)

        tienda_id    = self.request.data.get('tienda_id')
        stock_actual = self.request.data.get('stock_actual', 0)
        stock_minimo = self.request.data.get('stock_minimo', 0)
        stock_maximo = self.request.data.get('stock_maximo', 0)

        if tienda_id:
            if not Tienda.objects.filter(id=tienda_id, empresa=empresa).exists():
                raise ValidationError(
                    {"tienda_id": "La tienda no pertenece a esta empresa."})
            Inventario.objects.update_or_create(
                producto=producto, tienda_id=tienda_id,
                defaults={
                    'stock_actual': Decimal(str(stock_actual)),
                    'stock_minimo': Decimal(str(stock_minimo)),
                    'stock_maximo': Decimal(str(stock_maximo)),
                }
            )
            # El stock con que nace el producto es una entrada: sin esto no
            # aparecía en entradas ni en el kardex.
            _registrar_stock_inicial(
                producto, tienda_id, stock_actual, self.request.user,
                "producto_nuevo", "Stock inicial al crear el producto")


class ProductoDetailView(generics.RetrieveUpdateDestroyAPIView):
    serializer_class   = ProductoSerializer
    permission_classes = [EsAdminOSupervisor]

    def get_queryset(self):
        if es_superadmin(self.request):
            return Producto.objects.select_related("categoria", "empresa")
        return Producto.objects.select_related(
            "categoria", "empresa"
        ).filter(empresa=get_empresa(self.request))

    @transaction.atomic
    def partial_update(self, request, *args, **kwargs):
        producto = self.get_object()
        extra    = {}

        empresa = producto.empresa if es_superadmin(request) \
            else get_empresa(request)

        raw_cat = request.data.get('categoria_nombre', '')
        if raw_cat:
            extra['categoria'] = _resolver_categoria(raw_cat, empresa)

        if _mayoreo_habilitado(empresa):
            precio_mayoreo = request.data.get('precio_mayoreo')
            if precio_mayoreo is not None:
                extra['precio_mayoreo'] = Decimal(str(precio_mayoreo))
        else:
            extra['precio_mayoreo'] = None

        serializer = self.get_serializer(
            producto, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        producto = serializer.save(**extra)

        tienda_id    = request.data.get('tienda_id')
        stock_actual = request.data.get('stock_actual')
        stock_minimo = request.data.get('stock_minimo')
        stock_maximo = request.data.get('stock_maximo')

        if tienda_id:
            if not Tienda.objects.filter(id=tienda_id, empresa=empresa).exists():
                return Response(
                    {"tienda_id": "La tienda no pertenece a esta empresa."},
                    status=status.HTTP_403_FORBIDDEN)

            defaults = {}
            antes = None
            if stock_actual is not None:
                defaults['stock_actual'] = Decimal(str(stock_actual))
                inv_previo = Inventario.objects.select_for_update().filter(
                    producto=producto, tienda_id=tienda_id).first()
                antes = inv_previo.stock_actual if inv_previo else Decimal("0")
            if stock_minimo is not None:
                defaults['stock_minimo'] = Decimal(str(stock_minimo))
            if stock_maximo is not None:
                defaults['stock_maximo'] = Decimal(str(stock_maximo))
            if defaults:
                Inventario.objects.update_or_create(
                    producto=producto, tienda_id=tienda_id, defaults=defaults)
            # Cambiar el stock desde "Editar" queda en el kardex:
            # - si sube, es una entrada por lo que se agregó (cuenta en
            #   "Entradas del mes" y en la lista de entradas);
            # - si baja, es un ajuste que deja el stock en el valor nuevo.
            nuevo = defaults.get('stock_actual')
            if antes is not None and nuevo != antes:
                if nuevo > antes:
                    MovimientoInventario.objects.create(
                        producto=producto, tienda_id=tienda_id,
                        empleado=request.user, tipo="entrada",
                        cantidad=nuevo - antes,
                        referencia_tipo="edicion",
                        observacion=(f"Agregado al editar el producto "
                                     f"(antes {_unidades(antes)}, ahora {_unidades(nuevo)})"),
                    )
                else:
                    MovimientoInventario.objects.create(
                        producto=producto, tienda_id=tienda_id,
                        empleado=request.user, tipo="ajuste",
                        cantidad=nuevo,
                        referencia_tipo="edicion",
                        observacion=f"Cambiado al editar el producto (antes {_unidades(antes)})",
                    )

        return Response(
            self.get_serializer(producto).data,
            status=status.HTTP_200_OK)

    def destroy(self, request, *args, **kwargs):
        producto = self.get_object()
        producto.activo = False
        producto.save(update_fields=["activo"])
        return Response(
            {"detail": f"Producto '{producto.nombre}' desactivado."},
            status=status.HTTP_200_OK)


# ── Reactivar producto ────────────────────────────────────
class ReactivarProductoView(APIView):
    permission_classes = [EsAdmin]

    def patch(self, request, pk):
        try:
            producto = Producto.objects.get(pk=pk) \
                if es_superadmin(request) \
                else Producto.objects.get(
                    pk=pk, empresa=get_empresa(request))
        except Producto.DoesNotExist:
            return Response(
                {"error": "Producto no encontrado."},
                status=status.HTTP_404_NOT_FOUND)

        if producto.activo:
            return Response(
                {"error": "El producto ya está activo."},
                status=status.HTTP_400_BAD_REQUEST)

        producto.activo = True
        producto.save(update_fields=["activo"])
        return Response({
            "detail": f"Producto '{producto.nombre}' reactivado.",
            "id":     producto.id,
            "nombre": producto.nombre,
            "activo": producto.activo,
        })


# ── Búsqueda POS ──────────────────────────────────────────
class BuscarProductoPOSView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        q         = request.query_params.get("q", "").strip()
        tienda_id = request.query_params.get("tienda_id")
        # ?codigo=1 → lo que se escaneó: SOLO el código exacto. Antes se
        # buscaba también por nombre y por precio, sin orden, y el POS
        # agregaba el primero: escanear podía meter otro producto.
        exacto    = request.query_params.get("codigo") in ("1", "true")

        if not q:
            return Response(
                {"error": "Ingresa un término de búsqueda."}, status=400)

        if exacto:
            filtro_q = Q(codigo_barras__iexact=q)
        else:
            filtro_q = Q(codigo_barras__iexact=q) | Q(nombre__icontains=q)
            try:
                precio = float(q.replace(",", "").replace(".", ""))
                filtro_q |= Q(precio_venta=precio)
            except ValueError:
                pass

        base = Producto.objects.select_related("empresa", "categoria").filter(filtro_q, activo=True)
        if not es_superadmin(request):
            base = base.filter(empresa=get_empresa(request))
        # El código exacto siempre primero; luego por nombre.
        productos = base.annotate(
            _exacto=Case(When(codigo_barras__iexact=q, then=Value(0)), default=Value(1),
                         output_field=IntegerField()),
        ).order_by("_exacto", "nombre")[:10 if not exacto else 30]

        data = []
        for p in productos:
            item = ProductoSimpleSerializer(
                p, context={"request": request}).data
            if tienda_id:
                filtro = {"producto": p, "tienda_id": tienda_id}
                if not es_superadmin(request):
                    filtro["tienda__empresa"] = get_empresa(request)
                inv = Inventario.objects.filter(**filtro).first()
                item["stock_actual"] = float(inv.stock_actual) if inv else 0
                item["alerta_stock"] = (
                    "agotado" if not inv or inv.stock_actual <= 0
                    else "bajo" if inv.stock_actual <= inv.stock_minimo
                    else "ok"
                )
            data.append(item)
        return Response(data)


# ── Inventario ────────────────────────────────────────────
class InventarioListView(generics.ListAPIView):
    serializer_class   = InventarioSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        qs = Inventario.objects.select_related(
            "producto", "producto__categoria", "tienda")
        qs = scope_qs(self.request, qs)

        tienda_id  = self.request.query_params.get("tienda_id")
        alerta     = self.request.query_params.get("alerta")
        activo     = self.request.query_params.get("activo", "true")
        categoria  = self.request.query_params.get("categoria")
        q          = self.request.query_params.get("q")
        precio_min = self.request.query_params.get("precio_min")
        precio_max = self.request.query_params.get("precio_max")
        # ?producto=<id> → el stock de un producto en cada tienda (para
        # preguntar de qué tienda ver el kardex).
        producto   = self.request.query_params.get("producto")

        if activo == "true":    qs = qs.filter(producto__activo=True)
        elif activo == "false": qs = qs.filter(producto__activo=False)
        if tienda_id:  qs = qs.filter(tienda_id=tienda_id)
        if producto and producto.isdigit():
            qs = qs.filter(producto_id=producto)
        if categoria:  qs = qs.filter(producto__categoria_id=categoria)
        if q:          qs = qs.filter(
            Q(producto__nombre__icontains=q) |
            Q(producto__codigo_barras__icontains=q) |
            Q(producto__categoria__nombre__icontains=q)
        )
        if precio_min: qs = qs.filter(producto__precio_venta__gte=precio_min)
        if precio_max: qs = qs.filter(producto__precio_venta__lte=precio_max)
        if alerta == "bajo":
            qs = qs.filter(
                stock_actual__lte=F("stock_minimo"),
                stock_actual__gt=0)
        elif alerta == "agotado":
            qs = qs.filter(stock_actual__lte=0)
        elif alerta == "con_averias":
            qs = qs.filter(stock_averias__gt=0)

        return qs


# ── Ajuste de inventario ──────────────────────────────────
def _error_unidades_enteras(producto, cantidad):
    """Los productos que se manejan por unidad no se parten: 2,5 aretes no
    existen y dejarían un stock que ninguna venta puede llevar a cero.
    Si algún día hay productos por peso o por metro (otra unidad_medida),
    esos sí aceptan decimales."""
    if (producto.unidad_medida or "unidad") == "unidad" and cantidad != int(cantidad):
        return "Solo unidades enteras: este producto se maneja por unidad."
    return None


def _unidades(n):
    """Decimal('24.00') → '24 unidades'; Decimal('1') → '1 unidad'."""
    v = int(n) if n == int(n) else float(n)
    return f"{v} unidad" if v == 1 else f"{v} unidades"


class AjustarInventarioView(APIView):
    permission_classes = [EsAdminOSupervisor]

    @transaction.atomic
    def post(self, request, producto_id, tienda_id):
        serializer = AjusteInventarioSerializer(data=request.data)
        if not serializer.is_valid():
            # Un solo mensaje legible: "La cantidad debe ser mayor a cero."
            msgs = [str(m) for v in serializer.errors.values()
                    for m in (v if isinstance(v, list) else [v])]
            return Response({"error": " ".join(msgs) or "Datos inválidos."},
                            status=400)

        try:
            filtro = {"producto_id": producto_id, "tienda_id": tienda_id}
            if not es_superadmin(request):
                filtro["tienda__empresa"] = get_empresa(request)
            inv = Inventario.objects.select_for_update().get(**filtro)
        except Inventario.DoesNotExist:
            return Response(
                {"error": "Producto no existe en esta tienda."}, status=404)

        tipo        = serializer.validated_data["tipo"]
        cantidad    = serializer.validated_data["cantidad"]
        observacion = serializer.validated_data.get("observacion", "")

        error = _error_unidades_enteras(inv.producto, cantidad)
        if error:
            return Response({"error": error}, status=400)

        if tipo == "entrada":
            inv.stock_actual += cantidad
        elif tipo == "salida":
            if inv.stock_actual < cantidad:
                return Response(
                    {"error": f"Solo hay {_unidades(inv.stock_actual)} en esta tienda."},
                    status=400)
            inv.stock_actual -= cantidad
        elif tipo == "ajuste":
            if inv.stock_actual == cantidad:
                return Response(
                    {"error": f"El stock ya está en {_unidades(cantidad)}: no hay nada que ajustar."},
                    status=400)
            inv.stock_actual = cantidad
        elif tipo == "averia":
            if inv.stock_actual < cantidad:
                return Response(
                    {"error": f"Solo hay {_unidades(inv.stock_actual)} en esta tienda "
                              f"para pasar a averías."},
                    status=400)
            inv.stock_actual  -= cantidad
            inv.stock_averias += cantidad

        inv.save()

        tipo_mov = "dano" if tipo == "averia" else tipo
        MovimientoInventario.objects.create(
            producto_id=producto_id, tienda_id=tienda_id,
            empleado=request.user,
            tipo=tipo_mov, cantidad=cantidad,
            referencia_tipo="manual", observacion=observacion,
        )

        return Response({
            "detail":        "Stock actualizado correctamente.",
            "stock_actual":  float(inv.stock_actual),
            "stock_averias": float(inv.stock_averias),
            "tipo":          tipo,
        })


# ── Movimientos de producto ───────────────────────────────
class MovimientosProductoView(generics.ListAPIView):
    serializer_class   = MovimientoInventarioSerializer
    permission_classes = [EsAdminOSupervisor]

    def get_queryset(self):
        filtro = {
            "producto_id": self.kwargs["producto_id"],
            "tienda_id":   self.kwargs["tienda_id"],
        }
        if not es_superadmin(self.request):
            filtro["tienda__empresa"] = get_empresa(self.request)
        return MovimientoInventario.objects.filter(
            **filtro
        ).select_related("producto", "empleado").order_by("-created_at")


# ── Top productos ─────────────────────────────────────────
class TopProductosView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        tienda_id = request.query_params.get('tienda_id')
        fecha_ini = request.query_params.get('fecha_ini')
        fecha_fin = request.query_params.get('fecha_fin')
        limite    = int(request.query_params.get('limite', 20))

        qs = scope_qs(
            request,
            DetalleVenta.objects.filter(venta__estado='completada'),
            campo_empresa="venta__tienda__empresa",
        )

        if request.user.rol == 'cajero':
            qs = qs.filter(venta__tienda_id=request.user.tienda_id)
        elif tienda_id:
            qs = qs.filter(venta__tienda_id=tienda_id)

        if fecha_ini: qs = qs.filter(venta__created_at__date__gte=fecha_ini)
        if fecha_fin: qs = qs.filter(venta__created_at__date__lte=fecha_fin)

        resultado = (
            qs.values('producto__nombre', 'producto__categoria__nombre')
            .annotate(
                total_vendido  = Sum('cantidad'),
                total_ingresos = Sum('subtotal'),
            )
            .order_by('-total_ingresos')[:limite]
        )

        return Response([
            {
                'producto':       r['producto__nombre']            or 'Sin nombre',
                'categoria':      r['producto__categoria__nombre'] or 'Sin categoría',
                'total_vendido':  float(r['total_vendido']  or 0),
                'total_ingresos': float(r['total_ingresos'] or 0),
            }
            for r in resultado
        ])


# ── Importar productos desde Excel (batch) ────────────────
_ETIQUETAS_IMPORT = {
    "nombre":         "Nombre",
    "precio_venta":   "Precio de venta",
    "precio_compra":  "Precio de compra",
    "precio_mayoreo": "Precio mayorista",
    "stock_actual":   "Stock",
    "stock_minimo":   "Stock mínimo",
    "stock_maximo":   "Stock máximo",
    "codigo_barras":  "Código de barras",
}


def _error_legible(errores):
    """{'precio_venta': ['No puede ser negativo.']} → 'Precio de venta: no puede ser negativo.'"""
    partes = []
    for campo, msgs in errores.items():
        etiqueta = _ETIQUETAS_IMPORT.get(campo, campo)
        texto = " ".join(str(m) for m in (msgs if isinstance(msgs, list) else [msgs]))
        partes.append(f"{etiqueta}: {texto[:1].lower()}{texto[1:]}")
    return " · ".join(partes)


class ImportarProductosView(APIView):
    permission_classes = [EsAdminOSupervisor]

    _COLUMN_MAP = {
        "nombre":           "nombre",
        "descripcion":      "descripcion",
        "descripción":      "descripcion",
        "codigo_barras":    "codigo_barras",
        "codigo de barras": "codigo_barras",
        "codigo barras":    "codigo_barras",
        "codigo":           "codigo_barras",
        "categoria":        "categoria_nombre",
        "categoría":        "categoria_nombre",
        "categoria_nombre": "categoria_nombre",
        "precio_venta":     "precio_venta",
        "precio venta":     "precio_venta",
        "precio de venta":  "precio_venta",
        "precio_compra":    "precio_compra",
        "precio compra":    "precio_compra",
        "precio de compra": "precio_compra",
        "precio_mayoreo":   "precio_mayoreo",
        "precio mayoreo":   "precio_mayoreo",
        "stock_actual":     "stock_actual",
        "stock actual":     "stock_actual",
        "stock":            "stock_actual",
        "existencia":       "stock_actual",
        "stock_minimo":     "stock_minimo",
        "stock mínimo":     "stock_minimo",
        "stock minimo":     "stock_minimo",
        "stock_maximo":         "stock_maximo",
        "stock máximo":         "stock_maximo",
        "stock maximo":         "stock_maximo",
        "nombre del producto":  "nombre",
        "nombre producto":      "nombre",
        "product name":         "nombre",
    }

    @staticmethod
    def _norm_header(h):
        import unicodedata
        s = str(h).strip().lower() if h is not None else ""
        # Quita acentos para que "mínimo"=="minimo", "máximo"=="maximo", etc.
        s = unicodedata.normalize("NFKD", s)
        return "".join(c for c in s if not unicodedata.combining(c))

    def _parsear_excel(self, archivo):
        import openpyxl
        try:
            wb = openpyxl.load_workbook(archivo, read_only=True, data_only=True)
            ws = wb.active
            filas = list(ws.iter_rows(values_only=True))
        except Exception as e:
            raise ValueError(f"No se pudo leer el archivo Excel: {e}")

        if not filas:
            raise ValueError("El archivo Excel está vacío.")

        # Buscar la fila de cabecera en las primeras 6 filas
        # (el Excel exportado tiene 2 filas de metadata antes de los encabezados)
        header_row_idx = 0
        field_indices  = {}
        for attempt in range(min(6, len(filas))):
            raw_headers = [
                self._norm_header(h)
                for h in filas[attempt]
            ]
            indices = {}
            for idx, h in enumerate(raw_headers):
                campo = self._COLUMN_MAP.get(h)
                if campo and campo not in indices:
                    indices[campo] = idx
            if "nombre" in indices:
                header_row_idx = attempt
                field_indices  = indices
                break

        if "nombre" not in field_indices:
            cols = ", ".join(
                str(h).strip().lower()
                for h in filas[0] if h is not None
            )
            raise ValueError(
                f"Columna 'nombre' no encontrada. "
                f"Columnas detectadas: {cols or '(ninguna)'}"
            )

        productos = []
        for fila in filas[header_row_idx + 1:]:
            if all(v is None or str(v).strip() == "" for v in fila):
                continue
            item = {}
            for campo, idx in field_indices.items():
                valor = fila[idx] if idx < len(fila) else None
                if valor is not None and str(valor).strip() != "":
                    item[campo] = valor
            productos.append(item)

        return productos

    def post(self, request):
        if es_superadmin(request):
            empresa_id = request.data.get("empresa")
            if not empresa_id:
                return Response(
                    {"detail": "El superadmin debe especificar una empresa."},
                    status=status.HTTP_400_BAD_REQUEST)
            try:
                empresa = Empresa.objects.get(id=empresa_id)
            except Empresa.DoesNotExist:
                return Response(
                    {"detail": "Empresa no encontrada."},
                    status=status.HTTP_404_NOT_FOUND)
        else:
            empresa = get_empresa(request)

        tienda_id = request.data.get("tienda_id")
        tienda    = None
        if tienda_id:
            try:
                tienda = Tienda.objects.get(id=tienda_id, empresa=empresa)
            except Tienda.DoesNotExist:
                return Response(
                    {"detail": "La tienda no pertenece a esta empresa."},
                    status=status.HTTP_400_BAD_REQUEST)

        archivo = request.FILES.get("archivo")
        if archivo:
            nombre_archivo = archivo.name.lower()
            if not (nombre_archivo.endswith(".xlsx") or nombre_archivo.endswith(".xls")):
                return Response(
                    {"detail": "Solo se aceptan archivos .xlsx o .xls."},
                    status=status.HTTP_400_BAD_REQUEST)
            try:
                productos_data = self._parsear_excel(archivo)
            except ValueError as e:
                return Response(
                    {"detail": str(e)},
                    status=status.HTTP_400_BAD_REQUEST)
        else:
            productos_data = request.data.get("productos", [])

        if not isinstance(productos_data, list) or len(productos_data) == 0:
            return Response(
                {"detail": "Sin datos: envía un archivo Excel (.xlsx) "
                           "o el campo 'productos' como lista no vacía."},
                status=status.HTTP_400_BAD_REQUEST)

        creados    = 0
        fallidos   = 0
        resultados = []

        for i, item in enumerate(productos_data):
            fila = i + 2

            ser = ImportarProductoItemSerializer(data=item)
            if not ser.is_valid():
                fallidos += 1
                resultados.append({
                    "fila":    fila,
                    "nombre":  item.get("nombre", "(vacío)"),
                    "success": False,
                    "error":   _error_legible(ser.errors),
                })
                continue

            d = ser.validated_data
            try:
                with transaction.atomic():
                    categoria = _resolver_categoria(
                        d.get("categoria_nombre", ""), empresa)

                    codigo = (d.get("codigo_barras") or "").strip() or None
                    if not codigo:
                        codigo = generar_codigo_barras_interno()

                    precio_mayoreo = d.get("precio_mayoreo")

                    producto = Producto.objects.create(
                        empresa         = empresa,
                        categoria       = categoria,
                        nombre          = d["nombre"],
                        descripcion     = d.get("descripcion", ""),
                        codigo_barras   = codigo,
                        precio_compra   = d.get("precio_compra", 0),
                        precio_venta    = d.get("precio_venta",  0),
                        precio_mayoreo  = precio_mayoreo,
                        unidad_medida   = "unidad",
                        aplica_impuesto = False,
                    )

                    if tienda:
                        inv_defaults = {
                            "stock_actual": d.get("stock_actual", 0),
                            "stock_minimo": d.get("stock_minimo", 0),
                        }
                        if d.get("stock_maximo") is not None:
                            inv_defaults["stock_maximo"] = d["stock_maximo"]
                        Inventario.objects.update_or_create(
                            producto = producto,
                            tienda   = tienda,
                            defaults = inv_defaults,
                        )
                        _registrar_stock_inicial(
                            producto, tienda.id, d.get("stock_actual", 0),
                            request.user, "importacion",
                            "Stock inicial al importar desde Excel")

                creados += 1
                resultados.append({
                    "fila":    fila,
                    "nombre":  d["nombre"],
                    "success": True,
                    "id":      producto.id,
                })

            except Exception as e:
                fallidos += 1
                msg = str(e)
                if "unique" in msg.lower():
                    msg = f"Código de barras '{codigo}' ya existe."
                resultados.append({
                    "fila":    fila,
                    "nombre":  d["nombre"],
                    "success": False,
                    "error":   msg,
                })

        return Response({
            "creados":    creados,
            "fallidos":   fallidos,
            "total":      len(productos_data),
            "resultados": resultados,
        }, status=status.HTTP_207_MULTI_STATUS)


# ── Dashboard KPIs de inventario ──────────────────────────
class DashboardInventarioView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        inicio_mes = timezone.localtime().replace(
            day=1, hour=0, minute=0, second=0, microsecond=0)

        tienda_id = request.query_params.get("tienda_id")

        inv_qs, mov_qs = scope_qs(
            request,
            Inventario.objects.select_related("producto", "tienda"),
            MovimientoInventario.objects.all(),
            tienda_id=tienda_id,
        )
        inv_qs = inv_qs.filter(producto__activo=True)

        total_valor = inv_qs.aggregate(
            valor=Sum(F("stock_actual") * F("producto__precio_venta"))
        )["valor"] or 0

        alertas_bajo = inv_qs.filter(
            stock_actual__lte=F("stock_minimo"),
            stock_actual__gt=0,
        ).count()

        alertas_criticas = inv_qs.filter(stock_actual__lte=0).count()

        mov_mes      = mov_qs.filter(created_at__gte=inicio_mes)
        ingresos_mes = mov_mes.filter(
            tipo="entrada"
        ).exclude(
            referencia_tipo="recuperacion_averia"
        ).aggregate(total=Sum("cantidad"))["total"] or 0

        # Solo movimientos de avería inicial (excluir descarte para no contar doble)
        averias_qs = mov_mes.filter(tipo="dano").exclude(
            referencia_tipo="descarte_averia"
        )
        perdidas_brutas = averias_qs.select_related("producto").aggregate(
            valor=Sum(F("cantidad") * F("producto__precio_compra"))
        )["valor"] or 0
        perdidas_cantidad = averias_qs.aggregate(
            total=Sum("cantidad")
        )["total"] or 0

        recuperado = mov_mes.filter(
            referencia_tipo="recuperacion_averia"
        ).select_related("producto").aggregate(
            valor=Sum(F("cantidad") * F("producto__precio_compra"))
        )["valor"] or 0

        perdidas_valor = max(0.0, float(perdidas_brutas) - float(recuperado))

        prod_qs      = scope_qs(request, Producto.objects.all(), campo_empresa="empresa")
        productos_mes = prod_qs.filter(
            created_at__gte=inicio_mes, activo=True
        ).count()

        return Response({
            "total_valor_inventario":    float(total_valor),
            "alertas_stock_bajo":        alertas_bajo,
            "alertas_criticas":          alertas_criticas,
            "ingresos_mes_unidades":     float(ingresos_mes),
            "productos_registrados_mes": productos_mes,
            "perdidas_mes_valor":        float(perdidas_valor),
            "perdidas_mes_cantidad":     int(perdidas_cantidad),
        })


# ── Feed global de movimientos recientes ─────────────────
class MovimientosRecientesView(generics.ListAPIView):
    serializer_class   = MovimientoInventarioSerializer
    permission_classes = [EsAdminSupervisorOCajero]

    def get_queryset(self):
        qs = MovimientoInventario.objects.select_related(
            "producto", "tienda", "empleado"
        )
        qs = scope_qs(self.request, qs)

        tienda_id = self.request.query_params.get("tienda_id")
        tipo      = self.request.query_params.get("tipo")
        limite    = int(self.request.query_params.get("limite", 20))

        # Cajero solo ve los movimientos de su propia tienda
        if self.request.user.rol == "cajero":
            qs = qs.filter(tienda_id=self.request.user.tienda_id)
        elif tienda_id:
            qs = qs.filter(tienda_id=tienda_id)

        if tipo: qs = qs.filter(tipo=tipo)

        return qs.order_by("-created_at")[:limite]


# ── Averías ───────────────────────────────────────────────
class AveriasView(generics.ListAPIView):
    serializer_class   = InventarioSerializer
    permission_classes = [EsAdminOSupervisor]

    def get_queryset(self):
        qs = Inventario.objects.select_related(
            "producto", "producto__categoria", "tienda"
        ).filter(stock_averias__gt=0, producto__activo=True)
        qs = scope_qs(self.request, qs)

        tienda_id = self.request.query_params.get("tienda_id")
        if tienda_id:
            qs = qs.filter(tienda_id=tienda_id)
        return qs.order_by("-stock_averias")


class RecuperarAveriaView(APIView):
    permission_classes = [EsAdminOSupervisor]

    @transaction.atomic
    def post(self, request, producto_id, tienda_id):
        accion   = request.data.get("accion")
        cantidad = request.data.get("cantidad")

        if accion not in ("recuperar", "descartar"):
            return Response(
                {"error": "accion debe ser 'recuperar' o 'descartar'."},
                status=status.HTTP_400_BAD_REQUEST)
        try:
            cantidad = Decimal(str(cantidad))
            if not cantidad.is_finite() or cantidad <= 0:
                raise ValueError()
        except Exception:  # "abc" lanza InvalidOperation, no ValueError
            return Response(
                {"error": "Cantidad inválida."}, status=status.HTTP_400_BAD_REQUEST)

        filtro = {"producto_id": producto_id, "tienda_id": tienda_id}
        if not es_superadmin(request):
            filtro["tienda__empresa"] = get_empresa(request)

        try:
            inv = Inventario.objects.select_for_update().get(**filtro)
        except Inventario.DoesNotExist:
            return Response(
                {"error": "Producto no encontrado en esta tienda."},
                status=status.HTTP_404_NOT_FOUND)

        error = _error_unidades_enteras(inv.producto, cantidad)
        if error:
            return Response({"error": error}, status=status.HTTP_400_BAD_REQUEST)

        if cantidad > inv.stock_averias:
            return Response(
                {"error": f"Solo hay {_unidades(max(inv.stock_averias, 0))} en averías."},
                status=status.HTTP_400_BAD_REQUEST)

        inv.stock_averias -= cantidad
        if accion == "recuperar":
            inv.stock_actual += cantidad
        inv.save(update_fields=["stock_averias", "stock_actual"])

        MovimientoInventario.objects.create(
            producto_id=producto_id, tienda_id=tienda_id,
            empleado=request.user,
            tipo="entrada" if accion == "recuperar" else "dano",
            cantidad=cantidad,
            referencia_tipo=(
                "recuperacion_averia" if accion == "recuperar"
                else "descarte_averia"),
            observacion=(
                f"Recuperado de averías → stock normal"
                if accion == "recuperar"
                else "Descartado de averías (baja definitiva)"),
        )

        return Response({
            "detail": (
                "Unidades recuperadas al stock normal."
                if accion == "recuperar"
                else "Unidades dadas de baja definitivamente."),
            "stock_actual":  float(inv.stock_actual),
            "stock_averias": float(inv.stock_averias),
        })


def _xlsx_safe(val):
    """Evita formula injection en xlsx: prefija apostrofe a strings que empiezan con =+-@."""
    if isinstance(val, str) and val and val[0] in ('=', '+', '-', '@'):
        return "'" + val
    return val


# ── Exportar inventario a Excel ───────────────────────────
class ExportarInventarioView(APIView):
    permission_classes = [EsAdminOSupervisor]

    def get(self, request):
        import openpyxl
        from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
        from openpyxl.utils import get_column_letter

        qs = Inventario.objects.select_related(
            "producto", "producto__categoria", "tienda", "tienda__empresa"
        )
        qs = scope_qs(request, qs)

        tienda_id = request.query_params.get("tienda_id")
        alerta    = request.query_params.get("alerta")
        activo    = request.query_params.get("activo", "true")
        categoria_id = request.query_params.get("categoria")
        if categoria_id and not categoria_id.isdigit():
            return Response({"error": "Categoría inválida."},
                            status=status.HTTP_400_BAD_REQUEST)

        # ?hojas=averias,danos,ajustes → hojas extra además de Inventario,
        # que siempre va. Sin el parámetro salen todas, como antes.
        HOJAS_EXTRA = {"averias", "danos", "ajustes", "llegadas"}
        hojas_param = request.query_params.get("hojas")
        if hojas_param is None:
            hojas = set(HOJAS_EXTRA)
        else:
            hojas = {h.strip() for h in hojas_param.split(",") if h.strip()}
            hojas.discard("inventario")
            invalidas = hojas - HOJAS_EXTRA
            if invalidas:
                return Response(
                    {"error": f"Hoja desconocida: {', '.join(sorted(invalidas))}."},
                    status=status.HTTP_400_BAD_REQUEST)

        if activo == "true":
            qs = qs.filter(producto__activo=True)
        elif activo == "false":
            qs = qs.filter(producto__activo=False)
        if tienda_id:
            qs = qs.filter(tienda_id=tienda_id)
        if categoria_id:
            qs = qs.filter(producto__categoria_id=categoria_id)

        def _movs(*q, **filtro):
            """Movimientos de las hojas de historial y ajustes, con los
            mismos filtros de tienda, empresa y categoría."""
            m = MovimientoInventario.objects.filter(*q, **filtro).select_related(
                "producto", "tienda", "empleado")
            if not es_superadmin(request):
                m = m.filter(tienda__empresa=get_empresa(request))
            if tienda_id:
                m = m.filter(tienda_id=tienda_id)
            if categoria_id:
                m = m.filter(producto__categoria_id=categoria_id)
            return m

        # Lo que llegó: productos nuevos (uno por uno, importados o de la
        # plantilla), compras recibidas y entradas manuales «Llegó mercancía».
        # No es un ajuste: es mercancía que entró.
        LLEGO_MANUAL = Q(referencia_tipo="manual", tipo="entrada", observacion__startswith="Llegó mercancía")
        LLEGADAS = Q(tipo="entrada", referencia_tipo__in=LLEGADA_REFS) | LLEGO_MANUAL

        def _ajustes_qs():
            return _movs(referencia_tipo__in=["manual", "transferencia"]).exclude(LLEGO_MANUAL)

        # ?conteo=1 → cuántos productos entrarían en el Excel con cada
        # opción, con los mismos filtros. La hoja de exportar del celular
        # lo muestra antes de descargar, así el número coincide siempre.
        if request.query_params.get("conteo") in ("1", "true"):
            valor = Sum(F("stock_actual") * F("producto__precio_venta"))
            grupos = {
                "todos":   qs,
                "bajo":    qs.filter(stock_actual__lte=F("stock_minimo"),
                                     stock_actual__gt=0),
                "agotado": qs.filter(stock_actual__lte=0),
            }
            datos = {
                k: {
                    "productos": g.count(),
                    "valor":     float(g.aggregate(v=valor)["v"] or 0),
                    # la hoja Averías sale de estos mismos productos
                    "averias":   g.filter(stock_averias__gt=0).count(),
                }
                for k, g in grupos.items()
            }
            # Registros de cada hoja extra (las de movimientos solo salen
            # si tienen algo; el Excel toma como máximo 500).
            datos["hojas"] = {
                "danos":   min(_movs(tipo="dano").count(), 500),
                "ajustes": min(_ajustes_qs().count(), 500),
                "llegadas": min(_movs(LLEGADAS).count(), 500),
            }
            return Response(datos)

        if alerta == "bajo":
            qs = qs.filter(
                stock_actual__lte=F("stock_minimo"), stock_actual__gt=0)
        elif alerta == "agotado":
            qs = qs.filter(stock_actual__lte=0)

        inventarios = list(qs.order_by("tienda__nombre", "producto__nombre")[:5000])

        if not es_superadmin(request):
            empresa_nombre = get_empresa(request).nombre
        elif inventarios:
            empresa_nombre = inventarios[0].tienda.empresa.nombre \
                if inventarios[0].tienda.empresa else "Todas las empresas"
        else:
            empresa_nombre = "Todas las empresas"

        if tienda_id and inventarios:
            tienda_label = inventarios[0].tienda.nombre
        elif tienda_id:
            tienda_label = f"Tienda #{tienda_id}"
        else:
            tienda_label = "Todas las tiendas"

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Inventario"

        C_AZUL_OSCURO = "1E3A5F"
        C_AZUL_MEDIO  = "2E86AB"
        C_FILA_PAR    = "EBF5FB"
        C_AGOTADO     = "FADBD8"
        C_BAJO        = "FEF9E7"
        C_TOTAL       = "D5D8DC"
        C_OK          = "D5F5E3"

        def fill(color):
            return PatternFill("solid", fgColor=color)

        def border():
            thin = Side(style="thin", color="BFBFBF")
            return Border(left=thin, right=thin, top=thin, bottom=thin)

        f_titulo   = Font(name="Calibri", bold=True, size=16, color="FFFFFF")
        f_sub      = Font(name="Calibri", bold=True, size=11, color="FFFFFF")
        f_header   = Font(name="Calibri", bold=True, size=10, color="FFFFFF")
        f_normal   = Font(name="Calibri", size=10)
        f_bold     = Font(name="Calibri", bold=True, size=10)
        f_rojo     = Font(name="Calibri", bold=True, size=10, color="C0392B")
        f_amarillo = Font(name="Calibri", bold=True, size=10, color="9A7D0A")
        f_verde    = Font(name="Calibri", bold=True, size=10, color="1E8449")

        ac = Alignment(horizontal="center", vertical="center", wrap_text=True)
        al = Alignment(horizontal="left",   vertical="center")
        ar = Alignment(horizontal="right",  vertical="center")

        COLUMNAS = [
            ("#",                     5,  "center"),
            ("Código de Barras",     18,  "left"),
            ("Nombre del Producto",  35,  "left"),
            ("Categoría",            20,  "left"),
            ("Precio Compra",        15,  "right"),
            ("Precio Venta",         14,  "right"),
            ("Precio Mayoreo",       14,  "right"),
            ("Stock Actual",         13,  "right"),
            ("Stock Mínimo",         13,  "right"),
            ("Stock Máximo",         13,  "right"),
            ("Valor Inventario",     18,  "right"),
            ("Estado",               12,  "center"),
            ("Tienda",               20,  "left"),
            ("Última Actualización", 20,  "center"),
        ]
        N = len(COLUMNAS)
        ultima_col = get_column_letter(N)
        now = timezone.localtime()

        ws.row_dimensions[1].height = 32
        ws.merge_cells(f"A1:{ultima_col}1")
        c = ws["A1"]
        c.value     = f"REPORTE DE INVENTARIO  —  {empresa_nombre.upper()}"
        c.font      = f_titulo
        c.fill      = fill(C_AZUL_OSCURO)
        c.alignment = ac

        ws.row_dimensions[2].height = 20
        ws.merge_cells(f"A2:{ultima_col}2")
        c = ws["A2"]
        # Qué filtro se usó, para que un Excel de "solo agotados" no se
        # confunda con el inventario completo.
        filtros_txt = []
        if alerta == "bajo":
            filtros_txt.append("Solo stock bajo")
        elif alerta == "agotado":
            filtros_txt.append("Solo agotados")
        if categoria_id:
            cat = inventarios[0].producto.categoria if inventarios else None
            filtros_txt.append(f"Categoría: {cat.nombre if cat else '—'}")
        if activo == "false":
            filtros_txt.append("Productos inactivos")
        elif activo not in ("true", "false"):
            filtros_txt.append("Activos e inactivos")
        c.value     = (
            f"Generado: {now.strftime('%d/%m/%Y %H:%M')}  |  "
            f"{tienda_label}  |  "
            + "".join(f"{t}  |  " for t in filtros_txt)
            + f"Registros: {len(inventarios)}"
        )
        c.font      = f_sub
        c.fill      = fill(C_AZUL_MEDIO)
        c.alignment = ac

        ws.row_dimensions[3].height = 22
        for i, (nombre, ancho, _) in enumerate(COLUMNAS, start=1):
            col_letra = get_column_letter(i)
            ws.column_dimensions[col_letra].width = ancho
            c = ws.cell(row=3, column=i, value=nombre)
            c.font      = f_header
            c.fill      = fill(C_AZUL_OSCURO)
            c.alignment = ac
            c.border    = border()

        total_valor = 0.0

        for num, inv in enumerate(inventarios, start=1):
            fila = num + 3
            ws.row_dimensions[fila].height = 16

            stock      = float(inv.stock_actual)
            stock_min  = float(inv.stock_minimo)
            stock_max  = float(inv.stock_maximo)
            p_compra   = float(inv.producto.precio_compra)
            p_venta    = float(inv.producto.precio_venta)
            p_mayoreo  = float(inv.producto.precio_mayoreo) \
                         if inv.producto.precio_mayoreo else None
            valor      = stock * p_venta
            total_valor += valor

            if stock <= 0:
                estado       = "Agotado"
                fill_fila    = fill(C_AGOTADO)
                font_estado  = f_rojo
            elif stock <= stock_min:
                estado       = "Stock Bajo"
                fill_fila    = fill(C_BAJO)
                font_estado  = f_amarillo
            else:
                estado       = "OK"
                fill_fila    = fill(C_FILA_PAR) if num % 2 == 0 else None
                font_estado  = f_verde

            categoria   = inv.producto.categoria.nombre \
                          if inv.producto.categoria else "Sin categoría"
            actualizado = timezone.localtime(inv.updated_at).strftime("%d/%m/%Y %H:%M") \
                          if inv.updated_at else ""

            celdas = [
                (num,                              "center", f_normal,   None),
                (inv.producto.codigo_barras or "", "left",   f_normal,   None),
                (inv.producto.nombre,              "left",   f_bold,     None),
                (categoria,                        "left",   f_normal,   None),
                (p_compra,                         "right",  f_normal,   "#,##0.00"),
                (p_venta,                          "right",  f_normal,   "#,##0.00"),
                (p_mayoreo if p_mayoreo else "",   "right",  f_normal,   "#,##0.00" if p_mayoreo else None),
                (stock,                            "right",  f_normal,   "#,##0.00"),
                (stock_min,                        "right",  f_normal,   "#,##0.00"),
                (stock_max,                        "right",  f_normal,   "#,##0.00"),
                (valor,                            "right",  f_bold,     "#,##0.00"),
                (estado,                           "center", font_estado, None),
                (inv.tienda.nombre,                "left",   f_normal,   None),
                (actualizado,                      "center", f_normal,   None),
            ]

            for col_idx, (valor_celda, alin, fuente, fmt) in enumerate(celdas, start=1):
                c = ws.cell(row=fila, column=col_idx, value=_xlsx_safe(valor_celda))
                c.font   = fuente
                c.border = border()
                c.alignment = (
                    ac if alin == "center" else
                    ar if alin == "right"  else al
                )
                if fill_fila and col_idx != 12:
                    c.fill = fill_fila
                elif col_idx == 12:
                    if estado == "Agotado":
                        c.fill = fill(C_AGOTADO)
                    elif estado == "Stock Bajo":
                        c.fill = fill(C_BAJO)
                    elif fill_fila:
                        c.fill = fill_fila
                if fmt:
                    c.number_format = fmt

        fila_total = len(inventarios) + 4
        ws.row_dimensions[fila_total].height = 20
        ws.merge_cells(f"A{fila_total}:J{fila_total}")
        c = ws.cell(row=fila_total, column=1, value="VALOR TOTAL DEL INVENTARIO")
        c.font      = f_bold
        c.fill      = fill(C_TOTAL)
        c.alignment = ar
        c.border    = border()

        c = ws.cell(row=fila_total, column=11, value=total_valor)
        c.font          = f_bold
        c.fill          = fill(C_TOTAL)
        c.alignment     = ar
        c.number_format = "#,##0.00"
        c.border        = border()

        for col_idx in range(12, N + 1):
            c = ws.cell(row=fila_total, column=col_idx, value="")
            c.fill   = fill(C_TOTAL)
            c.border = border()

        ws.freeze_panes = "A4"

        # ── Hoja 2: Averías ───────────────────────────────────
        ws2 = wb.create_sheet(title="Averías")

        COL_AV = [
            ("#",                    5,  "center"),
            ("Código de Barras",    18,  "left"),
            ("Nombre del Producto", 35,  "left"),
            ("Categoría",           18,  "left"),
            ("Tienda",              20,  "left"),
            ("Unidades Dañadas",    16,  "right"),
            ("Precio Compra",       14,  "right"),
            ("Valor Pérdida",       16,  "right"),
        ]
        N2        = len(COL_AV)
        ultima2   = get_column_letter(N2)
        C_ROJO    = "B03A2E"
        C_ROJO_L  = "FADBD8"
        C_ROJO_M  = "E74C3C"

        ws2.row_dimensions[1].height = 32
        ws2.merge_cells(f"A1:{ultima2}1")
        c = ws2["A1"]
        c.value     = f"REPORTE DE AVERÍAS  —  {empresa_nombre.upper()}"
        c.font      = Font(name="Calibri", bold=True, size=16, color="FFFFFF")
        c.fill      = PatternFill("solid", fgColor=C_ROJO)
        c.alignment = ac

        ws2.row_dimensions[2].height = 20
        ws2.merge_cells(f"A2:{ultima2}2")
        c = ws2["A2"]
        c.value     = (
            f"Generado: {now.strftime('%d/%m/%Y %H:%M')}  |  "
            f"{tienda_label}  |  Solo productos con stock dañado"
        )
        c.font      = Font(name="Calibri", bold=True, size=11, color="FFFFFF")
        c.fill      = PatternFill("solid", fgColor=C_ROJO_M)
        c.alignment = ac

        ws2.row_dimensions[3].height = 22
        for i, (nombre_col, ancho, _) in enumerate(COL_AV, start=1):
            col_letra = get_column_letter(i)
            ws2.column_dimensions[col_letra].width = ancho
            c = ws2.cell(row=3, column=i, value=nombre_col)
            c.font      = Font(name="Calibri", bold=True, size=10, color="FFFFFF")
            c.fill      = PatternFill("solid", fgColor=C_ROJO)
            c.alignment = ac
            c.border    = border()

        averias = [inv for inv in inventarios if float(inv.stock_averias) > 0]
        total_perdida = 0.0

        for num, inv in enumerate(averias, start=1):
            fila2 = num + 3
            ws2.row_dimensions[fila2].height = 16
            unidades  = float(inv.stock_averias)
            p_compra  = float(inv.producto.precio_compra)
            perdida   = unidades * p_compra
            total_perdida += perdida
            categoria = inv.producto.categoria.nombre \
                        if inv.producto.categoria else "Sin categoría"
            fondo = PatternFill("solid", fgColor=C_ROJO_L) if num % 2 == 0 else None

            celdas2 = [
                (num,                              "center", f_normal,  None),
                (inv.producto.codigo_barras or "", "left",   f_normal,  None),
                (inv.producto.nombre,              "left",   f_bold,    None),
                (categoria,                        "left",   f_normal,  None),
                (inv.tienda.nombre,                "left",   f_normal,  None),
                (unidades,                         "right",  f_rojo,    "#,##0.00"),
                (p_compra,                         "right",  f_normal,  "#,##0.00"),
                (perdida,                          "right",  f_rojo,    "#,##0.00"),
            ]
            for col_idx, (val_c, alin, fuente, fmt) in enumerate(celdas2, start=1):
                c = ws2.cell(row=fila2, column=col_idx, value=_xlsx_safe(val_c))
                c.font      = fuente
                c.border    = border()
                c.alignment = (
                    ac if alin == "center" else
                    ar if alin == "right"  else al
                )
                if fondo:
                    c.fill = fondo
                if fmt:
                    c.number_format = fmt

        if not averias:
            fila_vacia = 4
            ws2.merge_cells(f"A{fila_vacia}:{ultima2}{fila_vacia}")
            c = ws2.cell(row=fila_vacia, column=1, value="No hay productos con averías registradas.")
            c.font      = Font(name="Calibri", size=11, color="1E8449")
            c.alignment = ac
        else:
            fila_tot2 = len(averias) + 4
            ws2.row_dimensions[fila_tot2].height = 20
            ws2.merge_cells(f"A{fila_tot2}:G{fila_tot2}")
            c = ws2.cell(row=fila_tot2, column=1, value="VALOR TOTAL DE PÉRDIDAS POR AVERÍAS")
            c.font      = Font(name="Calibri", bold=True, size=10)
            c.fill      = PatternFill("solid", fgColor=C_TOTAL)
            c.alignment = ar
            c.border    = border()
            c = ws2.cell(row=fila_tot2, column=8, value=total_perdida)
            c.font          = Font(name="Calibri", bold=True, size=10, color=C_ROJO)
            c.fill          = PatternFill("solid", fgColor=C_TOTAL)
            c.alignment     = ar
            c.number_format = "#,##0.00"
            c.border        = border()

        ws2.freeze_panes = "A4"

        # ── Hoja 3: Historial de movimientos de daño ─────────
        mov_qs = _movs(tipo="dano")
        movimientos = (list(mov_qs.order_by("-created_at")[:500])
                       if "danos" in hojas else [])

        if movimientos:
            ws3 = wb.create_sheet(title="Historial Daños")

            COL_MOV = [
                ("#",              5,  "center"),
                ("Fecha",         18,  "center"),
                ("Producto",      32,  "left"),
                ("Tienda",        20,  "left"),
                ("Empleado",      22,  "left"),
                ("Unidades",      12,  "right"),
                ("Observación",   40,  "left"),
            ]
            N3      = len(COL_MOV)
            ultima3 = get_column_letter(N3)

            ws3.row_dimensions[1].height = 32
            ws3.merge_cells(f"A1:{ultima3}1")
            c = ws3["A1"]
            c.value     = f"HISTORIAL DE DAÑOS  —  {empresa_nombre.upper()}"
            c.font      = Font(name="Calibri", bold=True, size=16, color="FFFFFF")
            c.fill      = PatternFill("solid", fgColor=C_ROJO)
            c.alignment = ac

            ws3.row_dimensions[2].height = 20
            ws3.merge_cells(f"A2:{ultima3}2")
            c = ws3["A2"]
            c.value     = (
                f"Generado: {now.strftime('%d/%m/%Y %H:%M')}  |  "
                f"{tienda_label}  |  Últimos {len(movimientos)} registros"
            )
            c.font      = Font(name="Calibri", bold=True, size=11, color="FFFFFF")
            c.fill      = PatternFill("solid", fgColor=C_ROJO_M)
            c.alignment = ac

            ws3.row_dimensions[3].height = 22
            for i, (nombre_col, ancho, _) in enumerate(COL_MOV, start=1):
                ws3.column_dimensions[get_column_letter(i)].width = ancho
                c = ws3.cell(row=3, column=i, value=nombre_col)
                c.font      = Font(name="Calibri", bold=True, size=10, color="FFFFFF")
                c.fill      = PatternFill("solid", fgColor=C_ROJO)
                c.alignment = ac
                c.border    = border()

            for num, mov in enumerate(movimientos, start=1):
                fila3 = num + 3
                ws3.row_dimensions[fila3].height = 16
                empleado_nombre = (
                    f"{mov.empleado.nombre} {mov.empleado.apellido}"
                    if mov.empleado else "—"
                )
                fondo3 = PatternFill("solid", fgColor=C_ROJO_L) if num % 2 == 0 else None
                celdas3 = [
                    (num,                                "center", f_normal, None),
                    (timezone.localtime(mov.created_at).strftime("%d/%m/%Y %H:%M"), "center", f_normal, None),
                    (mov.producto.nombre,                "left",   f_bold,  None),
                    (mov.tienda.nombre,                  "left",   f_normal, None),
                    (empleado_nombre,                    "left",   f_normal, None),
                    (float(mov.cantidad),                "right",  f_rojo,   "#,##0.00"),
                    (mov.observacion or "—",             "left",   f_normal, None),
                ]
                for col_idx, (val_c, alin, fuente, fmt) in enumerate(celdas3, start=1):
                    c = ws3.cell(row=fila3, column=col_idx, value=val_c)
                    c.font      = fuente
                    c.border    = border()
                    c.alignment = (
                        ac if alin == "center" else
                        ar if alin == "right"  else al
                    )
                    if fondo3:
                        c.fill = fondo3
                    if fmt:
                        c.number_format = fmt

            ws3.freeze_panes = "A4"

        # ── Hoja 4: Ajustes manuales + transferencias ─────────
        ajustes_qs = _ajustes_qs()
        ajustes = (list(ajustes_qs.order_by("-created_at")[:500])
                   if "ajustes" in hojas else [])

        if ajustes:
            C_TEAL   = "117A65"
            C_TEAL_M = "1ABC9C"
            C_TEAL_L = "D1F2EB"

            _origen_label = {
                ("manual",        "entrada"): "Entrada manual",
                ("manual",        "salida"):  "Salida manual",
                ("manual",        "ajuste"):  "Ajuste manual",
                ("manual",        "dano"):    "Avería manual",
                ("transferencia", "entrada"): "Transferencia entrada",
                ("transferencia", "salida"):  "Transferencia salida",
            }
            _origen_color = {
                "Entrada manual":        Font(name="Calibri", bold=True, size=10, color="1E8449"),
                "Salida manual":         Font(name="Calibri", bold=True, size=10, color="C0392B"),
                "Ajuste manual":         Font(name="Calibri", bold=True, size=10, color="9A7D0A"),
                "Avería manual":         Font(name="Calibri", bold=True, size=10, color="784212"),
                "Transferencia entrada": Font(name="Calibri", bold=True, size=10, color="1A5276"),
                "Transferencia salida":  Font(name="Calibri", bold=True, size=10, color="6C3483"),
            }

            ws4 = wb.create_sheet(title="Ajustes y Transferencias")

            COL_AJ = [
                ("#",             5, "center"),
                ("Fecha",        18, "center"),
                ("Producto",     32, "left"),
                ("Tienda",       20, "left"),
                ("Empleado",     22, "left"),
                ("Origen",       22, "center"),
                ("Cantidad",     12, "right"),
                ("Observación",  40, "left"),
            ]
            N4      = len(COL_AJ)
            ultima4 = get_column_letter(N4)

            ws4.row_dimensions[1].height = 32
            ws4.merge_cells(f"A1:{ultima4}1")
            c = ws4["A1"]
            c.value     = f"AJUSTES MANUALES Y TRANSFERENCIAS  —  {empresa_nombre.upper()}"
            c.font      = Font(name="Calibri", bold=True, size=16, color="FFFFFF")
            c.fill      = PatternFill("solid", fgColor=C_TEAL)
            c.alignment = ac

            ws4.row_dimensions[2].height = 20
            ws4.merge_cells(f"A2:{ultima4}2")
            c = ws4["A2"]
            c.value = (
                f"Generado: {now.strftime('%d/%m/%Y %H:%M')}  |  "
                f"{tienda_label}  |  Últimos {len(ajustes)} registros"
            )
            c.font      = Font(name="Calibri", bold=True, size=11, color="FFFFFF")
            c.fill      = PatternFill("solid", fgColor=C_TEAL_M)
            c.alignment = ac

            ws4.row_dimensions[3].height = 22
            for i, (nombre_col, ancho, _) in enumerate(COL_AJ, start=1):
                ws4.column_dimensions[get_column_letter(i)].width = ancho
                c = ws4.cell(row=3, column=i, value=nombre_col)
                c.font      = Font(name="Calibri", bold=True, size=10, color="FFFFFF")
                c.fill      = PatternFill("solid", fgColor=C_TEAL)
                c.alignment = ac
                c.border    = border()

            for num, aj in enumerate(ajustes, start=1):
                fila4 = num + 3
                ws4.row_dimensions[fila4].height = 16
                empleado_nombre = (
                    f"{aj.empleado.nombre} {aj.empleado.apellido}"
                    if aj.empleado else "—"
                )
                fondo4  = PatternFill("solid", fgColor=C_TEAL_L) if num % 2 == 0 else None
                origen  = _origen_label.get((aj.referencia_tipo, aj.tipo), aj.tipo.capitalize())
                fuente_origen = _origen_color.get(origen, f_normal)
                celdas4 = [
                    (num,                                       "center", f_normal,      None),
                    (timezone.localtime(aj.created_at).strftime("%d/%m/%Y %H:%M"), "center", f_normal,      None),
                    (aj.producto.nombre,                        "left",   f_bold,        None),
                    (aj.tienda.nombre,                          "left",   f_normal,      None),
                    (empleado_nombre,                           "left",   f_normal,      None),
                    (origen,                                    "center", fuente_origen, None),
                    (float(aj.cantidad),                        "right",  fuente_origen, "#,##0.00"),
                    (aj.observacion or "—",                     "left",   f_normal,      None),
                ]
                for col_idx, (val_c, alin, fuente, fmt) in enumerate(celdas4, start=1):
                    c = ws4.cell(row=fila4, column=col_idx, value=val_c)
                    c.font      = fuente
                    c.border    = border()
                    c.alignment = (
                        ac if alin == "center" else
                        ar if alin == "right"  else al
                    )
                    if fondo4:
                        c.fill = fondo4
                    if fmt:
                        c.number_format = fmt

            ws4.freeze_panes = "A4"

        # ── Hoja 5: Llegadas de mercancía ─────────────────────
        llegadas = (list(_movs(LLEGADAS).select_related("producto__categoria").order_by("-created_at")[:500])
                    if "llegadas" in hojas else [])
        if llegadas:
            _hoja_llegadas(wb, llegadas, empresa_nombre, tienda_label, now, border, ac, ar, al, f_normal, f_bold)

        if "averias" not in hojas:
            del wb["Averías"]

        fecha_str = now.strftime("%Y%m%d_%H%M")
        response  = HttpResponse(
            content_type=(
                "application/vnd.openxmlformats-officedocument"
                ".spreadsheetml.sheet"
            )
        )
        response["Content-Disposition"] = (
            f'attachment; filename="inventario_{fecha_str}.xlsx"'
        )
        wb.save(response)
        return response


# ── Transferencias entre tiendas ──────────────────────────────
class TransferenciaInventarioView(APIView):
    """
    POST /api/productos/transferencias/
    Mueve stock de una tienda a otra para el mismo producto.
    Body: { producto_id, tienda_origen_id, tienda_destino_id, cantidad, observacion }

    Solo el admin: mueve inventario de dos tiendas, y el supervisor responde
    solo por la suya (para eso tiene Ajustar stock).
    """
    permission_classes = [EsAdmin]

    @transaction.atomic
    def post(self, request):
        producto_id      = request.data.get("producto_id")
        tienda_origen_id = request.data.get("tienda_origen_id")
        tienda_destino_id = request.data.get("tienda_destino_id")
        cantidad_raw     = request.data.get("cantidad")
        observacion      = request.data.get("observacion", "")

        # Validaciones básicas
        # La cantidad se revisa aparte: 0 es un valor, no un campo vacío.
        if not all([producto_id, tienda_origen_id, tienda_destino_id])                 or cantidad_raw in (None, ""):
            return Response({"error": "Faltan campos requeridos."}, status=400)

        if str(tienda_origen_id) == str(tienda_destino_id):
            return Response({"error": "La tienda de origen y destino deben ser diferentes."}, status=400)

        try:
            cantidad = Decimal(str(cantidad_raw))
            if not cantidad.is_finite():
                raise ValueError
        except Exception:
            return Response({"error": "Cantidad inválida."}, status=400)

        if cantidad <= 0:
            return Response({"error": "La cantidad debe ser mayor a cero."}, status=400)

        empresa = get_empresa(request)
        try:
            qs_prod  = Producto.objects if not empresa else Producto.objects.filter(empresa=empresa)
            producto = qs_prod.get(pk=producto_id)
        except Producto.DoesNotExist:
            return Response({"error": "Producto no encontrado."}, status=404)

        error = _error_unidades_enteras(producto, cantidad)
        if error:
            return Response({"error": error}, status=400)

        try:
            qs_tienda      = Tienda.objects if not empresa else Tienda.objects.filter(empresa=empresa)
            tienda_origen  = qs_tienda.get(pk=tienda_origen_id)
            tienda_destino = qs_tienda.get(pk=tienda_destino_id)
        except Tienda.DoesNotExist:
            return Response({"error": "Tienda no encontrada."}, status=404)

        # Las dos tiendas y el producto, de la misma empresa (también para el
        # superadmin, que no tiene filtro de empresa).
        ajenos = ajenos_a_empresa(
            producto.empresa_id, tienda=[tienda_origen, tienda_destino])
        if ajenos:
            return Response(
                {"error": "No se puede transferir entre empresas: "
                          f"{', '.join(ajenos)} no es de la empresa del producto."},
                status=400)

        # Asegurar filas en inventario antes de lockear (get_or_create maneja race)
        Inventario.objects.get_or_create(
            producto=producto, tienda=tienda_origen, defaults={"stock_actual": 0})
        Inventario.objects.get_or_create(
            producto=producto, tienda=tienda_destino, defaults={"stock_actual": 0})

        # Lockear en orden ascendente por tienda_id para evitar deadlock
        inventarios = {
            inv.tienda_id: inv
            for inv in Inventario.objects.select_for_update().filter(
                producto=producto,
                tienda_id__in=[tienda_origen.id, tienda_destino.id],
            ).order_by("tienda_id")
        }
        inv_origen  = inventarios[tienda_origen.id]
        inv_destino = inventarios[tienda_destino.id]

        if inv_origen.stock_actual < cantidad:
            return Response({
                "error": f"{tienda_origen.nombre} solo tiene "
                         f"{_unidades(max(inv_origen.stock_actual, 0))}."
            }, status=400)

        # Mover stock
        inv_origen.stock_actual  -= cantidad
        inv_destino.stock_actual += cantidad
        inv_origen.save(update_fields=["stock_actual"])
        inv_destino.save(update_fields=["stock_actual"])

        empleado = request.user
        nota = (observacion or "").strip()
        obs = f"Transferencia a {tienda_destino.nombre}" + (f" · {nota}" if nota else "")

        MovimientoInventario.objects.create(
            producto=producto, tienda=tienda_origen,
            empleado=empleado, tipo="transferencia",
            cantidad=-cantidad,
            referencia_tipo="transferencia",
            observacion=obs,
        )
        MovimientoInventario.objects.create(
            producto=producto, tienda=tienda_destino,
            empleado=empleado, tipo="transferencia",
            cantidad=cantidad,
            referencia_tipo="transferencia",
            observacion=f"Recibido desde {tienda_origen.nombre}" + (f" · {nota}" if nota else ""),
        )

        return Response({
            "mensaje":          f"Transferencia de {cantidad} unidad(es) realizada.",
            "producto":         producto.nombre,
            "tienda_origen":    tienda_origen.nombre,
            "tienda_destino":   tienda_destino.nombre,
            "stock_origen":     float(inv_origen.stock_actual),
            "stock_destino":    float(inv_destino.stock_actual),
        }, status=201)



class CodigosRepetidosView(APIView):
    """GET productos/codigos-repetidos/ → códigos que tienen 2 o más
    productos activos de la empresa. Al escanearlos hay que escoger a mano
    cuál es; aquí se ven para corregirlos."""
    permission_classes = [EsAdminOSupervisor]

    def get(self, request):
        qs = Producto.objects.filter(activo=True).exclude(codigo_barras__isnull=True).exclude(codigo_barras="")
        if not es_superadmin(request):
            qs = qs.filter(empresa=get_empresa(request))
        repetidos = (qs.values("empresa_id", "codigo_barras").annotate(n=Count("id"))
                     .filter(n__gt=1).order_by("-n", "codigo_barras"))
        grupos = []
        for r in repetidos:
            ps = (qs.filter(empresa_id=r["empresa_id"], codigo_barras=r["codigo_barras"])
                  .select_related("categoria").order_by("id"))
            grupos.append({
                "codigo": r["codigo_barras"],
                "productos": [{
                    "id": p.id, "nombre": p.nombre, "precio_venta": float(p.precio_venta),
                    "categoria": p.categoria.nombre if p.categoria else "",
                } for p in ps],
            })
        return Response({
            "grupos": grupos,
            "codigos": len(grupos),
            "productos": sum(len(g["productos"]) for g in grupos),
        })


class CodigoNuevoView(APIView):
    """GET productos/codigo-nuevo/ → un código interno que nadie tiene."""
    permission_classes = [EsAdminOSupervisor]

    def get(self, request):
        return Response({"codigo": generar_codigo_barras_interno()})


def _nombre_comparable(n):
    """Para comparar nombres: sin tildes, sin mayúsculas y sin espacios de más."""
    import unicodedata
    n = unicodedata.normalize("NFKD", n or "")
    n = "".join(c for c in n if not unicodedata.combining(c))
    return " ".join(n.upper().split())


class PlantillaReorganizarView(APIView):
    """Plantilla de Excel para reorganizar el inventario de una tienda
    (separar por diseño, agotados y productos nuevos). Solo admin.
      GET  ?tienda_id=  → descarga la plantilla con los productos de hoy.
      POST archivo, tienda_id, aplicar=0|1 → lo que va a hacer (aplicar=0)
           o lo guarda (aplicar=1). Si hay errores no guarda nada."""
    permission_classes = [EsAdmin]

    def _tienda(self, request, tienda_id):
        try:
            t = Tienda.objects.get(id=int(tienda_id))
        except (TypeError, ValueError, Tienda.DoesNotExist):
            raise ValidationError({"error": "Elige la tienda."})
        if not es_superadmin(request) and t.empresa_id != getattr(get_empresa(request), "id", None):
            raise PermissionDenied("Esa tienda no es de tu empresa.")
        return t

    def get(self, request):
        from .plantilla_reorg import generar
        t = self._tienda(request, request.query_params.get("tienda_id"))
        datos = generar(t)
        nombre = "plantilla_inventario_" + "".join(c if c.isalnum() else "_" for c in t.nombre.lower()) + ".xlsx"
        r = HttpResponse(datos, content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        r["Content-Disposition"] = f'attachment; filename="{nombre}"'
        return r

    def post(self, request):
        from .plantilla_reorg import PlantillaInvalida, aplicar, elegir_unir, leer, resumen
        t = self._tienda(request, request.data.get("tienda_id"))
        archivo = request.FILES.get("archivo")
        if not archivo:
            return Response({"error": "Sube la plantilla llena."}, status=400)
        if archivo.size > 10 * 1024 * 1024:
            return Response({"error": "El archivo es muy grande (máximo 10 MB)."}, status=400)
        try:
            plan, errores, avisos = leer(archivo, t)
        except PlantillaInvalida as e:
            return Response({"error": str(e)}, status=400)
        # «unir»: JSON {fila: id} de los nuevos que son uno que ya existe.
        unir = request.data.get("unir")
        if unir:
            import json
            try:
                unir = json.loads(unir) if isinstance(unir, str) else unir
                if not isinstance(unir, dict):
                    raise ValueError
            except ValueError:
                return Response({"error": "No se entendió qué productos unir."}, status=400)
            errores = errores + elegir_unir(plan, unir, t.empresa_id)
        if str(request.data.get("aplicar", "")) not in ("1", "true"):
            return Response(resumen(plan, errores, avisos))
        if errores:
            return Response({**resumen(plan, errores, avisos),
                             "error": "Corrige los errores de la plantilla y vuelve a subirla."}, status=400)
        etiquetas = aplicar(plan, t, request.user)
        return Response({**resumen(plan, errores, avisos, creados=etiquetas), "guardado": True})


class RevisarNuevosView(APIView):
    """POST productos/revisar-nuevos/ → antes de crear productos nuevos (en una
    orden o en Inventario), dice por cada uno:
      • codigo_en_uso: productos activos que ya tienen el código escrito
        (la mercancía nueva debe llevar código propio);
      • parecidos: productos activos con el mismo nombre (y el mismo precio,
        si se manda), para preguntar «¿es el mismo diseño?».
    Cuerpo: {"items": [{"nombre", "codigo", "precio_venta"?, "excluir"?}]}"""
    permission_classes = [IsAuthenticated]

    def post(self, request):
        items = request.data.get("items")
        if not isinstance(items, list):
            return Response({"error": "Falta la lista de productos."}, status=400)
        base = Producto.objects.filter(activo=True)
        if not es_superadmin(request):
            base = base.filter(empresa=get_empresa(request))
        stock = Sum("inventarios__stock_actual")

        def fila(p):
            return {"id": p.id, "nombre": p.nombre, "codigo_barras": p.codigo_barras or "",
                    "precio_venta": float(p.precio_venta or 0), "stock": float(p.unidades or 0)}

        # Nombres de toda la empresa una sola vez (son pocos miles a lo sumo).
        por_nombre = {}
        for p in base.annotate(unidades=stock).order_by("id"):
            por_nombre.setdefault(_nombre_comparable(p.nombre), []).append(p)

        salida = []
        for it in items[:300]:
            it = it if isinstance(it, dict) else {}
            excluir = it.get("excluir")
            codigo = str(it.get("codigo") or "").strip()
            en_uso = []
            if codigo:
                en_uso = [fila(p) for p in base.filter(codigo_barras__iexact=codigo)
                          .exclude(id=excluir).annotate(unidades=stock).order_by("id")[:20]]
            try:
                precio = float(it.get("precio_venta")) if it.get("precio_venta") not in (None, "") else None
            except (TypeError, ValueError):
                precio = None
            if precio is not None and precio <= 0:
                precio = None
            nombre_c = _nombre_comparable(it.get("nombre"))
            parecidos = [fila(p) for p in (por_nombre.get(nombre_c, []) if nombre_c else [])
                         if p.id != excluir and (precio is None or float(p.precio_venta or 0) == precio)][:20]
            salida.append({"codigo_en_uso": en_uso, "parecidos": parecidos})
        return Response({"items": salida})


# Movimientos que son mercancía que llegó (no ajustes).
LLEGADA_REFS = ["producto_nuevo", "importacion", "compra", "reorganizar_nuevo"]


def _hoja_llegadas(wb, movs, empresa_nombre, tienda_label, now, border, ac, ar, al, f_normal, f_bold):
    """Hoja «Llegadas de mercancía» del Excel de inventario."""
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter
    from proveedores.models import Compra

    VERDE, VERDE_M, VERDE_L = "1E6B4F", "2E9E6E", "DDF3E8"
    compras = {c.id: c for c in Compra.objects.filter(
        id__in={m.referencia_id for m in movs if m.referencia_tipo == "compra" and m.referencia_id}
    ).select_related("proveedor")}

    def como(m):
        r = m.referencia_tipo
        if r == "compra":
            c = compras.get(m.referencia_id)
            return f"Compra {c.numero_orden}" if c else "Compra"
        return {"producto_nuevo": "Producto nuevo", "importacion": "Importado de Excel",
                "reorganizar_nuevo": "Plantilla de inventario"}.get(r, "Entrada manual")

    def proveedor(m):
        c = compras.get(m.referencia_id) if m.referencia_tipo == "compra" else None
        return c.proveedor.nombre if c else "—"

    ws = wb.create_sheet(title="Llegadas de mercancía")
    cols = [("#", 5, "c"), ("Fecha", 18, "c"), ("Producto", 32, "l"), ("Categoría", 18, "l"),
            ("Tienda", 20, "l"), ("Cómo llegó", 22, "c"), ("Proveedor", 22, "l"), ("Cantidad", 11, "r"),
            ("Costo c/u", 13, "r"), ("Valor", 15, "r"), ("Empleado", 22, "l"), ("Detalle", 38, "l")]
    ultima = get_column_letter(len(cols))
    ws.row_dimensions[1].height = 32
    ws.merge_cells(f"A1:{ultima}1")
    c = ws["A1"]
    c.value = f"LLEGADAS DE MERCANCÍA  —  {empresa_nombre.upper()}"
    c.font = Font(name="Calibri", bold=True, size=16, color="FFFFFF")
    c.fill = PatternFill("solid", fgColor=VERDE)
    c.alignment = ac
    total_u = sum(float(m.cantidad) for m in movs)
    total_v = sum(float(m.cantidad) * float(m.producto.precio_compra or 0) for m in movs)
    ws.merge_cells(f"A2:{ultima}2")
    c = ws["A2"]
    c.value = (f"Generado: {now.strftime('%d/%m/%Y %H:%M')}  |  {tienda_label}  |  Últimas {len(movs)} llegadas  |  "
               f"{total_u:,.0f} unidades  |  ${total_v:,.0f} a costo").replace(",", ".")
    c.font = Font(name="Calibri", bold=True, size=11, color="FFFFFF")
    c.fill = PatternFill("solid", fgColor=VERDE_M)
    c.alignment = ac
    for i, (n, ancho, _) in enumerate(cols, start=1):
        ws.column_dimensions[get_column_letter(i)].width = ancho
        c = ws.cell(row=3, column=i, value=n)
        c.font = Font(name="Calibri", bold=True, size=10, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor=VERDE)
        c.alignment = ac
        c.border = border()
    f_como = Font(name="Calibri", bold=True, size=10, color="1E8449")
    for num, m in enumerate(movs, start=1):
        fila = num + 3
        fondo = PatternFill("solid", fgColor=VERDE_L) if num % 2 == 0 else None
        costo = float(m.producto.precio_compra or 0)
        cant = float(m.cantidad)
        emp = f"{m.empleado.nombre} {m.empleado.apellido}" if m.empleado else "—"
        celdas = [
            (num, "c", f_normal, None),
            (timezone.localtime(m.created_at).strftime("%d/%m/%Y %H:%M"), "c", f_normal, None),
            (m.producto.nombre, "l", f_bold, None),
            (m.producto.categoria.nombre if m.producto.categoria else "—", "l", f_normal, None),
            (m.tienda.nombre, "l", f_normal, None),
            (como(m), "c", f_como, None),
            (proveedor(m), "l", f_normal, None),
            (cant, "r", f_como, "#,##0"),
            (costo, "r", f_normal, '"$"#,##0'),
            (cant * costo, "r", f_bold, '"$"#,##0'),
            (emp, "l", f_normal, None),
            (m.observacion or "—", "l", f_normal, None),
        ]
        for col, (v, alin, fuente, fmt) in enumerate(celdas, start=1):
            c = ws.cell(row=fila, column=col, value=v)
            c.font = fuente
            c.border = border()
            c.alignment = ac if alin == "c" else ar if alin == "r" else al
            if fondo:
                c.fill = fondo
            if fmt:
                c.number_format = fmt
    ws.freeze_panes = "A4"
