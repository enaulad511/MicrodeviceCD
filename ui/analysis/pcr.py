# -*- coding: utf-8 -*-
import os
import time
from tkinter.filedialog import askopenfilename, asksaveasfilename

import numpy as np
import ttkbootstrap as ttk
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg, NavigationToolbar2Tk
from matplotlib.figure import Figure

from templates.utils import experiment_dir
from templates.xlsx_io import (
    XLSX_FILETYPES,
    read_sheets_text,
    write_workbook,
    xlsx_path,
)
from ui.analysis.common import plt


# ---------------------------------------------------------------------------
# Modelo de datos (PCR)
# ---------------------------------------------------------------------------
# Cadencia nominal del firmware del disco (sample_ms = 80) cuando se escribieron
# los CSV que NO llevan columna t_s. Es una constante HISTÓRICA, no un parámetro
# de operación: la cadencia real la fija el firmware y desde t_s se mide sola, así
# que esto solo sirve para reconstruir el eje de archivos viejos. Sigue siendo una
# suposición — el campo dt de la pestaña es editable justo por eso.
# Ver docs/pcr_eje_tiempo.md.
PCR_LEGACY_DT_S = 0.08

# Vistas del área de gráficas: cada entrada es la lista de ejes que se construyen, por
# clave. Los que no están en la vista **no se crean** (`self.ax_* = None`) y todo el
# código de dibujo lo tolera. "All (6)" reproduce la vista histórica de los 6 apilados.
PLOT_VIEWS = {
    "Temperature": ("temp",),
    "Photodetector": ("photo",),
    "Slices": ("ext_heat", "ext_cool"),
    "Rates": ("heat", "cool"),
    "All (6)": ("temp", "photo", "ext_heat", "ext_cool", "heat", "cool"),
}
PLOT_VIEW_NAMES = tuple(PLOT_VIEWS)
PLOT_VIEW_DEFAULT = "Temperature"

# Peso relativo de cada eje (el de temperatura, que es el interactivo, se lleva 1.5
# veces lo de los demás) y pulgadas de figura por unidad de peso.
#
# El alto de la figura es `PLOT_IN_PER_WEIGHT · Σ pesos de los ejes de la vista`, dentro
# del área con scroll. De ahí sale la propiedad que hace que las dos cosas conviyan: un
# gráfico mide **lo mismo** esté solo o acompañado (temperatura ≈ 540 px, los otros
# ≈ 360 px), y lo que cambia la vista es **cuánto hay que hacer scroll**, no el tamaño.
# "All (6)" da 23.4", exactamente la figura fija anterior.
#
# Es una constante a propósito: hubo una versión que derivaba el alto de
# `_main_sc.winfo_height()` y en la Raspberry salían diminutos —las filas de toolbar son
# más altas con las fuentes de Linux, el viewport real es más chico y la figura se
# encogía para "caber"—. **No volver a atar esto a la geometría en runtime**; para
# cambiar el tamaño se edita PLOT_IN_PER_WEIGHT. Ver docs/pcr_analisis.md §4.4.
PLOT_ROW_WEIGHT = {"temp": 3, "photo": 2, "ext_heat": 2, "ext_cool": 2, "heat": 2, "cool": 2}
PLOT_IN_PER_WEIGHT = 1.8
PLOT_FIG_W_IN = 8.0


class PcrSegment:
    """Un tramo de dos puntos (por número de muestra) sobre la curva de temperatura.

    `ia`/`ib` son números de muestra **originales** de la corrida (`PcrExperiment.idx`),
    no posiciones en la curva mostrada: así el segmento es el mismo a cualquier factor
    de submuestreo (docs/pcr_analisis.md §9).

    La tasa se deriva del eje temporal del experimento: rate = ΔT / Δt [°C/s], donde
    Δt sale del tiempo real medido (t_s) o, en archivos viejos, del dt sintético.
    Signo positivo → calentamiento; negativo → enfriamiento (clasificación por signo,
    decisión Q7).
    """

    def __init__(self, ia, ib):
        self.ia = int(ia)
        self.ib = int(ib)


def _pos_of(idx, sample):
    """Posición de `sample` en el arreglo ordenado de números de muestra `idx`, o None
    si esa muestra no está (descartada por el submuestreo o fuera de la corrida)."""
    p = int(np.searchsorted(idx, sample))
    if p < idx.size and int(idx[p]) == sample:
        return p
    return None


class PcrExperiment:
    """Una corrida PCR: serie de temperatura (densa) + fotodetector por ciclo.

    Desde la columna `t_s`, PcrFrame guarda el **tiempo real** de adquisición de cada
    muestra y el eje X sale de ahí. Los CSV anteriores no la traen: para ellos el
    tiempo se sintetiza con el dt global de la pestaña (X = idx·dt). Esa resolución es
    **por experimento** (`xs()`), para que una corrida vieja y una nueva superpuestas
    en el mismo eje sigan siendo cada una honesta. Ver docs/pcr_eje_tiempo.md.

    Los segmentos de tasa se pican a mano sobre la curva de temperatura y se guardan
    como pares de **números de muestra** (no de tiempos), así que los bundles exportados
    antes de este cambio siguen importando igual.

    Submuestreo (docs/pcr_analisis.md §9): los datos tal como se cargaron quedan en
    `_src_*` y nunca se tocan; `temps`/`temps_secondary`/`times`/`idx` son la **vista**
    al factor vigente (`downsample`). `idx` es el número de muestra original de cada
    muestra mostrada: `arange(n)` en una corrida completa, con saltos en una reducida.
    """

    def __init__(
        self, name, temps, photo=None, temps_secondary=None, times=None, idx=None, ds_source=1
    ):
        self.name = name
        src_t = np.asarray(temps, dtype=float)
        n = src_t.size
        self._src_temps = src_t
        # Eje temporal real (s desde el inicio de la corrida), alineado por muestra
        # con `temps`. Vacío = corrida sin t_s (CSV viejo) → eje sintético. Nunca más
        # largo que la curva (la siembra en vivo puede llevar una muestra de más).
        self._src_times = np.asarray(times if times is not None else [], dtype=float)[:n]
        # Canal secundario del par (overlay de solo lectura, ver docs/pcr_analisis.md
        # §8): se dibuja tenue junto al primario pero NO participa del picado de
        # segmentos ni de las tasas. Vacío = corrida de 1 canal (CSV viejo / sin par).
        self._src_temps2 = np.asarray(
            temps_secondary if temps_secondary is not None else [], dtype=float
        )[:n]
        self._src_idx = (
            np.arange(n, dtype=np.int64) if idx is None else np.asarray(idx, dtype=np.int64)[:n]
        )
        # Factor que ya traían los datos fuente (un export reducido importado); el
        # factor de la pestaña se aplica encima → `ds_factor` es el acumulado.
        self.ds_source = max(1, int(ds_source))
        self.ds_n = 1
        self.temps = self._src_temps
        self.times = self._src_times
        self.temps_secondary = self._src_temps2
        self.idx = self._src_idx
        self.photo = np.asarray(photo if photo is not None else [], dtype=float)
        self.visible = True
        self.segments = []  # list[PcrSegment]

    @property
    def source_size(self):
        """Muestras de temperatura tal como se cargaron (antes del submuestreo)."""
        return self._src_temps.size

    @property
    def ds_factor(self):
        """Factor de submuestreo acumulado respecto de la corrida original."""
        return self.ds_source * self.ds_n

    def last_sample(self):
        """Número de muestra original de la última muestra, o -1 si no hay curva."""
        return int(self._src_idx[-1]) if self._src_idx.size else -1

    def downsample(self, n):
        """Submuestreo: conserva 1 de cada `n` muestras reales de los datos fuente,
        empezando por la primera, más la última y los extremos A/B de cada segmento
        (para que las tasas no cambien con N). Sin filtro ni promedio: cada valor que
        queda es una muestra medida. `n = 1` restaura la resolución completa."""
        n = max(1, int(n))
        self.ds_n = n
        size = self._src_temps.size
        if n == 1 or size == 0:
            keep = None
        else:
            mask = np.zeros(size, dtype=bool)
            mask[::n] = True
            mask[-1] = True
            for seg in self.segments:
                for sample in (seg.ia, seg.ib):
                    p = _pos_of(self._src_idx, sample)
                    if p is not None:
                        mask[p] = True
            keep = np.flatnonzero(mask)
        if keep is None:
            self.temps = self._src_temps
            self.times = self._src_times
            self.temps_secondary = self._src_temps2
            self.idx = self._src_idx
            return
        self.temps = self._src_temps[keep]
        self.idx = self._src_idx[keep]
        # Secundario y tiempo pueden ser más cortos que la curva: se conservan las
        # mismas posiciones que caen dentro de cada serie, y siguen alineados por
        # posición con `temps` (keep está ordenado).
        self.times = self._src_times[keep[keep < self._src_times.size]]
        self.temps_secondary = self._src_temps2[keep[keep < self._src_temps2.size]]

    def pos(self, sample):
        """Posición en la curva mostrada del número de muestra `sample`, o None."""
        return _pos_of(self.idx, sample)

    def span(self, lo, hi):
        """Posiciones [pa, pb) de las muestras mostradas con número en [lo, hi]."""
        pa = int(np.searchsorted(self.idx, lo, side="left"))
        pb = int(np.searchsorted(self.idx, hi, side="right"))
        return pa, pb

    def xs(self, dt, n=None):
        """Eje X en segundos de las primeras `n` muestras (por defecto, toda la curva).

        Devuelve el tiempo REAL medido cuando el experimento lo trae (columna `t_s` o
        corrida en vivo); si no, lo sintetiza con el `dt` global de la pestaña a partir
        del número de muestra original (`idx · dt`), así que también vale para una
        curva submuestreada. Este es el único punto donde se decide entre uno y otro.
        """
        if n is None:
            n = self.temps.size
        if self.times.size:
            if self.times.size >= n:
                return self.times[:n]
            # Defensivo: serie de tiempo más corta que la curva. El loader alinea las
            # series, así que no debería pasar; se completa para no romper el dibujo.
            k = self.times.size
            pad = self.times[-1] + dt * (self.idx[k:n] - self.idx[k - 1])
            return np.concatenate([self.times, pad])
        return self.idx[:n] * dt

    def seg_metrics(self, seg, dt):
        """(t_a, t_b, T_a, T_b, dT, dt_s, rate) o None si los índices no son válidos."""
        pa, pb = self.pos(seg.ia), self.pos(seg.ib)
        if pa is None or pb is None or pa == pb:
            return None
        xs = self.xs(dt)
        t_a, t_b = float(xs[pa]), float(xs[pb])
        t_from, t_to = float(self.temps[pa]), float(self.temps[pb])
        d_temp = t_to - t_from
        d_time = t_b - t_a
        rate = d_temp / d_time if d_time != 0 else float("nan")
        return (t_a, t_b, t_from, t_to, d_temp, d_time, rate)


# ---------------------------------------------------------------------------
# Pestaña: análisis PCR (temperatura + fotodetector · tasas de calentamiento/enfriamiento)
# ---------------------------------------------------------------------------
class PcrAnalysisFrame(ttk.Frame):
    """Pestaña de análisis PCR: carga corridas guardadas por PcrFrame (temperatura +
    fotodetector) o siembra la corrida en memoria, dibuja las curvas y mide tasas de
    calentamiento/enfriamiento picando dos puntos sobre la curva de temperatura.

    Cuatro ejes apilados (temperatura, fotodetector, tasa de calentamiento, tasa de
    enfriamiento) dentro del área con scroll vertical, igual que las otras pestañas.
    """

    def __init__(self, master, owner, plotter=None, pcr_frame=None, **kwargs):
        super().__init__(master, **kwargs)
        self.owner = owner
        self.experiments = []  # list[PcrExperiment]
        self._tree_ref = {}  # iid árbol izq → ("exp", exp)
        self._res_ref = {}  # iid tabla → ("exp", exp) | ("seg", exp, seg)
        self._legend_visible = True
        self._add_mode = False  # captura de clics para añadir segmentos
        self._pick_cid: int | None = None
        self._pending_ia: int | None = None  # primer punto de un segmento pendiente
        self._pending_exp: "PcrExperiment | None" = None
        self._temp_lines = {}  # id(exp) → Line2D (para snapping del pick)
        self._rename_entry: "ttk.Entry | None" = None
        # Factor de submuestreo APLICADO (global, decisión §9): lo escrito en el campo
        # sin Apply no cuenta. Lo que se carga o importa después lo hereda.
        self._ds_n = 1

        self._build_ui()
        self.dt_var.set(f"{self._default_dt():.9g}")
        # Siembra: corrida PCR en memoria (data_temperature / data_photodetector).
        # pcr_frame es None cuando la ventana se abre desde electroquímica.
        if pcr_frame is not None:
            self._seed_from_pcr(pcr_frame)
        self._refresh_tree()
        self._redraw()

    # ------------------------------------------------------------------ UI
    def _build_ui(self):
        # --- Toolbar fila 1: archivo (izq) + globales (der) ---
        toolbar = ttk.Frame(self)
        toolbar.pack(side=ttk.TOP, fill=ttk.X, padx=6, pady=(6, 2))
        ttk.Button(toolbar, text="📂 Load", bootstyle="secondary", command=self.load_file).pack(
            side=ttk.LEFT, padx=3
        )
        ttk.Button(
            toolbar, text="📥 Import", bootstyle="secondary", command=self.import_analysis
        ).pack(side=ttk.LEFT, padx=3)
        ttk.Button(
            toolbar, text="💾 Export", bootstyle="secondary", command=self.export_results
        ).pack(side=ttk.LEFT, padx=3)
        self.btn_legend = ttk.Button(
            toolbar, text="Legend ON", bootstyle="secondary", command=self.toggle_legend
        )
        self.btn_legend.pack(side=ttk.RIGHT, padx=3)
        ttk.Button(
            toolbar, text="Clear all", bootstyle="danger-outline", command=self.clear_all
        ).pack(side=ttk.RIGHT, padx=3)

        # --- Toolbar fila 1b: acciones sobre experimentos ---
        toolbar_b = ttk.Frame(self)
        toolbar_b.pack(side=ttk.TOP, fill=ttk.X, padx=6, pady=(0, 2))
        ttk.Button(
            toolbar_b, text="🗑 Remove exp", bootstyle="danger", command=self.remove_selected
        ).pack(side=ttk.LEFT, padx=3)
        ttk.Button(
            toolbar_b, text="👁 Show/Hide", bootstyle="info", command=self.toggle_visibility
        ).pack(side=ttk.LEFT, padx=3)

        # Qué ejes se dibujan. Cada gráfico mide siempre lo mismo (ver PLOT_IN_PER_WEIGHT),
        # así que esto no cambia el tamaño sino cuánto scroll hay que recorrer: una sola
        # gráfica queda casi a la vista, "All (6)" son ~2340 px de figura.
        ttk.Label(toolbar_b, text="View:").pack(side=ttk.LEFT, padx=(12, 4))
        self.view_var = ttk.StringVar(value=PLOT_VIEW_DEFAULT)
        ttk.Combobox(
            toolbar_b,
            textvariable=self.view_var,
            values=PLOT_VIEW_NAMES,
            state="readonly",
            width=14,
        ).pack(side=ttk.LEFT)
        self.view_var.trace_add("write", lambda *_a: self._redraw())

        # Submuestreo (global, manual): conserva 1 de cada N muestras reales de todas
        # las corridas cargadas; Export escribe lo que se ve. N = 1 restaura (los datos
        # completos siguen en memoria). Ver docs/pcr_analisis.md §9.
        ttk.Label(toolbar_b, text="Downsample N:").pack(side=ttk.LEFT, padx=(12, 4))
        self.ds_var = ttk.StringVar(value="1")
        ds_entry = ttk.Entry(toolbar_b, textvariable=self.ds_var, width=5)
        ds_entry.pack(side=ttk.LEFT)
        ds_entry.bind("<Return>", lambda _e: self._apply_downsample())
        ttk.Button(
            toolbar_b, text="↻ Apply", bootstyle="secondary-outline", command=self._apply_downsample
        ).pack(side=ttk.LEFT, padx=(4, 0))

        # --- Toolbar fila 2: dt global + vista (ventana de muestras, secundario) ---
        toolbar2 = ttk.Frame(self)
        toolbar2.pack(side=ttk.TOP, fill=ttk.X, padx=6, pady=(0, 6))
        # Solo rige a los experimentos sin tiempo real (CSV anteriores a la columna
        # t_s); los nuevos traen su propio eje y lo ignoran.
        ttk.Label(toolbar2, text="Legacy dt (s):").pack(side=ttk.LEFT, padx=(0, 4))
        self.dt_var = ttk.StringVar(value=f"{PCR_LEGACY_DT_S:.9g}")
        dt_entry = ttk.Entry(toolbar2, textvariable=self.dt_var, width=8)
        dt_entry.pack(side=ttk.LEFT)
        dt_entry.bind("<Return>", lambda _e: self._redraw())
        ttk.Button(
            toolbar2, text="↻ Apply dt", bootstyle="secondary-outline", command=self._redraw
        ).pack(side=ttk.LEFT, padx=(4, 0))

        # Ventana de muestras (global, solo vista): recorta el eje X del gráfico de
        # temperatura al rango [start–end] por índice de muestra. En blanco = rango
        # completo. Los datos y los segmentos no se descartan, solo se recorta la vista.
        ttk.Separator(toolbar2, orient=ttk.VERTICAL).pack(side=ttk.LEFT, fill=ttk.Y, padx=8)
        ttk.Label(toolbar2, text="Show samples:").pack(side=ttk.LEFT, padx=(0, 4))
        self.win_start_var = ttk.StringVar(value="")
        win_a = ttk.Entry(toolbar2, textvariable=self.win_start_var, width=7)
        win_a.pack(side=ttk.LEFT)
        ttk.Label(toolbar2, text="–").pack(side=ttk.LEFT, padx=2)
        self.win_end_var = ttk.StringVar(value="")
        win_b = ttk.Entry(toolbar2, textvariable=self.win_end_var, width=7)
        win_b.pack(side=ttk.LEFT)
        win_a.bind("<Return>", lambda _e: self._apply_window())
        win_b.bind("<Return>", lambda _e: self._apply_window())
        ttk.Button(
            toolbar2, text="⤢ Full", bootstyle="secondary-outline", command=self._clear_window
        ).pack(side=ttk.LEFT, padx=(4, 0))

        # Overlay del canal secundario (global, solo vista): una sola bandera para
        # todos los experimentos. Los datos se conservan y se siguen exportando
        # (columna `temp2` de `samples`); esto solo decide si se dibuja.
        self.show_secondary = ttk.BooleanVar(value=True)
        ttk.Checkbutton(
            toolbar2,
            text="Show secondary",
            variable=self.show_secondary,
            command=self._redraw,
            style="Custom.TCheckbutton",
        ).pack(side=ttk.LEFT, padx=(10, 0))

        # Lectura por hover (tiempo / temperatura del eje de temperatura).
        self.lbl_cross = ttk.Label(toolbar2, text="", anchor="e")
        self.lbl_cross.pack(side=ttk.RIGHT, padx=6)

        # --- Toolbar fila 3: edición de segmentos ---
        toolbar3 = ttk.Frame(self)
        toolbar3.pack(side=ttk.TOP, fill=ttk.X, padx=6, pady=(0, 6))
        self.btn_add = ttk.Button(
            toolbar3,
            text="➕ Add segment",
            bootstyle="secondary-outline",
            command=self._toggle_add_mode,
        )
        self.btn_add.pack(side=ttk.LEFT, padx=3)
        ttk.Button(
            toolbar3, text="➖ Remove segment", bootstyle="warning-outline", command=self.remove_segment
        ).pack(side=ttk.LEFT, padx=3)
        ttk.Button(
            toolbar3, text="🧹 Clear segments", bootstyle="warning-outline", command=self.clear_segments
        ).pack(side=ttk.LEFT, padx=3)

        # Barra de navegación de matplotlib (zoom/pan/home/save). Vive FUERA del
        # área con scroll: la figura mide ~2340 px y, colgada bajo el canvas,
        # obligaba a recorrer los 6 ejes para alcanzar el zoom y volver a subir.
        # Aquí queda siempre a la vista, pegada al eje de temperatura (el primero),
        # y sirve a cualquier eje —el zoom actúa sobre aquel donde se arrastra—.
        #
        # Tiene fila PROPIA. Se probó compartirla con los botones de segmento para
        # ganar ~45 px de área visible, pero en la Raspberry las fuentes son más
        # anchas: los botones empujan al toolbar (que se empaqueta último) fuera del
        # borde y se pierde el zoom, que es justo lo que hace falta para picar
        # segmentos con precisión. Con la figura de tamaño fijo esos 45 px ya no
        # compran nada —cada gráfico supera igual el alto del viewport y se hace
        # scroll—, así que la fila propia sale gratis.
        #
        # El contenedor es persistente: _reset_plot_canvas destruye el toolbar en
        # cada redibujo y lo recrea dentro.
        self._mpl_toolbar_host = ttk.Frame(self)
        self._mpl_toolbar_host.pack(side=ttk.TOP, fill=ttk.X, padx=6, pady=(0, 4))

        # Status bar (fijo abajo, fuera del scroll)
        self.lbl_status = ttk.Label(self, text="Ready.", anchor="w")
        self.lbl_status.pack(side=ttk.BOTTOM, fill=ttk.X, padx=6, pady=(0, 4))

        # --- Área scrollable (lista + figura + tabla), igual que las otras pestañas ---
        # El scroll es lo que permite que la figura sea MÁS ALTA que la ventana: sin él
        # los ejes se escalan al hueco disponible y en 800×480 un gráfico cae a ~103 px
        # (y los seis a ~26 px). Con scroll cada gráfico conserva su tamaño y el
        # selector "View" decide cuánto hay que recorrer.
        _wrap = ttk.Frame(self)
        _wrap.pack(fill=ttk.BOTH, expand=True, padx=6, pady=(0, 4))
        _vsb_main = ttk.Scrollbar(_wrap, orient="vertical")
        _vsb_main.pack(side=ttk.RIGHT, fill=ttk.Y)
        self._main_sc = ttk.Canvas(_wrap, bd=0, highlightthickness=0, yscrollcommand=_vsb_main.set)
        self._main_sc.pack(side=ttk.LEFT, fill=ttk.BOTH, expand=True, padx=(5, 20))
        _vsb_main.configure(command=self._main_sc.yview)
        inner = ttk.Frame(self._main_sc)
        _win_id = self._main_sc.create_window((0, 0), window=inner, anchor="nw")

        def _update_sr(_event=None):
            self._main_sc.configure(scrollregion=self._main_sc.bbox("all"))

        def _sync_width(event):
            self._main_sc.itemconfig(_win_id, width=event.width)

        inner.bind("<Configure>", _update_sr)
        self._main_sc.bind("<Configure>", _sync_width)

        def _on_wheel(event):
            self._main_sc.yview_scroll(int(-1 * (event.delta / 120)), "units")

        self._main_sc.bind("<MouseWheel>", _on_wheel)
        inner.bind("<MouseWheel>", _on_wheel)

        # --- Split lista | figura ---
        # fill=X (no BOTH/expand): el alto lo pide la figura, y ese exceso sobre la
        # ventana es justamente lo que el scroll recorre.
        main = ttk.PanedWindow(inner, orient=ttk.HORIZONTAL)
        main.pack(fill=ttk.X, padx=0, pady=(0, 6))

        # El ancho pedido por este panel se lo quita al de la figura, y el
        # PanedWindow reparte lo que hay: en 800 px de pantalla, cada píxel de
        # columna aquí es un píxel menos de gráfica. De ahí las columnas angostas
        # y el título corto (el texto del LabelFrame también empuja el ancho
        # mínimo). El nombre completo se lee ensanchando la columna o el panel.
        left = ttk.LabelFrame(main, text="Experiments")
        main.add(left, weight=1)
        self.tree_curves = ttk.Treeview(
            left, columns=("info",), show="tree headings", selectmode="extended"
        )
        self.tree_curves.heading("#0", text="Experiment", anchor="w")
        self.tree_curves.heading("info", text="State", anchor="w")
        self.tree_curves.column("#0", width=150, minwidth=80, anchor="w")
        self.tree_curves.column("info", width=70, minwidth=50, anchor="w")
        vsb_c = ttk.Scrollbar(left, orient="vertical", command=self.tree_curves.yview)
        self.tree_curves.configure(yscrollcommand=vsb_c.set)
        self.tree_curves.pack(side=ttk.LEFT, fill=ttk.BOTH, expand=True, padx=4, pady=4)
        vsb_c.pack(side=ttk.LEFT, fill=ttk.Y)
        self.tree_curves.bind("<Double-1>", self._begin_rename)

        right = ttk.Frame(main)
        main.add(right, weight=4)
        right.bind("<MouseWheel>", _on_wheel)
        plt.style.use("seaborn-v0_8-darkgrid")
        self._plot_host = right
        self._create_plot_canvas()

        # --- Tabla de resultados (un segmento por fila + agregados por experimento) ---
        # Va DENTRO del área con scroll, debajo de la figura: no compite por el alto con
        # la gráfica, se llega a ella bajando.
        bottom = ttk.LabelFrame(inner, text="Rate segments (visible only)")
        bottom.pack(fill=ttk.BOTH, pady=(0, 6))
        cols_r = ("type", "dtemp", "dtime", "rate")
        self.tree_res = ttk.Treeview(bottom, columns=cols_r, show="tree headings", height=12)
        self.tree_res.heading("#0", text="Experiment / Segment", anchor="w")
        self.tree_res.column("#0", width=300, anchor="w")
        heads = {"type": "Type", "dtemp": "ΔT (°C)", "dtime": "Δt (s)", "rate": "Rate (°C/s)"}
        widths = {"type": 90, "dtemp": 110, "dtime": 110, "rate": 150}
        for c in cols_r:
            self.tree_res.heading(c, text=heads[c], anchor="w")
            self.tree_res.column(c, width=widths[c], anchor="w")
        vsb_r = ttk.Scrollbar(bottom, orient="vertical", command=self.tree_res.yview)
        self.tree_res.configure(yscrollcommand=vsb_r.set)
        vsb_r.pack(side=ttk.RIGHT, fill=ttk.Y)
        self.tree_res.pack(fill=ttk.BOTH, expand=True)
        self.tree_res.bind("<Double-1>", self._begin_rename)

    # --------------------------------------------------- Canvas (recreable)
    # Título / etiquetas por eje, indexados por la misma clave que PLOT_VIEWS.
    AX_SPECS = {
        "temp": ("Temperature (°C) — click-pick two points to add a segment", "Time (s)", "°C"),
        "photo": ("Photodetector (Δ V) vs cycle", "Cycle", "Δ V"),
        "ext_heat": (
            "Extracted heating slices (T vs time from A)",
            "Time from start of segment (s)",
            "°C",
        ),
        "ext_cool": (
            "Extracted cooling slices (T vs time from A)",
            "Time from start of segment (s)",
            "°C",
        ),
        "heat": ("Heating rate (°C/s)", "Experiment", "°C/s"),
        "cool": ("Cooling rate (°C/s)", "Experiment", "°C/s"),
    }

    def _current_view(self):
        """Claves de los ejes que pide la vista actual (cae al default si es inválida)."""
        return PLOT_VIEWS.get(self.view_var.get(), PLOT_VIEWS[PLOT_VIEW_DEFAULT])

    def _create_plot_canvas(self):
        # Alto proporcional a los ejes de la vista, de modo que cada gráfico mida lo
        # mismo esté solo o acompañado; la vista decide cuánto scroll hace falta, no el
        # tamaño. El ancho es solo el pedido inicial —Tk estira el canvas al ancho del
        # panel y matplotlib reescala—, pero fija la posición inicial del sash, así que
        # dejarlo holgado le gana ancho a la lista de experimentos.
        keys = self._current_view()
        weights = [PLOT_ROW_WEIGHT[k] for k in keys]
        self.fig = Figure(
            figsize=(PLOT_FIG_W_IN, PLOT_IN_PER_WEIGHT * sum(weights)),
            dpi=100,
            layout="constrained",
        )
        gs = self.fig.add_gridspec(len(keys), 1, height_ratios=weights)
        # Todos arrancan en None: los ejes fuera de la vista no existen y el resto del
        # código los saltea (`_axis_visible`) en vez de dibujar sobre un eje fantasma.
        self.ax_temp = self.ax_photo = self.ax_ext_heat = None
        self.ax_ext_cool = self.ax_heat = self.ax_cool = None
        for row, key in enumerate(keys):
            ax = self.fig.add_subplot(gs[row])
            title, xlabel, ylabel = self.AX_SPECS[key]
            ax.set_title(title)
            ax.set_xlabel(xlabel)
            ax.set_ylabel(ylabel)
            ax.grid(True)
            setattr(self, f"ax_{key}", ax)
        self.canvas = FigureCanvasTkAgg(self.fig, self._plot_host)
        tkw = self.canvas.get_tk_widget()
        # Al abrir la ventana Tk manda un <Configure> transitorio de 1 px de alto (584×1,
        # antes de que el PanedWindow dentro del área con scroll propague el alto pedido);
        # matplotlib reescala la figura a eso y constrained_layout avisa "axes sizes
        # collapsed to zero". Se ignora: el siguiente <Configure> trae el tamaño real.
        # Reemplaza el bind de matplotlib (`<Configure>` → resize) con el mismo handler.
        tkw.bind(
            "<Configure>",
            lambda e: self.canvas.resize(e) if e.width > 1 and e.height > 1 else None,
        )
        tkw.pack(fill=ttk.BOTH, expand=True)
        # El toolbar cuelga del contenedor fijo, no del área con scroll.
        self.toolbar_mpl = NavigationToolbar2Tk(
            self.canvas, self._mpl_toolbar_host, pack_toolbar=False
        )
        self.toolbar_mpl.pack(fill=ttk.X)
        self.canvas.mpl_connect("motion_notify_event", self._on_hover)
        # Re-arma la captura de clics si "Add segment" seguía activo (el canvas se
        # recrea en cada redibujo, invalidando el cid anterior).
        if self._add_mode:
            self._pick_cid = self.canvas.mpl_connect("button_press_event", self._on_add_click)

    def _reset_plot_canvas(self):
        self._pick_cid = None
        try:
            self.toolbar_mpl.destroy()
        except Exception:
            pass
        try:
            self.canvas.get_tk_widget().destroy()
        except Exception:
            pass
        self._create_plot_canvas()

    # ------------------------------------------------------ Siembra / estado
    def _seed_from_pcr(self, pcr):
        """Siembra la corrida PCR en memoria como un experimento (decisión Q3)."""
        try:
            temps = list(getattr(pcr, "data_temperature", []) or [])
            temps2 = list(getattr(pcr, "data_temperature_secondary", []) or [])
            photo = list(getattr(pcr, "data_photodetector", []) or [])
            # Eje temporal real de la corrida en vivo. Se recorta a la longitud de la
            # curva: la ventana puede abrirse justo entre dos append.
            times = list(getattr(pcr, "data_time", []) or [])[: len(temps)]
        except Exception:
            return
        if not temps and not photo:
            return
        base = getattr(pcr, "active_project_name", None) or "last_run"
        name = self._unique_name(f"{base} (live)")
        exp = PcrExperiment(
            name=name, temps=temps, photo=photo, temps_secondary=temps2, times=times
        )
        exp.downsample(self._ds_n)
        self.experiments.append(exp)

    def _default_dt(self):
        # dt por defecto para experimentos SIN tiempo real: la cadencia nominal del
        # firmware, no `pidControllerRPM.ts_pcr`. Ese ts es el periodo del lazo PI y
        # nunca fue la cadencia de muestreo — sembrar el eje con él dejaba las tasas
        # °C/s ~20% bajas. Ver docs/pcr_eje_tiempo.md.
        return PCR_LEGACY_DT_S

    def _dt(self):
        try:
            v = float(self.dt_var.get())
            return v if v > 0 else PCR_LEGACY_DT_S
        except (ValueError, TypeError):
            return PCR_LEGACY_DT_S

    def _window(self):
        """Ventana de muestras global (solo vista) → (lo, hi) números de muestra
        ORIGINALES inclusivos, o (None, None) para rango completo: a cualquier factor de
        submuestreo muestra el mismo tramo de la corrida. En blanco = completo; se
        recorta a la última muestra entre experimentos visibles; entradas inválidas o
        lo>=hi → completo (no se descartan datos, solo se recorta la vista)."""

        def _parse(var):
            s = var.get().strip()
            if s == "":
                return None
            try:
                return int(float(s))
            except (ValueError, TypeError):
                return None

        start = _parse(self.win_start_var)
        end = _parse(self.win_end_var)
        if start is None and end is None:
            return (None, None)
        last = max(
            (e.last_sample() for e in self.experiments if e.visible and e.temps.size),
            default=-1,
        )
        if last < 0:
            return (None, None)
        lo = 0 if start is None else max(0, start)
        hi = last if end is None else min(last, end)
        if lo >= hi:
            return (None, None)
        return (lo, hi)

    def _apply_downsample(self):
        """Aplica el factor N del campo a TODAS las corridas cargadas (submuestreo,
        docs/pcr_analisis.md §9). Es la única vía por la que cambia `_ds_n`: un N
        inválido deja todo como estaba y lo dice en el status."""
        raw = self.ds_var.get().strip()
        try:
            v = float(raw)
            n = int(v) if v.is_integer() else 0
        except (ValueError, TypeError, OverflowError):
            n = 0
        if n < 1:
            self.ds_var.set(str(self._ds_n))
            self._set_status(f"Downsample N must be a whole number ≥ 1 (got '{raw}').")
            return
        largest = max((e.source_size for e in self.experiments), default=0)
        if n > 1 and largest and n >= largest:
            self.ds_var.set(str(self._ds_n))
            self._set_status(
                f"N={n} would keep only the first and last sample "
                f"(largest run has {largest} samples)."
            )
            return
        self.ds_var.set(str(n))
        self._ds_n = n
        # El punto A pendiente puede caer en una muestra que se descarta.
        self._pending_ia = None
        self._pending_exp = None
        for exp in self.experiments:
            exp.downsample(n)
        self._refresh_tree()
        self._redraw()
        runs = [e for e in self.experiments if e.source_size]
        if not runs:
            self._set_status(
                "Full resolution." if n == 1
                else f"Downsample N={n} set: runs loaded or imported next inherit it."
            )
            return
        before = sum(e.source_size for e in runs)
        after = sum(e.temps.size for e in runs)
        if n == 1:
            self._set_status(f"Full resolution: {after} samples in {len(runs)} run(s).")
        else:
            self._set_status(
                f"Downsampled ×{n}: {before} → {after} samples in {len(runs)} run(s)."
            )

    def _apply_window(self):
        self._redraw()
        lo, hi = self._window()
        if lo is None:
            self._set_status("Showing full sample range.")
        else:
            self._set_status(f"Showing samples {lo}–{hi} on the temperature plot.")

    def _clear_window(self):
        self.win_start_var.set("")
        self.win_end_var.set("")
        self._apply_window()

    def _unique_name(self, name):
        existing = {e.name for e in self.experiments}
        if name not in existing:
            return name
        i = 1
        while f"{name}_{i}" in existing:
            i += 1
        return f"{name}_{i}"

    def _refresh_tree(self):
        self.tree_curves.delete(*self.tree_curves.get_children())
        self._tree_ref = {}
        for exp in self.experiments:
            mark = "👁" if exp.visible else "🚫"
            ds = f" ×{exp.ds_factor}" if exp.ds_factor > 1 else ""
            info = f"{exp.temps.size}t{ds} · {exp.photo.size}c {mark}"
            iid = self.tree_curves.insert("", ttk.END, text=exp.name, values=(info,))
            self._tree_ref[iid] = ("exp", exp)

    def _set_status(self, msg):
        self.lbl_status.configure(text=msg)

    # ----------------------------------------------------- Dibujo + tabla
    def _redraw(self):
        """Recrea el canvas y redibuja los ejes de la vista + la tabla de segmentos.

        La tabla se llena SIEMPRE (`_draw_rates_and_table`), esté o no visible el eje
        de tasas: los números no dependen de qué se esté graficando."""
        self._reset_plot_canvas()
        dt = self._dt()
        self._temp_lines = {}

        # --- Temperatura + segmentos ---
        any_t = False
        for exp in self.experiments if self.ax_temp is not None else ():
            if not exp.visible or exp.temps.size == 0:
                continue
            xs = exp.xs(dt)
            (line,) = self.ax_temp.plot(xs, exp.temps, linewidth=1.0, label=exp.name)
            self._temp_lines[id(exp)] = line
            any_t = True
            # Overlay del secundario (solo lectura): tenue, mismo color que su
            # experimento, SIN leyenda (no duplica entradas). No participa del
            # picado ni de las tasas — es un cross-check visual del par. El
            # checkbox solo lo esconde: los datos siguen en el experimento.
            if self.show_secondary.get() and exp.temps_secondary.size:
                xs2 = exp.xs(dt, exp.temps_secondary.size)
                self.ax_temp.plot(
                    xs2, exp.temps_secondary,
                    color=line.get_color(), linewidth=0.8, alpha=0.4,
                )
            for seg in exp.segments:
                m = exp.seg_metrics(seg, dt)
                if m is None:
                    continue
                t_a, t_b, T_a, T_b, _dT, _dts, rate = m
                col = "tab:red" if rate >= 0 else "tab:blue"
                self.ax_temp.plot([t_a, t_b], [T_a, T_b], color=col, linewidth=2.2, alpha=0.9, zorder=5)
                self.ax_temp.scatter([t_a, t_b], [T_a, T_b], color=col, s=28, zorder=6)
        # Marcador del punto A pendiente (primer clic a la espera del segundo).
        pend_pos = (
            self._pending_exp.pos(self._pending_ia)
            if self._pending_exp is not None and self._pending_ia is not None
            else None
        )
        if (
            self.ax_temp is not None
            and self._pending_exp is not None
            and self._pending_exp.visible
            and pend_pos is not None
        ):
            xa = float(self._pending_exp.xs(dt)[pend_pos])
            ya = float(self._pending_exp.temps[pend_pos])
            self.ax_temp.scatter([xa], [ya], marker="x", color="black", s=90, zorder=7)
        if any_t:
            leg = self.ax_temp.legend(loc="best", fontsize=7, ncol=2)
            if leg is not None:
                leg.set_visible(self._legend_visible)

        # Ventana de muestras (solo vista): recorta el eje X y reajusta Y a la banda
        # visible. Las líneas de temperatura y TODOS los segmentos ya se dibujaron
        # arriba en coordenadas absolutas; matplotlib los recorta a la caja del eje,
        # así que un segmento fuera de la ventana queda cortado (no se descarta, la
        # tabla y las tasas lo conservan). La ventana es necesaria para seleccionar
        # segmentos sobre una región ampliada.
        lo, hi = self._window()
        if any_t and self.ax_temp is not None and lo is not None and hi is not None:
            ymins, ymaxs = [], []
            xlos, xhis = [], []
            for exp in self.experiments:
                if not exp.visible or exp.temps.size == 0:
                    continue
                # lo/hi son números de muestra originales → posiciones en la curva
                # mostrada (con submuestreo no coinciden).
                pa, pb = exp.span(lo, hi)
                sl = exp.temps[pa:pb]
                if sl.size:
                    ymins.append(float(sl.min()))
                    ymaxs.append(float(sl.max()))
                    # La ventana se expresa en MUESTRAS pero el eje va en segundos, y
                    # cada experimento tiene su propia base de tiempo: el rango visible
                    # es la unión de los tramos [lo, hi] de cada curva.
                    xe = exp.xs(dt)
                    xlos.append(float(xe[pa]))
                    xhis.append(float(xe[pb - 1]))
            if xlos and max(xhis) > min(xlos):
                self.ax_temp.set_xlim(min(xlos), max(xhis))
            if ymins:
                ymin, ymax = min(ymins), max(ymaxs)
                pad = (ymax - ymin) * 0.05 or 0.5
                self.ax_temp.set_ylim(ymin - pad, ymax + pad)

        # --- Fotodetector (delta por ciclo) ---
        any_p = False
        for exp in self.experiments if self.ax_photo is not None else ():
            if not exp.visible or exp.photo.size == 0:
                continue
            xs = np.arange(1, exp.photo.size + 1)
            self.ax_photo.plot(xs, exp.photo, marker="o", markersize=3, linewidth=1.0, label=exp.name)
            any_p = True
        if any_p:
            leg = self.ax_photo.legend(loc="best", fontsize=7, ncol=2)
            if leg is not None:
                leg.set_visible(self._legend_visible)

        # --- Slices extraídos (real, tiempo re-zeroado a A) ---
        self._draw_extracted(dt)

        # --- Tasas + tabla (la tabla se llena aunque los ejes no estén en la vista) ---
        self._draw_rates_and_table(dt)
        self.canvas.draw_idle()

    def _draw_extracted(self, dt):
        """Dibuja el corte real de temperatura de cada segmento (temps[lo:hi+1]) con el
        tiempo re-zeroado al punto A, separando calentamiento y enfriamiento en dos ejes.
        Color por índice de segmento (ciclado); leyenda 'exp/segK/rate' (decisión Q5).

        No hace nada si la vista actual no incluye ninguno de los dos ejes."""
        if self.ax_ext_heat is None and self.ax_ext_cool is None:
            return
        gi = 0  # índice global de segmento → color
        any_h = any_c = False
        for exp in self.experiments:
            if not exp.visible or exp.temps.size == 0:
                continue
            for k, seg in enumerate(exp.segments, start=1):
                m = exp.seg_metrics(seg, dt)
                if m is None:
                    continue
                rate = m[6]
                # seg_metrics ya validó que ambos extremos están en la curva mostrada.
                pa, pb = exp.pos(seg.ia), exp.pos(seg.ib)
                if pa is None or pb is None:
                    continue
                lo, hi = (pa, pb) if pa <= pb else (pb, pa)
                ys = exp.temps[lo : hi + 1]
                xe = exp.xs(dt)
                xs = xe[lo : hi + 1] - xe[lo]
                color = f"C{gi % 10}"
                gi += 1
                label = f"{exp.name}/seg{k} {rate:.3g}"
                if rate >= 0:
                    if self.ax_ext_heat is not None:
                        self.ax_ext_heat.plot(xs, ys, color=color, linewidth=1.4, label=label)
                        any_h = True
                else:
                    if self.ax_ext_cool is not None:
                        self.ax_ext_cool.plot(xs, ys, color=color, linewidth=1.4, label=label)
                        any_c = True
        if any_h and self.ax_ext_heat is not None:
            leg = self.ax_ext_heat.legend(loc="best", fontsize=7, ncol=2)
            if leg is not None:
                leg.set_visible(self._legend_visible)
        if any_c and self.ax_ext_cool is not None:
            leg = self.ax_ext_cool.legend(loc="best", fontsize=7, ncol=2)
            if leg is not None:
                leg.set_visible(self._legend_visible)

    def _draw_rates_and_table(self, dt):
        self.tree_res.delete(*self.tree_res.get_children())
        self._res_ref = {}
        heat_sx, heat_sy, cool_sx, cool_sy = [], [], [], []
        heat_mx, heat_m, heat_s = [], [], []
        cool_mx, cool_m, cool_s = [], [], []
        xticks, xlabels = [], []

        exp_idx = 0
        for exp in self.experiments:
            if not exp.visible:
                continue
            exp_idx += 1
            xticks.append(exp_idx)
            xlabels.append(exp.name)
            heats, cools = [], []
            exp_iid = self.tree_res.insert(
                "", ttk.END, text=exp.name, values=("experiment", "", "", ""), open=True
            )
            self._res_ref[exp_iid] = ("exp", exp)
            for k, seg in enumerate(exp.segments, start=1):
                m = exp.seg_metrics(seg, dt)
                if m is None:
                    riid = self.tree_res.insert(
                        exp_iid, ttk.END, text=f"seg{k} [{seg.ia}→{seg.ib}]",
                        values=("invalid", "", "", ""),
                    )
                    self._res_ref[riid] = ("seg", exp, seg)
                    continue
                _t_a, _t_b, _T_a, _T_b, d_temp, d_time, rate = m
                if rate >= 0:
                    typ = "heating"
                    heats.append(rate)
                    heat_sx.append(exp_idx)
                    heat_sy.append(rate)
                else:
                    typ = "cooling"
                    cools.append(rate)
                    cool_sx.append(exp_idx)
                    cool_sy.append(rate)
                riid = self.tree_res.insert(
                    exp_iid, ttk.END, text=f"seg{k} [{seg.ia}→{seg.ib}]",
                    values=(typ, f"{d_temp:.3g}", f"{d_time:.3g}", f"{rate:.4g}"),
                )
                self._res_ref[riid] = ("seg", exp, seg)
            if heats:
                hm, hs = float(np.mean(heats)), float(np.std(heats))
                heat_mx.append(exp_idx)
                heat_m.append(hm)
                heat_s.append(hs)
                self.tree_res.insert(
                    exp_iid, ttk.END, text="⟨heating⟩",
                    values=("mean", "", "", f"{hm:.4g} ± {hs:.2g}"),
                )
            if cools:
                cm, cs = float(np.mean(cools)), float(np.std(cools))
                cool_mx.append(exp_idx)
                cool_m.append(cm)
                cool_s.append(cs)
                self.tree_res.insert(
                    exp_iid, ttk.END, text="⟨cooling⟩",
                    values=("mean", "", "", f"{cm:.4g} ± {cs:.2g}"),
                )

        # Scatter de cada segmento + media±std por experimento (decisión Q8). La tabla
        # de arriba ya quedó llena; esto es solo el dibujo, que se saltea si la vista
        # actual no trae los ejes de tasas.
        if self.ax_heat is not None:
            if heat_sx:
                self.ax_heat.scatter(
                    heat_sx, heat_sy, color="tab:red", alpha=0.45, s=30, label="segments"
                )
            if heat_mx:
                self.ax_heat.errorbar(
                    heat_mx, heat_m, yerr=heat_s, marker="o", linestyle="-",
                    color="tab:red", capsize=4, label="mean ± std",
                )
        if self.ax_cool is not None:
            if cool_sx:
                self.ax_cool.scatter(
                    cool_sx, cool_sy, color="tab:blue", alpha=0.45, s=30, label="segments"
                )
            if cool_mx:
                self.ax_cool.errorbar(
                    cool_mx, cool_m, yerr=cool_s, marker="o", linestyle="-",
                    color="tab:blue", capsize=4, label="mean ± std",
                )
        if xticks:
            for ax in (self.ax_heat, self.ax_cool):
                if ax is None:
                    continue
                ax.set_xticks(xticks)
                ax.set_xticklabels(xlabels, rotation=20, ha="right", fontsize=7)
        if (heat_sx or heat_mx) and self.ax_heat is not None:
            self.ax_heat.legend(fontsize=7)
        if (cool_sx or cool_mx) and self.ax_cool is not None:
            self.ax_cool.legend(fontsize=7)

    # ----------------------------------------------------- Picking segmentos
    def _toggle_add_mode(self):
        # Los segmentos se pican sobre la curva de temperatura: sin ese eje en la vista
        # el modo no tendría dónde recibir los clics. Se avisa en vez de activarlo y
        # dejar al usuario clickeando sin efecto.
        if not self._add_mode and self.ax_temp is None:
            self._set_status("Switch View to 'Temperature' (or 'All') to add segments.")
            return
        self._add_mode = not self._add_mode
        if self._add_mode:
            self._pending_ia = None
            self._pending_exp = None
            if self._pick_cid is None:
                self._pick_cid = self.canvas.mpl_connect("button_press_event", self._on_add_click)
            self.btn_add.configure(bootstyle="success")
            self._set_status(
                "Add-segment ON: select ONE experiment in the tree, then click two "
                "points on the temperature plot (toolbar pan/zoom must be off)."
            )
        else:
            if self._pick_cid is not None:
                try:
                    self.canvas.mpl_disconnect(self._pick_cid)
                except Exception:
                    pass
                self._pick_cid = None
            self._pending_ia = None
            self._pending_exp = None
            self.btn_add.configure(bootstyle="secondary-outline")
            self._set_status("Add-segment OFF.")
            self._redraw()

    def _pick_target_exp(self):
        """Experimento sobre el que picar: el único seleccionado en el árbol, o el
        único cargado si no hay selección. None si es ambiguo."""
        exps = [r[1] for r in self._selected_refs() if r[0] == "exp"]
        if len(exps) == 1:
            return exps[0]
        vis = [e for e in self.experiments if e.visible and e.temps.size]
        if len(vis) == 1:
            return vis[0]
        return None

    def _nearest_temp_index(self, exp, event):
        n = exp.temps.size
        if n == 0 or self.ax_temp is None:
            return None
        xs = exp.xs(self._dt(), n)
        idxs = np.arange(n)  # posiciones en la curva mostrada
        # Con ventana activa el picado se restringe a las muestras visibles para que
        # A/B caigan sobre lo que se ve en la región ampliada.
        lo, hi = self._window()
        if lo is not None and hi is not None:
            pa, pb = exp.span(lo, hi)
            if pa >= pb:
                return None
            idxs = idxs[pa:pb]
        try:
            pts = self.ax_temp.transData.transform(
                np.column_stack([xs[idxs], exp.temps[idxs]])
            )
        except Exception:
            return None
        d = np.hypot(pts[:, 0] - event.x, pts[:, 1] - event.y)
        # Se devuelve el número de muestra ORIGINAL (lo que guarda PcrSegment).
        return int(exp.idx[idxs[int(np.argmin(d))]])

    def _on_add_click(self, event):
        try:
            if getattr(self.toolbar_mpl, "mode", "") not in ("", None):
                return
        except Exception:
            pass
        if event.inaxes is not self.ax_temp or event.x is None:
            return
        exp = self._pick_target_exp()
        if exp is None:
            self._set_status("Select exactly one experiment in the tree first.")
            return
        idx = self._nearest_temp_index(exp, event)
        if idx is None:
            return
        if self._pending_ia is None or self._pending_exp is not exp:
            self._pending_ia = idx
            self._pending_exp = exp
            self._set_status(f"Point A at sample {idx} of '{exp.name}'. Click point B.")
            self._redraw()
            return
        ia = self._pending_ia
        self._pending_ia = None
        self._pending_exp = None
        if idx == ia:
            self._set_status("Point B equals A; segment discarded.")
            self._redraw()
            return
        exp.segments.append(PcrSegment(ia, idx))
        m = exp.seg_metrics(exp.segments[-1], self._dt())
        rate = m[6] if m else float("nan")
        typ = "heating" if rate >= 0 else "cooling"
        self._redraw()
        self._set_status(f"Added {typ} segment on '{exp.name}': {rate:.4g} °C/s.")

    def _on_hover(self, event):
        if event.inaxes is not self.ax_temp or event.xdata is None:
            self.lbl_cross.configure(text="")
            return
        self.lbl_cross.configure(text=f"t={event.xdata:.4g} s   T={event.ydata:.4g} °C")

    # -------------------------------------------------------- Renombrado
    def _begin_rename(self, event):
        """Editor in-place sobre la columna #0 (mismo patrón que las otras pestañas):
        solo renombra experimentos (las filas de segmento/agregado no)."""
        self._cancel_rename()
        tree = event.widget
        ref_map = self._tree_ref if tree is self.tree_curves else self._res_ref
        iid = tree.identify_row(event.y)
        if not iid or iid not in ref_map:
            return
        if tree.identify_column(event.x) != "#0":
            return
        ref = ref_map[iid]
        if ref[0] != "exp":
            return
        bbox = tree.bbox(iid, "#0")
        if not bbox:
            return
        x, y, w, h = bbox
        entry = ttk.Entry(tree)
        entry.insert(0, ref[1].name)
        entry.select_range(0, ttk.END)
        entry.place(x=x, y=y, width=w, height=h + 16)
        entry.focus_set()
        entry.bind("<Return>", lambda _e: self._commit_rename(tree, iid))
        entry.bind("<Escape>", lambda _e: self._cancel_rename())
        entry.bind("<FocusOut>", lambda _e: self._commit_rename(tree, iid))
        self._rename_entry = entry

    def _commit_rename(self, tree, iid):
        entry = self._rename_entry
        if entry is None:
            return
        new_name = entry.get().strip()
        self._cancel_rename()
        ref_map = self._tree_ref if tree is self.tree_curves else self._res_ref
        if not new_name or iid not in ref_map:
            return
        ref = ref_map[iid]
        if ref[0] != "exp" or ref[1].name == new_name:
            return
        ref[1].name = new_name
        self._refresh_tree()
        self._redraw()
        self._set_status(f"Renamed to '{new_name}'.")

    def _cancel_rename(self):
        entry = self._rename_entry
        self._rename_entry = None
        if entry is not None:
            try:
                entry.destroy()
            except Exception:
                pass

    # --------------------------------------------------------- Acciones
    def _selected_refs(self):
        return [self._tree_ref[i] for i in self.tree_curves.selection() if i in self._tree_ref]

    def remove_selected(self):
        exps = {id(r[1]) for r in self._selected_refs() if r[0] == "exp"}
        if not exps:
            self._set_status("Select experiment(s) to remove.")
            return
        self.experiments = [e for e in self.experiments if id(e) not in exps]
        if self._pending_exp is not None and id(self._pending_exp) in exps:
            self._pending_ia = None
            self._pending_exp = None
        self._refresh_tree()
        self._redraw()
        self._set_status(f"Removed {len(exps)} experiment(s).")

    def toggle_visibility(self):
        refs = self._selected_refs()
        if not refs:
            return
        for ref in refs:
            if ref[0] == "exp":
                ref[1].visible = not ref[1].visible
        self._refresh_tree()
        self._redraw()

    def remove_segment(self):
        to_drop = []
        for iid in self.tree_res.selection():
            ref = self._res_ref.get(iid)
            if ref and ref[0] == "seg":
                to_drop.append((ref[1], ref[2]))
        if not to_drop:
            self._set_status("Select segment row(s) in the results table to remove.")
            return
        for exp, seg in to_drop:
            if seg in exp.segments:
                exp.segments.remove(seg)
        self._redraw()
        self._set_status(f"Removed {len(to_drop)} segment(s).")

    def clear_segments(self):
        exps = [r[1] for r in self._selected_refs() if r[0] == "exp"]
        targets = exps if exps else self.experiments
        n = sum(len(e.segments) for e in targets)
        for e in targets:
            e.segments.clear()
        self._pending_ia = None
        self._pending_exp = None
        self._redraw()
        scope = f"{len(exps)} experiment(s)" if exps else "all experiments"
        self._set_status(f"Cleared {n} segment(s) from {scope}.")

    def toggle_legend(self):
        self._legend_visible = not self._legend_visible
        # Solo los ejes que la vista actual construyó (el resto es None).
        for ax in (self.ax_temp, self.ax_photo, self.ax_ext_heat, self.ax_ext_cool):
            if ax is None:
                continue
            leg = ax.get_legend()
            if leg is not None:
                leg.set_visible(self._legend_visible)
        self.btn_legend.configure(
            text="Legend ON" if self._legend_visible else "Legend OFF",
            bootstyle="secondary" if self._legend_visible else "secondary-outline",
        )
        self.canvas.draw_idle()

    def clear_all(self):
        self.experiments.clear()
        self._tree_ref.clear()
        self._res_ref.clear()
        self._pending_ia = None
        self._pending_exp = None
        self.tree_curves.delete(*self.tree_curves.get_children())
        self.tree_res.delete(*self.tree_res.get_children())
        self._reset_plot_canvas()
        self.canvas.draw_idle()
        self._set_status("Cleared.")

    # --------------------------------------------------------- Carga xlsx
    @staticmethod
    def _read_temp_rows(rows):
        """Serie(s) de temperatura de la hoja `temperature` (la fila de encabezado ya
        se saltó). Se lee por POSICIÓN: los nombres de col 0/1 dependen de la fuente
        de temperatura elegida en la corrida.

        Devuelve `(primario, secundario, tiempos)`: cols `[primario, secundario, t_s]`;
        las corridas viejas convertidas pueden traer dos o una sola, y lo ausente sale
        vacío. Las listas quedan alineadas por muestra (una fila con primario no
        parseable descarta también su secundario y su tiempo). Si ninguna muestra trajo
        secundario (todo NaN) se devuelve `[]` para no dibujar overlay; si ninguna trajo
        tiempo, `[]` deja que el eje se sintetice con el dt de la pestaña."""
        vals, vals2, vals3 = [], [], []
        for row in rows:
            if not row:
                continue
            try:
                vals.append(float(row[0]))
            except (ValueError, TypeError):
                continue
            # 2ª columna = secundario; ausente/vacía en las corridas viejas.
            if len(row) > 1 and row[1].strip() != "":
                try:
                    vals2.append(float(row[1]))
                except (ValueError, TypeError):
                    vals2.append(float("nan"))
            else:
                vals2.append(float("nan"))
            # 3ª columna = t_s, tiempo real de adquisición en segundos desde el
            # inicio de la corrida (ver docs/pcr_eje_tiempo.md).
            if len(row) > 2 and row[2].strip() != "":
                try:
                    vals3.append(float(row[2]))
                except (ValueError, TypeError):
                    vals3.append(float("nan"))
            else:
                vals3.append(float("nan"))
        if not any(v == v for v in vals3):  # todo NaN → corrida vieja, eje sintético
            vals3 = []
        else:
            # Un NaN suelto solo puede venir del desfase de a lo más una muestra que
            # cubre el zip_longest del writer: se recorta ahí y las tres series quedan
            # alineadas, que es lo que `xs()` asume.
            k = next((i for i, v in enumerate(vals3) if v != v), None)
            if k is not None:
                vals, vals2, vals3 = vals[:k], vals2[:k], vals3[:k]
        if not any(v == v for v in vals2):  # todo NaN → sin overlay
            vals2 = []
        return vals, vals2, vals3

    @staticmethod
    def _read_photo_rows(rows):
        """Columna `photodetector` (por nombre) de la hoja homónima, una fila por ciclo.

        Una fila con la celda vacía (lectura fallida: PcrFrame deja el delta en blanco)
        da NaN en su posición, para no recorrer los números de ciclo; las filas
        totalmente vacías se saltan."""
        header = [h.strip() for h in rows[0]] if rows else []
        col = header.index("photodetector") if "photodetector" in header else 0
        vals = []
        for row in rows[1:]:
            if not any(c.strip() for c in row):
                continue
            # read_sheets_text recorta las celdas vacías del final: IndexError = vacía.
            text = row[col].strip() if col < len(row) else ""
            if text == "":
                vals.append(float("nan"))
                continue
            try:
                vals.append(float(text))
            except (ValueError, TypeError):
                continue
        return vals

    def load_file(self):
        """Carga una corrida: el libro `<slug>_pcr_data_<ts>.xlsx` de PcrFrame, con las
        hojas `temperature` y `photodetector` (ya no hay hermanos que emparejar)."""
        path = askopenfilename(
            title="Select PCR run",
            initialdir=experiment_dir("pcr"),
            filetypes=XLSX_FILETYPES,
        )
        if not path:
            return
        try:
            sheets = read_sheets_text(path)
        except Exception as e:
            self._set_status(f"Error loading run: {e}")
            return
        if "temperature" not in sheets:
            self._set_status("Not a PCR run (missing 'temperature' sheet).")
            return
        temps, temps2, times = self._read_temp_rows(sheets["temperature"][1:])
        if not temps:
            self._set_status("No temperature data parsed from file.")
            return
        base = os.path.basename(path)
        photo = []
        if "photodetector" in sheets:
            photo = self._read_photo_rows(sheets["photodetector"])
            photo_note = f"; photo {len(photo)} cyc"
        else:
            photo_note = "; no photodetector sheet"
        name = self._unique_name(os.path.splitext(base)[0].replace("_pcr_data", ""))
        exp = PcrExperiment(
            name=name, temps=temps, photo=photo, temps_secondary=temps2, times=times
        )
        # Hereda el factor vigente de la pestaña (§9): todo lo que se ve está al mismo N.
        exp.downsample(self._ds_n)
        self.experiments.append(exp)
        self._refresh_tree()
        self._redraw()
        sec_note = f"; +secondary {len(temps2)}" if temps2 else ""
        if self._ds_n > 1:
            sec_note += f"; downsampled ×{self._ds_n} → {exp.temps.size}"
        # Se avisa cuál de los dos ejes se está usando: en un CSV viejo las tasas
        # dependen del campo "Legacy dt" y eso tiene que ser visible, no implícito.
        t_note = (
            f"; real time axis ({times[-1] - times[0]:.1f} s)"
            if times
            else "; no t_s column — synthetic axis from Legacy dt"
        )
        self._set_status(
            f"Loaded '{name}' ({len(temps)} temp samples{sec_note}{t_note}{photo_note})."
        )

    # --------------------------------------------------------- Export / Import
    def export_results(self):
        """Exporta UN libro re-importable con **lo que se ve** (al factor de submuestreo
        vigente, §9), en columnas:

        - `samples`: una fila por muestra de temperatura — número de muestra ORIGINAL
          (`i`), primario, secundario y tiempo real (vacíos si la corrida no los trae).
        - `photo`: Δ del fotodetector por ciclo (nunca se submuestrea).
        - `segments`: extremos A/B en números de muestra originales.
        - `meta`: `dt` legado, ventana de muestras y factor acumulado por corrida (su
          orden es el de los experimentos).
        - `rates`: resumen legible de tasas (no se reimporta).

        Reemplaza a la hoja `bundle` de formato largo (3 filas por muestra), que pesaba
        ~3× más; Import sigue leyéndola. Ver docs/pcr_analisis.md §7 y §9."""
        if not self.experiments:
            self._set_status("Nothing to export.")
            return
        factor_max = max(e.ds_factor for e in self.experiments)
        suffix = f"_ds{factor_max}" if factor_max > 1 else ""
        path = asksaveasfilename(
            title="Export PCR analysis",
            defaultextension=".xlsx",
            initialfile=f"pcr_analysis_{time.strftime('%Y%m%d_%H%M')}{suffix}.xlsx",
            filetypes=XLSX_FILETYPES,
        )
        if not path:
            return
        path = xlsx_path(path)
        dt = self._dt()
        meta: list[list] = [["key", "experiment", "value"], ["dt", None, dt]]
        lo, hi = self._window()
        if lo is not None and hi is not None:
            meta.append(["window_lo", None, lo])
            meta.append(["window_hi", None, hi])
        samples: list[list] = [["experiment", "i", "temp", "temp2", "time"]]
        photo: list[list] = [["experiment", "i", "value"]]
        segments: list[list] = [["experiment", "ia", "ib"]]
        n_samples = 0
        for exp in self.experiments:
            meta.append(["factor", exp.name, exp.ds_factor])
            # Secundario y tiempo pueden faltar (corrida de 1 canal / CSV viejo) o ser
            # más cortos: la celda queda vacía y el import corta la serie ahí.
            t2 = exp.temps_secondary.tolist()
            tm = exp.times.tolist()
            n2, nt = len(t2), len(tm)
            for k, (i, v) in enumerate(zip(exp.idx.tolist(), exp.temps.tolist())):
                samples.append(
                    [exp.name, i, v, t2[k] if k < n2 else None, tm[k] if k < nt else None]
                )
            n_samples += exp.temps.size
            # NaN = lectura fallida del ciclo: celda vacía (no el texto "nan"); el import
            # la devuelve como NaN en la misma posición.
            photo.extend(
                [exp.name, i, None if v != v else v] for i, v in enumerate(exp.photo.tolist())
            )
            segments.extend([exp.name, seg.ia, seg.ib] for seg in exp.segments)

        rates: list[list] = [
            [
                "experiment", "segment", "type", "t_a_s", "t_b_s",
                "T_a_C", "T_b_C", "dT_C", "dt_s", "rate_C_per_s",
            ]
        ]
        blank = [None] * 6
        for exp in self.experiments:
            heats, cools = [], []
            for k, seg in enumerate(exp.segments, start=1):
                m = exp.seg_metrics(seg, dt)
                if m is None:
                    continue
                t_a, t_b, T_a, T_b, d_temp, d_time, rate = m
                typ = "heating" if rate >= 0 else "cooling"
                (heats if rate >= 0 else cools).append(rate)
                rates.append([exp.name, f"seg{k}", typ, t_a, t_b, T_a, T_b, d_temp, d_time, rate])
            if heats:
                rates.append([exp.name, "mean_heating", "heating", *blank, float(np.mean(heats))])
                rates.append([exp.name, "std_heating", "heating", *blank, float(np.std(heats))])
            if cools:
                rates.append([exp.name, "mean_cooling", "cooling", *blank, float(np.mean(cools))])
                rates.append([exp.name, "std_cooling", "cooling", *blank, float(np.std(cools))])
        try:
            write_workbook(
                path,
                {"samples": samples, "photo": photo, "segments": segments, "meta": meta, "rates": rates},
            )
        except Exception as e:
            self._set_status(f"Export error: {e}")
            return
        ds_note = f", downsampled up to ×{factor_max}" if factor_max > 1 else ""
        self._set_status(
            f"Exported {len(self.experiments)} experiment(s) ({n_samples} samples{ds_note})"
            f" → {os.path.basename(path)}."
        )

    def import_analysis(self):
        """Importa un export_results y reconstruye sus experimentos con segmentos, dt y
        ventana. Acepta el formato en columnas (hoja `samples`, §9) y el `bundle` de
        formato largo de los exports anteriores (y de tools/csv_to_xlsx.py). Lo
        importado hereda el factor de submuestreo vigente de la pestaña."""
        path = askopenfilename(
            title="Select PCR analysis export",
            filetypes=XLSX_FILETYPES,
        )
        if not path:
            return
        try:
            sheets = read_sheets_text(path)
        except Exception as e:
            self._set_status(f"Import error: {e}")
            return
        if "samples" in sheets:
            parsed = self._parse_columnar(sheets)
        elif sheets.get("bundle"):
            parsed = self._parse_bundle(sheets["bundle"])
        else:
            self._set_status("Not a PCR analysis export (missing 'samples' or 'bundle' sheet).")
            return
        if parsed is None:
            return
        data, order, dt_val, win_lo, win_hi = parsed
        if not order:
            self._set_status("No experiments parsed from file.")
            return
        added = 0
        for name in order:
            d = data[name]
            exp = PcrExperiment(
                name=self._unique_name(name),
                temps=d["temps"],
                photo=d["photo"],
                temps_secondary=d["temps2"],
                times=d["times"],
                idx=d["idx"],
                ds_source=d["factor"],
            )
            for ia, ib in d["segs"]:
                exp.segments.append(PcrSegment(ia, ib))
            exp.downsample(self._ds_n)
            self.experiments.append(exp)
            added += 1
        if dt_val and dt_val > 0:
            self.dt_var.set(f"{dt_val:.9g}")
        if win_lo is not None and win_hi is not None and 0 <= win_lo < win_hi:
            self.win_start_var.set(str(win_lo))
            self.win_end_var.set(str(win_hi))
        self._refresh_tree()
        self._redraw()
        file_factor = max(data[n]["factor"] for n in order)
        note = f" (downsampled ×{file_factor})" if file_factor > 1 else ""
        if self._ds_n > 1:
            note += f"; tab N={self._ds_n} applied on top"
        self._set_status(
            f"Imported {added} experiment(s) from {os.path.basename(path)}{note}."
        )

    @staticmethod
    def _new_entry():
        return {
            "idx": [], "temps": [], "temps2": [], "times": [],
            "photo": [], "segs": [], "factor": 1,
        }

    @staticmethod
    def _prefix(values):
        """Serie hasta el primer hueco (None): secundario/tiempo ausentes o más cortos
        que la curva quedan como la serie corta que `PcrExperiment` ya tolera."""
        out = []
        for v in values:
            if v is None:
                break
            out.append(v)
        return out

    def _parse_columnar(self, sheets):
        """Export en columnas (§9) → (data, order, dt, win_lo, win_hi). Columnas por
        NOMBRE de encabezado; `i` es el número de muestra original."""

        def table(name):
            rows = sheets.get(name) or []
            if not rows:
                return {}, []
            return {h.strip(): k for k, h in enumerate(rows[0])}, rows[1:]

        def cell(row, col, key):
            k = col.get(key)
            return row[k].strip() if k is not None and k < len(row) else ""

        def num(text):
            if text == "":
                return None
            try:
                return float(text)
            except (ValueError, TypeError):
                return None

        data, order = {}, []

        def entry(name):
            if name not in data:
                data[name] = self._new_entry()
                order.append(name)
            return data[name]

        dt_val = win_lo = win_hi = None
        col, rows = table("meta")
        for row in rows:
            key = cell(row, col, "key")
            v = num(cell(row, col, "value"))
            if key == "dt":
                dt_val = v
            elif key == "window_lo" and v is not None:
                win_lo = int(v)
            elif key == "window_hi" and v is not None:
                win_hi = int(v)
            elif key == "factor":
                name = cell(row, col, "experiment")
                if name:
                    entry(name)["factor"] = max(1, int(v)) if v is not None and v >= 1 else 1

        col, rows = table("samples")
        per_exp = {}
        for row in rows:
            name = cell(row, col, "experiment")
            i, t = num(cell(row, col, "i")), num(cell(row, col, "temp"))
            if not name or i is None or t is None:
                continue
            entry(name)
            per_exp.setdefault(name, []).append(
                (int(i), t, num(cell(row, col, "temp2")), num(cell(row, col, "time")))
            )
        for name, recs in per_exp.items():
            recs.sort(key=lambda r: r[0])
            d = data[name]
            d["idx"] = [r[0] for r in recs]
            d["temps"] = [r[1] for r in recs]
            d["temps2"] = self._prefix(r[2] for r in recs)
            d["times"] = self._prefix(r[3] for r in recs)

        col, rows = table("photo")
        photos = {}
        for row in rows:
            name = cell(row, col, "experiment")
            i, v = num(cell(row, col, "i")), num(cell(row, col, "value"))
            if name and i is not None:
                entry(name)
                # Valor vacío = ciclo sin dato: NaN en su posición (no se salta, o los
                # ciclos siguientes se recorrerían un lugar).
                photos.setdefault(name, []).append((int(i), float("nan") if v is None else v))
        for name, recs in photos.items():
            data[name]["photo"] = [v for _i, v in sorted(recs)]

        col, rows = table("segments")
        for row in rows:
            name = cell(row, col, "experiment")
            ia, ib = num(cell(row, col, "ia")), num(cell(row, col, "ib"))
            if name and ia is not None and ib is not None:
                entry(name)["segs"].append((int(ia), int(ib)))
        return data, order, dt_val, win_lo, win_hi

    def _parse_bundle(self, rows):
        """`bundle` de formato largo (exports anteriores a §9) → mismo resultado que
        `_parse_columnar`. Su `i` era la posición en la curva completa, que coincide
        con el número de muestra original."""
        dt_val = None
        win_lo = win_hi = None
        temps, temps2, photos, segs, order = {}, {}, {}, {}, []
        times = {}
        header = [h.strip() for h in rows[0]]
        if "record" not in header:
            self._set_status("Not a PCR analysis export (missing 'record' column).")
            return None
        col = {n: i for i, n in enumerate(header)}

        def cell(row, key):
            i = col.get(key)
            return row[i] if i is not None and i < len(row) else ""

        for row in rows[1:]:
            if not row:
                continue
            rec = cell(row, "record").strip()
            if rec == "dt":
                try:
                    dt_val = float(cell(row, "value"))
                except (ValueError, TypeError):
                    pass
                continue
            if rec == "window":
                try:
                    win_lo = int(float(cell(row, "a")))
                    win_hi = int(float(cell(row, "b")))
                except (ValueError, TypeError):
                    pass
                continue
            name = cell(row, "experiment").strip()
            if not name:
                continue
            if name not in temps:
                temps[name] = {}
                temps2[name] = {}
                times[name] = {}
                photos[name] = {}
                segs[name] = []
                order.append(name)
            if rec == "temp":
                try:
                    temps[name][int(float(cell(row, "i")))] = float(cell(row, "value"))
                except (ValueError, TypeError):
                    pass
            elif rec == "temp2":
                try:
                    temps2[name][int(float(cell(row, "i")))] = float(cell(row, "value"))
                except (ValueError, TypeError):
                    pass
            elif rec == "time":
                try:
                    times[name][int(float(cell(row, "i")))] = float(cell(row, "value"))
                except (ValueError, TypeError):
                    pass
            elif rec == "photo":
                try:
                    k = int(float(cell(row, "i")))
                except (ValueError, TypeError):
                    continue
                try:
                    photos[name][k] = float(cell(row, "value"))
                except (ValueError, TypeError):
                    # Valor vacío = ciclo sin dato: NaN en su posición, no se salta.
                    if cell(row, "value").strip() == "":
                        photos[name][k] = float("nan")
            elif rec == "segment":
                try:
                    segs[name].append((int(float(cell(row, "a"))), int(float(cell(row, "b")))))
                except (ValueError, TypeError):
                    pass
        data = {}
        for name in order:
            tmap, pmap, t2map = temps[name], photos[name], temps2[name]
            xmap = times.get(name, {})
            keys = sorted(tmap)
            d = self._new_entry()
            d["idx"] = keys
            d["temps"] = [tmap[k] for k in keys]
            # Alineados por número de muestra con la curva; un hueco corta la serie.
            d["temps2"] = self._prefix(t2map.get(k) for k in keys)
            d["times"] = self._prefix(xmap.get(k) for k in keys)
            d["photo"] = [pmap[k] for k in sorted(pmap)]
            d["segs"] = segs[name]
            data[name] = d
        return data, order, dt_val, win_lo, win_hi


__author__ = "Edisson A. Naula"
__date__ = "2026-07-03"
