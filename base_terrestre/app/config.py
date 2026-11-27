"""Configuración de la base terrestre.

Los valores se leen (en orden de prioridad) de:
  1. Variables de entorno con prefijo CANSAT_  (ej. CANSAT_PUERTO=COM7)
  2. Archivo .env en la carpeta base_terrestre/
  3. Valores por defecto definidos aquí.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict

# Carpeta raíz del proyecto (base_terrestre/)
RAIZ_PROYECTO = Path(__file__).resolve().parent.parent


def puerto_por_defecto() -> str:
    """COM5 en Windows, /dev/ttyUSB0 en Linux, /dev/cu.usbserial en macOS."""
    if sys.platform.startswith("win"):
        return "COM5"
    if sys.platform == "darwin":
        return "/dev/cu.usbserial-0001"
    return "/dev/ttyUSB0"


class Configuracion(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="CANSAT_",
        env_file=RAIZ_PROYECTO / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- Fuente de datos ---
    # "serial": lee el receptor de la base terrestre (ESP32 + LoRa) por USB.
    # "simulador": genera datos falsos dentro del propio servidor (sin hardware).
    # "ninguna": no lee nada (útil para pruebas o para revisar vuelos históricos).
    fuente: Literal["serial", "simulador", "ninguna"] = "serial"

    # --- Puerto serial ---
    puerto: str = puerto_por_defecto()
    baudios: int = 115200
    espera_reconexion_s: float = 2.0       # espera inicial entre reintentos
    espera_reconexion_max_s: float = 10.0  # espera máxima (backoff exponencial)

    # --- Rutas ---
    directorio_datos: Path = RAIZ_PROYECTO / "datos"

    # --- Telemetría ---
    # Segundos sin paquetes para considerar "sin señal".
    umbral_sin_senal_s: float = 3.0
    # Ventana (s) para calcular la tasa de paquetes por segundo.
    ventana_tasa_s: float = 5.0
    # Altitud a la que ocurre la separación de la carga secundaria (m).
    # Debe coincidir con ALT_SEPARACION_M del firmware del CanSat.
    altitud_separacion_m: float = 100.0
    # Altura que el CanSat debe superar para "armar" la detección de caída (m)
    # y cuánto debe bajar desde su máximo para pasar a CAIDA (m).
    # Deben coincidir con ALT_ARMADO_M y MARGEN_CAIDA_M del firmware.
    altitud_armado_m: float = 30.0
    margen_caida_m: float = 10.0

    # --- Simulador interno (fuente="simulador") ---
    # "realista": imita el firmware real, ESP-NOW y el receptor (ver simulador_realista.py).
    # "ideal": el vuelo idealizado anterior (empieza en 1000 m, con SNR de LoRa).
    sim_modelo: Literal["realista", "ideal"] = "realista"
    sim_intervalo_s: float = 0.5           # solo modelo "ideal"
    sim_altitud_inicial_m: float = 1000.0  # apogeo (realista) / altura inicial (ideal)
    # Segundos en el suelo antes de lanzar solo. Si en el dashboard se inicia una
    # cuenta regresiva o se pulsa "Lanzar ahora", el cohete sale en ese momento.
    # 0 = solo se lanza a mano desde el dashboard.
    sim_espera_lanzamiento_s: float = 30.0
    # Tras la misión, "pulsar RST" y volar otra vez (mismo vuelo_id, seq vuelve a 0).
    sim_repetir: bool = False
    sim_semilla: int | None = None

    @property
    def ruta_db(self) -> Path:
        return self.directorio_datos / "cansat.db"

    @property
    def ruta_log(self) -> Path:
        return self.directorio_datos / "base_terrestre.log"


def cargar_configuracion() -> Configuracion:
    return Configuracion()
