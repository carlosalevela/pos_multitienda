"""Cambios y devoluciones de un separado ya pagado.

Un separado pagado no tiene factura (FAC): la plata entró como abonos. Antes
Devoluciones solo trabajaba con facturas y no había forma de cambiar lo de un
separado pagado. Aquí se hace igual que con una venta:

• Lo que trae el cliente vuelve al inventario (o a averías si viene dañado).
• Lo que se lleva sale del inventario.
• La plata queda en la Devolucion (diferencia cobrada, plata devuelta o bono),
  y la caja la cuenta desde ahí, igual que los cambios de ventas. Por eso aquí
  NO se crea un MovimientoCaja ni un AbonoSeparado: se contaría dos veces.
• El precio de lo que trae es el del separado, no el que mande la app.
"""
import re
from decimal import Decimal
from types import SimpleNamespace

from django.db import transaction
from django.db.models import Max, Q, Sum
from django.utils import timezone
from django.utils.dateparse import parse_date
from rest_framework import status
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from clientes.models import AbonoSeparado, Separado
from core.permissions import EsAdminSupervisorOCajero, es_superadmin, get_empresa
from productos.models import Inventario, MovimientoInventario, Producto

from . import reglas
from .models import Devolucion, DetalleDevolucion, DetalleReemplazo
from .reglas import CERO, Rechazo
from .serializers import DevolucionSerializer
from .views import (
    _Rechazo, _cuenta_de_tienda, _datos_bono, _es_otra_tienda, _exigir_caja,
    _restaurar_stock_cambio,
)

METODOS_PLATA = ("efectivo", "transferencia", "tarjeta")


def _dec(valor, error):
    try:
        return Decimal(str(valor))
    except (TypeError, ValueError, ArithmeticError):
        raise Rechazo(error)


def _bono_pendiente(separado) -> Decimal:
    """Lo que se abonó con bono y todavía no ha vuelto como saldo a favor:
    eso nunca se devuelve en plata."""
    pagado = (AbonoSeparado.objects.filter(separado=separado, metodo_pago__startswith="bono")
              .aggregate(t=Sum("monto"))["t"] or CERO)
    vuelto = (Devolucion.objects.filter(separado=separado, estado="procesada")
              .aggregate(t=Sum("a_bono"))["t"] or CERO)
    return max(CERO, pagado - vuelto)


class CambioSeparadoView(APIView):
    """POST /api/devoluciones/separado/

    {
      "separado": 58,
      "detalles": [{"producto": 10, "cantidad": 2, "estado": "bueno"|"danado", "motivo": "..."}],
      "productos_reemplazo": [{"producto": 33, "cantidad": 1}],   // vacío = devolución
      "metodo_pago_diferencia": "efectivo", "monto_recibido": 20000, "cuenta_destino": 3,
      "destino_diferencia": "bono"|"plata",       // si lo nuevo vale menos o es devolución
      "motivo_plata": "...", "autoriza_id": 4, "autoriza_password": "...",
      "observaciones": "..."
    }
    """
    permission_classes = [EsAdminSupervisorOCajero]

    @transaction.atomic
    def post(self, request):
        try:
            return self._procesar(request)
        except Rechazo as e:
            transaction.set_rollback(True)
            return Response({"error": e.mensaje}, status=e.status)
        except _Rechazo as e:
            transaction.set_rollback(True)
            return Response({"error": e.mensaje}, status=status.HTTP_400_BAD_REQUEST)

    def _procesar(self, request):
        return procesar_cambio(request, origen_separado(request, request.data.get("separado")))


def origen_separado(request, sep_id):
    """El separado pagado, listo para procesar_cambio."""
    filtro = {"pk": sep_id}
    if not es_superadmin(request):
        filtro["tienda__empresa"] = get_empresa(request)
    try:
        separado = (Separado.objects.select_for_update()
                    .select_related("tienda", "cliente").get(**filtro))
    except (Separado.DoesNotExist, TypeError, ValueError):
        raise Rechazo("Separado no encontrado.", status=404)

    if (request.user.rol in ("supervisor", "cajero")
            and _es_otra_tienda(request.user, separado.tienda_id)):
        raise Rechazo("Ese separado es de otra tienda.", status=403)
    if separado.estado != "pagado":
        raise Rechazo("Solo se puede cambiar un separado pagado completo. "
                      + ("Todavía le falta plata: cámbialo desde Separados."
                         if separado.estado == "activo" else f"Este está {separado.estado}."))
    cant, precio = {}, {}
    for d in separado.detalles.all():
        cant[d.producto_id] = cant.get(d.producto_id, CERO) + d.cantidad
        precio[d.producto_id] = d.precio_unitario
    return SimpleNamespace(
        nombre="separado", tienda=separado.tienda, cliente=separado.cliente,
        cant=cant, precio=precio,
        ya_devuelto=_ya_devuelto(devolucion__separado=separado),
        bono_pendiente=_bono_pendiente(separado),
        saldo_credito=CERO, credito_ref="",
        crear={"separado": separado})


def _ya_devuelto(**filtro) -> dict:
    return {
        r["producto_id"]: r["t"] for r in
        DetalleDevolucion.objects.filter(devolucion__estado="procesada", **filtro)
        .values("producto_id").annotate(t=Sum("cantidad"))
    }


def procesar_cambio(request, origen):
    """Cambio o devolución de lo que vino en un separado pagado o de lo que
    se llevó en un cambio anterior. «origen» dice de dónde: tienda, cliente,
    cantidades y precios, lo ya devuelto y el bono pendiente."""
    datos = request.data
    tienda = origen.tienda
    separado_cant, precio, ya_devuelto = origen.cant, origen.precio, origen.ya_devuelto

    # ── Lo que trae: debe estar en el origen y no haberse devuelto ya ──
    trae = []
    vistos = set()
    for item in datos.get("detalles") or []:
        if not isinstance(item, dict):
            raise Rechazo("Datos de detalle inválidos.")
        try:
            prod_id = int(item.get("producto", 0))
        except (TypeError, ValueError):
            raise Rechazo("Datos de detalle inválidos.")
        if prod_id not in separado_cant:
            raise Rechazo(f"El producto {prod_id} no está en este {origen.nombre}.")
        if prod_id in vistos:
            raise Rechazo("No repitas el mismo producto.")
        vistos.add(prod_id)
        cantidad = _dec(item.get("cantidad"), "Cantidad inválida.")
        if cantidad <= 0:
            raise Rechazo("La cantidad debe ser mayor a 0.")
        quedan = separado_cant[prod_id] - ya_devuelto.get(prod_id, CERO)
        if cantidad > quedan:
            raise Rechazo(f"De ese producto solo quedan {quedan:g} por devolver.")
        trae.append({
            "producto_id": prod_id, "cantidad": cantidad, "precio": precio[prod_id],
            "a_averias": item.get("estado", "danado") != "bueno",
            "motivo": str(item.get("motivo") or "")[:200],
        })
    if not trae:
        raise Rechazo("Marca al menos un producto que trae el cliente.")
    total_devuelto = sum((t["cantidad"] * t["precio"] for t in trae), CERO)

    # ── Lo que se lleva ──
    lleva = []
    for item in datos.get("productos_reemplazo") or []:
        try:
            prod_id = int(item.get("producto", 0))
        except (TypeError, ValueError, AttributeError):
            raise Rechazo("Producto de reemplazo inválido.")
        cant = _dec(item.get("cantidad"), "Cantidad de reemplazo inválida.")
        if cant <= 0:
            raise Rechazo("La cantidad de lo que se lleva debe ser mayor a 0.")
        prod = Producto.objects.filter(pk=prod_id, activo=True, empresa_id=tienda.empresa_id).first()
        if prod is None:
            raise Rechazo(f"Producto {prod_id} no encontrado.", status=404)
        inv = Inventario.objects.select_for_update().filter(producto=prod, tienda=tienda).first()
        if inv is None:
            raise Rechazo(f"'{prod.nombre}' no tiene inventario en esta tienda.")
        vuelve = sum((t["cantidad"] for t in trae
                      if t["producto_id"] == prod.id and not t["a_averias"]), CERO)
        if inv.stock_actual + vuelve < cant:
            raise Rechazo(f"No alcanza '{prod.nombre}': hay {inv.stock_actual:g}.")
        lleva.append({"producto": prod, "inventario": inv, "cantidad": cant,
                      "precio": prod.precio_venta, "subtotal": prod.precio_venta * cant})
    total_reemplazo = sum((r["subtotal"] for r in lleva), CERO)
    es_cambio = bool(lleva)

    diferencia = total_reemplazo - total_devuelto
    metodo = datos.get("metodo_pago_diferencia") or ""
    config = reglas.config_de(tienda)
    monto_recibido = None
    cambio_entregado = CERO
    a_bono = plata = CERO
    autorizado_por, motivo_plata = None, ""
    cuenta = None

    if diferencia > 0:
        # El cliente paga la diferencia.
        if metodo not in METODOS_PLATA:
            raise Rechazo("Elige cómo paga la diferencia.")
        monto_recibido = _dec(datos.get("monto_recibido", diferencia), "El monto recibido es inválido.")
        if monto_recibido < diferencia:
            raise Rechazo(f"Lo recibido no alcanza para la diferencia de {diferencia:,.0f}.".replace(",", "."))
        if metodo == "efectivo":
            _exigir_caja(tienda)
            cambio_entregado = monto_recibido - diferencia
        else:
            cuenta = _cuenta_de_tienda(datos.get("cuenta_destino"), tienda)
        tipo_dif = "cobrar"
    elif diferencia < 0:
        # Se le reconoce plata al cliente: primero lo que pagó con bono
        # vuelve como bono; el resto como diga la tienda.
        debe = -diferencia
        forzado = min(debe, origen.bono_pendiente)
        libre = debe - forzado
        if libre > 0 and origen.saldo_credito > 0:
            raise Rechazo(f"La factura {origen.credito_ref} todavía tiene "
                          f"{origen.saldo_credito:,.0f} por pagar.".replace(",", ".")
                          + " Que termine de pagarla antes de devolverle plata.")
        destino = datos.get("destino_diferencia") or ("plata" if metodo else "")
        plata_ok = config.politica_plata != "no" and (config.favor_en_plata or not es_cambio)
        if libre > 0:
            if destino == "bono":
                if not config.favor_en_bono:
                    raise Rechazo("En esta tienda no se deja saldo a favor.")
            elif destino == "plata":
                if not plata_ok:
                    raise Rechazo("En esta tienda no se devuelve plata."
                                  + (" Déjalo como saldo a favor." if config.favor_en_bono else ""))
                if metodo not in METODOS_PLATA:
                    raise Rechazo("Elige cómo se le devuelve la plata.")
                autorizado_por, motivo_plata = reglas.autorizar_plata(request, tienda, config)
                if metodo == "efectivo":
                    _exigir_caja(tienda)
                else:
                    cuenta = _cuenta_de_tienda(datos.get("cuenta_destino"), tienda)
            else:
                raise Rechazo("Elige qué hacer con la plata: saldo a favor o devolverla.")
        a_bono = forzado + (libre if destino == "bono" else CERO)
        plata = libre if destino == "plata" else CERO
        tipo_dif = "devolver" if plata > 0 else ("saldo_favor" if a_bono > 0 else "exacto")
        if plata <= 0:
            metodo = ""
    else:
        tipo_dif, metodo = "exacto", ""

    motivo_cambio = "averia" if any(t["a_averias"] for t in trae) else "gusto"
    if es_cambio:
        metodo_devolucion = metodo if (plata > 0 and metodo) else ("saldo_favor" if a_bono > 0 else "efectivo")
    else:
        metodo_devolucion = metodo if plata > 0 else "saldo_favor"
    devolucion = Devolucion.objects.create(
        **origen.crear, tienda=tienda, empleado=request.user,
        tipo="cambio" if es_cambio else "devolucion",
        estado="procesada",
        total_devuelto=total_devuelto,
        metodo_devolucion=metodo_devolucion,
        observaciones=str(datos.get("observaciones") or "")[:1000],
        motivo_cambio=motivo_cambio if es_cambio else "",
        producto_reemplazo=lleva[0]["producto"] if es_cambio else None,
        cantidad_reemplazo=lleva[0]["cantidad"] if es_cambio else None,
        total_reemplazo=total_reemplazo if es_cambio else None,
        diferencia=(diferencia if diferencia > 0 else plata if plata > 0 else a_bono) if es_cambio else None,
        tipo_diferencia=tipo_dif if es_cambio else "",
        metodo_pago_diferencia=metodo if es_cambio else "",
        monto_recibido=monto_recibido,
        cambio_entregado=cambio_entregado,
        cuenta_destino=cuenta,
        a_bono=a_bono,
        autorizado_por=autorizado_por,
        motivo_plata=motivo_plata,
    )
    DetalleDevolucion.objects.bulk_create([
        DetalleDevolucion(devolucion=devolucion, producto_id=t["producto_id"], cantidad=t["cantidad"],
                          precio_unitario=t["precio"], subtotal=t["cantidad"] * t["precio"],
                          motivo=t["motivo"], a_averias=t["a_averias"])
        for t in trae
    ])
    ref = SimpleNamespace(numero_factura=devolucion.referencia)
    _restaurar_stock_cambio(devolucion, request.user, ref)

    DetalleReemplazo.objects.bulk_create([
        DetalleReemplazo(devolucion=devolucion, producto=r["producto"], cantidad=r["cantidad"],
                         precio_unitario=r["precio"], subtotal=r["subtotal"])
        for r in lleva
    ])
    for r in lleva:
        inv = r["inventario"]
        inv.refresh_from_db(fields=["stock_actual"])   # por si trajo el mismo producto
        inv.stock_actual -= r["cantidad"]
        inv.save(update_fields=["stock_actual"])
        MovimientoInventario.objects.create(
            producto=r["producto"], tienda=tienda, empleado=request.user, tipo="salida",
            cantidad=r["cantidad"], referencia_tipo="cambio", referencia_id=devolucion.id,
            observacion=f"Cambio DEV-{devolucion.id} | {devolucion.referencia}")

    bono = None
    if a_bono > 0:
        bono = reglas.crear_bono_favor(SimpleNamespace(cliente=origen.cliente), tienda, a_bono, config)
        devolucion.bono_favor = bono
        devolucion.save(update_fields=["bono_favor"])

    return Response({
        "detail": "Cambio hecho." if es_cambio else "Devolución hecha.",
        "devolucion_id": devolucion.id,
        "venta": devolucion.referencia,
        "tipo": devolucion.tipo,
        "total_devuelto": float(total_devuelto),
        "total_reemplazo": float(total_reemplazo),
        "diferencia": float(devolucion.diferencia or 0),
        "tipo_diferencia": tipo_dif,
        "metodo_pago_diferencia": metodo or None,
        "monto_recibido": float(monto_recibido) if monto_recibido is not None else None,
        "cambio_entregado": float(cambio_entregado),
        "reembolsado": float(plata),
        "a_bono": float(a_bono),
        **_datos_bono(bono),
        "data": DevolucionSerializer(devolucion, context={"request": request}).data,
    }, status=status.HTTP_201_CREATED)



def _ref(sep_id) -> str:
    return f"SEP-{sep_id:06d}"


def _separados_visibles(request):
    qs = Separado.objects.filter(estado="pagado").select_related("cliente")
    if not es_superadmin(request):
        qs = qs.filter(tienda__empresa=get_empresa(request))
    if request.user.rol in ("supervisor", "cajero") and request.user.tienda_id:
        qs = qs.filter(tienda_id=request.user.tienda_id)
    else:
        tienda_id = request.query_params.get("tienda_id")
        if tienda_id:
            qs = qs.filter(tienda_id=tienda_id)
    return qs


class SeparadosPagadosView(APIView):
    """GET /api/devoluciones/separado/pagados/?tienda_id=&fecha=AAAA-MM-DD&q=

    Separados pagados completos, con la misma forma que la lista de ventas
    de Devoluciones. «fecha» = el día en que quedó pagado (último abono).
    «q» busca por número (58, SEP-58, SEP-000058) o por cliente, en todas
    las fechas.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        qs = (_separados_visibles(request).annotate(pagado_en=Max("abonos__created_at"))
              .prefetch_related("detalles__producto"))
        q = (request.query_params.get("q") or "").strip()
        fecha = parse_date(request.query_params.get("fecha") or "")
        if q:
            numero = re.sub(r"^sep-?", "", q, flags=re.I).lstrip("0")
            filtro = (Q(cliente__nombre__icontains=q) | Q(cliente__apellido__icontains=q)
                      | Q(cliente__cedula_nit__icontains=q))
            if numero.isdigit():
                filtro |= Q(pk=int(numero))
            qs = qs.filter(filtro)
        elif fecha:
            qs = qs.filter(pagado_en__date=fecha)
        datos = []
        for s in qs.order_by("-pagado_en")[:40]:
            cuando = s.pagado_en or s.created_at
            datos.append({
                "id": s.id,
                "separado": True,
                "numero_factura": _ref(s.id),
                "cliente_nombre": str(s.cliente),
                "total": float(s.total),
                "estado": "pagado",
                "created_at": timezone.localtime(cuando).isoformat(),
                "entregado": s.entregado_at is not None,
                # Para la tarjeta del mostrador: «Bolso tejido ×2».
                "productos": [
                    d.producto.nombre + (f" ×{d.cantidad.normalize():f}" if d.cantidad != 1 else "")
                    for d in s.detalles.all()
                ],
            })
        return Response(datos)


class SeparadoDisponibleView(APIView):
    """GET /api/devoluciones/separado/<id>/disponible/

    Lo que todavía se puede cambiar o devolver de un separado pagado, con la
    misma forma que /ventas/<id>/disponible-devolucion/.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request, pk):
        separado = (Separado.objects.select_related("cliente")
                    .prefetch_related("detalles__producto"))
        if not es_superadmin(request):
            separado = separado.filter(tienda__empresa=get_empresa(request))
        separado = separado.filter(pk=pk).first()
        if separado is None:
            return Response({"error": "Separado no encontrado."}, status=status.HTTP_404_NOT_FOUND)
        if (request.user.rol in ("supervisor", "cajero")
                and _es_otra_tienda(request.user, separado.tienda_id)):
            return Response({"error": "Ese separado es de otra tienda."}, status=status.HTTP_403_FORBIDDEN)
        if separado.estado != "pagado":
            return Response({"error": "Solo se cambia un separado pagado completo."
                             + (" Todavía le falta plata: cámbialo desde Separados."
                                if separado.estado == "activo" else "")},
                            status=status.HTTP_400_BAD_REQUEST)
        ya = _ya_devuelto(devolucion__separado=separado)
        cant, precio, nombre = {}, {}, {}
        for d in separado.detalles.all():
            cant[d.producto_id] = cant.get(d.producto_id, CERO) + d.cantidad
            precio[d.producto_id] = d.precio_unitario
            nombre[d.producto_id] = d.producto.nombre
        productos = []
        for pid, c in cant.items():
            devuelto = ya.get(pid, CERO)
            if c - devuelto > 0:
                productos.append({
                    "producto_id": pid, "producto_nombre": nombre[pid],
                    "precio_unitario": float(precio[pid]), "cantidad_vendida": float(c),
                    "ya_devuelta": float(devuelto), "disponible": float(c - devuelto),
                })
        return Response({
            "venta_id": separado.id,
            "separado": True,
            "numero_factura": _ref(separado.id),
            "fecha": timezone.localdate(separado.created_at).isoformat(),
            "total": float(separado.total),
            "productos": productos,
            "todos_devueltos": len(productos) == 0,
            "a_credito": False,
            "saldo_pendiente": 0.0,
            "cliente_nombre": str(separado.cliente),
            "cliente_id": separado.cliente_id,
            "pagado_con_bono": float(_bono_pendiente(separado)),
        })
