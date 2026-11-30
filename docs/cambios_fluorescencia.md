# Cambios: lectura de fluorescencia continua + estimación de tiempo

> **26/10/2026:** el guardado pasó a `.xlsx` ([almacenamiento_por_experimento.md](almacenamiento_por_experimento.md)): `photodetector_data_*.csv` / `photodetector_raw_*.csv` son las hojas `photodetector` / `photodetector_raw` del libro de la corrida, y la metadata va a la hoja `metadata` (`fluor_*`).

Archivo modificado: `ui/PcrFrame.py`

## 1. `_read_fluorescence` — muestreo continuo

Antes: encendía la luz, esperaba, tomaba **1 lectura**, apagaba. Devolvía 1 valor/ciclo.

Ahora: muestrea de forma continua (~0.1 s) modulando la luz (`pin_pcr`):

| Ventana    | Duración (default) | Luz | Clave en `settings.json` → `pcr_fluorescence` |
|------------|--------------------|-----|-----------------------------------------------|
| baseline   | 0.5 s              | OFF | `baseline_s`                                  |
| excitación | 2.0 s              | ON  | `light_s`                                     |
| post       | 0.5 s              | OFF | `post_s`                                      |

(Antes eran constantes de módulo; desde el 14/10/2026 se configuran en `settings.json`, ver §3.)

- Cadencia con *pacing* por tiempo transcurrido: `sleep(max(0, sample_dt - elapsed))`. `averages=4` por muestra (ambos en `pcr_fluorescence` desde el 14/10/2026: `sample_dt_s`, `averages`).
- **Abort-safe**: revisa `stop_udp_listenner` cada iteración; `try/finally` garantiza `pin_pcr.write(False)`. Un Stop en baseline/luz no guarda la lectura (§4).
- **Escalar acumulado** = `media(ventana luz) − media(ventana baseline)` (ventana sin muestras válidas → `None`, celda vacía; hasta el 29/11/2026 era 0.0, §4).
- Acumulación **dentro de la función** (fuente única): agrega el escalar a `data_photodetector` (plot por-ciclo) y la serie cruda a la nueva lista `data_photodetector_series`. Devuelve el escalar. El plot lo redibuja `_ui_poll_loop` cuando cambia `len(data_photodetector)`, porque el hilo del experimento no toca Tk ([pcr_fin_corrida.md](pcr_fin_corrida.md) §2).

### Estructuras / call sites
- Nueva lista `self.data_photodetector_series` (init líneas ~207 y ~390).
- Call site por-ciclo: se eliminó el `append`/`update` redundante (ahora interno).
- Lectura **final** (post-ciclos): antes solo se imprimía; ahora **también acumula** (escalar + serie + plot). Recibe el siguiente índice entero de ciclo automáticamente (comparte `data_photodetector_series`).

### CSV
- Se mantiene `photodetector_data_*.csv` (1 escalar por fila).
- **Nuevo** `photodetector_raw_*.csv` formato largo: `cycle, t_rel_s, light_on, voltage` (1 fila por muestra, todos los ciclos apilados).

## 2. Estimación de tiempo

Constantes de módulo como fuente única de verdad (también defaults de la función y sleeps previos):

```python
FLUOR_PRE_SLEEP_S = 0.5
FLUOR_BASELINE_S  = 0.5
FLUOR_LIGHT_S     = 2.0
FLUOR_POST_S      = 0.5
FLUOR_READ_TOTAL_S = FLUOR_PRE_SLEEP_S + FLUOR_BASELINE_S + FLUOR_LIGHT_S + FLUOR_POST_S  # 3.5 s
```

- `time.sleep(0.5)` previos a cada lectura → `time.sleep(FLUOR_PRE_SLEEP_S)`.
- `teorical_time_pcr` (ETA pre-primer-ciclo): suma `FLUOR_READ_TOTAL_S * cycles` (lecturas por ciclo) + `FLUOR_READ_TOTAL_S` (lectura final).
- `_estimate_remaining_time`, rama `cycles_left > 0` (camino medido): suma `FLUOR_READ_TOTAL_S` por la lectura final pendiente (las por-ciclo ya están en `avg_cycle_duration`, no se duplican).

## 3. Ventanas configurables en `settings.json` (14/10/2026)

Las cuatro duraciones y el muestreo salieron del código a `settings.json` →
`pcr_fluorescence` (`pre_sleep_s`, `baseline_s`, `light_s`, `post_s`,
`sample_dt_s`, `averages`), editables desde el ConfigFrame como el resto del tuning. Las constantes `FLUOR_*` de
[PcrFrame.py](../ui/PcrFrame.py) quedan **solo como defaults**; `FLUOR_READ_TOTAL_S`
desapareció (ahora es `total_s` del dict).

- `_fluor_cfg(dict)` valida: no numérico o negativo → default. `baseline_s` y
  `light_s` en 0 también caen al default (sin una de esas ventanas el delta
  luz − baseline no tiene sentido); `pre_sleep_s` y `post_s` sí admiten 0.
  `sample_dt_s` también admite 0 (sin pacing: tan rápido como lea el ADS);
  `averages` se trunca a entero y < 1 cae al default (4). El JSON lo guarda como
  float (`4.0`) porque el ConfigFrame guarda todo con `float()`.
- `total_s` suma solo espera + ventanas: el muestreo no cambia la duración de una
  lectura (las ventanas son por tiempo), solo cuántas muestras caen en ellas.
- **Una lectura por corrida**: `experiment_pcr` guarda `self.fluor_cfg`, y de ahí
  salen la espera previa, las tres ventanas de `_read_fluorescence`, la ETA
  (`_estimate_total_s`, `_estimate_remaining_time`) y la metadata. Así todas las
  lecturas de una corrida usan las mismas ventanas aunque se edite el archivo a
  media corrida (a diferencia de las ganancias PID, que se releen por fase).
- La preview lee `settings.json` al dibujarse; `_estimate_cycle_s` /
  `_estimate_total_s` reciben el total como argumento `fluor_s`.
- Trazabilidad: la fila de metadata del CSV de temperatura lleva
  `-fluor: pre …s base …s light …s post …s dt …s avg …`.
- `DEFAULT_SETTINGS` incluye la sección, así que un Pi con `settings.json` viejo la
  recibe con los valores de siempre al arrancar (`seed_default_settings`).

## 4. Errores del ADS y paros durante la lectura (30/11/2026)

**Estado: implementado y verificado solo en simulación y banco en Windows; pendiente de
validar en el equipo.** Revisión de código de `_read_fluorescence`:

- **Un error del ADS ya no termina la corrida.** `read_one()` va dentro de
  `try/except OSError` (los errores I2C de `adafruit`/`busio` son `OSError`): la muestra se
  descarta, el *pacing* de `sample_dt_s` se mantiene y al final de la lectura se imprime
  `Fluorescence: N ADS read error(s) (cycle C), last: …`. Antes un solo `OSError` subía hasta
  `experiment_pcr` y cerraba la corrida con `end = error: …`
  ([pcr_fin_corrida.md](pcr_fin_corrida.md) §1).
- **Ventana sin muestras válidas → `None`.** Si todas las muestras de baseline, o todas las de
  luz, fallaron, el delta es `None` y no el 0.0 de antes, que no se distinguía de una lectura
  real sin señal. Se agrega igual a `data_photodetector` para conservar la fila del ciclo: en
  la hoja `photodetector` queda una **celda vacía**. `_read_fluorescence` devuelve el float o
  `None`.
- **Aviso en pantalla.** Si hay algún `None` en `data_photodetector`, `_ui_poll_loop` agrega
  a la línea `State` `⚠ N fluorescence read(s) failed`, como el aviso de timeouts. El plot
  (`update_graph_photodetector`) dibuja `nan` en esos ciclos y calcula el límite Y solo con
  los valores válidos.
- **Stop durante baseline o luz: la lectura no se guarda.** Se devuelve `None` sin agregar
  nada a `data_photodetector`, `data_photodetector_series` ni `data_photo_timeouts` (las tres
  siguen en paso). Antes se guardaba un delta de ventanas truncadas, un 0.0 falso si aún no
  había muestras de luz. Un Stop durante la ventana `post` **sí** se guarda: el delta ya está
  completo. El ciclo truncado tampoco actualiza las estadísticas
  ([pcr_fin_corrida.md](pcr_fin_corrida.md) §3.1).
- **Análisis.** El cargador de la pestaña PCR (`_read_photo_rows`, `ui/analysis/pcr.py`)
  descartaba las filas con la celda del fotodetector vacía o no numérica, lo que habría
  corrido los números de ciclo al aparecer celdas vacías. Ahora una fila de datos con celda
  vacía da `NaN` **en su posición**, y el export/import del libro de análisis conserva ese
  índice (celda vacía ↔ `NaN`). Las filas completamente vacías se siguen saltando.

## Decisiones tomadas (para retomar)
- Acumulación: serie completa + escalar derivado.
- Escalar: delta luz − baseline.
- Duraciones: `settings.json` → `pcr_fluorescence` (§3), una lectura por corrida; `use_diff` sigue en `photoreceptor`.
- Canales del ADS (11/11/2026): `photoreceptor.ch_p`/`ch_n` (par diferencial, o canal single-ended si `use_diff` = 0), leídos en cada muestra vía `photoreceptor_channels`; default 0-1 (TIA actual), el rediseñado va en 2-3 ([tia_fotodiodo.md](tia_fotodiodo.md) §7).
- Cadencia: `averages` (4) + pacing por tiempo transcurrido (`sample_dt_s`, 0.1 s), ambos en `pcr_fluorescence`.
- CSV crudo: nuevo archivo formato largo.
- Lectura final: se acumula igual que las de ciclo (índice = siguiente entero).
- Lógica de acumulación dentro de la función.
- Aborto: chequeo de stop + `try/finally`; desde el 30/11/2026, un aborto en baseline/luz no guarda la lectura (§4).
- Plot: un punto por read (sin plot en vivo de crudas).
- Estimación: teórico + lectura final, y también en camino medido; total desde `self.fluor_cfg`.

## Pendiente de verificar
Código de ruta hardware (Pi): pasa `pyrefly` (38 errores preexistentes, sin nuevos) pero **no** se ejecutó un ciclo real. Confirmar en el instrumento: timing del muestreo, contenido del CSV crudo y el ETA mostrado.
Del 30/11/2026 (§4), también sin probar en el equipo: que un error I2C aislado del ADS solo
imprima la línea `Fluorescence: N ADS read error(s)` y la corrida siga, y que un Stop a mitad de
la lectura no deje una fila nueva en `photodetector`.
