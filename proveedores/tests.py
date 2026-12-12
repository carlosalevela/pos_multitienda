from decimal import Decimal

from django.test import TestCase
from rest_framework.test import APIClient

from contabilidad.models import Gasto
from empresas.models import Empresa
from productos.models import Categoria, Inventario, Producto
from tiendas.models import Tienda
from usuarios.models import Empleado

from .models import CodigoProveedor, Compra, Proveedor
from .views import _fila_a_producto, _linea_texto_a_producto, juntar_repetidas


class LectorFacturaTests(TestCase):
    """El lector de PDF: el código del proveedor va aparte y no se pierden líneas."""

    def test_codigo_de_numeros_antes_del_nombre(self):
        p = _linea_texto_a_producto("1 102345 BALACA TERCIOPELO 12 700 8.400")
        self.assertEqual(p["nombre"], "BALACA TERCIOPELO")
        self.assertEqual(p["codigo"], "102345")
        self.assertEqual((p["cantidad"], p["precio_unitario"]), (12, 700))

    def test_ean_antes_del_nombre(self):
        p = _linea_texto_a_producto("7701234567890 TERMO ACERO 500ML 6 22.000 132.000")
        self.assertEqual(p["nombre"], "TERMO ACERO 500ML")
        self.assertEqual(p["codigo"], "7701234567890")
        self.assertEqual((p["cantidad"], p["precio_unitario"]), (6, 22000))

    def test_codigo_con_letras_no_queda_en_el_nombre(self):
        p = _linea_texto_a_producto("PRV-0117 DIADEMA PERLAS DOBLE 48 1.500 72.000")
        self.assertEqual((p["nombre"], p["codigo"]), ("DIADEMA PERLAS DOBLE", "PRV-0117"))
        t = _fila_a_producto(["PRV-0117", "DIADEMA PERLAS DOBLE", "48", "1.500", "72.000"])
        self.assertEqual((t["nombre"], t["codigo"], t["cantidad"]), ("DIADEMA PERLAS DOBLE", "PRV-0117", 48))
        t = _fila_a_producto(["3", "102345", "BALACA TERCIOPELO", "12", "700", "8.400"])
        self.assertEqual((t["nombre"], t["codigo"], t["cantidad"], t["precio_unitario"]),
                         ("BALACA TERCIOPELO", "102345", 12, 700))

    def test_sin_codigo_sigue_leyendo(self):
        p = _linea_texto_a_producto("DIADEMA PERLAS 48 1.500 72.000")
        self.assertEqual((p["nombre"], p["codigo"], p["cantidad"]), ("DIADEMA PERLAS", "", 48))

    def test_lineas_repetidas_se_suman(self):
        r = juntar_repetidas([
            {"nombre": "Bamba", "codigo": "", "cantidad": 24.0, "precio_unitario": 1200.0},
            {"nombre": "Bamba", "codigo": "", "cantidad": 12.0, "precio_unitario": 1200.0},
            {"nombre": "Bamba", "codigo": "", "cantidad": 24.0, "precio_unitario": 1500.0},
        ])
        self.assertEqual([(x["cantidad"], x["repetido"]) for x in r], [(36.0, 2), (24.0, 1)])


class CompraRecibirTests(TestCase):

    def setUp(self):
        self.empresa = Empresa.objects.create(nombre="Empresa Uno", nit="900", maneja_mayoreo=True,
                                              cantidad_mayoreo=6)
        self.centro = Tienda.objects.create(empresa=self.empresa, nombre="Tienda Centro")
        self.norte = Tienda.objects.create(empresa=self.empresa, nombre="Tienda Norte")
        self.admin = Empleado.objects.create_user(
            email="admin@prueba.co", password="x", nombre="Admin", apellido="Prueba",
            cedula="1", rol="admin", empresa=self.empresa, tienda=self.centro)
        self.api = APIClient()
        self.api.force_authenticate(self.admin)
        self.prov = Proveedor.objects.create(empresa=self.empresa, nombre="Proveedor Uno")
        self.cabello = Categoria.objects.create(empresa=self.empresa, nombre="Accesorios cabello")
        self.balaca = Producto.objects.create(empresa=self.empresa, nombre="Balaca terciopelo",
                                              categoria=self.cabello, precio_compra=600, precio_venta=2500)
        Inventario.objects.create(producto=self.balaca, tienda=self.centro, stock_actual=12)
        for n in ("Diadema perlas", "Diadema lisa", "Diadema strass"):
            Producto.objects.create(empresa=self.empresa, nombre=n, categoria=self.cabello,
                                    precio_compra=900, precio_venta=3000)

    def crear_orden(self, lineas, **extra):
        r = self.api.post("/api/proveedores/compras/", {
            "proveedor": self.prov.id, "tienda": None, "detalles": lineas, **extra}, format="json")
        self.assertEqual(r.status_code, 201, r.data)
        return Compra.objects.get(pk=r.data["id"])

    def test_orden_sin_tienda_ni_reparto(self):
        c = self.crear_orden([{"nombre_libre": "Balaca terciopelo negra", "codigo_proveedor": " prv-0102",
                               "cantidad": 10, "precio_unitario": 700}])
        self.assertIsNone(c.tienda_id)
        self.assertEqual(c.detalles.get().codigo_proveedor, "PRV-0102")
        # Quien tiene tienda asignada también la ve en la lista.
        r = self.api.get("/api/proveedores/compras/", {"tienda_id": self.centro.id})
        ids = [x["id"] for x in (r.data["results"] if isinstance(r.data, dict) else r.data)]
        self.assertEqual(ids, [c.id])

    def test_barrido_y_recibir_con_unir_nuevo_y_bodega(self):
        c = self.crear_orden([
            {"nombre_libre": "Balaca terciopelo negra", "codigo_proveedor": "PRV-0102",
             "cantidad": 10, "precio_unitario": 700},
            {"nombre_libre": "Diadema perlas doble", "codigo_proveedor": "PRV-0117",
             "cantidad": 48, "precio_unitario": 1500},
            {"nombre_libre": "Llavero peluche osito", "codigo_proveedor": "PRV-0144",
             "cantidad": 24, "precio_unitario": 3200},
        ], a_credito=True, fecha_vencimiento="2099-01-01")
        r = self.api.get(f"/api/proveedores/compras/{c.id}/revisar/")
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data["mayoreo"], {"activo": True, "desde": 6})
        self.assertEqual([d["nombre"] for d in r.data["destinos"]],
                         ["Tienda Centro", "Tienda Norte", "Bodega central"])
        balaca, diadema, llavero = r.data["lineas"]
        self.assertEqual(balaca["estado"], "parecido")
        self.assertEqual(balaca["parecidos"][0]["id"], self.balaca.id)
        self.assertEqual(balaca["parecidos"][0]["existencias"], {str(self.centro.id): 12.0})
        self.assertEqual(diadema["categoria_sugerida"]["nombre"], "Accesorios cabello")
        self.assertIn("diadema", diadema["categoria_sugerida"]["razon"])
        self.assertEqual(llavero["estado"], "nuevo")
        self.assertIsNone(llavero["categoria_sugerida"])

        b, d, l = (x["detalle_id"] for x in r.data["lineas"])
        r = self.api.post(f"/api/proveedores/compras/{c.id}/recibir/", {"lineas": {
            str(b): {"unir_a": self.balaca.id, "precio_venta": 2500, "reparto": {str(self.centro.id): 4, "bodega": 6}},
            str(d): {"nombre": "DIADEMA PERLAS DOBLE", "categoria": self.cabello.id, "precio_venta": 3900,
                     "precio_mayoreo": 3300, "reparto": {str(self.norte.id): 24, "bodega": 24}},
            str(l): {"cantidad": 20, "faltante": "no_llega", "categoria_nombre": "Llaveros",
                     "precio_venta": 6900, "reparto": {"bodega": 20}},
        }}, format="json")
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data["estado"], "recibida")
        nuevos = [p for p in r.data["productos"] if p["es_nuevo"]]
        self.assertEqual(sorted(p["producto"] for p in nuevos), ["DIADEMA PERLAS DOBLE", "Llavero peluche osito"])

        # Unido: se sumó a la balaca que ya había, no se creó otra.
        self.assertEqual(Producto.objects.filter(nombre__icontains="balaca").count(), 1)
        self.assertEqual(Inventario.objects.get(producto=self.balaca, tienda=self.centro).stock_actual, 16)
        bodega = Tienda.objects.get(empresa=self.empresa, es_bodega=True)
        self.assertEqual(Inventario.objects.get(producto=self.balaca, tienda=bodega).stock_actual, 6)
        nueva = Producto.objects.get(nombre="DIADEMA PERLAS DOBLE")
        self.assertEqual((nueva.categoria, nueva.precio_mayoreo), (self.cabello, Decimal(3300)))
        self.assertEqual(Producto.objects.get(nombre="Llavero peluche osito").categoria.nombre, "Llaveros")
        # Faltaron 4 llaveros que ya no llegan: la deuda queda por lo recibido.
        c.refresh_from_db()
        self.assertEqual(c.total, 10 * 700 + 48 * 1500 + 20 * 3200)
        # En Cuentas por pagar: a dónde fue y cuándo se recibió.
        cp = self.api.get("/api/proveedores/cuentas-pagar/").data["compras"]
        self.assertEqual(len(cp), 1)
        self.assertEqual(cp[0]["va_para"], ["Tienda Centro", "Bodega central", "Tienda Norte"])
        self.assertIsNotNone(cp[0]["fecha_recepcion"])

        # La libreta: la próxima factura los reconoce sola.
        libreta = dict(CodigoProveedor.objects.values_list("codigo", "producto_id"))
        self.assertEqual(libreta["PRV-0102"], self.balaca.id)
        self.assertEqual(libreta["PRV-0117"], nueva.id)
        c2 = self.crear_orden([{"nombre_libre": "BALACA TERC. NEGRA", "codigo_proveedor": "PRV-0102",
                                "cantidad": 5, "precio_unitario": 750}])
        linea = self.api.get(f"/api/proveedores/compras/{c2.id}/revisar/").data["lineas"][0]
        self.assertEqual((linea["estado"], linea["por"], linea["producto"]["id"]),
                         ("tienes", "libreta", self.balaca.id))

    def test_de_contado_registra_el_pago(self):
        c = self.crear_orden([{"producto": self.balaca.id, "cantidad": 10, "precio_unitario": 700}])
        d = c.detalles.get()
        r = self.api.post(f"/api/proveedores/compras/{c.id}/recibir/", {
            "metodo_pago": "transferencia",
            "lineas": {str(d.id): {"reparto": {str(self.centro.id): 10}}}}, format="json")
        self.assertEqual(r.status_code, 200, r.data)
        g = Gasto.objects.get()
        self.assertEqual((g.monto, g.metodo_pago, g.tienda), (Decimal(7000), "transferencia", self.centro))

    def test_errores_claros(self):
        c = self.crear_orden([{"producto": self.balaca.id, "cantidad": 10, "precio_unitario": 700}])
        d = c.detalles.get()
        url = f"/api/proveedores/compras/{c.id}/recibir/"
        r = self.api.post(url, {"lineas": {str(d.id): {
            "precio_venta": 2500, "precio_mayoreo": 2600, "reparto": {"bodega": 10}}}}, format="json")
        self.assertEqual(r.status_code, 400)
        self.assertIn("por mayor", str(r.data))
        r = self.api.post(url, {"lineas": {str(d.id): {"reparto": {"bodega": 8}}}}, format="json")
        self.assertIn("repartiste 8", str(r.data))
        r = self.api.post(url, {"lineas": {str(d.id): {"unir_a": 999999, "reparto": {"bodega": 10}}}}, format="json")
        self.assertIn("ya no existe", str(r.data))
        self.assertEqual(Inventario.objects.get(producto=self.balaca, tienda=self.centro).stock_actual, 12)
