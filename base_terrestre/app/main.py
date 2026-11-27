"""Servidor de la base terrestre CanSat (FastAPI).

Flujo de datos:

    ESP32+LoRa receptor --USB--> LectorSerial (hilo) ─┐
                                                      ├─> cola asyncio ─> procesar_linea()
    Simulador interno (tarea async) ──────────────────┘    ├─ respaldo .txt (línea cruda)
                                                           ├─ "# ..." → mensaje del receptor
                                                           ├─ parser → SQLite
                                                           └─ WebSocket → dashboards

Ejecutar:  uvicorn app.main:app --host 0.0.0.0 --port 8000
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import TextIO

from fastapi import FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.config import Configuracion, cargar_configuracion
from app.db import BaseDatos, ahora_utc_iso
from app.parser import es_mensaje_receptor, intentar_parsear
from app.serial_reader import LectorSerial
from app.simulador import SimuladorCanSat, ejecutar_en_servidor
from app import simulador_realista

log = logging.getLogger("cansat")
DIRECTORIO_ESTATICO = Path(__file__).resolve().parent / "static"


def configurar_logging(ruta_log: Path) -> None:
    """Log a consola y a archivo rotativo en datos/ (se configura una sola vez)."""
    raiz = logging.getLogger("cansat")
    if raiz.handlers:
        return
    ruta_log.parent.mkdir(parents=True, exist_ok=True)
    formato = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    archivo = RotatingFileHandler(ruta_log, maxBytes=2_000_000, backupCount=3, encoding="utf-8")
    archivo.setFormatter(formato)
    consola = logging.StreamHandler()
    consola.setFormatter(formato)
    raiz.addHandler(archivo)
    raiz.addHandler(consola)
    raiz.setLevel(logging.INFO)


class Estacion:
    """Estado vivo de la sesión: vuelo actual, clientes conectados y métricas."""

    def __init__(self, config: Configuracion):
        self.config = config
        self.bd: BaseDatos | None = None
        self.vuelo_id: int | None = None
        self.respaldo: TextIO | None = None
        self.ruta_respaldo: Path | None = None
        self.cola: asyncio.Queue[tuple[str, str]] = asyncio.Queue()
        self.clientes: set[WebSocket] = set()
        self.lector: LectorSerial | None = None
        self.estado_fuente = config.fuente if config.fuente != "serial" else "desconectado"
        self._tareas: list[asyncio.Task] = []
        self._bucle: asyncio.AbstractEventLoop | None = None

        # Métricas
        self.ultimo_paquete: dict | None = None
        self.momento_ultimo: float | None = None  # time.monotonic()
        self.tiempos_recientes: deque[float] = deque()
        self.paquetes_validos = 0
        self.lineas_invalidas = 0
        self.alt_max_m: float | None = None
        # Mensajes "# ..." del receptor (arranque, errores de radio, latido)
        self.receptor_mensaje: str | None = None
        self.receptor_recibido_utc: str | None = None
        self.momento_receptor: float | None = None
        self.mensajes_receptor = 0
        # Cuenta regresiva / lanzamiento (marcado a mano desde el dashboard).
        # Es SOLO informativo para la base: el CanSat no recibe nada y decide
        # sus fases (y el servo) por su cuenta con el barómetro.
        self.cuenta_t0: float | None = None          # time.monotonic() de T-0
        self.cuenta_objetivo_utc: str | None = None
        self.lanzamiento_utc: str | None = None
        self.momento_lanzamiento: float | None = None  # time.monotonic()
        self.eventos_base: list[dict] = []
        self._tarea_cuenta: asyncio.Task | None = None

    # ------------------------------------------------------------ ciclo de vida
    async def iniciar(self) -> None:
        cfg = self.config
        self._bucle = asyncio.get_running_loop()
        cfg.directorio_datos.mkdir(parents=True, exist_ok=True)
        self.bd = BaseDatos(cfg.ruta_db)
        self.vuelo_id = self.bd.crear_vuelo(cfg.fuente)

        sello = datetime.now().strftime("%Y%m%d_%H%M%S")
        self.ruta_respaldo = cfg.directorio_datos / f"vuelo_{self.vuelo_id:04d}_{sello}.txt"
        self.respaldo = self.ruta_respaldo.open("a", encoding="utf-8", newline="\n")
        self.respaldo.write(f"# Vuelo {self.vuelo_id} — fuente={cfg.fuente} puerto={cfg.puerto}\n")
        self.respaldo.write("# formato: recibido_utc<TAB>linea_cruda\n")
        self.respaldo.flush()
        self.bd.actualizar_archivo_crudo(self.vuelo_id, self.ruta_respaldo.name)
        log.info("Vuelo %d iniciado (fuente=%s). Respaldo: %s", self.vuelo_id, cfg.fuente, self.ruta_respaldo)

        self._tareas.append(asyncio.create_task(self._procesar_cola(), name="procesar-cola"))
        self._tareas.append(asyncio.create_task(self._difundir_estado(), name="difundir-estado"))

        if cfg.fuente == "serial":
            self.lector = LectorSerial(
                cfg.puerto, cfg.baudios,
                al_recibir_linea=self.recibir_linea_desde_hilo,
                al_cambiar_estado=self._estado_desde_hilo,
                espera_inicial_s=cfg.espera_reconexion_s,
                espera_maxima_s=cfg.espera_reconexion_max_s,
            )
            self.lector.iniciar()
        elif cfg.fuente == "simulador" and cfg.sim_modelo == "realista":
            # Receptor virtual: "conectado" desde el arranque, igual que el ESP32 real.
            self.estado_fuente = "receptor virtual"
            simulador = simulador_realista.SimuladorRealista(
                simulador_realista.ParametrosVuelo(
                    apogeo_m=cfg.sim_altitud_inicial_m,
                    altitud_separacion_m=cfg.altitud_separacion_m,
                ),
                espera_lanzamiento_s=cfg.sim_espera_lanzamiento_s,
                debe_lanzar=self._sim_debe_lanzar,
                repetir=cfg.sim_repetir,
                semilla=cfg.sim_semilla,
            )
            self._tareas.append(asyncio.create_task(
                simulador_realista.ejecutar_en_servidor(simulador, self.recibir_linea),
                name="simulador"))
        elif cfg.fuente == "simulador":
            simulador = SimuladorCanSat(
                altitud_inicial_m=cfg.sim_altitud_inicial_m,
                intervalo_s=cfg.sim_intervalo_s,
                altitud_separacion_m=cfg.altitud_separacion_m,
                semilla=cfg.sim_semilla,
            )
            self._tareas.append(asyncio.create_task(
                ejecutar_en_servidor(simulador, self.recibir_linea), name="simulador"))

    def _sim_debe_lanzar(self) -> bool | None:
        """Conecta el simulador con la cuenta regresiva del dashboard.

        True = lanzamiento marcado; False = cuenta en curso (esperar T-0);
        None = nada marcado (el simulador usa su espera automática).
        """
        fase = self.fase_lanzamiento()
        if fase == "lanzado":
            return True
        return False if fase == "cuenta" else None

    async def detener(self) -> None:
        if self._tarea_cuenta:
            self._tarea_cuenta.cancel()
        if self.lector:
            await asyncio.to_thread(self.lector.detener)
        for tarea in self._tareas:
            tarea.cancel()
        for tarea in self._tareas:
            with suppress(asyncio.CancelledError, Exception):
                await tarea
        for cliente in list(self.clientes):
            with suppress(Exception):
                await cliente.close()
        if self.respaldo:
            self.respaldo.close()
        if self.bd:
            self._guardar_csv()
            self.bd.cerrar()
        log.info("Estación detenida")

    def _guardar_csv(self) -> None:
        """Al cerrar el servidor deja una copia CSV del vuelo junto al respaldo .txt."""
        if not self.paquetes_validos or self.ruta_respaldo is None:
            return
        ruta = self.ruta_respaldo.with_suffix(".csv")
        try:
            with ruta.open("w", encoding="utf-8", newline="") as archivo:
                for bloque in self.bd.exportar_csv(self.vuelo_id):
                    archivo.write(bloque)
            log.info("CSV del vuelo %d guardado en %s", self.vuelo_id, ruta)
        except OSError:
            log.exception("No se pudo guardar el CSV del vuelo")

    # ------------------------------------------------------------- entrada
    def recibir_linea(self, linea: str) -> None:
        """Encola una línea cruda (llamar desde el hilo del bucle asyncio)."""
        self.cola.put_nowait((ahora_utc_iso(), linea))

    def recibir_linea_desde_hilo(self, linea: str) -> None:
        """Encola una línea desde el hilo del lector serial."""
        if self._bucle and not self._bucle.is_closed():
            self._bucle.call_soon_threadsafe(self.recibir_linea, linea)

    def _estado_desde_hilo(self, estado: str) -> None:
        def aplicar():
            self.estado_fuente = estado
        if self._bucle and not self._bucle.is_closed():
            self._bucle.call_soon_threadsafe(aplicar)

    # ---------------------------------------------------------- procesamiento
    async def _procesar_cola(self) -> None:
        while True:
            recibido_utc, linea = await self.cola.get()
            try:
                await self.procesar_linea(linea, recibido_utc)
            except Exception:
                log.exception("Error procesando línea %r", linea)

    async def procesar_linea(self, linea: str, recibido_utc: str | None = None) -> dict | None:
        """Respalda, valida, guarda y difunde una línea. Devuelve la fila guardada o None."""
        recibido_utc = recibido_utc or ahora_utc_iso()

        # 1) Respaldo crudo SIEMPRE, incluso si la línea está corrupta.
        if self.respaldo:
            try:
                self.respaldo.write(f"{recibido_utc}\t{linea}\n")
                self.respaldo.flush()
            except OSError:
                log.exception("No se pudo escribir el respaldo crudo")

        # 2) Mensajes de estado del receptor: no son telemetría ni errores.
        if es_mensaje_receptor(linea):
            await self._procesar_mensaje_receptor(linea, recibido_utc)
            return None

        # 3) Validación
        paquete, error = intentar_parsear(linea)
        if paquete is None:
            self.lineas_invalidas += 1
            log.warning("Línea descartada (%s): %r", error, linea[:120])
            return None

        # 4) Guardado y métricas
        fila = self.bd.insertar_paquete(self.vuelo_id, paquete, recibido_utc)
        ahora = time.monotonic()
        self.ultimo_paquete = fila
        self.momento_ultimo = ahora
        self.tiempos_recientes.append(ahora)
        self.paquetes_validos += 1
        if self.alt_max_m is None or paquete.alt_m > self.alt_max_m:
            self.alt_max_m = paquete.alt_m

        # 5) Difusión en vivo
        await self.difundir({"tipo": "paquete", "datos": fila})
        return fila

    async def _procesar_mensaje_receptor(self, linea: str, recibido_utc: str) -> None:
        texto = linea.strip().lstrip("\ufeff#").strip()[:200]
        self.receptor_mensaje = texto
        self.receptor_recibido_utc = recibido_utc
        self.momento_receptor = time.monotonic()
        self.mensajes_receptor += 1
        es_latido = texto.startswith("RX:")
        if "ERROR" in texto.upper():
            log.warning("Receptor: %s", texto)
        elif not es_latido:
            log.info("Receptor: %s", texto)
        await self.difundir({"tipo": "receptor", "datos": {
            "texto": texto, "recibido_utc": recibido_utc, "latido": es_latido,
        }})

    # --------------------------------------------------- cuenta regresiva
    def fase_lanzamiento(self) -> str:
        if self.lanzamiento_utc:
            return "lanzado"
        if self.cuenta_t0 is not None:
            return "cuenta"
        return "inactivo"

    async def _evento_base(self, texto: str, tipo: str = "lanz") -> None:
        """Registra un evento de la base en memoria, en el log y en el respaldo crudo."""
        utc = ahora_utc_iso()
        self.eventos_base.append({"utc": utc, "texto": texto, "tipo": tipo})
        del self.eventos_base[:-30]
        log.info("Base: %s", texto)
        if self.respaldo:
            try:
                self.respaldo.write(f"{utc}\t# BASE: {texto}\n")
                self.respaldo.flush()
            except OSError:
                log.exception("No se pudo escribir el respaldo crudo")
        await self.difundir({"tipo": "estado", "datos": self.calcular_estado()})

    async def iniciar_cuenta(self, segundos: int) -> None:
        if self.fase_lanzamiento() != "inactivo":
            raise ValueError("Ya hay una cuenta o un lanzamiento marcado; cancela o reinicia primero")
        self.cuenta_t0 = time.monotonic() + segundos
        self.cuenta_objetivo_utc = datetime.fromtimestamp(
            time.time() + segundos, tz=timezone.utc).isoformat(timespec="milliseconds")
        self._tarea_cuenta = asyncio.create_task(self._esperar_t0(segundos), name="cuenta-regresiva")
        await self._evento_base(f"Cuenta regresiva iniciada: T-{segundos} s")

    async def _esperar_t0(self, segundos: float) -> None:
        await asyncio.sleep(segundos)
        self._tarea_cuenta = None
        await self.marcar_lanzamiento("fin de la cuenta regresiva")

    async def cancelar_cuenta(self) -> None:
        if self.fase_lanzamiento() != "cuenta":
            raise ValueError("No hay una cuenta regresiva en curso")
        restantes = max(0.0, self.cuenta_t0 - time.monotonic())
        self._cancelar_tarea_cuenta()
        self.cuenta_t0 = self.cuenta_objetivo_utc = None
        await self._evento_base(f"Cuenta regresiva CANCELADA en T-{restantes:.0f} s", "alerta")

    async def marcar_lanzamiento(self, motivo: str = "marcado a mano") -> None:
        if self.lanzamiento_utc:
            raise ValueError("El lanzamiento ya está marcado")
        self._cancelar_tarea_cuenta()
        self.cuenta_t0 = self.cuenta_objetivo_utc = None
        self.lanzamiento_utc = ahora_utc_iso()
        self.momento_lanzamiento = time.monotonic()
        alt = self.ultimo_paquete["alt_m"] if self.ultimo_paquete else None
        extra = f", altitud {alt:.1f} m" if alt is not None else ", sin datos del CanSat"
        await self._evento_base(f"LANZAMIENTO ({motivo}{extra})")

    async def reiniciar_lanzamiento(self) -> None:
        self._cancelar_tarea_cuenta()
        self.cuenta_t0 = self.cuenta_objetivo_utc = None
        self.lanzamiento_utc = None
        self.momento_lanzamiento = None
        await self._evento_base("Cuenta y lanzamiento reiniciados", "alerta")

    def _cancelar_tarea_cuenta(self) -> None:
        tarea, self._tarea_cuenta = self._tarea_cuenta, None
        if tarea and tarea is not asyncio.current_task():
            tarea.cancel()

    def estado_lanzamiento(self) -> dict:
        ahora = time.monotonic()
        return {
            "fase": self.fase_lanzamiento(),
            "segundos_restantes": None if self.cuenta_t0 is None else round(max(0.0, self.cuenta_t0 - ahora), 3),
            "objetivo_utc": self.cuenta_objetivo_utc,
            "lanzamiento_utc": self.lanzamiento_utc,
            "segundos_desde_lanzamiento": None if self.momento_lanzamiento is None
            else round(ahora - self.momento_lanzamiento, 3),
            "eventos": self.eventos_base,
        }

    # -------------------------------------------------------------- estado
    def calcular_estado(self) -> dict:
        ahora = time.monotonic()
        ventana = self.config.ventana_tasa_s
        while self.tiempos_recientes and ahora - self.tiempos_recientes[0] > ventana:
            self.tiempos_recientes.popleft()
        desde_ultimo = None if self.momento_ultimo is None else round(ahora - self.momento_ultimo, 2)
        desde_receptor = None if self.momento_receptor is None else round(ahora - self.momento_receptor, 2)
        return {
            "vuelo_id": self.vuelo_id,
            "fuente": self.config.fuente,
            "puerto": self.config.puerto if self.config.fuente == "serial" else None,
            "estado_fuente": self.estado_fuente,
            "ultimo_paquete": self.ultimo_paquete,
            "tasa_pps": round(len(self.tiempos_recientes) / ventana, 2),
            "segundos_desde_ultimo": desde_ultimo,
            "sin_senal": desde_ultimo is None or desde_ultimo > self.config.umbral_sin_senal_s,
            "umbral_sin_senal_s": self.config.umbral_sin_senal_s,
            "paquetes_validos": self.paquetes_validos,
            "lineas_invalidas": self.lineas_invalidas,
            "receptor_mensaje": self.receptor_mensaje,
            "receptor_recibido_utc": self.receptor_recibido_utc,
            "segundos_desde_receptor": desde_receptor,
            "mensajes_receptor": self.mensajes_receptor,
            "alt_max_m": self.alt_max_m,
            "altitud_separacion_m": self.config.altitud_separacion_m,
            "altitud_armado_m": self.config.altitud_armado_m,
            "margen_caida_m": self.config.margen_caida_m,
            "lanzamiento": self.estado_lanzamiento(),
            "hora_servidor_utc": ahora_utc_iso(),
        }

    async def _difundir_estado(self) -> None:
        """Envía el estado a todos los clientes cada segundo (detecta pérdida de señal)."""
        while True:
            await asyncio.sleep(1.0)
            if self.clientes:
                await self.difundir({"tipo": "estado", "datos": self.calcular_estado()})

    async def difundir(self, mensaje: dict) -> None:
        if not self.clientes:
            return
        clientes = list(self.clientes)
        resultados = await asyncio.gather(
            *(asyncio.wait_for(c.send_json(mensaje), timeout=2.0) for c in clientes),
            return_exceptions=True,
        )
        for cliente, resultado in zip(clientes, resultados):
            if isinstance(resultado, BaseException):
                self.clientes.discard(cliente)


class CuerpoCuenta(BaseModel):
    segundos: int = Field(ge=3, le=3600, description="Duración de la cuenta regresiva")


def crear_app(config: Configuracion | None = None) -> FastAPI:
    config = config or cargar_configuracion()
    configurar_logging(config.ruta_log)

    @asynccontextmanager
    async def ciclo_vida(app: FastAPI):
        estacion = Estacion(config)
        app.state.estacion = estacion
        await estacion.iniciar()
        try:
            yield
        finally:
            await estacion.detener()

    app = FastAPI(title="Base terrestre CanSat", version="1.0.0", lifespan=ciclo_vida)

    def estacion_de(app_: FastAPI) -> Estacion:
        return app_.state.estacion

    # ---------------------------------------------------------------- REST
    @app.get("/api/vuelos")
    def listar_vuelos():
        est = estacion_de(app)
        return {"vuelo_actual": est.vuelo_id, "vuelos": est.bd.listar_vuelos()}

    @app.get("/api/telemetria")
    def telemetria(
        vuelo_id: int | None = Query(None, description="Por defecto, el vuelo actual"),
        limite: int = Query(5000, ge=1, le=200_000, description="Últimos N paquetes"),
    ):
        est = estacion_de(app)
        vuelo = vuelo_id if vuelo_id is not None else est.vuelo_id
        if not est.bd.existe_vuelo(vuelo):
            raise HTTPException(404, f"No existe el vuelo {vuelo}")
        return {"vuelo_id": vuelo, "datos": est.bd.obtener_telemetria(vuelo, limite)}

    @app.get("/api/vuelos/{vuelo_id}/csv")
    def descargar_csv(vuelo_id: int):
        est = estacion_de(app)
        if not est.bd.existe_vuelo(vuelo_id):
            raise HTTPException(404, f"No existe el vuelo {vuelo_id}")
        nombre = f"cansat_vuelo_{vuelo_id:04d}.csv"
        return StreamingResponse(
            est.bd.exportar_csv(vuelo_id),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{nombre}"'},
        )

    @app.get("/api/estado")
    def estado():
        return estacion_de(app).calcular_estado()

    # ------------------------------------------- cuenta regresiva (informativa)
    async def accion_lanzamiento(accion):
        est = estacion_de(app)
        try:
            await accion(est)
        except ValueError as e:
            raise HTTPException(409, str(e)) from e
        return est.estado_lanzamiento()

    @app.post("/api/lanzamiento/cuenta")
    async def iniciar_cuenta(cuerpo: CuerpoCuenta):
        return await accion_lanzamiento(lambda est: est.iniciar_cuenta(cuerpo.segundos))

    @app.post("/api/lanzamiento/ahora")
    async def lanzar_ahora():
        return await accion_lanzamiento(lambda est: est.marcar_lanzamiento())

    @app.post("/api/lanzamiento/cancelar")
    async def cancelar_cuenta():
        return await accion_lanzamiento(lambda est: est.cancelar_cuenta())

    @app.post("/api/lanzamiento/reiniciar")
    async def reiniciar_lanzamiento():
        return await accion_lanzamiento(lambda est: est.reiniciar_lanzamiento())

    # ----------------------------------------------------------- WebSocket
    @app.websocket("/ws")
    async def websocket(ws: WebSocket):
        est = estacion_de(ws.app)
        await ws.accept()
        est.clientes.add(ws)
        try:
            await ws.send_json({"tipo": "estado", "datos": est.calcular_estado()})
            while True:
                await ws.receive_text()  # el cliente no envía nada útil; mantiene viva la conexión
        except WebSocketDisconnect:
            pass
        finally:
            est.clientes.discard(ws)

    # ------------------------------------------------- dashboard estático
    app.mount("/", StaticFiles(directory=DIRECTORIO_ESTATICO, html=True), name="estatico")
    return app


app = crear_app()
