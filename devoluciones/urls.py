from django.urls import path
from .views import (
    CrearDevolucionView,
    CancelarDevolucionView,
    DevolucionListView,
    DevolucionDetailView,
    CambioProductoView,
    AutorizadoresView,
)

urlpatterns = [
    # POST  /api/devoluciones/
    path("",                   CrearDevolucionView.as_view(),   name="crear_devolucion"),

    # GET   /api/devoluciones/lista/
    path("lista/",             DevolucionListView.as_view(),    name="lista_devoluciones"),

    path("cambio/", CambioProductoView.as_view(), name="cambio_producto"),

    # GET   /api/devoluciones/autorizadores/?tienda_id=
    path("autorizadores/", AutorizadoresView.as_view(), name="devolucion_autorizadores"),

    # GET   /api/devoluciones/<id>/
    path("<int:pk>/",          DevolucionDetailView.as_view(),  name="devolucion_detail"),

    # POST  /api/devoluciones/<id>/cancelar/
    path("<int:pk>/cancelar/", CancelarDevolucionView.as_view(), name="cancelar_devolucion"),
]