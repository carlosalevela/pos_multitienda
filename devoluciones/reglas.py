"""Reglas de plata de devoluciones y cambios, compartidas por las dos vistas.

• El precio de lo que trae el cliente lo pone el servidor: lo que pagó de
  verdad en esa venta (con descuentos de línea y descuento global repartido).
  Antes se usaba el precio que mandaba la app.
• Cada tienda decide si se devuelve plata (sí / con autorización / no) y qué
  se hace cuando en un cambio lo nuevo vale menos (bono de saldo a favor y/o
  plata). Ver ConfigTienda.
• Lo que se pagó con un bono nunca vuelve en plata: vuelve como saldo a favor.
"""
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal

from django.core.cache import cache
from django.db.models import Sum
from django.utils import timezone

CERO = Decimal("0")
CENT = Decimal("0.01")

MAX_INTENTOS = 5
BLOQUEO_SEG = 10 * 60


class Rechazo(Exception):
    def __init__(self, mensaje, status=400):
        super().__init__(mensaje)
        self.mensaje = mensaje
        self.status = status


# ── Precios ───────────────────────────────────────────────────
def precios_pagados(venta) -> dict:
    """{producto_id: precio por unidad que el cliente pagó de verdad}.

    Reparte el descuento global (y el impuesto) de la venta en proporción a
    cada línea. Si el mismo producto está en varias líneas, promedia."""
    detalles = list(venta.detalles.all())
    suma = sum((d.subtotal for d in detalles), CERO)
    base = suma + (venta.impuesto_total or CERO)
    factor = (venta.total / base) if base > 0 else Decimal("1")
    plata, cant = {}, {}
    for d in detalles:
        sub = d.subtotal if d.subtotal else (d.precio_unitario - d.descuento) * d.cantidad
        plata[d.producto_id] = plata.get(d.producto_id, CERO) + sub * factor
        cant[d.producto_id] = cant.get(d.producto_id, CERO) + d.cantidad
    return {p: (plata[p] / cant[p]).quantize(CENT, ROUND_HALF_UP)
            for p in plata if cant[p] > 0}


# ── Configuración de la tienda ───────────────────────────────
def config_de(tienda):
    from configuracion.models import ConfigTienda, METODOS_PAGO_DEFAULT
    config, _ = ConfigTienda.objects.get_or_create(
        tienda=tienda, defaults={"metodos_pago": METODOS_PAGO_DEFAULT})
    return config


# ── Bonos ─────────────────────────────────────────────────────
def bono_pendiente_de_volver(venta) -> Decimal:
    """Lo que se pagó con bono en esa venta y todavía no ha vuelto como saldo
    a favor en devoluciones o cambios anteriores."""
    from bonos.models import UsoBono
    from .models import Devolucion
    pagado = UsoBono.objects.filter(venta=venta).aggregate(t=Sum("monto_usado"))["t"] or CERO
    vuelto = (Devolucion.objects.filter(venta=venta, estado="procesada")
              .aggregate(t=Sum("a_bono"))["t"] or CERO)
    return max(CERO, pagado - vuelto)


def crear_bono_favor(venta, tienda, monto: Decimal, config):
    from bonos.models import Bono
    return Bono.objects.create(
        empresa=tienda.empresa,
        tienda_origen=tienda,
        cliente=venta.cliente,
        valor_original=monto,
        saldo=monto,
        metodo_pago="devolucion",
        fecha_vencimiento=(timezone.localdate() + timedelta(days=config.dias_saldo_favor)),
    )


def cancelar_bono_favor(devolucion, empleado):
    """Al cancelar una devolución o un cambio: el bono que creó se cancela.
    Si ya se usó (aunque sea una parte), no se puede cancelar."""
    bono = devolucion.bono_favor
    if bono is None:
        return
    if bono.usos.exists() or bono.saldo < bono.valor_original:
        raise Rechazo(f"El bono {bono.codigo} de esta devolución ya se usó: no se puede cancelar.")
    bono.estado = "cancelado"
    bono.saldo = CERO
    bono.cancelado_por = empleado
    bono.cancelado_at = timezone.now()
    bono.motivo_cancelacion = f"Se canceló DEV-{devolucion.id}"
    bono.save(update_fields=["estado", "saldo", "cancelado_por", "cancelado_at",
                             "motivo_cancelacion"])


# ── Crédito ───────────────────────────────────────────────────
def abonar_a_deuda(venta, monto: Decimal) -> Decimal:
    """Si la venta es a crédito y todavía debe, lo que se le reconoce al
    cliente abona primero a la deuda. Devuelve cuánto se abonó."""
    from ventas.models import PagoVenta
    if monto <= 0 or not venta.a_credito:
        return CERO
    saldo = venta.saldo_pendiente
    if saldo <= 0:
        return CERO
    aplicar = min(monto, saldo)
    PagoVenta.objects.create(venta=venta, metodo="nota_credito", monto=aplicar)
    return aplicar


def quitar_abono(devolucion):
    from ventas.models import PagoVenta
    if devolucion.abonado_credito > 0:
        pago = (PagoVenta.objects
                .filter(venta=devolucion.venta, metodo="nota_credito",
                        monto=devolucion.abonado_credito)
                .order_by("-id").first())
        if pago:
            pago.delete()


# ── Autorización para que salga plata ─────────────────────────
def puede_autorizar(empleado, tienda) -> bool:
    if empleado is None or not empleado.activo:
        return False
    if empleado.rol == "superadmin":
        return True
    empresa_id = empleado.empresa_id or (empleado.tienda.empresa_id if empleado.tienda_id else None)
    if empleado.rol == "admin":
        return empresa_id == tienda.empresa_id
    if empleado.rol == "supervisor":
        return empleado.tienda_id == tienda.id
    return False


def autorizadores(tienda):
    from usuarios.models import Empleado
    from django.db.models import Q
    return (Empleado.objects
            .filter(activo=True)
            .filter(Q(rol="admin", empresa_id=tienda.empresa_id)
                    | Q(rol="admin", empresa__isnull=True, tienda__empresa_id=tienda.empresa_id)
                    | Q(rol="supervisor", tienda=tienda))
            .order_by("rol", "nombre"))


def _clave_intentos(request, tienda):
    return f"dev-autoriza:{request.user.pk}:{tienda.pk}"


def autorizar_plata(request, tienda, config):
    """Se va a devolver plata. Según la tienda:
       • 'no'           → se rechaza.
       • 'autorizacion' → motivo + quien autoriza (si quien la hace es
                          supervisor de la tienda o admin, basta el motivo).
       • 'si'           → como antes; el motivo es opcional.
    Devuelve (autorizado_por, motivo)."""
    datos = request.data
    motivo = str(datos.get("motivo_plata") or "").strip()[:200]
    politica = config.politica_plata
    if politica == "no":
        raise Rechazo("En esta tienda no se devuelve plata. Haz un cambio"
                      + (" o déjalo como saldo a favor." if config.favor_en_bono else "."))
    if politica != "autorizacion":
        return None, motivo

    tiene_campos = "motivo_plata" in datos or "autoriza_id" in datos
    if not tiene_campos:
        raise Rechazo("Esta tienda pide autorización para devolver plata. "
                      "Actualiza la app para hacerlo.")
    if len(motivo) < 3:
        raise Rechazo("Escribe por qué se devuelve la plata.")

    if puede_autorizar(request.user, tienda):
        return request.user, motivo

    clave = _clave_intentos(request, tienda)
    if (cache.get(clave) or 0) >= MAX_INTENTOS:
        raise Rechazo("Demasiadas contraseñas equivocadas. Espera 10 minutos.", status=429)

    from usuarios.models import Empleado
    try:
        autoriza = Empleado.objects.select_related("tienda").get(pk=int(datos.get("autoriza_id")))
    except (Empleado.DoesNotExist, TypeError, ValueError):
        raise Rechazo("Elige quién autoriza.")
    if not puede_autorizar(autoriza, tienda):
        raise Rechazo(f"{autoriza.nombre} no puede autorizar devoluciones en esta tienda.")
    if not autoriza.check_password(str(datos.get("autoriza_password") or "")):
        n = (cache.get(clave) or 0) + 1
        cache.set(clave, n, BLOQUEO_SEG)
        quedan = MAX_INTENTOS - n
        raise Rechazo("Contraseña equivocada." + (f" Te quedan {quedan} intentos." if quedan > 0
                                                 else " Espera 10 minutos."))
    cache.delete(clave)
    return autoriza, motivo
