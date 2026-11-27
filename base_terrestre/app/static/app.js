/* ==========================================================================
   Dashboard de la base terrestre CanSat
   - Carga el historial del vuelo actual por REST y luego escucha /ws.
   - Las gráficas se redibujan como máximo una vez por cuadro (requestAnimationFrame)
     y sin animación, para no saturar la laptop durante el lanzamiento.
   ========================================================================== */
'use strict';

const CONFIG = {
  maxPuntosVivo: 60000,     // tope de paquetes en memoria para el vuelo en vivo
  limiteCarga: 60000,       // paquetes a pedir por REST
  ventanaVelocidadMs: 3000, // ventana para la regresión de velocidad de descenso
  umbralEstableMs: 0.6,     // |v| menor a esto se muestra como "estable" (ruido del barómetro)
  maxEventos: 80,
};

const FASES = ['ESPERA', 'CAIDA', 'SEPARACION', 'ATERRIZADO'];
const COLORES = {
  altitud: '#22d3ee',
  altitudRelleno: 'rgba(34, 211, 238, 0.07)',
  temperatura: '#f5b041',
  presion: '#a5b4fc',
  rssi: '#34d399',
  snr: '#a5b4fc',
  separacion: '#f5b041',
  lanzamiento: '#22d3ee',
  referencia: '#64768c',
  cuadricula: '#162131',
  texto2: '#9aabbf',
  texto3: '#64768c',
  cursor: 'rgba(228, 235, 243, 0.35)',
};

// ------------------------------------------------------------------ estado
const st = {
  vueloActual: null,     // vuelo que está grabando el servidor ahora
  vueloVisto: null,      // vuelo que se muestra en pantalla
  vivo: [],              // paquetes del vuelo actual
  historico: [],         // paquetes del vuelo histórico seleccionado
  ultimoIdVivo: 0,
  ventanaS: 120,
  servidor: null,        // último mensaje "estado" del servidor
  servidorRecibidoEn: 0, // performance.now() cuando llegó
  ws: null,
  wsConectado: false,
  esperaWs: 1000,
  sinSenalPrevio: null,
  eventosConexion: [],
  renderPendiente: false,
  receptor: null,        // último mensaje "# ..." del receptor ESP32
  audio: null,           // AudioContext para los pitidos de la cuenta (se crea al hacer clic)
  ultimoPitido: null,    // último segundo de la cuenta en que sonó un pitido
  faseLanzPrevia: null,  // para detectar el paso cuenta → lanzado
  accionEnCurso: false,  // evita doble clic en los botones de lanzamiento
};

const $ = (id) => document.getElementById(id);

// --------------------------------------------------------------- utilidades
function fmt(valor, decimales = 2) {
  return valor == null || Number.isNaN(valor) ? '—' : Number(valor).toFixed(decimales);
}
function fmtTmas(ms) {
  if (ms == null) return '—';
  const s = Math.max(0, Math.floor(ms / 1000));
  return `${String(Math.floor(s / 60)).padStart(2, '0')}:${String(s % 60).padStart(2, '0')}`;
}
function horaLocal(fecha, conMs = false) {
  if (!fecha) return '—';
  const d = fecha instanceof Date ? fecha : new Date(fecha);
  const base = d.toLocaleTimeString('es-MX', { hour12: false });
  return conMs ? `${base}.${String(d.getMilliseconds()).padStart(3, '0')}` : base;
}
function leerPreferencia(clave, porDefecto) {
  try { return localStorage.getItem(clave) ?? porDefecto; } catch { return porDefecto; }
}
function guardarPreferencia(clave, valor) {
  try { localStorage.setItem(clave, valor); } catch { /* almacenamiento bloqueado: se ignora */ }
}
async function pedirJson(url) {
  const r = await fetch(url, { cache: 'no-store' });
  if (!r.ok) throw new Error(`${url} → HTTP ${r.status}`);
  return r.json();
}
function datosVista() {
  return st.vueloVisto === st.vueloActual ? st.vivo : st.historico;
}
function altitudSeparacion() {
  return st.servidor?.altitud_separacion_m ?? 100;
}
/** Primer índice con t_ms >= objetivo (búsqueda binaria; los datos llegan ordenados). */
function indiceDesde(datos, tMsObjetivo) {
  let bajo = 0, alto = datos.length;
  while (bajo < alto) {
    const medio = (bajo + alto) >> 1;
    if (datos[medio].t_ms < tMsObjetivo) bajo = medio + 1; else alto = medio;
  }
  return bajo;
}

// ------------------------------------------------------------- cálculos
/** Velocidad de descenso (m/s, positiva = bajando) por regresión lineal sobre los últimos 2 s. */
function velocidadDescenso(datos) {
  const n = datos.length;
  if (n < 2) return null;
  const tFin = datos[n - 1].t_ms;
  let i = indiceDesde(datos, tFin - CONFIG.ventanaVelocidadMs);
  if (n - i < 3) i = Math.max(0, n - 4);
  const pts = datos.slice(i);
  if (pts.length < 2) return null;
  const t0 = pts[0].t_ms;
  let sx = 0, sy = 0, sxx = 0, sxy = 0;
  for (const p of pts) {
    const x = (p.t_ms - t0) / 1000, y = p.alt_m;
    sx += x; sy += y; sxx += x * x; sxy += x * y;
  }
  const m = pts.length;
  const den = m * sxx - sx * sx;
  if (den === 0) return null;
  return -((m * sxy - sx * sy) / den);
}

/** Cambio de una variable en los últimos `segundos`. */
function cambioReciente(datos, campo, segundos) {
  const n = datos.length;
  if (n < 2) return null;
  const i = indiceDesde(datos, datos[n - 1].t_ms - segundos * 1000);
  if (i >= n - 1) return null;
  return datos[n - 1][campo] - datos[i][campo];
}

/** Momento de la separación: primer paquete con estado SEPARACION o, si el
 *  firmware no lo reporta, el cruce descendente de la altitud de separación. */
function detectarSeparacion(datos) {
  for (const p of datos) {
    if (p.estado === 'SEPARACION') return { t: p.t_ms / 1000, origen: 'estado' };
  }
  const umbral = altitudSeparacion();
  for (let i = 1; i < datos.length; i++) {
    const a = datos[i - 1], b = datos[i];
    if (a.alt_m > umbral && b.alt_m <= umbral) {
      const f = (a.alt_m - umbral) / (a.alt_m - b.alt_m);
      return { t: (a.t_ms + f * (b.t_ms - a.t_ms)) / 1000, origen: 'altitud' };
    }
  }
  return null;
}

function calidadRssi(rssi) {
  if (rssi == null) return [0, 'sin dato'];
  if (rssi >= -70) return [5, 'excelente'];
  if (rssi >= -85) return [4, 'buena'];
  if (rssi >= -100) return [3, 'aceptable'];
  if (rssi >= -110) return [2, 'débil'];
  return [1, 'crítica'];
}

// ---------------------------------------------------------------- gráficas
Chart.defaults.color = COLORES.texto2;
Chart.defaults.font.family = getComputedStyle(document.body).fontFamily;
Chart.defaults.font.size = 11;

/** Línea vertical que sigue al cursor (crosshair). */
const pluginCursor = {
  id: 'cursor',
  afterDatasetsDraw(chart) {
    const activos = chart.tooltip?.getActiveElements?.() ?? [];
    if (!activos.length) return;
    const x = activos[0].element.x;
    const { top, bottom } = chart.chartArea;
    const ctx = chart.ctx;
    ctx.save();
    ctx.strokeStyle = COLORES.cursor;
    ctx.lineWidth = 1;
    ctx.beginPath(); ctx.moveTo(x, top); ctx.lineTo(x, bottom); ctx.stroke();
    ctx.restore();
  },
};

/** Marca de separación (vertical) y referencia de la altitud de separación (horizontal). */
const pluginSeparacion = {
  id: 'separacion',
  beforeDatasetsDraw(chart) {
    const { ctx, chartArea: area, scales } = chart;
    const umbral = altitudSeparacion();
    ctx.save();
    // Referencia horizontal en la altitud de separación
    const y = scales.y.getPixelForValue(umbral);
    if (y >= area.top && y <= area.bottom) {
      ctx.strokeStyle = COLORES.referencia;
      ctx.setLineDash([2, 4]);
      ctx.lineWidth = 1;
      ctx.beginPath(); ctx.moveTo(area.left, y); ctx.lineTo(area.right, y); ctx.stroke();
      ctx.setLineDash([]);
      ctx.fillStyle = COLORES.texto3;
      ctx.font = `11px ${Chart.defaults.font.family}`;
      ctx.textAlign = 'left';
      ctx.fillText(`${umbral} m`, area.left + 6, y - 5);
    }
    // Líneas verticales de los eventos (la etiqueta del lanzamiento va un renglón abajo)
    const lanz = chart.$lanzamiento;
    if (lanz) dibujarMarcaVertical(chart, lanz.t, COLORES.lanzamiento, 'LANZAMIENTO', 28);
    const sep = chart.$separacion;
    if (sep) dibujarMarcaVertical(chart, sep.t, COLORES.separacion, `SEPARACIÓN · T+${sep.t.toFixed(1)} s`, 4);
    ctx.restore();
  },
};

function dibujarMarcaVertical(chart, t, color, texto, desplazamiento) {
  const { ctx, chartArea: area, scales } = chart;
  const x = scales.x.getPixelForValue(t);
  if (!(x >= area.left && x <= area.right)) return;
  ctx.strokeStyle = color;
  ctx.lineWidth = 2;
  ctx.setLineDash([6, 4]);
  ctx.beginPath(); ctx.moveTo(x, area.top); ctx.lineTo(x, area.bottom); ctx.stroke();
  ctx.setLineDash([]);
  ctx.font = `600 11px ${Chart.defaults.font.family}`;
  const ancho = ctx.measureText(texto).width + 12;
  const bx = x + ancho + 4 > area.right ? x - ancho - 4 : x + 4;
  ctx.fillStyle = 'rgba(6, 10, 16, 0.85)';
  ctx.fillRect(bx, area.top + desplazamiento, ancho, 20);
  ctx.fillStyle = color;
  ctx.textAlign = 'left';
  ctx.fillText(texto, bx + 6, area.top + desplazamiento + 14);
}

/**
 * Gráfica de línea contra el tiempo de misión.
 * `series`: [{ campo, color, relleno?, unidad, decimales, eje? ('y' | 'y2'), etiqueta? }]
 * Si alguna serie usa 'y2', se agrega un segundo eje a la derecha.
 */
function crearGrafica(idLienzo, { series, cero = false, plugins = [] }) {
  const ejeDerecho = series.some((serie) => serie.eje === 'y2');
  const ejeY = (extra = {}) => ({
    beginAtZero: cero,
    grace: cero ? 0 : '5%',
    grid: { color: COLORES.cuadricula, drawTicks: false },
    border: { display: false },
    ticks: { maxTicksLimit: 6, padding: 6 },
    ...extra,
  });
  const escalas = {
    x: {
      type: 'linear',
      grid: { color: COLORES.cuadricula, drawTicks: false },
      border: { display: false },
      ticks: { maxTicksLimit: 8, padding: 6, includeBounds: false, callback: (v) => `${Math.round(v)} s` },
    },
    y: ejeY(),
  };
  if (ejeDerecho) {
    escalas.y2 = ejeY({ position: 'right', beginAtZero: false, grace: '5%', grid: { display: false } });
  }
  const grafica = new Chart($(idLienzo), {
    type: 'line',
    data: { datasets: series.map((serie) => ({
      label: serie.etiqueta ?? serie.campo,
      data: [],
      yAxisID: serie.eje ?? 'y',
      borderColor: serie.color,
      backgroundColor: serie.relleno ?? 'transparent',
      fill: serie.relleno ? 'start' : false,
      borderWidth: 2,
      pointRadius: 0,
      pointHoverRadius: 4,
      pointHoverBackgroundColor: serie.color,
      pointHoverBorderColor: '#060a10',
      pointHoverBorderWidth: 2,
      tension: 0,
      spanGaps: false,
    })) },
    options: {
      animation: false,
      parsing: false,
      normalized: true,
      responsive: true,
      maintainAspectRatio: false,
      interaction: { mode: 'nearest', axis: 'x', intersect: false },
      layout: { padding: { right: 4 } },
      scales: escalas,
      plugins: {
        legend: { display: false },
        decimation: { enabled: true, algorithm: 'lttb', samples: 800 },
        tooltip: {
          backgroundColor: 'rgba(13, 20, 31, 0.95)',
          borderColor: '#273548',
          borderWidth: 1,
          titleColor: COLORES.texto2,
          bodyColor: '#e4ebf3',
          bodyFont: { family: getComputedStyle(document.documentElement).getPropertyValue('--mono'), size: 12 },
          displayColors: series.length > 1,
          padding: 8,
          callbacks: {
            title: (items) => `T+ ${items[0].parsed.x.toFixed(1)} s`,
            label: (item) => {
              const serie = series[item.datasetIndex];
              const prefijo = series.length > 1 ? `${serie.etiqueta ?? serie.campo} ` : '';
              return `${prefijo}${item.parsed.y.toFixed(serie.decimales)} ${serie.unidad}`;
            },
          },
        },
      },
    },
    plugins: [pluginCursor, ...plugins],
  });
  grafica.$series = series;
  return grafica;
}

const graficas = {
  alt: crearGrafica('grafica-altitud', {
    series: [{ campo: 'alt_m', color: COLORES.altitud, relleno: COLORES.altitudRelleno, unidad: 'm', decimales: 1 }],
    cero: true,
    plugins: [pluginSeparacion],
  }),
  temp: crearGrafica('grafica-temp', { series: [{ campo: 'temp_c', color: COLORES.temperatura, unidad: '°C', decimales: 2 }] }),
  pres: crearGrafica('grafica-pres', { series: [{ campo: 'presion_hpa', color: COLORES.presion, unidad: 'hPa', decimales: 2 }] }),
  radio: crearGrafica('grafica-radio', { series: [
    { campo: 'rssi', etiqueta: 'RSSI', color: COLORES.rssi, unidad: 'dBm', decimales: 0 },
    { campo: 'snr', etiqueta: 'SNR', color: COLORES.snr, unidad: 'dB', decimales: 1, eje: 'y2' },
  ] }),
};

// ---------------------------------------------------------------- render
function programarRender() {
  if (st.renderPendiente) return;
  st.renderPendiente = true;
  requestAnimationFrame(() => {
    st.renderPendiente = false;
    renderizar();
  });
}

function renderizar() {
  const datos = datosVista();
  renderizarGraficas(datos);
  renderizarKpis(datos);
  renderizarTabla(datos);
  renderizarEventos(datos);
}

function renderizarGraficas(datos) {
  const n = datos.length;
  let visibles = datos, xMin, xMax;
  if (n) {
    const tFin = datos[n - 1].t_ms;
    xMax = tFin / 1000;
    if (st.ventanaS > 0) {
      const inicio = indiceDesde(datos, tFin - st.ventanaS * 1000);
      visibles = datos.slice(inicio);
      xMin = Math.max(datos[0].t_ms / 1000, xMax - st.ventanaS);
    } else {
      xMin = datos[0].t_ms / 1000;
    }
    if (xMax - xMin < 1) xMax = xMin + 1;
  }
  // Altitud: el piso del eje es 0 m; solo baja si hay lecturas claramente negativas
  // (el ruido del barómetro en tierra da -0.3 m y haría que el eje saltara a -500).
  // El techo se redondea a la centena para que 1000.5 m no dispare el eje a 1500.
  let altMin = 0, altMaxVis = 0;
  for (const p of visibles) {
    if (p.alt_m < altMin) altMin = p.alt_m;
    if (p.alt_m > altMaxVis) altMaxVis = p.alt_m;
  }
  const ejeAlt = graficas.alt.options.scales.y;
  ejeAlt.min = altMin < -5 ? Math.floor(altMin / 10) * 10 : 0;
  ejeAlt.max = Math.max(Math.ceil((altMaxVis * 1.04) / 100) * 100, altitudSeparacion() + 50);
  graficas.alt.$separacion = detectarSeparacion(datos);
  graficas.alt.$lanzamiento = st.vueloVisto === st.vueloActual ? momentoLanzamientoEnGrafica(datos) : null;
  $('leyenda-ref').textContent = `${altitudSeparacion()} m`;
  for (const grafica of Object.values(graficas)) {
    grafica.$series.forEach((serie, i) => {
      // RSSI/SNR pueden faltar (receptor antiguo): esos puntos se omiten.
      const puntos = [];
      for (const p of visibles) {
        const y = p[serie.campo];
        if (y != null) puntos.push({ x: p.t_ms / 1000, y });
      }
      grafica.data.datasets[i].data = puntos;
    });
    grafica.options.scales.x.min = xMin;
    grafica.options.scales.x.max = xMax;
    grafica.update('none');
  }
}

function renderizarKpis(datos) {
  const ult = datos[datos.length - 1];
  const sep = graficas.alt.$separacion;

  $('kpi-alt').textContent = fmt(ult?.alt_m, 1);
  if (!ult) $('kpi-alt-pie').textContent = 'esperando datos';
  else if (sep) $('kpi-alt-pie').textContent = `separación en T+${fmtTmas(sep.t * 1000)}`;
  else $('kpi-alt-pie').textContent = `${fmt(ult.alt_m - altitudSeparacion(), 0)} m sobre la separación`;

  let altMax = null;
  for (const p of datos) if (altMax === null || p.alt_m > altMax) altMax = p.alt_m;
  $('kpi-alt-max').textContent = fmt(altMax, 1);

  const vel = velocidadDescenso(datos);
  $('kpi-vel').textContent = fmt(vel, 1);
  $('kpi-vel-pie').textContent = vel == null ? 'regresión últimos 3 s'
    : Math.abs(vel) < CONFIG.umbralEstableMs ? 'estable' : vel > 0 ? '↓ descendiendo' : '↑ ascendiendo';

  $('kpi-temp').textContent = fmt(ult?.temp_c, 2);
  const dTemp = cambioReciente(datos, 'temp_c', 10);
  $('kpi-temp-pie').textContent = dTemp == null ? '—' : `${dTemp >= 0 ? '+' : ''}${dTemp.toFixed(2)} °C en 10 s`;

  $('kpi-pres').textContent = fmt(ult?.presion_hpa, 2);
  const dPres = cambioReciente(datos, 'presion_hpa', 10);
  $('kpi-pres-pie').textContent = dPres == null ? '—' : `${dPres >= 0 ? '+' : ''}${dPres.toFixed(2)} hPa en 10 s`;

  const rssi = ult?.rssi ?? null;
  $('kpi-rssi').textContent = rssi == null ? '—' : String(rssi);
  const [barras, calidad] = calidadRssi(rssi);
  const snr = ult?.snr ?? null;
  $('kpi-rssi-pie').textContent = snr == null ? calidad : `${calidad} · SNR ${snr.toFixed(1)} dB`;
  [...$('barras-rssi').children].forEach((b, i) => b.classList.toggle('activa', i < barras));

  $('kpi-seq').textContent = ult ? `#${ult.seq}` : '—';
  if (datos.length) {
    const esperados = ult.seq - datos[0].seq + 1;
    const perdida = esperados > 0 ? Math.max(0, (1 - datos.length / esperados) * 100) : 0;
    $('kpi-seq-pie').textContent = `${datos.length} recibidos · pérdida ${perdida.toFixed(1)} %`;
  } else {
    $('kpi-seq-pie').textContent = '—';
  }

  const fase = ult?.estado ?? null;
  $('kpi-estado').textContent = fase ?? '—';
  const indiceFase = FASES.indexOf(fase);
  document.querySelectorAll('#fases li').forEach((li, i) => {
    li.classList.toggle('actual', i === indiceFase);
    li.classList.toggle('hecha', indiceFase >= 0 && i < indiceFase);
  });

  $('tiempo-mision').textContent = ult ? `${fmtTmas(ult.t_ms)}` : '—';
}

function renderizarTabla(datos) {
  const filas = datos.slice(-10).reverse();
  $('cuerpo-tabla').innerHTML = filas.map((p) => `
    <tr><td>${p.seq}</td><td>${(p.t_ms / 1000).toFixed(1)}</td><td>${fmt(p.alt_m, 2)}</td>
    <td>${fmt(p.temp_c, 2)}</td><td>${fmt(p.presion_hpa, 2)}</td>
    <td>${escaparHtml(p.estado)}</td><td>${p.rssi ?? '—'}</td><td>${fmt(p.snr, 1)}</td></tr>`).join('');
}

function escaparHtml(texto) {
  return String(texto).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

// ---------------------------------------------------------------- eventos
function eventosDeDatos(datos) {
  const eventos = [];
  let anterior = null;
  for (const p of datos) {
    if (anterior === null) {
      eventos.push({ hora: new Date(p.recibido_utc), texto: `Primer paquete (#${p.seq}) · ${p.estado}`, tipo: 'ok' });
    } else if (p.estado !== anterior) {
      const extra = p.estado === 'SEPARACION' ? ` a ${p.alt_m.toFixed(1)} m` : '';
      eventos.push({ hora: new Date(p.recibido_utc), texto: `Fase ${anterior} → ${p.estado}${extra} (T+${fmtTmas(p.t_ms)})`, tipo: 'fase' });
    }
    anterior = p.estado;
  }
  return eventos;
}

function registrarEventoConexion(texto, tipo) {
  st.eventosConexion.push({ hora: new Date(), texto, tipo });
  if (st.eventosConexion.length > CONFIG.maxEventos) st.eventosConexion.shift();
  programarRender();
}

function renderizarEventos(datos) {
  const enVivo = st.vueloVisto === st.vueloActual;
  const eventosBase = enVivo ? (st.servidor?.lanzamiento?.eventos ?? [])
    .map((e) => ({ hora: new Date(e.utc), texto: e.texto, tipo: e.tipo })) : [];
  const eventos = eventosDeDatos(datos).concat(enVivo ? st.eventosConexion : [], eventosBase);
  eventos.sort((a, b) => b.hora - a.hora);
  const lista = $('lista-eventos');
  if (!eventos.length) {
    lista.innerHTML = '<li><span class="vacio">Sin eventos todavía</span></li>';
    return;
  }
  lista.innerHTML = eventos.slice(0, CONFIG.maxEventos).map((e) =>
    `<li><time>${horaLocal(e.hora)}</time><span class="ev--${e.tipo}">${escaparHtml(e.texto)}</span></li>`).join('');
}

// --------------------------------------------------------- conexión / estado
function actualizarIndicadorConexion() {
  const insignia = $('insignia-conexion');
  const texto = $('texto-conexion');
  const s = st.servidor;
  let clase, etiqueta, hace = null;

  if (!st.wsConectado || !s) {
    clase = 'insignia--desconectado'; etiqueta = 'SERVIDOR DESCONECTADO';
  } else {
    if (s.segundos_desde_ultimo != null) {
      hace = s.segundos_desde_ultimo + (performance.now() - st.servidorRecibidoEn) / 1000;
    }
    const sinSenal = hace == null || hace > s.umbral_sin_senal_s;
    clase = sinSenal ? 'insignia--sin-senal' : 'insignia--vivo';
    etiqueta = sinSenal ? 'SIN SEÑAL' : 'EN VIVO';

    // Eventos de pérdida/recuperación (solo después de haber recibido algo)
    if (hace != null && st.sinSenalPrevio !== null && sinSenal !== st.sinSenalPrevio) {
      registrarEventoConexion(sinSenal ? `Pérdida de señal (> ${s.umbral_sin_senal_s} s sin paquetes)` : 'Señal recuperada',
        sinSenal ? 'alerta' : 'ok');
    }
    if (hace != null) st.sinSenalPrevio = sinSenal;
  }
  insignia.className = `insignia ${clase}`;
  texto.textContent = etiqueta;

  $('hace-ultimo').textContent = hace == null ? '—' : hace < 60 ? `${hace.toFixed(1)} s` : `${Math.floor(hace / 60)} min`;
  const ultimoVivo = st.vivo[st.vivo.length - 1];
  $('hora-ultimo').textContent = ultimoVivo ? horaLocal(ultimoVivo.recibido_utc, true) : '—';
  $('tasa').textContent = s ? `${s.tasa_pps.toFixed(1)} pkt/s` : '— pkt/s';
  if (s) {
    const fuente = s.fuente === 'serial' ? `${s.puerto} · ${s.estado_fuente}`
      : s.fuente === 'simulador' ? `SIMULACIÓN · ${s.estado_fuente}` : s.fuente;
    $('fuente').textContent = fuente;
  }
  actualizarReceptor();
  actualizarLanzamiento();
}

/** Último mensaje del receptor ESP32 ("# ..."), con su antigüedad. */
function actualizarReceptor() {
  const s = st.servidor;
  const celda = $('receptor');
  const texto = st.receptor?.texto ?? s?.receptor_mensaje ?? null;
  if (!texto || !st.wsConectado) {
    celda.textContent = '—';
    celda.classList.remove('alerta');
    return;
  }
  let hace = null;
  if (s?.segundos_desde_receptor != null) {
    hace = s.segundos_desde_receptor + (performance.now() - st.servidorRecibidoEn) / 1000;
  }
  // El receptor manda un latido cada 5 s: si pasan 12 s sin nada, algo falla.
  const mudo = hace != null && hace > 12;
  const error = /ERROR/i.test(texto);
  celda.textContent = mudo ? `sin mensajes hace ${Math.round(hace)} s` : texto;
  celda.title = `Último mensaje del receptor: ${texto}`;
  celda.classList.toggle('alerta', mudo || error);
}

function conectarWebSocket() {
  const protocolo = location.protocol === 'https:' ? 'wss' : 'ws';
  const ws = new WebSocket(`${protocolo}://${location.host}/ws`);
  st.ws = ws;

  ws.onopen = async () => {
    st.wsConectado = true;
    st.esperaWs = 1000;
    registrarEventoConexion('Conectado al servidor', 'ok');
    // Rellena huecos de lo que pudo llegar mientras estábamos desconectados.
    try { await cargarVueloActual(); } catch (e) { console.error(e); }
  };

  ws.onmessage = (evento) => {
    let mensaje;
    try { mensaje = JSON.parse(evento.data); } catch { return; }
    if (mensaje.tipo === 'paquete') {
      const p = mensaje.datos;
      if (p.vuelo_id !== st.vueloActual || p.id <= st.ultimoIdVivo) return;
      st.vivo.push(p);
      st.ultimoIdVivo = p.id;
      if (st.vivo.length > CONFIG.maxPuntosVivo) st.vivo.splice(0, st.vivo.length - CONFIG.maxPuntosVivo);
      if (st.vueloVisto === st.vueloActual) programarRender();
    } else if (mensaje.tipo === 'receptor') {
      const r = mensaje.datos;
      st.receptor = r;
      // Los latidos ("RX: ...") solo actualizan la barra; el resto va a Eventos.
      if (!r.latido) registrarEventoConexion(`Receptor: ${r.texto}`, /ERROR/i.test(r.texto) ? 'alerta' : 'ok');
      actualizarReceptor();
    } else if (mensaje.tipo === 'estado') {
      const nuevoVuelo = st.vueloActual !== null && mensaje.datos.vuelo_id !== st.vueloActual;
      st.servidor = mensaje.datos;
      st.servidorRecibidoEn = performance.now();
      if (nuevoVuelo) {
        // El servidor se reinició y abrió un vuelo nuevo.
        registrarEventoConexion(`Nuevo vuelo en el servidor: #${mensaje.datos.vuelo_id}`, 'ok');
        cargarVueloActual().catch(console.error);
      }
      actualizarIndicadorConexion();
    }
  };

  ws.onclose = () => {
    if (st.wsConectado) registrarEventoConexion('Conexión con el servidor perdida', 'alerta');
    st.wsConectado = false;
    actualizarIndicadorConexion();
    setTimeout(conectarWebSocket, st.esperaWs);
    st.esperaWs = Math.min(st.esperaWs * 2, 10000);
  };
  ws.onerror = () => ws.close();
}

// ------------------------------------------------- cuenta regresiva / lanzamiento
// Todo esto es SOLO para la base terrestre: el CanSat no recibe nada. Él decide
// sus fases con el barómetro: se "arma" al subir más de 30 m, pasa a CAIDA al
// bajar 10 m desde su máximo y activa el servo (SEPARACION) a 100 m.

/** Segundos que faltan / que pasaron, extrapolados desde el último "estado". */
function relojLanzamiento() {
  const l = st.servidor?.lanzamiento;
  if (!l) return null;
  const transcurrido = (performance.now() - st.servidorRecibidoEn) / 1000;
  if (l.fase === 'cuenta') return { fase: 'cuenta', s: Math.max(0, l.segundos_restantes - transcurrido) };
  if (l.fase === 'lanzado') return { fase: 'lanzado', s: l.segundos_desde_lanzamiento + transcurrido };
  return { fase: 'inactivo', s: null };
}

/** Posición del lanzamiento en el eje x (t_ms del CanSat), usando el paquete
 *  recibido más cercano a la hora del lanzamiento como referencia. */
function momentoLanzamientoEnGrafica(datos) {
  const utc = st.servidor?.lanzamiento?.lanzamiento_utc;
  if (!utc || !datos.length) return null;
  const tLanz = Date.parse(utc);
  let mejor = null, mejorDif = Infinity;
  // Los paquetes llegan en orden: se recorre desde el final hasta pasar la hora.
  for (let i = datos.length - 1; i >= 0; i--) {
    const dif = Date.parse(datos[i].recibido_utc) - tLanz;
    if (Math.abs(dif) < mejorDif) { mejor = datos[i]; mejorDif = Math.abs(dif); }
    if (dif < 0) break;
  }
  if (!mejor || mejorDif > 30000) return null;   // sin paquetes cerca: no se puede ubicar
  return { t: (mejor.t_ms + tLanz - Date.parse(mejor.recibido_utc)) / 1000 };
}

/** Qué tan listo está el CanSat para detectar la caída, según sus paquetes. */
function estadoArmado(datos, reloj) {
  const s = st.servidor;
  const umbral = s?.altitud_armado_m ?? 30;
  const margen = s?.margen_caida_m ?? 10;
  const ult = datos[datos.length - 1];
  if (!ult) return { clase: 'neutro', chip: 'SIN DATOS', ayuda: 'Esperando paquetes del CanSat.' };
  let altMax = -Infinity;
  for (const p of datos) if (p.alt_m > altMax) altMax = p.alt_m;

  if (ult.estado === 'SEPARACION' || ult.estado === 'ATERRIZADO') {
    return { clase: 'servo', chip: 'SERVO ACTIVADO', ayuda: `El CanSat reporta ${ult.estado}: la carga secundaria fue liberada.` };
  }
  if (ult.estado === 'CAIDA') {
    return { clase: 'caida', chip: 'CAYENDO', ayuda: `Bajando. El servo se activa a ${altitudSeparacion()} m (ahora ${ult.alt_m.toFixed(1)} m).` };
  }
  if (altMax > umbral) {
    return { clase: 'armado', chip: 'ARMADO',
      ayuda: `Subió a ${altMax.toFixed(1)} m. Pasará a CAÍDA al bajar de ${(altMax - margen).toFixed(1)} m.` };
  }
  // Aún no armado. Si ya se marcó el lanzamiento hace rato, es mala señal.
  if (reloj?.fase === 'lanzado' && reloj.s > 20) {
    return { clase: 'alerta', chip: 'NO ARMADO',
      ayuda: `Lanzado hace ${Math.round(reloj.s)} s y el CanSat solo ha subido ${altMax.toFixed(1)} m (necesita > ${umbral} m). Revisa el barómetro o que se haya encendido en el sitio de lanzamiento.`,
      alerta: true };
  }
  return { clase: 'espera', chip: 'EN ESPERA',
    ayuda: `Alt. máx. ${altMax.toFixed(1)} m de ${umbral} m. Detecta la caída solo después de subir más de ${umbral} m sobre donde se encendió.` };
}

function actualizarLanzamiento() {
  const panel = $('panel-lanzamiento');
  const enVivo = st.vueloVisto === st.vueloActual;
  panel.hidden = !enVivo;
  if (!enVivo) return;

  const reloj = relojLanzamiento();
  const fase = reloj?.fase ?? 'inactivo';
  panel.dataset.fase = fase;
  panel.classList.toggle('final', fase === 'cuenta' && reloj.s <= 10);

  // Pitido largo al pasar de la cuenta al lanzamiento (T-0).
  if (fase === 'lanzado' && st.faseLanzPrevia === 'cuenta') pitido(1320, 0.8);
  st.faseLanzPrevia = fase;

  const l = st.servidor?.lanzamiento;
  if (fase === 'cuenta') {
    // Redondeo hacia arriba: muestra T-00:01 hasta el último instante, nunca T-00:00 antes de tiempo.
    $('lanz-tiempo').textContent = `T−${fmtTmas(Math.ceil(reloj.s) * 1000)}`;
    $('lanz-sub').textContent = `Lanzamiento a las ${horaLocal(l.objetivo_utc)}`;
    pitidoCuenta(Math.ceil(reloj.s));
  } else if (fase === 'lanzado') {
    $('lanz-tiempo').textContent = `T+${fmtTmas(reloj.s * 1000)}`;
    $('lanz-sub').textContent = `Lanzado a las ${horaLocal(l.lanzamiento_utc)}`;
    st.ultimoPitido = null;
  } else {
    $('lanz-tiempo').textContent = '--:--';
    $('lanz-sub').textContent = st.wsConectado ? 'Sin cuenta regresiva' : 'Servidor desconectado';
    st.ultimoPitido = null;
  }

  const armado = estadoArmado(st.vivo, reloj);
  const chip = $('chip-armado');
  chip.className = `chip chip--${armado.clase}`;
  chip.textContent = armado.chip;
  $('lanz-ayuda').textContent = armado.ayuda;
  $('lanz-ayuda').classList.toggle('alerta', !!armado.alerta);

  panel.querySelectorAll('[data-solo]').forEach((el) => {
    el.hidden = !el.dataset.solo.split(' ').includes(fase);
    if (el.tagName === 'BUTTON') el.disabled = !st.wsConectado || st.accionEnCurso;
  });
}

async function accionLanzamiento(accion, cuerpo) {
  if (st.accionEnCurso) return;
  st.accionEnCurso = true;
  actualizarLanzamiento();
  try {
    const r = await fetch(`/api/lanzamiento/${accion}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(cuerpo ?? {}),
    });
    if (!r.ok) {
      let detalle = `HTTP ${r.status}`;
      try { detalle = (await r.json()).detail ?? detalle; } catch { /* sin cuerpo JSON */ }
      registrarEventoConexion(`No se pudo (${accion}): ${typeof detalle === 'string' ? detalle : JSON.stringify(detalle)}`, 'alerta');
      return;
    }
    // Aplica la respuesta ya, sin esperar el próximo "estado" del WebSocket.
    if (st.servidor) {
      st.servidor = { ...st.servidor, lanzamiento: await r.json() };
      // Reinicia la extrapolación: los segundos de la respuesta son de "ahora".
      st.servidorRecibidoEn = performance.now();
    }
  } catch (e) {
    registrarEventoConexion(`No se pudo (${accion}): servidor no responde`, 'alerta');
  } finally {
    st.accionEnCurso = false;
    actualizarLanzamiento();
    programarRender();
  }
}

// Pitidos: uno corto en cada uno de los últimos 5 s y uno largo en T-0.
// Solo suenan en la computadora donde se hizo clic (el navegador exige un clic para el audio).
function prepararAudio() {
  try {
    st.audio ??= new (window.AudioContext || window.webkitAudioContext)();
    st.audio.resume?.();
  } catch { st.audio = null; }
}
function pitido(frecuencia, duracionS) {
  const a = st.audio;
  if (!a) return;
  try {
    const osc = a.createOscillator(), vol = a.createGain();
    osc.frequency.value = frecuencia;
    vol.gain.setValueAtTime(0.25, a.currentTime);
    vol.gain.exponentialRampToValueAtTime(0.001, a.currentTime + duracionS);
    osc.connect(vol).connect(a.destination);
    osc.start();
    osc.stop(a.currentTime + duracionS);
  } catch { /* sin audio: no pasa nada */ }
}
function pitidoCuenta(segundosRestantes) {
  if (segundosRestantes === st.ultimoPitido) return;
  st.ultimoPitido = segundosRestantes;
  if (segundosRestantes >= 1 && segundosRestantes <= 5) pitido(880, 0.15);
}

// ------------------------------------------------------------ carga de datos
async function cargarVueloActual() {
  const { vuelo_actual: actual, vuelos } = await pedirJson('/api/vuelos');
  const cambioDeVuelo = st.vueloActual !== actual;
  const estabaEnVivo = st.vueloVisto === null || st.vueloVisto === st.vueloActual;
  st.vueloActual = actual;
  if (estabaEnVivo) st.vueloVisto = actual;
  poblarSelectorVuelos(vuelos);

  const { datos } = await pedirJson(`/api/telemetria?vuelo_id=${actual}&limite=${CONFIG.limiteCarga}`);
  // Fusiona sin duplicar: lo descargado + lo que llegó por WS durante la descarga.
  const ultimoDescargado = datos.length ? datos[datos.length - 1].id : 0;
  const extras = cambioDeVuelo ? [] : st.vivo.filter((p) => p.id > ultimoDescargado && p.vuelo_id === actual);
  st.vivo = datos.concat(extras);
  st.ultimoIdVivo = st.vivo.length ? st.vivo[st.vivo.length - 1].id : 0;
  if (cambioDeVuelo) { st.eventosConexion = []; st.sinSenalPrevio = null; }
  actualizarModo();
  programarRender();
}

function poblarSelectorVuelos(vuelos) {
  const selector = $('selector-vuelo');
  selector.innerHTML = vuelos.map((v) => {
    const fecha = new Date(v.inicio_utc);
    const fechaTxt = `${fecha.toLocaleDateString('es-MX', { day: '2-digit', month: 'short' })} ${horaLocal(fecha).slice(0, 5)}`;
    const vivo = v.id === st.vueloActual ? ' · EN CURSO' : '';
    const max = v.alt_max_m != null ? ` · máx ${v.alt_max_m.toFixed(0)} m` : '';
    return `<option value="${v.id}">#${v.id}${vivo} · ${fechaTxt} · ${v.paquetes} pkt${max} · ${escaparHtml(v.fuente)}</option>`;
  }).join('');
  selector.value = String(st.vueloVisto);
}

async function verVuelo(id) {
  st.vueloVisto = id;
  if (id !== st.vueloActual) {
    try {
      const { datos } = await pedirJson(`/api/telemetria?vuelo_id=${id}&limite=200000`);
      st.historico = datos;
    } catch (e) {
      console.error(e);
      st.historico = [];
    }
  } else {
    st.historico = [];
  }
  actualizarModo();
  programarRender();
}

function actualizarModo() {
  const historico = st.vueloVisto !== st.vueloActual;
  $('aviso-historico').hidden = !historico;
  $('aviso-vuelo').textContent = `vuelo #${st.vueloVisto}`;
  $('boton-csv').href = st.vueloVisto != null ? `/api/vuelos/${st.vueloVisto}/csv` : '#';
  $('selector-vuelo').value = String(st.vueloVisto);
}

// ------------------------------------------------------------------ inicio
function iniciar() {
  const ventanaGuardada = leerPreferencia('cansat.ventana', '120');
  $('selector-ventana').value = ventanaGuardada;
  st.ventanaS = Number($('selector-ventana').value) || 0;

  $('selector-ventana').addEventListener('change', (e) => {
    st.ventanaS = Number(e.target.value);
    guardarPreferencia('cansat.ventana', e.target.value);
    programarRender();
  });
  $('selector-vuelo').addEventListener('change', (e) => verVuelo(Number(e.target.value)));
  // Refresca la lista de vuelos (conteos, alt. máx.) cada 15 s si no se está usando el selector.
  setInterval(async () => {
    if (document.activeElement === $('selector-vuelo')) return;
    try { poblarSelectorVuelos((await pedirJson('/api/vuelos')).vuelos); } catch { /* sin servidor */ }
  }, 15000);
  $('boton-vivo').addEventListener('click', () => verVuelo(st.vueloActual));

  $('boton-iniciar-cuenta').addEventListener('click', () => {
    prepararAudio();
    accionLanzamiento('cuenta', { segundos: Number($('selector-cuenta').value) });
  });
  $('boton-lanzar-ahora').addEventListener('click', () => {
    prepararAudio();
    accionLanzamiento('ahora');
  });
  $('boton-cancelar-cuenta').addEventListener('click', () => accionLanzamiento('cancelar'));
  $('boton-reiniciar-lanz').addEventListener('click', () => {
    if (confirm('¿Borrar la marca de lanzamiento y empezar otra cuenta? (Solo afecta al dashboard, no al CanSat.)')) {
      accionLanzamiento('reiniciar');
    }
  });

  // Refresca "hace X s" y la insignia aunque no lleguen mensajes.
  setInterval(actualizarIndicadorConexion, 250);
  conectarWebSocket();
  programarRender();
}

iniciar();
