from django.urls import path
from .views import (
    ProveedorListCreateView, ProveedorDetailView, ProveedorSimpleListView,
    CompraListCreateView, CompraDetailView,
    RecibirCompraView, RevisarCompraView, CancelarCompraView,
    ParsearFacturaView, FacturaCompraView, CompararFacturaView,
    CuentasPagarView, MarcarPagadaView,
)

urlpatterns = [
    path("",                                   ProveedorListCreateView.as_view(), name="proveedores"),
    path("simple/",                            ProveedorSimpleListView.as_view(), name="proveedores_simple"),
    path("<int:pk>/",                          ProveedorDetailView.as_view(),     name="proveedor_detail"),
    path("compras/",                           CompraListCreateView.as_view(),    name="compras"),
    path("compras/<int:pk>/",                  CompraDetailView.as_view(),        name="compra_detail"),
    path("compras/<int:pk>/recibir/",          RecibirCompraView.as_view(),       name="recibir_compra"),
    path("compras/<int:pk>/revisar/",          RevisarCompraView.as_view(),       name="revisar_compra"),
    path("compras/<int:pk>/factura/",          FacturaCompraView.as_view(),       name="factura_compra"),
    path("compras/<int:pk>/factura/comparar/", CompararFacturaView.as_view(),     name="comparar_factura"),
    path("compras/<int:pk>/cancelar/",         CancelarCompraView.as_view(),      name="cancelar_compra"),
    path("compras/<int:pk>/marcar-pagada/",    MarcarPagadaView.as_view(),        name="marcar_pagada"),
    path("compras/parsear-factura/",           ParsearFacturaView.as_view(),      name="parsear_factura"),
    path("cuentas-pagar/",                     CuentasPagarView.as_view(),        name="cuentas_pagar"),
]