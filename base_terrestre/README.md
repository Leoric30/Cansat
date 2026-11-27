# Base terrestre CanSat

Recibe por USB la telemetría que el receptor **ESP32 + LoRa** (Heltec WiFi LoRa 32 V3:
ESP32-S3 + SX1262, firmware en `../firmware/estacion_terrena_rx/`) obtiene por LoRa, la guarda en
SQLite (más un respaldo `.txt` crudo por vuelo) y la muestra en tiempo real en
un dashboard web.

```
CanSat ──LoRa 915 MHz──> ESP32+LoRa recep. ──USB 115200──> serial_reader ─┐
                                                                     ├─> cola ─> parser ─> SQLite + .txt
                                    Simulador interno (opcional) ────┘                 └─> WebSocket ─> dashboard
```

## Estructura

```
base_terrestre/
├── app/
│   ├── main.py           # FastAPI: rutas REST, WebSocket /ws, ciclo de vida
│   ├── serial_reader.py  # lectura del puerto en un hilo, con reconexión automática
│   ├── parser.py         # parseo y validación de cada línea
│   ├── db.py             # SQLite: tablas, inserciones, consultas, CSV
│   ├── config.py         # configuración (variables CANSAT_* o archivo .env)
│   ├── simulador.py      # modelo físico del vuelo simulado
│   └── static/           # dashboard: index.html, styles.css, app.js, vendor/chart.umd.min.js
├── tests/                # pytest: parser, db, API/WebSocket, simulador
├── datos/                # cansat.db, vuelo_XXXX_*.txt, base_terrestre.log (no se versiona)
├── simular_cansat.py     # simulador independiente (puerto virtual / serial / stdout)
├── requirements.txt
├── .env.ejemplo
└── README.md
```

## Instalación

Requiere **Python 3.11 o superior**.

### Windows (PowerShell)

```powershell
cd ruta\a\base_terrestre
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
# Si PowerShell bloquea el script:  Set-ExecutionPolicy -Scope CurrentUser RemoteSigned
pip install -r requirements.txt
pytest
```

Si el ESP32 no aparece como puerto COM, instala el driver del chip USB‑serial
de tu placa: **CP210x** (Silicon Labs) o **CH340** (WCH).

### Linux

```bash
cd ruta/a/base_terrestre
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
pytest
```

Para leer `/dev/ttyUSB0` sin `sudo`, agrega tu usuario al grupo del puerto y
**cierra sesión y vuelve a entrar**:

```bash
sudo usermod -aG dialout $USER     # Ubuntu, Debian y Fedora
```

## Probar sin hardware

### Opción 0: simulación realista de la misión (recomendada)

```bash
./iniciar_simulacion.sh          # o: CANSAT_FUENTE=simulador uvicorn app.main:app
```

Imita lo que se vio en las pruebas reales (vuelos 7–18): CanSat ya encendido,
presión ~978.5 hPa, ruido y deriva del BMP180, paquetes cada 500–510 ms, huecos de
~1 s por el reintento de la LoRa dañada, enlace ESP-NOW (RSSI sin SNR, pérdidas
cerca de −95 dBm), latido `# RX:` cada 5 s y la máquina de estados del firmware.
El dashboard queda **EN VIVO** desde el arranque (fuente “SIMULACIÓN · receptor
virtual”). El cohete despega con la cuenta regresiva / “Lanzar ahora” del
dashboard, o solo tras `CANSAT_SIM_ESPERA_LANZAMIENTO_S` (30 s; 0 = solo a mano).
Apogeo: `CANSAT_SIM_ALTITUD_INICIAL_M` (1000). `CANSAT_SIM_REPETIR=true` vuelve a
volar tras la misión. `CANSAT_SIM_MODELO=ideal` usa el simulador anterior.

CSV: botón **CSV** del dashboard; además, al cerrar el servidor (Ctrl+C) se
guarda `datos/vuelo_XXXX_*.csv` junto al respaldo `.txt` (también con el ESP32 real).

### Opción A: simulador idealizado dentro del servidor (`CANSAT_SIM_MODELO=ideal`)

```bash
# Linux
CANSAT_FUENTE=simulador uvicorn app.main:app
```
```powershell
# Windows PowerShell
$env:CANSAT_FUENTE="simulador"; uvicorn app.main:app
```

Abre <http://localhost:8000>. Verás un vuelo completo de ~2 minutos: espera a
1000 m, caída, separación a 100 m y aterrizaje (con RSSI/SNR y mensajes del receptor simulados). Para otro vuelo, reinicia el servidor.

### Opción B: puerto serial virtual (prueba el camino real: pyserial + reconexión)

**Linux / macOS** — dos terminales:

```bash
# Terminal 1
python simular_cansat.py --modo pty
#   -> Puerto virtual listo: /dev/pts/4

# Terminal 2
CANSAT_PUERTO=/dev/pts/4 uvicorn app.main:app
```

**Windows** — instala [com0com](https://sourceforge.net/projects/com0com/), que
crea un par de puertos conectados entre sí (por ejemplo `COM10 <-> COM11`):

```powershell
# Terminal 1
python simular_cansat.py --modo serial --puerto COM10
# Terminal 2
$env:CANSAT_PUERTO="COM11"; uvicorn app.main:app
```

Opciones útiles del simulador: `--rapido 5` (5× más rápido), `--repetir`,
`--perdida 0.1`, `--corruptas 0.05`, `--sin-rssi`, `--semilla 42`,
`--modo stdout` (solo imprime). Ver `python simular_cansat.py --help`.

## Ejecutar con el ESP32 real

1. Conecta el ESP32 receptor por USB y **cierra el Monitor Serie del IDE de
   Arduino** (solo un programa puede tener abierto el puerto).
2. Configura el puerto (por defecto `COM5` en Windows y `/dev/ttyUSB0` en Linux):
   - con variable de entorno: `CANSAT_PUERTO=COM7`, o
   - copiando `.env.ejemplo` a `.env` y editándolo.
3. Arranca el servidor:

   ```bash
   uvicorn app.main:app --host 0.0.0.0 --port 8000
   ```

   `--host 0.0.0.0` permite abrir el dashboard desde otro equipo de la misma red
   (`http://IP-DE-LA-LAPTOP:8000`). Para uso solo local basta `uvicorn app.main:app`.
   No uses `--reload` durante el lanzamiento: reinicia el servidor y abre un vuelo nuevo.
4. Abre <http://localhost:8000>.

Cada arranque del servidor crea un **vuelo nuevo** (`vuelo_id`). Arranca el
servidor poco antes del lanzamiento y no lo reinicies durante el vuelo.

### Cómo encontrar el puerto del ESP32

**Windows**
- *Administrador de dispositivos → Puertos (COM y LPT)*: aparece como
  “Silicon Labs CP210x … (COM7)” o “USB-SERIAL CH340 (COM7)”.
- O en el IDE de Arduino: *Herramientas → Puerto*.
- O desde la terminal con el entorno activado: `python -m serial.tools.list_ports -v`

**Linux**
- `python -m serial.tools.list_ports -v`
- `ls /dev/ttyUSB* /dev/ttyACM*` antes y después de conectar el cable.
- `sudo dmesg | tail` justo después de conectarlo (“cp210x converter now attached to ttyUSB0”).
- Ruta estable que no cambia entre conexiones: `ls -l /dev/serial/by-id/`
  (puedes usarla directamente en `CANSAT_PUERTO`).

## Configuración

Todas las opciones se leen de variables de entorno con prefijo `CANSAT_` o de
un archivo `.env` (ver `.env.ejemplo`).

| Variable | Defecto | Descripción |
|---|---|---|
| `CANSAT_FUENTE` | `serial` | `serial`, `simulador` o `ninguna` (solo consultar históricos) |
| `CANSAT_PUERTO` | `COM5` / `/dev/ttyUSB0` | Puerto del ESP32 |
| `CANSAT_BAUDIOS` | `115200` | Velocidad serial |
| `CANSAT_DIRECTORIO_DATOS` | `datos/` | BD, respaldos y log |
| `CANSAT_UMBRAL_SIN_SENAL_S` | `3` | Segundos sin paquetes para “SIN SEÑAL” |
| `CANSAT_ALTITUD_SEPARACION_M` | `100` | Línea de referencia y detección de separación (igual a `ALT_SEPARACION_M` del CanSat) |
| `CANSAT_ESPERA_RECONEXION_S` / `_MAX_S` | `2` / `10` | Espera entre reintentos del puerto |

## API

| Método | Ruta | Descripción |
|---|---|---|
| GET | `/` | Dashboard |
| WS | `/ws` | `{"tipo":"paquete","datos":{…}}` por cada paquete, `{"tipo":"receptor","datos":{"texto","recibido_utc","latido"}}` por cada mensaje `# …` del receptor y `{"tipo":"estado","datos":{…}}` cada segundo |
| GET | `/api/vuelos` | Lista de vuelos (más reciente primero) con paquetes y altitud máxima |
| GET | `/api/telemetria?vuelo_id=…&limite=…` | Últimos `limite` paquetes (def. 5000) de un vuelo (def. el actual), en orden cronológico |
| GET | `/api/vuelos/{vuelo_id}/csv` | Descarga el vuelo completo en CSV |
| GET | `/api/estado` | Último paquete, `tasa_pps`, `segundos_desde_ultimo`, `sin_senal`, estado del puerto, contadores, `receptor_mensaje` y `segundos_desde_receptor` |

Documentación interactiva automática: <http://localhost:8000/docs>.

## Datos guardados

- `datos/cansat.db` — SQLite. Tabla `telemetria` (id, vuelo_id, recibido_utc,
  seq, t_ms, alt_m, temp_c, presion_hpa, estado, rssi, snr) y tabla `vuelos`
  (id, inicio_utc, fuente, archivo_crudo). Se abre con DB Browser for SQLite.
- `datos/vuelo_0007_20261123_101500.txt` — **todas** las líneas recibidas,
  incluso las corruptas, con formato `recibido_utc<TAB>linea_cruda`. Si algo
  falla en el parser, aquí está el dato original.
- `datos/base_terrestre.log` — log rotativo (líneas descartadas, desconexiones…).

## Decisiones de diseño (documentadas)

- **Formato del RSSI**: 7.º campo opcional. Se acepta `RSSI=-87`, `RSSI:-87`,
  `rssi=-87`, `-87` y `-87dBm`. Si no viene, se guarda `NULL`.
- **SNR**: 8.º campo opcional (`SNR=9.25`, `SNR:-7.5`, `9.25`, `6dB`), entre −40 y 40 dB.
  Lo agrega el receptor ESP32. Las bases de datos anteriores se migran solas (columna `snr`).
- **Mensajes del receptor**: las líneas que empiezan con `#` no son telemetría ni
  errores: se guardan en el respaldo crudo, se muestran en la barra “Receptor” y en
  Eventos, y no cuentan como líneas inválidas. Las que empiezan con `# RX:` son el
  latido (cada 5 s); si pasan 12 s sin mensajes, el dashboard lo marca en rojo.
- **Validación**: línea con 6 a 8 campos; seq y t_ms enteros ≥ 0; altitud
  entre −500 y 40 000 m; temperatura entre −80 y 100 °C; presión entre 1 y
  1200 hPa; estado en mayúsculas (`[A-Z][A-Z0-9_]*`, se convierte a mayúsculas).
  Cualquier otra cosa (mensajes de arranque del ESP32, ruido) se descarta y se
  registra en el log, sin detener el servidor.
- **Estados**: el dashboard conoce `ESPERA → CAIDA → SEPARACION → ATERRIZADO`
  para la barra de fases; cualquier otro estado válido se guarda y muestra igual.
- **Separación**: se marca en la gráfica con el primer paquete con estado
  `SEPARACION`; si el firmware nunca lo envía, se usa el cruce descendente de 100 m.
- **Velocidad de descenso**: la calcula el dashboard por regresión lineal de la
  altitud en los últimos 3 s (usa `t_ms` del CanSat, no la hora de llegada).
  Menos de 0.6 m/s se muestra como “estable”.
- **Pérdida de paquetes**: se estima con los huecos en `seq`.
- **Hora**: `recibido_utc` es la hora de la PC al recibir; `t_ms` es el reloj del CanSat.
- **Sin internet**: Chart.js va incluido en `app/static/vendor/` y no se usan
  fuentes externas, para que el dashboard funcione en el campo sin conexión.

## Antes de conectar el ESP32 real — lista de verificación

1. En el Monitor Serie del IDE (115200 baudios) las líneas se ven **exactamente** así:
   `12,6000,987.45,22.10,900.12,CAIDA,RSSI=-87,SNR=9.25` — comas sin espacios extra,
   punto decimal (no coma), un paquete por línea (`Serial.println`).
2. Los mensajes del receptor deben empezar con `#` (así lo hace el firmware):
   se muestran en el dashboard. Cualquier otro texto aparece como “Línea descartada” en el log.
3. El estado se envía en MAYÚSCULAS y sin acentos (`SEPARACION`, no `Separación`).
4. Decide si `alt_m` es altitud sobre el suelo (recomendado: el dashboard
   asume que 0 m = suelo y la separación a 100 m) o sobre el nivel del mar.
5. Cierra el Monitor Serie antes de arrancar el servidor.
6. Al abrir el puerto, el ESP32 puede reiniciarse (señales DTR/RTS); es normal,
   tarda ~1 s en volver a imprimir.
7. Haz una prueba de alcance con el CanSat encendido a distancia y revisa el
   RSSI y la pérdida de paquetes en el dashboard.
8. Desconecta y reconecta el cable USB con el servidor corriendo: la insignia
   debe pasar a SIN SEÑAL y volver a EN VIVO solo.

## Pruebas

```bash
pytest -v
```

Cubren el parser (líneas válidas e inválidas), la base de datos, la API REST,
el WebSocket, el respaldo crudo, la exportación CSV y la coherencia física del
simulador.
