import io
import json

from django.test import TestCase
from openpyxl import load_workbook
from rest_framework.test import APIClient

from empresas.models import Empresa
from productos.models import Categoria, Inventario, Producto
from tiendas.models import Tienda
from usuarios.models import Empleado


class PlantillaNuevosParecidosTests(TestCase):
    """Hoja «Productos nuevos» de la plantilla de inventario: avisa los que se
    parecen a uno que ya existe y deja unirlos en vez de crear otro."""

    def setUp(self):
        self.empresa = Empresa.objects.create(nombre="Empresa Uno", nit="900")
        self.centro = Tienda.objects.create(empresa=self.empresa, nombre="Tienda Centro")
        self.norte = Tienda.objects.create(empresa=self.empresa, nombre="Tienda Norte")
        self.admin = Empleado.objects.create_user(
            email="admin@prueba.co", password="x", nombre="Admin", apellido="Prueba",
            cedula="1", rol="admin", empresa=self.empresa, tienda=self.centro)
        self.api = APIClient()
        self.api.force_authenticate(self.admin)
        cat = Categoria.objects.create(empresa=self.empresa, nombre="Fantasia")
        self.satin = Producto.objects.create(empresa=self.empresa, nombre="Bamba satín multicolor", categoria=cat,
                                             precio_compra=1500, precio_venta=4000, codigo_barras="2000000000017")
        self.pana = Producto.objects.create(empresa=self.empresa, nombre="Bambas pana multicolor", categoria=cat,
                                            precio_compra=1400, precio_venta=4000, codigo_barras="2000000000024")
        Inventario.objects.create(producto=self.satin, tienda=self.centro, stock_actual=12)
        Inventario.objects.create(producto=self.satin, tienda=self.norte, stock_actual=5)

    def plantilla(self, filas):
        r = self.api.get("/api/productos/plantilla-reorganizar/", {"tienda_id": self.centro.id})
        self.assertEqual(r.status_code, 200)
        wb = load_workbook(io.BytesIO(r.content))
        h = wb["Productos nuevos"]
        for i, fila in enumerate(filas):
            for j, v in enumerate(fila):
                h.cell(5 + i, 1 + j, v)
        out = io.BytesIO()
        wb.save(out)
        out.seek(0)
        out.name = "plantilla.xlsx"
        return out

    def subir(self, filas, aplicar=False, unir=None):
        datos = {"tienda_id": self.centro.id, "aplicar": "1" if aplicar else "0", "archivo": self.plantilla(filas)}
        if unir is not None:
            datos["unir"] = json.dumps(unir)
        return self.api.post("/api/productos/plantilla-reorganizar/", datos, format="multipart")

    FILAS = [
        ["BAMBAS", "SATIN", "MULTICOLOR", "FANTASIA", 1500, 5000, None, 36],
        ["DONA", "REDONDA", "NEGRO", "FANTASIA", 900, 2000, None, 36],
    ]

    def test_avisa_parecidos_sin_confundir_disenos(self):
        r = self.subir(self.FILAS)
        self.assertEqual(r.status_code, 200, r.data)
        satin, dona = r.data["nuevos"]
        self.assertEqual([p["id"] for p in satin["parecidos"]], [self.satin.id],
                         "satín sí; pana es otro diseño aunque el texto se parezca")
        self.assertEqual((satin["parecidos"][0]["en_tienda"], satin["parecidos"][0]["en_otras"]), (12.0, 5.0))
        self.assertEqual(dona["parecidos"], [])
        self.assertEqual(r.data["totales"]["codigos_nuevos"], 2)

    def test_unir_suma_al_que_ya_existe(self):
        fila = self.subir(self.FILAS).data["nuevos"][0]["fila"]
        r = self.subir(self.FILAS, unir={str(fila): self.satin.id})
        self.assertEqual(r.data["nuevos"][0]["unido_a"]["id"], self.satin.id)
        self.assertEqual(r.data["totales"]["codigos_nuevos"], 1)
        r = self.subir(self.FILAS, aplicar=True, unir={str(fila): self.satin.id})
        self.assertEqual(r.status_code, 200, r.data)
        self.assertFalse(Producto.objects.filter(nombre="BAMBAS SATIN MULTICOLOR").exists())
        self.assertEqual(Inventario.objects.get(producto=self.satin, tienda=self.centro).stock_actual, 48)
        self.satin.refresh_from_db()
        self.assertEqual(self.satin.precio_venta, 4000, "queda con su precio")
        self.assertTrue(Producto.objects.filter(nombre="DONA REDONDA NEGRO").exists())
        etiquetas = {e["nombre"]: e for e in r.data["etiquetas"]}
        self.assertEqual(etiquetas["Bamba satín multicolor"]["codigo"], "2000000000017")

    def test_unir_a_uno_que_no_existe(self):
        fila = self.subir(self.FILAS).data["nuevos"][0]["fila"]
        r = self.subir(self.FILAS, aplicar=True, unir={str(fila): 999999})
        self.assertEqual(r.status_code, 400)
        self.assertTrue(any("ya no existe" in e for e in r.data["errores"]))


class ExportarLlegadasTests(TestCase):
    """La hoja «Llegadas de mercancía» del Excel de inventario: productos
    nuevos, compras recibidas y entradas «Llegó mercancía»; no van en Ajustes."""

    def setUp(self):
        from productos.models import MovimientoInventario
        self.empresa = Empresa.objects.create(nombre="Empresa Uno", nit="900")
        self.centro = Tienda.objects.create(empresa=self.empresa, nombre="Tienda Centro")
        self.admin = Empleado.objects.create_user(
            email="admin@prueba.co", password="x", nombre="Admin", apellido="Prueba",
            cedula="1", rol="admin", empresa=self.empresa, tienda=self.centro)
        self.api = APIClient()
        self.api.force_authenticate(self.admin)
        r = self.api.post("/api/productos/", {"nombre": "Termo acero", "precio_compra": 21000, "precio_venta": 39900,
                                               "tienda_id": self.centro.id, "stock_actual": 6}, format="json")
        self.assertIn(r.status_code, (200, 201), r.data)
        self.termo = Producto.objects.get(nombre__iexact="Termo acero")
        MovimientoInventario.objects.create(producto=self.termo, tienda=self.centro, empleado=self.admin,
                                            tipo="entrada", cantidad=4, referencia_tipo="manual",
                                            observacion="Llegó mercancía")
        MovimientoInventario.objects.create(producto=self.termo, tienda=self.centro, empleado=self.admin,
                                            tipo="salida", cantidad=1, referencia_tipo="manual",
                                            observacion="Se dañó")

    def test_conteo_y_hojas(self):
        r = self.api.get("/api/productos/inventario/exportar/", {"conteo": "1", "tienda_id": self.centro.id})
        self.assertEqual(r.status_code, 200, r.data)
        self.assertEqual(r.data["hojas"]["llegadas"], 2)
        self.assertEqual(r.data["hojas"]["ajustes"], 1, "la salida sí es ajuste; «Llegó mercancía» no")
        r = self.api.get("/api/productos/inventario/exportar/", {"tienda_id": self.centro.id})
        self.assertEqual(r.status_code, 200)
        wb = load_workbook(io.BytesIO(r.content))
        h = wb["Llegadas de mercancía"]
        filas = [[h.cell(f, c).value for c in (3, 6, 8, 10)] for f in range(4, h.max_row + 1)]
        self.assertCountEqual(filas, [["Termo acero", "Entrada manual", 4, 84000],
                                      ["Termo acero", "Producto nuevo", 6, 126000]])
        aj = wb["Ajustes y Transferencias"]
        self.assertEqual([aj.cell(f, 8).value for f in range(4, aj.max_row + 1)], ["Se dañó"])
