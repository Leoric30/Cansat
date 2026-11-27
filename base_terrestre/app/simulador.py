"""Modelo físico del vuelo simulado del CanSat.

Lo usan tanto `simular_cansat.py` (script independiente) como el servidor cuando
CANSAT_FUENTE=simulador. Genera exactamente las mismas líneas que imprime el
receptor ESP32 + LoRa:  seq,t_ms,alt_m,temp_c,presion_hpa,estado,RSSI=-XX,SNR=Y.Y

Modelo:
  * Unos segundos en ESPERA a la altitud de liberación (~1000 m sobre el suelo).
  * Caída con arrastre aerodinámico: a = g·(1 − (v/v_terminal)²).
  * Al cruzar 100 m pasa a SEPARACION (sale la carga secundaria): la masa baja
    y el paracaídas se abre más, así que la velocidad terminal disminuye.
  * Al tocar el suelo, ATERRIZADO durante unos segundos y fin.
  * Temperatura: atmósfera estándar (−6.5 °C/km) con retardo térmico del sensor.
  * Presión: fórmula barométrica a partir de la altitud del sitio.
  * RSSI: pérdida en espacio libre según la distancia + ruido.
  * SNR: RSSI menos el piso de ruido de LoRa a 250 kHz (~ -114 dBm), saturado
    como lo reporta el SX127x (≈ +10 dB con señal fuerte).
  * Pérdida de paquetes y líneas corruptas ocasionales para probar robustez.
"""

from __future__ import annotations

import asyncio
import math
import random
from collections.abc import Callable, Iterator

G = 9.80665  # m/s²


class SimuladorCanSat:
    def __init__(
        self,
        altitud_inicial_m: float = 1000.0,
        intervalo_s: float = 0.5,
        altitud_separacion_m: float = 100.0,
        altitud_sitio_m: float = 430.0,      # Montemorelos, N.L. aprox.
        temp_suelo_c: float = 26.0,
        v_terminal_caida: float = 11.0,      # m/s con paracaídas de arrastre
        v_terminal_separacion: float = 7.0,  # m/s tras soltar la carga
        segundos_espera: float = 3.0,
        segundos_en_tierra: float = 8.0,
        prob_perdida: float = 0.02,
        prob_corrupta: float = 0.01,
        incluir_rssi: bool = True,
        semilla: int | None = None,
    ):
        self.altitud_inicial = altitud_inicial_m
        self.intervalo = intervalo_s
        self.altitud_separacion = altitud_separacion_m
        self.altitud_sitio = altitud_sitio_m
        self.temp_suelo = temp_suelo_c
        self.v_term_caida = v_terminal_caida
        self.v_term_sep = v_terminal_separacion
        self.segundos_espera = segundos_espera
        self.segundos_en_tierra = segundos_en_tierra
        self.prob_perdida = prob_perdida
        self.prob_corrupta = prob_corrupta
        self.incluir_rssi = incluir_rssi
        self.azar = random.Random(semilla)

        # Presión al nivel del suelo del sitio (hPa)
        self.presion_suelo = 1013.25 * (1 - 2.25577e-5 * altitud_sitio_m) ** 5.25588

    # ------------------------------------------------------------- física
    def temperatura_ambiente(self, altitud_m: float) -> float:
        return self.temp_suelo - 0.0065 * altitud_m

    def presion(self, altitud_m: float) -> float:
        temp_k = self.temp_suelo + 273.15
        return self.presion_suelo * (1 - 0.0065 * altitud_m / temp_k) ** 5.25588

    def rssi(self, altitud_m: float, distancia_horizontal_m: float = 300.0) -> int:
        distancia = math.hypot(max(altitud_m, 0.0), distancia_horizontal_m)
        valor = -45 - 20 * math.log10(max(distancia, 10.0) / 10.0) + self.azar.gauss(0, 2.5)
        return int(round(max(-125.0, min(-30.0, valor))))

    def snr(self, rssi: int) -> float:
        valor = rssi + 114 + self.azar.gauss(0, 1.0)
        return round(max(-20.0, min(10.5, valor)), 2)

    # ------------------------------------------------------- generación
    def lineas(self) -> Iterator[str | None]:
        """Devuelve una línea por intervalo. `None` = paquete perdido (no llegó)."""
        altitud = self.altitud_inicial
        velocidad = 0.0
        temp_sensor = self.temperatura_ambiente(altitud)
        t = 0.0
        seq = 0
        estado = "ESPERA"
        t_aterrizaje: float | None = None
        sub_pasos = 20
        dt = self.intervalo / sub_pasos

        while True:
            # --- Integración física durante un intervalo ---
            for _ in range(sub_pasos):
                t += dt
                if estado == "ESPERA":
                    if t >= self.segundos_espera:
                        estado = "CAIDA"
                    continue
                if estado == "ATERRIZADO":
                    continue
                v_terminal = self.v_term_caida if estado == "CAIDA" else self.v_term_sep
                aceleracion = G * (1 - (velocidad / v_terminal) ** 2)
                velocidad = max(0.0, velocidad + aceleracion * dt)
                altitud -= velocidad * dt
                if estado == "CAIDA" and altitud <= self.altitud_separacion:
                    estado = "SEPARACION"
                if altitud <= 0:
                    altitud, velocidad, estado, t_aterrizaje = 0.0, 0.0, "ATERRIZADO", t

            # Retardo térmico del sensor (constante de tiempo ~6 s)
            alfa = self.intervalo / 6.0
            temp_sensor += alfa * (self.temperatura_ambiente(altitud) - temp_sensor)

            # --- Lecturas con ruido de sensor ---
            alt_medida = altitud + self.azar.gauss(0, 0.35)
            temp_medida = temp_sensor + self.azar.gauss(0, 0.05)
            presion_medida = self.presion(altitud) + self.azar.gauss(0, 0.04)

            linea = (
                f"{seq},{round(t * 1000)},{alt_medida:.2f},{temp_medida:.2f},"
                f"{presion_medida:.2f},{estado}"
            )
            if self.incluir_rssi:
                rssi = self.rssi(altitud)
                linea += f",RSSI={rssi},SNR={self.snr(rssi):.2f}"
            seq += 1

            if self.azar.random() < self.prob_perdida:
                yield None
            elif self.azar.random() < self.prob_corrupta:
                yield self._corromper(linea)
            else:
                yield linea

            if t_aterrizaje is not None and t - t_aterrizaje >= self.segundos_en_tierra:
                return

    def _corromper(self, linea: str) -> str:
        """Simula interferencia: corta la línea o mete bytes basura."""
        if self.azar.random() < 0.5:
            return linea[: self.azar.randint(1, len(linea) - 1)]
        posicion = self.azar.randint(0, len(linea) - 1)
        return linea[:posicion] + "�#@" + linea[posicion + 1:]


async def ejecutar_en_servidor(
    simulador: SimuladorCanSat,
    al_recibir_linea: Callable[[str], None],
) -> None:
    """Inyecta las líneas simuladas en la cola del servidor, respetando el intervalo.

    También imita los mensajes "# ..." del receptor ESP32 (arranque y latido
    cada ~5 s). Se simula un solo vuelo por sesión; para otro vuelo, reinicia
    el servidor.
    """
    al_recibir_linea("# Estacion terrena lista (SIMULADOR), esperando paquetes CS2...")
    recibidos = 0
    for n, linea in enumerate(simulador.lineas(), start=1):
        await asyncio.sleep(simulador.intervalo)
        if linea is not None:
            al_recibir_linea(linea)
            recibidos += 1
        if n % 10 == 0:
            al_recibir_linea(f"# RX: radio OK, {recibidos} paquetes")
