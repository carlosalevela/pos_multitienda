from datetime import date, timedelta
from decimal import Decimal

from django.db import transaction
from django.db.models import Count, Max, Q, Sum
from django.utils import timezone
from rest_framework import generics, status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from core.permissions import es_superadmin, get_empresa

from .models import Bono, UsoBono

# Bonos que no se vendieron: saldo a favor de un separado cancelado o de una
# devolución o un cambio. No entró plata nueva.
SALDO_FAVOR = ('separado', 'devolucion')
# Bono que el cliente compró en una tienda sin el sistema: tampoco entra plata.
OTRA_TIENDA = 'otra_tienda'
SIN_PLATA = SALDO_FAVOR + (OTRA_TIENDA,)

ORIGENES = {
    'aqui':  lambda qs: qs.exclude(metodo_pago__in=SIN_PLATA),
    'favor': lambda qs: qs.filter(metodo_pago__in=SALDO_FAVOR),
    'otra':  lambda qs: qs.filter(metodo_pago=OTRA_TIENDA),
}


def _bonos(request):
    """Solo los bonos de la empresa del usuario. Antes se buscaban solo por
    código y un bono de una empresa servía en otra."""
    qs = Bono.objects.all()
    if es_superadmin(request):
        return qs
    return qs.filter(empresa=get_empresa(request))
from .serializers import (
    BonoListSerializer,
    BonoSerializer,
    RedimirBonoSerializer,
    ValidarBonoSerializer,
    estado_real,
    origen,
)


def _filtro_estado(qs, estado, hoy):
    """Estados como se ven: "activo" = con saldo y sin vencer; "vencido" =
    marcado vencido o activo con la fecha pasada; "por_vencer" = activo que
    vence en los próximos 30 días."""
    if estado == 'activo':
        return qs.filter(estado='activo', fecha_vencimiento__gte=hoy)
    if estado == 'vencido':
        return qs.filter(Q(estado='vencido') | Q(estado='activo', fecha_vencimiento__lt=hoy))
    if estado == 'por_vencer':
        return qs.filter(estado='activo', fecha_vencimiento__gte=hoy,
                         fecha_vencimiento__lte=hoy + timedelta(days=30))
    if estado:
        return qs.filter(estado=estado)
    return qs


def _alcance(request):
    """Los bonos que puede ver el usuario, con los filtros de empresa y tienda.
    tienda_id/empresa_id vacíos o 0 = todas (antes la app mandaba tienda 0 para
    el superadmin y no le salía ninguno)."""
    qs = _bonos(request)
    emp = str(request.query_params.get('empresa_id') or '').strip()
    tie = str(request.query_params.get('tienda_id') or '').strip()
    if emp.isdigit() and int(emp) > 0 and es_superadmin(request):
        qs = qs.filter(empresa_id=int(emp))
    if tie.isdigit() and int(tie) > 0:
        qs = qs.filter(tienda_origen_id=int(tie))
    return qs

# Mapa de métodos del mini-POS de bonos → choices de Venta
_METODO_VENTA = {
    'efectivo':      'efectivo',
    'tarjeta':       'tarjeta',
    'transferencia': 'transferencia',
    'nequi':         'transferencia',
    'daviplata':     'transferencia',
}


class BonoVenderView(APIView):
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request):
        empresa_id      = request.data.get('empresa_id')
        tienda_id       = request.data.get('tienda_id')
        valor           = request.data.get('valor')
        cliente_id      = request.data.get('cliente_id')
        metodo_pago     = request.data.get('metodo_pago', 'efectivo')
        monto_recibido  = request.data.get('monto_recibido')
        sesion_caja_id  = request.data.get('sesion_caja_id')

        if not empresa_id or not tienda_id or not valor:
            return Response(
                {'error': 'empresa_id, tienda_id y valor son requeridos'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # La tienda tiene que ser de la empresa del usuario.
        from tiendas.models import Tienda
        from caja.models import SesionCaja
        tiendas = Tienda.objects.filter(pk=tienda_id)
        if not es_superadmin(request):
            tiendas = tiendas.filter(empresa=get_empresa(request))
        tienda = tiendas.first()
        if tienda is None:
            return Response({'error': 'Tienda no encontrada.'}, status=status.HTTP_404_NOT_FOUND)
        empresa_id = tienda.empresa_id

        # La plata del bono entra a la caja abierta de esa tienda. Antes, sin
        # caja, el bono se creaba y esa plata no quedaba en ningún cierre.
        sesion = SesionCaja.objects.filter(tienda=tienda, estado='abierta').first()
        if sesion is None:
            return Response(
                {'error': f'{tienda.nombre} no tiene la caja abierta. Ábrela para vender bonos.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        sesion_caja_id = sesion.id

        try:
            valor_dec = Decimal(str(valor))
            if valor_dec <= 0:
                raise ValueError
        except (ValueError, Exception):
            return Response(
                {'error': 'valor debe ser un número positivo'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        monto_rec_dec = None
        if monto_recibido is not None:
            try:
                monto_rec_dec = Decimal(str(monto_recibido))
            except Exception:
                pass

        # En efectivo no se puede recibir menos que el bono (antes un bono de
        # $50.000 se creaba recibiendo $20.000).
        if monto_rec_dec is not None and monto_rec_dec < valor_dec and metodo_pago == 'efectivo':
            return Response(
                {'error': f'Recibido ${monto_rec_dec:,.0f} es menos que el bono (${valor_dec:,.0f}).'.replace(',', '.')},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if cliente_id:
            from clientes.models import Cliente
            if not Cliente.objects.filter(pk=cliente_id, empresa_id=empresa_id).exists():
                return Response({'error': 'Cliente no encontrado.'}, status=status.HTTP_400_BAD_REQUEST)

        vuelta = max(Decimal('0'), (monto_rec_dec or valor_dec) - valor_dec)

        # Por transferencia o tarjeta: a qué cuenta o datáfono entró, para
        # que el cierre lo muestre en esa cuenta.
        cuenta_id = None
        if metodo_pago != 'efectivo' and request.data.get('cuenta_destino'):
            from clientes.views import _cuenta_valida
            cuenta_id = _cuenta_valida(request.data.get('cuenta_destino'), tienda)

        # ── Crear Venta para que aparezca en reportes ────────────────────────
        venta_bono = None
        if sesion_caja_id:
            from ventas.models import Venta
            metodo_venta = _METODO_VENTA.get(metodo_pago, 'efectivo')
            numero_factura = Venta.generar_numero_factura(tienda.empresa)
            venta_bono = Venta.objects.create(
                empresa_id      = empresa_id,
                tienda_id       = tienda_id,
                sesion_caja_id  = sesion_caja_id,
                empleado        = request.user,
                cliente_id      = cliente_id or None,
                numero_factura  = numero_factura,
                subtotal        = valor_dec,
                total           = valor_dec,
                metodo_pago     = metodo_venta,
                monto_recibido  = monto_rec_dec or valor_dec,
                vuelto          = vuelta,
                cuenta_destino_id = cuenta_id,
                observaciones   = f'Venta de bono de regalo',
            )

        bono = Bono.objects.create(
            empresa_id       = empresa_id,
            tienda_origen_id = tienda_id,
            valor_original   = valor_dec,
            saldo            = valor_dec,
            metodo_pago      = metodo_pago,
            monto_recibido   = monto_rec_dec,
            venta_origen     = venta_bono,
            cliente_id       = cliente_id or None,
            creado_por       = request.user,
        )

        # Actualizar la observación de la venta con el código generado
        if venta_bono:
            venta_bono.observaciones = f'Bono de regalo {bono.codigo}'
            venta_bono.save(update_fields=['observaciones'])

        data = BonoSerializer(bono).data
        data['vuelta']          = float(vuelta)
        data['venta_id']        = venta_bono.id if venta_bono else None
        data['numero_factura']  = venta_bono.numero_factura if venta_bono else ''
        return Response(data, status=status.HTTP_201_CREATED)


class BonoValidarView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        serializer = ValidarBonoSerializer(data=request.query_params)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        codigo = serializer.validated_data['codigo'].strip().upper()
        try:
            bono = _bonos(request).get(codigo=codigo)
        except Bono.DoesNotExist:
            return Response(
                {'error': 'Código de bono no encontrado'},
                status=status.HTTP_404_NOT_FOUND,
            )

        data = BonoSerializer(bono).data
        data['esta_vigente'] = bono.esta_vigente
        return Response(data)


class BonoRedimirView(APIView):
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request):
        serializer = RedimirBonoSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        codigo   = serializer.validated_data['codigo'].strip().upper()
        monto    = serializer.validated_data['monto']
        venta_id = serializer.validated_data['venta_id']
        tienda_id = serializer.validated_data['tienda_id']

        try:
            bono = _bonos(request).select_for_update().get(codigo=codigo)
        except Bono.DoesNotExist:
            return Response(
                {'error': 'Código de bono no encontrado'},
                status=status.HTTP_404_NOT_FOUND,
            )

        if not bono.esta_vigente:
            return Response(
                {'error': f'El bono no está vigente (estado: {estado_real(bono)})'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # La compra tiene que ser de la misma empresa (antes se podía gastar un
        # bono con una venta de otra empresa) y no estar anulada.
        from ventas.models import Venta
        venta = Venta.objects.filter(pk=venta_id, empresa_id=bono.empresa_id).exclude(estado='anulada').first()
        if venta is None or (tienda_id and venta.tienda_id != tienda_id):
            return Response({'error': 'La venta no es de esta empresa o tienda.'},
                            status=status.HTTP_400_BAD_REQUEST)

        if monto <= 0:
            return Response(
                {'error': 'El monto a redimir debe ser positivo'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        monto_a_usar = min(monto, bono.saldo)
        saldo_antes   = bono.saldo
        saldo_despues = bono.saldo - monto_a_usar

        UsoBono.objects.create(
            bono          = bono,
            venta_id      = venta_id,
            tienda_id     = tienda_id,
            monto_usado   = monto_a_usar,
            saldo_antes   = saldo_antes,
            saldo_despues = saldo_despues,
        )

        bono.saldo = saldo_despues
        if bono.saldo == 0:
            bono.estado = 'redimido'
        bono.save(update_fields=['saldo', 'estado'])

        return Response({
            'codigo':        bono.codigo,
            'monto_usado':   str(monto_a_usar),
            'saldo_antes':   str(saldo_antes),
            'saldo_despues': str(saldo_despues),
            'estado':        bono.estado,
        })


class BonoListView(generics.ListAPIView):
    serializer_class   = BonoListSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        qs = (_alcance(self.request)
              .select_related('tienda_origen', 'cliente', 'venta_origen')
              .annotate(n_usos=Count('usos'), ult_uso=Max('usos__created_at')))
        qs = _filtro_estado(qs, self.request.query_params.get('estado'), timezone.localdate())
        o = ORIGENES.get(self.request.query_params.get('origen') or '')
        if o:
            qs = o(qs)
        if self.request.query_params.get('orden') == 'vence':
            qs = qs.order_by('fecha_vencimiento', 'id')
        q = (self.request.query_params.get('q') or '').strip()
        if q:
            # Código, cliente o factura (la de la venta del bono o la de una
            # compra en que se usó).
            qs = qs.filter(
                Q(codigo__icontains=q) | Q(cliente__nombre__icontains=q) |
                Q(cliente__apellido__icontains=q) | Q(venta_origen__numero_factura__icontains=q) |
                Q(usos__venta__numero_factura__icontains=q)
            ).distinct()
        return qs


class BonoResumenView(APIView):
    """
    Resumen para el admin y el superadmin: lo que hay por usar (lo que se le
    debe a los clientes en mercancía), lo vendido y lo usado en el período,
    los que vencen pronto, el saldo a favor de separados, cuántos hay en cada
    estado y, para elegir, cada empresa y tienda con su saldo.
    Parámetros: empresa_id (superadmin), tienda_id, desde, hasta (AAAA-MM-DD).
    """
    permission_classes = [IsAuthenticated]

    MEDIOS = {'efectivo': 'efectivo', 'tarjeta': 'tarjeta', 'transferencia': 'transferencia',
              'nequi': 'transferencia', 'daviplata': 'transferencia'}

    def get(self, request):
        rol = getattr(request.user, 'rol', '')
        if rol not in ('admin', 'superadmin', 'supervisor', 'cajero'):
            return Response({'error': 'Sin permiso'}, status=status.HTTP_403_FORBIDDEN)
        hoy = timezone.localdate()
        try:
            desde = date.fromisoformat(request.query_params.get('desde') or hoy.replace(day=1).isoformat())
            hasta = date.fromisoformat(request.query_params.get('hasta') or hoy.isoformat())
        except ValueError:
            return Response({'error': 'Fechas inválidas. Usa AAAA-MM-DD.'}, status=400)
        if desde > hasta:
            return Response({'error': 'desde no puede ser después de hasta.'}, status=400)

        base = _alcance(request)
        # «Hoy en esta caja»: la tienda de la caja (hoy_tienda_id), aunque el
        # admin esté viendo los bonos de todas.
        tienda_hoy = str(request.query_params.get('hoy_tienda_id')
                         or request.query_params.get('tienda_id') or '').strip()
        if rol == 'cajero':
            # La cajera ve los bonos de su tienda.
            base = base.filter(tienda_origen_id=request.user.tienda_id)
            tienda_hoy = str(request.user.tienda_id or '')
        vigentes = base.filter(estado='activo', fecha_vencimiento__gte=hoy)
        def tot(qs, campo='saldo'):
            r = qs.aggregate(t=Sum(campo), n=Count('id'))
            return {'total': float(r['t'] or 0), 'cantidad': r['n'] or 0}

        # Vendidos en el período: los que se cobraron en la caja (no los de
        # saldo a favor) y cuya venta no se anuló.
        vendidos = (base.exclude(metodo_pago__in=SIN_PLATA)
                    .filter(created_at__date__gte=desde, created_at__date__lte=hasta)
                    .exclude(venta_origen__estado='anulada'))
        por_medio = {}
        for r in vendidos.values('metodo_pago').annotate(t=Sum('valor_original')):
            m = self.MEDIOS.get(r['metodo_pago'], 'otros')
            por_medio[m] = por_medio.get(m, 0.0) + float(r['t'] or 0)

        # Usados: compras pagadas con bono en el período.
        usos = UsoBono.objects.filter(bono__in=base, created_at__date__gte=desde,
                                      created_at__date__lte=hasta).exclude(venta__estado='anulada')
        u = usos.aggregate(t=Sum('monto_usado'), n=Count('id'))

        vencidos = _filtro_estado(base, 'vencido', hoy)
        estados = {e: _filtro_estado(base, e, hoy).count()
                   for e in ('activo', 'redimido', 'vencido', 'cancelado', 'por_vencer')}

        # Para elegir empresa/tienda: todas las del alcance, aunque no tengan bonos.
        from tiendas.models import Tienda
        tiendas = Tienda.objects.filter(es_bodega=False).select_related('empresa').order_by('empresa__nombre', 'nombre')
        if not es_superadmin(request):
            tiendas = tiendas.filter(empresa=get_empresa(request))
        saldo_tienda = {r['tienda_origen_id']: (float(r['t'] or 0), r['n'])
                        for r in _bonos(request).filter(estado='activo', fecha_vencimiento__gte=hoy)
                        .values('tienda_origen_id').annotate(t=Sum('saldo'), n=Count('id'))}
        empresas = {}
        for t in tiendas:
            e = empresas.setdefault(t.empresa_id, {'id': t.empresa_id,
                                                   'nombre': t.empresa.nombre if t.empresa else '',
                                                   'saldo': 0.0, 'cantidad': 0, 'tiendas': []})
            sal, n = saldo_tienda.get(t.id, (0.0, 0))
            e['tiendas'].append({'id': t.id, 'nombre': t.nombre, 'saldo': sal, 'cantidad': n})
            e['saldo'] += sal
            e['cantidad'] += n

        # Lo que hay por usar, según de dónde salió.
        por_origen = {k: tot(f(vigentes)) for k, f in ORIGENES.items()}

        # Registrados de otra tienda en el período, por tienda (para cobrar
        # entre tiendas).
        otras = (base.filter(metodo_pago=OTRA_TIENDA, created_at__date__gte=desde,
                             created_at__date__lte=hasta).exclude(estado='cancelado')
                 .values('tienda_externa').annotate(t=Sum('valor_original'), n=Count('id'))
                 .order_by('-t'))

        # Hoy en la caja de la tienda: vendidos, registrados de otra tienda y usados.
        hoy_d = None
        if tienda_hoy.isdigit():
            del_dia = _bonos(request).filter(tienda_origen_id=int(tienda_hoy), created_at__date=hoy) \
                .exclude(estado='cancelado')
            vend_hoy = del_dia.exclude(metodo_pago__in=SIN_PLATA).exclude(venta_origen__estado='anulada')
            medios_hoy = {}
            for r in vend_hoy.values('metodo_pago').annotate(t=Sum('valor_original')):
                m = self.MEDIOS.get(r['metodo_pago'], 'otros')
                medios_hoy[m] = medios_hoy.get(m, 0.0) + float(r['t'] or 0)
            usos_hoy = (UsoBono.objects.filter(tienda_id=int(tienda_hoy), created_at__date=hoy)
                        .exclude(venta__estado='anulada').select_related('venta'))
            hoy_d = {
                'fecha': hoy.isoformat(),
                'vendidos': {**tot(vend_hoy, 'valor_original'), 'por_medio': medios_hoy},
                'otra_tienda': tot(del_dia.filter(metodo_pago=OTRA_TIENDA), 'valor_original'),
                'usados': {
                    'total': float(usos_hoy.aggregate(t=Sum('monto_usado'))['t'] or 0),
                    'cantidad': usos_hoy.count(),
                    'facturas': [u.venta.numero_factura for u in usos_hoy[:5]],
                },
            }

        return Response({
            'periodo': {'desde': desde.isoformat(), 'hasta': hasta.isoformat()},
            'por_origen': por_origen,
            'otra_tienda': [{'tienda': r['tienda_externa'] or 'Sin nombre', 'total': float(r['t'] or 0),
                             'cantidad': r['n']} for r in otras],
            'hoy': hoy_d,
            'por_usar': tot(vigentes),
            'vendidos': {**tot(vendidos, 'valor_original'), 'por_medio': por_medio},
            'usados': {'total': float(u['t'] or 0), 'cantidad': u['n'] or 0},
            'por_vencer': tot(_filtro_estado(base, 'por_vencer', hoy)),
            'vencidos_con_saldo': tot(vencidos.filter(saldo__gt=0)),
            'saldo_a_favor': tot(vigentes.filter(metodo_pago__in=SALDO_FAVOR)),
            'estados': estados,
            'empresas': list(empresas.values()),
        })


class BonoDetailView(generics.RetrieveAPIView):
    serializer_class   = BonoSerializer
    permission_classes = [IsAuthenticated]
    lookup_field       = 'codigo'

    def get_queryset(self):
        return (_bonos(self.request).select_related('tienda_origen', 'cliente', 'venta_origen__empleado',
                                                    'cancelado_por', 'creado_por', 'autorizado_por')
                .prefetch_related('usos__tienda', 'usos__venta'))


class BonoCancelarView(APIView):
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def patch(self, request, codigo):
        # Antes leía request.user.perfil (no existe) y siempre negaba.
        if getattr(request.user, 'rol', '') not in ('admin', 'superadmin'):
            return Response(
                {'error': 'Solo admin o superadmin pueden cancelar bonos'},
                status=status.HTTP_403_FORBIDDEN,
            )

        try:
            bono = _bonos(request).select_for_update().get(codigo=codigo.upper())
        except Bono.DoesNotExist:
            return Response({'error': 'Bono no encontrado'}, status=status.HTTP_404_NOT_FOUND)

        if bono.estado in ('redimido', 'cancelado'):
            return Response(
                {'error': f'El bono ya está {bono.estado} y no se puede cancelar'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        motivo = str(request.data.get('motivo') or '').strip()[:200]
        if len(motivo) < 3:
            return Response({'error': 'Escribe por qué se cancela el bono.'},
                            status=status.HTTP_400_BAD_REQUEST)

        saldo_perdido = bono.saldo
        bono.saldo  = Decimal('0')
        bono.estado = 'cancelado'
        bono.cancelado_por = request.user
        bono.cancelado_at = timezone.now()
        bono.motivo_cancelacion = motivo
        bono.save(update_fields=['saldo', 'estado', 'cancelado_por', 'cancelado_at', 'motivo_cancelacion'])

        return Response({
            'codigo': bono.codigo,
            'estado': bono.estado,
            'saldo':  str(bono.saldo),
            'saldo_cancelado': str(saldo_perdido),
        })


def _autoriza(request, tienda):
    """Quién autoriza registrar un bono sin cobro. Supervisora de la tienda o
    administradora: ella misma. Si no, autoriza_id + autoriza_password de una
    de ellas (igual que la devolución de plata, con el mismo límite de intentos)."""
    from django.core.cache import cache
    from devoluciones.reglas import BLOQUEO_SEG, MAX_INTENTOS, puede_autorizar
    from usuarios.models import Empleado
    if puede_autorizar(request.user, tienda):
        return request.user, None
    clave = f"bono-autoriza:{request.user.pk}:{tienda.pk}"
    if (cache.get(clave) or 0) >= MAX_INTENTOS:
        return None, ('Demasiadas contraseñas equivocadas. Espera 10 minutos.', 429)
    try:
        quien = Empleado.objects.select_related('tienda').get(pk=int(request.data.get('autoriza_id')))
    except (Empleado.DoesNotExist, TypeError, ValueError):
        return None, ('Elige quién autoriza.', 400)
    if not puede_autorizar(quien, tienda):
        return None, (f'{quien.nombre} no puede autorizar en esta tienda.', 400)
    if not quien.check_password(str(request.data.get('autoriza_password') or '')):
        n = (cache.get(clave) or 0) + 1
        cache.set(clave, n, BLOQUEO_SEG)
        quedan = MAX_INTENTOS - n
        return None, ('Contraseña equivocada.' + (f' Te quedan {quedan} intentos.' if quedan > 0
                                                 else ' Espera 10 minutos.'), 400)
    cache.delete(clave)
    return quien, None


class BonoOtraTiendaView(APIView):
    """POST /api/bonos/otra-tienda/

    Registra un bono que el cliente compró en una tienda sin el sistema. No se
    cobra nada ni se crea venta: no suma a ventas, al datáfono ni al efectivo.
    {"tienda_id", "valor", "tienda_externa", "papel_numero", "fecha_vencimiento"
     (AAAA-MM-DD, opcional), "cliente_id", "autoriza_id", "autoriza_password"}
    """
    permission_classes = [IsAuthenticated]

    @transaction.atomic
    def post(self, request):
        from tiendas.models import Tienda
        d = request.data
        tiendas = Tienda.objects.filter(pk=d.get('tienda_id') or 0)
        if not es_superadmin(request):
            tiendas = tiendas.filter(empresa=get_empresa(request))
        tienda = tiendas.first()
        if tienda is None:
            return Response({'error': 'Tienda no encontrada.'}, status=status.HTTP_404_NOT_FOUND)
        if (getattr(request.user, 'rol', '') in ('cajero', 'supervisor')
                and request.user.tienda_id and request.user.tienda_id != tienda.id):
            return Response({'error': 'Solo puedes registrar bonos en tu tienda.'}, status=403)

        try:
            valor = Decimal(str(d.get('valor')))
            if valor <= 0:
                raise ValueError
        except (ValueError, ArithmeticError, TypeError):
            return Response({'error': 'Escribe cuánto le queda al bono.'}, status=400)

        externa = ' '.join(str(d.get('tienda_externa') or '').split())[:100]
        if len(externa) < 2:
            return Response({'error': 'Escribe de qué tienda viene el bono.'}, status=400)
        papel = str(d.get('papel_numero') or '').strip()[:40]

        vence = None
        if d.get('fecha_vencimiento'):
            try:
                vence = date.fromisoformat(str(d.get('fecha_vencimiento'))[:10])
            except ValueError:
                return Response({'error': 'La fecha de vencimiento no es válida.'}, status=400)
            if vence < timezone.localdate():
                return Response({'error': 'Ese bono ya está vencido.'}, status=400)

        cliente_id = d.get('cliente_id') or None
        if cliente_id:
            from clientes.models import Cliente
            if not Cliente.objects.filter(pk=cliente_id, empresa_id=tienda.empresa_id).exists():
                return Response({'error': 'Cliente no encontrado.'}, status=400)

        # El mismo papel no se registra dos veces.
        if papel:
            otro = (Bono.objects.filter(empresa_id=tienda.empresa_id, metodo_pago=OTRA_TIENDA,
                                        tienda_externa__iexact=externa, papel_numero__iexact=papel)
                    .exclude(estado='cancelado').select_related('creado_por').first())
            if otro:
                quien = f' por {otro.creado_por.nombre}' if otro.creado_por else ''
                cuando = timezone.localtime(otro.created_at).strftime('%d/%m/%Y')
                return Response({'error': f'El bono de papel {papel} de {externa} ya se registró '
                                          f'el {cuando}{quien}: {otro.codigo}.',
                                 'codigo': otro.codigo}, status=400)

        autoriza, error = _autoriza(request, tienda)
        if error:
            return Response({'error': error[0]}, status=error[1])

        bono = Bono.objects.create(
            empresa_id=tienda.empresa_id, tienda_origen=tienda,
            valor_original=valor, saldo=valor,
            metodo_pago=OTRA_TIENDA, monto_recibido=None,
            cliente_id=cliente_id, fecha_vencimiento=vence,
            creado_por=request.user, autorizado_por=autoriza,
            tienda_externa=externa, papel_numero=papel,
        )
        return Response(BonoSerializer(bono).data, status=status.HTTP_201_CREATED)


class OtrasTiendasView(APIView):
    """GET /api/bonos/otras-tiendas/ → las tiendas de donde se han registrado
    bonos, la más usada primero: [{tienda, cantidad, ultima}]."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        filas = (_bonos(request).filter(metodo_pago=OTRA_TIENDA).exclude(tienda_externa='')
                 .values('tienda_externa').annotate(n=Count('id'), ult=Max('created_at'))
                 .order_by('-ult')[:12])
        return Response([{'tienda': f['tienda_externa'], 'cantidad': f['n'],
                          'ultima': timezone.localtime(f['ult']).isoformat() if f['ult'] else None} for f in filas])
