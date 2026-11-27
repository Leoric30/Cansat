"""Pruebas de la API REST y del WebSocket (sin hardware: fuente="ninguna")."""

import pytest
from fastapi.testclient import TestClient

from app.config import Configuracion
from app.main import crear_app


@pytest.fixture
def cliente(tmp_path):
    config = Configuracion(fuente="ninguna", directorio_datos=tmp_path, _env_file=None)
    with TestClient(crear_app(config)) as c:
        yield c


def inyectar(cliente, linea):
    """Procesa una línea dentro del bucle del servidor, como si viniera del ESP32."""
    estacion = cliente.app.state.estacion
    return cliente.portal.call(estacion.procesar_linea, linea)


def test_estado_inicial_sin_senal(cliente):
    estado = cliente.get("/api/estado").json()
    assert estado["ultimo_paquete"] is None
    assert estado["sin_senal"] is True
    assert estado["tasa_pps"] == 0


def test_flujo_completo(cliente, tmp_path):
    inyectar(cliente, "0,0,1000.00,20.00,898.00,CAIDA,RSSI=-80")
    inyectar(cliente, "basura que no es telemetría")
    inyectar(cliente, "1,500,995.00,20.10,898.50,CAIDA,RSSI=-81")

    estado = cliente.get("/api/estado").json()
    assert estado["ultimo_paquete"]["seq"] == 1
    assert estado["paquetes_validos"] == 2 and estado["lineas_invalidas"] == 1
    assert estado["sin_senal"] is False and estado["alt_max_m"] == 1000.0

    vuelos = cliente.get("/api/vuelos").json()
    assert vuelos["vuelo_actual"] == vuelos["vuelos"][0]["id"]
    assert vuelos["vuelos"][0]["paquetes"] == 2

    datos = cliente.get("/api/telemetria", params={"limite": 1}).json()["datos"]
    assert len(datos) == 1 and datos[0]["seq"] == 1

    # El respaldo crudo guarda TODAS las líneas, incluida la corrupta.
    respaldos = list(tmp_path.glob("vuelo_*.txt"))
    assert len(respaldos) == 1
    contenido = respaldos[0].read_text(encoding="utf-8")
    assert "basura que no es telemetría" in contenido and "995.00" in contenido


def test_mensajes_del_receptor_no_son_lineas_invalidas(cliente, tmp_path):
    with cliente.websocket_connect("/ws") as ws:
        ws.receive_json()
        inyectar(cliente, "# Estacion terrena lista, esperando paquetes CS2...")
        while (mensaje := ws.receive_json())["tipo"] != "receptor":
            pass
        assert mensaje["datos"]["texto"].startswith("Estacion terrena lista")
        assert mensaje["datos"]["latido"] is False
    inyectar(cliente, "# RX: radio OK, 0 paquetes")
    estado = cliente.get("/api/estado").json()
    assert estado["lineas_invalidas"] == 0 and estado["paquetes_validos"] == 0
    assert estado["mensajes_receptor"] == 2
    assert estado["receptor_mensaje"] == "RX: radio OK, 0 paquetes"
    assert estado["segundos_desde_receptor"] is not None
    # También quedan en el respaldo crudo.
    contenido = next(tmp_path.glob("vuelo_*.txt")).read_text(encoding="utf-8")
    assert "# Estacion terrena lista" in contenido


def test_paquete_con_snr(cliente):
    inyectar(cliente, "0,0,50.00,20.00,1000.00,ESPERA,RSSI=-40,SNR=9.75")
    assert cliente.get("/api/estado").json()["ultimo_paquete"]["snr"] == 9.75


def test_csv(cliente):
    inyectar(cliente, "0,0,1000.00,20.00,898.00,CAIDA")
    vuelo = cliente.get("/api/estado").json()["vuelo_id"]
    r = cliente.get(f"/api/vuelos/{vuelo}/csv")
    assert r.status_code == 200
    assert "attachment" in r.headers["content-disposition"]
    lineas = r.text.strip().splitlines()
    assert lineas[0].startswith("id,vuelo_id,recibido_utc,seq")
    assert len(lineas) == 2


def test_vuelo_inexistente(cliente):
    assert cliente.get("/api/telemetria", params={"vuelo_id": 999}).status_code == 404
    assert cliente.get("/api/vuelos/999/csv").status_code == 404


def test_websocket_recibe_paquetes(cliente):
    with cliente.websocket_connect("/ws") as ws:
        primero = ws.receive_json()
        assert primero["tipo"] == "estado"
        inyectar(cliente, "7,3500,850.00,19.00,912.00,SEPARACION,RSSI=-90")
        while True:
            mensaje = ws.receive_json()
            if mensaje["tipo"] == "paquete":
                break
        assert mensaje["datos"]["seq"] == 7
        assert mensaje["datos"]["estado"] == "SEPARACION"


def test_dashboard_servido(cliente):
    r = cliente.get("/")
    assert r.status_code == 200 and "<html" in r.text.lower()


# ------------------------------------------------ cuenta regresiva / lanzamiento
def test_cuenta_regresiva_termina_en_lanzamiento(cliente, tmp_path):
    import time

    assert cliente.get("/api/estado").json()["lanzamiento"]["fase"] == "inactivo"
    r = cliente.post("/api/lanzamiento/cuenta", json={"segundos": 3})
    assert r.status_code == 200 and r.json()["fase"] == "cuenta"
    assert 2.0 < r.json()["segundos_restantes"] <= 3.0

    # No se puede iniciar otra mientras corre.
    assert cliente.post("/api/lanzamiento/cuenta", json={"segundos": 10}).status_code == 409

    fin = time.monotonic() + 6
    while cliente.get("/api/estado").json()["lanzamiento"]["fase"] != "lanzado":
        assert time.monotonic() < fin, "la cuenta no terminó en lanzamiento"
        time.sleep(0.1)

    lanz = cliente.get("/api/estado").json()["lanzamiento"]
    assert lanz["lanzamiento_utc"] and lanz["segundos_restantes"] is None
    textos = [e["texto"] for e in lanz["eventos"]]
    assert textos[0].startswith("Cuenta regresiva iniciada") and textos[-1].startswith("LANZAMIENTO")

    # Queda registrado en el respaldo crudo.
    contenido = next(tmp_path.glob("vuelo_*.txt")).read_text(encoding="utf-8")
    assert "# BASE: LANZAMIENTO" in contenido


def test_cancelar_marcar_y_reiniciar(cliente):
    assert cliente.post("/api/lanzamiento/cancelar").status_code == 409
    assert cliente.post("/api/lanzamiento/cuenta", json={"segundos": 60}).json()["fase"] == "cuenta"
    assert cliente.post("/api/lanzamiento/cancelar").json()["fase"] == "inactivo"

    assert cliente.post("/api/lanzamiento/cuenta", json={"segundos": 60}).status_code == 200
    r = cliente.post("/api/lanzamiento/ahora")   # se adelantó el lanzamiento
    assert r.json()["fase"] == "lanzado"
    assert cliente.post("/api/lanzamiento/ahora").status_code == 409
    assert cliente.post("/api/lanzamiento/reiniciar").json()["fase"] == "inactivo"


def test_cuenta_con_duracion_invalida(cliente):
    assert cliente.post("/api/lanzamiento/cuenta", json={"segundos": 0}).status_code == 422
    assert cliente.post("/api/lanzamiento/cuenta", json={}).status_code == 422
