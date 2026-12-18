"""Devolver o volver a cambiar lo que se llevó en un cambio.

Un cambio (DEV-12) es como una venta nueva: lo que el cliente se llevó no está
en la factura original, así que antes no había forma de devolverlo. Aquí el
cambio hace de «factura»: se lee lo que se llevó (sus reemplazos) y se procesa
igual que un separado pagado (ver separados.procesar_cambio).

• La plata y el bono salen de la Devolucion nueva, que apunta al cambio con
  «cambio_origen». La caja la cuenta por tienda y hora, como las demás.
• Lo que se pagó con bono en la compra original sigue volviendo como bono.
• Si la factura original es a crédito y todavía se debe, no se devuelve plata.
"""
from decimal import Decimal
from types import SimpleNamespace

from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone
from django.utils.dateparse import parse_date
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from core.permissions import EsAdminSupervisorOCajero, es_superadmin, get_empresa

from . import reglas
from .models import Devolucion
from .reglas import CERO, Rechazo
from .separados import _bono_pendiente, _ya_devuelto, procesar_cambio
from .views import _Rechazo, _es_otra_tienda


def _numero(valor) -> int | None:
    """12, "12", "DEV-12", "dev12" → 12."""
    texto = str(valor or "").strip().lower().replace("dev", "").lstrip("-").strip()
    return int(texto) if texto.isdigit() else None


def _raiz(dev):
    """La venta o el separado de donde viene toda la cadena de cambios."""
    for _ in range(100):
        if not dev.cambio_origen_id:
            break
        dev = dev.cambio_origen
    return dev


def _cadena(raiz) -> list[int]:
    """Ids de todos los cambios que cuelgan de la raíz (sin la raíz)."""
    ids, frente = [], [raiz.id]
    while frente:
        hijos = list(Devolucion.objects.filter(cambio_origen_id__in=frente).values_list("id", flat=True))
        ids += hijos
        frente = hijos
    return ids


def _lo_que_se_llevo(cambio):
    """{producto_id: cantidad}, {producto_id: precio}, {producto_id: nombre}."""
    cant, precio, nombre = {}, {}, {}
    reemplazos = list(cambio.reemplazos.select_related("producto"))
    if reemplazos:
        for r in reemplazos:
            cant[r.producto_id] = cant.get(r.producto_id, CERO) + r.cantidad
            precio[r.producto_id] = r.precio_unitario
            nombre[r.producto_id] = r.producto.nombre
    elif cambio.producto_reemplazo_id and cambio.cantidad_reemplazo:
        # Cambios viejos: un solo producto guardado en la devolución.
        c = cambio.cantidad_reemplazo
        cant[cambio.producto_reemplazo_id] = c
        precio[cambio.producto_reemplazo_id] = ((cambio.total_reemplazo or CERO) / c).quantize(Decimal("0.01"))
        nombre[cambio.producto_reemplazo_id] = cambio.producto_reemplazo.nombre
    return cant, precio, nombre


def _buscar_cambio(request, valor, bloquear=False):
    pk = _numero(valor)
    if pk is None:
        raise Rechazo("Número de cambio inválido.", status=404)
    qs = Devolucion.objects.select_related(
        "tienda", "venta__cliente", "separado__cliente", "producto_reemplazo", "cambio_origen")
    if bloquear:
        qs = qs.select_for_update(of=("self",))
    if not es_superadmin(request):
        qs = qs.filter(tienda__empresa=get_empresa(request))
    cambio = qs.filter(pk=pk).first()
    if cambio is None:
        raise Rechazo(f"No encontré el DEV-{pk}.", status=404)
    if (request.user.rol in ("supervisor", "cajero")
            and _es_otra_tienda(request.user, cambio.tienda_id)):
        raise Rechazo("Ese cambio es de otra tienda.", status=403)
    if cambio.tipo != "cambio":
        raise Rechazo(f"El DEV-{pk} fue una devolución, no un cambio: no se llevó nada.")
    if cambio.estado != "procesada":
        raise Rechazo(f"El DEV-{pk} está cancelado.")
    return cambio


def origen_cambio(request, valor, bloquear=False):
    """El cambio DEV-<id>, listo para procesar_cambio."""
    cambio = _buscar_cambio(request, valor, bloquear)
    cant, precio, nombre = _lo_que_se_llevo(cambio)
    if not cant:
        raise Rechazo(f"En el DEV-{cambio.id} no quedó registrado qué se llevó.")

    raiz = _raiz(cambio)
    if raiz.venta_id:
        bono = reglas.bono_pendiente_de_volver(raiz.venta)
    elif raiz.separado_id:
        bono = _bono_pendiente(raiz.separado)
    else:
        bono = CERO
    cadena = _cadena(raiz)
    if bono > 0 and cadena:
        vuelto = (Devolucion.objects.filter(pk__in=cadena, estado="procesada")
                  .aggregate(t=Sum("a_bono"))["t"] or CERO)
        bono = max(CERO, bono - vuelto)

    saldo, ref_credito = CERO, ""
    venta = raiz.venta if raiz.venta_id else None
    if venta is not None and venta.a_credito and venta.saldo_pendiente > 0:
        saldo, ref_credito = venta.saldo_pendiente, venta.numero_factura

    return SimpleNamespace(
        nombre="cambio", tienda=cambio.tienda, cliente=cambio.cliente,
        cant=cant, precio=precio, nombres=nombre, cambio=cambio,
        ya_devuelto=_ya_devuelto(devolucion__cambio_origen=cambio),
        bono_pendiente=bono, saldo_credito=saldo, credito_ref=ref_credito,
        crear={"cambio_origen": cambio})


class DesdeCambioView(APIView):
    """POST /api/devoluciones/desde-cambio/

    Igual que /separado/, pero con "cambio": 12 (o "DEV-12") en lugar de
    "separado". Lo que trae tiene que ser algo que se llevó en ese cambio.
    """
    permission_classes = [EsAdminSupervisorOCajero]

    @transaction.atomic
    def post(self, request):
        try:
            return procesar_cambio(request, origen_cambio(request, request.data.get("cambio"), bloquear=True))
        except Rechazo as e:
            transaction.set_rollback(True)
            return Response({"error": e.mensaje}, status=e.status)
        except _Rechazo as e:
            transaction.set_rollback(True)
            return Response({"error": e.mensaje}, status=status.HTTP_400_BAD_REQUEST)


class CambioDisponibleView(APIView):
    """GET /api/devoluciones/cambio/<id>/disponible/

    Lo que todavía se puede devolver o cambiar de lo que se llevó en un
    cambio, con la misma forma que /ventas/<id>/disponible-devolucion/.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request, pk):
        try:
            o = origen_cambio(request, pk)
        except Rechazo as e:
            return Response({"error": e.mensaje}, status=e.status)
        cambio = o.cambio
        productos = []
        for pid, c in o.cant.items():
            devuelto = o.ya_devuelto.get(pid, CERO)
            if c - devuelto > 0:
                productos.append({
                    "producto_id": pid, "producto_nombre": o.nombres[pid],
                    "precio_unitario": float(o.precio[pid]), "cantidad_vendida": float(c),
                    "ya_devuelta": float(devuelto), "disponible": float(c - devuelto),
                })
        cliente = o.cliente
        return Response({
            "venta_id": cambio.id,
            "cambio": True,
            "numero_factura": f"DEV-{cambio.id}",
            "origen": cambio.referencia,
            "fecha": timezone.localdate(cambio.created_at).isoformat(),
            "total": float(sum((o.cant[p] * o.precio[p] for p in o.cant), CERO)),
            "productos": productos,
            "todos_devueltos": len(productos) == 0,
            "a_credito": o.saldo_credito > 0,
            "saldo_pendiente": float(o.saldo_credito),
            "cliente_nombre": str(cliente) if cliente else "Consumidor final",
            "cliente_id": cliente.id if cliente else None,
            "pagado_con_bono": float(o.bono_pendiente),
        })


class CambiosRecientesView(APIView):
    """GET /api/devoluciones/cambio/recientes/?tienda_id=&fecha=AAAA-MM-DD&q=

    Cambios procesados, con la misma forma que la lista de ventas de
    Devoluciones, para que el mostrador los muestre como una compra más.
    «q» busca por número (12, DEV-12) o por cliente, en todas las fechas.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        qs = (Devolucion.objects.filter(tipo="cambio", estado="procesada")
              .select_related("venta__cliente", "separado__cliente", "producto_reemplazo",
                              "cambio_origen__venta__cliente", "cambio_origen__separado__cliente")
              .prefetch_related("reemplazos__producto"))
        if not es_superadmin(request):
            qs = qs.filter(tienda__empresa=get_empresa(request))
        if request.user.rol in ("supervisor", "cajero") and request.user.tienda_id:
            qs = qs.filter(tienda_id=request.user.tienda_id)
        elif tienda_id := request.query_params.get("tienda_id"):
            qs = qs.filter(tienda_id=tienda_id)
        q = (request.query_params.get("q") or "").strip()
        fecha = parse_date(request.query_params.get("fecha") or "")
        if q:
            filtro = Q()
            for campo in ("venta__cliente", "separado__cliente", "cambio_origen__venta__cliente",
                          "cambio_origen__separado__cliente"):
                filtro |= (Q(**{f"{campo}__nombre__icontains": q}) | Q(**{f"{campo}__apellido__icontains": q})
                           | Q(**{f"{campo}__cedula_nit__icontains": q}))
            if (n := _numero(q)) is not None:
                filtro |= Q(pk=n)
            qs = qs.filter(filtro)
        elif fecha:
            qs = qs.filter(created_at__date=fecha)
        datos = []
        for d in qs.order_by("-created_at")[:40]:
            cant, precio, nombre = _lo_que_se_llevo(d)
            if not cant:
                continue
            cliente = d.cliente
            datos.append({
                "id": d.id,
                "cambio": True,
                "numero_factura": f"DEV-{d.id}",
                "origen": d.referencia,
                "cliente_nombre": str(cliente) if cliente else "Consumidor final",
                "total": float(sum((cant[p] * precio[p] for p in cant), CERO)),
                "estado": "completada",
                "created_at": timezone.localtime(d.created_at).isoformat(),
                "productos": [
                    nombre[p] + (f" ×{cant[p].normalize():f}" if cant[p] != 1 else "") for p in cant
                ],
            })
        return Response(datos)
