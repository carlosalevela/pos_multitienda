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
