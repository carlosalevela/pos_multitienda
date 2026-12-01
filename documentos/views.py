import unicodedata
from datetime import date
from urllib.parse import quote

from django.http import HttpResponse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.parsers import MultiPartParser, FormParser

from core.permissions import get_empresa
from tiendas.models import Tienda
from .models import Documento
from .serializers import DocumentoSerializer, DocumentoUploadSerializer

# Tipos que guarda la app (los del modelo más el registro diario y la
# cotización, que se agregaron después). Antes se aceptaba cualquier texto.
TIPOS_VALIDOS = {t for t, _ in Documento._meta.get_field('tipo').choices} | {'formato', 'cotizacion'}
MAX_BYTES = 15 * 1024 * 1024   # un recibo pesa ~15 KB; un cierre largo, menos de 1 MB


def _fecha(valor):
    """'2026-11-21' → date, o None si viene mal (antes daba error 500)."""
    try:
        return date.fromisoformat(valor)
    except (TypeError, ValueError):
        return None


class DocumentoListView(APIView):
    """Lista documentos según el rol del empleado."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        emp = request.user
        rol = emp.rol

        # get_empresa: los admin que no tienen empresa guardada la sacan de su
        # tienda. Antes se usaba emp.empresa (vacía) y no veían ningún documento.
        if rol == 'superadmin':
            qs = Documento.objects.all()
        elif rol in ('admin', 'supervisor'):
            qs = Documento.objects.filter(tienda__empresa=get_empresa(request))
        else:
            qs = Documento.objects.filter(tienda=emp.tienda)

        # Filtros opcionales
        tipo      = request.query_params.get('tipo')
        tienda_id = request.query_params.get('tienda_id')
        desde     = request.query_params.get('desde')
        hasta     = request.query_params.get('hasta')

        # Un filtro mal escrito responde 400 con el motivo (antes: error 500).
        antes = request.query_params.get('antes')
        if tienda_id and not str(tienda_id).isdigit():
            return Response({'error': 'tienda_id debe ser un número'}, status=400)
        for nombre, valor in (('desde', desde), ('hasta', hasta)):
            if valor and _fecha(valor) is None:
                return Response({'error': f'{nombre} debe ser una fecha AAAA-MM-DD'}, status=400)
        antes_dt = parse_datetime(antes) if antes else None
        if antes and antes_dt is None:
            return Response({'error': 'antes debe ser una fecha y hora ISO'}, status=400)

        if tipo:
            qs = qs.filter(tipo=tipo)
        if tienda_id:
            qs = qs.filter(tienda_id=tienda_id)
        if desde:
            qs = qs.filter(fecha__date__gte=_fecha(desde))
        if hasta:
            qs = qs.filter(fecha__date__lte=_fecha(hasta))
        # Para ver los más viejos: la app pide "antes" de la fecha del último
        # que tiene (antes solo se veían los 200 más nuevos).
        if antes_dt:
            qs = qs.filter(fecha__lt=antes_dt)

        # Sin el PDF: para la lista solo hacen falta los datos (antes traía el
        # archivo completo de cada documento).
        qs = qs.select_related('tienda__empresa', 'empleado').defer('contenido')[:400]
        # Si el mismo documento se subió más de una vez (p. ej. un cierre que
        # se reenvió), solo se muestra el más nuevo.
        vistos, unicos = set(), []
        for d in qs:
            k = (d.tienda_id, d.tipo, d.nombre)
            if k in vistos:
                continue
            vistos.add(k)
            unicos.append(d)
            if len(unicos) >= 200:
                break
        return Response(DocumentoSerializer(unicos, many=True).data)


class DocumentoUploadView(APIView):
    """Recibe un PDF y lo almacena en la base de datos."""
    permission_classes = [IsAuthenticated]
    parser_classes     = [MultiPartParser, FormParser]

    def post(self, request):
        ser = DocumentoUploadSerializer(data=request.data)
        if not ser.is_valid():
            return Response(ser.errors, status=status.HTTP_400_BAD_REQUEST)

        data    = ser.validated_data
        archivo = data['archivo']
        if data['tipo'] not in TIPOS_VALIDOS:
            return Response({'tipo': [f"Tipo desconocido: {data['tipo']}"]}, status=400)
        if archivo.size > MAX_BYTES:
            return Response({'archivo': ['El archivo pesa más de 15 MB']}, status=400)

        try:
            tienda = Tienda.objects.get(id=data['tienda_id'])
        except Tienda.DoesNotExist:
            return Response({'error': 'Tienda no encontrada'}, status=400)
        # Solo a tiendas de su empresa (el cajero, solo a la suya).
        u = request.user
        if u.rol != 'superadmin':
            if tienda.empresa_id != getattr(get_empresa(request), 'id', None):
                return Response({'error': 'Sin permiso'}, status=403)
            if u.rol == 'cajero' and tienda.id != u.tienda_id:
                return Response({'error': 'Sin permiso'}, status=403)

        contenido = archivo.read()
        # Solo PDF de verdad: antes se guardaba cualquier cosa (una página de
        # error, un archivo cortado) y después no abría.
        if not contenido.startswith(b'%PDF'):
            return Response({'archivo': ['El archivo no es un PDF']}, status=400)
        size_kb   = max(1, round(len(contenido) / 1024))

        # El mismo documento (tienda + tipo + nombre) se reemplaza en vez de
        # duplicarse: antes un cierre reenviado quedaba dos veces.
        doc = (Documento.objects.filter(tienda=tienda, tipo=data['tipo'], nombre=data['nombre'])
               .order_by('-fecha').first())
        if doc:
            doc.contenido = contenido
            doc.size_kb = size_kb
            doc.empleado = request.user
            # Con la fecha de ahora: si no, el documento rehecho quedaba en el
            # día en que se subió la primera vez.
            doc.fecha = timezone.now()
            doc.save(update_fields=['contenido', 'size_kb', 'empleado', 'fecha'])
        else:
            doc = Documento.objects.create(
                tienda    = tienda,
                empleado  = request.user,
                tipo      = data['tipo'],
                nombre    = data['nombre'],
                contenido = contenido,
                size_kb   = size_kb,
            )

        return Response(DocumentoSerializer(doc).data, status=status.HTTP_201_CREATED)


class DocumentoDescargarView(APIView):
    """Devuelve el PDF como respuesta descargable."""
    permission_classes = [IsAuthenticated]

    def get(self, request, pk):
        try:
            doc = Documento.objects.select_related('tienda__empresa').get(pk=pk)
        except Documento.DoesNotExist:
            return Response({'error': 'Documento no encontrado'}, status=404)

        emp = request.user
        # Verificar permiso
        if emp.rol == 'cajero' and doc.tienda != emp.tienda:
            return Response({'error': 'Sin permiso'}, status=403)
        if emp.rol in ('admin', 'supervisor') and doc.tienda.empresa_id != getattr(get_empresa(request), 'id', None):
            return Response({'error': 'Sin permiso'}, status=403)

        response = HttpResponse(bytes(doc.contenido), content_type='application/pdf')
        # Nombre con tildes o eñes: va también en UTF-8 (RFC 5987); el nombre
        # simple, sin ellas, para los visores viejos.
        simple = (unicodedata.normalize('NFKD', doc.nombre).encode('ascii', 'ignore').decode()
                  .replace('"', '') or 'documento.pdf')
        response['Content-Disposition'] = (
            f"inline; filename=\"{simple}\"; filename*=UTF-8''{quote(doc.nombre)}")
        return response
