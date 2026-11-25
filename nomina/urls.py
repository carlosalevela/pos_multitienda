from django.urls import path

from . import views as v

urlpatterns = [
    path("valores/",                          v.ValoresView.as_view(),            name="nomina_valores"),
    path("trabajadores/",                     v.TrabajadoresView.as_view(),       name="nomina_trabajadores"),
    path("trabajadores/<int:pk>/",            v.TrabajadorDetalleView.as_view(),  name="nomina_trabajador"),
    path("trabajadores/<int:pk>/salida/",     v.SalidaView.as_view(),             name="nomina_salida"),
    path("trabajadores/<int:pk>/salida/pagos/", v.PagosSalidaView.as_view(),      name="nomina_salida_pagos"),
    path("trabajadores/<int:pk>/documentos/", v.DocumentosView.as_view(),         name="nomina_documentos"),
    path("documentos/<int:pk>/",              v.DocumentoDetalleView.as_view(),   name="nomina_documento"),
    path("archivos/<int:pk>/",                v.ArchivoView.as_view(),            name="nomina_archivo"),
    path("quincena/",                         v.QuincenaView.as_view(),           name="nomina_quincena"),
    path("lineas/<int:pk>/pagos/",            v.PagosLineaView.as_view(),         name="nomina_pagos_linea"),
    path("pagos/<int:pk>/",                   v.PagoDetalleView.as_view(),        name="nomina_pago"),
    path("mes/",                              v.MesView.as_view(),                name="nomina_mes"),
]
