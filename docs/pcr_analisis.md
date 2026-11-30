# Análisis PCR (pestaña «PCR» de AnalysisWindow)

> **26/10/2026:** el guardado pasó a `.xlsx` ([almacenamiento_por_experimento.md](almacenamiento_por_experimento.md)): Load carga un solo `<slug>_pcr_data_<ts>.xlsx` (ya no se empareja el hermano `_photodetector_data_`); Export escribe un libro con hojas `bundle` + `rates` (antes `<name>.csv` + `_rates.csv`). `load_csv`/`_read_temp_csv` → `load_file`/`_read_temp_rows`.
>
> **30/11/2026:** submuestreo manual `Downsample N` (§9) y Export en columnas (`samples`,
> `photo`, `segments`, `meta`, `rates`; §7). El `bundle` largo solo se lee al importar.

Pestaña de análisis para las corridas de [ui/PcrFrame.py](../ui/PcrFrame.py): carga los
datos guardados (temperatura + fotodetector), dibuja las curvas y mide **tasas de
calentamiento y enfriamiento** picando dos puntos sobre la curva de temperatura.

UI: [ui/analysis/pcr.py](../ui/analysis/pcr.py) → `PcrAnalysisFrame`
([pcr.py:63](../ui/analysis/pcr.py#L63)), **cuarta** pestaña del
`Notebook` de `AnalysisWindow` ("PCR"), junto a "Peaks (CV)", "SQWV Peaks" y "EIS".

## 1. Lanzamiento y siembra

`AnalysisWindow` es un `Notebook` con cuatro pestañas
([window.py:26](../ui/analysis/window.py#L26)). Se abre desde dos sitios:

- **Footer general de MainGUI** (botón "🔬 Analyze"): `MainGUI.open_analysis_window`
  pasa `pcr_frame=self.tab_pcr` ([ui/MainGUI.py:214](../ui/MainGUI.py#L214)). Si el
  `PCRFrame` tiene datos en memoria, la pestaña PCR queda **seleccionada por defecto** y
  la corrida en curso se **siembra** como un experimento `"<proyecto> (live)"`
  (`_seed_from_pcr`, decisión Q3). La siembra lee `data_temperature` /
  `data_photodetector` / `data_time` (mismas listas del plot en vivo de PcrFrame), así
  que la corrida sembrada trae su **eje temporal real**.
- **Electroquímica** (`EventEmstatFrame`): pasa `pcr_frame=None`, así que la pestaña PCR
  arranca vacía y no se auto-selecciona.

Además de la siembra, siempre se puede **Load CSV** e **Import** para acumular más
experimentos (como las otras pestañas). Los atajos `Ctrl+L` / `Ctrl+I` del shell se
enrutan a la pestaña activa (`_active_load` / `_active_import`).

## 2. Eje temporal (real medido, con fallback sintético)

> **Superseded.** Este doc describía un eje 100 % sintético sembrado de
> `pidControllerRPM.ts_pcr`. Ese `ts` es el periodo del lazo PI, **nunca fue la cadencia
> de muestreo**, y usarlo dejaba las tasas °C/s ~20 % bajas. Ver
> [pcr_eje_tiempo.md](pcr_eje_tiempo.md) para el porqué completo y el impacto en datos
> históricos.

`save_data_temps_file` escribe una fila de prefijo/metadatos y luego, por muestra, **tres
columnas** `[primario, secundario, t_s]`, donde `t_s` es el **tiempo real** de recepción
en segundos desde el inicio de la corrida. Cuando existe, el eje X sale de ahí.

Los CSV anteriores no traen esa columna: para ellos el tiempo se **sintetiza** con el `dt`
global (`X = índice_de_muestra · dt`). La resolución es **por experimento**
(`PcrExperiment.xs()`), para que una corrida vieja y una nueva superpuestas en el mismo
eje sigan siendo cada una honesta.

- Campo **"Legacy dt (s)"** en la barra (antes "Sampling dt"): solo rige a los
  experimentos **sin** tiempo real. Default `PCR_LEGACY_DT_S = 0.08` (cadencia nominal
  del firmware), **no** `ts_pcr`.
- El botón "↻ Apply dt" (o Enter en el campo) recomputa todo; los experimentos con `t_s`
  lo ignoran. Al importar un bundle, su `dt` restaura el campo.
- `load_csv` avisa en el status cuál de los dos ejes se está usando ("real time axis" vs
  "no t_s column — synthetic axis from Legacy dt").

## 3. Modelo de datos

- `PcrExperiment`: `temps` (np.array denso), `times` (eje real; vacío = sin `t_s`),
  `idx` (número de muestra **original** de cada muestra mostrada; `arange(n)` sin
  submuestreo), `photo` (np.array, delta por ciclo), `visible`, y `segments`. `xs(dt, n)`
  es el único punto que decide entre tiempo real y sintético (el sintético es `idx · dt`).
  Esos arreglos son la **vista** al factor de submuestreo vigente; los datos tal como se
  cargaron quedan aparte (`_src_*`) y nunca se tocan (§9).
- `PcrSegment`: par de **números de muestra originales** `(ia, ib)` — no de tiempos ni
  de posiciones en la curva mostrada, así que los bundles exportados antes del cambio de
  eje siguen importando igual y el segmento es el mismo a cualquier N (§9). La posición
  en la curva sale de `exp.pos(ia)`. La tasa se deriva
  del eje del experimento en `PcrExperiment.seg_metrics` → `rate = ΔT / Δt` [°C/s], con
  `Δt = t_b − t_a`. Signo **positivo → calentamiento**, negativo → enfriamiento
  (clasificación por signo, decisión Q7).

## 4. Área con scroll + selector «View»

El contenido va dentro del `Canvas` con scrollbar vertical (`_main_sc`, mismo patrón que
Peaks/SQWV/EIS), y `_create_plot_canvas` construye **solo los ejes que pide la vista
actual** (`PLOT_VIEWS`, §4.4); los demás quedan en `None` y el código de dibujo los saltea.
Las dos piezas son complementarias: el scroll deja que la figura sea más alta que la
ventana (por eso cada gráfico conserva su tamaño), y la vista decide **cuánto** hay que
recorrer. Los seis ejes posibles son:

1. **Temperatura (°C) vs tiempo** — una curva por experimento; cada segmento se dibuja
   como una recta A→B roja (calentamiento) / azul (enfriamiento) con sus dos puntos. El
   punto A pendiente (primer clic a la espera del segundo) se marca con una «×» negra.
2. **Fotodetector (Δ V) vs ciclo** — delta por ciclo, igual que el plot en vivo (decisión Q4).
3. **Extracted heating slices** — el corte **real** de temperatura de cada segmento de
   calentamiento (`temps[lo:hi+1]`), con el tiempo re-zeroado al punto A (`_draw_extracted`).
4. **Extracted cooling slices** — lo mismo para los segmentos de enfriamiento. Color por
   índice de segmento (ciclado), leyenda `exp/segK/rate`, respeta el botón Legend. Todos
   los segmentos de experimentos visibles, auto en cada redibujo (decisiones §5.1).
5. **Heating rate (°C/s)** — scatter de **cada** segmento de calentamiento + media±std por
   experimento (`errorbar`), X = índice de experimento.
6. **Cooling rate (°C/s)** — lo mismo para enfriamiento.

### 4.1 Slices extraídos (`_draw_extracted`)

El corte usa índices ordenados `lo=min(ia,ib)`, `hi=max(ia,ib)` y re-zerea el tiempo al
punto más temprano (`xs = exp.xs(dt)[lo:hi+1] − xs[lo]`). La clasificación calentamiento vs
enfriamiento usa el signo de `rate` de `seg_metrics`, que es **invariante al orden de los
dos clics** (numerador y denominador cambian de signo juntos), así que da igual si se picó
B antes que A. Solo se dibuja la línea del corte real (sin cuerda ni marcadores). No hay
datos nuevos en el export: los slices se reconstruyen de `temps` + índices de segmento.

Como las otras pestañas, el canvas se **recrea** entero en cada redibujo (`_reset_plot_canvas`),
lo que re-arma el modo "Add segment" si seguía activo.

### 4.3 Barra de navegación de matplotlib (fila propia)

El `NavigationToolbar2Tk` **no** cuelga del canvas: vive en `self._mpl_toolbar_host`, un
frame propio empaquetado bajo `toolbar3`. Colgado bajo el canvas —como en las otras
pestañas— quedaba al pie de la figura; arriba queda siempre a la vista y sirve a
**cualquier** eje, porque el zoom actúa sobre aquel donde se arrastra.

Se probó **compartir fila** con los tres botones de segmento para recuperar ~45 px, y se
descartó: en la Raspberry las fuentes por defecto son más anchas, los botones crecen y el
toolbar —que se empaqueta último— se sale del borde. Lo que se pierde es el **zoom**, justo
lo que hace falta para picar segmentos con precisión.

El contenedor es **persistente**; lo que se destruye y recrea en cada redibujo es el
toolbar (`_reset_plot_canvas` → `_create_plot_canvas`), dentro de él. El atributo sigue
llamándose `self.toolbar_mpl`, así que el guard del picado (`_on_add_click` ignora los
clics mientras `toolbar_mpl.mode` no esté vacío: pan/zoom activo no debe añadir segmentos)
no cambia.

### 4.4 Alto de la figura: `PLOT_IN_PER_WEIGHT` × los ejes de la vista

`figsize = (PLOT_FIG_W_IN, PLOT_IN_PER_WEIGHT · Σ pesos)` con `PLOT_IN_PER_WEIGHT = 1.8"`
y `PLOT_ROW_WEIGHT` = 3 para temperatura (el interactivo) y 2 para el resto. Da:

| Vista | Ejes | Figura | Alto por eje (medido) |
|---|---|---|---|
| Temperature | 1 | 540 px | 472 |
| Photodetector | 1 | 360 px | 293 |
| Slices / Rates | 2 | 720 px | 293 / 293 |
| All (6) | 6 | 2340 px | 448, 299 ×5 |

La propiedad que importa: **un gráfico mide lo mismo esté solo o acompañado, y en cualquier
tamaño de ventana** (verificado en 800×480, 1024×600 y 1180×860: idénticos). La vista no
cambia el tamaño, cambia **cuánto scroll** hay que recorrer — de una gráfica que casi entra
en pantalla a los 2340 px de `All (6)`, que es exactamente la figura fija anterior.

**Historia, porque el diseño dio varias vueltas y todas dejaron una regla.**

1. `figsize=(7,17)` fijo. En el Pi cada eje daba ~197 px: se veía una tira.
2. Derivar el alto del viewport (selector «Plot size», default `Fit` =
   `_main_sc.winfo_height()`). En Windows salía bien; **en la Raspberry salían diminutos**,
   porque allí las filas de toolbar son más altas (fuentes de Linux), el viewport real es
   más chico y `Fit` encogía la figura para «caber» — al revés de lo que hace falta. Regla
   que quedó: **no atar el tamaño a la geometría en runtime**.
3. Tamaño fijo mayor (23.4"), 498×298 px por eje. Siguió sin convencer en el Pi.
4. Se quitó el área con scroll y se agregó el selector «View». Midió el costo exacto de no
   tener scroll: la figura se escala al hueco disponible, así que el techo pasa a ser
   `alto_ventana − chrome` (~272 px de chrome en 800×480) y un solo eje caía a **103 px**,
   los seis a **26/17 px**. Regla que quedó: **el scroll es lo que permite que la figura
   sea más alta que la ventana**; sin él no hay tamaño de gráfico que sobreviva a 480 px.
5. **Actual: scroll + selector «View».** El scroll aporta el alto, la vista aporta que no
   haya que recorrer seis gráficos para ver uno.

**Implementación.** `PLOT_VIEWS` mapea nombre → tupla de claves de eje; `_create_plot_canvas`
pone en `None` los seis atributos `ax_*` y solo crea los de la vista, con
`height_ratios=[PLOT_ROW_WEIGHT[k] …]`. Todo el dibujo tolera `None` (`_redraw`,
`_draw_extracted`, `_draw_rates_and_table`, `toggle_legend`), y `_toggle_add_mode` **avisa y
no se activa** si el eje de temperatura no está en la vista, en vez de dejar al usuario
clickeando sin efecto. La **tabla** de segmentos se llena siempre, esté o no el eje de
tasas: los números no dependen de qué se grafique. `main` se empaqueta con `fill=X` (no
`BOTH`/`expand`) a propósito: el alto lo pide la figura, y ese exceso sobre la ventana es
justo lo que el scroll recorre.

El **ancho** se reparte por lo que pide cada panel del `PanedWindow`. El izquierdo pedía
~380 px (columnas 240+120 y el título largo «Experiments (double-click to rename)», que
empuja el mínimo del `LabelFrame`); con columnas de 150+70 (`minwidth` 80/50) y título
«Experiments» la figura gana ~130 px. La ganancia es en píxeles, así que vale igual en
Linux, donde el título largo habría empujado el mínimo todavía más.

**`<Configure>` de 1 px al abrir (10/11/2026).** Al abrir la ventana de análisis, el canvas
recibe un `<Configure>` transitorio de **584×1 px** (antes de que el `PanedWindow` dentro del
área con scroll propague el alto pedido), y luego el real (800×540). Matplotlib reescalaba la
figura a 1 px y `constrained_layout` imprimía `UserWarning: constrained_layout not applied
because axes sizes collapsed to zero` en cada apertura, aunque el gráfico quedaba bien.
`_create_plot_canvas` reemplaza el bind `<Configure>` de matplotlib por uno que ignora
eventos con ancho o alto ≤ 1 px ([pcr.py `_create_plot_canvas`](../ui/analysis/pcr.py)). No es
el colapso por leyenda grande de [EventEmstatFrame.py](../ui/EventEmstatFrame.py) (`ncol`).

## 4.2 Ventana de muestras (solo vista, global)

Campos **"Show samples: [start]–[end]"** + botón **"⤢ Full"** en la barra `toolbar2`
(junto a `dt`). Recorta **solo el eje de temperatura** a un rango contiguo de índices de
muestra; **no descarta datos ni segmentos**, solo la vista. Su propósito es **ampliar una
región para seleccionar segmentos** con precisión (por eso los segmentos se siguen
dibujando dentro de la ventana).

- **Números de muestra originales**, no segundos (`_window`): robusto a cambios de `dt` y
  al submuestreo — a cualquier N la misma ventana muestra el mismo tramo de la corrida
  (`exp.span(lo, hi)` la traduce a posiciones de la curva mostrada). En blanco = rango
  completo; entradas inválidas o `start≥end` → completo. Se recorta a la última muestra
  entre experimentos visibles.
- **Global**: una sola ventana para todos los experimentos superpuestos (como `dt`).
- **Persistente**: el canvas se recrea en cada redibujo (el zoom del toolbar mpl se
  pierde), pero la ventana sobrevive porque vive en los `StringVar`. `<Return>` en
  cualquier campo → `_apply_window` (redibuja + status `Showing samples lo–hi`); "⤢ Full"
  limpia los campos.
- **Eje Y reajustado a la banda visible**: en `_redraw` ([pcr.py](../ui/analysis/pcr.py))
  las curvas y **todos** los segmentos se dibujan en coordenadas absolutas; con ventana
  activa el `xlim` es la **unión** de los tramos `[lo, hi]` de cada curva visible
  (`min(xs[lo])`, `max(xs[hi])` — cada experimento puede tener su propia base de tiempo)
  y se calcula `ylim` **solo** del corte visible
  (`temps[lo:hi+1]` de los experimentos visibles, +5 % de margen). Matplotlib recorta a la
  caja del eje, así que un segmento parcialmente fuera muestra su porción visible y el
  resto se corta (la tabla y las tasas conservan **todos** los segmentos). La ventana
  **no** se expande para encajar un segmento — recortar es el objetivo.
- **Picado restringido a la ventana**: con ventana activa, `_nearest_temp_index` limita las
  muestras candidatas a `[lo, hi]` para que A/B caigan sobre lo que se ve.
- **Round-trip**: `export_results` escribe `window_lo` / `window_hi` en la hoja `meta` (solo
  si hay ventana activa) junto a `dt`; `import_analysis` la restaura en los campos (si
  falta, deja la vista actual intacta, igual que `dt`). Los bundles viejos la traían como
  registro `window` (`a`=lo, `b`=hi) y se siguen leyendo.

## 5. Picado de segmentos (dos clics)

`_on_add_click` ([pcr.py:577](../ui/analysis/pcr.py#L577)): "➕ Add
segment" arma la captura; se elige **un** experimento en el árbol (o el único visible) y
se hacen **dos clics** sobre el eje de temperatura. Cada clic hace *snap* a la muestra
más cercana en píxeles (`_nearest_temp_index`, en `transData` para no sesgar por las
escalas dispares de s vs °C — mismo criterio que `_on_hover`/`_nearest_point` de las
otras pestañas). El par forma un segmento ligado a ese experimento; repetir añade más
(decisión Q6). Pan/zoom del toolbar debe estar apagado.

## 6. Tabla y edición

Tabla de resultados (`tree_res`): una fila por experimento con sus segmentos anidados
(`seg{k} [ia→ib]`, tipo, ΔT, Δt, tasa) y filas agregadas `⟨heating⟩` / `⟨cooling⟩` con
media±std (decisión Q9). Acciones:

- **🗑 Remove exp** (árbol izq): borra experimentos seleccionados.
- **👁 Show/Hide**: alterna visibilidad de experimentos.
- **➖ Remove segment**: borra las filas de segmento seleccionadas en la tabla.
- **🧹 Clear segments**: limpia segmentos de los experimentos seleccionados (o de todos).
- Doble clic sobre el nombre de un experimento (en cualquiera de los dos árboles) lo
  renombra in-place (las filas de segmento/agregado no son renombrables).

Cualquier cambio recomputa tabla + gráficas de tasas.

## 7. Export / Import (round-trip con segmentos)

Como las demás pestañas, permite cargar **múltiples** experimentos. `export_results`
escribe **un** libro `pcr_analysis_<ts>.xlsx` (`_ds<k>` al final si algún experimento va
submuestreado, §9) con **lo que se ve**, en columnas (desde el 30/11/2026):

| Hoja | Columnas | Contenido |
| --- | --- | --- |
| `samples` | `experiment \| i \| temp \| temp2 \| time` | una fila por muestra de temperatura; `i` = número de muestra original; `temp2`/`time` vacíos si la corrida no los trae |
| `photo` | `experiment \| i \| value` | Δ del fotodetector por ciclo (nunca se submuestrea). Una lectura fallida (celda vacía en la corrida, `NaN` en memoria) conserva su posición `i` y sale vacía ([cambios_fluorescencia.md](cambios_fluorescencia.md) §4) |
| `segments` | `experiment \| ia \| ib` | extremos en números de muestra originales |
| `meta` | `key \| experiment \| value` | `dt` (legado), `window_lo`/`window_hi`, y una fila `factor` por experimento (factor acumulado; su orden es el de los experimentos) |
| `rates` | (sin cambios) | resumen legible, no se reimporta: una fila por segmento + `mean_/std_` por tipo |

`import_analysis` reconstruye cada experimento **con sus segmentos**, restaura `dt` y la
ventana, y lee las columnas **por nombre**. Reconoce el formato por la hoja `samples`; si no
está, lee la hoja **`bundle`** de formato largo de los exports anteriores (y de los CSV
convertidos con `tools/csv_to_xlsx.py`): columna `record` con `dt`, `window`, `temp`,
`temp2`, `time`, `photo`, `segment`. Sin ninguna de las dos (p. ej. se eligió una corrida
`_pcr_data_`) avisa en el status.

**Por qué se cambió el formato.** El bundle largo ponía cada muestra en **tres filas de seis
celdas** (`temp`, `temp2`, `time`): el export de 13 corridas del 09/11 llegó a **44 MB** y
1.8 M filas, frente a 1–3 MB de cada corrida. En columnas, el mismo contenido ocupa
**×1.69 menos** (medido: 5.76 → 3.41 MB en el export del 26/10, round-trip exacto). No es
más porque lo que domina son los floats exactos (`repr`, [almacenamiento_por_experimento.md](almacenamiento_por_experimento.md)
§2), no la repetición de celdas. La reducción grande la da el submuestreo (§9).

## 8. Canal secundario (overlay de referencia)

PcrFrame ahora guarda dos temperaturas del par IR Object ↔ Termocupla (primario que
regula el PID + secundario; ver [docs/temp_source_selector.md](temp_source_selector.md)
§9). El análisis las trata como **overlay de solo lectura**: la 2ª curva se dibuja como
cross-check visual, pero **no participa** del picado de segmentos, tasas, slices
extraídos, ventana ni tabla — esos siguen sobre el **primario** (la temperatura que el
instrumento regula es la que define las tasas de calentamiento/enfriamiento).

- **Modelo.** `PcrExperiment` gana `temps_secondary` (np.array; vacío = corrida de 1
  canal). `PcrSegment` **no cambia** (los índices siguen siendo sobre `temps`).
- **Carga.** `_read_temp_csv` devuelve `(primario, secundario)`: lee la columna 0 y, si
  existe, la columna 1. Los CSV viejos de 1 columna cargan igual, con secundario vacío
  (retrocompatible). Las dos listas quedan **alineadas por muestra** (una fila con
  primario no parseable descarta también su secundario); si ninguna muestra trajo
  secundario, se devuelve `[]` y no se dibuja overlay. La **siembra en vivo**
  (`_seed_from_pcr`) toma además `data_temperature_secondary` de la corrida.
- **Dibujo** (`_redraw`, eje 1). Tras la curva primaria se dibuja la secundaria con el
  **mismo color** del experimento (`line.get_color()`), `linewidth=0.8`, `alpha=0.4` y
  **sin entrada de leyenda** (no duplica). Con la ventana de muestras activa, la Y se
  sigue calculando **solo del primario** (el overlay puede recortarse, como los
  segmentos): la ventana existe para picar sobre el primario.
- **Round-trip.** El bundle re-importable gana un registro **`temp2`** (experimento,
  índice, valor) por muestra del secundario —desde §9, la columna `temp2` de `samples`—;
  `import_analysis` lo reconstruye en `temps_secondary`. Bundles viejos sin `temp2` →
  experimento sin overlay (sin romper).
  El resumen `_rates.csv` **no** cambia (solo mide tasas del primario).
- **Checkbox "Show secondary"** (`toolbar2`, `command=self._redraw`). Bandera **global**,
  una sola para todos los experimentos: el secundario es un cross-check de solo lectura,
  o lo quieres ver o estorba — rara vez "solo el del exp 3". Por eso **no** entra al
  árbol de experimentos (que ya tiene su 👁/🚫 por experimento) ni al bundle: es vista,
  no estado del experimento, así que tampoco se persiste ni sobrevive a export→import.
  Arranca visible. La condición vive en `_redraw`
  (`if self.show_secondary.get() and exp.temps_secondary.size`): al ocultarlo la curva
  simplemente no se dibuja, así que el eje Y se reajusta solo — el bloque de la ventana
  de muestras ya calculaba la Y solo del primario y no cambia. Es independiente del
  checkbox homónimo de la gráfica en vivo
  ([temp_source_selector.md](temp_source_selector.md) §9).

## 9. Submuestreo (Downsample N)

**Problema (30/11/2026).** Los exports del análisis pesaban demasiado para compartir y
archivar (44 MB con 13 corridas, §7). Las corridas `_pcr_data_` (1–3 MB) se quedan como
están: son la fuente a resolución completa. El submuestreo es **manual**: nada se reduce
si no se pide.

**Qué hace.** Campo **`Downsample N: [1] ↻ Apply`** en la fila 1b de la barra (junto a
View; Enter también aplica). Conserva **1 de cada N muestras reales** de la curva de
temperatura (término en [GLOSSARY.md](../GLOSSARY.md): *submuestreo*):

- Empieza en la primera muestra y conserva **siempre la última** (el eje termina donde
  termina la corrida) y **los extremos A/B de cada segmento**, para que **ninguna tasa
  cambie con N**. Es la única excepción al 1-de-N puro.
- **Sin promedio ni filtro**: cada valor que queda es una muestra medida, con su `t_s`
  real. Un promedio aplanaría los sobrepicos de high/denat, que son justo lo que se revisa.
  El costo es que un 1-de-N puede saltarse la muestra del máximo de un sobrepico; para
  medir picos está la corrida original.
- Solo toca `temp`, `temp2` y `time`. El fotodetector (una lectura por ciclo) no se reduce.

**Estado global, solo lo aplicado cuenta.** `_ds_n` es un único N para toda la pestaña y
solo cambia con Apply; lo escrito en el campo sin aplicar no cuenta. Todo lo cargado
(incluida la corrida sembrada en vivo) queda a ese N, y lo que se carga o importa
**después** lo hereda (status: `downsampled ×N → …`). Cada experimento guarda sus datos tal
como se cargaron (`_src_*`), así que **`N = 1` restaura** sin recargar; `downsample()`
siempre parte de ellos, no de la vista anterior.

**Números de muestra originales.** `PcrExperiment.idx` guarda el número de muestra
original de cada muestra mostrada. Los segmentos (`ia`, `ib`), la ventana «Show samples»,
el punto A pendiente y el eje sintético legado (`idx · dt`) usan esa numeración, nunca la
posición en la curva reducida: así el mismo segmento y la misma ventana valen a cualquier
N. `exp.pos(sample)` y `exp.span(lo, hi)` traducen a posiciones. Apply descarta un punto A
pendiente (podría caer en una muestra descartada).

**Rastro en el export.** La columna `i` de `samples` es el número original (con saltos de
N); `meta` guarda el **factor acumulado** por experimento: un export ×5 importado y
reducido con N=2 queda ×10 (`ds_source × ds_n`). El nombre sugerido lleva `_ds<k>` con el
mayor factor; Import avisa `downsampled ×k`; el árbol muestra `×k` junto al conteo. Un
export reducido **no se recupera**: `N = 1` vuelve a lo que trae el archivo, no a la
corrida completa.

**Validación.** N tiene que ser un entero ≥ 1 (`abc`, `0`, `2.5`, `inf` → mensaje en el
status y no cambia nada). Un N ≥ al tamaño de la corrida más grande se rechaza porque solo
dejaría la primera y la última muestra.

**Medido (30/11/2026).** Export del 26/10 (2 corridas, 76 010 muestras): bundle 5.76 MB →
columnas 3.41 MB a N=1 (round-trip exacto) → **0.72 MB a N=5** (15 211 muestras), con las
tasas de todos los segmentos idénticas. Export del 09/11 (13 corridas, 605 712 muestras):
bundle **44.17 MB → 25.70 MB** en columnas a N=1 → **5.36 MB a N=5** (121 156 muestras;
export en 3 s). Importar ese bundle viejo tarda ~94 s en Windows: es el costo de leer
1.8 M filas como texto, no del submuestreo. Corrida Newn4 130627 a N=7: 64 185 → 9 173
muestras, misma tasa del segmento y misma ventana.

## Orden de decisiones nuevas

- **Rol del secundario:** overlay de solo lectura (no se pican segmentos ni tasas sobre él).
- **Round-trip:** el secundario se persiste en el bundle (`temp2`) para sobrevivir export→import.
- **Estilo:** tenue (mismo color, alpha 0.4, sin leyenda) para no ensuciar el plot con
  varios experimentos superpuestos.
- **Visibilidad del overlay:** un checkbox **global** (no por experimento, no persistido):
  es vista, no estado del experimento.
- **Toolbar de matplotlib:** fijo fuera del área con scroll, no colgado del canvas —
  alcanzable desde cualquier posición de scroll a cambio de ~35 px permanentes (§4.3).
- **Submuestreo (30/11/2026, §9):** manual y en el análisis, nunca al guardar la corrida;
  factor N (no Δt); solo muestras reales; extremos de segmento forzados; N global que
  hereda lo cargado después; numeración original para segmentos y ventana; Export = lo que
  se ve, en columnas; Import lee también el `bundle` viejo.

__author__ = "Edisson A. Naula"
__date__ = "2026-07-08"
