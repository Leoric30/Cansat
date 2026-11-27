#!/usr/bin/env python3
"""Prueba de alcance del enlace CanSat -> base terrestre.

Lee en vivo lo que el dashboard va guardando (datos/cansat.db), así que el
dashboard DEBE estar corriendo. Cada 2 s muestra la señal (RSSI) y el % de
paquetes que están llegando.

Uso:
    cd ~/Documents/Cansat
    base_terrestre/.venv/bin/python herramientas/prueba_alcance.py

En cada punto de la prueba quédate QUIETO, espera unos 20 s, escribe la
distancia en metros y presiona ENTER. Se guarda un renglón con el promedio de los
últimos 20 s. Ctrl + C termina e imprime el resumen. El resultado queda en
base_terrestre/datos/prueba_alcance_<fecha>.csv
"""

from __future__ import annotations

import csv
import sqlite3
import sys
import queue
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent / "base_terrestre"
DB = RAIZ / "datos" / "cansat.db"
PAQUETES_POR_SEGUNDO = 2.0        # el CanSat manda uno cada 0.5 s
VENTANA_VIVO_S = 10
VENTANA_PUNTO_S = 20

VERDE, AMARILLO, ROJO, NORMAL = "\033[32m", "\033[33m", "\033[31m", "\033[0m"


def conectar() -> sqlite3.Connection:
    if not DB.exists():
        sys.exit(f"No existe {DB}. ¿Arrancaste el dashboard?")
    return sqlite3.connect(f"file:{DB}?mode=ro", uri=True)


def vuelo_actual(c: sqlite3.Connection) -> int:
    fila = c.execute("SELECT MAX(id) FROM vuelos").fetchone()
    if not fila or fila[0] is None:
        sys.exit("El dashboard todavía no ha creado un vuelo. Arráncalo primero.")
    return fila[0]


def estadisticas(c: sqlite3.Connection, vuelo: int, ventana_s: int) -> dict:
    desde = (datetime.now(timezone.utc) - timedelta(seconds=ventana_s)).isoformat(timespec="milliseconds")
    filas = c.execute(
        "SELECT rssi, seq FROM telemetria WHERE vuelo_id = ? AND recibido_utc >= ?",
        (vuelo, desde),
    ).fetchall()
    rssis = [r[0] for r in filas if r[0] is not None]
    seqs = [r[1] for r in filas]
    # Los que el CanSat mandó = rango de números de secuencia (huecos = perdidos).
    # Si casi no llegó nada, se compara contra el ritmo normal de envío.
    esperados = ventana_s * PAQUETES_POR_SEGUNDO
    if len(seqs) >= 4 and 0 < max(seqs) - min(seqs) + 1 <= esperados * 1.5:
        esperados = max(seqs) - min(seqs) + 1
    return {
        "recibidos": len(filas),
        "pct": min(100.0, 100.0 * len(filas) / esperados),
        "rssi_prom": sum(rssis) / len(rssis) if rssis else None,
        "rssi_min": min(rssis) if rssis else None,
    }


def calificar(pct: float, rssi: float | None) -> tuple[str, str]:
    if pct >= 90 and rssi is not None and rssi > -85:
        return VERDE, "BUENA"
    if pct >= 50:
        return AMARILLO, "DÉBIL"
    return ROJO, "PERDIDA" if pct < 5 else "MALA"


def main() -> None:
    c = conectar()
    vuelo = vuelo_actual(c)
    salida = RAIZ / "datos" / f"prueba_alcance_{datetime.now():%Y%m%d_%H%M%S}.csv"
    puntos: list[dict] = []
    lineas: queue.Queue[str] = queue.Queue()

    def leer_teclado() -> None:
        while True:
            try:
                lineas.put(input())
            except EOFError:
                return

    threading.Thread(target=leer_teclado, daemon=True).start()

    print(f"Prueba de alcance (vuelo {vuelo} del dashboard). Escribe la distancia (m) + ENTER = marcar punto, Ctrl+C = terminar.\n")
    try:
        while True:
            try:
                texto = lineas.get_nowait().strip()
            except queue.Empty:
                texto = None
            if texto is not None:
                est = estadisticas(c, vuelo, VENTANA_PUNTO_S)
                if texto:
                    try:
                        dist = float(texto.replace(",", "."))
                    except ValueError:
                        print("  No es un número, no se guardó.")
                        continue
                    _, cal = calificar(est["pct"], est["rssi_prom"])
                    punto = {"distancia_m": dist, "hora": f"{datetime.now():%H:%M:%S}",
                             "pct_recibidos": round(est["pct"], 1),
                             "rssi_prom_dbm": None if est["rssi_prom"] is None else round(est["rssi_prom"], 1),
                             "rssi_min_dbm": est["rssi_min"], "calificacion": cal}
                    puntos.append(punto)
                    with salida.open("w", newline="", encoding="utf-8") as f:
                        w = csv.DictWriter(f, fieldnames=list(punto))
                        w.writeheader()
                        w.writerows(puntos)
                    print(f"  Guardado: {dist:.0f} m -> {punto['pct_recibidos']}% recibidos, "
                          f"RSSI {punto['rssi_prom_dbm']} dBm ({cal})\n")
                continue

            est = estadisticas(c, vuelo, VENTANA_VIVO_S)
            color, cal = calificar(est["pct"], est["rssi_prom"])
            rssi = "  -- " if est["rssi_prom"] is None else f"{est['rssi_prom']:5.0f}"
            barra = "#" * int(est["pct"] / 5)
            alerta = "\a" if cal == "PERDIDA" else ""
            print(f"{datetime.now():%H:%M:%S}  RSSI {rssi} dBm  recibidos {est['pct']:5.1f}%  "
                  f"{color}{barra:<20} {cal}{NORMAL}{alerta}")
            time.sleep(2)
    except KeyboardInterrupt:
        pass

    print("\n\nRESUMEN")
    if not puntos:
        print("  No marcaste ningún punto.")
        return
    print(f"  {'Distancia':>10}  {'Recibidos':>9}  {'RSSI prom':>9}  {'RSSI min':>8}  Calificación")
    for p in sorted(puntos, key=lambda p: p["distancia_m"]):
        print(f"  {p['distancia_m']:>8.0f} m  {p['pct_recibidos']:>8.1f}%  {str(p['rssi_prom_dbm']):>9}  "
              f"{str(p['rssi_min_dbm']):>8}  {p['calificacion']}")
    buenos = [p["distancia_m"] for p in puntos if p["calificacion"] == "BUENA"]
    if buenos:
        print(f"\n  Alcance confiable medido: {max(buenos):.0f} m")
    print(f"  Guardado en {salida}")


if __name__ == "__main__":
    main()
