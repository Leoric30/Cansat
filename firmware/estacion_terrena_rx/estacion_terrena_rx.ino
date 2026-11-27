/*
 * ============================================================================
 *  ESTACIÓN TERRENA - RECEPTOR LoRa  (ESP32 + LoRa, conectado por USB a la laptop)
 * ============================================================================
 *  Recibe los paquetes "CS2,..." de la carga secundaria y los imprime por USB
 *  en el formato que lee el dashboard (base_terrestre/app/parser.py):
 *
 *      seq,t_ms,alt_m,temp_c,presion_hpa,ESTADO,RSSI=-87,SNR=9.25
 *
 *  Además imprime mensajes de estado que empiezan con "#". El dashboard NO los
 *  trata como telemetría: los muestra en la barra superior ("Receptor") y en
 *  Eventos.
 *      # Estacion terrena lista, ...      al arrancar la radio
 *      # ERROR: LoRa no responde ...      si la radio falla (reintenta cada 3 s)
 *      # RX: radio OK, 57 paquetes, ...   latido cada 5 s (el receptor está vivo)
 *
 *  PLACA DE LA BASE TERRESTRE: Heltec WiFi LoRa 32 V3 (ESP32-S3 + SX1262).
 *    Placa en el IDE: "ESP32S3 Dev Module"  (o "Heltec WiFi LoRa 32(V3)")
 *    arduino-cli:     --fqbn esp32:esp32:esp32s3
 *    Bibliotecas:     "RadioLib" (jgromes), "Adafruit SSD1306", "Adafruit GFX"
 *
 *  También compila para (elige la placa en el IDE y el programa se adapta):
 *    - ESP32 clásico + SX1276/78 (Heltec V2, TTGO LoRa32, DevKit + Ra-02):
 *        "ESP32 Dev Module", biblioteca "LoRa" (Sandeep Mistry). Detecta pines.
 *    - Arduino Uno/Nano + RFM95 (sin pantalla; ya no se recomienda).
 *
 *  COMPATIBILIDAD SX1262 (base) <-> SX1276 (CanSat): sí se entienden si
 *  coinciden frecuencia, SF, ancho de banda, coding rate, preámbulo (8), CRC y
 *  la palabra de sincronía "privada" (0x12 en el SX1276 = 0x1424 en el SX1262;
 *  RadioLib hace la conversión sola).
 *
 *  Pantalla OLED: mismo estilo que la del CanSat. La palabra "BASE" arriba a la
 *  derecha distingue esta placa de la del CanSat.
 *  IMPORTANTE: cierra el Monitor Serie del IDE antes de arrancar el dashboard.
 * ============================================================================
 */
#include <SPI.h>
#if defined(ESP32)
#include <WiFi.h>
#include <esp_now.h>
#include <esp_wifi.h>
#endif

// ============================ CONFIGURACIÓN =================================

const long FRECUENCIA_HZ = 915E6;   // debe ser igual en TX y RX
const int  FACTOR_SF   = 7;
const long ANCHO_BANDA = 250E3;
const int  CODING_RATE = 5;         // 4/5
const int  PREAMBULO   = 8;         // por defecto en ambas bibliotecas
const uint8_t PALABRA_SINCRONIA = 0x12;  // por defecto de la biblioteca LoRa (CanSat)

// Canal de respaldo por WiFi (ESP-NOW, modo largo alcance). Debe ser igual en el CanSat.
const uint8_t CANAL_ESPNOW = 1;

const uint32_t INTERVALO_LATIDO_MS   = 5000;   // "# RX: ..." cada 5 s
const uint32_t UMBRAL_SIN_SENAL_MS   = 3000;   // igual que CANSAT_UMBRAL_SIN_SENAL_S
const uint32_t INTERVALO_PANTALLA_MS = 250;

// ============================================================================

uint32_t paquetesRecibidos = 0;
uint32_t paquetesLoRa = 0, paquetesEspNow = 0;
bool hayEspNow = false;
bool ultimoPorEspNow = false;
long ultimoSeqImpreso = -1;         // para no repetir un paquete que llegó por los dos canales
uint32_t paquetesAjenos = 0;        // llegaron por radio pero no son "CS2,"
uint32_t erroresCrc = 0;            // llegaron dañados (solo lo reporta el SX1262)
uint32_t tUltimoPaquete = 0;        // millis() del último paquete CS2 (0 = ninguno)
int      ultimoRssi = 0;
float    ultimoSnr = 0;
const char* placaLoRa = "?";

// Últimos valores recibidos (para la pantalla)
char ultSeq[12] = "-", ultAlt[12] = "-", ultTemp[10] = "-", ultPres[10] = "-";
char ultEstado[16] = "-";

// Resultado de radioLeer()
enum Lectura { NADA = 0, PAQUETE = 1, ERROR_CRC = 2 };

// ============================================================================
//  RADIO, versión 1: Heltec WiFi LoRa 32 V3  (ESP32-S3 + SX1262, RadioLib)
// ============================================================================
#if defined(CONFIG_IDF_TARGET_ESP32S3)
#include <RadioLib.h>

// Pines fijos de la Heltec V3
const int LORA_NSS = 8, LORA_SCK = 9, LORA_MOSI = 10, LORA_MISO = 11;
const int LORA_RST = 12, LORA_BUSY = 13, LORA_DIO1 = 14;

SX1262 radio = new Module(LORA_NSS, LORA_DIO1, LORA_RST, LORA_BUSY, SPI);
volatile bool irqRadio = false;
void IRAM_ATTR alRecibirRadio() { irqRadio = true; }

bool radioIniciar() {
  SPI.begin(LORA_SCK, LORA_MISO, LORA_MOSI, LORA_NSS);
  radio.tcxoVoltage = RadioLibTCXOVoltage_t::Voltage1V8;   // TCXO de la Heltec V3
  ConfigLoRa_t cfg;
  cfg.frequency       = FRECUENCIA_HZ;
  cfg.bandwidth       = ANCHO_BANDA;
  cfg.spreadingFactor = FACTOR_SF;
  cfg.codingRate      = CODING_RATE;
  cfg.syncWord        = PALABRA_SINCRONIA;
  cfg.power           = 10;          // no transmite; da igual
  cfg.preambleLength  = PREAMBULO;
  int16_t st = radio.begin(cfg);     // también activa CRC y el switch de antena (DIO2)
  if (st != RADIOLIB_ERR_NONE) {
    Serial.print("# ERROR: SX1262 no inicia, codigo "); Serial.println(st);
    return false;
  }
  radio.setRxBoostedGainMode(true);  // +sensibilidad (~2 dB), consume un poco más
  radio.setIrqAction(alRecibirRadio);
  st = radio.startReceive();         // recepción continua
  if (st != RADIOLIB_ERR_NONE) {
    Serial.print("# ERROR: SX1262 no entra a recepcion, codigo "); Serial.println(st);
    return false;
  }
  placaLoRa = "Heltec V3 (SX1262)";
  Serial.print("# LoRa OK en: "); Serial.println(placaLoRa);
  return true;
}

Lectura radioLeer(char* buf, size_t tam, int& rssi, float& snr) {
  if (!irqRadio) return NADA;
  irqRadio = false;
  size_t n = radio.getPacketLength();
  if (n > tam - 1) n = tam - 1;
  int16_t st = radio.readData((uint8_t*)buf, n);   // la radio sigue escuchando
  buf[n] = 0;
  rssi = (int)lroundf(radio.getRSSI());
  snr = radio.getSNR();
  if (st == RADIOLIB_ERR_CRC_MISMATCH) return ERROR_CRC;
  if (st != RADIOLIB_ERR_NONE || n == 0) return NADA;
  return PAQUETE;
}

// ============================================================================
//  RADIO, versión 2: ESP32 clásico + SX1276/78  (biblioteca LoRa)
// ============================================================================
#elif defined(ESP32)
#include <LoRa.h>

struct PinesLoRa { const char* nombre; int8_t sck, miso, mosi, ss, rst, dio0; };
const PinesLoRa CANDIDATOS[] = {
  {"Heltec WiFi LoRa 32 V2 / TTGO LoRa32", 5, 19, 27, 18, 14, 26},
  {"TTGO T3 v1.6 / LoRa32 v2.1",           5, 19, 27, 18, 23, 26},
  {"ESP32 DevKit + Ra-01/Ra-02 (SS=5)",   18, 19, 23,  5, 14,  2},
  {"ESP32 DevKit + Ra-01/Ra-02 (SS=15)",  18, 19, 23, 15, 14,  2},
};
extern bool hayOled;
extern int8_t oledSda, oledScl;

// Registro de versión (0x42): un SX1276/77/78 responde 0x12.
uint8_t leerVersionLoRa(const PinesLoRa& p) {
  SPI.end();
  SPI.begin(p.sck, p.miso, p.mosi, p.ss);
  pinMode(p.ss, OUTPUT);  digitalWrite(p.ss, HIGH);
  pinMode(p.rst, OUTPUT);
  digitalWrite(p.rst, LOW);  delay(10);
  digitalWrite(p.rst, HIGH); delay(100);
  uint8_t v = 0;
  for (int i = 0; i < 3 && v != 0x12; i++) {
    SPI.beginTransaction(SPISettings(1000000, MSBFIRST, SPI_MODE0));
    digitalWrite(p.ss, LOW);
    SPI.transfer(0x42);
    v = SPI.transfer(0x00);
    digitalWrite(p.ss, HIGH);
    SPI.endTransaction();
    if (v != 0x12) delay(20);
  }
  return v;
}

bool radioIniciar() {
  for (const PinesLoRa& p : CANDIDATOS) {
    // No tocar los pines de la pantalla (ej. SS=15 es el SCL de la OLED Heltec V2).
    if (hayOled && (p.ss == oledSda || p.ss == oledScl || p.sck == oledSda || p.sck == oledScl)) continue;
    if (leerVersionLoRa(p) != 0x12) continue;
    LoRa.setPins(p.ss, p.rst, p.dio0);
    if (!LoRa.begin(FRECUENCIA_HZ)) continue;
    LoRa.setSpreadingFactor(FACTOR_SF);
    LoRa.setSignalBandwidth(ANCHO_BANDA);
    LoRa.setCodingRate4(CODING_RATE);
    LoRa.setPreambleLength(PREAMBULO);
    LoRa.setSyncWord(PALABRA_SINCRONIA);
    LoRa.enableCrc();
    placaLoRa = p.nombre;
    Serial.print("# LoRa OK en: "); Serial.println(p.nombre);
    return true;
  }
  SPI.end();
  return false;
}

Lectura radioLeer(char* buf, size_t tam, int& rssi, float& snr) {
  if (!LoRa.parsePacket()) return NADA;   // los paquetes con CRC malo se descartan solos
  size_t i = 0;
  while (LoRa.available() && i < tam - 1) buf[i++] = (char)LoRa.read();
  buf[i] = 0;
  while (LoRa.available()) LoRa.read();
  rssi = LoRa.packetRssi();
  snr = LoRa.packetSnr();
  return PAQUETE;
}

// ============================================================================
//  RADIO, versión 3: Arduino Uno / Nano + RFM95 (sin pantalla)
// ============================================================================
#else
#include <LoRa.h>
bool radioIniciar() {
  LoRa.setPins(10, 9, 2);
  if (!LoRa.begin(FRECUENCIA_HZ)) return false;
  LoRa.setSpreadingFactor(FACTOR_SF);
  LoRa.setSignalBandwidth(ANCHO_BANDA);
  LoRa.setCodingRate4(CODING_RATE);
  LoRa.setPreambleLength(PREAMBULO);
  LoRa.setSyncWord(PALABRA_SINCRONIA);
  LoRa.enableCrc();
  placaLoRa = "Arduino + RFM95";
  return true;
}
Lectura radioLeer(char* buf, size_t tam, int& rssi, float& snr) {
  if (!LoRa.parsePacket()) return NADA;
  size_t i = 0;
  while (LoRa.available() && i < tam - 1) buf[i++] = (char)LoRa.read();
  buf[i] = 0;
  while (LoRa.available()) LoRa.read();
  rssi = LoRa.packetRssi();
  snr = LoRa.packetSnr();
  return PAQUETE;
}
#endif

// ============================================================================
//  PANTALLA OLED (familia ESP32)
// ============================================================================
#if defined(ESP32)
#include <Wire.h>
#include <Adafruit_GFX.h>
#include <Adafruit_SSD1306.h>

// Pantallas SSD1306 posibles (SDA, SCL, RST, Vext; -1 = no existe)
struct PinesOled { const char* nombre; int8_t sda, scl, rst, vext; };
#if defined(CONFIG_IDF_TARGET_ESP32S3)
const PinesOled OLEDS[] = { {"Heltec V3", 17, 18, 21, 36} };   // Vext=36: LOW enciende la OLED
const int PIN_LED = 35;     // LED blanco de la Heltec V3
#else
const PinesOled OLEDS[] = {
  {"Heltec V2 / TTGO v1", 4, 15, 16, -1},
  {"TTGO LoRa32 v2.x",   21, 22, -1, -1},
};
const int PIN_LED = 25;     // LED de la Heltec V2 / TTGO
#endif
#define PANTALLA 1          // 0 = no usar pantalla
Adafruit_SSD1306 oled(128, 64, &Wire1, -1);
bool hayOled = false;
int8_t oledSda = -1, oledScl = -1;   // pines que ya usa la pantalla

void iniciarPantalla() {
#if PANTALLA
  for (const PinesOled& o : OLEDS) {
    if (o.vext >= 0) { pinMode(o.vext, OUTPUT); digitalWrite(o.vext, LOW); delay(50); }
    if (o.rst >= 0) {                 // pulso de reset de la pantalla
      pinMode(o.rst, OUTPUT);
      digitalWrite(o.rst, LOW);  delay(20);
      digitalWrite(o.rst, HIGH); delay(20);
    }
    Wire1.begin(o.sda, o.scl);
    Wire1.beginTransmission(0x3C);
    if (Wire1.endTransmission() == 0 && oled.begin(SSD1306_SWITCHCAPVCC, 0x3C, false)) {
      Wire1.setClock(400000);         // dibuja en ~25 ms: no estorba a la radio
      hayOled = true;
      oledSda = o.sda; oledScl = o.scl;
      Serial.print("# Pantalla OLED OK ("); Serial.print(o.nombre); Serial.println(")");
      oled.clearDisplay();
      oled.setTextColor(SSD1306_WHITE);
      oled.setTextSize(2);
      oled.setCursor(0, 0);
      oled.println("BASE");
      oled.setTextSize(1);
      oled.println();
      oled.println("Iniciando...");
      oled.display();
      return;
    }
    Wire1.end();                      // libera los pines
  }
#endif
}

// Diseño de 128x64 igual al del CanSat: título grande + 6 renglones de 8 px.
//   RX OK          BASE      <- "RX OK" / "NO RX" / "FALLA" (radio)
//                  #123      <- seq del último paquete
//   LoRa: OK 915MHz
//   RSSI:-87 SNR:9.2
//   Alt : 812.4 m
//   T: 18.9C P: 880.1
//   Fase: CAIDA
//   Hace: 0.4s N:123
void mostrarPantalla(bool radioLista) {
#if PANTALLA
  if (!hayOled) return;
  uint32_t ahora = millis();
  bool conSenal = tUltimoPaquete != 0 && ahora - tUltimoPaquete <= UMBRAL_SIN_SENAL_MS;
  oled.clearDisplay();
  oled.setTextSize(2);
  oled.setCursor(0, 0);
  if (!radioLista && !hayEspNow) oled.print("FALLA");
  else if (conSenal)   oled.print("RX OK");
  else                 oled.print("NO RX");
  oled.setTextSize(1);
  oled.setCursor(72, 0);  oled.print("BASE");
  oled.setCursor(72, 8);  oled.printf("#%s", ultSeq);
  oled.setCursor(0, 16);
  oled.printf("LoRa:%s ENOW:%s\n", radioLista ? "OK" : "FALLA", hayEspNow ? "OK" : "NO");
  if (tUltimoPaquete && ultimoPorEspNow) oled.printf("RSSI:%d (WiFi)\n", ultimoRssi);
  else if (tUltimoPaquete) oled.printf("RSSI:%d SNR:%.1f\n", ultimoRssi, ultimoSnr);
  else                oled.print("RSSI: --\n");
  oled.printf("Alt : %s m\n", ultAlt);
  oled.printf("T: %sC P: %s\n", ultTemp, ultPres);
  oled.printf("Fase: %s\n", ultEstado);
  if (tUltimoPaquete) {
    float hace = (ahora - tUltimoPaquete) / 1000.0;
    if (hace < 100) oled.printf("Hace: %.1fs N:%lu", hace, (unsigned long)paquetesRecibidos);
    else            oled.printf("Hace: %lus N:%lu", (unsigned long)hace, (unsigned long)paquetesRecibidos);
  } else {
    oled.print("Esperando al CanSat");
  }
  oled.display();
#endif
}
#else
const int PIN_LED = LED_BUILTIN;
void iniciarPantalla() {}
void mostrarPantalla(bool) {}
#endif

// ============================================================================

bool radioLista = false;

// ---------------------------------------------------------------- ESP-NOW
#if defined(ESP32)
// El WiFi entrega los paquetes en otra tarea: se guardan en una cola y loop() los procesa.
struct TramaEspNow { char txt[96]; int rssi; };
QueueHandle_t colaEspNow = nullptr;

void alRecibirEspNow(const esp_now_recv_info_t* info, const uint8_t* datos, int len) {
  TramaEspNow t;
  len = min(len, (int)sizeof t.txt - 1);
  memcpy(t.txt, datos, len);
  t.txt[len] = 0;
  t.rssi = info->rx_ctrl ? info->rx_ctrl->rssi : 0;
  xQueueSend(colaEspNow, &t, 0);
}

bool iniciarEspNow() {
  colaEspNow = xQueueCreate(16, sizeof(TramaEspNow));
  WiFi.mode(WIFI_STA);
  WiFi.disconnect();
  esp_wifi_set_protocol(WIFI_IF_STA, WIFI_PROTOCOL_LR);   // largo alcance (solo entre ESP32)
  esp_wifi_set_channel(CANAL_ESPNOW, WIFI_SECOND_CHAN_NONE);
  if (esp_now_init() != ESP_OK) return false;
  esp_now_register_recv_cb(alRecibirEspNow);
  Serial.printf("# ESP-NOW OK (WiFi largo alcance, canal %d)\n", CANAL_ESPNOW);
  return true;
}
#endif

bool configurarRadio() {
  if (!radioIniciar()) return false;
  Serial.println("# Estacion terrena lista, esperando paquetes CS2...");
  return true;
}

// Copia el campo `n` (0 = primero) de una línea "a,b,c" en `dst`.
void copiarCampo(const char* linea, int n, char* dst, size_t tam) {
  const char* p = linea;
  for (int i = 0; i < n && p; i++) {
    p = strchr(p, ',');
    if (p) p++;
  }
  size_t i = 0;
  if (p) while (*p && *p != ',' && i < tam - 1) dst[i++] = *p++;
  dst[i] = 0;
  if (i == 0 && tam > 1) { dst[0] = '-'; dst[1] = 0; }
}

void imprimirLatido() {
  Serial.print("# RX: radio ");
  Serial.print(radioLista ? "OK" : "FALLA");
  Serial.print(", ESP-NOW ");
  Serial.print(hayEspNow ? "OK" : "NO");
  Serial.print(", ");
  Serial.print(paquetesRecibidos);
  Serial.print(" paquetes (LoRa ");
  Serial.print(paquetesLoRa);
  Serial.print(", WiFi ");
  Serial.print(paquetesEspNow);
  Serial.print(")");
  if (erroresCrc)     { Serial.print(", "); Serial.print(erroresCrc);     Serial.print(" con error CRC"); }
  if (paquetesAjenos) { Serial.print(", "); Serial.print(paquetesAjenos); Serial.print(" ajenos"); }
  if (tUltimoPaquete) {
    Serial.print(", ultimo hace ");
    Serial.print((millis() - tUltimoPaquete) / 1000.0, 1);
    Serial.print(" s");
  }
  Serial.println();
}

void setup() {
  Serial.begin(115200);
  delay(300);
  pinMode(PIN_LED, OUTPUT);
  Serial.println();
  Serial.println("# === Estacion terrena (receptor LoRa) ===");
  iniciarPantalla();
  radioLista = configurarRadio();
#if defined(ESP32)
  hayEspNow = iniciarEspNow();
  if (!hayEspNow) Serial.println("# ERROR: ESP-NOW no inicia");
#endif
  mostrarPantalla(radioLista);
}

// Imprime un paquete "CS2,..." para el dashboard. snr < -100 = no hay SNR (ESP-NOW).
void procesarTrama(const char* buf, int rssi, float snr, bool porEspNow) {
  // Solo los paquetes de nuestra carga secundaria; el resto se ignora.
  if (strncmp(buf, "CS2,", 4) != 0) { paquetesAjenos++; return; }
  const char* datos = buf + 4;     // quita el prefijo "CS2,"

  if (porEspNow) paquetesEspNow++; else paquetesLoRa++;
  long seq = atol(datos);
  if (seq == ultimoSeqImpreso) return;   // ya llegó por el otro canal
  ultimoSeqImpreso = seq;

  Serial.print(datos);
  Serial.print(",RSSI=");
  Serial.print(rssi);
  if (snr > -100) { Serial.print(",SNR="); Serial.print(snr, 2); }
  Serial.println();

  paquetesRecibidos++;
  tUltimoPaquete = millis();
  if (tUltimoPaquete == 0) tUltimoPaquete = 1;  // 0 significa "ninguno"
  ultimoRssi = rssi;
  ultimoSnr = snr;
  ultimoPorEspNow = porEspNow;
  // Campos: seq,t_ms,alt_m,temp_c,presion_hpa,ESTADO
  copiarCampo(datos, 0, ultSeq, sizeof ultSeq);
  copiarCampo(datos, 2, ultAlt, sizeof ultAlt);
  copiarCampo(datos, 3, ultTemp, sizeof ultTemp);
  copiarCampo(datos, 4, ultPres, sizeof ultPres);
  copiarCampo(datos, 5, ultEstado, sizeof ultEstado);
  digitalWrite(PIN_LED, HIGH);
}

void loop() {
  uint32_t ahora = millis();

  static uint32_t tLatido = 0, tPantalla = 0, tReintento = 0, tLed = 0;
  if (ahora - tLatido >= INTERVALO_LATIDO_MS) { tLatido = ahora; imprimirLatido(); }
  if (ahora - tPantalla >= INTERVALO_PANTALLA_MS) { tPantalla = ahora; mostrarPantalla(radioLista); }
  if (tLed && ahora - tLed >= 50) { digitalWrite(PIN_LED, LOW); tLed = 0; }

#if defined(ESP32)
  TramaEspNow t;
  while (hayEspNow && xQueueReceive(colaEspNow, &t, 0) == pdTRUE) {
    procesarTrama(t.txt, t.rssi, -999, true);
    tLed = millis() | 1;
  }
#endif

  // Si la radio no respondió, reintentar cada 3 s (no hace falta reiniciar la placa).
  if (!radioLista) {
    if (ahora - tReintento >= 3000) {
      tReintento = ahora;
      Serial.println("# ERROR: LoRa no responde (radio, 3.3 V, antena). Reintentando...");
      radioLista = configurarRadio();
    }
    return;
  }

  char buf[96];
  int rssi = 0;
  float snr = 0;
  Lectura r = radioLeer(buf, sizeof buf, rssi, snr);
  if (r == NADA) return;
  if (r == ERROR_CRC) { erroresCrc++; return; }
  procesarTrama(buf, rssi, snr, false);
  tLed = millis() | 1;
}
