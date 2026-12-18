from datetime import timedelta
from decimal import Decimal, InvalidOperation
import uuid

from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone
from rest_framework import generics
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from caja.models import SesionCaja, MovimientoCaja
from core.permissions import EsAdmin, EsAdminOSupervisor, EsAdminSupervisorOCajero, es_superadmin, get_empresa, scope_qs
from productos.models import Inventario, MovimientoInventario, Producto
from .models import Cliente, Separado, AbonoSeparado, CambioSeparado, DetalleSeparado, TierConfig
from .serializers import ClienteSerializer, ClienteSimpleSerializer, SeparadoSerializer, TierConfigSerializer


# ── Helper empleado ───────────────────────────────────────
def _get_empleado(request):
    return request.user


def _cuenta_valida(cuenta_id, tienda, etiqueta="La cuenta"):
    """La cuenta tiene que ser de la empresa y de esa tienda (o de todas),
    y estar activa. Antes se aceptaba cualquier id, aun de otra empresa."""
    if not cuenta_id:
        return None
    from configuracion.models import CuentaBancaria
    try:
        cid = int(cuenta_id)
    except (TypeError, ValueError):
        raise ValidationError({"error": f"{etiqueta} elegida no es válida."})
    cuenta = CuentaBancaria.objects.filter(
        Q(tienda=tienda) | Q(tienda__isnull=True),
        pk=cid, empresa_id=tienda.empresa_id, activo=True).first()
    if cuenta is None:
        raise ValidationError({"error": f"{etiqueta} elegida no es de esta tienda."})
    return cuenta.id


def _caja_para_efectivo(tienda):
    """El efectivo entra al cajón: sin caja abierta no queda en ningún
    cuadre y la plata 'desaparece' del cierre."""
    sesion = SesionCaja.objects.filter(tienda=tienda, estado="abierta").first()
    if sesion is None:
        raise ValidationError({"error": (
            f"{tienda.nombre} no tiene la caja abierta. Ábrela para recibir "
            "efectivo, o registra el abono por transferencia o tarjeta.")})
    return sesion


# ── Clientes ──────────────────────────────────────────────

def saldos_de_clientes(ids):
    """{cliente_id: {saldo_separados, separados_activos, proximo_vencimiento,
    saldo_credito}} para los clientes dados."""
    from django.db.models import Count, Min
    from django.db.models.functions import Coalesce
    from ventas.models import Venta
    if not ids:
        return {}
    r = {i: {"saldo_separados": Decimal("0"), "separados_activos": 0,
             "proximo_vencimiento": None, "saldo_credito": Decimal("0")} for i in ids}
    seps = (Separado.objects.filter(cliente_id__in=ids, estado="activo")
            .values("cliente_id")
            .annotate(saldo=Sum("saldo_pendiente"), n=Count("id"), vence=Min("fecha_limite")))
    for x in seps:
        d = r[x["cliente_id"]]
        d["saldo_separados"] = x["saldo"] or Decimal("0")
        d["separados_activos"] = x["n"]
        d["proximo_vencimiento"] = x["vence"]
    ventas = (Venta.objects.filter(cliente_id__in=ids, a_credito=True, estado="completada")
              .annotate(pagado=Coalesce(Sum("pagos__monto"), Decimal("0")))
              .values_list("cliente_id", "total", "pagado"))
    for cid, total, pagado in ventas:
        saldo = Decimal(str(total)) - Decimal(str(pagado))
        if saldo > 0:
            r[cid]["saldo_credito"] += saldo
    return r

def compras_de_clientes(ids):
    """{cliente_id: {ultima, numero, total_anio}}: cuándo compró por última
    vez, cuántas compras lleva y cuánto compró este año (ventas completadas)."""
    from django.db.models import Count, Max
    from ventas.models import Venta
    if not ids:
        return {}
    r = {i: {"ultima": None, "numero": 0, "total_anio": Decimal("0")} for i in ids}
    base = Venta.objects.filter(cliente_id__in=ids, estado="completada")
    for x in base.values("cliente_id").annotate(ultima=Max("created_at"), n=Count("id")):
        r[x["cliente_id"]]["ultima"] = x["ultima"]
        r[x["cliente_id"]]["numero"] = x["n"]
    anio = timezone.localdate().year
    for x in (base.filter(created_at__year=anio).values("cliente_id").annotate(t=Sum("total"))):
        r[x["cliente_id"]]["total_anio"] = x["t"] or Decimal("0")
    return r


class ClienteListCreateView(generics.ListCreateAPIView):
    serializer_class   = ClienteSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        # ?estado=activos (por defecto) | inactivos | todos
        estado = self.request.query_params.get("estado", "activos")
        base = Cliente.objects.all()
        if estado == "inactivos":
            base = base.filter(activo=False)
        elif estado != "todos":
            base = base.filter(activo=True)
        qs = scope_qs(self.request, base, campo_empresa="empresa")

        tienda_id = self.request.query_params.get("tienda_id")
        if tienda_id:
            qs = qs.filter(tienda_id=tienda_id)

        q = self.request.query_params.get("q")
        if q:
            qs = qs.filter(
                Q(nombre__icontains=q)     |
                Q(apellido__icontains=q)   |
                Q(cedula_nit__icontains=q) |
                Q(telefono__icontains=q)
            )
        return qs.order_by("nombre")

    def get_serializer_context(self):
        context = super().get_serializer_context()
        if not es_superadmin(self.request):
            empresa = get_empresa(self.request)
            if empresa:
                context['tier_configs'] = list(
                    TierConfig.objects.filter(empresa=empresa, activo=True)
                    .order_by('-umbral_min')
                )
        return context

    def list(self, request, *args, **kwargs):
        # Lo que debe cada cliente (separados activos + ventas a crédito),
        # en dos consultas para toda la lista: así la app puede filtrar y
        # ordenar por deuda sin abrir cliente por cliente.
        clientes = list(self.filter_queryset(self.get_queryset()))
        contexto = self.get_serializer_context()
        contexto['saldos'] = saldos_de_clientes([c.id for c in clientes])
        contexto['compras'] = compras_de_clientes([c.id for c in clientes])
        return Response(self.get_serializer_class()(clientes, many=True, context=contexto).data)

    def perform_create(self, serializer):
        if es_superadmin(self.request):
            serializer.save()
        else:
            tienda_id = self.request.data.get("tienda")
            serializer.save(
                empresa   = get_empresa(self.request),
                tienda_id = tienda_id if tienda_id else None,
            )


class ClienteDetailView(generics.RetrieveUpdateDestroyAPIView):
    serializer_class   = ClienteSerializer
    permission_classes = [IsAuthenticated]

    def get_permissions(self):
        if self.request.method in ("PUT", "PATCH", "DELETE"):
            return [EsAdminOSupervisor()]
        return [IsAuthenticated()]

    def get_queryset(self):
        if es_superadmin(self.request):
            return Cliente.objects.all()
        return Cliente.objects.filter(
            empresa=get_empresa(self.request))

    def destroy(self, request, *args, **kwargs):
        cliente = self.get_object()
        cliente.activo = False
        cliente.save()
        return Response(
            {"detail": f"Cliente '{cliente.nombre}' desactivado."})


class ClienteSimpleListView(generics.ListAPIView):
    serializer_class   = ClienteSimpleSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        qs = scope_qs(
            self.request,
            Cliente.objects.filter(activo=True),
            campo_empresa="empresa",
        )
        q = (self.request.query_params.get("q") or "").strip()
        if not q:
            # Sin búsqueda: los últimos clientes atendidos (venta o
            # separado), para elegir sin escribir.
            from django.db.models import Max
            from django.db.models.functions import Coalesce, Greatest
            return (qs.annotate(
                        ult_venta=Max("venta__created_at"),
                        ult_sep=Max("separado__created_at"))
                    .annotate(ultimo=Greatest(
                        Coalesce("ult_venta", "ult_sep", "created_at"),
                        Coalesce("ult_sep", "ult_venta", "created_at"),
                        "created_at"))
                    .order_by("-ultimo", "nombre")[:8])
        # Sin distinguir tildes: «maria» encuentra a «María».
        from django.db.models import F, Func, Value
        con, sin = "áéíóúüñÁÉÍÓÚÜÑ", "aeiouunAEIOUUN"
        def plano(campo):
            return Func(F(campo), Value(con), Value(sin), function="TRANSLATE")
        qs = qs.annotate(nombre_plano=plano("nombre"), apellido_plano=plano("apellido"))
        filtro = Q()
        for palabra in q.split():
            palabra = palabra.translate(str.maketrans(con, sin))
            filtro &= (Q(nombre_plano__icontains=palabra) | Q(apellido_plano__icontains=palabra)
                       | Q(cedula_nit__icontains=palabra))
        digitos = "".join(ch for ch in q if ch.isdigit())
        if len(digitos) >= 4:
            filtro |= Q(telefono__icontains=digitos) | Q(cedula_nit__icontains=digitos)
        return qs.filter(filtro).order_by("nombre")[:30]

    def list(self, request, *args, **kwargs):
        # Junto a cada cliente: separados abiertos y lo que debe, para
        # verlo antes de venderle.
        clientes = list(self.get_queryset())
        contexto = self.get_serializer_context()
        contexto['saldos'] = saldos_de_clientes([c.id for c in clientes])
        return Response(self.get_serializer_class()(clientes, many=True, context=contexto).data)

    def get_serializer_context(self):
        context = super().get_serializer_context()
        if not es_superadmin(self.request):
            empresa = get_empresa(self.request)
            if empresa:
                context['tier_configs'] = list(
                    TierConfig.objects.filter(empresa=empresa, activo=True)
                    .order_by('-umbral_min')
                )
        return context


# ── Separados ─────────────────────────────────────────────
class SeparadoListCreateView(generics.ListCreateAPIView):
    serializer_class   = SeparadoSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        qs = scope_qs(
            self.request,
            Separado.objects.select_related(
                "cliente", "tienda", "empleado", "entregado_por", "bono_saldo_favor"
            ).prefetch_related("detalles__producto", "abonos__empleado", "abonos__cuenta_bancaria",
                               "abonos__cambios__empleado", "cambios__empleado"),
        )

        tienda_id      = self.request.query_params.get("tienda_id")
        estado         = self.request.query_params.get("estado")
        cliente        = self.request.query_params.get("cliente_id")
        fecha_creacion = self.request.query_params.get("fecha_creacion")

        if self.request.user.rol == "cajero":
            qs = qs.filter(tienda_id=self.request.user.tienda_id)
        elif tienda_id:
            qs = qs.filter(tienda_id=tienda_id)

        if estado:         qs = qs.filter(estado=estado)
        if cliente:        qs = qs.filter(cliente_id=cliente)
        if fecha_creacion: qs = qs.filter(created_at__date=fecha_creacion)

        return qs.order_by("-created_at")

    @transaction.atomic
    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        tienda   = serializer.validated_data['tienda']
        detalles = serializer.validated_data['detalles']

        # ── Abono inicial: se valida antes de reservar nada ──
        abono_inicial = request.data.get('abono_inicial')
        metodo_pago   = request.data.get('metodo_pago') or 'efectivo'
        monto_inicial = Decimal('0')
        if abono_inicial not in (None, ''):
            try:
                monto_inicial = Decimal(str(abono_inicial))
            except InvalidOperation:
                raise ValidationError(
                    {"abono_inicial": "El monto del abono inicial no es válido."})
            if monto_inicial < 0:
                raise ValidationError(
                    {"abono_inicial": "El abono inicial no puede ser negativo."})
        cuenta_destino_id = None
        if monto_inicial > 0:
            if metodo_pago not in {m[0] for m in MovimientoCaja.METODO_CHOICES}:
                raise ValidationError(
                    {"error": f"Método de pago '{metodo_pago}' no válido."})
            if metodo_pago == 'efectivo':
                _caja_para_efectivo(tienda)
            else:
                cuenta_destino_id = _cuenta_valida(
                    request.data.get('cuenta_destino'), tienda)

        # ── Validar y reservar stock ───────────────────────
        inv_reservas = []
        for det in detalles:
            try:
                inv = Inventario.objects.select_for_update().get(
                    producto=det['producto'], tienda=tienda)
            except Inventario.DoesNotExist:
                raise ValidationError({
                    "error": (
                        f"'{det['producto'].nombre}' no tiene inventario "
                        f"registrado en esta tienda."
                    )
                })
            if inv.stock_actual < det['cantidad']:
                raise ValidationError({
                    "error": (
                        f"Stock insuficiente para '{det['producto'].nombre}'. "
                        f"Disponible: {inv.stock_actual}, solicitado: {det['cantidad']}."
                    )
                })
            inv_reservas.append((inv, det))

        separado = serializer.save(empleado=_get_empleado(request))

        # ── Decrementar stock (reserva física) ────────────
        for inv, det in inv_reservas:
            inv.stock_actual -= det['cantidad']
            inv.save(update_fields=['stock_actual'])
            MovimientoInventario.objects.create(
                producto        = det['producto'],
                tienda          = tienda,
                empleado        = _get_empleado(request),
                tipo            = 'salida',
                cantidad        = det['cantidad'],
                referencia_tipo = 'separado',
                referencia_id   = separado.id,
                observacion     = (
                    f"Separado #{separado.id} — "
                    f"{separado.cliente.nombre} {separado.cliente.apellido}"
                ),
            )

        # ── Abono inicial opcional (ya validado arriba) ───
        en_caja = False
        monto   = monto_inicial

        if monto > 0:
            if monto > separado.saldo_pendiente:
                raise ValidationError(
                    {"abono_inicial": "El abono inicial no puede "
                                      "superar el total del separado."})

            AbonoSeparado.objects.create(
                separado        = separado,
                empleado        = _get_empleado(request),
                monto           = monto,
                metodo_pago     = metodo_pago,
                # El efectivo nunca lleva cuenta.
                cuenta_bancaria_id = cuenta_destino_id,
            )

            separado.abono_acumulado += monto
            separado.saldo_pendiente -= monto

            if separado.saldo_pendiente <= 0:
                separado.estado          = 'pagado'
                separado.saldo_pendiente = Decimal('0')

            separado.save()

            sesion = SesionCaja.objects.filter(
                tienda_id=separado.tienda_id, estado='abierta').first()
            if sesion:
                MovimientoCaja.objects.create(
                    sesion             = sesion,
                    tipo               = 'abono_separado',
                    metodo_pago        = metodo_pago,
                    monto              = monto,
                    referencia_id      = separado.id,
                    empleado           = _get_empleado(request),
                    cuenta_bancaria_id = cuenta_destino_id,
                    descripcion        = (
                        f"Abono inicial separado #{separado.id} - "
                        f"{separado.cliente.nombre} "
                        f"{separado.cliente.apellido}"
                    ),
                )
                en_caja = True

        headers = self.get_success_headers(serializer.data)
        return Response(
            {**serializer.data, "en_caja": en_caja},
            status=201,
            headers=headers,
        )


class SeparadoDetailView(generics.RetrieveAPIView):
    serializer_class   = SeparadoSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        if es_superadmin(self.request):
            return Separado.objects.prefetch_related(
                "detalles__producto", "abonos__empleado")
        return Separado.objects.filter(
            tienda__empresa=get_empresa(self.request)
        ).prefetch_related("detalles__producto", "abonos__empleado")


# ── Abonar separado ───────────────────────────────────────
class AbonarSeparadoView(APIView):
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request, pk):
        try:
            filtro = {"pk": pk}
            if not es_superadmin(request):
                filtro["tienda__empresa"] = get_empresa(request)
            separado = Separado.objects.select_for_update().get(**filtro)
        except Separado.DoesNotExist:
            return Response(
                {"error": "Separado no encontrado."}, status=404)

        if separado.estado != "activo":
            return Response(
                {"error": f"Este separado está {separado.estado}."},
                status=400)

        # -- Pagos: uno o varios (pago mixto) -------------------------
        # Formato nuevo (mixto):
        #   {"pagos": [{"monto": 50000, "metodo_pago": "efectivo"},
        #              {"monto": 30000, "metodo_pago": "transferencia",
        #               "cuenta_destino": 3}]}
        # Formato viejo (un solo pago):
        #   {"monto": 80000, "metodo_pago": "efectivo"}
        # Se mantiene el viejo para no romper apps sin actualizar.
        pagos_raw = request.data.get("pagos")

        if pagos_raw in (None, ""):
            pagos_raw = [{
                "monto":          request.data.get("monto"),
                "metodo_pago":    request.data.get("metodo_pago", "efectivo"),
                "cuenta_destino": request.data.get("cuenta_destino"),
            }]

        if not isinstance(pagos_raw, list) or not pagos_raw:
            return Response(
                {"error": "Debes enviar al menos un pago."}, status=400)

        metodos_validos = {m[0] for m in MovimientoCaja.METODO_CHOICES}
        pagos = []
        for i, item in enumerate(pagos_raw, start=1):
            if not isinstance(item, dict):
                return Response(
                    {"error": f"Pago {i}: formato invalido."}, status=400)
            try:
                m_monto = Decimal(str(item.get("monto")))
            except (InvalidOperation, TypeError):
                return Response(
                    {"error": f"Pago {i}: el monto debe ser un numero valido."},
                    status=400)
            if m_monto <= 0:
                return Response(
                    {"error": f"Pago {i}: el monto debe ser mayor a 0."},
                    status=400)

            m_metodo = item.get("metodo_pago") or "efectivo"
            if m_metodo not in metodos_validos:
                return Response(
                    {"error": f"Pago {i}: metodo de pago '{m_metodo}' no valido."},
                    status=400)

            # Efectivo nunca lleva cuenta bancaria; las demás, solo una
            # cuenta de la empresa y de esta tienda.
            m_cuenta = None if m_metodo == "efectivo" else _cuenta_valida(
                item.get("cuenta_destino"), separado.tienda,
                etiqueta=f"Pago {i}: la cuenta")

            pagos.append({
                "monto":          m_monto,
                "metodo_pago":    m_metodo,
                "cuenta_destino": m_cuenta,
            })

        monto = sum((p["monto"] for p in pagos), Decimal("0"))

        if monto > separado.saldo_pendiente:
            return Response(
                {"error": f"Excede el saldo pendiente de "
                          f"${separado.saldo_pendiente}."},
                status=400)

        if any(p["metodo_pago"] == "efectivo" for p in pagos):
            _caja_para_efectivo(separado.tienda)

        empleado = _get_empleado(request)

        for p in pagos:
            AbonoSeparado.objects.create(
                separado           = separado,
                empleado           = empleado,
                monto              = p["monto"],
                metodo_pago        = p["metodo_pago"],
                cuenta_bancaria_id = p["cuenta_destino"],
            )

        separado.abono_acumulado += monto
        separado.saldo_pendiente -= monto

        if separado.saldo_pendiente <= 0:
            separado.estado          = "pagado"
            separado.saldo_pendiente = Decimal("0")

        separado.save()

        sesion = SesionCaja.objects.filter(
            tienda_id=separado.tienda_id,
            estado="abierta",
        ).first()

        if sesion:
            # Un MovimientoCaja por metodo de pago. Asi el cierre, el formato
            # diario y el resumen por cuenta siguen cuadrando sin cambios:
            # cada fila lleva su propio metodo_pago y su propia cuenta.
            #
            # Todas comparten grupo_pago para que los reportes las cuenten
            # como UN solo pago del cliente y no como varios abonos.
            grupo = uuid.uuid4().hex
            for p in pagos:
                MovimientoCaja.objects.create(
                    sesion             = sesion,
                    grupo_pago         = grupo,
                    tipo               = "abono_separado",
                    metodo_pago        = p["metodo_pago"],
                    monto              = p["monto"],
                    referencia_id      = separado.id,
                    empleado           = empleado,
                    cuenta_bancaria_id = p["cuenta_destino"],
                    descripcion        = (
                        f"Abono separado #{separado.id} - "
                        f"{separado.cliente.nombre} "
                        f"{separado.cliente.apellido}"
                    ),
                )

        return Response({
            "detail":          "Abono registrado correctamente.",
            "abono":           float(monto),
            "pagos": [
                {"monto": float(p["monto"]), "metodo_pago": p["metodo_pago"]}
                for p in pagos
            ],
            "abono_acumulado": float(separado.abono_acumulado),
            "saldo_pendiente": float(separado.saldo_pendiente),
            "estado":          separado.estado,
            "en_caja":         sesion is not None,
        })


# ── Cancelar separado ─────────────────────────────────────
class CancelarSeparadoView(APIView):
    permission_classes = [EsAdminOSupervisor]

    @transaction.atomic
    def post(self, request, pk):
        try:
            filtro = {"pk": pk}
            if not es_superadmin(request):
                filtro["tienda__empresa"] = get_empresa(request)
            # select_for_update en el separado para evitar doble cancelación concurrente
            separado = Separado.objects.select_for_update().prefetch_related(
                "detalles__producto"
            ).get(**filtro)
        except Separado.DoesNotExist:
            return Response(
                {"error": "Separado no encontrado."}, status=404)

        if separado.estado == "pagado":
            return Response(
                {"error": "No se puede cancelar un separado ya pagado."},
                status=400)
        if separado.estado == "cancelado":
            return Response(
                {"error": "Este separado ya está cancelado."},
                status=400)

        # Restaurar stock reservado al crear el separado
        for detalle in separado.detalles.all():
            inv, _ = Inventario.objects.select_for_update().get_or_create(
                producto = detalle.producto,
                tienda   = separado.tienda,
                defaults = {"stock_actual": 0, "stock_minimo": 0, "stock_maximo": 0},
            )
            inv.stock_actual += detalle.cantidad
            inv.save(update_fields=["stock_actual"])

            MovimientoInventario.objects.create(
                producto        = detalle.producto,
                tienda          = separado.tienda,
                empleado        = _get_empleado(request),
                tipo            = "entrada",
                cantidad        = detalle.cantidad,
                referencia_tipo = "cancelacion_separado",
                referencia_id   = separado.id,
                observacion     = f"Cancelación separado #{separado.id}",
            )

        # No se devuelve plata: lo abonado queda como saldo a favor del
        # cliente, en un bono a su nombre que se usa en el POS como pago de
        # otra compra. Antes se registraba una "reversión" en la caja de hoy
        # por todo lo abonado (aunque hubiera sido por transferencia o en
        # otros días) y el cierre no cuadraba.
        bono = None
        if separado.abono_acumulado > 0:
            from bonos.models import Bono
            bono = Bono.objects.create(
                empresa        = separado.tienda.empresa,
                tienda_origen  = separado.tienda,
                cliente        = separado.cliente,
                valor_original = separado.abono_acumulado,
                saldo          = separado.abono_acumulado,
                metodo_pago    = "separado",
            )
            separado.bono_saldo_favor = bono

        separado.estado = "cancelado"
        separado.motivo_cancelacion = str(request.data.get("motivo") or "").strip()[:200]
        separado.save()

        return Response({
            "detail": (
                f"Separado #{separado.id} cancelado. Stock restaurado."
                + (f" Le quedan ${bono.saldo:,.0f} a favor en el bono {bono.codigo}.".replace(",", ".")
                   if bono else "")
            ),
            "bono_codigo": bono.codigo if bono else None,
            "bono_saldo":  float(bono.saldo) if bono else 0,
            "bono_vence":  bono.fecha_vencimiento.isoformat() if bono else None,
            "productos_restaurados": [
                {"producto": d.producto.nombre, "cantidad": float(d.cantidad)}
                for d in separado.detalles.all()
            ],
        })


# ── Marcar entregado ──────────────────────────────────────
class EntregarSeparadoView(APIView):
    """El cliente recogió lo que ya pagó."""
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request, pk):
        filtro = {"pk": pk}
        if not es_superadmin(request):
            filtro["tienda__empresa"] = get_empresa(request)
        separado = Separado.objects.select_for_update().filter(**filtro).first()
        if separado is None:
            return Response({"error": "Separado no encontrado."}, status=404)
        if request.user.rol == "cajero" and separado.tienda_id != request.user.tienda_id:
            return Response({"error": "Ese separado es de otra tienda."}, status=403)
        if separado.estado != "pagado":
            return Response({"error": (
                "Solo se entrega cuando está pagado completo. "
                f"Le falta ${separado.saldo_pendiente:,.0f}.".replace(",", ".")
                if separado.estado == "activo" else
                f"Este separado está {separado.estado}.")}, status=400)
        if separado.entregado_at:
            return Response({"error": "Este separado ya se entregó."}, status=400)
        separado.entregado_at  = timezone.now()
        separado.entregado_por = _get_empleado(request)
        separado.save(update_fields=["entregado_at", "entregado_por"])
        return Response(SeparadoSerializer(separado, context={"request": request}).data)


class FechaLimiteSeparadoView(APIView):
    """Darle más días a un separado activo: cambia la fecha límite."""
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request, pk):
        from datetime import date, timedelta
        filtro = {"pk": pk}
        if not es_superadmin(request):
            filtro["tienda__empresa"] = get_empresa(request)
        separado = Separado.objects.select_for_update().filter(**filtro).first()
        if separado is None:
            return Response({"error": "Separado no encontrado."}, status=404)
        if request.user.rol == "cajero" and separado.tienda_id != request.user.tienda_id:
            return Response({"error": "Ese separado es de otra tienda."}, status=403)
        if separado.estado != "activo":
            return Response({"error": f"Este separado está {separado.estado}."}, status=400)
        try:
            nueva = date.fromisoformat(str(request.data.get("fecha_limite", "")))
        except ValueError:
            return Response({"error": "Escribe la nueva fecha (AAAA-MM-DD)."}, status=400)
        hoy = timezone.localdate()
        if nueva < hoy:
            return Response({"error": "La nueva fecha no puede ser en el pasado."}, status=400)
        if nueva > hoy + timedelta(days=120):
            return Response({"error": "Máximo 120 días desde hoy."}, status=400)
        antes = separado.fecha_limite
        separado.fecha_limite = nueva
        separado.save(update_fields=["fecha_limite"])
        if antes != nueva:
            CambioSeparado.objects.create(
                separado=separado, tipo="fecha", empleado=_get_empleado(request),
                antes=antes.isoformat() if antes else "sin fecha", despues=nueva.isoformat(),
                motivo=str(request.data.get("motivo") or "").strip()[:200],
            )
        return Response(SeparadoSerializer(separado, context={"request": request}).data)


# ── Cambiar producto de un separado activo ────────────────
class CambiarProductoSeparadoView(APIView):
    # El cajero también puede: ya hace cambios de producto en ventas.
    permission_classes = [EsAdminSupervisorOCajero]

    @transaction.atomic
    def post(self, request, pk):
        filtro = {"pk": pk}
        if not es_superadmin(request):
            filtro["tienda__empresa"] = get_empresa(request)
        try:
            separado = Separado.objects.select_for_update().prefetch_related(
                "detalles__producto"
            ).get(**filtro)
        except Separado.DoesNotExist:
            return Response({"error": "Separado no encontrado."}, status=404)

        if request.user.rol in ("supervisor", "cajero") and separado.tienda_id != request.user.tienda_id:
            return Response({"error": "Ese separado es de otra tienda."}, status=403)

        if separado.estado != "activo":
            return Response(
                {"error": f"Este separado está {separado.estado} y no se puede modificar."},
                status=400)

        detalle_id        = request.data.get("detalle_id")
        nuevo_producto_id = request.data.get("nuevo_producto_id")

        if not detalle_id or not nuevo_producto_id:
            return Response(
                {"error": "detalle_id y nuevo_producto_id son requeridos."}, status=400)

        try:
            detalle = separado.detalles.get(pk=detalle_id)
        except DetalleSeparado.DoesNotExist:
            return Response(
                {"error": "Detalle no encontrado en este separado."}, status=404)

        try:
            nuevo_producto = Producto.objects.get(
                pk=nuevo_producto_id, empresa_id=separado.tienda.empresa_id)
        except (Producto.DoesNotExist, ValueError, TypeError):
            return Response({"error": "Producto no encontrado."}, status=404)

        try:
            nueva_cantidad = Decimal(str(
                request.data.get("nueva_cantidad", detalle.cantidad)))
            nuevo_precio   = Decimal(str(
                request.data.get("nuevo_precio_unitario", nuevo_producto.precio_venta)))
        except (InvalidOperation, TypeError):
            return Response(
                {"error": "Cantidad o precio inválido."}, status=400)

        if nueva_cantidad <= 0:
            return Response(
                {"error": "La cantidad debe ser mayor a cero."}, status=400)
        if nuevo_precio < 0:
            return Response({"error": "El precio no puede ser negativo."}, status=400)

        # ── Validar ANTES de mover stock ──────────────────
        # Antes se devolvía el producto viejo al stock y después, si el nuevo
        # no alcanzaba, se respondía error sin deshacer: el stock quedaba inflado.
        try:
            new_inv = Inventario.objects.select_for_update().get(
                producto = nuevo_producto, tienda = separado.tienda)
        except Inventario.DoesNotExist:
            return Response({
                "error": (
                    f"'{nuevo_producto.nombre}' no tiene inventario "
                    f"registrado en esta tienda."
                )
            }, status=400)

        # Si es el mismo producto, lo que ya tenía reservado cuenta como disponible.
        disponible = new_inv.stock_actual + (
            detalle.cantidad if nuevo_producto.pk == detalle.producto_id else 0)
        if disponible < nueva_cantidad:
            return Response({
                "error": (
                    f"Stock insuficiente para '{nuevo_producto.nombre}'. "
                    f"Disponible: {disponible}, "
                    f"requerido: {nueva_cantidad}."
                )
            }, status=400)

        nuevo_total = separado.total - detalle.subtotal + nueva_cantidad * nuevo_precio
        if nuevo_total < separado.abono_acumulado:
            def _p(v):
                return f"${v:,.0f}".replace(",", ".")
            return Response({"error": (
                f"Con ese cambio el separado quedaría en {_p(nuevo_total)}, "
                f"menos de lo que el cliente ya abonó ({_p(separado.abono_acumulado)}). "
                "Elige un producto de igual o mayor valor."
            )}, status=400)

        # ── Restaurar stock del producto anterior ─────────
        old_inv, _ = Inventario.objects.select_for_update().get_or_create(
            producto = detalle.producto,
            tienda   = separado.tienda,
            defaults = {"stock_actual": 0, "stock_minimo": 0, "stock_maximo": 0},
        )
        old_inv.stock_actual += detalle.cantidad
        old_inv.save(update_fields=["stock_actual"])

        MovimientoInventario.objects.create(
            producto        = detalle.producto,
            tienda          = separado.tienda,
            empleado        = _get_empleado(request),
            tipo            = "entrada",
            cantidad        = detalle.cantidad,
            referencia_tipo = "cambio_separado",
            referencia_id   = separado.id,
            observacion     = (
                f"Cambio separado #{separado.id} — "
                f"restaurando '{detalle.producto.nombre}'"
            ),
        )

        # ── Reservar stock del nuevo producto ─────────────
        new_inv.refresh_from_db(fields=["stock_actual"])  # por si es el mismo
        new_inv.stock_actual -= nueva_cantidad
        new_inv.save(update_fields=["stock_actual"])

        MovimientoInventario.objects.create(
            producto        = nuevo_producto,
            tienda          = separado.tienda,
            empleado        = _get_empleado(request),
            tipo            = "salida",
            cantidad        = nueva_cantidad,
            referencia_tipo = "cambio_separado",
            referencia_id   = separado.id,
            observacion     = (
                f"Cambio separado #{separado.id} — "
                f"reservando '{nuevo_producto.nombre}'"
            ),
        )

        # ── Actualizar detalle ────────────────────────────
        def _cant(c):
            t = f"{c:f}"
            return t.rstrip("0").rstrip(".") if "." in t else t
        antes_txt = f"{detalle.producto.nombre} ×{_cant(detalle.cantidad)} · ${detalle.subtotal:,.0f}".replace(",", ".")
        old_subtotal   = detalle.subtotal
        nuevo_subtotal = nueva_cantidad * nuevo_precio

        detalle.producto        = nuevo_producto
        detalle.cantidad        = nueva_cantidad
        detalle.precio_unitario = nuevo_precio
        detalle.subtotal        = nuevo_subtotal
        detalle.save()

        # ── Recalcular totales del separado ───────────────
        diff = nuevo_subtotal - old_subtotal
        separado.total          += diff
        separado.saldo_pendiente = max(
            Decimal("0"),
            separado.total - separado.abono_acumulado,
        )
        if separado.saldo_pendiente <= 0:
            separado.estado = "pagado"   # quedó cubierto con lo abonado
        separado.save()

        CambioSeparado.objects.create(
            separado=separado, tipo="producto", empleado=_get_empleado(request),
            antes=antes_txt[:200],
            despues=f"{nuevo_producto.nombre} ×{_cant(nueva_cantidad)} · ${nuevo_subtotal:,.0f}".replace(",", ".")[:200],
            motivo=str(request.data.get("motivo") or "").strip()[:200],
        )

        return Response({
            "detail": (
                f"Producto cambiado a '{nuevo_producto.nombre}' "
                f"×{nueva_cantidad}."
            ),
            "total":              float(separado.total),
            "saldo_pendiente":    float(separado.saldo_pendiente),
            "abono_acumulado":    float(separado.abono_acumulado),
            "estado":             separado.estado,
            "detalle_id":         detalle.pk,
            "nuevo_producto_id":  nuevo_producto.id,
            "nuevo_producto_nombre": nuevo_producto.nombre,
            "nueva_cantidad":     float(nueva_cantidad),
            "nuevo_precio":       float(nuevo_precio),
            "nuevo_subtotal":     float(nuevo_subtotal),
        })


# ── Corregir cómo se pagó un abono ────────────────────────
_NOMBRE_METODO = {"efectivo": "efectivo", "transferencia": "transferencia", "tarjeta": "tarjeta"}


def _texto_pago(metodo, cuenta):
    """'efectivo', 'transferencia · Nequi', 'tarjeta'."""
    t = _NOMBRE_METODO.get(metodo, metodo)
    return f"{t} · {cuenta.nombre}" if cuenta else t


def _movimiento_de_abono(abono):
    """El movimiento de caja que se creó con el abono. No hay un enlace
    directo: es el del mismo separado, monto, método y cuenta, creado en el
    mismo momento. None si el abono no entró a ninguna caja."""
    from datetime import timedelta as _td
    qs = MovimientoCaja.objects.filter(
        tipo="abono_separado", referencia_id=abono.separado_id,
        monto=abono.monto, metodo_pago=abono.metodo_pago,
        cuenta_bancaria_id=abono.cuenta_bancaria_id,
        created_at__gte=abono.created_at - _td(seconds=30),
        created_at__lte=abono.created_at + _td(seconds=30),
    ).select_related("sesion")
    if abono.empleado_id:
        mismo = [m for m in qs if m.empleado_id == abono.empleado_id]
        qs = mismo or list(qs)
    else:
        qs = list(qs)
    if not qs:
        return None
    return min(qs, key=lambda m: abs((m.created_at - abono.created_at).total_seconds()))


def _turno_corregido(sesion, monto, antes, despues):
    """Cómo queda el cuadre guardado de un turno cerrado si `monto` deja de
    (o empieza a) ser efectivo. None si no hay nada guardado que arreglar."""
    if sesion is None:
        return None
    info = {
        "id": sesion.id, "estado": sesion.estado,
        "fecha": timezone.localdate(sesion.fecha_apertura).isoformat(),
        "empleado": (f"{sesion.empleado.nombre} {sesion.empleado.apellido}".strip()
                     if sesion.empleado else ""),
    }
    if sesion.estado != "cerrada" or sesion.monto_final_sistema is None:
        return info
    delta = Decimal("0")
    if antes == "efectivo":
        delta -= monto
    if despues == "efectivo":
        delta += monto
    debia = sesion.monto_final_sistema
    contado = sesion.monto_final_real if sesion.monto_final_real is not None else debia + (sesion.diferencia or 0)
    info.update({
        "debia_antes": float(debia), "debia_despues": float(debia + delta),
        "contado": float(contado),
        "diferencia_antes": float(contado - debia),
        "diferencia_despues": float(contado - (debia + delta)),
        "_delta": delta,
    })
    return info


class CambiarPagoAbonoView(APIView):
    """POST /api/clientes/separados/<pk>/abonos/<abono_id>/cambiar-pago/
    {metodo_pago, cuenta_destino?, motivo, solo_ver?}

    Arregla un abono que quedó con el tipo de pago equivocado (pagó por
    Nequi y quedó como efectivo, o al revés). Cambia el abono y su
    movimiento de caja, y si el turno ya cerró, recalcula lo que «debía
    haber» y la diferencia guardados. Con solo_ver=true no guarda nada:
    devuelve cómo quedaría el turno."""
    permission_classes = [EsAdmin]

    @transaction.atomic
    def post(self, request, pk, abono_id):
        filtro = {"pk": pk}
        if not es_superadmin(request):
            filtro["tienda__empresa"] = get_empresa(request)
        separado = Separado.objects.select_for_update().filter(**filtro).first()
        if separado is None:
            return Response({"error": "Separado no encontrado."}, status=404)
        abono = (AbonoSeparado.objects.select_for_update()
                 .select_related("cuenta_bancaria").filter(pk=abono_id, separado=separado).first())
        if abono is None:
            return Response({"error": "Ese pago no es de este separado."}, status=404)
        if (abono.metodo_pago or "").startswith("bono"):
            return Response({"error": "Ese pago se hizo con un bono y no se puede cambiar."}, status=400)

        metodo = str(request.data.get("metodo_pago") or "").strip()
        if metodo not in {m[0] for m in MovimientoCaja.METODO_CHOICES}:
            return Response({"error": "Elige cómo pagó: efectivo, transferencia o tarjeta."}, status=400)
        cuenta_id = None if metodo == "efectivo" else _cuenta_valida(
            request.data.get("cuenta_destino"), separado.tienda)
        if metodo == abono.metodo_pago and cuenta_id == abono.cuenta_bancaria_id:
            return Response({"error": "Ese pago ya está así. Elige otro tipo de pago o cuenta."}, status=400)

        from configuracion.models import CuentaBancaria
        cuenta = CuentaBancaria.objects.filter(pk=cuenta_id).first() if cuenta_id else None
        antes_txt = _texto_pago(abono.metodo_pago, abono.cuenta_bancaria)
        despues_txt = _texto_pago(metodo, cuenta)

        mov = _movimiento_de_abono(abono)
        sesion = None
        if mov is not None:
            sesion = SesionCaja.objects.select_for_update().select_related("empleado").get(pk=mov.sesion_id)
        turno = _turno_corregido(sesion, abono.monto, abono.metodo_pago, metodo)

        if str(request.data.get("solo_ver") or "").lower() in ("1", "true", "si", "sí"):
            if turno:
                turno.pop("_delta", None)
            return Response({"antes": antes_txt, "despues": despues_txt,
                             "monto": float(abono.monto), "turno": turno})

        motivo = str(request.data.get("motivo") or "").strip()[:200]
        if not motivo:
            return Response({"error": "Escribe por qué se cambia."}, status=400)

        metodo_antes = abono.metodo_pago
        abono.metodo_pago = metodo
        abono.cuenta_bancaria_id = cuenta_id
        abono.save(update_fields=["metodo_pago", "cuenta_bancaria"])
        if mov is not None:
            mov.metodo_pago = metodo
            mov.cuenta_bancaria_id = cuenta_id
            mov.save(update_fields=["metodo_pago", "cuenta_bancaria"])
        if turno and "_delta" in turno and turno["_delta"] != 0:
            sesion.monto_final_sistema += turno["_delta"]
            if sesion.monto_final_real is not None:
                sesion.diferencia = sesion.monto_final_real - sesion.monto_final_sistema
            sesion.save(update_fields=["monto_final_sistema", "diferencia"])
        if turno:
            turno.pop("_delta", None)

        CambioSeparado.objects.create(
            separado=separado, tipo="pago", empleado=_get_empleado(request),
            antes=antes_txt, despues=despues_txt, motivo=motivo,
            abono=abono, sesion=sesion,
        )
        separado = (Separado.objects.select_related("cliente", "tienda", "empleado", "entregado_por", "bono_saldo_favor")
                    .prefetch_related("detalles__producto", "abonos__empleado", "abonos__cuenta_bancaria",
                                      "abonos__cambios__empleado", "cambios__empleado")
                    .get(pk=separado.pk))
        return Response({
            "detail": f"Listo: el pago de ${abono.monto:,.0f} ahora dice {despues_txt}.".replace(",", "."),
            "antes": antes_txt, "despues": despues_txt, "metodo_antes": metodo_antes,
            "turno": turno,
            "separado": SeparadoSerializer(separado, context={"request": request}).data,
        })


# ── Resumen de cliente (para POS y separados) ─────────────
class ClienteResumenView(APIView):
    """
    GET /api/clientes/{pk}/resumen/
    Devuelve info básica del cliente + conteo de separados activos.
    Útil para el badge 'X apartados pendientes' en POS y separados.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request, pk):
        filtro = {"pk": pk}
        if not es_superadmin(request):
            filtro["empresa"] = get_empresa(request)
        try:
            cliente = Cliente.objects.get(**filtro)
        except Cliente.DoesNotExist:
            return Response({"error": "Cliente no encontrado."}, status=404)

        separados_qs = Separado.objects.filter(cliente=cliente)
        activos      = separados_qs.filter(estado="activo")

        deuda_total = activos.aggregate(
            t=Sum("saldo_pendiente"))["t"] or Decimal("0")

        ultimo = separados_qs.order_by("-created_at").first()

        return Response({
            "id":               cliente.id,
            "nombre":           f"{cliente.nombre} {cliente.apellido}",
            "cedula_nit":       cliente.cedula_nit,
            "telefono":         cliente.telefono,
            "separados_activos":  activos.count(),
            "deuda_total":      float(deuda_total),
            "ultimo_separado":  {
                "id":              ultimo.id,
                "total":           float(ultimo.total),
                "saldo_pendiente": float(ultimo.saldo_pendiente),
                "estado":          ultimo.estado,
                "fecha_limite":    str(ultimo.fecha_limite) if ultimo.fecha_limite else None,
                "created_at":      timezone.localtime(ultimo.created_at).isoformat(),
            } if ultimo else None,
        })


# ── Alertas de separados ──────────────────────────────────
class AlertasSeparadosView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        hoy     = timezone.localdate()
        en3dias = hoy + timedelta(days=3)

        qs = scope_qs(
            request,
            Separado.objects.filter(
                estado='activo',
                fecha_limite__isnull=False,
            ).select_related('cliente', 'tienda'),
        )

        if request.user.rol == 'cajero':
            qs = qs.filter(tienda_id=request.user.tienda_id)
        else:
            tienda_id = request.query_params.get('tienda_id')
            if tienda_id:
                qs = qs.filter(tienda_id=tienda_id)

        vencidos   = qs.filter(fecha_limite__lt=hoy)
        por_vencer = qs.filter(
            fecha_limite__gte=hoy, fecha_limite__lte=en3dias)

        def serializar(sep):
            return {
                'id':              sep.id,
                'cliente':         f"{sep.cliente.nombre} "
                                   f"{sep.cliente.apellido}",
                'tienda':          sep.tienda.nombre,
                'saldo_pendiente': float(sep.saldo_pendiente),
                'fecha_limite':    str(sep.fecha_limite),
                'dias_restantes':  (sep.fecha_limite - hoy).days,
                'telefono':        sep.cliente.telefono or '',
            }

        return Response({
            'vencidos':      [serializar(s) for s in vencidos],
            'por_vencer':    [serializar(s) for s in por_vencer],
            'total_alertas': vencidos.count() + por_vencer.count(),
        })


# ── Créditos de un cliente ────────────────────────────────
class CreditosClienteView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, pk):
        from ventas.models import Venta
        empresa = get_empresa(request)
        if empresa:
            cliente = Cliente.objects.filter(pk=pk, empresa=empresa).first()
        else:
            cliente = Cliente.objects.filter(pk=pk).first()
        if not cliente:
            return Response({'error': 'Cliente no encontrado.'}, status=404)

        filtro_empresa = {'empresa': empresa} if empresa else {}
        ventas_qs = Venta.objects.filter(
            cliente=cliente, a_credito=True, estado='completada', **filtro_empresa
        ).prefetch_related('pagos').order_by('-created_at')

        ventas_data = []
        deuda_total = Decimal('0')
        for v in ventas_qs:
            saldo = v.saldo_pendiente
            deuda_total += max(saldo, Decimal('0'))
            ventas_data.append({
                'id':               v.id,
                'numero_factura':   v.numero_factura,
                'total':            float(v.total),
                'total_pagado':     float(v.total_pagado),
                'saldo_pendiente':  float(max(saldo, Decimal('0'))),
                'fecha':            timezone.localtime(v.created_at).isoformat(),
                'estado_credito':   'pagado' if saldo <= 0 else 'pendiente',
                # Para elegir a qué cuenta de esa tienda entra un abono.
                'tienda_id':        v.tienda_id,
            })

        return Response({
            'cliente_id':        cliente.id,
            'limite_credito':    float(cliente.limite_credito),
            'deuda_total':       float(deuda_total),
            'credito_disponible': float(cliente.limite_credito - deuda_total),
            'ventas':            ventas_data,
        })


# ── Abonos por fecha ──────────────────────────────────────
class AbonosPorFechaView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        fecha     = request.query_params.get("fecha")
        tienda_id = request.query_params.get("tienda_id")

        if not fecha:
            return Response(
                {"error": "Parámetro 'fecha' requerido."}, status=400)

        qs = scope_qs(
            request,
            AbonoSeparado.objects.select_related("separado__cliente", "empleado", "cuenta_bancaria"),
            campo_empresa="separado__tienda__empresa",
        )

        qs = qs.filter(created_at__date=fecha)

        if request.user.rol == "cajero":
            qs = qs.filter(
                separado__tienda_id=request.user.tienda_id)
        elif tienda_id:
            qs = qs.filter(separado__tienda_id=tienda_id)

        data = [{
            "id":              a.id,
            "separado_id":     a.separado_id,
            "cliente_nombre":  f"{a.separado.cliente.nombre} "
                               f"{a.separado.cliente.apellido}",
            "empleado_nombre": (
                f"{a.empleado.nombre} {a.empleado.apellido}"
                if a.empleado else ""
            ),
            "monto":           float(a.monto),
            "metodo_pago":     a.metodo_pago,
            "cuenta_nombre":   a.cuenta_bancaria.nombre if a.cuenta_bancaria else None,
            "created_at":      timezone.localtime(a.created_at).isoformat(),
        } for a in qs]

        return Response({
            "abonos": data,
            "total":  sum(d["monto"] for d in data),
        })


# ── Recordatorios WhatsApp de separados ──────────────────
class RecordatoriosSeparadosView(APIView):
    """
    POST /api/clientes/separados/recordatorios/?dias=3&tienda_id=X
    Solo admin/supervisor. Envía WhatsApp a clientes con separados
    activos que vencen en los próximos `dias` días.
    """
    permission_classes = [EsAdminOSupervisor]

    def post(self, request):
        try:
            dias = int(request.query_params.get("dias", 3))
        except (TypeError, ValueError):
            dias = 3
        tienda_id = request.query_params.get("tienda_id")

        hoy     = timezone.localdate()
        limite  = hoy + timedelta(days=dias)

        # La app puede mandar los separados que eligió (vencidos incluidos).
        # Sin lista: como siempre, los que vencen en los próximos `dias`.
        ids = request.data.get("separado_ids") if hasattr(request, "data") else None
        base = Separado.objects.filter(estado="activo").select_related("cliente", "tienda")
        if isinstance(ids, list) and ids:
            try:
                ids = [int(i) for i in ids]
            except (TypeError, ValueError):
                return Response({"error": "Lista de separados no válida."}, status=400)
            base = base.filter(pk__in=ids)
        else:
            base = base.filter(fecha_limite__isnull=False,
                               fecha_limite__gte=hoy, fecha_limite__lte=limite)
        qs = scope_qs(request, base)

        if tienda_id:
            qs = qs.filter(tienda_id=tienda_id)

        empresa = get_empresa(request)
        if not empresa:
            return Response({"error": "No se pudo determinar la empresa."}, status=400)

        separados_data = []
        for sep in qs:
            separados_data.append({
                "separado_id":    sep.id,
                "cliente_nombre": f"{sep.cliente.nombre} {sep.cliente.apellido}".strip(),
                "tienda_nombre":  sep.tienda.nombre,
                "fecha_limite":   sep.fecha_limite.strftime("%d/%m/%Y"),
                "saldo_pendiente": f"{int(sep.saldo_pendiente):,}".replace(",", "."),
                "telefono":       sep.cliente.telefono,
            })

        if not separados_data:
            return Response({
                "enviados":      0,
                "sin_telefono":  [],
                "errores":       [],
                "mensaje":       f"No hay separados que venzan en los próximos {dias} días.",
            })

        from configuracion.whatsapp_service import enviar_recordatorio_separado
        resultado = enviar_recordatorio_separado(
            empresa_id=empresa.id,
            tienda_id=int(tienda_id) if tienda_id else None,
            separados=separados_data,
        )
        resultado["total_encontrados"] = len(separados_data)
        return Response(resultado)


# ── Tiers de fidelización ─────────────────────────────────
def _get_empresa_tier(request):
    """Para superadmin requiere ?empresa=ID; para el resto usa su empresa."""
    if es_superadmin(request):
        from empresas.models import Empresa
        empresa_id = request.query_params.get("empresa") or request.data.get("empresa")
        if not empresa_id:
            return None
        return Empresa.objects.filter(pk=empresa_id).first()
    return get_empresa(request)


class TierConfigListCreateView(generics.ListCreateAPIView):
    serializer_class   = TierConfigSerializer
    permission_classes = [EsAdminOSupervisor]

    def get_queryset(self):
        empresa = _get_empresa_tier(self.request)
        if empresa is None:
            return TierConfig.objects.none()
        return TierConfig.objects.filter(empresa=empresa)

    def perform_create(self, serializer):
        empresa = _get_empresa_tier(self.request)
        if empresa is None:
            raise ValidationError({"empresa": "Se requiere ?empresa=ID para superadmin."})
        serializer.save(empresa=empresa)


class TierConfigDetailView(generics.RetrieveUpdateDestroyAPIView):
    serializer_class   = TierConfigSerializer
    permission_classes = [EsAdminOSupervisor]

    def get_queryset(self):
        empresa = _get_empresa_tier(self.request)
        if empresa is None:
            return TierConfig.objects.none()
        return TierConfig.objects.filter(empresa=empresa)