from django.db import models


class Proveedor(models.Model):
    empresa   = models.ForeignKey(                      # ✅ nuevo
        "empresas.Empresa", on_delete=models.CASCADE,
        null=True, blank=True, related_name="proveedores"
    )
    nombre    = models.CharField(max_length=150)
    nit       = models.CharField(max_length=30, blank=True, null=True)
    telefono  = models.CharField(max_length=20, blank=True)
    email     = models.EmailField(blank=True)
    direccion = models.CharField(max_length=200, blank=True)
    ciudad    = models.CharField(max_length=100, blank=True)
    activo    = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.nombre

    class Meta:
        db_table = "proveedores"
        unique_together = [("empresa", "nit")]


class Compra(models.Model):
    ESTADO_CHOICES = [
        ("pendiente", "Pendiente"),
        # Llegó una parte y el resto llega después.
        ("parcial",   "Recibida en parte"),
        ("recibida",  "Recibida"),
        ("cancelada", "Cancelada"),
    ]
    tienda          = models.ForeignKey("tiendas.Tienda", on_delete=models.CASCADE,
                                       null=True, blank=True)
    proveedor       = models.ForeignKey(Proveedor, on_delete=models.CASCADE)
    empleado        = models.ForeignKey("usuarios.Empleado", on_delete=models.SET_NULL, null=True)
    numero_orden    = models.CharField(max_length=30, unique=True)
    total           = models.DecimalField(max_digits=12, decimal_places=2)
    estado          = models.CharField(max_length=20, choices=ESTADO_CHOICES, default="pendiente")
    fecha_orden       = models.DateTimeField(auto_now_add=True)
    fecha_recepcion   = models.DateTimeField(null=True, blank=True)
    observaciones     = models.TextField(blank=True)
    # Crédito con proveedor
    a_credito         = models.BooleanField(default=False)
    fecha_vencimiento = models.DateField(null=True, blank=True)
    pagado            = models.BooleanField(default=False)

    def __str__(self):
        return f"Orden {self.numero_orden} - {self.proveedor}"

    class Meta:
        db_table = "compras"


class DetalleCompra(models.Model):
    compra          = models.ForeignKey(Compra, on_delete=models.CASCADE, related_name="detalles")
    producto        = models.ForeignKey(
        "productos.Producto", on_delete=models.CASCADE,
        null=True, blank=True,
    )
    nombre_libre    = models.CharField(max_length=200, blank=True, default="")
    categoria       = models.ForeignKey(
        "productos.Categoria", on_delete=models.SET_NULL,
        null=True, blank=True, related_name="detalles_compra"
    )
    cantidad              = models.DecimalField(max_digits=12, decimal_places=2)
    precio_unitario       = models.DecimalField(max_digits=12, decimal_places=2)
    precio_venta          = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    codigo_barras_input   = models.CharField(max_length=100, blank=True, default='')
    # El código con el que el proveedor llama a este producto en su factura
    # (no es nuestro código de barras): va a la libreta al recibir.
    codigo_proveedor      = models.CharField(max_length=60, blank=True, default='')
    subtotal             = models.DecimalField(max_digits=12, decimal_places=2)
    # Lo que ya llegó (puede llegar en varias veces).
    cantidad_recibida     = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    # Lo que decía la orden antes de corregir al recibir: si el proveedor
    # cobró otro costo, o si lo que faltaba ya no va a llegar.
    precio_orden          = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    cantidad_pedida       = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)

    @property
    def pendiente(self):
        return max(self.cantidad - self.cantidad_recibida, 0)

    class Meta:
        db_table = "detalle_compras"


class DistribucionDetalle(models.Model):
    """Distribución de un detalle de compra entre varias tiendas."""
    detalle           = models.ForeignKey(
        DetalleCompra, on_delete=models.CASCADE, related_name="distribuciones")
    tienda            = models.ForeignKey("tiendas.Tienda", on_delete=models.CASCADE)
    cantidad          = models.DecimalField(max_digits=12, decimal_places=2)
    cantidad_recibida = models.DecimalField(max_digits=12, decimal_places=2, default=0)

    class Meta:
        db_table      = "distribuciones_detalle"
        unique_together = [("detalle", "tienda")]


class CodigoProveedor(models.Model):
    """La libreta: con qué código llama cada proveedor a cada producto nuestro.
    Se llena al recibir; en la siguiente factura el producto se reconoce solo."""
    proveedor  = models.ForeignKey(Proveedor, on_delete=models.CASCADE, related_name="codigos")
    codigo     = models.CharField(max_length=60)
    producto   = models.ForeignKey("productos.Producto", on_delete=models.CASCADE,
                                   related_name="codigos_proveedor")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table        = "codigos_proveedor"
        unique_together = [("proveedor", "codigo")]

    def __str__(self):
        return f"{self.proveedor} {self.codigo} → {self.producto_id}"


def normalizar_codigo(codigo):
    """«prv-0117 » → «PRV-0117»: así se guarda y se busca en la libreta."""
    return " ".join(str(codigo or "").split()).upper()[:60]


class FacturaCompra(models.Model):
    """El PDF de la factura del proveedor, guardado con la orden."""
    compra     = models.OneToOneField(Compra, on_delete=models.CASCADE, related_name="factura")
    nombre     = models.CharField(max_length=255)
    contenido  = models.BinaryField()
    size_kb    = models.IntegerField(default=0)
    total      = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    empleado   = models.ForeignKey("usuarios.Empleado", on_delete=models.SET_NULL,
                                   null=True, blank=True)
    fecha      = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "facturas_compra"
