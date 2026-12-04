from django.urls import path
from .views import (ConfigTiendaView, ConfigImpresionView, ConfigDefaultsView,
                    CuentaBancariaListView, CuentaBancariaDetailView, ResumenCuentasView,
                    AppVersionView)
from .cuentas_views import CuentasExtractoView, CuentasExportarView, SaldoCuentaView

urlpatterns = [
    path("defaults/",                                         ConfigDefaultsView.as_view(),     name="config_defaults"),
    path("tienda/<int:tienda_id>/",                           ConfigTiendaView.as_view(),        name="config_tienda"),
    path("impresion/<int:tienda_id>/",                        ConfigImpresionView.as_view(),     name="config_impresion"),
    # Cuentas bancarias / Nequi / DaviPlata
    path("cuentas/<int:tienda_id>/",                          CuentaBancariaListView.as_view(),  name="cuentas_list"),
    path("cuentas/<int:tienda_id>/resumen/",                  ResumenCuentasView.as_view(),      name="cuentas_resumen"),
    path("cuentas/<int:tienda_id>/<int:cuenta_id>/",          CuentaBancariaDetailView.as_view(),name="cuentas_detail"),
    # Contabilidad › Cuentas (admin y superadmin)
    path("cuentas-extracto/",                                 CuentasExtractoView.as_view(),     name="cuentas_extracto"),
    path("cuentas-extracto/exportar/",                        CuentasExportarView.as_view(),     name="cuentas_exportar"),
    path("cuentas-saldo/<int:cuenta_id>/",                    SaldoCuentaView.as_view(),         name="cuentas_saldo"),
    path("version/",                                           AppVersionView.as_view(),          name="app_version"),
]
