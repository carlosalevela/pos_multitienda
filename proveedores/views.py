import difflib
import io
import re
import unicodedata
from decimal import Decimal, InvalidOperation

import pdfplumber

from django.db import transaction
from django.db.models import OuterRef, Subquery
from django.http import HttpResponse
from django.utils import timezone
from rest_framework import generics
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.parsers import MultiPartParser, FormParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from core.permissions import EsAdmin, EsAdminOSupervisor, es_superadmin, get_empresa, scope_qs, ajenos_a_empresa
from .models import Proveedor, Compra, DistribucionDetalle, FacturaCompra, CodigoProveedor, normalizar_codigo
from .barrido import barrer, destinos_de, mayoreo_de
from tiendas.models import Tienda, bodega_de
from .serializers import ProveedorSerializer, ProveedorSimpleSerializer, CompraSerializer, _resolver_categoria
from productos.models import Categoria, Inventario, MovimientoInventario, Producto, generar_codigo_barras_interno
from caja.models import SesionCaja
from contabilidad.models import Gasto


# ── Pago a proveedores ────────────────────────────────────────

def registrar_pago_proveedor(request, compra, tienda, datos, monto=None):
    """Crea el gasto de 'Proveedor' por lo que se le pagó a [compra].

    datos: metodo_pago ('efectivo' | 'transferencia'), cuenta_bancaria,
    fecha (no futura) y de_caja (solo efectivo de hoy: va al cierre de la
    caja abierta). Sin metodo_pago (apps viejas) queda como transferencia
    sin caja, que es lo que no descuadra ningún cierre.

    monto: lo que se paga ahora (lo que llegó en esta recepción); sin él,
    el total de la compra.
    """
    from datetime import date as _date
    from configuracion.models import CuentaBancaria
    metodo = str(datos.get("metodo_pago") or "transferencia")
    if metodo not in ("efectivo", "transferencia"):
        raise ValidationError({"metodo_pago": "Elige efectivo o transferencia."})
    cuenta = None
    if metodo == "transferencia" and datos.get("cuenta_bancaria"):
        cuenta = CuentaBancaria.objects.filter(
            pk=datos.get("cuenta_bancaria"), empresa_id=tienda.empresa_id).first()
        if cuenta is None:
            raise ValidationError({"cuenta_bancaria": "Esa cuenta no es de la empresa."})
    hoy = timezone.localdate()
    fecha = hoy
    if datos.get("fecha"):
        try:
            fecha = _date.fromisoformat(str(datos["fecha"])[:10])
        except ValueError:
            raise ValidationError({"fecha": "Fecha no válida."})
        if fecha > hoy:
            raise ValidationError({"fecha": "La fecha del pago no puede ser futura."})
    sesion = None
    if str(datos.get("de_caja", "")).lower() in ("1", "true", "si", "sí"):
        if metodo != "efectivo" or fecha != hoy:
            raise ValidationError({"de_caja": "Solo el efectivo de hoy sale de la caja."})
        sesion = SesionCaja.objects.filter(tienda=tienda, estado="abierta").first()
        if sesion is None:
            raise ValidationError({"de_caja": "Esa tienda no tiene la caja abierta."})
    return Gasto.objects.create(
        tienda=tienda, empleado=request.user, sesion_caja=sesion,
        categoria="Proveedor",
        descripcion=f"{compra.numero_orden} — {compra.proveedor.nombre}",
        monto=compra.total if monto is None else monto, metodo_pago=metodo, cuenta_bancaria=cuenta,
        visibilidad="solo_admin", fecha=fecha,
    )


def tienda_de_compra(compra):
    """La tienda donde queda el pago: la de la compra, o la primera de su
    reparto. Nunca la bodega central (no tiene caja ni sale en las cuentas
    por tienda): si todo fue a bodega, la primera tienda de la empresa."""
    if compra.tienda_id and not compra.tienda.es_bodega:
        return compra.tienda
    for d in compra.detalles.all():
        for dist in d.distribuciones.select_related("tienda").order_by("id"):
            if not dist.tienda.es_bodega:
                return dist.tienda
    return (Tienda.objects
            .filter(empresa_id=compra.proveedor.empresa_id, es_bodega=False, activo=True)
            .order_by("id").first())


# ── Proveedores ───────────────────────────────────────────────

def _nit_libre(serializer, empresa_id):
    """Un NIT solo puede estar una vez por empresa: avisa con el nombre del
    que ya lo tiene (antes la base fallaba con error 500)."""
    nit = serializer.validated_data.get("nit")
    if not nit or not empresa_id:
        return
    otro = Proveedor.objects.filter(empresa_id=empresa_id, nit=nit)
    if serializer.instance is not None:
        otro = otro.exclude(pk=serializer.instance.pk)
    otro = otro.first()
    if otro:
        raise ValidationError({"nit": [
            f"Ya hay un proveedor con el NIT {nit}: {otro.nombre}"
            + ("" if otro.activo else " (desactivado)") + "."]})


class ProveedorListCreateView(generics.ListCreateAPIView):
    serializer_class   = ProveedorSerializer
    permission_classes = [EsAdminOSupervisor]

    def get_queryset(self):
        from django.db.models import Count, Q as _Q, Sum as _Sum
        estado = self.request.query_params.get("estado", "activos")
        base = Proveedor.objects.all()
        if estado == "inactivos":
            base = base.filter(activo=False)
        elif estado != "todos":
            base = base.filter(activo=True)
        qs = scope_qs(self.request, base, campo_empresa="empresa")
        q = self.request.query_params.get("q")
        if q:
            qs = qs.filter(_Q(nombre__icontains=q) | _Q(nit__icontains=q) | _Q(telefono__icontains=q))
        # Cuántas órdenes, cuánto se le ha comprado y cuánto se le debe.
        hoy = timezone.localdate()
        deuda = _Q(compra__a_credito=True, compra__pagado=False, compra__estado="recibida")
        qs = qs.annotate(
            n_ordenes=Count("compra", filter=~_Q(compra__estado="cancelada"), distinct=True),
            total_comprado=_Sum("compra__total", filter=_Q(compra__estado="recibida")),
            deuda=_Sum("compra__total", filter=deuda),
            deuda_vencida=_Sum("compra__total", filter=deuda & _Q(compra__fecha_vencimiento__lt=hoy)),
        )
        return qs.order_by("nombre")

    def perform_create(self, serializer):
        if es_superadmin(self.request):
            empresa_id = self.request.data.get("empresa_id")
            if not empresa_id:
                raise PermissionDenied(
                    "El superadmin debe especificar una empresa.")
            _nit_libre(serializer, empresa_id)
            serializer.save(empresa_id=empresa_id)
        else:
            empresa = get_empresa(self.request)
            _nit_libre(serializer, getattr(empresa, "id", None))
            serializer.save(empresa=empresa)


class ProveedorDetailView(generics.RetrieveUpdateDestroyAPIView):
    serializer_class   = ProveedorSerializer
    permission_classes = [EsAdminOSupervisor]

    def get_queryset(self):
        if es_superadmin(self.request):
            return Proveedor.objects.all()
        return Proveedor.objects.filter(
            empresa=get_empresa(self.request))

    def perform_update(self, serializer):
        if es_superadmin(self.request):
            empresa_id = self.request.data.get("empresa_id")
            _nit_libre(serializer, empresa_id or serializer.instance.empresa_id)
            if empresa_id:
                serializer.save(empresa_id=empresa_id)
            else:
                serializer.save()
        else:
            empresa = get_empresa(self.request)
            _nit_libre(serializer, getattr(empresa, "id", None))
            serializer.save(empresa=empresa)

    def destroy(self, request, *args, **kwargs):
        proveedor = self.get_object()
        proveedor.activo = False
        proveedor.save()
        return Response(
            {"detail": f"Proveedor '{proveedor.nombre}' desactivado."})


class ProveedorSimpleListView(generics.ListAPIView):
    serializer_class   = ProveedorSimpleSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        qs = Proveedor.objects.filter(activo=True)

        if es_superadmin(self.request):
            empresa_id = self.request.query_params.get("empresa")
            tienda_id  = self.request.query_params.get("tienda_id")
            if empresa_id:
                qs = qs.filter(empresa_id=empresa_id)
            elif tienda_id:
                qs = qs.filter(empresa__tienda__id=tienda_id)
        else:
            qs = qs.filter(empresa=get_empresa(self.request))

        return qs.order_by("nombre")


# ── Compras ───────────────────────────────────────────────────

def con_factura(qs):
    """Anota nombre, total y tamaño del PDF del proveedor sin leer el PDF."""
    f = FacturaCompra.objects.filter(compra=OuterRef("pk"))
    return qs.annotate(
        factura_nombre=Subquery(f.values("nombre")[:1]),
        factura_total=Subquery(f.values("total")[:1]),
        factura_kb=Subquery(f.values("size_kb")[:1]),
    )


class CompraListCreateView(generics.ListCreateAPIView):
    serializer_class   = CompraSerializer
    permission_classes = [EsAdminOSupervisor]

    def get_queryset(self):
        qs = scope_qs(
            self.request,
            Compra.objects.select_related(
                "proveedor", "tienda", "empleado"
            ).prefetch_related("detalles__distribuciones"),
            campo_empresa="proveedor__empresa",
        )

        tienda_id = self.request.query_params.get("tienda_id")
        estado    = self.request.query_params.get("estado")
        if tienda_id:
            # Las órdenes sin tienda (el reparto se decide al recibir) y las
            # que repartieron a esta tienda también son de esta tienda.
            from django.db.models import Q
            qs = qs.filter(Q(tienda_id=tienda_id) | Q(tienda__isnull=True)
                           | Q(detalles__distribuciones__tienda_id=tienda_id)).distinct()
        if estado:    qs = qs.filter(estado=estado)
        return con_factura(qs).order_by("-fecha_orden")

    @transaction.atomic
    def perform_create(self, serializer):
        # Bloquea todos los registros OC-* para serializar creates concurrentes.
        # unique=True es global, así que el contador también debe serlo.
        numeros = (
            Compra.objects
            .select_for_update()
            .filter(numero_orden__startswith="OC-")
            .values_list("numero_orden", flat=True)
        )
        ultimo = 0
        for num in numeros:
            try:
                v = int(num[3:])
                if v > ultimo:
                    ultimo = v
            except ValueError:
                pass
        numero = f"OC-{(ultimo + 1):05d}"
        serializer.save(
            empleado=self.request.user,
            numero_orden=numero,
        )


class CompraDetailView(generics.RetrieveAPIView):
    serializer_class   = CompraSerializer
    permission_classes = [EsAdminOSupervisor]

    def get_queryset(self):
        qs = Compra.objects.prefetch_related(
            "detalles__producto", "detalles__distribuciones__tienda")
        if not es_superadmin(self.request):
            qs = qs.filter(proveedor__empresa=get_empresa(self.request))
        return con_factura(qs)


def _numero(valor, que):
    """Decimal finito o ValidationError con [que] en el mensaje."""
    try:
        d = Decimal(str(valor).strip())
    except (InvalidOperation, ValueError, TypeError):
        raise ValidationError({"error": f"{que}: no es un número."})
    if not d.is_finite():
        raise ValidationError({"error": f"{que}: no es un número."})
    return d


def _unid(d):
    """12 → '12', 2.5 → '2,5'."""
    d = Decimal(d)
    return str(int(d)) if d == d.to_integral_value() else str(d.normalize()).replace(".", ",")


def _nombre_detalle(d):
    return (d.producto.nombre if d.producto_id else (d.nombre_libre or "Producto")).strip()


class RecibirCompraView(APIView):
    """
    POST /api/proveedores/compras/<pk>/recibir/

    Recibe lo que llegó de verdad. Puede llegar en varias veces: la orden
    queda "parcial" mientras falte algo que sí va a llegar.

    lineas: {detalleId: {
        cantidad:       lo que llegó ahora (por defecto, lo que falta),
        costo:          el costo de la factura (por defecto, el de la orden),
        precio_venta, precio_mayoreo,
        faltante:       "despues" (llega luego) | "no_llega" (la orden se
                        ajusta a lo que llegó),
        reparto:        {tiendaId | "bodega": cantidad}; por defecto el de
                        la orden (si llegó menos, se quita primero de bodega)
        unir_a:         id de un producto que ya tienes: es el mismo, se suma
                        a ese en vez de crear otro,
        nombre, categoria (id) o categoria_nombre: del producto nuevo,
        codigo_proveedor: el código de la factura (va a la libreta)
    }}
    La libreta guarda el código del proveedor de cada línea con su producto:
    la próxima factura lo reconoce sola.
    Sin lineas (apps viejas): llega todo lo que falta, con precios y
    precios_mayoreo {detalleId: valor}.

    De contado se paga lo que llegó ahora, al costo de la factura.
    """
    permission_classes = [EsAdminOSupervisor]

    @transaction.atomic
    def post(self, request, pk):
        try:
            qs = Compra.objects.select_for_update(of=("self",)).select_related("proveedor", "tienda")
            if es_superadmin(request):
                compra = qs.get(pk=pk)
            else:
                compra = qs.get(pk=pk, proveedor__empresa=get_empresa(request))
        except Compra.DoesNotExist:
            return Response(
                {"error": "Compra no encontrada."}, status=404)

        if compra.estado == "recibida":
            return Response(
                {"error": "Esta compra ya fue recibida."}, status=400)
        if compra.estado == "cancelada":
            return Response(
                {"error": "No se puede recibir una compra cancelada."},
                status=400)

        # Una orden que mezcla empresas no se recibe: dejaría productos de
        # una empresa en el inventario de otra.
        detalles_compra = list(compra.detalles.select_related("producto", "categoria")
                               .prefetch_related("distribuciones__tienda").order_by("id"))
        ajenos = ajenos_a_empresa(
            compra.proveedor.empresa_id,
            tienda=[compra.tienda] + [dist.tienda for d in detalles_compra
                                      for dist in d.distribuciones.all()],
            producto=[d.producto for d in detalles_compra],
        )
        if ajenos:
            return Response(
                {"error": "Esta orden mezcla empresas: "
                          f"{', '.join(ajenos)} no es de la empresa del proveedor. "
                          "Corrígela antes de recibirla."},
                status=400)

        empresa = get_empresa(request) or compra.proveedor.empresa
        empresa_id = compra.proveedor.empresa_id or (empresa.id if empresa else None)

        lineas = request.data.get("lineas")
        if lineas is not None and not isinstance(lineas, dict):
            return Response({"error": "lineas debe ser un objeto."}, status=400)
        if lineas is None:
            # Apps viejas: llega todo lo que falta.
            precios_venta   = request.data.get("precios", {}) or {}
            precios_mayoreo = request.data.get("precios_mayoreo", {}) or {}
            lineas = {}
            for d in detalles_compra:
                k = str(d.id)
                l = {}
                if k in precios_venta:
                    l["precio_venta"] = precios_venta[k]
                elif d.precio_venta:
                    l["precio_venta"] = d.precio_venta
                if k in precios_mayoreo:
                    l["precio_mayoreo"] = precios_mayoreo[k]
                lineas[k] = l

        # ── 1. Revisar todo antes de tocar nada ─────────────────
        tiendas_cache = {}

        def tienda_reparto(clave):
            clave = str(clave)
            if clave in tiendas_cache:
                return tiendas_cache[clave]
            if clave == "bodega":
                t = bodega_de(empresa_id, crear=True)
            elif clave.isdigit():
                t = Tienda.objects.filter(pk=int(clave)).first()
            else:
                t = None
            if t is None or (empresa_id and t.empresa_id != empresa_id):
                raise ValidationError({"error": "Una de las tiendas del reparto no es de la empresa."})
            tiendas_cache[clave] = t
            return t

        plan = []          # (detalle, cantidad, costo, faltante, {tienda: cant}, venta, mayoreo)
        for d in detalles_compra:
            l = lineas.get(str(d.id))
            nombre = _nombre_detalle(d)
            pendiente = d.pendiente
            if l is None:
                # No vino en esta recepción: sigue pendiente.
                continue
            if not isinstance(l, dict):
                raise ValidationError({"error": f"{nombre}: datos no válidos."})
            cantidad = _numero(l.get("cantidad", pendiente), f"Cantidad de {nombre}")
            if cantidad < 0:
                raise ValidationError({"error": f"{nombre}: la cantidad no puede ser negativa."})
            costo = _numero(l.get("costo", d.precio_unitario), f"Costo de {nombre}")
            if costo <= 0:
                raise ValidationError({"error": f"{nombre}: escribe el costo de la factura."})
            faltante = l.get("faltante") or "despues"
            if faltante not in ("despues", "no_llega"):
                raise ValidationError({"error": f"{nombre}: ¿lo que falta llega después o no?"})
            venta = l.get("precio_venta")
            venta = None if venta in (None, "") else _numero(venta, f"Precio de venta de {nombre}")
            if venta is not None and venta <= 0:
                raise ValidationError({"error": f"{nombre}: el precio de venta debe ser mayor a cero."})
            mayoreo = l.get("precio_mayoreo")
            mayoreo = None if mayoreo in (None, "") else _numero(mayoreo, f"Precio de mayoreo de {nombre}")
            if mayoreo is not None and mayoreo <= 0:
                mayoreo = None
            if mayoreo is not None and venta is not None and mayoreo > venta:
                raise ValidationError({"error": f"{nombre}: el precio por mayor no puede ser más alto que el normal."})

            # ¿Es uno que ya tienes? ¿Con qué nombre y categoría queda el nuevo?
            unir = l.get("unir_a")
            if unir not in (None, ""):
                try:
                    unir = Producto.objects.get(pk=int(unir), empresa_id=empresa_id, activo=True)
                except (Producto.DoesNotExist, ValueError, TypeError):
                    raise ValidationError({"error": f"{nombre}: el producto para unir ya no existe."})
            else:
                unir = None
            nombre_nuevo = " ".join(str(l.get("nombre") or "").split())[:150]
            categoria = None
            if l.get("categoria") not in (None, ""):
                cat_id = str(l.get("categoria"))
                categoria = (Categoria.objects.filter(pk=int(cat_id), empresa_id=empresa_id).first()
                             if cat_id.isdigit() else None)
                if categoria is None:
                    raise ValidationError({"error": f"{nombre}: esa categoría no es de la empresa."})
            elif str(l.get("categoria_nombre") or "").strip():
                categoria = l["categoria_nombre"]          # se crea al aplicar
            codigo_prov = normalizar_codigo(l.get("codigo_proveedor") or d.codigo_proveedor)
            extra = {"unir": unir, "nombre": nombre_nuevo, "categoria": categoria, "codigo": codigo_prov}

            reparto = {}
            if cantidad > 0:
                if l.get("reparto"):
                    if not isinstance(l["reparto"], dict):
                        raise ValidationError({"error": f"{nombre}: reparto no válido."})
                    for clave, v in l["reparto"].items():
                        q = _numero(v, f"Reparto de {nombre}")
                        if q < 0:
                            raise ValidationError({"error": f"{nombre}: el reparto no puede ser negativo."})
                        if q > 0:
                            t = tienda_reparto(clave)
                            reparto[t] = reparto.get(t, Decimal(0)) + q
                else:
                    reparto = self._reparto_orden(compra, d, cantidad)
                    if reparto is None:
                        raise ValidationError({"error": f"Reparte las {_unid(cantidad)} unidades de {nombre}."})
                repartido = sum(reparto.values(), Decimal(0))
                if repartido != cantidad:
                    raise ValidationError({"error":
                        f"{nombre}: llegaron {_unid(cantidad)} y repartiste {_unid(repartido)}."})
            plan.append((d, cantidad, costo, faltante, reparto, venta, mayoreo, extra))

        if not any(p[1] > 0 for p in plan) and not any(
                p[3] == "no_llega" and p[0].pendiente > 0 for p in plan):
            return Response({"error": "No llegó nada: escribe cuántas unidades llegaron."}, status=400)

        # ── 2. Aplicar ──────────────────────────────────────────
        empleado_obj           = request.user
        productos_actualizados = []
        valor_ahora            = Decimal(0)

        for d, cantidad, costo, faltante, reparto, venta, mayoreo, extra in plan:
            pendiente = d.pendiente
            creado = False
            if extra["unir"] is not None:
                d.producto = extra["unir"]
            elif not d.producto_id:
                if extra["nombre"]:
                    d.nombre_libre = extra["nombre"]
                cat = extra["categoria"]
                if isinstance(cat, str):
                    cat = _resolver_categoria(cat, empresa)
                if cat is not None:
                    d.categoria = cat
            if cantidad > pendiente:
                # Llegaron más de las pedidas: la orden sube.
                if d.cantidad_pedida is None:
                    d.cantidad_pedida = d.cantidad
                d.cantidad += cantidad - pendiente
            if costo != d.precio_unitario:
                if d.precio_orden is None:
                    d.precio_orden = d.precio_unitario
                d.precio_unitario = costo

            if cantidad > 0:
                if not d.producto_id:
                    codigo = (d.codigo_barras_input or '').strip()
                    # Un código de la serie interna (10000001…) que entre tanto
                    # ya tomó otro producto se cambia por uno libre: la serie
                    # interna nunca se repite. Un código de fábrica escrito a
                    # propósito se respeta (al crear la orden ya se avisó).
                    if not codigo or (re.fullmatch(r'1\d{7}', codigo) and Producto.objects.filter(
                            empresa=empresa, codigo_barras=codigo).exists()):
                        codigo = generar_codigo_barras_interno()
                    pv_inicial = venta or d.precio_venta or costo
                    creado = True
                    d.producto = Producto.objects.create(
                        nombre        = d.nombre_libre or "Producto sin nombre",
                        categoria     = d.categoria,
                        precio_compra = costo,
                        precio_venta  = pv_inicial,
                        codigo_barras = codigo,
                        empresa       = empresa,
                        activo        = True,
                    )
                producto = d.producto
                campos = ["precio_compra"]
                producto.precio_compra = costo
                if venta is not None:
                    producto.precio_venta = venta
                    campos.append("precio_venta")
                if mayoreo is not None:
                    producto.precio_mayoreo = mayoreo
                    campos.append("precio_mayoreo")
                producto.save(update_fields=campos)

                # Inventario de cada destino.
                dists = {dist.tienda_id: dist for dist in d.distribuciones.all()}
                con_reparto = bool(dists) or any(t.id != compra.tienda_id for t in reparto)
                texto_reparto = []
                stock_final = None
                for tienda in sorted(reparto, key=lambda t: t.id):
                    q = reparto[tienda]
                    Inventario.objects.get_or_create(
                        producto=producto, tienda=tienda,
                        defaults={"stock_actual": 0, "stock_minimo": 0, "stock_maximo": 0},
                    )
                    inv = Inventario.objects.select_for_update().get(producto=producto, tienda=tienda)
                    inv.stock_actual += q
                    inv.save(update_fields=["stock_actual"])
                    stock_final = inv.stock_actual
                    MovimientoInventario.objects.create(
                        producto        = producto,
                        tienda          = tienda,
                        empleado        = empleado_obj,
                        tipo            = "entrada",
                        cantidad        = q,
                        referencia_tipo = "compra",
                        referencia_id   = compra.id,
                        observacion     = (f"Recepción {compra.numero_orden} → {tienda.nombre}"
                                           if con_reparto else
                                           f"Recepción orden {compra.numero_orden}"),
                    )
                    if con_reparto:
                        dist = dists.get(tienda.id)
                        if dist is None:
                            dist = DistribucionDetalle.objects.create(
                                detalle=d, tienda=tienda, cantidad=0)
                            dists[tienda.id] = dist
                        dist.cantidad_recibida += q
                        if dist.cantidad < dist.cantidad_recibida:
                            dist.cantidad = dist.cantidad_recibida
                        dist.save(update_fields=["cantidad", "cantidad_recibida"])
                    texto_reparto.append(f"{tienda.nombre}: {float(q)}")

                fila = {
                    "producto":          producto.nombre,
                    "id":                producto.id,
                    "detalle_id":        d.id,
                    "es_nuevo":          creado,
                    "codigo_barras":     producto.codigo_barras,
                    "categoria":         d.categoria.nombre if d.categoria else None,
                    "cantidad_recibida": float(cantidad),
                    "precio_venta":      float(producto.precio_venta),
                    "precio_compra":     float(producto.precio_compra),
                }
                if con_reparto:
                    fila["distribucion"] = texto_reparto
                else:
                    fila["stock_actual"] = float(stock_final)
                productos_actualizados.append(fila)

            # La libreta: este código de este proveedor es este producto.
            if extra["codigo"]:
                d.codigo_proveedor = extra["codigo"]
                if d.producto_id:
                    CodigoProveedor.objects.update_or_create(
                        proveedor=compra.proveedor, codigo=extra["codigo"],
                        defaults={"producto": d.producto})

            d.cantidad_recibida += cantidad
            valor_ahora += cantidad * costo
            if faltante == "no_llega" and d.pendiente > 0:
                if d.cantidad_pedida is None:
                    d.cantidad_pedida = d.cantidad
                d.cantidad = d.cantidad_recibida
            d.subtotal = d.cantidad * d.precio_unitario
            d.save()

        todos = list(compra.detalles.all())
        compra.total = sum((x.subtotal for x in todos), Decimal(0))
        faltan = [x for x in todos if x.pendiente > 0]
        compra.estado = "parcial" if faltan else "recibida"
        compra.fecha_recepcion = timezone.now()
        compra.save(update_fields=["total", "estado", "fecha_recepcion"])

        # De contado se paga lo que llegó ahora. A crédito queda en Por
        # pagar cuando llegue todo (MarcarPagadaView).
        if not compra.a_credito:
            if valor_ahora > 0:
                tienda_gasto = tienda_de_compra(compra)
                if tienda_gasto:
                    registrar_pago_proveedor(request, compra, tienda_gasto, request.data,
                                             monto=valor_ahora)
            if compra.estado == "recibida":
                compra.pagado = True
                compra.save(update_fields=["pagado"])

        tienda_nombre = compra.tienda.nombre if compra.tienda else "Multi-tienda"
        return Response({
            "detail":    (f"Compra {compra.numero_orden} recibida correctamente."
                          if compra.estado == "recibida" else
                          f"Llegó una parte de {compra.numero_orden}: "
                          + ("falta 1 producto." if len(faltan) == 1 else
                             f"faltan {len(faltan)} productos.")),
            "estado":    compra.estado,
            "tienda":    tienda_nombre,
            "valor_recibido": float(valor_ahora),
            "total":     float(compra.total),
            "productos": productos_actualizados,
        })

    @staticmethod
    def _reparto_orden(compra, d, cantidad):
        """El reparto de la orden para [cantidad]. Si llegó menos de lo que
        falta, se quita primero de la bodega; si llegó más, lo de más va a
        la primera tienda. None si la orden no dice a dónde va."""
        dists = [x for x in d.distribuciones.all()]
        if not dists:
            if compra.tienda_id is None:
                return None
            return {compra.tienda: cantidad}
        falta = {x.tienda: max(x.cantidad - x.cantidad_recibida, Decimal(0)) for x in dists}
        sobra = sum(falta.values(), Decimal(0)) - cantidad
        if sobra > 0:
            orden = sorted(falta, key=lambda t: (not t.es_bodega, -t.id))
            for t in orden:
                quita = min(falta[t], sobra)
                falta[t] -= quita
                sobra -= quita
                if sobra <= 0:
                    break
        elif sobra < 0:
            tiendas = sorted(falta, key=lambda t: (t.es_bodega, t.id))
            falta[tiendas[0]] += -sobra
        return {t: q for t, q in falta.items() if q > 0}


class RevisarCompraView(APIView):
    """
    GET /api/proveedores/compras/<pk>/revisar/

    Todo lo que necesita la pantalla de recibir, sin cambiar nada:
      lineas:     cada producto que falta por llegar, con el barrido
                  (tienes / parecido / nuevo), sus precios de hoy, lo que hay
                  en cada tienda y la categoría sugerida.
      destinos:   tiendas activas y la bodega central.
      mayoreo:    {activo, desde}: si se pide el precio por mayor.
      categorias: las de la empresa.
    """
    permission_classes = [EsAdminOSupervisor]

    def get(self, request, pk):
        compra = _compra_de(request, pk)
        if compra is None:
            return Response({"error": "Compra no encontrada."}, status=404)
        if compra.estado in ("recibida", "cancelada"):
            return Response({"error": "Esta orden ya no se puede recibir."}, status=400)
        empresa = compra.proveedor.empresa or get_empresa(request)
        detalles = [d for d in compra.detalles.select_related("producto").order_by("id") if d.pendiente > 0]
        barrido = barrer([{"nombre": _nombre_detalle(d), "codigo": d.codigo_proveedor,
                           "producto_id": d.producto_id} for d in detalles],
                         empresa, compra.proveedor_id)
        lineas = []
        for d, b in zip(detalles, barrido):
            lineas.append({
                "detalle_id": d.id,
                "nombre": _nombre_detalle(d),
                "codigo_proveedor": d.codigo_proveedor or b["codigo"],
                "pedidas": float(d.cantidad),
                "recibidas": float(d.cantidad_recibida),
                "pendiente": float(d.pendiente),
                "costo": float(d.precio_unitario),
                "categoria_id": d.categoria_id,
                **b,
            })
        empresa_id = empresa.id if empresa else None
        return Response({
            "id": compra.id,
            "numero_orden": compra.numero_orden,
            "proveedor": {"id": compra.proveedor_id, "nombre": compra.proveedor.nombre},
            "a_credito": compra.a_credito,
            "fecha_vencimiento": compra.fecha_vencimiento.isoformat() if compra.fecha_vencimiento else None,
            "lineas": lineas,
            "destinos": destinos_de(empresa_id),
            "mayoreo": mayoreo_de(empresa),
            "categorias": list(Categoria.objects.filter(empresa_id=empresa_id)
                               .order_by("nombre").values("id", "nombre")),
        })


# ── Factura PDF del proveedor ───────────────────────────────────

MAX_FACTURA_KB = 10 * 1024


def _normal(texto):
    t = unicodedata.normalize("NFKD", str(texto or "")).encode("ascii", "ignore").decode().lower()
    return " ".join(re.findall(r"[a-z0-9]+", t))


def _parecido(a, b):
    a, b = _normal(a), _normal(b)
    if not a or not b:
        return 0.0
    ta, tb = set(a.split()), set(b.split())
    comun = len(ta & tb) / max(len(ta | tb), 1)
    return max(difflib.SequenceMatcher(None, a, b).ratio(), comun)


def comparar_factura(compra, productos_pdf):
    """Empareja las líneas leídas del PDF con los productos de la orden.
    Devuelve (comparacion, sin_emparejar, total_factura)."""
    detalles = list(compra.detalles.select_related("producto").order_by("id"))
    pares = []
    for i, p in enumerate(productos_pdf):
        for d in detalles:
            pares.append((_parecido(p.get("nombre"), _nombre_detalle(d)), i, d))
    pares.sort(key=lambda x: -x[0])
    usados_pdf, usados_det, comparacion = set(), set(), []
    for score, i, d in pares:
        if score < 0.5 or i in usados_pdf or d.id in usados_det:
            continue
        usados_pdf.add(i)
        usados_det.add(d.id)
        p = productos_pdf[i]
        cant = Decimal(str(p.get("cantidad") or 0))
        costo = Decimal(str(p.get("precio_unitario") or 0))
        comparacion.append({
            "detalle_id":     d.id,
            "producto":       _nombre_detalle(d),
            "nombre_factura": p.get("nombre"),
            "cantidad":       float(cant),
            "costo":          float(costo),
            "cantidad_orden": float(d.pendiente),
            "costo_orden":    float(d.precio_unitario),
            "coincide":       cant == d.pendiente and costo == d.precio_unitario,
        })
    sin = [p for i, p in enumerate(productos_pdf) if i not in usados_pdf]
    total = sum((Decimal(str(p.get("cantidad") or 0)) * Decimal(str(p.get("precio_unitario") or 0))
                 for p in productos_pdf), Decimal(0))
    return comparacion, sin, total


def _compra_de(request, pk):
    qs = Compra.objects.select_related("proveedor")
    if not es_superadmin(request):
        qs = qs.filter(proveedor__empresa=get_empresa(request))
    return qs.filter(pk=pk).first()


def _leer_factura(contenido):
    """(productos, leida). Un PDF escaneado o raro no se puede leer: se
    guarda igual."""
    try:
        return _parsear_pdf(contenido), True
    except Exception:
        return [], False


def _respuesta_factura(compra, f, productos, leida):
    comparacion, sin, total = comparar_factura(compra, productos)
    return {
        "factura":       {"nombre": f.nombre, "size_kb": f.size_kb,
                          "total": float(f.total) if f.total is not None else None},
        "leida":         leida and bool(productos),
        "comparacion":   comparacion,
        "sin_emparejar": sin,
        "total_factura": float(total) if productos else None,
    }


class FacturaCompraView(APIView):
    """
    /api/proveedores/compras/<pk>/factura/
      POST   (multipart 'archivo'): guarda el PDF del proveedor con la orden
             (reemplaza el que había) y lo compara con la orden.
      GET    → el PDF.
      DELETE → lo quita.
    """
    permission_classes = [EsAdminOSupervisor]
    parser_classes     = [MultiPartParser, FormParser]

    def post(self, request, pk):
        compra = _compra_de(request, pk)
        if compra is None:
            return Response({"error": "Compra no encontrada."}, status=404)
        if compra.estado == "cancelada":
            return Response({"error": "La orden está cancelada."}, status=400)
        archivo = request.FILES.get("archivo")
        if not archivo:
            return Response({"error": "Elige el PDF de la factura."}, status=400)
        if not archivo.name.lower().endswith(".pdf"):
            return Response({"error": "La factura debe ser un PDF."}, status=400)
        if archivo.size > MAX_FACTURA_KB * 1024:
            return Response({"error": "El PDF pesa más de 10 MB."}, status=400)
        contenido = archivo.read()
        if not contenido.startswith(b"%PDF"):
            return Response({"error": "Ese archivo no es un PDF."}, status=400)
        productos, leida = _leer_factura(contenido)
        total = None
        if productos:
            total = sum((Decimal(str(p.get("cantidad") or 0)) * Decimal(str(p.get("precio_unitario") or 0))
                         for p in productos), Decimal(0))
        f, _ = FacturaCompra.objects.update_or_create(
            compra=compra,
            defaults={"nombre": archivo.name[:255], "contenido": contenido,
                      "size_kb": max(1, round(len(contenido) / 1024)),
                      "total": total, "empleado": request.user},
        )
        return Response(_respuesta_factura(compra, f, productos, leida), status=201)

    def get(self, request, pk):
        compra = _compra_de(request, pk)
        f = FacturaCompra.objects.filter(compra=compra).first() if compra else None
        if f is None:
            return Response({"error": "Esta orden no tiene factura."}, status=404)
        r = HttpResponse(bytes(f.contenido), content_type="application/pdf")
        r["Content-Disposition"] = f'inline; filename="{f.nombre}"'
        return r

    def delete(self, request, pk):
        compra = _compra_de(request, pk)
        if compra is None:
            return Response({"error": "Compra no encontrada."}, status=404)
        FacturaCompra.objects.filter(compra=compra).delete()
        return Response(status=204)


class CompararFacturaView(APIView):
    """GET /api/proveedores/compras/<pk>/factura/comparar/ → la comparación
    de la factura guardada con lo que falta por recibir."""
    permission_classes = [EsAdminOSupervisor]

    def get(self, request, pk):
        compra = _compra_de(request, pk)
        f = FacturaCompra.objects.filter(compra=compra).first() if compra else None
        if f is None:
            return Response({"error": "Esta orden no tiene factura."}, status=404)
        productos, leida = _leer_factura(bytes(f.contenido))
        return Response(_respuesta_factura(compra, f, productos, leida))


class CancelarCompraView(APIView):
    permission_classes = [EsAdmin]

    @transaction.atomic
    def post(self, request, pk):
        try:
            if es_superadmin(request):
                compra = Compra.objects.select_for_update().get(pk=pk)
            else:
                compra = Compra.objects.select_for_update().get(
                    pk=pk, proveedor__empresa=get_empresa(request))
        except Compra.DoesNotExist:
            return Response(
                {"error": "Compra no encontrada."}, status=404)

        if compra.estado in ("recibida", "parcial"):
            return Response(
                {"error": "No se puede cancelar una compra que ya llegó"
                          + (" en parte" if compra.estado == "parcial" else "") + "."},
                status=400)

        compra.estado = "cancelada"
        compra.save()
        return Response(
            {"detail": f"Compra {compra.numero_orden} cancelada."})


# ── Parseo de facturas de proveedor ──────────────────────────────

class ParsearFacturaView(APIView):
    """
    POST /api/proveedores/compras/parsear-factura/
    Recibe un PDF de factura de proveedor (multipart/form-data, campo 'archivo').
    Extrae el texto con pdfplumber y aplica heurísticas para detectar líneas
    de productos con su cantidad y precio unitario.
    Retorna:
        {
          "productos": [
            {"nombre": str, "cantidad": float, "precio_unitario": float}
          ],
          "texto_crudo": str   (solo en modo debug)
        }
    """
    permission_classes = [EsAdminOSupervisor]
    parser_classes     = [MultiPartParser, FormParser]

    def post(self, request):
        archivo = request.FILES.get('archivo')
        if not archivo:
            return Response(
                {"error": "Envía el archivo PDF en el campo 'archivo'."},
                status=400)

        extension = archivo.name.lower().split('.')[-1]
        if extension != 'pdf':
            return Response(
                {"error": "Solo se aceptan archivos PDF."},
                status=400)

        try:
            contenido = archivo.read()
            productos = _parsear_pdf(contenido)
        except Exception as e:
            return Response(
                {"error": f"No se pudo leer el PDF: {e}"},
                status=422)

        # Con el proveedor: cuáles ya tienes (por su libreta) y cuáles se
        # revisan al recibir. No cambia nada: solo marca.
        prov = None
        pid = str(request.data.get('proveedor') or request.query_params.get('proveedor') or '')
        if pid.isdigit():
            prov = Proveedor.objects.filter(pk=int(pid)).first()
            if prov and not es_superadmin(request) and prov.empresa_id != getattr(get_empresa(request), 'id', None):
                prov = None
        if prov is not None and productos:
            for p, b in zip(productos, barrer(productos, prov.empresa, prov.id)):
                p['estado'] = b['estado']
                p['producto'] = b['producto']
        resumen_lectura = {
            "lineas": len(productos),
            "unidades": sum(p['cantidad'] for p in productos),
            "total": round(sum(p['cantidad'] * p['precio_unitario'] for p in productos), 2),
            "repetidas": sum(p['repetido'] - 1 for p in productos),
        }

        debug = request.query_params.get('debug') == '1'
        resp = {"productos": productos, "resumen": resumen_lectura}
        if debug:
            resp['_debug'] = _debug_pdf(contenido)
        return Response(resp)


def _debug_pdf(contenido: bytes) -> dict:
    """Devuelve info cruda de lo que pdfplumber ve en el PDF."""
    result = {'paginas': []}
    with pdfplumber.open(io.BytesIO(contenido)) as pdf:
        for i, pagina in enumerate(pdf.pages):
            tablas = pagina.extract_tables()
            texto  = pagina.extract_text() or ''
            result['paginas'].append({
                'pagina': i + 1,
                'n_tablas': len(tablas),
                'tablas': [
                    [list(fila) for fila in tabla]
                    for tabla in tablas
                ],
                'texto_primeras_500': texto[:500],
            })
    return result


def _parsear_pdf(contenido: bytes) -> list[dict]:
    """
    Extrae texto de cada página con pdfplumber y busca líneas que se
    parezcan a filas de productos en una factura.

    Estrategia:
    1. Intenta extraer tablas estructuradas (pdfplumber las detecta automáticamente).
    2. Si no hay tablas, cae al modo texto libre con regex.
    """
    productos = []

    with pdfplumber.open(io.BytesIO(contenido)) as pdf:
        for pagina in pdf.pages:
            productos_pagina: list[dict] = []

            # ── Estrategia 1: tablas estructuradas ──────────────
            tablas = pagina.extract_tables()
            for tabla in tablas:
                for fila in tabla:
                    item = _fila_a_producto(fila)
                    if item:
                        productos_pagina.append(item)

            # ── Estrategia 2: texto libre ────────────────────────
            # Se activa cuando las tablas detectadas no contienen productos
            # (p.ej. el PDF tiene tablas de cabecera/totales pero los productos
            # están en texto libre sin bordes visibles)
            if not productos_pagina:
                texto = pagina.extract_text() or ''
                for linea in texto.splitlines():
                    item = _linea_texto_a_producto(linea)
                    if item:
                        productos_pagina.append(item)

            productos.extend(productos_pagina)

    return juntar_repetidas(productos)


def juntar_repetidas(productos):
    """La misma línea dos veces (mismo código, nombre y costo) se suma: antes
    se borraba la segunda y se perdían esas unidades. «repetido» dice
    cuántas líneas se juntaron, para avisarlo en pantalla."""
    por_clave = {}
    result = []
    for p in productos:
        key = (p.get('codigo', ''), p['nombre'].lower().strip(), round(p['precio_unitario'], 2))
        ya = por_clave.get(key)
        if ya is None:
            p['repetido'] = 1
            por_clave[key] = p
            result.append(p)
        else:
            ya['cantidad'] += p['cantidad']
            ya['repetido'] += 1
    return result


# ── Constantes del parser ─────────────────────────────────────────────────────

# Palabras en encabezados/totales que NO son nombres de producto
_SKIP_HEADERS = {
    # español
    'descripcion', 'descripción', 'producto', 'productos',
    'articulo', 'artículo', 'articulos', 'artículos',
    'concepto', 'item', 'items', 'detalle', 'detalles',
    'cantidad', 'cant', 'cant.', 'cantidades',
    'precio', 'precio unit', 'precio unitario',
    'valor', 'vr', 'vr.', 'valor unit', 'valor unitario',
    'vr. unit.', 'vr unit.', 'vr.unit', 'vr.unit.',
    'subtotal', 'sub-total', 'sub total',
    'total', 'gran total', 'total general',
    'total cantidad', 'total cantidades',
    'unitario', 'p.u.', 'pu', 'p/u',
    'codigo', 'código', 'cod', 'cod.', 'ref', 'ref.', '#', 'no', 'no.',
    'dscto', 'dscto.', 'descuento', 'desc', 'desc.', 'dto', 'dto.',
    'iva', 'igv', 'itbis', 'impuesto', 'imp', 'imp.',
    'unidad', 'und', 'und.', 'unidades', 'um', 'u.m.',
    'presentacion', 'presentación', 'empaque',
    'neto', 'bruto', 'efectivo', 'banco', 'cambio', 'abono', 'saldo',
    'vr descuento', 'vr impuesto',
    'pagina', 'página', 'page', 'observacion', 'observación',
    'vendedor', 'cliente', 'nombre', 'ciudad', 'dirección', 'direccion',
    'telefono', 'teléfono', 'correo', 'contacto', 'plazo',
    # english
    'description', 'qty', 'quantity', 'price', 'unit price',
    'amount', 'discount', 'tax', 'vat', 'subtotal',
    'total amount', 'line total', 'extended', 'ext.',
    'product', 'code', 'sku', 'uom', 'unit',
}

# Palabras que identifican filas de resumen/total (descarta la fila completa)
_PALABRAS_TOTAL = {
    'total', 'subtotal', 'sub-total', 'sub total', 'gran total',
    'neto', 'bruto', 'efectivo', 'banco', 'cambio', 'abono', 'saldo',
    'descuento', 'iva', 'impuesto', 'igv', 'itbis',
    'total cantidad', 'vr descuento', 'vr impuesto',
}

# Celda puramente numérica/porcentual → no es un nombre de producto
_RE_SOLO_NUM = re.compile(r'^[\d.,\s%+\-/x×*()]+$')

# Código de referencia: varios formatos comunes
_RE_CODIGO_REF = re.compile(
    r'^[A-Z]{1,8}[-_./][\w]{2,}$'       # CRE-2589189, SKU.001, REF/123
    r'|^\d{4,}[-_/]\w+$'                 # 12345-001
    r'|^[A-Z]\d{4,}$'                    # A12345
    r'|^[A-Z]{2,}\d{3,}$',              # ABC1234
    re.IGNORECASE,
)

# Código de solo números (referencia interna del proveedor o EAN de 8 a 14):
# solo cuenta como código si va antes del nombre.
_RE_CODIGO_NUM = re.compile(r'\d{5,14}')

# Una medida pegada al número es parte del nombre («TERMO 500ML»), no la
# cantidad; las unidades de conteo («2und.») sí son cantidad.
_RE_MEDIDA = re.compile(r'\d+(?:[.,]\d+)?(?:ml|cc|gr?|kg|mg|cm|mm|mts?|lts?|oz)', re.IGNORECASE)

# Sufijos de unidad y moneda a eliminar antes de parsear números
_RE_STRIP_PREFIJO  = re.compile(
    r'^(?:GTQ|COP|MXN|USD|CLP|PEN|HNL|NIO|CRC|DOP|PYG|UYU|ARS|BOB|PAB'
    r'|Col\.?\$?|Q\.?|US\$?|\$|€|£|₡|¥|₹|Bs\.?)\s*',
    re.IGNORECASE,
)
_RE_STRIP_SUFIJO   = re.compile(
    # \s* permite espacio opcional; NO requiere \b al inicio para capturar "2und." además de "2 und."
    # (?=\s*$) garantiza que la unidad sea lo ÚLTIMO en la celda → sin falsos positivos
    r'\s*(?:und\.?|pcs?\.?|pzas?\.?|kg\.?|gr?\.?|lts?\.?|mls?\.?'
    r'|mts?\.?|cm\.?|m2|m3|caja|cajas|par|pares|rollo|rollos'
    r'|bolsa|bolsas|saco|sacos|bulto|bultos|dz|docenas?|pack|pqt\.?'
    r'|u\.)(?=\s*$)',
    re.IGNORECASE,
)


# ── Función central de limpieza numérica ──────────────────────────────────────

def _limpiar_numero(texto: str) -> float | None:
    """
    Parsea un número en cualquier formato regional a float:
      10.500      → 10500   (miles colombiano/europeo)
      10,500      → 10500   (miles americano)
      10.500,50   → 10500.5 (europeo con decimal)
      10,500.50   → 10500.5 (americano con decimal)
      10,5        → 10.5    (decimal europeo sin miles)
      10.5        → 10.5    (decimal americano sin miles)
      Q10.500     → 10500   (con símbolo de moneda)
      2 und.      → 2       (con unidad)
      0,0 %       → 0       (porcentaje)
    """
    s = (texto or '').strip()

    # Quitar prefijos de moneda y sufijos de unidad
    s = _RE_STRIP_PREFIJO.sub('', s)
    s = _RE_STRIP_SUFIJO.sub('', s).strip()
    # Quitar %, espacios internos residuales y signos
    s = re.sub(r'[%\s]', '', s)

    if not s:
        return None

    tiene_punto = '.' in s
    tiene_coma  = ',' in s

    if tiene_punto and tiene_coma:
        # Formato mixto: el separador que aparece ÚLTIMO es el decimal
        if s.rindex('.') > s.rindex(','):
            # US: 1,250.50 — eliminar comas
            s = s.replace(',', '')
        else:
            # Europeo: 1.250,50 — eliminar puntos, coma → punto
            s = s.replace('.', '').replace(',', '.')

    elif tiene_coma and not tiene_punto:
        # Solo coma: ¿decimal europeo (10,50) o miles US (10,500)?
        partes = s.split(',')
        if len(partes) == 2 and len(partes[-1]) <= 2:
            # 10,5 / 10,50 → decimal
            s = s.replace(',', '.')
        else:
            # 10,500 / 1,250,000 → miles
            s = s.replace(',', '')

    elif tiene_punto and not tiene_coma:
        # Solo punto: ¿miles colombiano (10.500) o decimal (10.5)?
        if re.fullmatch(r'\d{1,3}(\.\d{3})+', s):
            # Exactamente grupos de 3 → separador de miles
            s = s.replace('.', '')
        # else: decimal normal (10.5) o entero con punto (no common, dejar)

    try:
        return float(s)
    except ValueError:
        return None


# ── Algoritmo de matching cantidad-precio-subtotal ────────────────────────────

def _match_cant_precio(numeros: list[float]) -> tuple[float, float] | None:
    """
    Busca la pareja (cantidad, precio_unitario) en una lista de números
    de una fila de factura, usando el subtotal como validación.

    Estrategia en 2 pasadas:
    1. Match exacto: cant × precio ≈ subtotal  (±5%)
    2. Match con descuento: cant × precio > subtotal  (hasta 50% de descuento)

    Esto permite saltar la columna de nro. de ítem automáticamente.
    """
    n = len(numeros)
    if n < 2:
        return None

    # Pasada 1: match directo (sin descuento o descuento ya aplicado)
    if n >= 3:
        for i in range(n):
            for j in range(i + 1, n):
                c, pu = numeros[i], numeros[j]
                if c <= 0 or pu <= 0:
                    continue
                for k in range(j + 1, n):
                    sub = numeros[k]
                    if sub <= 0:
                        continue
                    ratio = abs(c * pu - sub) / max(sub, 0.01)
                    if ratio < 0.06:          # ±6% para redondeos de moneda
                        return (c, pu)

    # Pasada 2: tolerar descuento de hasta 50%
    if n >= 3:
        for i in range(n):
            for j in range(i + 1, n):
                c, pu = numeros[i], numeros[j]
                if c <= 0 or pu <= 0:
                    continue
                esperado = c * pu
                for k in range(j + 1, n):
                    sub = numeros[k]
                    if sub <= 0:
                        continue
                    if esperado > sub:
                        disc = (esperado - sub) / esperado
                        if disc <= 0.50:
                            return (c, pu)

    # Fallback: usar los dos primeros números positivos
    positivos = [n for n in numeros if n > 0]
    if len(positivos) >= 2:
        return (positivos[0], positivos[1])
    if len(positivos) == 1:
        return (positivos[0], 0.0)

    return None


# ── Parser de filas de tabla ──────────────────────────────────────────────────

def _candidatos_nombre(celdas: list[str]) -> list[str]:
    """
    Devuelve celdas que podrían contener el nombre del producto.
    Excluye: celdas cortas, encabezados conocidos, celdas puramente numéricas.
    """
    result = []
    for c in celdas:
        if not c or len(c) < 2:
            continue
        cl = c.lower().strip()
        if cl in _SKIP_HEADERS:
            continue
        # Celda es solo números/porcentajes/operadores
        if _RE_SOLO_NUM.match(c):
            continue
        # Celda que empieza con número y tiene solo dígitos y separadores (ej: "10.500")
        if _limpiar_numero(c) is not None and not re.search(r'[a-záéíóúüñA-Z]', c):
            continue
        result.append(c)
    return result


def _es_fila_total(celdas: list[str]) -> bool:
    """True si la fila parece ser una línea de total/resumen, no un producto."""
    for c in celdas:
        cl = (c or '').lower().strip()
        if cl in _PALABRAS_TOTAL:
            return True
        # "Total: 230.000" o "Vr Descuento: 0"
        if re.match(r'^(?:total|subtotal|descuento|iva|impuesto)\b', cl):
            return True
    return False


def _fila_a_producto(fila: list) -> dict | None:
    """Interpreta una fila de tabla pdfplumber como un producto de factura."""
    if not fila:
        return None

    celdas = [str(c or '').strip() for c in fila]

    # Descarta filas de total/resumen
    if _es_fila_total(celdas):
        return None

    candidatos = _candidatos_nombre(celdas)
    if not candidatos:
        return None

    # Clasifica candidatos: con espacio (descripción) vs código vs texto simple
    con_espacio = [c for c in candidatos if ' ' in c]
    codigos     = [c for c in candidatos if _RE_CODIGO_REF.match(c)]
    sin_espacio = [c for c in candidatos
                   if ' ' not in c and not _RE_CODIGO_REF.match(c)]

    if con_espacio:
        descripcion = max(con_espacio, key=len)
    elif sin_espacio:
        descripcion = max(sin_espacio, key=len)
    else:
        descripcion = None

    # El código del proveedor va aparte (para la libreta), no pegado al
    # nombre. Puede ser «CRE-2589189» o solo números (102345, un EAN):
    # una celda de 5 a 14 dígitos antes de la descripción es el código, no
    # una cantidad ni un precio.
    pos_desc = celdas.index(descripcion) if descripcion in celdas else len(celdas)
    codigo_num = [i for i, c in enumerate(celdas[:pos_desc]) if _RE_CODIGO_NUM.fullmatch(c)]
    codigo_ref = codigos[0] if codigos else (celdas[codigo_num[0]] if codigo_num else '')
    if descripcion:
        nombre = descripcion
    elif codigo_ref:
        nombre = codigo_ref
    else:
        return None

    if nombre.lower().strip() in _SKIP_HEADERS:
        return None

    # Extraer todos los valores numéricos de la fila (sin la celda del código)
    numeros = [n for i, c in enumerate(celdas)
               if i not in codigo_num and (n := _limpiar_numero(c)) is not None and n > 0]

    match = _match_cant_precio(numeros)
    if match is None:
        return None

    cantidad, precio_unitario = match

    # Descarta filas de resumen que se colaron (ej: "Total Cantidad: 22")
    if precio_unitario == 0 and cantidad > 50_000:
        return None

    return {
        'nombre':          nombre,
        'codigo':          normalizar_codigo(codigo_ref),
        'cantidad':        cantidad,
        'precio_unitario': precio_unitario,
    }


# ── Parser de texto libre (fallback cuando no hay tabla) ─────────────────────

def _linea_texto_a_producto(linea: str) -> dict | None:
    """
    Extrae un producto de una línea de texto libre cuando pdfplumber
    no detectó tablas. Tokeniza la línea y aplica la misma lógica de
    matching que el parser de tablas.
    """
    linea = linea.strip()
    if not linea or len(linea) < 5:
        return None

    tokens = linea.split()

    # Saltar número(s) de ítem al inicio: "1 CRE-... NOMBRE 2 10.500 ..."
    # Un número de ítem es un entero pequeño (≤ 4 dígitos) sin separadores
    inicio = 0
    while inicio < len(tokens) and re.fullmatch(r'\d{1,4}', tokens[inicio]):
        inicio += 1
    tokens = tokens[inicio:]

    # El código del proveedor antes del nombre: «PRV-0117 DIADEMA…»,
    # «102345 BALACA…» o un EAN. Antes, un código de solo números hacía
    # que la línea se perdiera entera.
    codigo = ''
    if tokens and (_RE_CODIGO_REF.match(tokens[0]) or _RE_CODIGO_NUM.fullmatch(tokens[0])):
        codigo, tokens = tokens[0], tokens[1:]

    # Acumula tokens de texto al inicio hasta encontrar el primer número
    nombre_tokens = []
    resto_tokens  = []
    en_nombre     = True

    for tok in tokens:
        if en_nombre and (_limpiar_numero(tok) is None or _RE_MEDIDA.fullmatch(tok)):
            if not codigo and _RE_CODIGO_REF.match(tok):
                codigo = tok          # «DIADEMA PRV-0117 48 …»: el código no es nombre
                continue
            nombre_tokens.append(tok)
        else:
            en_nombre = False
            resto_tokens.append(tok)

    nombre = ' '.join(nombre_tokens).strip()
    if not nombre or len(nombre) < 2:
        return None
    if nombre.lower() in _SKIP_HEADERS:
        return None
    if _es_fila_total([nombre]):
        return None
    # Líneas de metadatos: etiquetas ("Nit:", "Ciudad:") o campos múltiples ("A / B")
    if nombre.endswith(':') or ' / ' in nombre:
        return None

    numeros = [n for t in resto_tokens if (n := _limpiar_numero(t)) is not None and n > 0]

    match = _match_cant_precio(numeros)
    if match is None:
        return None

    cantidad, precio_unitario = match
    return {
        'nombre':          nombre,
        'codigo':          normalizar_codigo(codigo),
        'cantidad':        cantidad,
        'precio_unitario': precio_unitario,
    }


# ── Cuentas por Pagar ─────────────────────────────────────────
class CuentasPagarView(APIView):
    """
    GET /api/proveedores/cuentas-pagar/
    Lista compras a crédito no pagadas, agrupadas por proveedor.
    Parámetros: tienda_id (opcional), vencidas=1 (solo las vencidas).
    """
    permission_classes = [EsAdminOSupervisor]

    def get(self, request):
        from django.utils import timezone as tz

        tienda_id = request.query_params.get("tienda_id")
        solo_vencidas = request.query_params.get("vencidas") == "1"

        qs = Compra.objects.filter(a_credito=True, pagado=False, estado="recibida")
        qs = scope_qs(request, qs, campo_empresa="proveedor__empresa", tienda_id=tienda_id)

        if solo_vencidas:
            qs = qs.filter(fecha_vencimiento__lt=tz.localdate())

        hoy = tz.localdate()
        compras = []
        total_deuda = 0.0
        qs = qs.prefetch_related("detalles__distribuciones__tienda")
        for c in qs.select_related("proveedor", "tienda").order_by("fecha_vencimiento"):
            dias_vencido = (hoy - c.fecha_vencimiento).days if c.fecha_vencimiento else None
            vencida = dias_vencido is not None and dias_vencido > 0
            # A dónde fue lo que llegó (tiendas y bodega), para la lista compacta.
            va_para = []
            for d in c.detalles.all():
                for dist in d.distribuciones.all():
                    if dist.cantidad_recibida > 0 and dist.tienda.nombre not in va_para:
                        va_para.append(dist.tienda.nombre)
            if not va_para and c.tienda:
                va_para = [c.tienda.nombre]
            compras.append({
                "id":               c.id,
                "numero_orden":     c.numero_orden,
                "proveedor_id":     c.proveedor_id,
                "proveedor_nombre": c.proveedor.nombre,
                "tienda_id":        c.tienda_id,
                "tienda_nombre":    c.tienda.nombre if c.tienda else "Multi-tienda",
                "total":            float(c.total),
                "fecha_orden":      tz.localdate(c.fecha_orden).isoformat(),
                "fecha_recepcion":  tz.localdate(c.fecha_recepcion).isoformat() if c.fecha_recepcion else None,
                "va_para":          va_para,
                "fecha_vencimiento": c.fecha_vencimiento.isoformat() if c.fecha_vencimiento else None,
                "dias_vencido":     dias_vencido,
                "vencida":          vencida,
            })
            total_deuda += float(c.total)

        # A crédito pero todavía sin recibir: se verán, sin botón de pagar.
        pendientes = scope_qs(
            request,
            Compra.objects.filter(a_credito=True, pagado=False, estado__in=["pendiente", "parcial"]),
            campo_empresa="proveedor__empresa", tienda_id=tienda_id)
        por_recibir = [{
            "id":                c.id,
            "numero_orden":      c.numero_orden,
            "proveedor_id":      c.proveedor_id,
            "proveedor_nombre":  c.proveedor.nombre,
            "total":             float(c.total),
            "fecha_vencimiento": c.fecha_vencimiento.isoformat() if c.fecha_vencimiento else None,
        } for c in pendientes.select_related("proveedor").order_by("fecha_vencimiento")]

        return Response({
            "total_deuda": round(total_deuda, 2),
            "cantidad":    len(compras),
            "compras":     compras,
            "por_recibir": por_recibir,
        })


class MarcarPagadaView(APIView):
    """
    PATCH /api/proveedores/compras/<pk>/marcar-pagada/
    Marca una compra a crédito como pagada.
    """
    permission_classes = [EsAdminOSupervisor]

    def patch(self, request, pk):
        if es_superadmin(request):
            compra = Compra.objects.filter(pk=pk).first()
        else:
            empresa = get_empresa(request)
            compra = Compra.objects.filter(pk=pk, proveedor__empresa=empresa).first()
        if not compra:
            return Response({"error": "Compra no encontrada."}, status=404)

        if not compra.a_credito:
            return Response({"error": "Esta compra no es a crédito."}, status=400)
        if compra.pagado:
            return Response({"error": "Esta compra ya está pagada."}, status=400)
        if compra.estado != "recibida":
            return Response({"error": "Primero recibe la mercancía; después se paga."}, status=400)

        with transaction.atomic():
            tienda = tienda_de_compra(compra)
            if tienda is not None and compra.total > 0:
                registrar_pago_proveedor(request, compra, tienda, request.data)
            compra.pagado = True
            compra.save(update_fields=["pagado"])
        return Response({"id": compra.id, "pagado": True})
