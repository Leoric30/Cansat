"""Almacenamiento en SQLite.

Tablas:
  vuelos      -> una fila por sesión del servidor (cada arranque = vuelo nuevo)
  telemetria  -> una fila por paquete válido recibido

Se usa una sola conexión protegida con un candado; las inserciones son tan
rápidas (~2 paquetes/s) que no hace falta nada más elaborado.
"""

from __future__ import annotations

import csv
import io
import sqlite3
import threading
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path

from app.parser import Paquete

ESQUEMA = """
CREATE TABLE IF NOT EXISTS vuelos (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    inicio_utc    TEXT    NOT NULL,
    fuente        TEXT    NOT NULL,
    archivo_crudo TEXT
);

CREATE TABLE IF NOT EXISTS telemetria (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    vuelo_id     INTEGER NOT NULL REFERENCES vuelos(id),
    recibido_utc TEXT    NOT NULL,
    seq          INTEGER NOT NULL,
    t_ms         INTEGER NOT NULL,
    alt_m        REAL    NOT NULL,
    temp_c       REAL    NOT NULL,
    presion_hpa  REAL    NOT NULL,
    estado       TEXT    NOT NULL,
    rssi         INTEGER,
    snr          REAL
);

CREATE INDEX IF NOT EXISTS idx_telemetria_vuelo ON telemetria(vuelo_id, id);
"""

COLUMNAS_TELEMETRIA = (
    "id", "vuelo_id", "recibido_utc", "seq", "t_ms",
    "alt_m", "temp_c", "presion_hpa", "estado", "rssi", "snr",
)


def ahora_utc_iso() -> str:
    """Marca de tiempo UTC en ISO 8601 con milisegundos."""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class BaseDatos:
    def __init__(self, ruta: Path):
        ruta.parent.mkdir(parents=True, exist_ok=True)
        self.ruta = ruta
        self._candado = threading.Lock()
        self._conexion = sqlite3.connect(ruta, check_same_thread=False)
        self._conexion.row_factory = sqlite3.Row
        with self._candado:
            self._conexion.execute("PRAGMA journal_mode=WAL")
            self._conexion.execute("PRAGMA synchronous=NORMAL")
            self._conexion.executescript(ESQUEMA)
            self._migrar()
            self._conexion.commit()

    def _migrar(self) -> None:
        """Agrega columnas nuevas a bases de datos creadas con versiones anteriores."""
        existentes = {f["name"] for f in self._conexion.execute("PRAGMA table_info(telemetria)")}
        if "snr" not in existentes:  # receptor ESP32: relación señal/ruido (dB)
            self._conexion.execute("ALTER TABLE telemetria ADD COLUMN snr REAL")

    def cerrar(self) -> None:
        with self._candado:
            self._conexion.close()

    # ------------------------------------------------------------------ vuelos
    def crear_vuelo(self, fuente: str, archivo_crudo: str | None = None) -> int:
        with self._candado:
            cursor = self._conexion.execute(
                "INSERT INTO vuelos (inicio_utc, fuente, archivo_crudo) VALUES (?, ?, ?)",
                (ahora_utc_iso(), fuente, archivo_crudo),
            )
            self._conexion.commit()
            return int(cursor.lastrowid)

    def actualizar_archivo_crudo(self, vuelo_id: int, archivo_crudo: str) -> None:
        with self._candado:
            self._conexion.execute(
                "UPDATE vuelos SET archivo_crudo = ? WHERE id = ?", (archivo_crudo, vuelo_id)
            )
            self._conexion.commit()

    def listar_vuelos(self) -> list[dict]:
        """Vuelos más recientes primero, con un resumen de cada uno."""
        consulta = """
            SELECT v.id, v.inicio_utc, v.fuente, v.archivo_crudo,
                   COUNT(t.id)         AS paquetes,
                   MAX(t.alt_m)        AS alt_max_m,
                   MAX(t.recibido_utc) AS ultimo_utc
            FROM vuelos v
            LEFT JOIN telemetria t ON t.vuelo_id = v.id
            GROUP BY v.id
            ORDER BY v.id DESC
        """
        with self._candado:
            return [dict(f) for f in self._conexion.execute(consulta)]

    def existe_vuelo(self, vuelo_id: int) -> bool:
        with self._candado:
            fila = self._conexion.execute("SELECT 1 FROM vuelos WHERE id = ?", (vuelo_id,)).fetchone()
            return fila is not None

    # -------------------------------------------------------------- telemetría
    def insertar_paquete(self, vuelo_id: int, paquete: Paquete, recibido_utc: str | None = None) -> dict:
        """Inserta un paquete y devuelve la fila completa (tal como se guardó)."""
        recibido = recibido_utc or ahora_utc_iso()
        with self._candado:
            cursor = self._conexion.execute(
                """INSERT INTO telemetria
                   (vuelo_id, recibido_utc, seq, t_ms, alt_m, temp_c, presion_hpa, estado, rssi, snr)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (vuelo_id, recibido, paquete.seq, paquete.t_ms, paquete.alt_m,
                 paquete.temp_c, paquete.presion_hpa, paquete.estado, paquete.rssi, paquete.snr),
            )
            self._conexion.commit()
            fila_id = int(cursor.lastrowid)
        return {"id": fila_id, "vuelo_id": vuelo_id, "recibido_utc": recibido, **paquete.a_dict()}

    def obtener_telemetria(self, vuelo_id: int, limite: int | None = None) -> list[dict]:
        """Últimos `limite` paquetes del vuelo (todos si limite es None), en orden cronológico."""
        columnas = ", ".join(COLUMNAS_TELEMETRIA)
        with self._candado:
            if limite is None:
                filas = self._conexion.execute(
                    f"SELECT {columnas} FROM telemetria WHERE vuelo_id = ? ORDER BY id", (vuelo_id,)
                ).fetchall()
            else:
                filas = self._conexion.execute(
                    f"""SELECT * FROM (
                            SELECT {columnas} FROM telemetria WHERE vuelo_id = ?
                            ORDER BY id DESC LIMIT ?
                        ) ORDER BY id""",
                    (vuelo_id, limite),
                ).fetchall()
        return [dict(f) for f in filas]

    def exportar_csv(self, vuelo_id: int) -> Iterator[str]:
        """Genera el CSV de un vuelo por bloques (encabezado incluido)."""
        buffer = io.StringIO()
        escritor = csv.writer(buffer, lineterminator="\n")
        escritor.writerow(COLUMNAS_TELEMETRIA)
        for fila in self.obtener_telemetria(vuelo_id):
            escritor.writerow([fila[c] for c in COLUMNAS_TELEMETRIA])
            if buffer.tell() > 64_000:
                yield buffer.getvalue()
                buffer.seek(0)
                buffer.truncate()
        yield buffer.getvalue()
