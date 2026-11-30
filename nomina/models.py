from django.db import models
from django.utils import timezone


TIPOS = [("nomina", "Nómina"), ("temporal", "Temporal")]
CONTRATOS = [
    ("indefinido", "Término indefinido"),
    ("fijo", "Término fijo"),
    ("obra", "Obra o labor"),
    ("temporal", "Temporal por días"),
]


class ValoresNomina(models.Model):
    """Mínimo y auxilio de transporte de cada año (cambian cada enero)."""
    empresa = models.ForeignKey("empresas.Empresa", on_delete=models.CASCADE,
                                related_name="valores_nomina")
    anio = models.PositiveSmallIntegerField()
    salario_minimo = models.DecimalField(max_digits=12, decimal_places=2)
    auxilio_transporte = models.DecimalField(max_digits=12, decimal_places=2)
    arl_pct = models.DecimalField(max_digits=6, decimal_places=3, default=0.522)
    # Sin salud del empleador, ICBF ni SENA para quien gana menos de 10 mínimos.
    exonerado = models.BooleanField(default=True)
    redondear_mil = models.BooleanField(default=True)

    class Meta:
        db_table = "nomina_valores"
        unique_together = [("empresa", "anio")]


class Trabajador(models.Model):
    """Persona a la que se le paga (no es un usuario del sistema)."""
    empresa = models.ForeignKey("empresas.Empresa", on_delete=models.CASCADE,
                                related_name="trabajadores")
    tienda = models.ForeignKey("tiendas.Tienda", on_delete=models.PROTECT,
                               related_name="trabajadores")
    nombres = models.CharField(max_length=120)
    cedula = models.CharField(max_length=20, blank=True)
    cargo = models.CharField(max_length=80, blank=True)
    tipo = models.CharField(max_length=10, choices=TIPOS, default="nomina")
    tipo_contrato = models.CharField(max_length=12, choices=CONTRATOS, default="indefinido")
    fecha_ingreso = models.DateField(null=True, blank=True)
    fecha_fin_contrato = models.DateField(null=True, blank=True)
    valor_dia = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    gana_minimo = models.BooleanField(default=False)
    recibe_auxilio = models.BooleanField(default=True)
    cuenta_pago = models.CharField(max_length=80, blank=True,
                                   help_text="Cuenta del trabajador donde se le consigna.")
    # Para quien ya trabajaba antes de usar el sistema.
    vacaciones_tomadas = models.DecimalField(max_digits=6, decimal_places=2, default=0)
    prima_pagada_hasta = models.DateField(null=True, blank=True)
    activo = models.BooleanField(default=True)
    fecha_retiro = models.DateField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "nomina_trabajadores"
        ordering = ["nombres"]

    def __str__(self):
        return self.nombres


class Quincena(models.Model):
    empresa = models.ForeignKey("empresas.Empresa", on_delete=models.CASCADE,
                                related_name="quincenas")
    tienda = models.ForeignKey("tiendas.Tienda", on_delete=models.PROTECT,
                               related_name="quincenas")
    anio = models.PositiveSmallIntegerField()
    mes = models.PositiveSmallIntegerField()
    numero = models.PositiveSmallIntegerField()          # 1 o 2
    empleador = models.CharField(max_length=120, blank=True)
    # Valores del año con que se liquidó (no cambian si después se editan).
    salario_minimo = models.DecimalField(max_digits=12, decimal_places=2)
    auxilio_transporte = models.DecimalField(max_digits=12, decimal_places=2)
    creado_por = models.ForeignKey("usuarios.Empleado", on_delete=models.SET_NULL,
                                   null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "nomina_quincenas"
        unique_together = [("tienda", "anio", "mes", "numero")]


class LineaQuincena(models.Model):
    quincena = models.ForeignKey(Quincena, on_delete=models.CASCADE, related_name="lineas")
    trabajador = models.ForeignKey(Trabajador, on_delete=models.PROTECT, related_name="lineas")
    comprobante = models.PositiveIntegerField(default=0)
    tipo = models.CharField(max_length=10, choices=TIPOS)
    valor_dia = models.DecimalField(max_digits=12, decimal_places=2)
    gana_minimo = models.BooleanField(default=False)
    dias = models.DecimalField(max_digits=5, decimal_places=1)
    fechas = models.CharField(max_length=200, blank=True)
    sueldo = models.IntegerField(default=0)
    auxilio = models.IntegerField(default=0)
    salud = models.IntegerField(default=0)
    pension = models.IntegerField(default=0)
    danos = models.IntegerField(default=0)
    adelantos = models.IntegerField(default=0)
    neto = models.IntegerField(default=0)
    pagar = models.IntegerField(default=0)

    class Meta:
        db_table = "nomina_lineas"
        unique_together = [("quincena", "trabajador")]


class LiquidacionSalida(models.Model):
    trabajador = models.OneToOneField(Trabajador, on_delete=models.PROTECT,
                                      related_name="liquidacion")
    comprobante = models.PositiveIntegerField(default=0)
    empleador = models.CharField(max_length=120, blank=True)
    fecha_retiro = models.DateField()
    motivo = models.CharField(max_length=20)
    tipo_contrato = models.CharField(max_length=12)
    mensual = models.DecimalField(max_digits=12, decimal_places=2)
    dias_pendientes = models.DecimalField(max_digits=5, decimal_places=1, default=0)
    vacaciones_tomadas = models.DecimalField(max_digits=6, decimal_places=2, default=0)
    prima_desde = models.DateField()
    cesantias_desde = models.DateField()
    # Todo el cálculo (conceptos, días y valores) tal como se liquidó.
    detalle = models.JSONField(default=dict)
    neto = models.IntegerField(default=0)
    pagar = models.IntegerField(default=0)
    anexos = models.ManyToManyField("DocumentoTrabajador", blank=True, related_name="+")
    creado_por = models.ForeignKey("usuarios.Empleado", on_delete=models.SET_NULL,
                                   null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "nomina_liquidaciones"


class PagoNomina(models.Model):
    """Un pago (puede ser parcial) de una quincena o de una liquidación.
    Cada pago crea su gasto de Nómina."""
    linea = models.ForeignKey(LineaQuincena, on_delete=models.CASCADE,
                              null=True, blank=True, related_name="pagos")
    liquidacion = models.ForeignKey(LiquidacionSalida, on_delete=models.CASCADE,
                                    null=True, blank=True, related_name="pagos")
    fecha = models.DateField(default=timezone.localdate)
    metodo_pago = models.CharField(max_length=20, default="efectivo")
    cuenta_bancaria = models.ForeignKey("configuracion.CuentaBancaria",
                                        on_delete=models.SET_NULL, null=True, blank=True,
                                        related_name="+")
    valor = models.IntegerField()
    gasto = models.OneToOneField("contabilidad.Gasto", on_delete=models.SET_NULL,
                                 null=True, blank=True, related_name="pago_nomina")
    creado_por = models.ForeignKey("usuarios.Empleado", on_delete=models.SET_NULL,
                                   null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "nomina_pagos"
        ordering = ["fecha", "id"]


TIPOS_DOCUMENTO = [
    ("memorando", "Memorando"),
    ("descargos", "Descargos"),
    ("autorizacion", "Autorización de descuento"),
    ("contrato", "Contrato"),
    ("renuncia", "Renuncia"),
    ("incapacidad", "Incapacidad"),
    ("otro", "Otro"),
]
FIRMAS = [("firmado", "Firmado"), ("negado", "Se negó a firmar"),
          ("pendiente", "Falta firmar"), ("no_aplica", "No aplica")]


class DocumentoTrabajador(models.Model):
    trabajador = models.ForeignKey(Trabajador, on_delete=models.CASCADE,
                                   related_name="documentos")
    tipo = models.CharField(max_length=15, choices=TIPOS_DOCUMENTO)
    fecha = models.DateField(default=timezone.localdate)
    detalle = models.CharField(max_length=255, blank=True)
    firma = models.CharField(max_length=10, choices=FIRMAS, default="no_aplica")
    testigos = models.CharField(max_length=200, blank=True)
    # Memorandos hechos en el sistema: con esto se vuelve a sacar el PDF.
    motivo = models.CharField(max_length=80, blank=True)
    hechos = models.TextField(blank=True)           # lo propio del caso
    numero = models.PositiveIntegerField(default=0)
    # Memorando con el formato de la empresa. Si vienen vacíos (memorandos
    # viejos), la app arma el texto con el modelo del motivo.
    asunto = models.CharField(max_length=200, blank=True)
    lugar = models.CharField(max_length=150, blank=True)
    cuerpo = models.TextField(blank=True)           # párrafos, separados por línea en blanco
    solicitudes = models.TextField(blank=True)      # una por línea
    creado_por = models.ForeignKey("usuarios.Empleado", on_delete=models.SET_NULL,
                                   null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "nomina_documentos"
        ordering = ["-fecha", "-id"]


class ArchivoDocumento(models.Model):
    """Foto o PDF de un documento (en la base de datos, como los demás
    documentos del sistema: el disco del servidor no es permanente)."""
    documento = models.ForeignKey(DocumentoTrabajador, on_delete=models.CASCADE,
                                  related_name="archivos")
    nombre = models.CharField(max_length=150)
    content_type = models.CharField(max_length=60)
    contenido = models.BinaryField()
    size_kb = models.IntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "nomina_archivos"
        ordering = ["id"]
