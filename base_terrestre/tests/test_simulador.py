"""Pruebas del simulador: los datos deben ser físicamente coherentes y parseables."""

from app.parser import intentar_parsear
from app.simulador import SimuladorCanSat


def _vuelo_limpio():
    sim = SimuladorCanSat(prob_perdida=0, prob_corrupta=0, semilla=1)
    return [intentar_parsear(l)[0] for l in sim.lineas()]


def test_todas_las_lineas_son_validas():
    paquetes = _vuelo_limpio()
    assert all(p is not None for p in paquetes)
    assert [p.seq for p in paquetes] == list(range(len(paquetes)))


def test_secuencia_de_fases_y_separacion():
    paquetes = _vuelo_limpio()
    fases = []
    for p in paquetes:
        if not fases or fases[-1] != p.estado:
            fases.append(p.estado)
    assert fases == ["ESPERA", "CAIDA", "SEPARACION", "ATERRIZADO"]
    primera_sep = next(p for p in paquetes if p.estado == "SEPARACION")
    assert 80 <= primera_sep.alt_m <= 100


def test_coherencia_fisica():
    paquetes = _vuelo_limpio()
    arriba, abajo = paquetes[0], paquetes[-1]
    assert 990 < arriba.alt_m < 1010 and abs(abajo.alt_m) < 2
    assert arriba.presion_hpa < abajo.presion_hpa   # más presión abajo
    assert arriba.temp_c < abajo.temp_c             # más calor abajo
    assert all(-125 <= p.rssi <= -30 for p in paquetes)
    assert all(-20 <= p.snr <= 10.5 for p in paquetes)


def test_perdidas_y_corruptas():
    sim = SimuladorCanSat(prob_perdida=0.2, prob_corrupta=0.2, semilla=3)
    salida = list(sim.lineas())
    perdidas = sum(1 for l in salida if l is None)
    invalidas = sum(1 for l in salida if l is not None and intentar_parsear(l)[0] is None)
    assert perdidas > 0 and invalidas > 0
