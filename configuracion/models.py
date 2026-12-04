from django.db import models


METODOS_PAGO_DEFAULT = ["efectivo", "tarjeta", "transferencia", "mixto"]


class ConfigTienda(models.Model):
    POLITICA_CHOICES = [
        ("retener",  "Retener abono"),
        ("devolver", "Devolver abono"),
    ]

    tienda = models.OneToOneField(
        "tiendas.Tienda", on_delete=models.CASCADE,
        related_name="config"
    )

    # ── Moneda ────────────────────────────────────────────────
    moneda_simbolo = models.CharField(max_length=5,  default="$")
    moneda_codigo  = models.CharField(max_length=5,  default="USD")

    # ── Impuestos ─────────────────────────────────────────────
    iva_pct = models.DecimalField(
        max_digits=5, decimal_places=2, default=0,
        help_text="Tasa de IVA en % (ej: 12.00). 0 = sin IVA."
    )

    # ── Métodos de pago habilitados ───────────────────────────
    metodos_pago = models.JSONField(
        default=list,
        help_text='Ej: ["efectivo","tarjeta","transferencia","mixto"]'
    )

    # ── Mayoreo ───────────────────────────────────────────────
    habilitar_mayoreo = models.BooleanField(
        default=False,
        help_text="Activa precios mayoreo en el POS de esta tienda."
    )
    umbral_mayoreo = models.PositiveIntegerField(
        null=True, blank=True,
        help_text="Unidades mínimas para precio mayoreo en esta tienda. "
                  "Si es null, usa el umbral global de la empresa."
    )

    # ── Separados ─────────────────────────────────────────────
    abono_minimo_pct     = models.DecimalField(
        max_digits=5, decimal_places=2, default=20,
        help_text="% mínimo del total que el cliente debe abonar al apartar."
    )
    dias_max_liquidar    = models.PositiveIntegerField(
        default=30,
        help_text="Días máximos para liquidar un separado antes de vencer."
    )
    politica_cancelacion = models.CharField(
        max_length=10, choices=POLITICA_CHOICES, default="retener",
        help_text="Qué hacer con el abono si el cliente cancela el separado."
    )
    dias_alerta_separados = models.PositiveIntegerField(
        default=3,
        help_text="Días de anticipación para alertar sobre separados próximos a vencer."
    )

    # ── Devoluciones y cambios ────────────────────────────────
    # Cada tienda decide. Por defecto todo permitido, como antes.
    POLITICA_PLATA_CHOICES = [
        ("si",           "Sí, la cajera puede"),
        ("autorizacion", "Solo con autorización"),
        ("no",           "No, solo cambios"),
    ]
    politica_plata = models.CharField(
        max_length=15, choices=POLITICA_PLATA_CHOICES, default="si",
        help_text="¿Se puede devolver plata al cliente?")
    favor_en_bono = models.BooleanField(
        default=True,
        help_text="Lo que se le debe al cliente puede quedar como saldo a favor en un bono.")
    favor_en_plata = models.BooleanField(
        default=True,
        help_text="En un cambio, la diferencia a favor del cliente se puede devolver en plata "
                  "(sigue la política de plata).")
    dias_saldo_favor = models.PositiveIntegerField(
        default=365, help_text="Días de vigencia del bono de saldo a favor.")

    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "config_tienda"

    def __str__(self):
        return f"Config — {self.tienda}"

    def save(self, *args, **kwargs):
        if not self.metodos_pago:
            self.metodos_pago = METODOS_PAGO_DEFAULT
        super().save(*args, **kwargs)


class WhatsAppConfig(models.Model):
    """Credenciales globales de la API de WhatsApp Business (Meta Cloud API)."""
    empresa = models.OneToOneField(
        "empresas.Empresa", on_delete=models.CASCADE,
        related_name="whatsapp_config",
    )
    token           = models.TextField(help_text="Bearer token de acceso (Meta Cloud API).")
    phone_number_id = models.CharField(max_length=50, help_text="Phone Number ID de Meta.")
    activo          = models.BooleanField(default=True)
    updated_at      = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "whatsapp_config"
        verbose_name = "Config WhatsApp"

    def __str__(self):
        return f"WhatsApp — {self.empresa}"


class WhatsAppDestinatario(models.Model):
    """Número que recibe el resumen de cierre de turno."""
    empresa = models.ForeignKey(
        "empresas.Empresa", on_delete=models.CASCADE,
        related_name="whatsapp_destinatarios",
    )
    tiendas = models.ManyToManyField(
        "tiendas.Tienda", blank=True,
        help_text="Tiendas cuyos cierres recibe este número. Vacío = todas.",
    )
    nombre  = models.CharField(max_length=100)
    numero  = models.CharField(
        max_length=20,
        help_text="Número con código de país, sin +. Ej: 573158618847",
    )
    activo  = models.BooleanField(default=True)

    class Meta:
        db_table = "whatsapp_destinatario"
        verbose_name = "Destinatario WhatsApp"

    def __str__(self):
        return f"{self.nombre} ({self.numero})"


class CuentaBancaria(models.Model):
    TIPO_CHOICES = [
        ("nequi",         "Nequi"),
        ("daviplata",     "DaviPlata"),
        ("tarjeta",       "Datáfono / Tarjeta"),
        ("transferencia", "Transferencia Bancaria"),
        ("otro",          "Otro"),
    ]

    empresa = models.ForeignKey(
        "empresas.Empresa", on_delete=models.CASCADE,
        related_name="cuentas_bancarias",
    )
    tienda = models.ForeignKey(
        "tiendas.Tienda", on_delete=models.CASCADE,
        related_name="cuentas_bancarias",
        null=True, blank=True,
        help_text="Null = disponible para todas las tiendas de la empresa.",
    )
    nombre  = models.CharField(max_length=100,
                               help_text='Ej: "Nequi Carlos 312-456-7890"')
    tipo    = models.CharField(max_length=20, choices=TIPO_CHOICES)
    numero  = models.CharField(max_length=50, blank=True,
                               help_text="Teléfono, últimos 4 dígitos, número de cuenta, etc.")
    activo  = models.BooleanField(default=True)
    orden   = models.PositiveSmallIntegerField(default=0)

    class Meta:
        db_table        = "cuenta_bancaria"
        ordering        = ["orden", "nombre"]
        verbose_name    = "Cuenta Bancaria"
        verbose_name_plural = "Cuentas Bancarias"

    def __str__(self):
        return f"{self.nombre} ({self.get_tipo_display()})"


class SaldoCuenta(models.Model):
    """Lo que tenía una cuenta al empezar un día, según el banco. Desde ahí
    se calcula cuánto debería haber. Se pueden poner varios (por ejemplo,
    uno cada mes con el extracto); vale el de fecha más reciente que no
    pase del día que se mira. Ninguno se borra."""
    cuenta     = models.ForeignKey(CuentaBancaria, on_delete=models.CASCADE,
                                   related_name="saldos")
    fecha      = models.DateField(help_text="El saldo es al empezar este día.")
    monto      = models.DecimalField(max_digits=14, decimal_places=2)
    nota       = models.CharField(max_length=200, blank=True)
    creado_por = models.ForeignKey("usuarios.Empleado", on_delete=models.SET_NULL,
                                   null=True, blank=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "cuenta_bancaria_saldo"
        ordering = ["-fecha", "-created_at"]

    def __str__(self):
        return f"{self.cuenta} · {self.fecha}: {self.monto}"


class ConfigImpresion(models.Model):
    PAPEL_CHOICES = [
        ("80mm", "Térmica 80mm"),
        ("58mm", "Térmica 58mm"),
        ("pdf",  "PDF / A4"),
    ]

    tienda = models.OneToOneField(
        "tiendas.Tienda", on_delete=models.CASCADE,
        related_name="config_impresion"
    )

    tipo_papel         = models.CharField(
        max_length=5, choices=PAPEL_CHOICES, default="80mm"
    )
    copias             = models.PositiveIntegerField(default=1)
    mostrar_logo       = models.BooleanField(default=True)
    mostrar_nit        = models.BooleanField(default=True)
    mensaje_pie        = models.CharField(
        max_length=200, blank=True,
        help_text='Ej: "¡Gracias por su compra! Vuelva pronto."'
    )
    nombre_dispositivo = models.CharField(
        max_length=150, blank=True,
        help_text="Nombre exacto de la impresora en el sistema operativo."
    )

    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "config_impresion"

    def __str__(self):
        return f"Impresión {self.tipo_papel} — {self.tienda}"
