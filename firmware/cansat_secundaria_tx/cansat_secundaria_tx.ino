/*
 * ============================================================================
 *  CANSAT - CARGA SECUNDARIA (TRANSMISOR LoRa)  -  ESP32 + BMP180 + SX127x
 * ============================================================================
 *
 *  Qué hace:
 *   1. Al encender mide la presión del suelo  -> ese punto es "0 metros".
 *   2. Cada 500 ms envía por LoRa:  presión, temperatura, altura y estado.
 *   3. Detecta solo las fases del vuelo:
 *        ESPERA     -> en el suelo o subiendo
 *        CAIDA      -> empezó a bajar (después de haber subido más de 30 m)
 *        SEPARACION -> bajó de 100 m: el servo libera la carga secundaria
 *        ATERRIZADO -> la altura dejó de cambiar (está en el suelo)
 *   4. Después de aterrizar transmite 10 segundos más y se apaga la radio.
 *
 *  Paquete que se envía (texto):
 *      CS2,seq,t_ms,alt_m,temp_c,presion_hpa,ESTADO
 *      ej: CS2,57,28500,812.40,18.95,880.12,CAIDA
 *  El receptor de la base terrestre (ESP32 + LoRa) quita "CS2," y agrega
 *  ",RSSI=-xx,SNR=y.y", que es el formato que espera el dashboard
 *  (base_terrestre/app/parser.py).
 *
 *  Placa en el IDE:  "ESP32 Dev Module"   (Herramientas -> Placa -> esp32)
 *  Bibliotecas (Herramientas -> Administrar bibliotecas):
 *      - "LoRa" de Sandeep Mistry
 *      - "Adafruit BMP085 Library" (sirve para el BMP180)
 *
 *  Monitor Serie a 115200 baudios para ver lo que pasa.
 * ============================================================================
 */
#include <SPI.h>
#include <Wire.h>
#include <LoRa.h>
#include <Adafruit_BMP085.h>
#include <Adafruit_GFX.h>
#include <Adafruit_SSD1306.h>
#include <WiFi.h>
#include <esp_now.h>
#include <esp_wifi.h>
#include <LittleFS.h>

// ============================ CONFIGURACIÓN =================================

// 1 = prueba en mesa: inventa un vuelo completo de ~2 min (no necesitas tirarlo).
// 0 = VUELO REAL: usa el BMP180.   ¡Pon 0 antes del lanzamiento!
#ifndef SIMULAR
#define SIMULAR 0
#endif

// 1 = PRUEBA DEL SERVO: no hay vuelo, solo mueves el servo desde el Monitor Serie
//     (115200) para ver que funciona y calibrar las posiciones. Comandos:
//       l = liberar   b = bloquear   c = 5 ciclos bloquear/liberar
//       un número (544-2400) = mover a esos microsegundos, ej: 1350
// 0 = programa normal.   ¡Pon 0 antes del lanzamiento!
#ifndef PRUEBA_SERVO
#define PRUEBA_SERVO 0
#endif

// Frecuencia: DEBE coincidir con tu módulo y con el receptor.
//   Módulo marcado 433 MHz (SX1278 / Ra-02) -> 433E6
//   Módulo marcado 868/915 MHz (SX1276)     -> 915E6
const long FRECUENCIA_HZ = 915E6;   // Heltec V2 915 MHz + RFM95 (debe ser igual en TX y RX)

// Parámetros de radio (iguales en el receptor)
const int  FACTOR_SF   = 7;
const long ANCHO_BANDA = 250E3;
const int  CODING_RATE = 5;     // 4/5
#ifndef POTENCIA_DBM
#define POTENCIA_DBM 17   // dBm de transmision (2-20). Para pruebas en mesa basta 2.
#endif

// Canal de respaldo por WiFi (ESP-NOW, modo largo alcance). Usa la antena WiFi
// de la placa, NO la radio LoRa. Debe ser igual en el receptor.
#define USAR_ESPNOW 1
const uint8_t CANAL_ESPNOW = 1;

const uint32_t INTERVALO_TX_MS        = 500;    // un paquete cada 0.5 s
const uint32_t TX_TRAS_ATERRIZAR_MS   = 10000;  // seguir transmitiendo 10 s en el suelo

const float ALT_ARMADO_M        = 30.0;   // hay que subir más que esto para "armar" la detección de caída
const float MARGEN_CAIDA_M      = 10.0;   // bajar esto desde la altura máxima = CAIDA
const float ALT_SEPARACION_M    = 100.0;  // altura a la que el servo separa primaria y secundaria
const float VARIACION_SUELO_M   = 1.5;    // si en 3 s la altura cambia menos que esto = quieto
const uint32_t MIN_DESCENSO_MS  = 5000;   // tiempo mínimo cayendo antes de aceptar ATERRIZADO

// Combinaciones de pines LoRa más comunes en ESP32. El programa prueba todas
// y se queda con la que responde. Si tu cableado es otro, agrégalo aquí.
struct PinesLoRa { const char* nombre; int8_t sck, miso, mosi, ss, rst, dio0; };
const PinesLoRa CANDIDATOS[] = {
  {"Heltec WiFi LoRa 32 V2 / TTGO LoRa32", 5, 19, 27, 18, 14, 26},
  {"TTGO T3 v1.6 / LoRa32 v2.1",           5, 19, 27, 18, 23, 26},
  {"ESP32 DevKit + Ra-01/Ra-02 (SS=5)",   18, 19, 23,  5, 14,  2},
  {"ESP32 DevKit + Ra-01/Ra-02 (SS=15)",  18, 19, 23, 15, 14,  2},
};

// Pines I2C del BMP180 a probar (SDA, SCL)
const int8_t PINES_I2C[][2] = { {21, 22} };

// Pantalla OLED integrada de la Heltec V2 (bus I2C propio: SDA=4, SCL=15, RST=16)
#define PANTALLA 1          // 0 = apagarla (ahorra un poco de batería)
const int OLED_SDA = 4, OLED_SCL = 15, OLED_RST = 16;
const int PIN_LED = 25;     // LED blanco de la Heltec: parpadea en cada envío

// Servo de separación (SG90 o similar). Señal -> GPIO33.
// Alimentación del servo: 5V y GND de la Heltec (NO 3V3). GND común.
// Calibra con el mecanismo real (ver abajo).
const int PIN_SERVO        = 33;
//
// SG90 (9 g): 1.8 kg·cm a 4.8 V (~2.2 a 6 V), 0.10 s/60° (0.08 a 6 V), máx. 6 V.
// La FUERZA y la VELOCIDAD las pone el voltaje, no el programa: el pulso solo
// dice a qué ángulo ir, y el servo siempre va a toda velocidad y con toda su
// fuerza. Lo que sí controla el programa es el RECORRIDO: aquí se usa el
// recorrido completo (544-2400 µs ≈ 0°-180°, los límites seguros del SG90).
// Si el mecanismo choca antes de llegar (el servo zumba y se calienta), acerca
// estos valores hacia 1500 hasta que deje de zumbar.
const int SERVO_MIN_US = 544;         // tope seguro del SG90 (≈ 0°)
const int SERVO_MAX_US = 2400;        // tope seguro del SG90 (≈ 180°)
const int SERVO_BLOQUEADO_US = SERVO_MIN_US;  // posición que SUJETA la carga secundaria
const int SERVO_LIBERADO_US  = SERVO_MAX_US;  // posición que la SUELTA

// ============================================================================

Adafruit_BMP085 bmp;
bool hayBmp = false;
bool hayLoRa = false;
bool hayEspNow = false;
bool hayOled = false;
Adafruit_SSD1306 oled(128, 64, &Wire1, OLED_RST);

float p0Pa = 101325.0;     // presión del suelo (referencia de 0 m)
float altFiltrada = 0;
float altMaxima = 0;
float tempC = 0, presionPa = 101325.0;

enum Estado { ESPERA, CAIDA, SEPARACION, ATERRIZADO };
Estado estado = ESPERA;
const char* NOMBRE_ESTADO[] = {"ESPERA", "CAIDA", "SEPARACION", "ATERRIZADO"};
bool armado = false;
uint32_t tInicioDescenso = 0, tAterrizaje = 0;
bool transmisionTerminada = false;
bool servoLiberado = false;
float altSeparacion = 0;    // altura a la que realmente se separó

// Historial de altura de los últimos 3 s (12 muestras cada 250 ms)
const int N_HIST = 12;
float historial[N_HIST];
int idxHist = 0;
bool historialLleno = false;

uint32_t seq = 0;
uint32_t tUltimaTx = 0, tUltimaMuestra = 0, tUltimoHist = 0;

// ---------------------------------------------------------------- LoRa

// Lee el registro de versión del chip (0x42). Un SX1276/77/78 responde 0x12.
uint8_t leerVersionLoRa(const PinesLoRa& p) {
  SPI.end();
  SPI.begin(p.sck, p.miso, p.mosi, p.ss);
  pinMode(p.ss, OUTPUT);
  digitalWrite(p.ss, HIGH);
  pinMode(p.rst, OUTPUT);
  digitalWrite(p.rst, LOW);  delay(10);
  digitalWrite(p.rst, HIGH); delay(100);   // el chip necesita tiempo para despertar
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

bool iniciarLoRa() {
  for (const PinesLoRa& p : CANDIDATOS) {
    uint8_t v = leerVersionLoRa(p);
    Serial.printf("  Probando %-40s -> version 0x%02X\n", p.nombre, v);
    if (v != 0x12) continue;
    LoRa.setPins(p.ss, p.rst, p.dio0);
    if (!LoRa.begin(FRECUENCIA_HZ)) continue;
    LoRa.setSpreadingFactor(FACTOR_SF);
    LoRa.setSignalBandwidth(ANCHO_BANDA);
    LoRa.setCodingRate4(CODING_RATE);
    LoRa.enableCrc();
    LoRa.setTxPower(POTENCIA_DBM);
    Serial.printf("LoRa OK en: %s  (SS=%d RST=%d)  %.0f MHz\n",
                  p.nombre, p.ss, p.rst, FRECUENCIA_HZ / 1e6);
    return true;
  }
  SPI.end();
  return false;
}

// ---------------------------------------------------------------- ESP-NOW

const uint8_t DIFUSION[6] = {0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF};  // a cualquier receptor

bool iniciarEspNow() {
#if USAR_ESPNOW
  WiFi.mode(WIFI_STA);
  WiFi.disconnect();
  esp_wifi_set_protocol(WIFI_IF_STA, WIFI_PROTOCOL_LR);   // largo alcance (solo entre ESP32)
  esp_wifi_set_channel(CANAL_ESPNOW, WIFI_SECOND_CHAN_NONE);
  WiFi.setTxPower(WIFI_POWER_19_5dBm);                    // potencia máxima del WiFi
  if (esp_now_init() != ESP_OK) return false;
  esp_now_peer_info_t par = {};
  memcpy(par.peer_addr, DIFUSION, 6);
  par.channel = CANAL_ESPNOW;
  par.ifidx = WIFI_IF_STA;
  if (esp_now_add_peer(&par) != ESP_OK) return false;
  Serial.printf("ESP-NOW OK (WiFi largo alcance, canal %d)\n", CANAL_ESPNOW);
  return true;
#else
  return false;
#endif
}

void apagarEspNow() {
  if (!hayEspNow) return;
  esp_now_deinit();
  WiFi.mode(WIFI_OFF);
  hayEspNow = false;
}

// ---------------------------------------------------------------- memoria interna
//
// Cada paquete se guarda también en la flash del ESP32 (LittleFS, ~1.3 MB):
// así, aunque se pierda la señal, el vuelo completo se recupera por USB.
// Un archivo por encendido: /vuelo_001.csv, /vuelo_002.csv, ...
// Un vuelo de 10 min ocupa ~55 KB. Si queda poco espacio se borran los más viejos.
//
// Comandos por el Monitor Serie (115200) para recuperarlos:
//   lista           -> archivos guardados y espacio libre
//   leer N          -> imprime el archivo vuelo_N
//   borrar todo     -> borra todos los vuelos (pide escribirlo completo)
// O más fácil: herramientas/descargar_memoria.py (los baja todos a la laptop).

#define GUARDAR_EN_MEMORIA 1
const size_t MEMORIA_MINIMA_LIBRE = 150 * 1024;   // bytes que siempre deben quedar libres
const uint32_t INTERVALO_GUARDADO_MS = 2000;      // si se va la corriente se pierden ≤ 2 s

bool hayMemoria = false;
File archivoVuelo;
char nombreVuelo[24] = "";
uint32_t tUltimoGuardado = 0;

int numeroDeArchivo(const char* nombre) {        // "vuelo_012.csv" -> 12, otro -> -1
  const char* b = strrchr(nombre, '/'); b = b ? b + 1 : nombre;
  int n;
  return sscanf(b, "vuelo_%d.csv", &n) == 1 ? n : -1;
}

// Busca el número más bajo y el más alto de los vuelos guardados.
void rangoVuelos(int& menor, int& mayor) {
  menor = -1; mayor = 0;
  File dir = LittleFS.open("/");
  for (File f = dir.openNextFile(); f; f = dir.openNextFile()) {
    int n = numeroDeArchivo(f.name());
    if (n < 0) continue;
    if (n > mayor) mayor = n;
    if (menor < 0 || n < menor) menor = n;
  }
}

void hacerEspacio() {
  for (int i = 0; i < 50; i++) {
    if (LittleFS.totalBytes() - LittleFS.usedBytes() >= MEMORIA_MINIMA_LIBRE) return;
    int menor, mayor;
    rangoVuelos(menor, mayor);
    if (menor < 0) return;
    char viejo[24];
    snprintf(viejo, sizeof viejo, "/vuelo_%03d.csv", menor);
    LittleFS.remove(viejo);
    Serial.printf("Memoria casi llena: borrado %s\n", viejo);
  }
}

bool iniciarMemoria() {
#if GUARDAR_EN_MEMORIA && !PRUEBA_SERVO
  if (!LittleFS.begin(true)) return false;   // true = la formatea si nunca se usó
  hacerEspacio();
  int menor, mayor;
  rangoVuelos(menor, mayor);
  snprintf(nombreVuelo, sizeof nombreVuelo, "/vuelo_%03d.csv", mayor + 1);
  archivoVuelo = LittleFS.open(nombreVuelo, "w");
  if (!archivoVuelo) return false;
  archivoVuelo.printf("# CanSat %s, %s\n", nombreVuelo + 1, SIMULAR ? "SIMULADO" : "REAL");
  archivoVuelo.println("# seq,t_ms,alt_m,temp_c,presion_hpa,estado");
  archivoVuelo.flush();
  Serial.printf("Memoria OK: guardando en %s (libre %u KB)\n", nombreVuelo,
                (unsigned)((LittleFS.totalBytes() - LittleFS.usedBytes()) / 1024));
  return true;
#else
  return false;
#endif
}

// Guarda una línea (paquete o evento "# ...").
void guardar(const char* linea) {
  if (!hayMemoria) return;
  if (LittleFS.totalBytes() - LittleFS.usedBytes() < 8 * 1024) return;  // llena: no arriesgar
  archivoVuelo.println(linea);
  if (millis() - tUltimoGuardado >= INTERVALO_GUARDADO_MS) {
    tUltimoGuardado = millis();
    archivoVuelo.flush();
  }
}

void guardarEvento(const char* fmt, ...) {
  char txt[96] = "# ";
  va_list args; va_start(args, fmt);
  vsnprintf(txt + 2, sizeof txt - 2, fmt, args);
  va_end(args);
  guardar(txt);
  if (hayMemoria) archivoVuelo.flush();       // los eventos se guardan al instante
}

void cerrarMemoria() {
  if (!hayMemoria) return;
  archivoVuelo.close();
  hayMemoria = false;
}

void comandoLista() {
  if (!LittleFS.begin(false)) { Serial.println("MEMORIA NO DISPONIBLE"); return; }
  Serial.println(">>>LISTA");
  File dir = LittleFS.open("/");
  for (File f = dir.openNextFile(); f; f = dir.openNextFile())
    if (numeroDeArchivo(f.name()) >= 0) Serial.printf("ARCHIVO %s %u\n", f.name(), (unsigned)f.size());
  Serial.printf("LIBRE %u KB de %u KB\n",
                (unsigned)((LittleFS.totalBytes() - LittleFS.usedBytes()) / 1024),
                (unsigned)(LittleFS.totalBytes() / 1024));
  Serial.println("<<<FIN");
}

void comandoLeer(int n) {
  char nombre[24];
  snprintf(nombre, sizeof nombre, "/vuelo_%03d.csv", n);
  if (hayMemoria) archivoVuelo.flush();
  File f = LittleFS.open(nombre, "r");
  if (!f) { Serial.printf("NO EXISTE %s\n", nombre); return; }
  Serial.printf(">>>ARCHIVO %s %u\n", nombre + 1, (unsigned)f.size());
  uint8_t buf[256];
  while (f.available()) { size_t k = f.read(buf, sizeof buf); Serial.write(buf, k); }
  f.close();
  Serial.println("<<<FIN");
}

// Lee comandos del Monitor Serie (no bloquea).
void atenderSerial() {
  static String linea;
  while (Serial.available()) {
    char ch = Serial.read();
    if (ch != '\n' && ch != '\r') { if (linea.length() < 40) linea += ch; continue; }
    linea.trim();
    if (linea == "lista") comandoLista();
    else if (linea.startsWith("leer ")) comandoLeer(linea.substring(5).toInt());
    else if (linea == "borrar todo") {
      cerrarMemoria();
      File dir = LittleFS.open("/");
      String nombres[64]; int k = 0;
      for (File f = dir.openNextFile(); f && k < 64; f = dir.openNextFile())
        if (numeroDeArchivo(f.name()) >= 0) nombres[k++] = String("/") + f.name();
      for (int i = 0; i < k; i++) LittleFS.remove(nombres[i]);
      Serial.printf("Borrados %d vuelos. Reinicia (RST) para empezar a guardar de nuevo.\n", k);
    } else if (linea.length()) {
      Serial.println("Comandos: lista | leer N | borrar todo");
    }
    linea = "";
  }
}

// ---------------------------------------------------------------- BMP180

bool iniciarBmp() {
  for (auto& par : PINES_I2C) {
    Wire.end();
    Wire.begin(par[0], par[1]);
    if (bmp.begin()) {
      Serial.printf("BMP180 OK (SDA=%d, SCL=%d)\n", par[0], par[1]);
      return true;
    }
  }
  return false;
}

float alturaDesdePresion(float pa) {
  return 44330.0 * (1.0 - pow(pa / p0Pa, 0.1903));
}

#if SIMULAR
// Vuelo inventado: 10 s en el suelo, sube a 1000 m, cae rápido hasta 200 m,
// luego baja lento con paracaídas hasta el suelo.
float alturaSimulada(uint32_t ms) {
  float t = ms / 1000.0;
  float a;
  if (t < 10)       a = 0;
  else if (t < 20)  a = (t - 10) * 100.0;              // subida
  else if (t < 25)  a = 1000;                          // espera arriba
  else if (t < 65)  a = 1000 - (t - 25) * 20.0;        // caída libre 20 m/s
  else              a = max(0.0f, 200 - (t - 65) * 6.0f); // paracaídas 6 m/s
  return a + random(-30, 31) / 100.0;                  // ruido de ±0.3 m
}
#endif

void tomarMuestra() {
#if SIMULAR
  float alt = alturaSimulada(millis());
  presionPa = p0Pa * pow(1.0 - alt / 44330.0, 5.255);
  tempC = 25.0 - 0.0065 * alt;
#else
  if (!hayBmp) return;
  tempC = bmp.readTemperature();
  presionPa = bmp.readPressure();
  float alt = alturaDesdePresion(presionPa);
#endif
  // Filtro suave para quitar ruido del sensor
  altFiltrada = altFiltrada * 0.7 + alt * 0.3;
}

// ---------------------------------------------------------------- servo

// Pulso de servo con el PWM del ESP32 (50 Hz, 16 bits): no necesita biblioteca.
void moverServo(int microsegundos) {
  microsegundos = constrain(microsegundos, SERVO_MIN_US, SERVO_MAX_US);  // no forzar los topes internos
  ledcWrite(PIN_SERVO, (uint32_t)microsegundos * 65535UL / 20000UL);
}

#if PRUEBA_SERVO
void pantallaServo(const char* txt, int us) {
#if PANTALLA
  if (!hayOled) return;
  oled.clearDisplay();
  oled.setTextSize(1); oled.setCursor(0, 0);  oled.print("PRUEBA SERVO");
  oled.setTextSize(2); oled.setCursor(0, 16); oled.print(txt);
  oled.setCursor(0, 40); oled.printf("%d us", us);
  oled.display();
#endif
}

void irA(const char* txt, int us) {
  moverServo(us);
  Serial.printf("Servo -> %s (%d us)\n", txt, us);
  pantallaServo(txt, us);
}

// Nunca regresa: el CanSat queda solo como probador de servo.
void modoPruebaServo() {
  iniciarPantalla();
  Serial.println("\n*** MODO PRUEBA DE SERVO (PRUEBA_SERVO=1) ***");
  Serial.println("Comandos: l=liberar  b=bloquear  c=5 ciclos  544-2400=mover a esos us");
  irA("BLOQUEADO", SERVO_BLOQUEADO_US);
  String linea;
  while (true) {
    while (Serial.available()) {
      char ch = Serial.read();
      if (ch != '\n' && ch != '\r') { linea += ch; continue; }
      linea.trim();
      if (linea == "l" || linea == "L")      irA("LIBERADO", SERVO_LIBERADO_US);
      else if (linea == "b" || linea == "B") irA("BLOQUEADO", SERVO_BLOQUEADO_US);
      else if (linea == "c" || linea == "C") {
        for (int i = 1; i <= 5; i++) {
          Serial.printf("Ciclo %d/5\n", i);
          irA("LIBERADO", SERVO_LIBERADO_US);  delay(1500);
          irA("BLOQUEADO", SERVO_BLOQUEADO_US); delay(1500);
        }
        Serial.println("Ciclos terminados. Si el ESP32 no se reinicio, la alimentacion esta bien.");
      } else if (linea.length()) {
        int us = linea.toInt();
        if (us >= SERVO_MIN_US && us <= SERVO_MAX_US) irA("MANUAL", us);
        else Serial.printf("No entendi. Usa l, b, c o un numero entre %d y %d.\n", SERVO_MIN_US, SERVO_MAX_US);
      }
      linea = "";
    }
    delay(10);
  }
}
#endif

void liberarCarga(const char* motivo) {
  if (servoLiberado) return;
  moverServo(SERVO_LIBERADO_US);
  servoLiberado = true;
  altSeparacion = altFiltrada;
  Serial.printf("### SEPARACION (%s) a %.1f m: servo activado ###\n", motivo, altFiltrada);
  guardarEvento("SEPARACION (%s) a %.1f m, t=%lu ms", motivo, altFiltrada, (unsigned long)millis());
}

// ---------------------------------------------------------------- estados

float variacionUltimos3s() {
  if (!historialLleno) return 999;
  float mn = historial[0], mx = historial[0];
  for (int i = 1; i < N_HIST; i++) { mn = min(mn, historial[i]); mx = max(mx, historial[i]); }
  return mx - mn;
}

void actualizarEstado() {
  uint32_t ahora = millis();
  if (altFiltrada > altMaxima) altMaxima = altFiltrada;
  if (altMaxima > ALT_ARMADO_M) armado = true;

  switch (estado) {
    case ESPERA:
      if (armado && altFiltrada < altMaxima - MARGEN_CAIDA_M) {
        estado = CAIDA;
        tInicioDescenso = ahora;
      }
      break;
    case CAIDA:
      if (altFiltrada <= ALT_SEPARACION_M) {
        estado = SEPARACION;
        liberarCarga("altura");
      }
      // (sin break: también puede aterrizar directo desde CAIDA)
    case SEPARACION:
      if (ahora - tInicioDescenso > MIN_DESCENSO_MS &&
          variacionUltimos3s() < VARIACION_SUELO_M) {
        liberarCarga("respaldo al tocar suelo");  // por si nunca cruzó los 100 m
        estado = ATERRIZADO;
        tAterrizaje = ahora;
        Serial.println("### ATERRIZADO: transmitiendo 10 s más ###");
        guardarEvento("ATERRIZADO t=%lu ms, altura maxima %.1f m", (unsigned long)ahora, altMaxima);
      }
      break;
    case ATERRIZADO:
      break;
  }
}

// ---------------------------------------------------------------- envío

void enviarPaquete() {
  char trama[80];
  snprintf(trama, sizeof trama, "CS2,%lu,%lu,%.2f,%.2f,%.2f,%s",
           (unsigned long)seq++, (unsigned long)millis(),
           altFiltrada, tempC, presionPa / 100.0, NOMBRE_ESTADO[estado]);
  // Envío asíncrono: si la radio falla, el programa NO se queda congelado esperando.
  if (hayLoRa && LoRa.beginPacket()) {
    LoRa.print(trama);
    LoRa.endPacket(true);
    digitalWrite(PIN_LED, HIGH);
  }
  if (hayEspNow && esp_now_send(DIFUSION, (const uint8_t*)trama, strlen(trama)) == ESP_OK)
    digitalWrite(PIN_LED, HIGH);
  Serial.println(trama);
  guardar(trama + 4);   // sin el "CS2,"
}

// ---------------------------------------------------------------- pantalla

void iniciarPantalla() {
#if PANTALLA
  Wire1.begin(OLED_SDA, OLED_SCL);
  bool ok = oled.begin(SSD1306_SWITCHCAPVCC, 0x3C);   // también la reinicia con RST
  Wire1.beginTransmission(0x3C);
  hayOled = ok && (Wire1.endTransmission() == 0);     // ¿respondió de verdad?
  Serial.println(hayOled ? "Pantalla OLED OK" : "Pantalla OLED no encontrada");
  if (!hayOled) return;
  oled.clearDisplay();
  oled.setTextColor(SSD1306_WHITE);
  oled.setTextSize(2);
  oled.setCursor(0, 0);
  oled.println("CanSat");
  oled.setTextSize(1);
  oled.println();
  oled.println("Iniciando...");
  oled.display();
#endif
}

void mostrarPantalla() {
#if PANTALLA
  if (!hayOled) return;
  oled.clearDisplay();
  oled.setTextSize(2);
  oled.setCursor(0, 0);
  if (transmisionTerminada)      oled.print("FIN");
  else if ((hayLoRa || hayEspNow) && hayBmp) oled.print("OK");
  else                           oled.print("FALLA");
  oled.setTextSize(1);
  oled.setCursor(72, 0);  oled.print(SIMULAR ? "SIMULADO" : "REAL");
  oled.setCursor(72, 8);  oled.printf("#%lu", (unsigned long)seq);
  oled.setCursor(0, 16);   // 16 + 6 renglones x 8 px = 64: el último no se corta
  oled.printf("LoRa:%s ENOW:%s\n", hayLoRa ? "OK" : "FALLA", hayEspNow ? "OK" : "NO");
  oled.printf("BMP:%s MEM:%s\n", hayBmp ? "OK" : "FALLA", hayMemoria ? "OK" : "NO");
  oled.printf("Alt : %.1f m\n", altFiltrada);
  oled.printf("T: %.1fC P: %.1f\n", tempC, presionPa / 100.0);
  oled.printf("Fase: %s\n", transmisionTerminada ? "RADIO APAGADA" : NOMBRE_ESTADO[estado]);
  if (servoLiberado) oled.printf("Servo: LIBRE %.0fm", altSeparacion);
  else               oled.print("Servo: BLOQUEADO");
  oled.display();
#endif
}

// ============================================================================

void setup() {
  Serial.begin(115200);
  delay(500);
  pinMode(PIN_LED, OUTPUT);
  ledcAttach(PIN_SERVO, 50, 16);          // servo: 50 Hz
  moverServo(SERVO_BLOQUEADO_US);         // sujetar la carga desde el arranque
#if PRUEBA_SERVO
  modoPruebaServo();                      // no regresa
#endif
  Serial.println("\n=== CanSat carga secundaria ===");
  iniciarPantalla();
#if SIMULAR
  Serial.println("*** MODO SIMULACION (SIMULAR=1): datos inventados ***");
#endif

  Serial.println("Buscando modulo LoRa...");
  for (int intento = 1; intento <= 5 && !hayLoRa; intento++) {
    hayLoRa = iniciarLoRa();
    if (!hayLoRa) { Serial.printf("  Intento %d fallido, reintentando...\n", intento); delay(300); }
  }
  if (!hayLoRa) Serial.println("ERROR: no se encontro el LoRa. Seguire reintentando cada 3 s.");

  hayEspNow = iniciarEspNow();
  if (!hayEspNow) Serial.println("ERROR: ESP-NOW no inicia.");

  hayBmp = iniciarBmp();
  if (!hayBmp) Serial.println("ERROR: no se encontro el BMP180 (revisa SDA/SCL).");

#if !SIMULAR
  // Presión del suelo = promedio de 20 lecturas  -> 0 m
  if (hayBmp) {
    float s = 0;
    for (int i = 0; i < 20; i++) { s += bmp.readPressure(); delay(50); }
    p0Pa = s / 20.0;
    Serial.printf("Presion de referencia (suelo): %.2f hPa\n", p0Pa / 100.0);
  }
#endif
  altFiltrada = 0;
  hayMemoria = iniciarMemoria();
  if (!hayMemoria) Serial.println("ERROR: no se pudo usar la memoria interna (los datos no se guardan).");
  else guardarEvento("presion suelo %.2f hPa, LoRa %s, ESP-NOW %s, BMP %s", p0Pa / 100.0,
                     hayLoRa ? "OK" : "FALLA", hayEspNow ? "OK" : "NO", hayBmp ? "OK" : "FALLA");
  Serial.println("Formato: CS2,seq,t_ms,alt_m,temp_c,presion_hpa,estado");
}

void loop() {
  atenderSerial();                 // comandos para descargar la memoria
  if (transmisionTerminada) { delay(20); return; }

  // Si la radio no respondió al arrancar, reintentar. Cada intento CONGELA el
  // programa ~1 s (no mide ni transmite), así que solo se hace en el suelo
  // (ESPERA, sin haber subido aún) y cada 30 s. En vuelo manda ESP-NOW.
  static uint32_t tReintentoLoRa = 0;
  if (!hayLoRa && estado == ESPERA && !armado && millis() - tReintentoLoRa >= 30000) {
    tReintentoLoRa = millis();
    hayLoRa = iniciarLoRa();
  }

  uint32_t ahora = millis();

  if (ahora - tUltimaMuestra >= 100) {           // 10 lecturas por segundo
    tUltimaMuestra = ahora;
    tomarMuestra();
    actualizarEstado();
  }

  if (ahora - tUltimoHist >= 250) {              // historial para detectar el suelo
    tUltimoHist = ahora;
    historial[idxHist] = altFiltrada;
    idxHist = (idxHist + 1) % N_HIST;
    if (idxHist == 0) historialLleno = true;
  }

  if (ahora - tUltimaTx >= INTERVALO_TX_MS) {
    tUltimaTx = ahora;
    enviarPaquete();
    mostrarPantalla();
  }
  if (ahora - tUltimaTx >= 50) digitalWrite(PIN_LED, LOW);   // parpadeo corto

  if (estado == ATERRIZADO && ahora - tAterrizaje >= TX_TRAS_ATERRIZAR_MS) {
    enviarPaquete();  // último paquete
    if (hayLoRa) LoRa.sleep();
    apagarEspNow();
    guardarEvento("FIN de la mision, t=%lu ms", (unsigned long)millis());
    cerrarMemoria();
    transmisionTerminada = true;
    Serial.println("### Fin de la mision: radio apagada. Pulsa EN/RST para reiniciar. ###");
    mostrarPantalla();
  }
}
