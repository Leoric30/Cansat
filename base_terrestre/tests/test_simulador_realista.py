"""Pruebas del simulador realista: formato del receptor real y fases del firmware."""

from app.parser import es_mensaje_receptor, intentar_parsear
from app.simulador_realista import SimuladorRealista


def _vuelo(segundos=220, **kw):
    sim = SimuladorRealista(espera_lanzamiento_s=10, semilla=5, **kw)
    lineas = []
    for t, linea in sim.eventos():
        if t > segundos:
            break
        lineas.append((t, linea))
    return lineas


def test_formato_y_fases():
    lineas = _vuelo()
    paquetes = [intentar_parsear(l)[0] for _, l in lineas if not es_mensaje_receptor(l)]
    validos = [p for p in paquetes if p is not None]
    assert len(paquetes) - len(validos) == 1          # solo el trozo inicial de línea
    assert all(p.rssi is not None and p.snr is None for p in validos)  # ESP-NOW: sin SNR
    fases = []
    for p in validos:
        if not fases or fases[-1] != p.estado:
            fases.append(p.estado)
    assert fases == ["ESPERA", "CAIDA", "SEPARACION", "ATERRIZADO"]
    assert 900 < max(p.alt_m for p in validos) < 1010
    sep = next(p for p in validos if p.estado == "SEPARACION")
    assert 85 <= sep.alt_m <= 100
    assert validos[0].seq > 0                         # el CanSat ya estaba encendido


def test_latidos_del_receptor():
    latidos = [(t, l) for t, l in _vuelo(60) if l.startswith("# RX:")]
    assert len(latidos) >= 11
    assert all("ESP-NOW OK" in l and "(LoRa 0, WiFi" in l for _, l in latidos)
    assert all(4.9 < b[0] - a[0] < 5.1 for a, b in zip(latidos, latidos[1:]))


def test_lanzamiento_manual():
    marcado = {"si": None}
    sim = SimuladorRealista(espera_lanzamiento_s=0, semilla=2,
                            debe_lanzar=lambda: marcado["si"])
    for t, linea in sim.eventos():
        if t > 40 and marcado["si"] is None:
            marcado["si"] = True
        p, _ = intentar_parsear(linea)
        if p and p.alt_m > 50:
            assert t > 40                             # no despegó antes de marcarlo
            break
