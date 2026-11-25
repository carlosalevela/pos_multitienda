"""Cálculos de nómina colombiana (sin base de datos: se prueban solos).

Todo en pesos enteros. Reglas:
  - Sueldo de la quincena: valor del día × días (si gana el mínimo,
    mínimo ÷ 30 × días). Se trunca al peso, igual que la planilla en Excel.
  - Auxilio de transporte: auxilio del año ÷ 30 × días, solo a los de
    nómina que ganan hasta 2 mínimos.
  - Salud 4 % y pensión 4 % sobre el sueldo (sin el auxilio).
  - Lo que se paga se redondea al mil hacia arriba: nunca de menos.
  - Prestaciones y liquidación de salida con año comercial de 360 días.

No reemplaza la nómina electrónica de la DIAN; el contador debe revisarlo.
"""
from datetime import date, timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP

# Valores por año que trae el sistema (se pueden cambiar en "Valores del año").
VALORES_CONOCIDOS = {
    2025: (1423500, 200000),
    2026: (1750905, 249095),
}

SALUD_TRABAJADOR = Decimal("0.04")
PENSION_TRABAJADOR = Decimal("0.04")
PENSION_EMPLEADOR = Decimal("0.12")
SALUD_EMPLEADOR = Decimal("0.085")
CAJA = Decimal("0.04")
ICBF = Decimal("0.03")
SENA = Decimal("0.02")
PRIMA = Decimal("0.0833")
CESANTIAS = Decimal("0.0833")
INTERESES = Decimal("0.01")
VACACIONES = Decimal("0.0417")


def D(v):
    if isinstance(v, Decimal):
        return v
    return Decimal(str(v if v is not None else 0))


def truncar(v):
    return int(D(v).to_integral_value(rounding=ROUND_FLOOR))


def redondear(v):
    return int(D(v).to_integral_value(rounding=ROUND_HALF_UP))


def al_mil(v):
    """929.963 → 930.000 (hacia arriba, para no pagar nunca de menos)."""
    v = D(v)
    if v <= 0:
        return 0
    return int((v / 1000).to_integral_value(rounding=ROUND_CEILING) * 1000)


# ── Quincena ──────────────────────────────────────────────────

def mensual_de(valor_dia, gana_minimo, salario_minimo):
    return D(salario_minimo) if gana_minimo else D(valor_dia) * 30


def aplica_auxilio(tipo, valor_dia, gana_minimo, salario_minimo, recibe_auxilio=True):
    if tipo != "nomina" or not recibe_auxilio:
        return False
    return mensual_de(valor_dia, gana_minimo, salario_minimo) <= D(salario_minimo) * 2


def liquidar_linea(*, tipo, valor_dia, dias, salario_minimo, auxilio_transporte,
                   gana_minimo=False, recibe_auxilio=True, danos=0, adelantos=0,
                   redondear_mil=True):
    """Una persona en una quincena. Devuelve los valores en pesos enteros."""
    dias = D(dias)
    if gana_minimo:
        sueldo = truncar(D(salario_minimo) * dias / 30)
    else:
        sueldo = truncar(D(valor_dia) * dias)
    auxilio = 0
    salud = pension = 0
    if tipo == "nomina":
        if aplica_auxilio(tipo, valor_dia, gana_minimo, salario_minimo, recibe_auxilio):
            auxilio = truncar(D(auxilio_transporte) * dias / 30)
        salud = redondear(sueldo * SALUD_TRABAJADOR)
        pension = redondear(sueldo * PENSION_TRABAJADOR)
    danos = redondear(danos)
    adelantos = redondear(adelantos)
    devengado = sueldo + auxilio
    deducido = salud + pension + danos + adelantos
    neto = devengado - deducido
    return {
        "sueldo": sueldo, "auxilio": auxilio, "devengado": devengado,
        "salud": salud, "pension": pension, "danos": danos,
        "adelantos": adelantos, "deducido": deducido, "neto": neto,
        "pagar": al_mil(neto) if redondear_mil else max(neto, 0),
    }


def costo_empleador(*, sueldo, auxilio, exonerado=True, arl_pct=Decimal("0.522")):
    """Aportes y provisiones de un trabajador de nómina en el mes.

    exonerado: la empresa no paga salud (8,5 %), ICBF ni SENA por quien
    gana menos de 10 mínimos (art. 114-1 del Estatuto Tributario).
    """
    sueldo = D(sueldo)
    base_prest = sueldo + D(auxilio)
    r = {
        "pension": redondear(sueldo * PENSION_EMPLEADOR),
        "salud": 0 if exonerado else redondear(sueldo * SALUD_EMPLEADOR),
        "arl": redondear(sueldo * D(arl_pct) / 100),
        "caja": redondear(sueldo * CAJA),
        "icbf": 0 if exonerado else redondear(sueldo * ICBF),
        "sena": 0 if exonerado else redondear(sueldo * SENA),
        "prima": redondear(base_prest * PRIMA),
        "cesantias": redondear(base_prest * CESANTIAS),
        "intereses": redondear(base_prest * INTERESES),
        "vacaciones": redondear(sueldo * VACACIONES),
    }
    r["aportes"] = r["pension"] + r["salud"] + r["arl"] + r["caja"] + r["icbf"] + r["sena"]
    r["provisiones"] = r["prima"] + r["cesantias"] + r["intereses"] + r["vacaciones"]
    return r


# ── Liquidación de salida ─────────────────────────────────────

def dias360(desde, hasta):
    """Días comerciales entre dos fechas, las dos incluidas (1-feb a 15-dic = 315)."""
    if hasta < desde:
        return 0
    d1 = min(desde.day, 30)
    d2 = min(hasta.day, 30)
    # El último día de febrero cuenta como 30 cuando es el final del periodo.
    if hasta.month == 2 and (hasta + timedelta(days=1)).month == 3:
        d2 = 30
    return (hasta.year - desde.year) * 360 + (hasta.month - desde.month) * 30 + (d2 - d1) + 1


def inicio_semestre(f):
    return date(f.year, 1, 1) if f.month <= 6 else date(f.year, 7, 1)


MOTIVOS_SALIDA = {
    "renuncia": "Renuncia voluntaria",
    "sin_justa_causa": "Despido sin justa causa",
    "justa_causa": "Despido con justa causa",
    "fin_contrato": "Terminación del contrato a término fijo",
    "mutuo_acuerdo": "Mutuo acuerdo",
    "periodo_prueba": "Terminación en período de prueba",
}


def dias_indemnizacion(*, tipo_contrato, dias_trabajados, mensual, salario_minimo,
                       dias_faltantes=0):
    """Días de sueldo de indemnización por despido sin justa causa (art. 64 CST)."""
    if tipo_contrato == "fijo":
        return D(dias_faltantes)
    if tipo_contrato == "obra":
        return max(D(dias_faltantes), D(15))
    alto = D(mensual) >= D(salario_minimo) * 10
    primero, siguientes = (D(20), D(15)) if alto else (D(30), D(20))
    if dias_trabajados <= 360:
        return primero
    return primero + siguientes * D(dias_trabajados - 360) / 360


def liquidar_salida(*, fecha_ingreso, fecha_retiro, motivo, tipo_contrato,
                    mensual, salario_minimo, auxilio_transporte, recibe_auxilio=True,
                    dias_pendientes=0, vacaciones_tomadas=0, prima_desde=None,
                    cesantias_desde=None, fecha_fin_contrato=None, otros_descuentos=0,
                    redondear_mil=True):
    """Liquidación final de un trabajador de nómina.

    dias_pendientes: días trabajados que todavía no se le han pagado.
    vacaciones_tomadas: días hábiles de vacaciones que ya disfrutó.
    prima_desde / cesantias_desde: desde cuándo se le deben (por defecto, el
    semestre y el año en curso, o la fecha de ingreso si entró después).
    """
    mensual = D(mensual)
    aux_mes = D(auxilio_transporte) if (
        recibe_auxilio and mensual <= D(salario_minimo) * 2) else D(0)
    base = mensual + aux_mes
    ces_desde = max(cesantias_desde or date(fecha_retiro.year, 1, 1), fecha_ingreso)
    pri_desde = max(prima_desde or inicio_semestre(fecha_retiro), fecha_ingreso)
    dias_ces = dias360(ces_desde, fecha_retiro)
    dias_prima = dias360(pri_desde, fecha_retiro)
    dias_total = dias360(fecha_ingreso, fecha_retiro)

    sueldo = truncar(mensual * D(dias_pendientes) / 30)
    auxilio = truncar(aux_mes * D(dias_pendientes) / 30)
    cesantias = redondear(base * dias_ces / 360)
    intereses = redondear(D(cesantias) * dias_ces * D("0.12") / 360)
    prima = redondear(base * dias_prima / 360)
    vac_dias = max(D(dias_total) * 15 / 360 - D(vacaciones_tomadas), D(0))
    vacaciones = redondear(mensual / 30 * vac_dias)

    indem_dias = D(0)
    if motivo == "sin_justa_causa":
        faltantes = 0
        if tipo_contrato in ("fijo", "obra") and fecha_fin_contrato:
            faltantes = dias360(fecha_retiro + timedelta(days=1), fecha_fin_contrato)
        indem_dias = dias_indemnizacion(
            tipo_contrato=tipo_contrato, dias_trabajados=dias_total, mensual=mensual,
            salario_minimo=salario_minimo, dias_faltantes=faltantes)
    indemnizacion = redondear(mensual / 30 * indem_dias)

    salud = redondear(sueldo * SALUD_TRABAJADOR)
    pension = redondear(sueldo * PENSION_TRABAJADOR)
    otros = redondear(otros_descuentos)
    ingresos = sueldo + auxilio + cesantias + intereses + prima + vacaciones + indemnizacion
    deducido = salud + pension + otros
    neto = ingresos - deducido
    return {
        "dias_total": dias_total, "dias_cesantias": dias_ces, "dias_prima": dias_prima,
        "dias_pendientes": float(D(dias_pendientes)),
        "base_prestaciones": redondear(base), "vacaciones_dias": float(round(vac_dias, 2)),
        "indemnizacion_dias": float(round(indem_dias, 2)),
        "cesantias_desde": ces_desde, "prima_desde": pri_desde,
        "sueldo": sueldo, "auxilio": auxilio, "cesantias": cesantias,
        "intereses": intereses, "prima": prima, "vacaciones": vacaciones,
        "indemnizacion": indemnizacion, "salud": salud, "pension": pension,
        "otros_descuentos": otros, "ingresos": ingresos, "deducido": deducido,
        "neto": neto, "pagar": al_mil(neto) if redondear_mil else max(neto, 0),
        "mora_diaria": redondear(mensual / 30),
    }
