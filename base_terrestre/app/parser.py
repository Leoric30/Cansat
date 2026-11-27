"""Parseo y validación de las líneas de telemetría que imprime el ESP32 receptor.

Formato esperado (una línea por paquete):

    seq,t_ms,alt_m,temp_c,presion_hpa,estado[,RSSI=-XX[,SNR=Y.Y]]

Ejemplos válidos:
    12,6000,987.45,22.10,900.12,CAIDA
    13,6500,983.10,22.08,900.55,CAIDA,RSSI=-87
    14,7000,980.00,22.05,900.90,CAIDA,-87        (RSSI sin prefijo también se acepta)
    15,7500,976.00,22.01,901.30,CAIDA,RSSI=-87,SNR=9.25   (receptor ESP32)

Las líneas que empiezan con "#" NO son telemetría: son mensajes de estado del
receptor (arranque, errores de radio, latido). Ver `es_mensaje_receptor`.

Cualquier línea que no cumpla el formato o tenga valores fuera de rango lanza
ErrorParseo; quien llama decide registrarla en el log y seguir.
"""

from __future__ import annotations

import math
import re
from dataclasses import asdict, dataclass

# Rangos físicos razonables; fuera de ellos el dato se considera corrupto.
RANGO_ALT_M = (-500.0, 40_000.0)
RANGO_TEMP_C = (-80.0, 100.0)
RANGO_PRESION_HPA = (1.0, 1200.0)
RANGO_RSSI_DBM = (-200, 20)
RANGO_SNR_DB = (-40.0, 40.0)

# Estado: letras mayúsculas, dígitos o guion bajo (ej. CAIDA, SEPARACION, ATERRIZADO)
PATRON_ESTADO = re.compile(r"^[A-Z][A-Z0-9_]{0,31}$")
PATRON_RSSI = re.compile(r"^(?:RSSI\s*[=:]\s*)?(-?\d{1,3})(?:\s*dBm)?$", re.IGNORECASE)
PATRON_SNR = re.compile(r"^(?:SNR\s*[=:]\s*)?(-?\d{1,2}(?:\.\d+)?)(?:\s*dB)?$", re.IGNORECASE)

# Prefijo de los mensajes de estado del receptor (no son telemetría).
PREFIJO_RECEPTOR = "#"


class ErrorParseo(ValueError):
    """La línea no es un paquete de telemetría válido."""


@dataclass(frozen=True, slots=True)
class Paquete:
    seq: int
    t_ms: int
    alt_m: float
    temp_c: float
    presion_hpa: float
    estado: str
    rssi: int | None = None
    snr: float | None = None

    def a_dict(self) -> dict:
        return asdict(self)


def _entero(texto: str, nombre: str) -> int:
    try:
        valor = int(texto)
    except ValueError as e:
        raise ErrorParseo(f"{nombre} no es entero: {texto!r}") from e
    if valor < 0:
        raise ErrorParseo(f"{nombre} negativo: {valor}")
    return valor


def _flotante(texto: str, nombre: str, rango: tuple[float, float]) -> float:
    try:
        valor = float(texto)
    except ValueError as e:
        raise ErrorParseo(f"{nombre} no es número: {texto!r}") from e
    if not math.isfinite(valor):
        raise ErrorParseo(f"{nombre} no es finito: {texto!r}")
    if not (rango[0] <= valor <= rango[1]):
        raise ErrorParseo(f"{nombre} fuera de rango {rango}: {valor}")
    return valor


def _rssi(texto: str) -> int:
    coincidencia = PATRON_RSSI.match(texto.strip())
    if not coincidencia:
        raise ErrorParseo(f"RSSI con formato inválido: {texto!r}")
    valor = int(coincidencia.group(1))
    if not (RANGO_RSSI_DBM[0] <= valor <= RANGO_RSSI_DBM[1]):
        raise ErrorParseo(f"RSSI fuera de rango: {valor}")
    return valor


def _snr(texto: str) -> float:
    coincidencia = PATRON_SNR.match(texto.strip())
    if not coincidencia:
        raise ErrorParseo(f"SNR con formato inválido: {texto!r}")
    valor = float(coincidencia.group(1))
    if not (RANGO_SNR_DB[0] <= valor <= RANGO_SNR_DB[1]):
        raise ErrorParseo(f"SNR fuera de rango: {valor}")
    return valor


def es_mensaje_receptor(linea: str | None) -> bool:
    """True si la línea es un mensaje de estado del receptor ("# ...")."""
    return bool(linea) and linea.strip().lstrip("\ufeff").startswith(PREFIJO_RECEPTOR)


def parsear_linea(linea: str) -> Paquete:
    """Convierte una línea de texto en un Paquete o lanza ErrorParseo."""
    if linea is None:
        raise ErrorParseo("línea vacía")
    limpia = linea.strip().lstrip("﻿")
    if not limpia:
        raise ErrorParseo("línea vacía")

    campos = [c.strip() for c in limpia.split(",")]
    if len(campos) not in (6, 7, 8):
        raise ErrorParseo(f"se esperaban 6 a 8 campos, llegaron {len(campos)}")

    seq = _entero(campos[0], "seq")
    t_ms = _entero(campos[1], "t_ms")
    alt_m = _flotante(campos[2], "alt_m", RANGO_ALT_M)
    temp_c = _flotante(campos[3], "temp_c", RANGO_TEMP_C)
    presion_hpa = _flotante(campos[4], "presion_hpa", RANGO_PRESION_HPA)

    estado = campos[5].upper()
    if not PATRON_ESTADO.match(estado):
        raise ErrorParseo(f"estado inválido: {campos[5]!r}")

    rssi = _rssi(campos[6]) if len(campos) >= 7 else None
    snr = _snr(campos[7]) if len(campos) == 8 else None

    return Paquete(
        seq=seq,
        t_ms=t_ms,
        alt_m=alt_m,
        temp_c=temp_c,
        presion_hpa=presion_hpa,
        estado=estado,
        rssi=rssi,
        snr=snr,
    )


def intentar_parsear(linea: str) -> tuple[Paquete | None, str | None]:
    """Versión que no lanza excepciones: devuelve (paquete, None) o (None, motivo)."""
    try:
        return parsear_linea(linea), None
    except ErrorParseo as e:
        return None, str(e)
