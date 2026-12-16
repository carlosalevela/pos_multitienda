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
from .de_cambio import CambioDisponibleView, CambiosRecientesView, DesdeCambioView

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
    # Lo que se llevó en un cambio (DEV-12) se devuelve como si fuera una factura.
    path("desde-cambio/", DesdeCambioView.as_view(), name="desde_cambio"),
    path("cambio/<int:pk>/disponible/", CambioDisponibleView.as_view(), name="cambio_disponible"),
    path("cambio/recientes/", CambiosRecientesView.as_view(), name="cambios_recientes"),

    # GET   /api/devoluciones/autorizadores/?tienda_id=
    path("autorizadores/", AutorizadoresView.as_view(), name="devolucion_autorizadores"),

    # GET   /api/devoluciones/<id>/
    path("<int:pk>/",          DevolucionDetailView.as_view(),  name="devolucion_detail"),

    # POST  /api/devoluciones/<id>/cancelar/
    path("<int:pk>/cancelar/", CancelarDevolucionView.as_view(), name="cancelar_devolucion"),
]