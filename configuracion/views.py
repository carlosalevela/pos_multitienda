import logging

from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated, AllowAny
from django.db import models
from django.db.models import Sum

logger = logging.getLogger(__name__)

from core.permissions import es_superadmin, get_empresa
from tiendas.models import Tienda

from .models import ConfigTienda, ConfigImpresion, CuentaBancaria, METODOS_PAGO_DEFAULT
from .resumen_cuentas import resumen_cuentas
from .serializers import (ConfigTiendaSerializer, ConfigImpresionSerializer,
                           CuentaBancariaSerializer)


def _get_tienda(request, tienda_id):
    """
    Resuelve la tienda verificando que pertenezca a la empresa del usuario.
    El cajero solo puede resolver su propia tienda.
    Retorna (tienda, error_response).
    """
    filtro = {"pk": tienda_id}
    if not es_superadmin(request):
        filtro["empresa"] = get_empresa(request)

    # Cajero solo puede leer la config de su propia tienda
    if request.user.rol == "cajero" and str(request.user.tienda_id) != str(tienda_id):
        return None, Response({"error": "Solo puedes consultar la config de tu tienda."}, status=403)

    try:
        return Tienda.objects.get(**filtro), None
    except Tienda.DoesNotExist:
        return None, Response({"error": "Tienda no encontrada."}, status=404)


DEVOLUCIONES_CAMPOS = ("politica_plata", "favor_en_bono", "favor_en_plata", "dias_saldo_favor")


def _puede_editar(request):
    return request.user.rol in ("superadmin", "admin", "supervisor")


# ── Configuración General de Tienda ───────────────────────────
class ConfigTiendaView(APIView):
    """
    GET   /api/config/tienda/<tienda_id>/  → Todos los roles (cajero: solo su tienda)
    PATCH /api/config/tienda/<tienda_id>/  → Admin y Supervisor únicamente
    """
    permission_classes = [IsAuthenticated]

    def get(self, request, tienda_id):
        tienda, err = _get_tienda(request, tienda_id)
        if err:
            return err
        config, _ = ConfigTienda.objects.get_or_create(
            tienda=tienda,
            defaults={"metodos_pago": METODOS_PAGO_DEFAULT},
        )
        return Response(ConfigTiendaSerializer(config).data)

    def patch(self, request, tienda_id):
        if not _puede_editar(request):
            return Response({"error": "No tienes permiso para modificar la configuración."}, status=403)
        tienda, err = _get_tienda(request, tienda_id)
        if err:
            return err
        # Las reglas de devoluciones las pone el admin: si las cambiara el
        # supervisor, él mismo podría quitarse la autorización.
        if request.user.rol == "supervisor" and any(
                k in request.data for k in DEVOLUCIONES_CAMPOS):
            return Response({"error": "Solo el admin puede cambiar las reglas de devoluciones."},
                            status=403)
        config, _ = ConfigTienda.objects.get_or_create(
            tienda=tienda,
            defaults={"metodos_pago": METODOS_PAGO_DEFAULT},
        )
        serializer = ConfigTiendaSerializer(config, data=request.data, partial=True)
        if not serializer.is_valid():
            return Response(serializer.errors, status=400)
        serializer.save()
        return Response(serializer.data)


# ── Configuración de Impresión ────────────────────────────────
class ConfigImpresionView(APIView):
    """
    GET   /api/config/impresion/<tienda_id>/  → Todos los roles (cajero: solo su tienda)
    PATCH /api/config/impresion/<tienda_id>/  → Admin y Supervisor únicamente
    """
    permission_classes = [IsAuthenticated]

    def get(self, request, tienda_id):
        tienda, err = _get_tienda(request, tienda_id)
        if err:
            return err
        config, _ = ConfigImpresion.objects.get_or_create(tienda=tienda)
        return Response(ConfigImpresionSerializer(config).data)

    def patch(self, request, tienda_id):
        if not _puede_editar(request):
            return Response({"error": "No tienes permiso para modificar la configuración."}, status=403)
        tienda, err = _get_tienda(request, tienda_id)
        if err:
            return err
        config, _ = ConfigImpresion.objects.get_or_create(tienda=tienda)
        serializer = ConfigImpresionSerializer(config, data=request.data, partial=True)
        if not serializer.is_valid():
            return Response(serializer.errors, status=400)
        serializer.save()
        return Response(serializer.data)


# ── Defaults de empresa (para pre-rellenar formularios) ───────
class ConfigDefaultsView(APIView):
    """
    GET /api/config/defaults/
    Devuelve los valores por defecto de la empresa para pre-rellenar
    formularios de configuración al crear una nueva tienda.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        empresa = None if es_superadmin(request) else get_empresa(request)
        return Response({
            "moneda_simbolo":      "$",
            "moneda_codigo":       "USD",
            "iva_pct":             float(
                ConfigTienda.objects
                .filter(tienda__empresa=empresa)
                .values_list("iva_pct", flat=True)
                .first() or 0
            ) if empresa else 0,
            "metodos_pago":        METODOS_PAGO_DEFAULT,
            "habilitar_mayoreo":   empresa.maneja_mayoreo if empresa else False,
            "cantidad_mayoreo":    empresa.cantidad_mayoreo if empresa else 12,
            "abono_minimo_pct":    20,
            "dias_max_liquidar":   30,
            "politica_cancelacion":"retener",
            "dias_alerta_separados": 3,
            "tipo_papel":          "80mm",
            "copias":              1,
            "mostrar_logo":        True,
            "mostrar_nit":         True,
            "mensaje_pie":         "",
        })


# ── Cuentas Bancarias / Nequi / DaviPlata ────────────────────

class CuentaBancariaListView(APIView):
    """
    GET  /api/config/cuentas/<tienda_id>/  → lista activas de la tienda
    POST /api/config/cuentas/<tienda_id>/  → crear nueva (admin/supervisor)
    """
    permission_classes = [IsAuthenticated]

    def get(self, request, tienda_id):
        tienda, err = _get_tienda(request, tienda_id)
        if err:
            return err
        qs = CuentaBancaria.objects.filter(
            empresa=tienda.empresa,
            activo=True,
        ).filter(
            models.Q(tienda=tienda) | models.Q(tienda__isnull=True)
        )
        return Response(CuentaBancariaSerializer(qs, many=True).data)

    def post(self, request, tienda_id):
        if not _puede_editar(request):
            return Response({"error": "No tienes permiso."}, status=403)
        tienda, err = _get_tienda(request, tienda_id)
        if err:
            return err
        s = CuentaBancariaSerializer(data=request.data)
        if not s.is_valid():
            return Response(s.errors, status=400)
        s.save(empresa=tienda.empresa, tienda=tienda)
        return Response(s.data, status=201)


class CuentaBancariaDetailView(APIView):
    """
    PATCH  /api/config/cuentas/<tienda_id>/<cuenta_id>/  → editar
    DELETE /api/config/cuentas/<tienda_id>/<cuenta_id>/  → desactivar
    """
    permission_classes = [IsAuthenticated]

    def _get_cuenta(self, request, tienda_id, cuenta_id):
        tienda, err = _get_tienda(request, tienda_id)
        if err:
            return None, None, err
        try:
            cuenta = CuentaBancaria.objects.get(pk=cuenta_id, empresa=tienda.empresa)
        except CuentaBancaria.DoesNotExist:
            return None, None, Response({"error": "Cuenta no encontrada."}, status=404)
        return tienda, cuenta, None

    def patch(self, request, tienda_id, cuenta_id):
        if not _puede_editar(request):
            return Response({"error": "No tienes permiso."}, status=403)
        _, cuenta, err = self._get_cuenta(request, tienda_id, cuenta_id)
        if err:
            return err
        s = CuentaBancariaSerializer(cuenta, data=request.data, partial=True)
        if not s.is_valid():
            return Response(s.errors, status=400)
        s.save()
        return Response(s.data)

    def delete(self, request, tienda_id, cuenta_id):
        if not _puede_editar(request):
            return Response({"error": "No tienes permiso."}, status=403)
        _, cuenta, err = self._get_cuenta(request, tienda_id, cuenta_id)
        if err:
            return err
        cuenta.activo = False
        cuenta.save(update_fields=["activo"])
        return Response(status=204)


class ResumenCuentasView(APIView):
    """
    GET /api/config/cuentas/<tienda_id>/resumen/?sesion_id=X
    Retorna por cuenta: total de esa sesión + acumulado histórico
    (ventas completadas + abonos separados no-efectivo).
    """
    permission_classes = [IsAuthenticated]

    def get(self, request, tienda_id):
        from ventas.models import Venta
        from caja.models import MovimientoCaja

        tienda, err = _get_tienda(request, tienda_id)
        if err:
            return err

        sesion_id = request.query_params.get("sesion_id")
        sesion = None
        if sesion_id:
            from caja.models import SesionCaja
            sesion = SesionCaja.objects.filter(pk=sesion_id).first()

        cuentas = CuentaBancaria.objects.filter(
            empresa=tienda.empresa,
        ).filter(
            models.Q(tienda=tienda) | models.Q(tienda__isnull=True)
        )

        return Response(resumen_cuentas(tienda, cuentas, sesion=sesion))


# ── Versión de la app (auto-update) ──────────────────────────
class AppVersionView(APIView):
    permission_classes = [AllowAny]

    # Actualiza estos valores al publicar una nueva versión
    LATEST_VERSION = "1.6.10"
    DOWNLOAD_URL   = "https://github.com/carlosalevela/pos_multitienda_front/releases/download/v1.6.10/POS_Multitienda_Setup.exe"
    APK_URL        = "https://github.com/carlosalevela/pos_multitienda_front/releases/download/v1.6.10/app-release.apk"
    # Qué trae (se muestra en la ventana de actualizar). Cortas, para el cajero.
    NOTAS = [
        "La sesión ya no se cae a las 8 horas («token not valid»): se renueva sola.",
        "Al cerrar caja: una ventana muestra si se mandó el recibo a la impresora y si se envió el WhatsApp, con «Reintentar», y te propone cerrar sesión.",
        "Reportes: los días cerrados ya muestran bien lo que contaron y la nota de la cajera.",
        "Reportes en el computador: todo el día en una lista (ventas, abonos, bonos, cambios y gastos).",
        "Toca una venta, abono o cambio para ver el detalle, reimprimir o enviarlo por WhatsApp.",
        "Otra fecha: calendario con lo vendido cada día y los días que no cuadraron.",
        "Bonos: nueva pantalla para vender, ver el detalle y registrar bonos de otra tienda.",
        "Un cambio (DEV-…) ahora se puede volver a cambiar, como una factura.",
        "Gastos por transferencia o tarjeta: ahora piden de qué cuenta sale la plata.",
    ]
    # True solo para arreglos que no pueden esperar: la app pide actualizar
    # al terminar la venta o el cierre en curso, y no deja seguir sin hacerlo.
    OBLIGATORIA = False

    def get(self, request):
        client_version = request.query_params.get('v', 'desconocida')
        ip = request.META.get('HTTP_X_FORWARDED_FOR', request.META.get('REMOTE_ADDR', '?'))
        needs_update = client_version != 'desconocida' and client_version != self.LATEST_VERSION

        logger.info(
            '[AppVersion] client_version=%s | latest=%s | needs_update=%s | ip=%s',
            client_version, self.LATEST_VERSION, needs_update, ip
        )

        return Response({
            "version":      self.LATEST_VERSION,
            "download_url": self.DOWNLOAD_URL,
            "apk_url":      self.APK_URL,
            "obligatoria":  self.OBLIGATORIA,
            "notas":        self.NOTAS,
        })
