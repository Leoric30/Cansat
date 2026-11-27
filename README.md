# CanSat — Carga secundaria y base terrestre

Sistema completo de un CanSat: el **firmware de la carga secundaria** (mide altura,
detecta las fases del vuelo, libera la carga con un servo a 100 m y transmite
telemetría), el **firmware del receptor** de la estación terrena y la **base
terrestre** (servidor Python + dashboard web) que guarda y grafica los datos en vivo.

```
 CANSAT (carga secundaria)                         ESTACIÓN TERRENA
┌───────────────────────────┐   LoRa 915 MHz    ┌───────────────────────────┐
│ Heltec WiFi LoRa 32 V2    │ ────────────────> │ Heltec WiFi LoRa 32 V3    │
│ ESP32 + SX1276            │   y/o ESP-NOW     │ ESP32-S3 + SX1262         │
│ BMP180 · servo SG90 · OLED│   (WiFi, canal 1) │ OLED                      │
└───────────────────────────┘  1 paquete/0.5 s  └─────────────┬─────────────┘
                                                              │ USB 115200
                                                              v
                                              ┌───────────────────────────────┐
                                              │ base_terrestre (FastAPI)      │
                                              │ SQLite + respaldo .txt + CSV  │
                                              │ Dashboard http://localhost:8000│
                                              └───────────────────────────────┘
```

## Estructura del repositorio

```
Cansat/
├── firmware/
│   ├── cansat_secundaria_tx/cansat_secundaria_tx.ino   # programa del CanSat (transmisor)
│   └── estacion_terrena_rx/estacion_terrena_rx.ino     # programa del receptor (estación terrena)
├── base_terrestre/                                     # servidor + dashboard web (Python)
│   ├── app/            # código del servidor y del dashboard
│   ├── tests/          # pruebas automáticas (pytest)
│   ├── simular_cansat.py
│   ├── iniciar_simulacion.sh
│   ├── requirements.txt
│   ├── .env.ejemplo
│   └── README.md       # documentación detallada de la base terrestre
├── herramientas/
│   ├── descargar_memoria.py   # baja los vuelos guardados en la flash del CanSat
│   ├── prueba_alcance.py      # mide RSSI y % de paquetes recibidos vs distancia
│   └── arduino-cli.yaml       # configuración para compilar/cargar desde terminal
└── INSTRUCTIVO_CANSAT.txt     # manual de operación: arranque, carga, fallas, checklist
```

---

## 1. Hardware

| Componente | Dónde | Función |
|---|---|---|
| **Heltec WiFi LoRa 32 V2** (ESP32 + SX1276) | CanSat | Microcontrolador, radio LoRa, WiFi (ESP-NOW) y pantalla OLED integrada |
| **BMP180** (I2C, SDA=21, SCL=22) | CanSat | Presión y temperatura → altura barométrica |
| **Servo SG90** (señal GPIO33, alimentado a 5 V) | CanSat | Mecanismo que separa la carga primaria de la secundaria |
| **OLED 128×64** (integrada, SDA=4, SCL=15, RST=16) | CanSat y base | Muestra altura, fase, estado de la radio |
| **Heltec WiFi LoRa 32 V3** (ESP32-S3 + SX1262) | Base terrestre | Receptor; se conecta por USB a la laptop |
| Laptop (Linux o Windows) | Base terrestre | Ejecuta el servidor y el dashboard |

**Parámetros de radio** (deben ser iguales en ambas placas): 915 MHz, SF7,
ancho de banda 250 kHz, CR 4/5, preámbulo 8, CRC activado, palabra de sincronía
0x12, 17 dBm.

**Enlace de respaldo ESP-NOW**: además de LoRa, ambos firmwares usan ESP-NOW
(WiFi de largo alcance, canal 1, difusión). El receptor descarta los paquetes
duplicados por número de secuencia. Los paquetes que llegan por ESP-NOW traen
RSSI pero no SNR. Tiene menos alcance que LoRa.

---

## 2. Firmware del CanSat — `firmware/cansat_secundaria_tx/`

Programa para la Heltec V2 (placa en el IDE: **ESP32 Dev Module**).
Bibliotecas: `LoRa` (Sandeep Mistry), `Adafruit BMP085 Library`, `Adafruit GFX`,
`Adafruit SSD1306`.

**Qué hace:**

1. Al encender mide la presión del suelo; ese punto es la referencia de **0 m**.
2. Cada **500 ms** calcula la altura (filtrada) y envía un paquete de texto:
   ```
   CS2,seq,t_ms,alt_m,temp_c,presion_hpa,ESTADO
   CS2,57,28500,812.40,18.95,880.12,CAIDA
   ```
3. Detecta automáticamente las fases del vuelo (máquina de estados):

   | Estado | Condición |
   |---|---|
   | `ESPERA` | En el suelo o subiendo |
   | `CAIDA` | Subió más de 30 m (armado) y luego bajó 10 m desde la altura máxima |
   | `SEPARACION` | Bajó de **100 m**: el servo pasa a la posición “liberado” |
   | `ATERRIZADO` | La altura cambia menos de 1.5 m en 3 s (tras ≥ 5 s cayendo) |

4. Tras aterrizar transmite 10 s más y apaga la radio.
5. Guarda cada paquete en la **memoria flash** (LittleFS, ~1.3 MB) como respaldo,
   aunque se pierda el enlace. Se descarga después con `herramientas/descargar_memoria.py`.
6. Prueba varias combinaciones de pines LoRa comunes (Heltec, TTGO, DevKit + Ra-02)
   y se queda con la que responde.
7. Parpadea el LED en cada envío y muestra datos en la OLED.

**Modos de prueba** (constantes al inicio del archivo; deben estar en `0` para volar):

- `SIMULAR 1` — inventa un vuelo completo de ~2 min sin lanzarlo (prueba en mesa).
- `PRUEBA_SERVO 1` — controlar el servo desde el Monitor Serie (`l` liberar,
  `b` bloquear, `c` ciclos, o un número 544–2400 µs) para calibrar el mecanismo.

---

## 3. Firmware del receptor — `firmware/estacion_terrena_rx/`

Programa para la Heltec V3 (placa: **ESP32S3 Dev Module**,
`--fqbn esp32:esp32:esp32s3`). Bibliotecas: `RadioLib` (jgromes),
`Adafruit SSD1306`, `Adafruit GFX`. También compila para ESP32 clásico + SX1276
y para Arduino Uno + RFM95 (se adapta según la placa elegida).

**Qué hace:**

- Recibe los paquetes `CS2,...` por LoRa y/o ESP-NOW, quita el prefijo y agrega
  la calidad de señal. Imprime por USB una línea por paquete:
  ```
  seq,t_ms,alt_m,temp_c,presion_hpa,ESTADO,RSSI=-87,SNR=9.25
  ```
- Imprime mensajes de estado que empiezan con `#` (el dashboard los muestra
  aparte, no son telemetría):
  - `# Estacion terrena lista, ...` al arrancar
  - `# ERROR: LoRa no responde ...` si la radio falla (reintenta cada 3 s)
  - `# RX: radio OK, N paquetes, ...` **latido cada 5 s**
- Muestra en su OLED lo último recibido (dice “BASE” en la esquina).

> Cierra el Monitor Serie del IDE antes de arrancar el dashboard: solo un
> programa puede usar el puerto a la vez.

---

## 4. Base terrestre — `base_terrestre/`

Servidor en **Python (FastAPI)** que lee el puerto serial del receptor, valida
cada línea, la guarda y la envía en tiempo real a un dashboard web.

```
receptor USB ─> serial_reader ─┐
                               ├─> cola ─> parser ─> SQLite + respaldo .txt
     simulador (opcional) ─────┘                 └─> WebSocket ─> dashboard
```

| Archivo | Qué hace |
|---|---|
| `app/main.py` | Aplicación FastAPI: rutas REST, WebSocket `/ws`, ciclo de vida; crea un vuelo nuevo en cada arranque |
| `app/serial_reader.py` | Lee el puerto serial en un hilo aparte con reconexión automática si se desconecta el USB |
| `app/parser.py` | Convierte y valida cada línea (rangos de altura, temperatura, presión, estado, RSSI/SNR); separa los mensajes `#` del receptor |
| `app/db.py` | Base de datos SQLite (tablas `vuelos` y `telemetria`), consultas y exportación CSV |
| `app/config.py` | Configuración con variables `CANSAT_*` o archivo `.env` |
| `app/simulador.py` | Simulador físico idealizado de un vuelo |
| `app/simulador_realista.py` | Simulador que imita las pruebas reales: ruido del BMP180, huecos de paquetes, ESP-NOW, latidos y la máquina de estados del firmware |
| `app/static/` | Dashboard: `index.html`, `styles.css`, `app.js` (gráficas en vivo, fases, velocidad de descenso, pérdida de paquetes, RSSI) y `vendor/chart.umd.min.js` (Chart.js incluido para funcionar sin internet) |
| `simular_cansat.py` | Simulador independiente que escribe en un puerto virtual, un puerto serial real o la terminal |
| `iniciar_simulacion.sh` | Arranca el servidor con la simulación realista (sin hardware) |
| `tests/` | Pruebas con pytest del parser, la BD, la API/WebSocket y los simuladores |

**Datos que genera** (en `base_terrestre/datos/`, no se suben al repositorio):
`cansat.db` (SQLite), `vuelo_XXXX_*.txt` (todas las líneas crudas recibidas),
`vuelo_XXXX_*.csv` (al cerrar el servidor) y `base_terrestre.log`.

### Instalación rápida

```bash
cd base_terrestre
python3 -m venv .venv
source .venv/bin/activate          # Windows: .\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
cp .env.ejemplo .env               # y ajusta CANSAT_PUERTO
pytest                             # opcional: corre las pruebas
```

### Ejecutar

```bash
# Con el receptor real conectado por USB
uvicorn app.main:app --host 0.0.0.0 --port 8000

# Sin hardware (simulación realista)
./iniciar_simulacion.sh
```

Abre <http://localhost:8000>. La documentación de la API está en
<http://localhost:8000/docs>. Para más detalle (API, variables de configuración,
formato de datos, decisiones de diseño) ver [`base_terrestre/README.md`](base_terrestre/README.md).

---

## 5. Herramientas — `herramientas/`

| Archivo | Qué hace |
|---|---|
| `descargar_memoria.py` | Con el CanSat conectado por USB, descarga los vuelos guardados en su flash a `base_terrestre/datos/memoria_cansat/` (no borra nada del CanSat). Uso: `base_terrestre/.venv/bin/python herramientas/descargar_memoria.py [/dev/ttyUSB0]` |
| `prueba_alcance.py` | Con el dashboard corriendo, muestra cada 2 s el RSSI y el % de paquetes recibidos; en cada punto escribes la distancia y guarda el promedio en `datos/prueba_alcance_<fecha>.csv` |
| `arduino-cli.yaml` | Configuración de [arduino-cli](https://arduino.github.io/arduino-cli/) con el gestor de placas ESP32 (el binario no se incluye; descárgalo y colócalo en esta carpeta) |

Ejemplo para compilar y cargar el receptor desde terminal:

```bash
herramientas/arduino-cli --config-file herramientas/arduino-cli.yaml \
  compile --upload -p /dev/ttyUSB0 --fqbn esp32:esp32:esp32s3 firmware/estacion_terrena_rx
```

---

## 6. Manual de operación

`INSTRUCTIVO_CANSAT.txt` explica paso a paso cómo arrancar la base terrestre,
cargar los programas a las placas, qué esperar durante el vuelo, cómo calibrar
el servo, las fallas conocidas y la lista de verificación del día del lanzamiento.

**Notas importantes:**

- Las dos Heltec tienen el mismo nombre en `/dev/serial/by-id/` (número de serie
  `0001`); si conectas ambas, usa la ruta de `/dev/serial/by-path/` en `CANSAT_PUERTO`.
- Antes del lanzamiento: `SIMULAR 0` y `PRUEBA_SERVO 0` en el firmware del CanSat.
- No reinicies el servidor durante el vuelo: cada arranque crea un vuelo nuevo.
