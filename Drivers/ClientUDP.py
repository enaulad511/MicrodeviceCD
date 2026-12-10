# -*- coding: utf-8 -*-
import datetime
import json
import math
import socket
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional

from templates.constants import secrets

# TC_FILTER_NEW_DEFAULTS / TC_FILTER_OLD_DEFAULTS (rango + salto de la termocupla de
# cada disco) viven en templates.utils, que es la fuente única (también alimenta
# DEFAULT_SETTINGS); el porqué de cada umbral está allí. El viejo es TEMP: comparación
# old↔new, remover tras diagnóstico.
from templates.utils import TC_FILTER_NEW_DEFAULTS, TC_FILTER_OLD_DEFAULTS, experiment_dir

__author__ = "Edisson Naula"
__date__ = "$ 08/12/2026 $"


@dataclass
class TempSample:
    value: float
    ts: float


def _parse_temp(raw) -> Optional[float]:
    """Convierte un campo del payload a float, o None si viene ausente.

    El disco emite ``t_amb:t_obj:t_tc``; cualquier campo puede llegar como el
    literal ``"None"`` / ``"NS"`` (sensor ausente o con error), así que la
    conversión tolera basura y devuelve None en lugar de reventar el parseo.
    ``float()`` sí parsea "nan" / "inf" / "-inf": no son una medición, así que
    también son None (sensor ausente).
    """
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


class UdpClient:
    """
    Simple UDP client to listen for Arduino messages (broadcast or unicast).
    - Binds to a port (default 5005).
    - Optionally binds to a specific local IP (e.g., interface wlan0).
    - Runs either in blocking mode (listen_forever) or background thread (start/stop).
    - Calls an optional callback with (text, addr) for each received message.
    """

    def __init__(
        self,
        port: int = 5005,
        buffer_size: int = 512,
        allow_broadcast: bool = True,
        local_ip: str = "",  # "" => all interfaces; or set to your wlan0 IP
        decode: str = "utf-8",
        recv_timeout_sec: Optional[float] = None,
        on_message: Callable[[str, tuple, list], None] | None = None,
        parse_float: bool = False,
        save_data=True,
        stop_event=None,
        debug=False,
        prefixCol="",
        auto_stop_after_sec: Optional[float] = None,
        on_timeout: Optional[Callable[[], None]] = None,
        # TEMP: comparación old↔new, remover tras diagnóstico
        disc_protocol: str = "new",
        tc_filter: "dict | None" = None,
    ):
        """
        :param port: UDP port to bind.
        :param buffer_size: Maximum packet size to read.
        :param allow_broadcast: Enables SO_BROADCAST to receive broadcast frames.
        :param local_ip: Local interface IP to bind. "" binds to all (0.0.0.0).
        :param decode: Text encoding for payloads.
        :param recv_timeout_sec: Optional socket timeout (seconds). None => blocking.
        :param on_message: Optional callback called for each message: (text, addr).
        :param parse_float: If True, tries to parse payload as float and prints it.
        :param disc_protocol: "new" (default) = payload "UDP:t_amb:t_obj:t_tc";
            "old" = float pelón con la termocupla del montaje viejo (TEMP).
        :param tc_filter: parámetros del filtro de la termocupla (ambos protocolos), que
            se mezclan sobre los defaults del protocolo: TC_FILTER_NEW_DEFAULTS para
            "new", TC_FILTER_OLD_DEFAULTS para "old" (cada disco tiene su propia
            configuración). Claves: min_c y max_c (rango plausible, °C), jump_c (salto
            máximo entre lecturas aceptadas consecutivas, °C por lectura; 0 = sin
            filtro de salto) y jump_accept_n (lecturas seguidas coherentes que re-anclan
            tras un salto; menor que 1 se toma como 1). Una lectura descartada llega
            como None (igual que "sensor ausente") y suma a tc_rejected_range /
            tc_rejected_jump. Solo se filtra la termocupla: los campos IR no.
        """
        self.port = port
        self.buffer_size = buffer_size
        self.allow_broadcast = allow_broadcast
        self.local_ip = local_ip
        self.decode = decode
        self.recv_timeout_sec = recv_timeout_sec
        self.on_message = on_message
        self.parse_float = parse_float
        self.save_data = save_data
        self.filename = "data_temps.csv"
        if save_data:
            timestamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            self.filename = f"data_temps-{timestamp}.csv"
            # self.initial_file(self.filename, prefixcolum=prefixCol)
        self._sock = None
        self._thread = None
        self._stop_evt = threading.Event() if stop_event is None else stop_event
        self._latest_text = None
        self._latest_float = 20.0
        self._latest_addr = None
        self.data_temps = [20.0, 20.0, 20.0]
        self.status_disc = False
        self.latest_temp: "TempSample | None" = None
        self.latest_lock = threading.Lock()
        self.count_timeout = 0

        self.auto_stop_after_sec = auto_stop_after_sec
        self.on_timeout = on_timeout
        self._msg_received = False

        self.debug = debug
        # TEMP: comparación old↔new, remover tras diagnóstico
        # Protocolo del disco: lo fija quien construye el cliente (este driver es
        # compartido y no lee settings).
        self.disc_protocol = disc_protocol
        # Filtro de rango + salto de la TC (_filter_tc), el mismo para los dos protocolos
        # pero con los defaults de cada disco (el viejo es TEMP: comparación old↔new). El
        # estado lo toca solo el hilo receptor; los contadores son públicos para quien
        # guarde la corrida (PcrFrame los vuelca a la metadata).
        defaults = TC_FILTER_OLD_DEFAULTS if disc_protocol == "old" else TC_FILTER_NEW_DEFAULTS
        cfg = {**defaults, **(tc_filter or {})}
        self._tc_min_c = float(cfg["min_c"])
        self._tc_max_c = float(cfg["max_c"])
        self._tc_jump_c = float(cfg["jump_c"])
        self._tc_accept_n = max(1, int(cfg["jump_accept_n"]))
        self._tc_last: "float | None" = None  # última TC aceptada
        self._tc_cand: "float | None" = None  # candidata de un posible salto
        self._tc_cand_n = 0  # lecturas seguidas coherentes con la candidata
        self._tc_rej_streak = 0  # rechazos consecutivos (los logs salen por flancos)
        self.tc_rejected_range = 0
        self.tc_rejected_jump = 0

    def _tc_log_reject(self, kind: str, v: float):
        """Log por flanco: solo el primer rechazo de una racha, no uno por lectura."""
        if self._tc_rej_streak == 0:
            last = f"{self._tc_last:.2f}" if self._tc_last is not None else "ninguna"
            print(f"[UdpClient] TC descartada ({kind}): {v:.2f} (última aceptada {last})")
        self._tc_rej_streak += 1

    def _tc_log_accept(self, v: float, last: "float | None", reanchor: bool):
        """Log por flanco al volver a aceptar tras >= 1 rechazo (o al re-anclar)."""
        n = self._tc_rej_streak
        self._tc_rej_streak = 0
        if reanchor:
            print(
                f"[UdpClient] TC re-anclada en {v:.2f} (última aceptada {last:.2f}): "
                f"{self._tc_accept_n} lecturas seguidas coherentes tras {n} descartadas"
            )
        elif n:
            print(f"[UdpClient] TC aceptada de nuevo: {v:.2f} tras {n} descartadas")

    def _filter_tc(self, v: float) -> "float | None":
        """Filtro de rango + salto de la termocupla (los dos protocolos de disco).

        Devuelve v si se acepta o None si se descarta (cuenta tc_rejected_range o
        tc_rejected_jump). Lo llama solo el hilo receptor, con la lectura ya parseada
        y finita (_parse_temp descarta NaN/inf).

        - Fuera de [min_c, max_c]: rechazo "rango"; no toca la última aceptada ni la
          racha de salto (una lectura fuera de rango nunca es candidata a re-anclar).
        - Con última aceptada y salto mayor que jump_c: posible salto; se acepta (y se
          re-ancla) solo si la misma lectura nueva persiste jump_accept_n veces
          seguidas (lecturas coherentes entre sí, a menos de jump_c de la candidata);
          si no, rechazo "salto".
        - Si no, se acepta. La primera lectura solo pasa por el rango.
        """
        last = self._tc_last
        if not (self._tc_min_c <= v <= self._tc_max_c):
            self.tc_rejected_range += 1
            self._tc_log_reject("rango", v)
            return None
        reanchor = False
        if last is not None and self._tc_jump_c > 0 and abs(v - last) > self._tc_jump_c:
            cand = self._tc_cand
            if cand is None or abs(v - cand) > self._tc_jump_c:
                self._tc_cand = v
                self._tc_cand_n = 1
            else:
                self._tc_cand_n += 1
            if self._tc_cand_n < self._tc_accept_n:
                self.tc_rejected_jump += 1
                self._tc_log_reject("salto", v)
                return None
            reanchor = True
        self._tc_log_accept(v, last, reanchor)
        self._tc_last = v
        self._tc_cand = None
        self._tc_cand_n = 0
        return v

    def _create_socket(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

        # Permite reutilizar la dirección
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)

        # Habilitar broadcast si es necesario
        if self.allow_broadcast:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)

        # ⚠️ IMPORTANTE: Reducir buffer interno del kernel
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 512)

        # ⚠️ IMPORTANTE: Modo no bloqueante para leer el paquete más reciente
        sock.setblocking(False)

        # Timeout opcional (afecta solo llamadas blocking, pero lo dejamos)
        if self.recv_timeout_sec is not None:
            sock.settimeout(self.recv_timeout_sec)
            print(f"[UdpClient] Socket timeout set to {self.recv_timeout_sec}s")

        # Bind
        bind_ip = self.local_ip if self.local_ip else ""
        sock.bind((bind_ip, self.port))

        return sock

    def start(self):
        """Start listening in a background thread."""
        if self._thread and self._thread.is_alive():
            return  # already running
        self._stop_evt.clear()
        self._sock = self._create_socket()  # pyrefly: ignore

        self._thread = threading.Thread(target=self._run_loop, daemon=True)  # pyrefly: ignore
        self._thread.start()  # pyrefly: ignore
        print(f"[UdpClient] Listening on {self.local_ip or '0.0.0.0'}:{self.port} (threaded)")

    def stop(self):
        """Stop the background thread and wait for it to close its socket.

        El socket lo cierra el PROPIO hilo receptor al salir (_run_loop/finally).
        Antes se cerraba aquí, desde el hilo de la UI, mientras el receptor estaba
        bloqueado dentro de recvfrom (hasta recv_timeout_sec): al volver, el
        descriptor ya no existía y cada Stop imprimía "[Errno 9] Bad file
        descriptor". Ahora: señalar, soltar la referencia y esperar.
        """
        self._stop_evt.set()
        sock, self._sock = self._sock, None
        th = self._thread
        if th is not None and th is not threading.current_thread():
            th.join(timeout=2.0)
        self._thread = None
        # Respaldo: si no hubo hilo que lo cerrara (nunca arrancó o ya terminó),
        # cerrarlo aquí. Si el hilo sigue vivo tras el join, lo cerrará él al salir.
        if sock is not None and (th is None or not th.is_alive()):
            try:
                sock.close()
            except Exception:
                pass
        print("[UdpClient] Stopped.")

    def stop_testing(self):
        """Stop sin join: para llamarse desde el callback del propio hilo receptor.

        Solo señaliza y suelta el socket; el lazo sale en la siguiente vuelta y lo
        cierra en su finally (mismo motivo que en stop()).
        """
        self._stop_evt.set()
        self._sock = None
        self._thread = None
        print("[UdpClient] Stopped.")

    def listen_forever(self):
        """
        Blocking mode: run the receive loop in the current thread.
        Useful for simple scripts.
        """
        self._sock = self._create_socket()  # pyrefly: ignore
        print(f"[UdpClient] Listening on {self.local_ip or '0.0.0.0'}:{self.port} (blocking)")
        try:
            self._run_loop()
        finally:
            try:
                self._sock.close()  # pyrefly: ignore
            except Exception:
                pass
            self._sock = None

    def _run_loop(self):
        # Referencia LOCAL al socket: este hilo es su dueño y lo cierra al salir.
        # Si stop()/stop_testing() soltaron self._sock (o un start() posterior lo
        # reemplazó), el lazo termina aunque alguien haya vuelto a limpiar el evento.
        sock = self._sock
        assert sock is not None, "Socket must be created before running loop."
        try:
            self._receive(sock)
        finally:
            try:
                sock.close()
            except Exception:
                pass
            if self._sock is sock:
                self._sock = None

    def _receive(self, sock):
        start_time = time.time()

        while not self._stop_evt.is_set() and self._sock is sock:
            if (
                self.auto_stop_after_sec is not None
                and (time.time() - start_time) >= self.auto_stop_after_sec
            ):
                if not self._msg_received and self.on_timeout:
                    try:
                        self.on_timeout()
                    except Exception as e:
                        print(f"[UdpClient] on_timeout error: {e}")
                self._stop_evt.set()
                break
            try:
                data, addr = sock.recvfrom(self.buffer_size)
                text = data.decode(errors="replace")

                # TEMP: comparación old↔new, remover tras diagnóstico
                if self.disc_protocol == "old":
                    # Disco viejo: el datagrama es la termocupla como float pelón (sin
                    # prefijo "UDP:" ni "\n"). Parseo tolerante: basura/NaN/inf → None.
                    t_tc = _parse_temp(text.strip())
                    t_amb = None
                    t_obj = None
                else:
                    if "UDP" not in text:
                        continue

                    payload = text.split("UDP:", 1)[-1]
                    temps = payload.split(":")
                    # Los tres campos del disco: IR ambiente, IR objeto y termocupla.
                    # Cualquiera puede venir como "None"/"NS": se reenvían todos y el
                    # consumidor (según su selector) elige cuál usar.
                    t_amb = _parse_temp(temps[0]) if len(temps) > 0 else None
                    t_obj = _parse_temp(temps[1]) if len(temps) > 1 else None
                    t_tc = _parse_temp(temps[2]) if len(temps) > 2 else None

                if t_tc is not None:
                    # Rango + salto de la termocupla, en los dos protocolos: el MAX31855
                    # (new) y el Adafruit readCelsius (old) pueden entregar un número
                    # físicamente imposible sin bit de falla (Newn12: 580.00 °C aislado).
                    # Un rechazo sigue el camino de "sensor ausente" (None): no toca
                    # latest_temp ni data_temps, y el consumidor no lo toma por fresco.
                    # Los campos IR no se filtran aquí.
                    t_tc = self._filter_tc(t_tc)

                now = time.time()
                self.status_disc = True
                self.count_timeout = 0
                self._latest_addr = addr[0]
                self._msg_received = True
                # Mantener el último valor válido por campo (no pisar con None).
                for i, val in enumerate((t_amb, t_obj, t_tc)):
                    if val is not None:
                        self.data_temps[i] = val
                # print(data, addr)
                with self.latest_lock:
                    # latest_temp sigue siendo la termocupla (compat con lectores
                    # directos); si no llegó, se conserva la muestra anterior.
                    if t_tc is not None:
                        self.latest_temp = TempSample(value=t_tc, ts=now)
                if self.on_message:
                    try:
                        self.on_message(
                            text,
                            (addr[0],),
                            [t_amb, t_obj, t_tc, now],
                        )
                    except Exception as e:
                        print(f"[UdpClient] on_message error: {e}")

            except BlockingIOError:
                time.sleep(0.0005)
            except TimeoutError:
                self.count_timeout += 1
                # print(f"[UdpClient] Timeout #{self.count_timeout}, disc status: {self.status_disc}")
                # if self.count_timeout > 8:
                #     self._stop_evt.set()
                #     if self.on_message:
                #         self.on_message(
                #             "Error timeout",
                #             (0,),
                #             [0, 0, None, None],
                #         )
                #     break
                time.sleep(0.0005)
            except Exception as e:
                print("str error: ", str(e))
                time.sleep(0.0005)

    def initial_file(self, filename=None, prefixcolum=""):
        if secrets.get("environment", "") == "dev":
            return
        if filename is None:
            filename = f"{experiment_dir('pcr')}/data_temps.csv"
        # save header in txt
        if prefixcolum:
            header = prefixcolum + "temperature\n"
        else:
            header = "temperature\n"
        with open(filename, "w") as f:
            f.write(header)

    def save_data_file(self, filename=None):
        if secrets.get("environment", "") == "dev":
            return
        # save logs temps in txt
        timestamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if filename is None:
            filename = f"{experiment_dir('pcr')}/data_temps-{timestamp}.csv"
        # line = f"{timestamp} -- {self.data_temps['max31855']}

        with open(filename, "a") as f:
            line = f"{timestamp},{self.data_temps[2]}\n"
            f.write(line)
        # print(f"[UdpClient] Saved data: {filename}")

    # ---- Convenience getters ----
    def latest_text(self) -> Optional[str]:
        return self._latest_text

    def latest_float(self) -> Optional[float]:
        return self._latest_float

    def latest_addr(self):
        return self._latest_addr

    def latest_temps(self):
        return self.data_temps

    def get_status_disc(self):
        return self.status_disc


# Example usage
if __name__ == "__main__":
    # Option A: simple blocking listener
    # client = UdpClient(port=5005, allow_broadcast=True, parse_float=True)
    # client.listen_forever()

    # Option B: threaded listener with callback
    def handle_message(text: str, addr: tuple, temps_dict: list):
        # You can parse JSON, write to CSV, update a plot, etc.
        # For your Arduino, payload is a temperature string like "23.58"
        try:
            value = float(text)
            # Example: filter out nonsense values
            if -200.0 < value < 2000.0:
                print(f"[CB] Temp: {value:.2f} °C from {addr[0]}")
            else:
                print(f"[CB] Out-of-range value: {value}")
        except Exception:
            print(f"[CB] Raw: {text} from {addr[0]}")

    client = UdpClient(
        port=5005,
        buffer_size=512,
        allow_broadcast=True,  # Important for broadcast payloads
        local_ip="",  # "" listens on all interfaces (wlan0, eth0, etc.)
        recv_timeout_sec=1.0,  # lets loop check stop flag periodically
        on_message=handle_message,
        parse_float=True,  # Arduino sends a numeric string
    )

    try:
        client.start()
        print("Client running. Press Ctrl+C to stop.")
        while True:
            time.sleep(1.0)
            # You can read the latest value any time:
            lf = client.latest_float()
            if lf is not None:
                # do something with lf
                pass
    except KeyboardInterrupt:
        print("\nStopping client...")
    finally:
        client.stop()
