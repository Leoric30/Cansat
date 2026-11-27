#!/usr/bin/env python3
"""Descarga los vuelos guardados en la memoria interna del CanSat.

Uso (con el CanSat conectado por USB y SIN miniterm abierto):

    cd ~/Documents/Cansat
    base_terrestre/.venv/bin/python herramientas/descargar_memoria.py
    base_terrestre/.venv/bin/python herramientas/descargar_memoria.py /dev/ttyUSB0

Si no le das el puerto, usa el único /dev/ttyUSB* conectado. Los archivos se
guardan en base_terrestre/datos/memoria_cansat/ (no borra nada del CanSat).
"""

from __future__ import annotations

import glob
import sys
import time
from pathlib import Path

import serial

DESTINO = Path(__file__).resolve().parent.parent / "base_terrestre" / "datos" / "memoria_cansat"


def elegir_puerto() -> str:
    if len(sys.argv) > 1:
        return sys.argv[1]
    puertos = sorted(glob.glob("/dev/ttyUSB*") + glob.glob("/dev/ttyACM*"))
    if len(puertos) != 1:
        sys.exit(f"Conecta solo el CanSat o indica el puerto. Encontrados: {puertos or 'ninguno'}")
    return puertos[0]


def esperar_bloque(s: serial.Serial, inicio: str, limite_s: float = 15) -> tuple[str, list[str]]:
    """Lee hasta encontrar `inicio` y devuelve (encabezado, líneas hasta <<<FIN)."""
    fin = time.time() + limite_s
    encabezado = None
    lineas: list[str] = []
    while time.time() < fin:
        crudo = s.readline()
        if not crudo:
            continue
        linea = crudo.decode(errors="replace").rstrip("\r\n")
        if encabezado is None:
            if linea.startswith(inicio):
                encabezado = linea
                fin = time.time() + 120          # el archivo puede tardar en llegar
            elif linea.startswith("NO EXISTE") or linea == "MEMORIA NO DISPONIBLE":
                sys.exit(f"El CanSat respondió: {linea}")
            continue
        if linea == "<<<FIN":
            return encabezado, lineas
        lineas.append(linea)
    sys.exit(f"El CanSat no respondió a tiempo (esperaba {inicio}). ¿Está encendido y con el programa nuevo?")


def main() -> None:
    puerto = elegir_puerto()
    print(f"Conectando a {puerto}...")
    s = serial.Serial(puerto, 115200, timeout=0.5)
    time.sleep(0.5)
    s.reset_input_buffer()

    s.write(b"lista\n")
    _, lineas = esperar_bloque(s, ">>>LISTA")
    archivos = []
    for l in lineas:
        partes = l.split()
        if partes[:1] == ["ARCHIVO"] and len(partes) >= 3:
            archivos.append((partes[1].lstrip("/"), int(partes[2])))
        elif l.startswith("LIBRE"):
            print("Memoria del CanSat:", l)
    if not archivos:
        print("No hay vuelos guardados en el CanSat.")
        return

    DESTINO.mkdir(parents=True, exist_ok=True)
    for nombre, tam in archivos:
        n = int(nombre.split("_")[1].split(".")[0])
        s.reset_input_buffer()
        s.write(f"leer {n}\n".encode())
        _, contenido = esperar_bloque(s, ">>>ARCHIVO")
        ruta = DESTINO / nombre
        ruta.write_text("\n".join(contenido) + "\n", encoding="utf-8")
        datos = sum(1 for l in contenido if l and not l.startswith("#"))
        print(f"  {nombre:16} {tam:>7} bytes  {datos:>5} paquetes  -> {ruta}")
    print(f"Listo: {len(archivos)} archivo(s) en {DESTINO}")


if __name__ == "__main__":
    main()
