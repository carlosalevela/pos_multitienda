import logging
import threading

import requests

logger = logging.getLogger(__name__)

_API_URL        = "https://graph.facebook.com/v25.0/{phone_number_id}/messages"
_MEDIA_URL      = "https://graph.facebook.com/v25.0/{phone_number_id}/media"
_TEMPLATE_NAME  = "cierre_turno_v2"
_TEMPLATE_V3    = "cierre_turno_v3"
_TEMPLATE_V4    = "cierre_turno_v4"
_TEMPLATE_V5    = "cierre_turno_v5"
_TEMPLATE_LANG  = "es_CO"


def _fmt(v):
    return f"${int(v):,}".replace(",", ".")


def _seg(label: str, valor: float) -> str:
    """Segmento inline sin espacios extra: 'Label: $valor'"""
    return f"{label} {_fmt(valor)}"


def _construir_parametros(datos: dict) -> tuple[list[str], list[str]]:
    """
    Plantilla cierre_turno_v2:
      Header → texto fijo "CIERRE DE TURNO" (sin variables)
      Body   → {{1}} tienda | {{2}} cajero | {{3}} fecha
               {{4}} ventas del turno | {{5}} abonos y gastos | {{6}} cuadre
    """
    v        = datos["ventas"]
    gastos   = datos.get("total_gastos", 0)
    esperado = datos["monto_esperado"]
    contado  = datos.get("monto_contado", 0)
    dif      = datos["diferencia"]
    sep      = datos.get("abonos_separados", {})
    dev      = datos.get("devoluciones_neto_ef", 0)
    ini      = datos.get("monto_inicial", 0)
    cred     = datos.get("credito_efectivo", 0)
    canc     = datos.get("cancelaciones_efectivo", 0)
    ing_m    = datos.get("ingresos_manual", 0)

    # ── {{4}} Ventas del turno ──
    ef_ventas = v.get("efectivo", 0)
    partes_v = []
    if ef_ventas:
        partes_v.append(f"Efectivo {_fmt(ef_ventas)}")
    if v.get("tarjeta", 0):
        partes_v.append(f"Tarjeta {_fmt(v['tarjeta'])}")
    if v.get("transferencia", 0):
        partes_v.append(f"Transfer {_fmt(v['transferencia'])}")
    if v.get("mixto", 0):
        partes_v.append(f"Mixto {_fmt(v['mixto'])}")
    partes_v.append(f"TOTAL {_fmt(v['total'])} ({v['num_transacciones']} ventas)")
    ventas_str = " | ".join(partes_v)

    # ── {{5}} Abonos y gastos ──
    sep_total = sep.get("total", 0)
    sep_cant  = sep.get("cantidad", 0)
    partes_ag = []
    if sep_total:
        partes_ag.append(f"Abonos {_fmt(sep_total)} ({sep_cant})")
    if cred:
        partes_ag.append(f"Credito {_fmt(cred)}")
    if canc:
        partes_ag.append(f"Cancelac {_fmt(canc)}")
    if ing_m:
        partes_ag.append(f"Ingresos {_fmt(ing_m)}")
    if dev:
        partes_ag.append(f"Devoluc {_fmt(dev)}")
    if gastos:
        partes_ag.append(f"Gastos {_fmt(gastos)}")
    abonos_gastos_str = " | ".join(partes_ag) if partes_ag else "Sin movimientos adicionales"

    # ── {{6}} Cuadre de efectivo ──
    if dif == 0:
        estado_dif = "CUADRE OK ✅"
    elif dif < 0:
        estado_dif = f"FALTANTE {_fmt(abs(dif))} ❌"
    else:
        estado_dif = f"SOBRANTE {_fmt(dif)} ⚠️"

    abonos_ef = sep.get("efectivo", 0)
    cuadre_partes = []
    if ini:
        cuadre_partes.append(f"Base {_fmt(ini)}")
    if ef_ventas:
        cuadre_partes.append(f"+Ventas {_fmt(ef_ventas)}")
    if abonos_ef:
        cuadre_partes.append(f"+Abonos {_fmt(abonos_ef)}")
    cuadre_partes.append(f"Esperado {_fmt(esperado)}")
    valor_entregar = esperado - ini
    cuadre_partes.append(f"ENTREGAR 💵 {_fmt(valor_entregar)}")
    if contado:
        cuadre_partes.append(f"Contado {_fmt(contado)}")
    cuadre_partes.append(estado_dif)
    cuadre = " | ".join(cuadre_partes)

    header_params = []   # header es texto fijo, sin variables
    body_params   = [
        datos["tienda_nombre"],                                                # {{1}}
        datos.get("colaborador_nombre") or datos.get("empleado_nombre", "—"), # {{2}}
        datos["fecha_cierre"],                                                 # {{3}}
        ventas_str,                                                            # {{4}}
        abonos_gastos_str,                                                     # {{5}}
        cuadre,                                                                # {{6}}
    ]
    return header_params, body_params


def _construir_parametros_v3(datos: dict) -> list[str]:
    """
    Plantilla cierre_turno_v3 (12 params):
      {{1}} Tienda  {{2}} Cajero  {{3}} Fecha
      {{4}} Efectivo ventas  {{5}} Tarjeta  {{6}} Transferencia
      {{7}} Abonos y separados  {{8}} Gastos
      {{9}} Bonos  {{10}} Efectivo en caja
      {{11}} Diferencia  {{12}} Total a entregar
    """
    v        = datos.get("ventas", {})
    ini      = datos.get("monto_inicial", 0)
    sep      = datos.get("abonos_separados", {})
    gastos   = datos.get("total_gastos", 0)
    bonos    = datos.get("bonos", {})
    contado  = datos.get("monto_contado", 0)
    esperado = datos.get("monto_esperado", 0)
    dif      = datos.get("diferencia", 0)

    # {{7}} Abonos y separados
    sep_total = sep.get("total", 0)
    sep_cant  = sep.get("cantidad", 0)
    if sep_total:
        abonos_str = f"{_fmt(sep_total)} ({sep_cant} pago{'s' if sep_cant != 1 else ''})"
    else:
        abonos_str = "Sin abonos"

    # {{8}} Gastos
    gastos_str = _fmt(gastos) if gastos else "$0"

    # {{9}} Bonos
    bono_redim  = bonos.get("redimidos", 0)
    bono_compra = bonos.get("compra", 0)
    if bono_redim or bono_compra:
        bonos_parts = []
        if bono_redim:
            bonos_parts.append(f"Redimidos {_fmt(bono_redim)}")
        if bono_compra:
            bonos_parts.append(f"Compra {_fmt(bono_compra)}")
        bono_dif = bono_compra - bono_redim
        if bono_dif != 0:
            bonos_parts.append(f"Dif {_fmt(abs(bono_dif))}")
        bonos_str = " | ".join(bonos_parts)
    else:
        bonos_str = "Sin bonos"

    # {{11}} Diferencia
    if dif == 0:
        dif_str = "CUADRE OK ✅"
    elif dif < 0:
        dif_str = f"FALTANTE {_fmt(abs(dif))} ❌"
    else:
        dif_str = f"SOBRANTE {_fmt(dif)} ⚠️"

    # {{12}} Total a entregar (lo que el cajero entrega sin contar la base)
    entregar = max(esperado - ini, 0)

    return [
        datos.get("tienda_nombre", "—"),           # {{1}}
        datos.get("colaborador_nombre") or datos.get("empleado_nombre", "—"),  # {{2}}
        datos.get("fecha_cierre", "—"),             # {{3}}
        _fmt(v.get("efectivo", 0)),                 # {{4}}
        _fmt(v.get("tarjeta", 0)),                  # {{5}}
        _fmt(v.get("transferencia", 0)),            # {{6}}
        abonos_str,                                 # {{7}}
        gastos_str,                                 # {{8}}
        bonos_str,                                  # {{9}}
        _fmt(contado),                              # {{10}}
        dif_str,                                    # {{11}}
        _fmt(entregar),                             # {{12}}
    ]


# ── Cierre de turno v4 ────────────────────────────────────

_MESES = ["", "Ene", "Feb", "Mar", "Abr", "May", "Jun", "Jul", "Ago", "Sep", "Oct", "Nov", "Dic"]
_CORTO = {"efectivo": "Ef", "tarjeta": "Tarj", "transferencia": "Transf"}
_SOLO = {"efectivo": "en efectivo", "tarjeta": "con tarjeta", "transferencia": "por transferencia"}


def _por_metodo(d: dict) -> str:
    """'$180.000 (Ef $120.000 · Transf $60.000)', o '$45.000 en efectivo' si
    fue con un solo método."""
    usados = [(m, d.get(m) or 0) for m in ("efectivo", "tarjeta", "transferencia") if d.get(m)]
    otros = d.get("otros") or 0
    total = sum(v for _, v in usados) + otros
    if not total:
        return "$0"
    if len(usados) == 1 and not otros:
        return f"{_fmt(total)} {_SOLO[usados[0][0]]}"
    detalle = [f"{_CORTO[m]} {_fmt(v)}" for m, v in usados]
    if otros:
        detalle.append(f"otros {_fmt(otros)}")
    return f"{_fmt(total)} ({' · '.join(detalle)})"


def construir_parametros_v4(d: dict) -> list[str]:
    """
    Plantilla cierre_turno_v4 (20 params), desde caja.desglose_turno:
      {{1}} tienda  {{2}} fecha
      {{3}} total ventas  {{4}} efectivo  {{5}} tarjeta  {{6}} transferencia
      {{7}} bonos  {{8}} a crédito
      {{9}} ingreso de separados  {{10}} abonos a separados  {{11}} abonos a créditos
      {{12}} gastos  {{13}} devoluciones
      {{14}} base  {{15}} entró ef  {{16}} salió ef  {{17}} debía haber
      {{18}} contado  {{19}} resultado  {{20}} efectivo a entregar
    """
    v, c = d["ventas"], d["cuadre"]
    f = d["fecha"]
    fecha = f"{f.day} {_MESES[f.month]} {f.year}, {f.hour:02d}:{f.minute:02d}"
    n = v["cantidad"]
    ventas = f"{_fmt(v['total'])} ({n} venta{'s' if n != 1 else ''})"

    devs = d["devoluciones"]
    neto_dev = sum(devs.get(m) or 0 for m in ("efectivo", "tarjeta", "transferencia"))
    if neto_dev < 0:
        dev_txt = f"cambios cobrados {_fmt(-neto_dev)}"
    elif neto_dev == 0:
        dev_txt = "$0" if not devs.get("cantidad") else "$0 (cambios exactos)"
    else:
        dev_txt = _por_metodo({m: max(devs.get(m) or 0, 0) for m in ("efectivo", "tarjeta", "transferencia")})

    dif = c["diferencia"]
    if dif == 0:
        resultado = "✅ CUADRE OK"
    elif dif < 0:
        resultado = f"❌ FALTANTE {_fmt(-dif)}"
    else:
        resultado = f"⚠️ SOBRANTE {_fmt(dif)}"

    return [
        d["tienda"] or "—",                      # {{1}}
        fecha,                                    # {{2}}
        ventas,                                   # {{3}}
        _fmt(v["efectivo"]),                      # {{4}}
        _fmt(v["tarjeta"]),                       # {{5}}
        _fmt(v["transferencia"]),                 # {{6}}
        _fmt(v["bono"]),                          # {{7}}
        _fmt(v["credito"]),                       # {{8}}
        _por_metodo(d["ingresos_separados"]),     # {{9}}
        _por_metodo(d["abonos_separados"]),       # {{10}}
        _por_metodo(d["abonos_credito"]),         # {{11}}
        _por_metodo(d["gastos"]),                 # {{12}}
        dev_txt,                                  # {{13}}
        _fmt(c["base"]),                          # {{14}}
        _fmt(c["entro"]),                         # {{15}}
        _fmt(c["salio"]),                         # {{16}}
        _fmt(c["debia"]),                         # {{17}}
        _fmt(c["contado"]),                       # {{18}}
        resultado,                                # {{19}}
        _fmt(c["entregar"]),                      # {{20}}
    ]


def construir_parametros_v5(d: dict) -> list[str]:
    """
    Plantilla cierre_turno_v5 (19 params). Sin crédito (no se fía) ni
    devoluciones (no se devuelve plata); sí lo que el cliente pagó de más en
    un cambio, y la venta de bonos aparte de las ventas de productos. Si algún
    día hay una venta a crédito o se devuelve plata, se anota en el total o
    en los gastos para que nada quede por fuera:
      {{1}} tienda  {{2}} fecha
      {{3}} ventas de productos  {{4}} efectivo  {{5}} tarjeta  {{6}} transferencia
      {{7}} pagado con bonos
      {{8}} ingreso de separados  {{9}} abonos a separados  {{10}} venta de bonos
      {{11}} cobrado en cambios
      {{12}} gastos
      {{13}} base  {{14}} entró ef  {{15}} salió ef  {{16}} debía haber
      {{17}} contado  {{18}} resultado  {{19}} efectivo a entregar
    """
    l = construir_parametros_v4(d)
    v = d["ventas"]
    n = v["cantidad"]
    ventas = l[2]
    if v["credito"]:
        ventas = f"{_fmt(v['total'])} ({n} venta{'s' if n != 1 else ''}, {_fmt(v['credito'])} a crédito)"

    gastos = _por_metodo(d["gastos"])
    devuelto = sum((d.get("plata_devuelta") or {}).values())
    if devuelto:
        gastos = f"{gastos} · devoluciones {_fmt(devuelto)}"

    return [
        l[0], l[1], ventas, l[3], l[4], l[5], l[6],     # tienda, fecha, ventas, ef, tarj, transf, bonos
        _por_metodo(d["ingresos_separados"]),            # {{8}}
        _por_metodo(d["abonos_separados"]),              # {{9}}
        _por_metodo(d.get("bonos_vendidos") or {}),      # {{10}}
        _por_metodo(d.get("cambios_cobrados") or {}),    # {{11}}
        gastos,                                          # {{12}}
        *l[13:],                                         # base … efectivo a entregar
    ]


def construir_parametros_v4_19(d: dict) -> list[str]:
    """
    La v4 que se mandó a Meta primero (19 params): igual a la de 20 pero con
    ingreso y abonos de separados juntos en "Abonos a separados".
    """
    juntos = {m: (d["ingresos_separados"].get(m) or 0) + (d["abonos_separados"].get(m) or 0)
              for m in ("efectivo", "tarjeta", "transferencia")}
    l = construir_parametros_v4(d)
    return l[:8] + [_por_metodo(juntos)] + l[10:]


def construir_parametros_v4_corta(d: dict) -> list[str]:
    """
    Versión corta de cierre_turno_v4 (14 params), por si Meta no acepta la de 20:
      {{1}} tienda · fecha  {{2}} total ventas
      {{3}} efectivo  {{4}} tarjeta  {{5}} transferencia  {{6}} bonos y a crédito
      {{7}} ingreso de separados  {{8}} abonos a separados  {{9}} abonos a créditos
      {{10}} gastos  {{11}} devoluciones
      {{12}} cuenta del efectivo  {{13}} contado y resultado  {{14}} efectivo a entregar
    """
    l = construir_parametros_v4(d)
    (tienda, fecha, ventas, ef, tar, tra, bono, cred, ing_sep, ab_sep, ab_cre, gastos, devs,
     base, entro, salio, debia, contado, resultado, entregar) = l
    return [
        f"{tienda} · {fecha}",
        ventas, ef, tar, tra,
        f"Bonos {bono} · Crédito {cred}",
        ing_sep, ab_sep, ab_cre, gastos, devs,
        f"Base {base} + entró {entro} − salió {salio} = {debia}",
        f"{contado} · {resultado}",
        entregar,
    ]


# Meta: 132001 = la plantilla no existe (aún sin aprobar); 132000 = no coincide
# el número de variables (se aprobó la versión corta). Con 132000 se prueba la
# de 13; si la v4 no está, se manda la v3 para que el jefe no se quede sin aviso.
_NO_EXISTE = 132001
_OTRO_NUMERO = 132000
_CODIGOS_SIN_PLANTILLA = {_OTRO_NUMERO, _NO_EXISTE}


def _post_template(token, phone_number_id, numero, body_params, template_name):
    """Envía y devuelve (ok, codigo_error)."""
    url = _API_URL.format(phone_number_id=phone_number_id)
    payload = {
        "messaging_product": "whatsapp",
        "to": numero,
        "type": "template",
        "template": {
            "name": template_name,
            "language": {"code": _TEMPLATE_LANG},
            "components": [{"type": "body",
                            "parameters": [{"type": "text", "text": p} for p in body_params]}],
        },
    }
    try:
        r = requests.post(url, json=payload, timeout=10,
                          headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
        logger.warning("WA [%s] -> %s: %s %s", template_name, numero, r.status_code, r.text[:200])
        if r.ok:
            return True, None
        try:
            codigo = r.json().get("error", {}).get("code")
        except ValueError:
            codigo = None
        return False, codigo
    except Exception as exc:
        logger.error("Error enviando WhatsApp a %s: %s", numero, exc)
        return False, None


def enviar_cierre_turno_v4(empresa_id: int, tienda_id: int, desglose: dict, datos_v3: dict):
    """
    Envía el cierre con la plantilla cierre_turno_v4. Si Meta todavía no la
    tiene aprobada, manda la v3 con [datos_v3]. En un hilo para no demorar.
    """
    from .models import WhatsAppConfig, WhatsAppDestinatario

    try:
        cfg = WhatsAppConfig.objects.get(empresa_id=empresa_id, activo=True)
    except WhatsAppConfig.DoesNotExist:
        logger.warning("WA: no hay WhatsAppConfig para empresa_id=%s", empresa_id)
        return

    destinatarios = [
        d for d in WhatsAppDestinatario.objects.filter(empresa_id=empresa_id, activo=True)
        if not d.tiendas.exists() or d.tiendas.filter(id=tienda_id).exists()
    ]
    if not destinatarios:
        logger.warning("WA v4: sin destinatarios para tienda_id=%s", tienda_id)
        return

    params_v3 = _construir_parametros_v3(datos_v3)

    def _enviar_todos():
        # Se prueba cada versión de la v4 hasta que Meta acepte una; la que
        # funcionó con el primero se usa para los demás.
        opciones = [
            (construir_parametros_v5(desglose), _TEMPLATE_V5),      # sin crédito
            (construir_parametros_v4_19(desglose), _TEMPLATE_V4),   # la v4 enviada a Meta
            (construir_parametros_v4(desglose), _TEMPLATE_V4),      # v4 con ingreso de separados
            (construir_parametros_v4_corta(desglose), _TEMPLATE_V4),
            (params_v3, _TEMPLATE_V3),
        ]
        for d in destinatarios:
            i = 0
            while i < len(opciones):
                params, plantilla = opciones[i]
                ok, codigo = _post_template(cfg.token, cfg.phone_number_id, d.numero, params, plantilla)
                if ok or codigo not in _CODIGOS_SIN_PLANTILLA or plantilla == _TEMPLATE_V3:
                    opciones = opciones[i:]
                    break
                if codigo == _NO_EXISTE:
                    # Esa plantilla no está aprobada: fuera todas sus versiones.
                    logger.warning("WA: %s no existe todavía; se prueba la siguiente", plantilla)
                    opciones = opciones[:i] + [o for o in opciones[i:] if o[1] != plantilla]
                else:
                    logger.warning("WA: %s con %d variables no coincide; se prueba otra", plantilla, len(params))
                    i += 1

    threading.Thread(target=_enviar_todos, daemon=False).start()


def enviar_cierre_turno_v3(empresa_id: int, tienda_id: int, datos: dict):
    """
    Envía el resumen de cierre usando la plantilla cierre_turno_v3 (12 params).
    Se ejecuta en un hilo para no bloquear la respuesta HTTP.
    """
    from .models import WhatsAppConfig, WhatsAppDestinatario

    try:
        cfg = WhatsAppConfig.objects.get(empresa_id=empresa_id, activo=True)
    except WhatsAppConfig.DoesNotExist:
        logger.warning("WA: no hay WhatsAppConfig para empresa_id=%s", empresa_id)
        return

    destinatarios = list(WhatsAppDestinatario.objects.filter(
        empresa_id=empresa_id, activo=True,
    ))
    destinatarios = [
        d for d in destinatarios
        if not d.tiendas.exists() or d.tiendas.filter(id=tienda_id).exists()
    ]
    if not destinatarios:
        logger.warning("WA v3: sin destinatarios para tienda_id=%s", tienda_id)
        return

    body_params = _construir_parametros_v3(datos)

    def _enviar_todos():
        logger.warning("WA v3: enviando a %d destinatarios params=%s", len(destinatarios), body_params)
        for d in destinatarios:
            _enviar_template(cfg.token, cfg.phone_number_id, d.numero,
                             [], body_params, template_name=_TEMPLATE_V3)

    threading.Thread(target=_enviar_todos, daemon=False).start()


def _enviar_template(token: str, phone_number_id: str, numero: str,
                     header_params: list[str], body_params: list[str],
                     template_name: str = _TEMPLATE_NAME):
    url = _API_URL.format(phone_number_id=phone_number_id)
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type":  "application/json",
    }
    components = []
    if header_params:
        components.append({
            "type": "header",
            "parameters": [{"type": "text", "text": p} for p in header_params],
        })
    components.append({
        "type": "body",
        "parameters": [{"type": "text", "text": p} for p in body_params],
    })
    payload = {
        "messaging_product": "whatsapp",
        "to":   numero,
        "type": "template",
        "template": {
            "name":       template_name,
            "language":   {"code": _TEMPLATE_LANG},
            "components": components,
        },
    }
    try:
        r = requests.post(url, json=payload, headers=headers, timeout=10)
        logger.warning("WA [%s] -> %s: %s %s", template_name, numero, r.status_code, r.text[:200])
        r.raise_for_status()
    except Exception as exc:
        logger.error("Error enviando WhatsApp a %s: %s", numero, exc)


def enviar_cierre_turno(empresa_id: int, tienda_id: int, datos: dict):
    """
    Envía el resumen de cierre de turno por WhatsApp usando la plantilla aprobada.
    Se ejecuta en un hilo para no bloquear la respuesta HTTP.
    """
    from .models import WhatsAppConfig, WhatsAppDestinatario

    try:
        cfg = WhatsAppConfig.objects.get(empresa_id=empresa_id, activo=True)
    except WhatsAppConfig.DoesNotExist:
        logger.warning("WA: no hay WhatsAppConfig para empresa_id=%s", empresa_id)
        return

    destinatarios = list(WhatsAppDestinatario.objects.filter(
        empresa_id=empresa_id, activo=True,
    ))
    destinatarios = [
        d for d in destinatarios
        if not d.tiendas.exists() or d.tiendas.filter(id=tienda_id).exists()
    ]

    if not destinatarios:
        logger.warning("WA: ningún destinatario aplica para tienda_id=%s", tienda_id)
        return

    header_params, body_params = _construir_parametros(datos)

    def _enviar_todos():
        for d in destinatarios:
            _enviar_template(cfg.token, cfg.phone_number_id, d.numero,
                             header_params, body_params)

    threading.Thread(target=_enviar_todos, daemon=True).start()


# ── Envío de PDF de cierre ────────────────────────────────

def _subir_pdf(token: str, phone_number_id: str, pdf_bytes: bytes, filename: str) -> str:
    """Sube el PDF a la API de Meta y devuelve el media_id."""
    url = _MEDIA_URL.format(phone_number_id=phone_number_id)
    r = requests.post(
        url,
        headers={"Authorization": f"Bearer {token}"},
        files={
            "file":              (filename, pdf_bytes, "application/pdf"),
            "type":              (None, "application/pdf"),
            "messaging_product": (None, "whatsapp"),
        },
        timeout=30,
    )
    r.raise_for_status()
    return r.json()["id"]


def _pdf_a_jpg(pdf_bytes: bytes, dpi: int = 150) -> bytes:
    """Renderiza la primera página del PDF como JPEG."""
    import io
    import pypdfium2 as pdfium
    doc  = pdfium.PdfDocument(pdf_bytes)
    page = doc[0]
    bmp  = page.render(scale=dpi / 72)
    img  = bmp.to_pil()
    if img.mode != "RGB":
        img = img.convert("RGB")
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


def _subir_imagen(token: str, phone_number_id: str, img_bytes: bytes, filename: str) -> str:
    """Sube una imagen JPEG a la API de Meta y devuelve el media_id."""
    url      = _MEDIA_URL.format(phone_number_id=phone_number_id)
    img_name = filename.replace(".pdf", ".jpg")
    r = requests.post(
        url,
        headers={"Authorization": f"Bearer {token}"},
        files={
            "file":              (img_name, img_bytes, "image/jpeg"),
            "type":              (None, "image/jpeg"),
            "messaging_product": (None, "whatsapp"),
        },
        timeout=30,
    )
    r.raise_for_status()
    return r.json()["id"]


def _enviar_documento(token: str, phone_number_id: str, numero: str,
                      media_id: str, caption: str, filename: str):
    """Envía el documento ya subido a un número de WhatsApp."""
    url = _API_URL.format(phone_number_id=phone_number_id)
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type":  "application/json",
    }
    payload = {
        "messaging_product": "whatsapp",
        "to":   numero,
        "type": "document",
        "document": {
            "id":       media_id,
            "caption":  caption,
            "filename": filename,
        },
    }
    r = requests.post(url, json=payload, headers=headers, timeout=10)
    if not r.ok:
        logger.error("WA doc error %s a %s: %s", r.status_code, numero, r.text)
    r.raise_for_status()
    logger.info("WA documento enviado a %s", numero)


def enviar_pdf_cierre(empresa_id: int, tienda_id: int,
                      pdf_bytes: bytes, filename: str, caption: str) -> dict:
    """
    Sube el PDF a Meta una sola vez y lo envía a todos los destinatarios
    configurados para la tienda.
    Devuelve {"enviados": N, "errores": [...]}.
    """
    from .models import WhatsAppConfig, WhatsAppDestinatario

    try:
        cfg = WhatsAppConfig.objects.get(empresa_id=empresa_id, activo=True)
    except WhatsAppConfig.DoesNotExist:
        logger.warning("WA: no hay WhatsAppConfig para empresa_id=%s", empresa_id)
        return {"enviados": 0, "errores": ["Sin configuración de WhatsApp."]}

    destinatarios = list(WhatsAppDestinatario.objects.filter(
        empresa_id=empresa_id, activo=True,
    ))
    destinatarios = [
        d for d in destinatarios
        if not d.tiendas.exists() or d.tiendas.filter(id=tienda_id).exists()
    ]

    if not destinatarios:
        return {"enviados": 0, "errores": ["Sin destinatarios configurados."]}

    try:
        media_id = _subir_pdf(cfg.token, cfg.phone_number_id, pdf_bytes, filename)
    except Exception as exc:
        logger.error("WA: error subiendo PDF: %s", exc)
        return {"enviados": 0, "errores": [f"Error subiendo PDF: {exc}"]}

    enviados = 0
    errores  = []
    for d in destinatarios:
        try:
            _enviar_documento(cfg.token, cfg.phone_number_id, d.numero,
                              media_id, caption, filename)
            enviados += 1
        except Exception as exc:
            errores.append(f"{d.numero}: {exc}")

    return {"enviados": enviados, "errores": errores}


# ── Envío de PDF con template aprobado cierre_pdf ────────
_TEMPLATE_PDF                = "cierre_pdf"
_TEMPLATE_FORMATO_DIARIO     = "comprobante_turno_diario"
_TEMPLATE_FORMATO_DIARIO_LANG = "es_CO"


def enviar_pdf_cierre_template(empresa_id: int, tienda_id: int,
                                pdf_bytes: bytes, filename: str,
                                tienda_nombre: str, fecha: str) -> dict:
    """
    Sube el PDF a Meta y lo envía usando el template 'cierre_pdf'.
    Body: {{1}} = tienda_nombre, {{2}} = fecha (DD/MM/YYYY).
    """
    from .models import WhatsAppConfig, WhatsAppDestinatario

    try:
        cfg = WhatsAppConfig.objects.get(empresa_id=empresa_id, activo=True)
    except WhatsAppConfig.DoesNotExist:
        logger.warning("WA: no hay WhatsAppConfig para empresa_id=%s", empresa_id)
        return {"enviados": 0, "errores": ["Sin configuración de WhatsApp."]}

    destinatarios = list(WhatsAppDestinatario.objects.filter(
        empresa_id=empresa_id, activo=True,
    ))
    destinatarios = [
        d for d in destinatarios
        if not d.tiendas.exists() or d.tiendas.filter(id=tienda_id).exists()
    ]
    if not destinatarios:
        return {"enviados": 0, "errores": ["Sin destinatarios configurados."]}

    try:
        media_id = _subir_pdf(cfg.token, cfg.phone_number_id, pdf_bytes, filename)
    except Exception as exc:
        logger.error("WA: error subiendo PDF: %s", exc)
        return {"enviados": 0, "errores": [f"Error subiendo PDF: {exc}"]}

    # Convertir fecha YYYY-MM-DD → DD/MM/YYYY si es necesario
    if len(fecha) == 10 and fecha[4] == '-':
        fecha = f"{fecha[8:10]}/{fecha[5:7]}/{fecha[:4]}"

    url = _API_URL.format(phone_number_id=cfg.phone_number_id)
    headers = {"Authorization": f"Bearer {cfg.token}", "Content-Type": "application/json"}

    enviados = 0
    errores  = []
    for d in destinatarios:
        payload = {
            "messaging_product": "whatsapp",
            "to":   d.numero,
            "type": "template",
            "template": {
                "name":     _TEMPLATE_PDF,
                "language": {"code": _TEMPLATE_LANG},
                "components": [
                    {
                        "type": "header",
                        "parameters": [
                            {
                                "type":     "document",
                                "document": {"id": media_id, "filename": filename},
                            }
                        ],
                    },
                    {
                        "type": "body",
                        "parameters": [
                            {"type": "text", "text": tienda_nombre},
                            {"type": "text", "text": fecha},
                        ],
                    },
                ],
            },
        }
        try:
            r = requests.post(url, json=payload, headers=headers, timeout=10)
            if not r.ok:
                logger.error("WA cierre_pdf error %s a %s: %s", r.status_code, d.numero, r.text)
                errores.append(f"{d.numero}: {r.text[:80]}")
            else:
                logger.info("WA cierre_pdf enviado a %s", d.numero)
                enviados += 1
        except Exception as exc:
            errores.append(f"{d.numero}: {exc}")

    return {"enviados": enviados, "errores": errores}


# ── Formato de Movimiento Diario por WhatsApp ────────────

def enviar_foto_registro_diario(empresa_id: int, tienda_id: int,
                                 pdf_bytes: bytes, filename: str,
                                 tienda_nombre: str, fecha: str) -> dict:
    """
    Sube el PDF del Registro de Movimiento Diario a Meta y lo envía
    usando el template 'comprobante_turno_diario' (categoría Utilidad).
    Body: {{1}} = tienda_nombre, {{2}} = fecha (DD/MM/YYYY).
    """
    from .models import WhatsAppConfig, WhatsAppDestinatario

    try:
        cfg = WhatsAppConfig.objects.get(empresa_id=empresa_id, activo=True)
    except WhatsAppConfig.DoesNotExist:
        logger.warning("WA: no hay WhatsAppConfig para empresa_id=%s", empresa_id)
        return {"enviados": 0, "errores": ["Sin configuración de WhatsApp."]}

    destinatarios = list(WhatsAppDestinatario.objects.filter(
        empresa_id=empresa_id, activo=True,
    ))
    destinatarios = [
        d for d in destinatarios
        if not d.tiendas.exists() or d.tiendas.filter(id=tienda_id).exists()
    ]
    if not destinatarios:
        return {"enviados": 0, "errores": ["Sin destinatarios configurados."]}

    try:
        media_id = _subir_pdf(cfg.token, cfg.phone_number_id, pdf_bytes, filename)
        logger.warning("[FormatoDiario] PDF subido OK media_id=%s bytes=%d", media_id, len(pdf_bytes))
    except Exception as exc:
        logger.error("[FormatoDiario] error subiendo PDF: %s", exc)
        return {"enviados": 0, "errores": [f"Error subiendo PDF: {exc}"]}

    # Convertir fecha YYYY-MM-DD → DD/MM/YYYY si es necesario
    if len(fecha) == 10 and fecha[4] == '-':
        fecha = f"{fecha[8:10]}/{fecha[5:7]}/{fecha[:4]}"

    url     = _API_URL.format(phone_number_id=cfg.phone_number_id)
    headers = {"Authorization": f"Bearer {cfg.token}", "Content-Type": "application/json"}

    enviados = 0
    errores  = []
    for d in destinatarios:
        payload = {
            "messaging_product": "whatsapp",
            "to":   d.numero,
            "type": "template",
            "template": {
                "name":     _TEMPLATE_FORMATO_DIARIO,
                "language": {"code": _TEMPLATE_FORMATO_DIARIO_LANG},
                "components": [
                    {
                        "type": "header",
                        "parameters": [
                            {
                                "type":     "document",
                                "document": {"id": media_id, "filename": filename},
                            }
                        ],
                    },
                    {
                        "type": "body",
                        "parameters": [
                            {"type": "text", "text": tienda_nombre},
                            {"type": "text", "text": fecha},
                        ],
                    },
                ],
            },
        }
        try:
            r = requests.post(url, json=payload, headers=headers, timeout=10)
            logger.warning("[FormatoDiario] Meta resp %s a %s: %s", r.status_code, d.numero, r.text[:300])
            if not r.ok:
                errores.append(f"{d.numero}: {r.text[:120]}")
            else:
                enviados += 1
        except Exception as exc:
            logger.error("[FormatoDiario] excepcion enviando a %s: %s", d.numero, exc)
            errores.append(f"{d.numero}: {exc}")

    return {"enviados": enviados, "errores": errores}


# ── Recordatorio de separados próximos a vencer ───────────
_TEMPLATE_RECORDATORIO = "recordatorio_separado"


def enviar_recordatorio_separado(empresa_id: int, tienda_id: int, separados: list) -> dict:
    """
    Envía un WhatsApp de recordatorio a los clientes de los separados dados.
    separados: lista de dicts con keys: cliente_nombre, separado_id, tienda_nombre,
               fecha_limite (str DD/MM/YYYY), saldo_pendiente (str), telefono.
    Devuelve {"enviados": N, "sin_telefono": [...], "errores": [...]}.
    """
    from .models import WhatsAppConfig

    try:
        cfg = WhatsAppConfig.objects.get(empresa_id=empresa_id, activo=True)
    except WhatsAppConfig.DoesNotExist:
        logger.warning("WA: no hay WhatsAppConfig para empresa_id=%s", empresa_id)
        return {"enviados": 0, "sin_telefono": [], "errores": ["Sin configuración de WhatsApp."]}

    enviados    = 0
    errores     = []
    sin_telefono = []

    for s in separados:
        numero = (s.get("telefono") or "").strip()
        if not numero:
            sin_telefono.append(f"Separado #{s['separado_id']} - {s['cliente_nombre']}")
            continue
        # El número ya viene normalizado con 57 desde el serializer del cliente
        if numero.startswith("+"):
            numero = numero[1:]

        body_params = [
            s["cliente_nombre"],
            str(s["separado_id"]),
            s["tienda_nombre"],
            s["fecha_limite"],
            s["saldo_pendiente"],
        ]
        try:
            url = _API_URL.format(phone_number_id=cfg.phone_number_id)
            payload = {
                "messaging_product": "whatsapp",
                "to":   numero,
                "type": "template",
                "template": {
                    "name":     _TEMPLATE_RECORDATORIO,
                    "language": {"code": _TEMPLATE_LANG},
                    "components": [
                        {
                            "type": "body",
                            "parameters": [{"type": "text", "text": p} for p in body_params],
                        },
                    ],
                },
            }
            r = requests.post(url, json=payload,
                              headers={"Authorization": f"Bearer {cfg.token}",
                                       "Content-Type": "application/json"},
                              timeout=10)
            if not r.ok:
                logger.error("WA recordatorio error %s a %s: %s", r.status_code, numero, r.text)
                errores.append(f"{s['cliente_nombre']} ({numero}): {r.text[:80]}")
            else:
                logger.info("WA recordatorio enviado a %s (separado #%s)", numero, s["separado_id"])
                enviados += 1
        except Exception as exc:
            errores.append(f"{s['cliente_nombre']} ({numero}): {exc}")

    return {"enviados": enviados, "sin_telefono": sin_telefono, "errores": errores}


# ── Registro de Movimiento Diario ─────────────────────────
_TEMPLATE_REGISTRO = "registro_movimiento_diario"


def _construir_parametros_registro(datos: dict) -> list[str]:
    """
    Plantilla registro_movimiento_diario:
      Header → texto fijo "REGISTRO DE MOVIMIENTO DIARIO"
      Body   → {{1}} tienda | {{2}} fecha | {{3}} encargado
               {{4}} ventas del turno | {{5}} cuadre de efectivo
    """
    v        = datos.get("ventas", {})
    gastos   = datos.get("total_gastos", 0)
    esperado = datos.get("monto_esperado", 0)
    ini      = datos.get("monto_inicial", 0)
    sep      = datos.get("abonos_separados", {})
    dev      = datos.get("devoluciones_neto_ef", 0)

    # {{4}} Ventas del turno
    partes_v = []
    if v.get("efectivo", 0):
        partes_v.append(f"Efectivo {_fmt(v['efectivo'])}")
    if v.get("tarjeta", 0):
        partes_v.append(f"Tarjeta {_fmt(v['tarjeta'])}")
    if v.get("transferencia", 0):
        partes_v.append(f"Transfer {_fmt(v['transferencia'])}")
    if v.get("mixto", 0):
        partes_v.append(f"Mixto {_fmt(v['mixto'])}")
    num = v.get("num_transacciones", 0)
    partes_v.append(f"TOTAL {_fmt(v.get('total', 0))} ({num} venta{'s' if num != 1 else ''})")
    ventas_str = " | ".join(partes_v) if partes_v else "Sin ventas"

    # {{5}} Cuadre de efectivo
    cuadre = []
    if ini:
        cuadre.append(f"Inicial {_fmt(ini)}")
    if v.get("efectivo", 0):
        cuadre.append(f"+Ventas {_fmt(v['efectivo'])}")
    if sep.get("efectivo", 0):
        cuadre.append(f"+Abonos {_fmt(sep['efectivo'])}")
    if dev:
        cuadre.append(f"-Devoluc {_fmt(dev)}")
    if gastos:
        cuadre.append(f"-Gastos {_fmt(gastos)}")
    cuadre.append(f"Esperado {_fmt(esperado)}")
    entregar = esperado - ini
    if entregar > 0:
        cuadre.append(f"ENTREGAR {_fmt(entregar)}")
    cuadre_str = " | ".join(cuadre)

    return [
        datos.get("tienda_nombre", "—"),           # {{1}}
        datos.get("fecha_cierre", "—"),             # {{2}}
        datos.get("colaborador_nombre", "—"),        # {{3}}
        ventas_str,                                  # {{4}}
        cuadre_str,                                  # {{5}}
    ]


def enviar_registro_movimiento_diario(empresa_id: int, tienda_id: int, datos: dict):
    """
    Envía el Registro de Movimiento Diario por WhatsApp usando la plantilla aprobada.
    Se ejecuta en un hilo para no bloquear la respuesta HTTP.
    datos: mismo formato que enviar_cierre_turno.
    """
    from .models import WhatsAppConfig, WhatsAppDestinatario

    try:
        cfg = WhatsAppConfig.objects.get(empresa_id=empresa_id, activo=True)
    except WhatsAppConfig.DoesNotExist:
        logger.warning("WA: no hay WhatsAppConfig para empresa_id=%s", empresa_id)
        return

    destinatarios = list(WhatsAppDestinatario.objects.filter(
        empresa_id=empresa_id, activo=True,
    ))
    destinatarios = [
        d for d in destinatarios
        if not d.tiendas.exists() or d.tiendas.filter(id=tienda_id).exists()
    ]

    if not destinatarios:
        logger.warning("WA registro: sin destinatarios para tienda_id=%s", tienda_id)
        return

    body_params = _construir_parametros_registro(datos)

    def _enviar_todos():
        logger.warning("WA registro: enviando a %d destinatarios", len(destinatarios))
        for d in destinatarios:
            _enviar_template(cfg.token, cfg.phone_number_id, d.numero,
                             [], body_params, template_name=_TEMPLATE_REGISTRO)

    threading.Thread(target=_enviar_todos, daemon=False).start()
