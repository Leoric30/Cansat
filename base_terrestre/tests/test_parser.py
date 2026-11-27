"""Pruebas del parser de telemetría."""

import pytest

from app.parser import ErrorParseo, Paquete, es_mensaje_receptor, intentar_parsear, parsear_linea


def test_linea_basica_sin_rssi():
    p = parsear_linea("12,6000,987.45,22.10,900.12,CAIDA")
    assert p == Paquete(12, 6000, 987.45, 22.10, 900.12, "CAIDA", None, None)


def test_linea_con_rssi():
    p = parsear_linea("13,6500,983.10,22.08,900.55,SEPARACION,RSSI=-87")
    assert p.estado == "SEPARACION"
    assert p.rssi == -87


def test_linea_receptor_esp32_con_snr():
    p = parsear_linea("15,7500,976.00,22.01,901.30,CAIDA,RSSI=-87,SNR=9.25")
    assert p.rssi == -87 and p.snr == 9.25


@pytest.mark.parametrize("texto_snr, esperado", [("SNR=9.25", 9.25), ("snr:-7.5", -7.5), ("-12", -12.0), ("SNR=6dB", 6.0)])
def test_variantes_snr(texto_snr, esperado):
    assert parsear_linea(f"1,500,10,20,1000,CAIDA,RSSI=-80,{texto_snr}").snr == esperado


@pytest.mark.parametrize("linea, esperado", [
    ("# Estacion terrena lista, esperando paquetes CS2...", True),
    ("#RX: radio OK, 3 paquetes", True),
    ("  # ERROR: LoRa no responde", True),
    ("12,6000,987.45,22.10,900.12,CAIDA", False),
    ("", False),
])
def test_es_mensaje_receptor(linea, esperado):
    assert es_mensaje_receptor(linea) is esperado


@pytest.mark.parametrize(
    "texto_rssi, esperado",
    [("RSSI=-87", -87), ("rssi=-90", -90), ("RSSI: -101", -101), ("-75", -75), ("RSSI=-60dBm", -60)],
)
def test_variantes_rssi(texto_rssi, esperado):
    p = parsear_linea(f"1,500,10.00,20.00,1000.00,CAIDA,{texto_rssi}")
    assert p.rssi == esperado


def test_tolera_espacios_y_fin_de_linea_windows():
    p = parsear_linea("  5 , 2500 , 999.00 , 21.5 , 899.9 , caida \r\n")
    assert p.seq == 5 and p.estado == "CAIDA"


def test_altitud_negativa_permitida():
    # El barómetro puede dar valores ligeramente negativos en tierra.
    assert parsear_linea("1,0,-3.20,25.00,1013.00,ESPERA").alt_m == -3.2


@pytest.mark.parametrize(
    "linea",
    [
        "",
        "   ",
        "Iniciando receptor LoRa...",           # mensaje de arranque del ESP32
        "1,2,3",                                 # pocos campos
        "1,500,10,20,1000,CAIDA,RSSI=-80,SNR=9,x",  # demasiados campos
        "1,500,10,20,1000,CAIDA,RSSI=-80,extra",  # SNR corrupto
        "1,500,10,20,1000,CAIDA,RSSI=-80,SNR=99",  # SNR fuera de rango
        "a,500,10,20,1000,CAIDA",                # seq no numérico
        "-1,500,10,20,1000,CAIDA",               # seq negativo
        "1,500,diez,20,1000,CAIDA",              # alt no numérico
        "1,500,nan,20,1000,CAIDA",               # NaN
        "1,500,99999,20,1000,CAIDA",             # alt fuera de rango
        "1,500,10,500,1000,CAIDA",               # temp fuera de rango
        "1,500,10,20,0,CAIDA",                   # presión fuera de rango
        "1,500,10,20,1000,",                     # estado vacío
        "1,500,10,20,1000,CA ÍDA",               # estado con caracteres raros
        "1,500,10,20,1000,CAIDA,RSSI=abc",       # RSSI corrupto
        "1,500,10,20,1000,CAIDA,RSSI=-999",      # RSSI fuera de rango
        "1,5\x0000,10,20,1000,CAIDA",            # byte basura
    ],
)
def test_lineas_invalidas(linea):
    with pytest.raises(ErrorParseo):
        parsear_linea(linea)


def test_intentar_parsear_no_lanza():
    paquete, error = intentar_parsear("basura")
    assert paquete is None and error
    paquete, error = intentar_parsear("1,500,10,20,1000,CAIDA")
    assert paquete is not None and error is None


def test_a_dict():
    d = parsear_linea("1,500,10.5,20,1000,CAIDA,RSSI=-80").a_dict()
    assert d == {
        "seq": 1, "t_ms": 500, "alt_m": 10.5, "temp_c": 20.0,
        "presion_hpa": 1000.0, "estado": "CAIDA", "rssi": -80, "snr": None,
    }
