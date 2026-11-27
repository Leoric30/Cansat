"""Lectura del puerto serial del ESP32 receptor, con reconexión automática.

pyserial es bloqueante, así que la lectura corre en un hilo aparte. Cada línea
completa se entrega mediante el callback `al_recibir_linea(texto)`; el servidor
lo usa para meterla en su cola asyncio de forma segura entre hilos.

Si el puerto no existe, está ocupado o se desconecta el cable USB, el hilo
registra el error y reintenta con espera exponencial (2 s, 4 s, 8 s… hasta el
máximo configurado) sin tumbar el servidor.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable

import serial

log = logging.getLogger("cansat.serial")

# Una línea de telemetría mide ~60 bytes; si el buffer crece más que esto sin
# encontrar un salto de línea, es basura (baudios incorrectos, ruido) y se descarta.
LONGITUD_MAXIMA_LINEA = 1024


class LectorSerial:
    def __init__(
        self,
        puerto: str,
        baudios: int,
        al_recibir_linea: Callable[[str], None],
        al_cambiar_estado: Callable[[str], None] | None = None,
        espera_inicial_s: float = 2.0,
        espera_maxima_s: float = 10.0,
    ):
        self.puerto = puerto
        self.baudios = baudios
        self._al_recibir_linea = al_recibir_linea
        self._al_cambiar_estado = al_cambiar_estado or (lambda _estado: None)
        self._espera_inicial = espera_inicial_s
        self._espera_maxima = espera_maxima_s
        self._detener = threading.Event()
        self._hilo: threading.Thread | None = None
        self.estado = "desconectado"

    # --------------------------------------------------------------- control
    def iniciar(self) -> None:
        self._detener.clear()
        self._hilo = threading.Thread(target=self._bucle, name="lector-serial", daemon=True)
        self._hilo.start()

    def detener(self, espera_s: float = 3.0) -> None:
        self._detener.set()
        if self._hilo:
            self._hilo.join(timeout=espera_s)

    def _cambiar_estado(self, nuevo: str) -> None:
        if nuevo != self.estado:
            self.estado = nuevo
            try:
                self._al_cambiar_estado(nuevo)
            except Exception:  # un callback defectuoso no debe matar el hilo
                log.exception("Error en callback de cambio de estado")

    # ---------------------------------------------------------------- bucle
    def _bucle(self) -> None:
        espera = self._espera_inicial
        while not self._detener.is_set():
            try:
                log.info("Abriendo puerto %s a %d baudios…", self.puerto, self.baudios)
                with serial.Serial(self.puerto, self.baudios, timeout=0.5) as conexion:
                    conexion.reset_input_buffer()
                    log.info("Puerto %s conectado", self.puerto)
                    self._cambiar_estado("conectado")
                    espera = self._espera_inicial  # conexión buena: reinicia el backoff
                    self._leer_mientras_conectado(conexion)
            except (serial.SerialException, OSError, ValueError) as error:
                log.warning("Problema con el puerto %s: %s", self.puerto, error)
            except Exception:
                log.exception("Error inesperado leyendo %s", self.puerto)

            if self._detener.is_set():
                break
            self._cambiar_estado("reconectando")
            log.info("Reintentando en %.1f s…", espera)
            self._detener.wait(espera)
            espera = min(espera * 2, self._espera_maxima)

        self._cambiar_estado("desconectado")
        log.info("Lector serial detenido")

    def _leer_mientras_conectado(self, conexion: serial.Serial) -> None:
        buffer = bytearray()
        while not self._detener.is_set():
            # Lee lo que haya disponible (al menos 1 byte, o nada tras el timeout).
            bloque = conexion.read(conexion.in_waiting or 1)
            if not bloque:
                continue
            buffer.extend(bloque)

            while (posicion := buffer.find(b"\n")) != -1:
                linea_bytes = bytes(buffer[:posicion])
                del buffer[: posicion + 1]
                texto = linea_bytes.decode("utf-8", errors="replace").strip("\r\n\x00 ")
                if texto:
                    self._al_recibir_linea(texto)

            if len(buffer) > LONGITUD_MAXIMA_LINEA:
                log.warning("Se descartan %d bytes sin salto de línea (¿baudios incorrectos?)", len(buffer))
                buffer.clear()
