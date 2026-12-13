from datetime import date, timedelta

from django.test import TestCase
from rest_framework.test import APIClient

from clientes.models import Cliente, Separado
from empresas.models import Empresa
from tiendas.models import Tienda
from usuarios.models import Empleado


class ClientesSimplePosTests(TestCase):
    """Lista rápida de clientes del POS: busca por celular, muestra los
    últimos atendidos sin escribir y trae separados abiertos y deuda."""

    def setUp(self):
        self.empresa = Empresa.objects.create(nombre="Empresa Uno", nit="900")
        self.tienda = Tienda.objects.create(empresa=self.empresa, nombre="Tienda Centro")
        self.cajero = Empleado.objects.create_user(
            email="caja@prueba.co", password="x", nombre="Caja", apellido="Prueba",
            cedula="1", rol="cajero", empresa=self.empresa, tienda=self.tienda)
        self.api = APIClient()
        self.api.force_authenticate(self.cajero)
        self.maria = Cliente.objects.create(empresa=self.empresa, nombre="María", apellido="López",
                                            telefono="573000000001", cedula_nit="1085")
        self.marco = Cliente.objects.create(empresa=self.empresa, nombre="Marco", apellido="Ruiz",
                                            telefono="573100000002")
        otra = Empresa.objects.create(nombre="Otra", nit="901")
        Cliente.objects.create(empresa=otra, nombre="Marta", telefono="573100000002")

    def lista(self, q=None):
        r = self.api.get("/api/clientes/simple/", {"q": q} if q is not None else {})
        self.assertEqual(r.status_code, 200)
        return r.json()

    def test_busca_por_celular_y_apellido(self):
        self.assertEqual([c["id"] for c in self.lista("310 000 0002")], [self.marco.id])
        self.assertEqual([c["id"] for c in self.lista("maria lopez")], [self.maria.id])
        self.assertEqual([c["id"] for c in self.lista("LÓPEZ")], [self.maria.id])
        self.assertEqual([c["id"] for c in self.lista("mar")], [self.marco.id, self.maria.id])
        self.assertEqual([c["id"] for c in self.lista("1085")], [self.maria.id])

    def test_sin_busqueda_trae_recientes_con_saldos(self):
        Separado.objects.create(tienda=self.tienda, cliente=self.marco, empleado=self.cajero,
                                total=82000, abono_acumulado=20000, saldo_pendiente=62000,
                                fecha_limite=date.today() + timedelta(days=30))
        datos = self.lista()
        self.assertEqual(datos[0]["id"], self.marco.id)
        self.assertEqual(len(datos), 2)
        s = datos[0]["saldos"]
        self.assertEqual(s["separados_activos"], 1)
        self.assertEqual(s["separados"], 62000.0)
        self.assertEqual(s["credito"], 0.0)


class CrearClienteSinCedulaTests(TestCase):
    """La cédula es opcional al crear cliente (DRF la volvía obligatoria)."""

    def setUp(self):
        self.empresa = Empresa.objects.create(nombre="Empresa Uno", nit="900")
        self.tienda = Tienda.objects.create(empresa=self.empresa, nombre="Tienda Centro")
        cajero = Empleado.objects.create_user(
            email="caja@prueba.co", password="x", nombre="Caja", apellido="Prueba",
            cedula="1", rol="cajero", empresa=self.empresa, tienda=self.tienda)
        self.api = APIClient()
        self.api.force_authenticate(cajero)

    def crear(self, **extra):
        datos = {"nombre": "Ana", "apellido": "", "telefono": "3000000001",
                 "email": "", "direccion": "", "activo": True, "tienda": self.tienda.id}
        datos.update(extra)
        return self.api.post("/api/clientes/", datos, format="json")

    def test_sin_cedula_vacia_o_nula_se_crea_varias_veces(self):
        for i, extra in enumerate([{}, {"cedula_nit": ""}, {"cedula_nit": None}, {"cedula_nit": "  "}]):
            r = self.crear(telefono=f"300000000{i}", **extra)
            self.assertEqual(r.status_code, 201, r.content)
            self.assertIsNone(r.json()["cedula_nit"])
        self.assertEqual(Cliente.objects.filter(cedula_nit__isnull=True).count(), 4)

    def test_cedula_repetida_sigue_avisando(self):
        self.assertEqual(self.crear(cedula_nit="1085").status_code, 201)
        r = self.crear(cedula_nit="1085", telefono="3000000009")
        self.assertEqual(r.status_code, 400)
        self.assertIn("cédula", r.json()["cedula_nit"][0])

    def test_editar_sin_tocar_la_cedula(self):
        c = Cliente.objects.create(empresa=self.empresa, nombre="Luz", cedula_nit="77")
        admin = Empleado.objects.create_user(
            email="admin@prueba.co", password="x", nombre="Ad", apellido="Min",
            cedula="2", rol="admin", empresa=self.empresa, tienda=self.tienda)
        self.api.force_authenticate(admin)
        r = self.api.patch(f"/api/clientes/{c.id}/", {"telefono": "3001112233"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        c.refresh_from_db()
        self.assertEqual(c.cedula_nit, "77")

