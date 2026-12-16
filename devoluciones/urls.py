from django.urls import path
from .views import (
    CrearDevolucionView,
    CancelarDevolucionView,
    DevolucionListView,
    DevolucionDetailView,
    CambioProductoView,
    AutorizadoresView,
)
from .separados import CambioSeparadoView, SeparadoDisponibleView, SeparadosPagadosView

urlpatterns = [
    # POST  /api/devoluciones/
    path("",                   CrearDevolucionView.as_view(),   name="crear_devolucion"),

    # GET   /api/devoluciones/lista/
    path("lista/",             DevolucionListView.as_view(),    name="lista_devoluciones"),

    path("cambio/", CambioProductoView.as_view(), name="cambio_producto"),

    # POST  /api/devoluciones/separado/   (cambio o devolución de un separado pagado)
    path("separado/", CambioSeparadoView.as_view(), name="cambio_separado"),
    path("separado/pagados/", SeparadosPagadosView.as_view(), name="separados_pagados"),
    path("separado/<int:pk>/disponible/", SeparadoDisponibleView.as_view(), name="separado_disponible"),

    # GET   /api/devoluciones/autorizadores/?tienda_id=
    path("autorizadores/", AutorizadoresView.as_view(), name="devolucion_autorizadores"),

    # GET   /api/devoluciones/<id>/
    path("<int:pk>/",          DevolucionDetailView.as_view(),  name="devolucion_detail"),

    # POST  /api/devoluciones/<id>/cancelar/
    path("<int:pk>/cancelar/", CancelarDevolucionView.as_view(), name="cancelar_devolucion"),
]