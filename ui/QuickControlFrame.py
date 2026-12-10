# -*- coding: utf-8 -*-
"""Tab 'Quick Control': vista unificada del control manual.

Reúne en una sola página lo esencial de las demás tabs del Manual Control:
- Motor del disco: giro continuo a n RPM u oscilador de ángulo (continuo hasta
  Stop). Reusa el singleton global de ui.DiscFrame (drv/thread_motor/thread_lock)
  para que nunca haya dos instancias abriendo /dev/ttyAMA0.
- LEDs de calentamiento (GPIO 25) y fluorescencia (GPIO 24) con toggles
  round-toggle. La línea GPIO se mantiene abierta mientras el toggle está ON
  (el bloqueo de tabs evita el 'line busy' con las tabs viejas).
- Lecturas de temperatura (UDP 5005, filtro de 4 muestras por canal — IR
  ambiente, IR objeto o termocupla, o las 3 a la vez con "All (3 temps)") o
  fluorescencia (par del fotodetector en el ADS1115) — una señal a la vez por
  ahora — con plot, retención de corridas (Keep data) y guardado a .xlsx en
  files/QUICK: hoja `data` (formato largo con columna "channel"), `settings` (foto
  de la configuración al Start de cada corrida) y `events` (eventos de actuador
  durante la lectura); metadata de actuadores también en el nombre. Los lee la
  pestaña "Quick Control" de la ventana de análisis (docs/quick_analisis.md).

Mientras haya CUALQUIER actuador o lectura activa se bloquean las demás tabs
(ambos notebooks) vía lock_tabs_callback; se desbloquean solas al quedar todo
apagado/detenido. Ver docs/quick_control.md.
"""

import os
import threading
import time
from tkinter import filedialog
from typing import Any, Optional

import matplotlib.pyplot as plt
import ttkbootstrap as ttk
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
from ttkbootstrap.scrolled import ScrolledFrame

from Drivers.ClientUDP import UdpClient
from templates.constants import (
    chip_rasp,
    font_entry,
    led_fluorescence_pin,
    led_heatin_pin,
    secrets,
    serial_port_encoder,
)
from templates.utils import (
    experiment_dir,
    photoreceptor_channels,
    photoreceptor_rf_ohm,
    read_settings_from_file,
    read_temp_source,
    temp_source_index,
    temp_source_key,
    temp_source_label,
    temp_source_label_by_index,
    temp_source_labels,
    write_temp_source,
)

# TEMP: comparación old↔new, remover tras diagnóstico
from templates.utils import read_disc_protocol, read_disc_tc_filter
from templates.xlsx_io import XLSX_FILETYPES, write_workbook, xlsx_path
from ui.KeyboardFrame import NumericKeyboard

__author__ = "Edisson A. Naula"
__date__ = "$ 10/06/2026 at 10:00 a.m. $"

# Entrada sintética del combobox para graficar las 3 temperaturas a la vez. Vive
# solo en Quick Control (no en templates.utils.TEMP_SOURCES): no se persiste como
# el "temp_source" global (PcrFrame necesita una única fuente para el PID) ni
# aparece en TemperatureFrame. Ver docs/temp_source_selector.md.
ALL_TEMPS_LABEL = "All (3 temps)"

# Color fijo por canal: una corrida mantiene el mismo color de línea por canal
# aunque se apilen varias corridas (Keep data).
TEMP_CHANNEL_COLORS = {
    "IR Ambient": "tab:blue",
    "IR Object": "tab:orange",
    "Thermocouple": "tab:red",
}


class QuickControlFrame(ttk.Frame):
    """Frame unificado de control manual (motor + LEDs + lecturas)."""

    def __init__(self, parent, ads_reader=None, lock_tabs_callback=None):
        super().__init__(parent)
        self.parent = parent
        self.ads: Any = ads_reader
        self.lock_tabs_callback = lock_tabs_callback
        self.is_dev = secrets.get("environment", "") == "dev"

        # ---- Estado motor (el hardware vive en ui.DiscFrame: drv/thread_motor) ----
        self.motor_running = False
        self.motor_stopping = False
        self.motor_stop_event: Optional[threading.Event] = None
        # Texto del estado del motor en marcha para la hoja `events` ("700 CW",
        # "osc 30° 10%"); "off" detenido.
        self._motor_state = "off"

        # ---- Estado LEDs: línea abierta mientras el toggle está ON ----
        self.led_pins: dict[str, Any] = {"heat": None, "fluor": None}
        self.led_heat_var = ttk.BooleanVar(value=False)
        self.led_fluor_var = ttk.BooleanVar(value=False)

        # ---- Estado lecturas ----
        self.reading_running = False
        self.reading_signal: Optional[str] = None  # "temp" | "fluor" (corrida en curso)
        # [{"signal", "t", "v", "run", "meta", "cols", "settings", "events"}]
        # settings = [(key, value)] al Start; events = [(t_s, actuator, state)].
        self.runs: list[dict] = []
        self.run_index = 0
        self.start_time = 0.0
        self.udp_client: Optional[UdpClient] = None
        self.latest_temp = 20.0
        # Últimas tres temperaturas del disco (IR amb, IR obj, termocupla) + fuente
        # elegida. Cada canal tiene su propio promedio móvil de 4 muestras
        # (temp_filters[idx]) para que el modo "All" luzca igual que el modo de un
        # solo canal. temp_source_bad avisa cuando el/los sensor(es) elegidos vienen
        # ausentes (se sostiene el último valor). temp_all_mode es local a Quick
        # Control (no se persiste como el "temp_source" global — ver
        # docs/temp_source_selector.md).
        self.latest_temps = [20.0, 20.0, 20.0]
        self._field_ok = [True, True, True]
        self.temp_filters = [[20.0, 20.0, 20.0, 20.0] for _ in range(3)]
        self.temp_source = read_temp_source()
        self.temp_source_idx = temp_source_index(self.temp_source)
        self.temp_source_bad = False
        self.temp_all_mode = False
        self.sig_temp_var = ttk.BooleanVar(value=False)
        self.sig_fluor_var = ttk.BooleanVar(value=False)
        self.keep_data_var = ttk.BooleanVar(value=False)

        # ---------------- Layout ----------------
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)
        content = ScrolledFrame(self, autohide=True)
        content.grid(row=0, column=0, sticky="nsew")
        content.columnconfigure((0, 1), weight=1)

        # Aviso de bloqueo de tabs (vacío cuando no hay nada activo)
        self.lbl_lock = ttk.Label(content, text="", style="Custom.TLabel", anchor="w")
        self.lbl_lock.grid(row=0, column=0, columnspan=2, padx=10, pady=(6, 0), sticky="we")

        entry_widgets = []
        self._build_motor_section(content, entry_widgets)
        self._build_led_section(content)
        self._build_reading_section(content, entry_widgets)
        self._build_plot_section(content)

        self.lbl_status = ttk.Label(content, text="Ready.", style="Custom.TLabel", anchor="w")
        self.lbl_status.grid(row=4, column=0, columnspan=2, padx=10, pady=(0, 6), sticky="we")

        self.keyboard = NumericKeyboard(self, scroll_host=content)
        self.keyboard.attach(entry_widgets)

        if self.is_dev:
            self._apply_dev_mode()

        self.bind("<Destroy>", self._on_destroy)

    # ---------------- Construcción de secciones ----------------

    def _build_motor_section(self, parent, entry_widgets):
        frame = ttk.LabelFrame(parent, text="Disc motor")
        frame.grid(row=1, column=0, padx=10, pady=6, sticky="nswe")
        frame.configure(style="Custom.TLabelframe")
        frame.columnconfigure((0, 1, 2, 3), weight=1)

        ttk.Label(frame, text="Mode:", style="Custom.TLabel").grid(
            row=0, column=0, padx=5, pady=5, sticky="w"
        )
        self.motor_mode_var = ttk.StringVar(value="Continuous")
        self.cmb_motor_mode = ttk.Combobox(
            frame,
            textvariable=self.motor_mode_var,
            values=["Continuous", "Oscillator"],
            state="readonly",
            font=font_entry,
            width=12,
        )
        self.cmb_motor_mode.grid(row=0, column=1, padx=5, pady=5, sticky="w")
        self.cmb_motor_mode.bind("<<ComboboxSelected>>", lambda e: self._on_motor_mode_changed())

        # Continuo: dirección + RPM
        ttk.Label(frame, text="Direction:", style="Custom.TLabel").grid(
            row=1, column=0, padx=5, pady=5, sticky="w"
        )
        self.motor_dir_var = ttk.StringVar(value="CW")
        self.cmb_motor_dir = ttk.Combobox(
            frame,
            textvariable=self.motor_dir_var,
            values=["CW", "CCW"],
            state="readonly",
            font=font_entry,
            width=5,
        )
        self.cmb_motor_dir.grid(row=1, column=1, padx=5, pady=5, sticky="w")

        ttk.Label(frame, text="RPM:", style="Custom.TLabel").grid(
            row=1, column=2, padx=5, pady=5, sticky="w"
        )
        self.entry_rpm = ttk.Entry(frame, font=font_entry, width=6)
        self.entry_rpm.insert(0, "700")
        self.entry_rpm.grid(row=1, column=3, padx=5, pady=5, sticky="w")
        entry_widgets.append(self.entry_rpm)

        # Oscilador: ángulo + velocidad %
        ttk.Label(frame, text="Angle (°, max 45):", style="Custom.TLabel").grid(
            row=2, column=0, padx=5, pady=5, sticky="w"
        )
        self.entry_angle = ttk.Entry(frame, font=font_entry, width=6)
        self.entry_angle.insert(0, "30")
        self.entry_angle.grid(row=2, column=1, padx=5, pady=5, sticky="w")
        entry_widgets.append(self.entry_angle)

        ttk.Label(frame, text="Speed (%):", style="Custom.TLabel").grid(
            row=2, column=2, padx=5, pady=5, sticky="w"
        )
        self.entry_speed = ttk.Entry(frame, font=font_entry, width=6)
        self.entry_speed.insert(0, "10")
        self.entry_speed.grid(row=2, column=3, padx=5, pady=5, sticky="w")
        entry_widgets.append(self.entry_speed)

        self.btn_motor_start = ttk.Button(
            frame, text="▶ Start", style="info.TButton", command=self.callback_motor_start
        )
        self.btn_motor_start.grid(row=3, column=0, columnspan=2, padx=5, pady=5, sticky="we")
        self.btn_motor_stop = ttk.Button(
            frame,
            text="⏹ Stop",
            style="danger.TButton",
            command=self.callback_motor_stop,
            state=ttk.DISABLED,
        )
        self.btn_motor_stop.grid(row=3, column=2, columnspan=2, padx=5, pady=5, sticky="we")

        self._on_motor_mode_changed()

    def _build_led_section(self, parent):
        frame = ttk.LabelFrame(parent, text="LEDs")
        frame.grid(row=1, column=1, padx=(5, 20), pady=6, sticky="nswe")
        frame.configure(style="Custom.TLabelframe")
        frame.columnconfigure(0, weight=1)

        self.chk_led_heat = ttk.Checkbutton(
            frame,
            text="Heating LED",
            variable=self.led_heat_var,
            bootstyle="round-toggle",  # pyrefly: ignore
            command=lambda: self._toggle_led("heat"),
            style="Custom.TCheckbutton",
        )
        self.chk_led_heat.grid(row=0, column=0, padx=3, pady=10, sticky="w")

        self.chk_led_fluor = ttk.Checkbutton(
            frame,
            text="Fluorescence LED",
            variable=self.led_fluor_var,
            bootstyle="round-toggle",  # pyrefly: ignore
            command=lambda: self._toggle_led("fluor"),
            style="Custom.TCheckbutton",
        )
        self.chk_led_fluor.grid(row=1, column=0, padx=3, pady=10, sticky="w")

    def _build_reading_section(self, parent, entry_widgets):
        frame = ttk.LabelFrame(parent, text="Readings")
        frame.grid(row=2, column=0, columnspan=2, padx=(3, 20), pady=6, sticky="nswe")
        frame.configure(style="Custom.TLabelframe")
        frame.columnconfigure((0, 1, 2, 3, 4, 5), weight=1)

        # Señales mutuamente excluyentes (por ahora una a la vez; ver docs)
        self.chk_sig_temp = ttk.Checkbutton(
            frame,
            text="Temperature",
            variable=self.sig_temp_var,
            command=self._on_sig_temp,
            style="Custom.TCheckbutton",
        )
        self.chk_sig_temp.grid(row=0, column=0, padx=5, pady=5, sticky="w")
        self.chk_sig_fluor = ttk.Checkbutton(
            frame,
            text="Fluorescence",
            variable=self.sig_fluor_var,
            command=self._on_sig_fluor,
            style="Custom.TCheckbutton",
        )
        self.chk_sig_fluor.grid(row=0, column=1, padx=5, pady=5, sticky="w")

        ttk.Label(frame, text="Sample time (ms):", style="Custom.TLabel").grid(
            row=0, column=2, padx=5, pady=5, sticky="e"
        )
        self.interval_entry = ttk.Entry(frame, width=8, font=font_entry)
        self.interval_entry.insert(0, "500")
        self.interval_entry.grid(row=0, column=3, padx=5, pady=5, sticky="w")
        entry_widgets.append(self.interval_entry)

        # Fila 2: fuente de temperatura + retención de corridas.
        ttk.Label(frame, text="Temp source:", style="Custom.TLabel").grid(
            row=1, column=0, padx=5, pady=5, sticky="e"
        )
        self.cbo_temp_source = ttk.Combobox(
            frame,
            values=[*temp_source_labels(), ALL_TEMPS_LABEL],
            state="readonly",
            font=font_entry,
            width=14,
        )
        self.cbo_temp_source.set(temp_source_label(self.temp_source))
        self.cbo_temp_source.grid(row=1, column=1, padx=5, pady=5, sticky="w")
        self.cbo_temp_source.bind("<<ComboboxSelected>>", self._on_temp_source_changed)

        self.chk_keep = ttk.Checkbutton(
            frame, text="Keep data", style="Custom.TCheckbutton", variable=self.keep_data_var
        )
        self.chk_keep.grid(row=1, column=4, padx=5, pady=5, sticky="w")

        # Fila 3: botones de la lectura.
        self.btn_read_start = ttk.Button(
            frame, text="▶ Start", style="info.TButton", command=self.start_reading
        )
        self.btn_read_start.grid(row=2, column=0, padx=5, pady=5, sticky="we")
        self.btn_read_stop = ttk.Button(
            frame,
            text="⏹ Stop",
            style="danger.TButton",
            command=self.stop_reading,
            state=ttk.DISABLED,
        )
        self.btn_read_stop.grid(row=2, column=1, padx=5, pady=5, sticky="we")
        self.btn_read_clean = ttk.Button(
            frame, text="🗑 Clean", style="secondary.TButton", command=self.clean_data
        )
        self.btn_read_clean.grid(row=2, column=2, padx=5, pady=5, sticky="we")
        self.btn_read_save = ttk.Button(
            frame, text="💾 Save", style="success.TButton", command=self.save_data
        )
        self.btn_read_save.grid(row=2, column=3, padx=5, pady=5, sticky="we")

    def _build_plot_section(self, parent):
        graphic_frame = ttk.Frame(parent)
        graphic_frame.grid(row=3, column=0, columnspan=2, padx=10, pady=6, sticky="nsew")
        graphic_frame.columnconfigure(0, weight=1)
        graphic_frame.rowconfigure(0, weight=1)

        # Figura compacta para la pantalla del Pi (mismo criterio que EventPlotter)
        self.fig, self.ax = plt.subplots(figsize=(6.0, 2.6), dpi=100)
        self.ax.set_title("Quick readings")
        self.ax.set_xlabel("Time (s)")
        self.ax.set_ylabel("Value")
        self.ax.grid(True, alpha=0.25)
        self.canvas = FigureCanvasTkAgg(self.fig, master=graphic_frame)
        canvas_widget = self.canvas.get_tk_widget()
        canvas_widget.grid(row=0, column=0, padx=(2, 20), pady=5, sticky="nsew")

    def _apply_dev_mode(self):
        """En dev (Windows) no hay UART/GPIO/I2C: se deshabilita motor, LEDs y la
        señal de fluorescencia. La temperatura sí funciona (UDP es solo un socket)."""
        for w in (
            self.cmb_motor_mode,
            self.cmb_motor_dir,
            self.entry_rpm,
            self.entry_angle,
            self.entry_speed,
            self.btn_motor_start,
            self.btn_motor_stop,
            self.chk_led_heat,
            self.chk_led_fluor,
            self.chk_sig_fluor,
        ):
            w.configure(state=ttk.DISABLED)
        self._set_status("(dev) Hardware not available: motor, LEDs and fluorescence.")

    # ---------------- Motor ----------------

    def _on_motor_mode_changed(self):
        """Habilita los entries del modo elegido y deshabilita los del otro."""
        if self.is_dev:
            return
        continuous = self.motor_mode_var.get() == "Continuous"
        self.cmb_motor_dir.configure(state="readonly" if continuous else ttk.DISABLED)
        self.entry_rpm.configure(state=ttk.NORMAL if continuous else ttk.DISABLED)
        self.entry_angle.configure(state=ttk.DISABLED if continuous else ttk.NORMAL)
        self.entry_speed.configure(state=ttk.DISABLED if continuous else ttk.NORMAL)

    def callback_motor_start(self):
        import ui.DiscFrame as disc
        from Drivers.DriverStepperSys import DriverStepperSys, spinMotorRPM_ramped

        if self.motor_running or self.motor_stopping:
            self._set_status("Motor already running or stopping.")
            return
        mode = self.motor_mode_var.get()
        rpm = angle = speed_pct = 0.0
        try:
            if mode == "Continuous":
                rpm = float(self.entry_rpm.get())
            else:
                angle = float(self.entry_angle.get())
                speed_pct = float(self.entry_speed.get())
                if angle > 45 or angle <= 0:
                    self._set_status("Invalid angle (0-45°).")
                    return
        except ValueError:
            self._set_status("Invalid motor parameters.")
            return

        settings = read_settings_from_file()
        with disc.thread_lock:
            if disc.thread_motor and disc.thread_motor.is_alive():
                self._set_status("A motor thread is already running (another tab?).")
                return
            drv = disc.drv
            if drv is None:
                try:
                    drv = DriverStepperSys(
                        en_pin=12, enable_active_high=False, uart_port=serial_port_encoder
                    )
                except Exception as e:
                    # GPIO 12 / UART tomados por otro dueño (PCR o el oscilador de CV/SWV)
                    print(f"Motor not available: {e}")
                    self._set_status("Motor busy (PCR/Electrochemical running?).")
                    return
                drv.enable_driver(True)
                disc.drv = drv  # pyrefly: ignore  # singleton compartido con DiscFrame
            self.motor_stop_event = threading.Event()
            # run_and_release suelta el driver al terminar el hilo por cualquier
            # causa; sin eso, cerrar la app con el motor girando dejaba el proceso
            # colgado (hilo lector no-daemon del driver). Hilos NO daemon: al
            # cerrar la app, _on_destroy activa el stop y la salida espera a que
            # el hilo frene, vuelva a cero y cierre el driver (acotado); daemon
            # los mataba a mitad del close().
            if mode == "Continuous":
                direction = self.motor_dir_var.get()
                ts = settings.get("ts_spin", 0.1)
                acceleration = settings.get("acceleration_spin", 200.0)
                thread = threading.Thread(
                    target=disc.run_and_release,
                    args=(
                        spinMotorRPM_ramped,
                        direction,
                        rpm,
                        ts,
                        acceleration,
                        1000.0,
                        True,
                        drv,
                        None,
                        None,
                        self.motor_stop_event,
                    ),
                )
                self._set_status(f"Motor {direction} at {rpm:.0f} RPM.")
                motor_state = f"{rpm:.0f} {direction}"
            else:
                max_rpm = settings.get("max_rpm", 700)
                thread = threading.Thread(
                    target=disc.run_and_release,
                    args=(
                        disc.spinMotorAngle,
                        angle,
                        speed_pct * max_rpm / 100,
                        max_rpm,
                        None,
                        True,
                        self.motor_stop_event,
                        drv,
                    ),
                )
                self._set_status(f"Oscillator ±{angle:.0f}° at {speed_pct:.0f}%.")
                motor_state = f"osc {angle:.0f}° {speed_pct:.0f}%"
            disc.thread_motor = thread  # pyrefly: ignore  # singleton compartido
            thread.start()
        self.motor_running = True
        self._motor_state = motor_state
        self._log_event("motor", motor_state)
        self.btn_motor_start.configure(state=ttk.DISABLED)
        self.btn_motor_stop.configure(state=ttk.NORMAL)
        self.cmb_motor_mode.configure(state=ttk.DISABLED)
        self._update_lock()

    def callback_motor_stop(self):
        if not self.motor_running or self.motor_stop_event is None:
            return
        self.motor_stopping = True
        # El disco sigue girando durante la rampa de frenado + go_zero: "stopping"
        # hasta que _on_motor_stopped anota "off".
        self._log_event("motor", "stopping")
        self.btn_motor_stop.configure(state=ttk.DISABLED)
        self._set_status("Stopping motor (ramp + go zero)…")
        self.motor_stop_event.set()
        # join + liberación del driver en un hilo aparte para no congelar la UI
        # durante la desaceleración suave y el go_zero (varios segundos).
        threading.Thread(target=self._motor_stop_worker, daemon=True).start()

    def _motor_stop_worker(self):
        import ui.DiscFrame as disc

        th = disc.thread_motor
        if th is not None and th.is_alive():
            th.join()
        # El hilo ya liberó el driver al terminar (run_and_release); idempotente.
        disc.release_driver()
        self.after(0, self._on_motor_stopped)

    def _on_motor_stopped(self):
        self.motor_running = False
        self.motor_stopping = False
        self.motor_stop_event = None
        self._motor_state = "off"
        self._log_event("motor", "off")
        self.btn_motor_start.configure(state=ttk.NORMAL)
        self.cmb_motor_mode.configure(state="readonly")
        self._set_status("Motor stopped.")
        self._update_lock()

    # ---------------- LEDs ----------------

    def _toggle_led(self, which):
        """Enciende/apaga el LED del toggle. La línea gpiod se mantiene abierta
        mientras está ON (las tabs viejas quedan bloqueadas mientras tanto) y se
        libera al apagar."""
        var = self.led_heat_var if which == "heat" else self.led_fluor_var
        gpio = led_heatin_pin if which == "heat" else led_fluorescence_pin
        turn_on = var.get()
        try:
            if turn_on:
                if self.led_pins[which] is None:
                    from Drivers.DriverGPIO import GPIOPin

                    pin = GPIOPin(  # pyrefly: ignore
                        gpio,
                        chip=chip_rasp,
                        consumer="quick-control-ui",
                        active_low=False,
                    )
                    pin.set_output(initial_high=False)
                    self.led_pins[which] = pin
                self.led_pins[which].write(True)
                self._set_status(f"LED {which} ON (GPIO {gpio}).")
            else:
                self._release_led(which)
                self._set_status(f"LED {which} OFF.")
        except Exception as e:
            print(f"Error GPIO LED {which}: {e}")
            var.set(False)
            self._set_status(f"Error GPIO LED {which}: {e}")
        # Estado final (tras un posible error); _log_event descarta los no-cambios.
        self._log_event(f"{which}_led", "on" if var.get() else "off")
        self._update_lock()

    def _release_led(self, which):
        """Apaga y libera la línea del LED si estaba tomada."""
        pin = self.led_pins[which]
        if pin is None:
            return
        try:
            pin.write(False)
        except Exception:
            pass
        try:
            pin.close()
        except Exception as e:
            print(f"Error closing GPIO LED {which}: {e}")
        self.led_pins[which] = None

    # ---------------- Lecturas ----------------

    def _on_sig_temp(self):
        if self.sig_temp_var.get():
            self.sig_fluor_var.set(False)

    def _on_sig_fluor(self):
        if self.sig_fluor_var.get():
            self.sig_temp_var.set(False)

    def _ensure_ads(self) -> bool:
        """Mismo patrón que PhotoreceptorFrame: lazy-init del ADS1115, no-op en dev."""
        if self.ads is not None:
            return True
        if self.is_dev:
            return False
        try:
            settings = read_settings_from_file()
            ads_fsr = float(settings.get("ads_fsr", 1.024))
            from Drivers.ReaderADS import Ads1115Reader

            self.ads = Ads1115Reader(address=0x48, fsr=ads_fsr, sps=64, single_shot=False)
            return True
        except Exception as e:
            print(f"ADS init failed: {e}")
            return False

    def start_reading(self):
        if self.reading_running:
            self._set_status("Already reading.")
            return
        if self.sig_temp_var.get():
            signal = "temp"
        elif self.sig_fluor_var.get():
            signal = "fluor"
        else:
            self._set_status("Select a signal (Temperature or Fluorescence).")
            return
        try:
            interval = int(self.interval_entry.get())
        except ValueError:
            self.interval_entry.configure(background="salmon")
            self._set_status("Invalid interval.")
            return
        if interval < 100:
            interval = 100  # evita intervalos demasiado cortos
            self.interval_entry.delete(0, "end")
            self.interval_entry.insert(0, str(interval))

        if signal == "fluor":
            if not self._ensure_ads():
                self._set_status("ADS1115 not available.")
                return
        else:
            # TEMP: comparación old↔new — se lee una vez: fija el parser y el filtro de la TC
            disc_protocol = read_disc_protocol()
            self.udp_client = UdpClient(
                port=5005,
                buffer_size=512,
                allow_broadcast=True,
                local_ip="",
                recv_timeout_sec=0.1,
                on_message=lambda t, a, t_d: self._on_udp_message(t, a, t_d),
                parse_float=True,
                # TEMP: comparación old↔new — sin esto el disco viejo (float pelón) se descarta
                disc_protocol=disc_protocol,
                tc_filter=read_disc_tc_filter(disc_protocol),
            )
            self.udp_client.start()
            # Reinicia el promedio móvil de los 3 canales al último valor conocido
            # (evita un salto artificial hacia 20.0 al arrancar la lectura).
            for idx in range(3):
                self.temp_filters[idx] = [self.latest_temps[idx]] * 4

        # Retención: Keep data solo apila corridas de la MISMA señal; cambiar de
        # señal (o Keep apagado) limpia el plot y reinicia el índice de corrida.
        if not self.keep_data_var.get() or (self.runs and self.runs[-1]["signal"] != signal):
            self.runs.clear()
            self.run_index = 0
        self.run_index += 1
        meta = self._current_actuator_meta()
        if signal == "temp":
            if self.temp_all_mode:
                cols = [temp_source_label_by_index(i) for i in range(3)]
                meta["tsrc"] = "All"
            else:
                cols = [temp_source_label(self.temp_source)]
                meta["tsrc"] = temp_source_label(self.temp_source)
        else:
            cols = ["Voltage"]
        self.runs.append(
            {
                "signal": signal,
                "t": [],
                "v": [],  # filas [c0, c1, ...] alineadas con "cols"
                "run": self.run_index,
                "meta": meta,
                "cols": cols,
                "settings": self._run_settings(signal, interval, meta),
                # Estado inicial de los tres actuadores en t = 0: el análisis sombrea
                # bien aunque el LED ya estuviera encendido antes del Start.
                "events": [(0.0, a, s) for a, s in self._actuator_states().items()],
            }
        )
        self.reading_signal = signal
        self.reading_running = True
        self.start_time = time.time()

        self.btn_read_start.configure(state=ttk.DISABLED)
        self.btn_read_stop.configure(state=ttk.NORMAL)
        self.chk_sig_temp.configure(state=ttk.DISABLED)
        self.chk_sig_fluor.configure(state=ttk.DISABLED)
        self.chk_keep.configure(state=ttk.DISABLED)
        # Bloqueado mientras corre: cambiar de fuente/modo a mitad de corrida
        # produciría filas de distinto largo que "cols" (ver docs).
        self.cbo_temp_source.configure(state=ttk.DISABLED)
        name = "Temperature" if signal == "temp" else "Fluorescence"
        self._set_status(f"Reading {name} every {interval} ms (R{self.run_index}).")
        self._update_lock()
        self.after(interval, self._acquire)

    def stop_reading(self):
        if not self.reading_running:
            return
        self.reading_running = False
        if self.udp_client is not None:
            self.udp_client.stop()
            self.udp_client = None
        self.btn_read_start.configure(state=ttk.NORMAL)
        self.btn_read_stop.configure(state=ttk.DISABLED)
        self.chk_sig_temp.configure(state=ttk.NORMAL)
        self.chk_sig_fluor.configure(state=ttk.NORMAL if not self.is_dev else ttk.DISABLED)
        self.chk_keep.configure(state=ttk.NORMAL)
        self.cbo_temp_source.configure(state="readonly")
        self._set_status("Reading stopped.")
        self._update_lock()

    def _acquire(self):
        if not self.reading_running:
            return
        try:
            if self.reading_signal == "temp":
                row = self._read_all_temps() if self.temp_all_mode else [self._thermocouple_reader()]
            else:
                settings = read_settings_from_file()
                use_diff, ch_p, ch_n = photoreceptor_channels(settings)
                if use_diff:
                    v = self.ads.read_voltage_diff(ch_p, ch_n, averages=8)
                else:
                    v = self.ads.read_voltage(ch_p, averages=8)
                row = [v]
        except Exception as e:
            print(f"Error reading signal: {e}")
            row = None
        if row is not None:
            run = self.runs[-1]
            run["t"].append(time.time() - self.start_time)
            run["v"].append([float(x) for x in row])
            self._redraw()
        try:
            interval = max(int(self.interval_entry.get()), 100)
            self.after(interval, self._acquire)
        except ValueError:
            self.interval_entry.configure(background="salmon")
            self.stop_reading()

    def _on_temp_source_changed(self, event=None):
        label = self.cbo_temp_source.get()
        if label == ALL_TEMPS_LABEL:
            # Modo local a Quick Control: no toca temp_source/settings.json (la
            # fuente global que usa PcrFrame para el PID queda intacta).
            self.temp_all_mode = True
            self.temp_source_bad = False
            for idx in range(3):
                self.temp_filters[idx] = [self.latest_temps[idx]] * 4
            return
        self.temp_all_mode = False
        self.temp_source = temp_source_key(label)
        self.temp_source_idx = temp_source_index(self.temp_source)
        self.temp_source_bad = False
        self.temp_filters[self.temp_source_idx] = [self.latest_temps[self.temp_source_idx]] * 4
        write_temp_source(self.temp_source)

    def _on_udp_message(self, text, address, temps_list):
        """Callback del UdpClient (en su hilo) con el broadcast del Arduino.

        Guarda las tres temperaturas del disco (IR amb, IR obj, termocupla),
        conservando el último valor válido por campo y marcando los ausentes."""
        for i in range(3):
            v = temps_list[i] if i < len(temps_list) else None
            if v is not None:
                self.latest_temps[i] = float(v)
                self._field_ok[i] = True
            else:
                self._field_ok[i] = False
        self.latest_temp = self.latest_temps[2]  # compat

    def _thermocouple_reader(self) -> float:
        """Promedio móvil de 4 muestras de la fuente elegida (termocupla / IR
        objeto / IR ambiente). Si el sensor viene ausente, sostiene el último valor
        y lo avisa en el status."""
        idx = self.temp_source_idx
        if not self._field_ok[idx]:
            self.temp_source_bad = True
            self._set_status(f"⚠ {temp_source_label(self.temp_source)} unavailable — holding last value")
        else:
            self.temp_source_bad = False
        filt = self.temp_filters[idx]
        filt.pop(0)
        filt.append(self.latest_temps[idx])
        return sum(filt) / len(filt)

    def _read_all_temps(self) -> list:
        """Promedio móvil de 4 muestras por canal para los 3 a la vez (modo
        'All (3 temps)'). Cada canal sostiene su último valor si viene ausente;
        el status lista los canales caídos por nombre."""
        bad_labels = []
        values = []
        for idx in range(3):
            if not self._field_ok[idx]:
                bad_labels.append(temp_source_label_by_index(idx))
            filt = self.temp_filters[idx]
            filt.pop(0)
            filt.append(self.latest_temps[idx])
            values.append(sum(filt) / len(filt))
        self.temp_source_bad = bool(bad_labels)
        if bad_labels:
            self._set_status(f"⚠ {', '.join(bad_labels)} unavailable — holding last value")
        return values

    # ---------------- Plot ----------------

    def _redraw(self):
        self.ax.clear()
        multi_run = len(self.runs) > 1
        # Leyenda siempre visible en modo "All" (3 líneas necesitan distinguirse
        # incluso en una sola corrida); en modo single-source, solo si hay >1 corrida
        # apilada (comportamiento previo).
        show_legend = multi_run or any(len(run.get("cols") or []) > 1 for run in self.runs)
        for run in self.runs:
            cols = run.get("cols") or ["value"]
            for ci, col_name in enumerate(cols):
                ys = [row[ci] for row in run["v"]]
                label = f"R{run['run']} {col_name}" if multi_run else col_name
                self.ax.plot(
                    run["t"],
                    ys,
                    linewidth=1.5,
                    label=label,
                    color=TEMP_CHANNEL_COLORS.get(col_name),
                )
        signal = self.runs[-1]["signal"] if self.runs else None
        if signal == "temp":
            title, ylabel = "Temperature", "Temperature (°C)"
        elif signal == "fluor":
            title, ylabel = "Fluorescence", "Voltage (V)"
        else:
            title, ylabel = "Quick readings", "Value"
        self.ax.set_title(title)
        self.ax.set_xlabel("Time (s)")
        self.ax.set_ylabel(ylabel)
        self.ax.grid(True, alpha=0.25)
        if show_legend:
            self.ax.legend(loc="best", frameon=True)
        self.canvas.draw()

    def clean_data(self):
        if self.reading_running:
            self.stop_reading()
        self.runs.clear()
        self.run_index = 0
        self._redraw()
        self._set_status("Data cleared.")

    # ---------------- Eventos de actuador y settings por corrida ----------------

    def _actuator_states(self) -> dict:
        """Estado actual de cada actuador con los textos de la hoja `events`:
        LEDs "on"/"off"; motor "off", "stopping" o el modo en marcha."""
        if self.motor_stopping:
            motor = "stopping"
        elif self.motor_running:
            motor = self._motor_state
        else:
            motor = "off"
        return {
            "fluor_led": "on" if self.led_fluor_var.get() else "off",
            "heat_led": "on" if self.led_heat_var.get() else "off",
            "motor": motor,
        }

    def _log_event(self, actuator: str, state: str):
        """Anota un evento de actuador en la corrida en curso (solo mientras se lee).

        Mismo origen de tiempo que las muestras (time.time() - start_time). Un estado
        igual al último anotado no es un evento (p. ej. un toggle que falló y volvió a
        OFF): anotarlo marcaría como "mixed" una ventana que no cruzó ningún cambio.
        """
        if not self.reading_running or not self.runs:
            return
        events = self.runs[-1].setdefault("events", [])
        last = next((s for _t, a, s in reversed(events) if a == actuator), None)
        if last == state:
            return
        events.append((round(time.time() - self.start_time, 3), actuator, state))

    def _run_settings(self, signal: str, interval: int, meta: dict) -> list:
        """Foto de la configuración al Start de la corrida → hoja `settings`.

        Es por corrida y no por archivo: con Keep data se apilan corridas y entre una
        y otra se puede cambiar el par del ADS, el FSR o Rf (docs/tia_fotodiodo.md §8
        paso 3). `photoreceptor.rf_ohm` (0 = desconocido) es lo que deja al análisis
        pasar V → nA (docs/quick_analisis.md)."""
        pairs: list = [("signal", signal), ("interval_ms", interval)]
        if signal == "fluor":
            settings = read_settings_from_file()
            use_diff, ch_p, ch_n = photoreceptor_channels(settings)
            fsr = getattr(self.ads, "fsr", None)
            if fsr is None:
                fsr = settings.get("ads_fsr")
            pairs += [
                ("ads_fsr", fsr),
                ("photoreceptor.use_diff", int(use_diff)),
                ("photoreceptor.ch_p", ch_p),
                ("photoreceptor.ch_n", ch_n),
                ("photoreceptor.rf_ohm", photoreceptor_rf_ohm(settings)),
            ]
        pairs += [(f"meta.{k}", v) for k, v in meta.items()]
        return pairs

    # ---------------- Persistencia ----------------

    def _current_actuator_meta(self):
        """Contexto de actuadores al momento de iniciar la corrida; va al nombre
        del archivo para documentar las condiciones del experimento."""
        meta = {}
        if self.motor_running:
            if self.motor_mode_var.get() == "Continuous":
                meta["rpm"] = f"{self.entry_rpm.get()}{self.motor_dir_var.get()}"
            else:
                meta["osc"] = f"{self.entry_angle.get()}deg{self.entry_speed.get()}pct"
        if self.led_heat_var.get():
            meta["heat"] = "ON"
        if self.led_fluor_var.get():
            meta["fluorled"] = "ON"
        return meta

    def _build_filename_suffix(self, meta):
        """Sufijo '_k1v1_k2v2…' (mismo criterio que EventPlotter.filename_meta)."""
        if not meta:
            return ""
        parts = []
        for k, v in meta.items():
            sv = "".join(c if c.isalnum() or c in "-." else "_" for c in str(v))
            sk = "".join(c if c.isalnum() else "_" for c in str(k))
            parts.append(f"{sk}{sv}")
        return "_" + "_".join(parts)

    def save_data(self):
        if self.reading_running:
            self._set_status("Stop reading before saving.")
            return
        if not any(run["t"] for run in self.runs):
            self._set_status("No data to save.")
            return
        signal = self.runs[-1]["signal"]
        suffix = self._build_filename_suffix(self.runs[-1].get("meta", {}))
        initialfile = f"unified_{signal}_{time.strftime('%Y%m%d_%H%M%S')}{suffix}.xlsx"
        filename = filedialog.asksaveasfilename(
            parent=self,
            title="Save data",
            initialdir=experiment_dir("quick"),
            initialfile=initialfile,
            defaultextension=".xlsx",
            filetypes=XLSX_FILETYPES,
        )
        if not filename:
            self._set_status("Save cancelled.")
            return
        filename = xlsx_path(filename)
        # Formato largo (una fila por muestra y canal): soporta corridas heterogéneas
        # apiladas por Keep data (single-source vs. All (3 temps) vs. fluorescencia)
        # en una misma hoja sin celdas vacías.
        rows = [["t_s", "value", "channel", "signal", "run"]]
        for run in self.runs:
            cols = run.get("cols") or ["value"]
            for t, row in zip(run["t"], run["v"]):
                for ci, col_name in enumerate(cols):
                    rows.append([round(t, 3), row[ci], col_name, run["signal"], run["run"]])
        # Por corrida: configuración al Start y eventos de actuador (docs/quick_analisis.md).
        settings_rows: list[list] = [["run", "key", "value"]]
        events_rows: list[list] = [["run", "t_s", "actuator", "state"]]
        for run in self.runs:
            settings_rows.extend([run["run"], k, v] for k, v in run.get("settings", []))
            events_rows.extend([run["run"], t, a, s] for t, a, s in run.get("events", []))
        try:
            write_workbook(
                filename, {"data": rows, "settings": settings_rows, "events": events_rows}
            )
            self._set_status(f"Data saved: {os.path.basename(filename)}")
        except Exception as e:
            self._set_status(f"Error saving data: {e}")

    # ---------------- Bloqueo de tabs y estado ----------------

    def _update_lock(self):
        """Bloquea/desbloquea las demás tabs (ambos notebooks) según haya algo
        activo: motor, algún LED ON o lectura corriendo. Auto-unlock al quedar
        todo apagado."""
        active = []
        if self.motor_running or self.motor_stopping:
            active.append("motor")
        if self.led_heat_var.get():
            active.append("heating LED")
        if self.led_fluor_var.get():
            active.append("fluorescence LED")
        if self.reading_running:
            active.append("reading")
        locked = bool(active)
        if locked:
            self.lbl_lock.configure(text=f"🔒 Tabs locked while: {', '.join(active)}.")
        else:
            self.lbl_lock.configure(text="")
        if self.lock_tabs_callback is not None:
            try:
                self.lock_tabs_callback(locked)
            except Exception as e:
                print(f"Error in lock_tabs_callback: {e}")

    def _set_status(self, msg):
        # El label Tk siempre soporta Unicode (⚠, — de los avisos de sensor
        # caído); el print a consola no —en cp1252 puede lanzar
        # UnicodeEncodeError—, así que va después y no debe tumbar la
        # actualización del label si falla.
        self.lbl_status.configure(text=msg)
        try:
            print(f"[QuickControl] {msg}")
        except UnicodeEncodeError:
            print(f"[QuickControl] {msg}".encode("ascii", "replace").decode("ascii"))

    # ---------------- Limpieza ----------------

    def _on_destroy(self, event=None):
        """Apaga LEDs, detiene lectura y señala parada del motor al cerrar la app."""
        if event is not None and event.widget is not self:
            return
        try:
            self.reading_running = False
            if self.udp_client is not None:
                self.udp_client.stop()
                self.udp_client = None
        except Exception:
            pass
        self._release_led("heat")
        self._release_led("fluor")
        if self.motor_stop_event is not None:
            self.motor_stop_event.set()
