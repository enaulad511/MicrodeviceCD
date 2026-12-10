# Selector de fuente de temperatura

> **26/10/2026:** el guardado pasó a `.xlsx` ([almacenamiento_por_experimento.md](almacenamiento_por_experimento.md)): el `prefix_col` del CSV PCR son las filas `temp_source`/`cols` de la hoja `metadata`, el CSV de tres columnas es la hoja `temperature` y el CSV largo de Quick Control es la hoja `data` de `unified_*.xlsx`.

## Qué es

El broadcast UDP del disco (`...UDP:<t_amb>:<t_obj>:<t_tc>`) trae **tres**
temperaturas, no una: las dos primeras son del sensor infrarrojo **MLX90614**
(ambiente y objeto) y la tercera es la termocupla **MAX31855**. El firmware las
arma así:

```python
# firmware del disco (fuera de este repo)
line = f"{t_amb}:{t_obj}:{t_tc}"   # cualquier campo puede venir "None" / "NS"
```

> La calibración de emisividad del MLX90614 (`ε = 0.96`, afecta sólo a `t_obj`)
> vive en el firmware del Pico: [mlx90614_emisividad.md](mlx90614_emisividad.md).
> El camino de fallo de una lectura del IR (EIO, flag de error → `None` →
> "sostener último valor") está en
> [mlx90614_fiabilidad_lectura.md](mlx90614_fiabilidad_lectura.md).

Hasta ahora `Drivers/ClientUDP.py` sólo parseaba el tercer campo (termocupla) y
lo reenviaba. Este cambio agrega un **selector de fuente** para que el usuario
elija cuál de las tres temperaturas usan los experimentos, en tres lugares:
la ventana **PCR** (`ui/PcrFrame.py`), y las tabs de control manual
**Temperature** (`ui/TemperatureFrame.py`) y **Quick Control**
(`ui/QuickControlFrame.py`).

## Decisiones de diseño

### 1. ClientUDP reenvía las tres; el frame elige (no el driver)

`ClientUDP._run_loop` parsea los tres campos y los reenvía en la lista del
callback `[t_amb, t_obj, t_tc, ts]` (antes eran `[0, 0, temp, ts]`: los dos
slots reservados ahora llevan las IR). El driver queda **genérico** —relata
datos crudos— y cada frame selecciona el índice según su combobox. Esto es
retrocompatible: el índice 2 sigue siendo la termocupla, así que los cuatro
consumidores existentes que leían `temps_list[2]` no se rompen
(`Drivers/ClientUDP.py:231-261`).

`latest_temp` (para lectores directos) y `data_temps` conservan el **último
valor válido por campo** —no se pisan con `None`— y `latest_temp` sigue siendo
la termocupla por compatibilidad.

### 2. Parseo tolerante a `None` / `NS`

Cualquier campo puede llegar como el literal `"None"` (sensor con excepción) o
`"NS"` (no sensor). `_parse_temp` (`Drivers/ClientUDP.py`) devuelve `float` o
`None` en lugar de reventar el parseo de todo el mensaje —antes `float(temps[2])`
tiraba y se descartaba el broadcast completo—. `nan` / `inf` también son `None`
(`float()` los parsea), y la termocupla pasa además por un filtro de rango + salto en
los dos protocolos de disco
([mlx90614_fiabilidad_lectura.md](mlx90614_fiabilidad_lectura.md) §7). Por eso `MainGUI.on_message_tester`
(el test de conexión del disco) ahora acepta **cualquiera** de las tres
temperaturas para confirmar conexión, no sólo la termocupla
(`ui/MainGUI.py:311-322`).

### 3. Persistencia: una clave global en settings.json

La elección se guarda como clave canónica **`temp_source`** en
`resources/settings.json` (`"thermocouple"` / `"ir_object"` / `"ir_ambient"`),
no el índice del payload, para sobrevivir un reordenamiento futuro de los
campos. Vive en `templates/utils.py` junto a la tabla `TEMP_SOURCES` y helpers
(`temp_source_labels`, `temp_source_index`, `temp_source_key`,
`temp_source_label`, `read_temp_source`, `write_temp_source`); sembrada en
`DEFAULT_SETTINGS` para auto-repararse. Cada frame **lee al construir y escribe
al cambiar**; no hay sync en vivo entre frames (el valor queda consistente la
próxima vez que se abre cada uno).

### 4. En PCR la fuente maneja el PID (bloqueada durante la corrida)

En `PcrFrame`, `self.temp` es la variable que **todo el lazo térmico** regula
(`_reach_temperature_pi`, `_hold_phase`, decisiones de calentar/enfriar). El
selector fija qué campo del payload alimenta `self.temp`
(`update_displayed_temperature`, índice `temp_source_idx`). Como cambiar de
sensor a mitad de experimento cambiaría el setpoint efectivo (IR objeto y
termocupla leen distinto), el combobox se **deshabilita** mientras
`running_experiment` es `True` (`callback_start_experiment`) y se rehabilita al
restaurar la UI (`_restore_input_ui`). El combobox vive en la barra de botones
(`_build_source_selector`), que permanece visible durante la corrida (a
diferencia de las entradas y la barra de proyecto, que se ocultan).

### 5. Sensor caído: sostener último valor + avisar

Si el sensor elegido viene ausente (`None`), se **sostiene el último valor
válido** (igual que el `except` que ya tenía PcrFrame) y se marca
`temp_source_bad`, que se surtea en el status:
`⚠ IR Object unavailable — holding last value`. No hay auto-fallback silencioso
a termocupla —cambiar la fuente de control sin avisar es justo el susto que el
bloqueo-durante-la-corrida evita—. En PCR el aviso va al `svar_status`; en
Temperature a un `lbl_status` nuevo del panel de control; en Quick Control al
`_set_status` existente.

### 6. Metadata: la fuente queda registrada

- **PCR**: se agrega `-temp_source: <label>` al `prefix_col` que encabeza el CSV
  de temperaturas (`callback_start_experiment`).
- **Temperature**: el encabezado de columna incluye la fuente
  (`Temp IR Object (°C)`).
- **Quick Control**: para corridas de temperatura se agrega `tsrc=<label>` al
  meta que arma el sufijo del nombre de archivo (`start_reading`); en modo
  "All (3 temps)" el valor es `tsrc=All`.

### 7. Quick Control: graficar las 3 temperaturas a la vez

`ui/QuickControlFrame.py` agrega una 4ª entrada al combobox, **`"All (3 temps)"`**
(`ALL_TEMPS_LABEL`), que activa `self.temp_all_mode`. Es un modo **local a Quick
Control** — no se agrega a `templates.utils.TEMP_SOURCES`/`temp_source_labels()`
(así PcrFrame y TemperatureFrame no la ofrecen, porque no aplica a un lazo PID
de un solo sensor) y **no se persiste** en el `temp_source` global de
`settings.json` (seleccionarla no toca el valor que lee PcrFrame; queda el
último single-source elegido).

- **Filtro por canal.** El promedio móvil de 4 muestras deja de ser un único
  `temps_filter`; ahora es `self.temp_filters` (3 buffers independientes, uno
  por índice de payload). Así el modo "All" luce igual que el modo de un solo
  canal —cada línea es la misma suavización que ya se confiaba—, y
  `_thermocouple_reader` (single-source) y `_read_all_temps` (All) leen del
  mismo array.
- **Modelo de datos unificado.** Cada corrida (`run` en `self.runs`) gana
  `run["cols"]`: la lista de nombres de columna (`["Thermocouple"]` en
  single-source, `["IR Ambient","IR Object","Thermocouple"]` en All,
  `["Voltage"]` en fluorescencia). `run["v"]` pasa de lista de escalares a
  lista de filas (`[c0, c1, ...]`, largo `len(cols)`); single-source es
  simplemente el caso de 1 columna. `_acquire` arma la fila con
  `_read_all_temps()` (All) o `[self._thermocouple_reader()]` (single/fluor).
- **Combobox bloqueado durante la lectura.** Cambiar de fuente/modo a mitad de
  una corrida rompería el modelo de filas (`cols` se fija al iniciar en
  `start_reading`, pero `_acquire` lee el modo *en vivo*): filas de distinto
  largo corromperían `_redraw`/CSV. Por eso `cbo_temp_source` se deshabilita en
  `start_reading` junto a los demás controles y se rehabilita en
  `stop_reading`, igual que ya hacían `chk_sig_temp`/`chk_sig_fluor`/
  `chk_keep`.
- **Sensor caído en modo All.** `_read_all_temps` sostiene el último valor
  **por canal** (no todo-o-nada) y el aviso lista los caídos por nombre:
  `⚠ IR Object unavailable — holding last value` (uno) o
  `⚠ IR Object, IR Ambient unavailable — holding last value` (varios).
- **Colores fijos por canal + leyenda adaptativa.** `TEMP_CHANNEL_COLORS`
  (`IR Ambient`→azul, `IR Object`→naranja, `Thermocouple`→rojo) se aplica en
  `_redraw` tanto en modo All como single-source, para que un canal mantenga su
  color aunque se apilen corridas (Keep data). La leyenda se muestra siempre
  que haya **más de 1 corrida** (Keep data) **o más de 1 columna** (modo All,
  incluso con una sola corrida); las etiquetas son solo el nombre del canal
  (`IR Object`) con una corrida, o `R{run} {canal}` con varias apiladas.
- **CSV en formato largo.** `save_data` cambia de
  `t_s,value,signal,run` a **`t_s,value,channel,signal,run`**: una fila por
  muestra y canal. Esto soporta sin celdas vacías que Keep data mezcle, en el
  mismo archivo, corridas de distinta forma (single-source de 1 columna, All
  de 3, fluorescencia con `channel="Voltage"`). Nada más en el repo relee estos
  CSV, así que el cambio de encabezado es seguro.
- **Retención (Keep data) sin cambios de regla.** Igual que un cambio de fuente
  single→single ya no limpiaba el plot, pasar a/desde "All" tampoco lo hace —
  solo un cambio de señal (temp↔fluor) limpia. Los colores fijos por canal +
  las etiquetas `R{run} {canal}` mantienen legible una mezcla de corridas de 1
  y 3 columnas.
- **`_set_status` a prueba de encoding.** Los avisos de sensor caído usan `⚠` y
  `—`; en una consola cp1252 (Windows sin UTF-8) `print()` con esos caracteres
  lanza `UnicodeEncodeError`. Como `_set_status` se llama **desde dentro** de
  `_thermocouple_reader`/`_read_all_temps`, que a su vez corren dentro del
  `try` de `_acquire`, ese error se tragaba silenciosamente en el `except`
  genérico —la muestra se descartaba y el label nunca llegaba a actualizarse
  con el aviso real—. `_set_status` ahora configura el label **antes** de
  intentar el `print` (Tk sí soporta Unicode sin problema) y el `print` cae a
  un fallback ASCII (`encode("ascii","replace")`) si falla.

### 8. PCR: el label durante la corrida

`_ui_poll_loop` arma la primera línea del status (`ui/PcrFrame.py`). Muestra el
primario (regula el PID), el secundario del par (sección 9) y IR Ambient como
referencia:

```
Temperature: 94.12 °C [Thermocouple]  (IR Object 92.3, IR Ambient 25.1)
State: Reach High temp
Time passed: 2 m 14.3 s -- cycles: 3/30 -- Estimated finish: 41m 8.0s
```

- **Primario y secundario suavizados; IR Ambient crudo.** El número principal es
  `self.temp` (la fuente elegida, suavizada α=0.3: lo que el PID regula, sección
  4). El secundario del par (`self.temp_secondary`, también suavizado, ver sección
  9) va entre paréntesis con su nombre — **coincide con la 2ª curva del plot**. IR
  Ambient va crudo desde `self.temps_raw[0]` como referencia (`N/A` si viene
  ausente); no se plotea ni se guarda.
- **Aviso solo para el primario.** El `⚠ … holding last value` queda reservado
  para la fuente que maneja el PID (sección 5). El secundario, ante sensor caído,
  sostiene su último valor (no muestra `N/A` porque está en la curva); IR Ambient
  sí muestra `N/A` si falta.
- **Reconstrucción completa cada tick.** `_ui_poll_loop` arma el status entero
  (`Temperature…` / `State: …` / `Time passed…`) desde cero en cada iteración;
  es el único escritor de `svar_status` durante la corrida. El patrón previo
  leía y partía el valor anterior (`get().split("\n")`) para parchar índices
  concretos, lo que asumía **una línea por slot**: al poner `State:` en su propia
  línea (dos `\n` en el status) las líneas viejas dejaban de sobreescribirse y el
  label crecía sin límite (una línea por tick). Reconstruir sin releer fija el
  número de líneas.

### 9. PCR: captura y plot del par IR Object / Termocupla

Solo en PCR se capturan, suavizan, plotean y guardan **dos** temperaturas del
par IR Object ↔ Termocupla: el **primario** (regula el PID) y el **secundario**
(el complemento). Todo es host-only.

- **IR Ambient fuera de PCR.** El combobox de fuente en `PcrFrame` se restringe a
  Termocupla e IR Object (`PCR_TEMP_SOURCE_KEYS`); IR Ambient no es temperatura de
  la muestra, solo referencia en el label. Si el `temp_source` global persistido
  fuese `ir_ambient`, `PcrFrame` cae a termocupla al construir y `_on_temp_source_changed`
  lo re-fija. El secundario es el complemento del par: `_secondary_idx()` devuelve
  IR Object(1) si el primario es termocupla(2), y termocupla(2) en cualquier otro caso.
- **Secundario: mismo modelo que el primario.** `update_displayed_temperature`
  lee ambos canales, los suaviza (α=0.3) y los anexa **alineados por índice** a
  `data_temperature` y `data_temperature_secondary` (misma longitud), junto con el
  instante de recepción en `data_time`. Cada canal
  arranca en **20°** (seed) y ante sensor caído **sostiene el último valor** (igual
  que el primario para el PID). El 20° solo aparece si ese canal nunca entregó
  lectura. El PID **nunca** recibe 20°: sigue con hold-last + frescura (seguridad).
- **Plot de dos curvas.** `init_temperature_graph` crea `self.line` (primario) y
  `self.line_secondary`, coloreadas por canal (`PCR_TEMP_CHANNEL_COLORS`: Termocupla
  rojo, IR Object naranja) con leyenda. `update_graph_temperature` refresca ambas
  en la misma ventana deslizante, sobre un **eje X en segundos reales** compartido
  (`data_time`, ver [pcr_eje_tiempo.md](pcr_eje_tiempo.md)); la ventana se sigue
  contando en muestras.
- **CSV de tres columnas.** `save_data_temps_file` escribe
  `[primario, secundario, t_s]` por fila (fila 0 sigue siendo el `prefix_row`, extendido
  con `cols: <pri>|<sec>|t_s`, `start:` y el resumen de cadencia). El loader del análisis
  (`ui/analysis/pcr.py:_read_temp_csv`) lee por posición y tolera columnas ausentes, así
  que las columnas 2ª y 3ª son retrocompatibles. La 3ª (`t_s`, tiempo real de
  adquisición) se agregó en [pcr_eje_tiempo.md](pcr_eje_tiempo.md).
- **Checkbox "Show secondary" (solo vista).** Un `ttk.Checkbutton` junto al combobox
  de fuente (`_build_source_selector`, `row=0, column=2`) esconde la curva secundaria
  sin tocar nada más: el canal se sigue leyendo, suavizando, mostrando en el status
  label y escribiendo en la columna 1 del CSV — el loader del análisis lee esa columna
  **por posición**, así que dejar de escribirla desalinearía `t_s`. Arranca visible
  (comportamiento de siempre) y **no se persiste**; a diferencia del combobox **no se
  deshabilita durante la corrida** (es vista, y corriendo es cuando más se usa).
  Tres detalles que no son opcionales:
  - `init_temperature_graph` **recrea** las `Line2D` en cada Start, así que re-aplica
    `set_visible(self.show_secondary.get())` — si no, la curva reaparecería al arrancar.
  - `relim()` cuenta las líneas ocultas por defecto: tanto el callback como
    `update_graph_temperature` usan **`relim(visible_only=True)`**, o el eje Y seguiría
    estirado por la curva escondida (IR Ambient ~25 °C vs primario ~95 °C). Reescalar
    es justamente el motivo de esconderla.
  - La leyenda se reconstruye con solo los handles visibles (`_refresh_temp_legend`):
    anunciar un canal que no se dibuja confunde más que ayuda.
  A la curva oculta se le siguen poniendo datos, para que volver a mostrarla sea
  instantáneo y no espere a la siguiente muestra. El overlay equivalente en la pestaña
  de análisis tiene su propio checkbox, independiente
  ([pcr_analisis.md](pcr_analisis.md) §8).
- **Watchdog "ambas caídas".** Si ni el primario ni el secundario entregan lectura
  fresca por `temp_dead_s` segundos seguidos, `_check_temp_watchdog` (llamado desde
  `_ui_poll_loop`, hilo principal) señaliza los stop-events y el hilo del experimento
  desmonta ordenadamente (idempotente vía `_temp_abort_triggered`). La ventana es
  configurable: `settings.json` → `pidControllerRPM.temp_stale_s` (default **10 s**,
  también en `DEFAULT_SETTINGS`, así que el *seeder* la siembra tras un update). Se lee
  **una vez por corrida** en `callback_start_experiment` (`_read_temp_dead_s`), no en
  el watchdog, que corre a ritmo de UI: editarla en el ConfigFrame aplica desde la
  siguiente corrida. Un valor no numérico o `<= 0` cae a `PCR_TEMP_DEAD_S` (10 s) para
  que un tecleo erróneo nunca desarme el watchdog. (Era 5 s fijo hasta el 13/10/2026.) Al inicio, un
  **start-gate** en `experiment_pcr` espera hasta `pidControllerRPM.temp_start_wait_s`
  (default 3 s, `PCR_TEMP_START_WAIT_S`; configurable desde el 13/10/2026) una
  primera lectura válida de cualquiera de los dos (`_temp_ever_valid`); si no llega,
  no arranca (retorna y `experiment_pcr` desmonta sin guardar; [pcr_fin_corrida.md](pcr_fin_corrida.md)). Un glitch UDP puntual
  no detiene: los valores sostenidos mantienen plot/CSV hasta que se cumpla la ventana.

### 10. Ciclo de vida del socket: lo cierra el hilo receptor (14/10/2026)

**Síntoma.** En Quick Control, cada Stop de la lectura de temperatura imprimía
`str error: [Errno 9] Bad file descriptor` (en Windows, `WinError 10038`).

**Causa.** Era una carrera entre hilos, no un fallo de red. `stop()` cerraba el socket
**desde el hilo de la UI** mientras el hilo receptor estaba bloqueado dentro de
`recvfrom`, hasta `recv_timeout_sec` (0.1 s en Quick Control y TemperatureFrame). Al
volver, el descriptor ya no existía, y el `except` genérico del lazo lo imprimía antes de
ver la orden de parar. Reproducido: 20 de 20 Stops con error.

**Fix.** El hilo receptor es el **dueño** del socket:

- **`_run_loop`** ([ClientUDP.py:193](../Drivers/ClientUDP.py#L193)) toma una
  referencia local y cierra el socket en su `finally`. El lazo
  (`_receive`, [ClientUDP.py:209](../Drivers/ClientUDP.py#L209)) termina si se activa el
  evento **o** si `self._sock` dejó de ser su socket. Por eso un hilo viejo no revive aunque
  alguien limpie un evento compartido.
- **`stop()`** ([ClientUDP.py:142](../Drivers/ClientUDP.py#L142)) solo señala, suelta la
  referencia y espera al hilo (2 s). Cierra el socket únicamente si no hubo hilo vivo que
  lo hiciera, y no hace `join` si lo llama el propio hilo.
- **`stop_testing()`** ([ClientUDP.py:166](../Drivers/ClientUDP.py#L166)), que la prueba
  de conexión de `MainGUI` llama **desde el callback del propio hilo**, solo señala y
  suelta la referencia; el lazo sale y cierra en la vuelta siguiente.

Verificado con la versión anterior contra la nueva:

| caso | antes | ahora |
|---|---|---|
| 20 Start/Stop con tráfico | 20 errores | 0 errores |
| `stop_testing()` desde el callback | — | sin errores |
| Evento de stop externo compartido (patrón de PCR) | — | el hilo sale y cierra solo, sin errores |

## Orden de los campos (crítico)

| índice payload | campo    | sensor            | clave          | etiqueta      |
|:--------------:|----------|-------------------|----------------|---------------|
| 0              | `t_amb`  | MLX90614 ambiente | `ir_ambient`   | IR Ambient    |
| 1              | `t_obj`  | MLX90614 objeto   | `ir_object`    | IR Object     |
| 2              | `t_tc`   | MAX31855 termocupla | `thermocouple` | Thermocouple |

El combobox se muestra en orden **Thermocouple, IR Object, IR Ambient**
(termocupla primero = comportamiento por defecto previo). **Excepción:** el
combobox de PCR omite IR Ambient (sección 9), quedando **Thermocouple, IR Object**.

__author__ = "Edisson A. Naula"
