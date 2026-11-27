"""Simulación realista de la misión: CanSat (firmware real) + receptor ESP32 + enlace ESP-NOW.

A diferencia de `simulador.py` (vuelo idealizado), este modelo reproduce lo que
se vio en las pruebas reales del 24 y 25-nov-2026 (datos/vuelo_0007 … 0018):

CanSat (imita cansat_secundaria_tx.ino, SIMULAR=0):
  * Ya está encendido cuando arranca el servidor: seq y t_ms no empiezan en 0.
  * Altura RELATIVA al sitio: al encender promedia 20 lecturas de presión = 0 m.
  * BMP180: presión con ruido (~0.05 hPa) y resolución de 1 Pa; temperatura con
    resolución de 0.1 °C, retardo térmico y autocalentamiento dentro de la lata.
  * Filtro de altura del firmware (0.7·anterior + 0.3·nueva, 10 muestras/s).
  * Deriva lenta de la presión atmosférica (en el suelo la altura "camina" ±1-2 m).
  * Paquete cada 500 ms con la deriva real del bucle (500-510 ms).
  * LoRa dañada: en el suelo reintenta cada 30 s y se congela ~1 s (hueco de
    ~1019 ms en t_ms, sin perder seq) — igual que en los registros reales.
  * Máquina de estados idéntica: ESPERA → CAIDA (armado > 30 m y bajó 10 m)
    → SEPARACION (≤ 100 m) → ATERRIZADO (5 s de descenso y < 1.5 m en 3 s)
    → 10 s más transmitiendo → último paquete → radio apagada.

Vuelo:
  * Espera en el suelo hasta que se marca el lanzamiento en el dashboard
    (cuenta regresiva o "Lanzar ahora") o, si no, tras `espera_lanzamiento_s`.
  * Cohete: motor ~2 s y planeo balístico con arrastre hasta el apogeo.
  * Paracaídas: velocidad terminal ~11 m/s; tras la separación ~7 m/s.
  * Viento: el CanSat deriva y se aleja de la base durante el descenso.

Enlace ESP-NOW (WiFi largo alcance) y receptor Heltec V3:
  * RSSI por distancia (−30 dBm a 1 m), pérdida extra a ras de suelo,
    desvanecimiento rápido y giro de la antena al colgar del paracaídas.
  * Probabilidad de pérdida creciente cerca de la sensibilidad (~ −95 dBm).
  * ESP-NOW no da SNR: la línea es `seq,t_ms,alt,temp,pres,ESTADO,RSSI=-52`.
  * Latido del receptor cada 5 s con el formato real:
      # RX: radio OK, ESP-NOW OK, 501 paquetes (LoRa 0, WiFi 501), ultimo hace 0.2 s
  * Al abrir el puerto llega primero un trozo de línea (como en vuelo_0007).
"""

from __future__ import annotations

import asyncio
import math
import random
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass

G = 9.80665

# Constantes del firmware del CanSat (cansat_secundaria_tx.ino)
INTERVALO_TX_MS = 500
TX_TRAS_ATERRIZAR_MS = 10_000
ALT_ARMADO_M = 30.0
MARGEN_CAIDA_M = 10.0
VARIACION_SUELO_M = 1.5
MIN_DESCENSO_MS = 5000
N_HIST = 12
REINTENTO_LORA_MS = 30_000
CONGELA_LORA_MS = 1019  # medido en vuelo_0007: 25081 → 26100

# Receptor
INTERVALO_LATIDO_S = 5.0

PASO_S = 0.01  # resolución de la simulación (10 ms)


@dataclass
class ParametrosVuelo:
    apogeo_m: float = 1000.0
    altitud_separacion_m: float = 100.0
    v_terminal_caida: float = 11.0
    v_terminal_separacion: float = 7.0
    duracion_motor_s: float = 2.0
    k_arrastre_cohete: float = 0.0004   # 1/m (a = -g - k·v|v|)
    viento_m_s: float = 4.0
    distancia_base_m: float = 60.0      # de la base a la rampa
    # Sitio (pruebas del 25-nov: 978.5 hPa y ~19 °C en el suelo)
    presion_sitio_hpa: float = 978.5
    temp_suelo_c: float = 19.0


class SimuladorRealista:
    def __init__(
        self,
        parametros: ParametrosVuelo | None = None,
        espera_lanzamiento_s: float = 30.0,
        debe_lanzar: Callable[[], bool] | None = None,
        repetir: bool = False,
        semilla: int | None = None,
    ):
        """
        espera_lanzamiento_s: segundos en el suelo antes de lanzar solo (0 = solo a mano).
        debe_lanzar: función que devuelve True cuando se marcó el lanzamiento
                     (el servidor la conecta con la cuenta regresiva del dashboard).
                     Si devuelve None, se usa la espera automática.
        repetir: al terminar la misión, "pulsar RST" y empezar otra tras 20 s.
        """
        self.p = parametros or ParametrosVuelo()
        self.espera_lanzamiento_s = espera_lanzamiento_s
        self.debe_lanzar = debe_lanzar or (lambda: None)
        self.repetir = repetir
        self.azar = random.Random(semilla)
        self.aceleracion_motor = self._calcular_motor()

    # ------------------------------------------------------------ física
    def _coast(self, v0: float, h0: float) -> float:
        """Altura máxima tras apagar el motor (integración numérica)."""
        h, v, k = h0, v0, self.p.k_arrastre_cohete
        while v > 0:
            v += (-G - k * v * v) * PASO_S
            h += v * PASO_S
        return h

    def _calcular_motor(self) -> float:
        """Aceleración del motor (m/s²) para llegar al apogeo pedido (bisección)."""
        bajo, alto = 5.0, 600.0
        tb = self.p.duracion_motor_s
        for _ in range(40):
            a = (bajo + alto) / 2
            # Fase de motor integrada igual que en el bucle principal
            h = v = 0.0
            t = 0.0
            while t < tb:
                v += (a - G - self.p.k_arrastre_cohete * v * v) * PASO_S
                h += v * PASO_S
                t += PASO_S
            if self._coast(v, h) < self.p.apogeo_m:
                bajo = a
            else:
                alto = a
        return (bajo + alto) / 2

    def _presion_real_pa(self, h: float, presion_suelo_pa: float) -> float:
        temp_k = self.p.temp_suelo_c + 273.15
        return presion_suelo_pa * (1 - 0.0065 * h / temp_k) ** 5.25588

    def _rssi(self, h: float, x: float, t: float, colgando: bool) -> float:
        d = math.hypot(x, h + 0.5)  # antenas a ~1 m del suelo
        rssi = -30.0 - 20.0 * math.log10(max(d, 0.5))
        if h < 5:  # a ras de suelo: hierba, cuerpos, zona de Fresnel bloqueada
            rssi -= (1 - h / 5) * min(12.0, 4.0 * math.log10(max(d, 1.0)) * 2)
        if colgando:  # gira bajo el paracaídas: la antena cambia de orientación
            rssi += 4.0 * math.sin(2 * math.pi * t / 3.2)
        return rssi + self.azar.gauss(0, 2.5)

    def _llega(self, rssi: float) -> bool:
        p_perdida = 0.005 + 1 / (1 + math.exp((rssi + 95.0) / 1.8))
        return self.azar.random() >= p_perdida

    # -------------------------------------------------------- generación
    def eventos(self) -> Iterator[tuple[float, str]]:
        """Genera (segundos desde el inicio, línea) en orden cronológico.

        Son exactamente las líneas que el receptor imprime por USB.
        """
        az = self.azar
        p = self.p
        t = 0.0

        # --- Estado del mundo ---
        presion_suelo_pa = p.presion_sitio_hpa * 100
        h = v = 0.0
        x = p.distancia_base_m
        fase = "SUELO"          # SUELO, MOTOR, PLANEO, PARACAIDAS, EN_TIERRA
        t_suelo_desde = 0.0
        t_motor = 0.0
        # Temperatura del sensor y autocalentamiento (lata cerrada)
        temp_sensor = p.temp_suelo_c + az.uniform(0.0, 0.4)
        autocalor = az.uniform(0.2, 0.6)

        # --- Receptor ---
        recibidos = 0
        ajenos = 0
        t_ultimo_rx: float | None = None
        proximo_latido = az.uniform(0.5, 4.5)

        # Trozo de línea que estaba a medio llegar al abrir el puerto (real).
        yield 0.05, "imo hace 0.2 s"

        # --- CanSat (ya encendido antes de arrancar el servidor) ---
        cansat = self._nuevo_cansat(presion_suelo_pa, encendido_hace_s=az.uniform(8, 40))
        # El receptor también llevaba rato encendido: su contador no empieza en 0.
        recibidos = int(cansat["seq"] * az.uniform(0.93, 0.99))

        while True:
            t += PASO_S

            # ----- física -----
            if fase == "SUELO":
                lanzar = self.debe_lanzar()
                auto = (self.espera_lanzamiento_s > 0
                        and t - t_suelo_desde >= self.espera_lanzamiento_s)
                if cansat["vivo"] and (lanzar is True or (lanzar is None and auto)):
                    fase, t_motor = "MOTOR", t
            elif fase == "MOTOR":
                v += (self.aceleracion_motor - G - p.k_arrastre_cohete * v * v) * PASO_S
                h += v * PASO_S
                if t - t_motor >= p.duracion_motor_s:
                    fase = "PLANEO"
            elif fase == "PLANEO":
                v += (-G - p.k_arrastre_cohete * v * abs(v)) * PASO_S
                h += v * PASO_S
                if v <= 0:
                    fase, v = "PARACAIDAS", 0.0   # eyección en el apogeo
            elif fase == "PARACAIDAS":
                vt = p.v_terminal_separacion if cansat["servo"] else p.v_terminal_caida
                vel_bajada = -v
                vel_bajada += G * (1 - (vel_bajada / vt) ** 2) * PASO_S
                v = -vel_bajada
                h += v * PASO_S
                rafaga = p.viento_m_s + 1.2 * math.sin(t / 7.0) + az.gauss(0, 0.3)
                x += max(0.0, rafaga) * PASO_S
                if h <= 0:
                    h, v, fase = 0.0, 0.0, "EN_TIERRA"

            # Deriva meteorológica de la presión (camina ~±0.2 hPa en minutos)
            presion_suelo_pa += az.gauss(0, 0.06)
            presion_suelo_pa += (p.presion_sitio_hpa * 100 - presion_suelo_pa) * 0.0002

            # Temperatura: ambiente según altura + autocalentamiento, retardo ~25 s
            autocalor += (2.0 - autocalor) * PASO_S / 400.0
            ambiente = p.temp_suelo_c - 0.0065 * h + autocalor
            temp_sensor += (ambiente - temp_sensor) * PASO_S / 25.0

            # ----- CanSat (firmware) -----
            paquete = self._paso_cansat(cansat, t, h, presion_suelo_pa, temp_sensor)
            if paquete is not None:
                colgando = fase == "PARACAIDAS"
                rssi = self._rssi(h, x, t, colgando)
                if self._llega(rssi):
                    recibidos += 1
                    t_ultimo_rx = t
                    rssi_int = int(round(max(-110.0, min(-20.0, rssi))))
                    yield t + 0.003, f"{paquete},RSSI={rssi_int}"

            # ----- receptor: latido -----
            if t >= proximo_latido:
                proximo_latido += INTERVALO_LATIDO_S
                if az.random() < 0.08:
                    ajenos += az.randint(1, 3)  # otros equipos en 915 MHz
                linea = (f"# RX: radio OK, ESP-NOW OK, {recibidos} paquetes "
                         f"(LoRa 0, WiFi {recibidos})")
                if ajenos:
                    linea += f", {ajenos} ajenos"
                if t_ultimo_rx is not None:
                    linea += f", ultimo hace {t - t_ultimo_rx:.1f} s"
                yield t, linea

            # ----- fin de misión / reinicio -----
            if not cansat["vivo"] and cansat["t_fin"] is not None:
                if self.repetir and t - cansat["t_fin"] >= 20.0:
                    # Alguien recoge el CanSat, lo lleva a la rampa y pulsa RST.
                    h = v = 0.0
                    x = p.distancia_base_m
                    fase, t_suelo_desde = "SUELO", t
                    cansat = self._nuevo_cansat(presion_suelo_pa, encendido_hace_s=0.0, t_ahora=t)

    # ------------------------------------------------- firmware del CanSat
    def _nuevo_cansat(self, presion_suelo_pa: float, encendido_hace_s: float,
                      t_ahora: float = 0.0) -> dict:
        az = self.azar
        # Calibración de 0 m: promedio de 20 lecturas con ruido
        p0 = sum(presion_suelo_pa + az.gauss(0, 5) for _ in range(20)) / 20
        # Arranque: Wi-Fi, OLED, BMP, intento de LoRa (~6.4 s, ver memoria_cansat)
        arranque_ms = 6365 + az.randint(-40, 40)
        c = {
            "p0": p0,
            "t_boot": t_ahora - encendido_hace_s - arranque_ms / 1000,  # millis()=0
            "seq": 0,
            "estado": "ESPERA",
            "alt_f": 0.0,
            "alt_max": 0.0,
            "armado": False,
            "servo": False,
            "t_ult_muestra": None,
            "t_ult_hist": None,
            "t_ult_tx": None,
            "t_ult_lora": None,
            "congelado_hasta": -1.0,
            "hist": [],
            "t_descenso": None,
            "t_aterrizaje": None,
            "vivo": True,
            "t_fin": None,
            "jitter_ms": az.choice([0, 0, 1, 6, 8]),  # cada placa/bucle deriva distinto
            "temp": 0.0,
            "pres_pa": p0,
        }
        # Si ya estaba encendido, avanza su reloj y contadores en silencio.
        if encendido_hace_s > 0:
            ms_encendido = encendido_hace_s * 1000
            c["seq"] = int(ms_encendido / (INTERVALO_TX_MS + c["jitter_ms"] + 33))
            c["t_ult_lora"] = t_ahora - az.uniform(0, 29)
        else:
            c["t_ult_lora"] = t_ahora
        c["t_ult_tx"] = t_ahora - az.uniform(0, 0.5)
        return c

    def _paso_cansat(self, c: dict, t: float, h: float, presion_suelo_pa: float,
                     temp_sensor: float) -> str | None:
        """Un paso de 10 ms del loop() del firmware. Devuelve la trama si transmite."""
        if not c["vivo"] or t < c["congelado_hasta"]:
            return None
        az = self.azar
        millis = round((t - c["t_boot"]) * 1000)

        if c["t_ult_muestra"] is None or t - c["t_ult_muestra"] >= 0.1:
            c["t_ult_muestra"] = t
            # BMP180: presión con ruido y resolución de 1 Pa
            pres = round(self._presion_real_pa(h, presion_suelo_pa) + az.gauss(0, 5.0))
            alt = 44330.0 * (1.0 - (pres / c["p0"]) ** 0.1903)
            c["pres_pa"] = pres
            c["temp"] = round(temp_sensor * 10) / 10  # BMP180: 0.1 °C
            c["alt_f"] = c["alt_f"] * 0.7 + alt * 0.3
            self._actualizar_estado(c, t)

        if c["t_ult_hist"] is None or t - c["t_ult_hist"] >= 0.25:
            c["t_ult_hist"] = t
            c["hist"].append(c["alt_f"])
            del c["hist"][:-N_HIST]

        trama = None
        if t - c["t_ult_tx"] >= (INTERVALO_TX_MS + c["jitter_ms"]) / 1000:
            c["t_ult_tx"] = t
            trama = self._trama(c, millis)
            # LoRa dañada: en el suelo reintenta cada 30 s y el programa se congela
            # ~0.5 s más: el siguiente paquete sale ~1000-1020 ms después (real).
            if (c["estado"] == "ESPERA" and not c["armado"]
                    and t - c["t_ult_lora"] >= REINTENTO_LORA_MS / 1000):
                c["t_ult_lora"] = t
                c["congelado_hasta"] = t + (CONGELA_LORA_MS - INTERVALO_TX_MS) / 1000 \
                    + az.uniform(-0.02, 0.0)

        if (c["estado"] == "ATERRIZADO"
                and t - c["t_aterrizaje"] >= TX_TRAS_ATERRIZAR_MS / 1000):
            trama = self._trama(c, millis)  # último paquete
            c["vivo"], c["t_fin"] = False, t
        return trama

    def _trama(self, c: dict, millis: int) -> str:
        s = (f"{c['seq']},{millis},{c['alt_f']:.2f},{c['temp']:.2f},"
             f"{c['pres_pa'] / 100:.2f},{c['estado']}")
        c["seq"] += 1
        return s

    def _actualizar_estado(self, c: dict, t: float) -> None:
        alt = c["alt_f"]
        if alt > c["alt_max"]:
            c["alt_max"] = alt
        if c["alt_max"] > ALT_ARMADO_M:
            c["armado"] = True
        estado = c["estado"]
        if estado == "ESPERA":
            if c["armado"] and alt < c["alt_max"] - MARGEN_CAIDA_M:
                c["estado"], c["t_descenso"] = "CAIDA", t
            return
        if estado == "CAIDA" and alt <= self.p.altitud_separacion_m:
            c["estado"], c["servo"] = "SEPARACION", True
        if c["estado"] in ("CAIDA", "SEPARACION"):
            hist = c["hist"]
            quieto = len(hist) == N_HIST and max(hist) - min(hist) < VARIACION_SUELO_M
            if t - c["t_descenso"] > MIN_DESCENSO_MS / 1000 and quieto:
                c["servo"] = True
                c["estado"], c["t_aterrizaje"] = "ATERRIZADO", t


async def ejecutar_en_servidor(
    simulador: SimuladorRealista,
    al_recibir_linea: Callable[[str], None],
) -> None:
    """Entrega las líneas al servidor en tiempo real, como si llegaran por USB."""
    inicio = time.monotonic()
    for t_evento, linea in simulador.eventos():
        espera = inicio + t_evento - time.monotonic()
        if espera > 0:
            await asyncio.sleep(espera)
        al_recibir_linea(linea)
