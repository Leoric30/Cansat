"""Pruebas de la capa SQLite."""

import csv
import io

import pytest

from app.db import COLUMNAS_TELEMETRIA, BaseDatos
from app.parser import parsear_linea


@pytest.fixture
def bd(tmp_path):
    base = BaseDatos(tmp_path / "prueba.db")
    yield base
    base.cerrar()


def _paquete(seq, alt=100.0, estado="CAIDA", rssi=-80):
    return parsear_linea(f"{seq},{seq * 500},{alt:.2f},20.00,1000.00,{estado},RSSI={rssi}")


def test_crea_vuelos_con_ids_distintos(bd):
    v1 = bd.crear_vuelo("serial")
    v2 = bd.crear_vuelo("simulador")
    assert v2 > v1
    assert bd.existe_vuelo(v1) and not bd.existe_vuelo(9999)


def test_insertar_y_consultar(bd):
    vuelo = bd.crear_vuelo("serial")
    fila = bd.insertar_paquete(vuelo, _paquete(1, alt=950.5))
    assert fila["vuelo_id"] == vuelo and fila["alt_m"] == 950.5 and fila["rssi"] == -80
    assert set(fila) == set(COLUMNAS_TELEMETRIA)

    datos = bd.obtener_telemetria(vuelo)
    assert len(datos) == 1 and datos[0]["seq"] == 1


def test_limite_devuelve_los_ultimos_en_orden(bd):
    vuelo = bd.crear_vuelo("serial")
    for i in range(10):
        bd.insertar_paquete(vuelo, _paquete(i))
    ultimos = bd.obtener_telemetria(vuelo, limite=3)
    assert [f["seq"] for f in ultimos] == [7, 8, 9]


def test_vuelos_aislados(bd):
    v1, v2 = bd.crear_vuelo("serial"), bd.crear_vuelo("serial")
    bd.insertar_paquete(v1, _paquete(1))
    bd.insertar_paquete(v2, _paquete(1))
    bd.insertar_paquete(v2, _paquete(2))
    assert len(bd.obtener_telemetria(v1)) == 1
    assert len(bd.obtener_telemetria(v2)) == 2


def test_listar_vuelos_con_resumen(bd):
    v1 = bd.crear_vuelo("serial")
    v2 = bd.crear_vuelo("simulador")
    bd.insertar_paquete(v1, _paquete(1, alt=300))
    bd.insertar_paquete(v1, _paquete(2, alt=800))
    vuelos = bd.listar_vuelos()
    assert [v["id"] for v in vuelos] == [v2, v1]  # más reciente primero
    resumen_v1 = vuelos[1]
    assert resumen_v1["paquetes"] == 2 and resumen_v1["alt_max_m"] == 800
    assert vuelos[0]["paquetes"] == 0


def test_rssi_nulo(bd):
    vuelo = bd.crear_vuelo("serial")
    bd.insertar_paquete(vuelo, parsear_linea("1,0,10,20,1000,CAIDA"))
    assert bd.obtener_telemetria(vuelo)[0]["rssi"] is None


def test_snr_se_guarda(bd):
    vuelo = bd.crear_vuelo("serial")
    bd.insertar_paquete(vuelo, parsear_linea("1,0,10,20,1000,CAIDA,RSSI=-80,SNR=7.5"))
    assert bd.obtener_telemetria(vuelo)[0]["snr"] == 7.5


def test_migra_bd_antigua_sin_snr(tmp_path):
    import sqlite3
    ruta = tmp_path / "antigua.db"
    con = sqlite3.connect(ruta)
    con.executescript("""
        CREATE TABLE vuelos (id INTEGER PRIMARY KEY AUTOINCREMENT, inicio_utc TEXT NOT NULL,
                             fuente TEXT NOT NULL, archivo_crudo TEXT);
        CREATE TABLE telemetria (id INTEGER PRIMARY KEY AUTOINCREMENT, vuelo_id INTEGER NOT NULL,
            recibido_utc TEXT NOT NULL, seq INTEGER NOT NULL, t_ms INTEGER NOT NULL, alt_m REAL NOT NULL,
            temp_c REAL NOT NULL, presion_hpa REAL NOT NULL, estado TEXT NOT NULL, rssi INTEGER);
        INSERT INTO vuelos (inicio_utc, fuente) VALUES ('2026-11-23T00:00:00Z', 'serial');
        INSERT INTO telemetria (vuelo_id, recibido_utc, seq, t_ms, alt_m, temp_c, presion_hpa, estado, rssi)
            VALUES (1, '2026-11-23T00:00:01Z', 0, 0, 5.0, 20.0, 1000.0, 'ESPERA', -60);
    """)
    con.commit(); con.close()
    bd = BaseDatos(ruta)
    viejo = bd.obtener_telemetria(1)[0]
    assert viejo["rssi"] == -60 and viejo["snr"] is None
    bd.insertar_paquete(1, parsear_linea("1,500,6,20,1000,ESPERA,RSSI=-61,SNR=9"))
    assert bd.obtener_telemetria(1)[-1]["snr"] == 9.0
    bd.cerrar()


def test_exportar_csv(bd):
    vuelo = bd.crear_vuelo("serial")
    for i in range(5):
        bd.insertar_paquete(vuelo, _paquete(i, alt=1000 - i))
    texto = "".join(bd.exportar_csv(vuelo))
    filas = list(csv.reader(io.StringIO(texto)))
    assert filas[0] == list(COLUMNAS_TELEMETRIA)
    assert len(filas) == 6
    assert filas[-1][COLUMNAS_TELEMETRIA.index("alt_m")] == "996.0"


def test_persistencia_entre_conexiones(tmp_path):
    ruta = tmp_path / "persistente.db"
    bd1 = BaseDatos(ruta)
    vuelo = bd1.crear_vuelo("serial")
    bd1.insertar_paquete(vuelo, _paquete(1))
    bd1.cerrar()
    bd2 = BaseDatos(ruta)
    assert len(bd2.obtener_telemetria(vuelo)) == 1
    bd2.cerrar()
