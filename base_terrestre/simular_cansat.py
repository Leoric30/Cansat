#!/usr/bin/env python3
"""Simulador del CanSat + receptor ESP32 + LoRa, para probar la base terrestre sin hardware.

Genera líneas idénticas a las del receptor:
    seq,t_ms,alt_m,temp_c,presion_hpa,estado,RSSI=-XX,SNR=Y.Y

Modos de salida:
  pty     (Linux/macOS) Crea un puerto serial virtual y muestra su ruta
          (ej. /dev/pts/5). Arranca el servidor con CANSAT_PUERTO=/dev/pts/5.
          Así se prueba TODO el camino real: pyserial, reconexión, parser…
  serial  Escribe en un puerto serial existente. En Windows usa un par de
          puertos virtuales com0com (ej. COM10<->COM11): el simulador escribe
          en COM10 y el servidor lee COM11.
  stdout  Imprime las líneas en la terminal (para ver el formato).

Alternativa sin puertos: CANSAT_FUENTE=simulador inyecta los datos
directamente en la cola del servidor (ver README).

Ejemplos:
  python simular_cansat.py --modo pty
  python simular_cansat.py --modo serial --puerto COM10
  python simular_cansat.py --modo stdout --rapido 10
"""

from __future__ import annotations

import argparse
import os
import sys
import time

from app.simulador import SimuladorCanSat


def crear_salida_pty():
    """Crea un pseudo-terminal y devuelve (funcion_escribir, ruta_esclavo)."""
    import pty
    import tty

    maestro, esclavo = pty.openpty()
    tty.setraw(esclavo)  # sin eco ni conversión de saltos de línea
    os.set_blocking(maestro, False)
    ruta = os.ttyname(esclavo)
    # Se mantiene abierto el lado esclavo para que el puerto siga existiendo
    # aunque el servidor se desconecte y reconecte.

    def escribir(texto: str) -> None:
        try:
            os.write(maestro, texto.encode("utf-8"))
        except BlockingIOError:
            pass  # nadie está leyendo y el buffer se llenó: se descarta (como LoRa)

    return escribir, ruta


def crear_salida_serial(puerto: str, baudios: int):
    import serial

    conexion = serial.Serial(puerto, baudios, timeout=1, write_timeout=1)

    def escribir(texto: str) -> None:
        try:
            conexion.write(texto.encode("utf-8"))
        except serial.SerialTimeoutException:
            pass

    return escribir, puerto


def main() -> int:
    analizador = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    analizador.add_argument("--modo", choices=("pty", "serial", "stdout"), default="pty" if os.name != "nt" else "stdout")
    analizador.add_argument("--puerto", help="puerto a usar en --modo serial (ej. COM10)")
    analizador.add_argument("--baudios", type=int, default=115200)
    analizador.add_argument("--altitud", type=float, default=1000.0, help="altitud inicial en m (def. 1000)")
    analizador.add_argument("--separacion", type=float, default=100.0, help="altitud de separación en m (def. 100)")
    analizador.add_argument("--intervalo", type=float, default=0.5, help="segundos entre paquetes (def. 0.5)")
    analizador.add_argument("--rapido", type=float, default=1.0, help="factor de aceleración del tiempo real (def. 1)")
    analizador.add_argument("--perdida", type=float, default=0.02, help="probabilidad de perder un paquete (def. 0.02)")
    analizador.add_argument("--corruptas", type=float, default=0.01, help="probabilidad de línea corrupta (def. 0.01)")
    analizador.add_argument("--sin-rssi", action="store_true", help="no incluir los campos RSSI y SNR")
    analizador.add_argument("--repetir", action="store_true", help="al aterrizar, empezar otro vuelo")
    analizador.add_argument("--semilla", type=int, help="semilla aleatoria para resultados reproducibles")
    args = analizador.parse_args()

    if args.modo == "pty":
        if os.name == "nt":
            print("El modo pty no existe en Windows; usa --modo serial con com0com o CANSAT_FUENTE=simulador.")
            return 2
        escribir, ruta = crear_salida_pty()
        print(f"Puerto virtual listo: {ruta}")
        print(f"Arranca el servidor en otra terminal con:\n  CANSAT_PUERTO={ruta} uvicorn app.main:app\n")
    elif args.modo == "serial":
        if not args.puerto:
            analizador.error("--modo serial requiere --puerto")
        escribir, ruta = crear_salida_serial(args.puerto, args.baudios)
        print(f"Escribiendo en {ruta} a {args.baudios} baudios")
    else:
        def escribir(texto: str) -> None:
            sys.stdout.write(texto)
            sys.stdout.flush()

    eco = args.modo != "stdout"
    numero_vuelo = 0
    try:
        while True:
            numero_vuelo += 1
            simulador = SimuladorCanSat(
                altitud_inicial_m=args.altitud,
                altitud_separacion_m=args.separacion,
                intervalo_s=args.intervalo,
                prob_perdida=args.perdida,
                prob_corrupta=args.corruptas,
                incluir_rssi=not args.sin_rssi,
                semilla=None if args.semilla is None else args.semilla + numero_vuelo,
            )
            if eco:
                print(f"--- Vuelo simulado {numero_vuelo} ---")
            escribir("# Estacion terrena lista (SIMULADOR), esperando paquetes CS2...\r\n")
            recibidos = 0
            for n, linea in enumerate(simulador.lineas(), start=1):
                time.sleep(args.intervalo / args.rapido)
                if n % 10 == 0:  # latido del receptor (~cada 5 s)
                    escribir(f"# RX: radio OK, {recibidos} paquetes\r\n")
                if linea is not None:
                    recibidos += 1
                if linea is None:
                    if eco:
                        print("  (paquete perdido)")
                    continue
                escribir(linea + "\r\n")  # el ESP32 usa Serial.println -> \r\n
                if eco:
                    print(f"  {linea}")
            if not args.repetir:
                break
            time.sleep(5 / args.rapido)
        if eco:
            print("Vuelo terminado. Ctrl+C para cerrar el puerto virtual.")
            if args.modo == "pty":
                while True:
                    time.sleep(1)
    except KeyboardInterrupt:
        print("\nSimulador detenido.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
