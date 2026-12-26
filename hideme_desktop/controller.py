"""Zentrale Steuerlogik: Zustand des Daemons, Aktionen, Ereignisse.

Alle Netzwerkaufrufe laufen in Hintergrund-Threads; Ergebnisse werden per
``GLib.idle_add`` in den GTK-Hauptthread zurückgereicht. Die Oberfläche hört
nur auf die Signale dieses Objekts.
"""

import concurrent.futures
import datetime
import json
import os
import re
import threading
import time

from gi.repository import GLib, GObject

from . import api as A
from . import config as C
from . import netinfo
from .settings import cache_dir

POLL_INTERVAL_MS = 1500
SERVERLIST_MAX_AGE = 6 * 3600
MAX_EVENTS = 500

AUTH_ERRORS = ("no Access-Token", "bad HTTP status 401", "bad HTTP status 403", "no username", "no password",
               "application update required")


def retry_busy(func, *args, attempts=15, **kwargs):
    """Wiederholt einen Aufruf, solange der Daemon eine andere Operation ausführt (HTTP 409).

    Der Daemon wartet selbst bis zu 1 s auf seine Sperre; zusammen mit der Pause hier
    ergibt das bei 15 Versuchen rund 30 s – genug z. B. für den ersten Abruf der Serverliste.
    """
    for attempt in range(attempts):
        try:
            return func(*args, **kwargs)
        except A.Busy:
            if attempt == attempts - 1:
                raise
            time.sleep(1.0)


R = retry_busy


def put_config(api, patch):
    """Überträgt eine Teilkonfiguration.

    Ergebnis: None – oder der NotSaved-Fehler, wenn sie zwar gilt, der Daemon sie aber nicht speichern konnte.
    """
    try:
        R(api.set_configuration, patch)
    except A.NotSaved as e:
        return e
    return None


def parse_go_time(text):
    """Go-Zeitstempel (RFC 3339 mit Nanosekunden) → datetime oder None."""
    if not text or text.startswith("0001-01-01"):
        return None
    text = text.replace("Z", "+00:00")
    # Go kürzt Nachkommastellen (bis zu 9); Python < 3.11 akzeptiert nur genau 3 oder 6
    text = re.sub(r"\.(\d+)", lambda m: "." + (m.group(1) + "000000")[:6], text, count=1)
    try:
        return datetime.datetime.fromisoformat(text)
    except ValueError:
        return None


class Controller(GObject.Object):
    __gsignals__ = {
        # Zustand, Erreichbarkeit oder laufende Aktion haben sich geändert
        "changed": (GObject.SignalFlags.RUN_FIRST, None, ()),
        # Daemon-Konfiguration neu geladen
        "config-changed": (GObject.SignalFlags.RUN_FIRST, None, ()),
        # Ereignis aus /watch: (code, payload)
        "event": (GObject.SignalFlags.RUN_FIRST, None, (str, object)),
        # Fehler, der dem Benutzer angezeigt werden soll: (titel, text)
        "error": (GObject.SignalFlags.RUN_FIRST, None, (str, str)),
        # Kurzer Hinweis (Toast)
        "notice": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
        # Desktop-Benachrichtigung: (id, titel, text)
        "notify-user": (GObject.SignalFlags.RUN_FIRST, None, (str, str, str)),
        # Serverliste aktualisiert
        "servers-changed": (GObject.SignalFlags.RUN_FIRST, None, ()),
        # Anmeldung erforderlich (kein Token)
        "login-required": (GObject.SignalFlags.RUN_FIRST, None, ()),
    }

    def __init__(self, settings):
        super().__init__()
        self.settings = settings
        settings.connect_changed(self._settings_changed)

        self.available = False
        self.unavailable_reason = "Verbinde mit dem Daemon …"
        self.unavailable_kind = "unknown"
        self._ext_ip_query = 0  # Kennung der jüngsten IP-Abfrage; Antworten auf ältere werden verworfen
        self._new_session()
        self.events = []
        self.servers = []
        self.servers_error = None
        self.servers_loading = False
        self._autoconnect_pending = False

        self._bg = concurrent.futures.ThreadPoolExecutor(max_workers=3, thread_name_prefix="hideme-bg")
        self._watch_stop = threading.Event()
        self._watch_thread = None
        self._watch_stream = None
        self._watch_lock = threading.Lock()
        self._timer = None
        self._closing = False

        self._load_cached_servers()

    # ------------------------------------------------------------------ setup
    def _make_api(self):
        return A.ControlClient(self.settings["control_address"], self.settings["control_tls_ca"] or None,
                               self.settings["control_tls_verify"])

    def _new_session(self):
        """Setzt alles zurück, was zu genau einem Daemon gehört, und erzeugt dessen API-Client.

        Aufrufe an einen vorher eingestellten Daemon laufen in den alten Threads aus; ihre Rückmeldungen
        verwirft _for_session.
        """
        self.api = self._make_api()
        self.daemon_version = ""
        self.state = {"code": A.CLEAN}
        self.code = A.CLEAN
        self._have_state = False
        self.config = None
        self.busy = None
        self.want_connected = False
        self.user_disconnected = False
        self.cancel_requested = False
        self.reconnect_at = None
        self.reconnect_attempt = 0
        self.daemon_reconnect_until = 0.0
        self.pending_changes = False
        self.last_error = None
        self._dirty = False
        self._routed_leak = None  # Kill-Switch-Einstellung des bestehenden Routings, falls sie inzwischen geändert ist
        self._repairing = False
        self.rx_rate = 0.0
        self.tx_rate = 0.0
        self._last_counters = None
        self._reset_external_ip()
        self._poll_inflight = False
        self._config_fetch_inflight = False
        self._config_outdated = False
        self._ops = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="hideme-op")
        self._poller = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="hideme-poll")

    def _for_session(self, callback):
        """Verpackt einen Callback so, dass er nach einem Wechsel der Steueradresse nichts mehr bewirkt."""
        api = self.api

        def guarded(*args):
            if api is self.api:
                callback(*args)
        return guarded

    def start(self, autoconnect=False):
        self._autoconnect_pending = autoconnect
        self._timer = GLib.timeout_add(POLL_INTERVAL_MS, self._tick)
        self.poll_now()

    def shutdown(self):
        self._closing = True
        if self._timer:
            GLib.source_remove(self._timer)
            self._timer = None
        self._stop_watch()
        for ex in (self._ops, self._poller, self._bg):
            ex.shutdown(wait=False, cancel_futures=True)

    def set_control_address(self, address, tls_ca="", tls_verify=True):
        wanted = {"control_address": address, "control_tls_ca": tls_ca, "control_tls_verify": tls_verify}
        if all(self.settings[key] == value for key, value in wanted.items()):
            self.poll_now()  # derselbe Daemon – laufende Sitzung behalten
            return
        for key, value in wanted.items():
            self.settings[key] = value
        self._stop_watch()
        for ex in (self._ops, self._poller):
            ex.shutdown(wait=False)
        self._new_session()
        self._set_unavailable("Verbinde mit dem Daemon …", "unknown")
        self.emit("config-changed")
        self.emit("changed")
        self.poll_now()

    def _settings_changed(self, key, value):
        if key == "auto_reconnect" and not value and self.reconnect_at:
            self.reconnect_at = None
            self.emit("changed")

    # ------------------------------------------------------------------ helpers
    def _idle(self, func, *args):
        def run():
            if not self._closing:
                func(*args)
            return False
        GLib.idle_add(run)

    def run_bg(self, func, on_done=None, on_error=None):
        """Führt ``func`` im Hintergrund aus und ruft die Callbacks im Hauptthread auf."""
        def done(fut):
            exc = fut.exception()
            if exc is not None:
                if on_error:
                    self._idle(on_error, exc)
                else:
                    self._idle(self._report_error, "Fehler", exc)
            elif on_done:
                self._idle(on_done, fut.result())
        try:
            self._bg.submit(func).add_done_callback(done)
        except RuntimeError:
            pass

    def _report_error(self, title, exc):
        msg = exc.message if isinstance(exc, A.ApiError) else str(exc)
        self.emit("error", title, C.explain_error(msg))

    def _refuse_if_busy(self):
        if self.busy:
            self.emit("notice", "Bitte warten – eine andere Aktion läuft noch.")
            return True
        return False

    def _run_op(self, label, func, on_done=None, on_error=None):
        if self.busy:
            self.emit("notice", "Bitte warten – eine andere Aktion läuft noch.")
            return False
        self.busy = label
        self.emit("changed")
        op_finished = self._for_session(self._op_finished)

        def finished(fut):
            self._idle(op_finished, fut, on_done, on_error)
        try:
            self._ops.submit(func).add_done_callback(finished)
        except RuntimeError:
            self.busy = None
            return False
        return True

    def _op_finished(self, fut, on_done, on_error):
        self.busy = None
        exc = fut.exception()
        if exc is not None:
            if isinstance(exc, A.DaemonUnavailable):
                self._set_unavailable(exc.message, exc.reason)
            if on_error:
                on_error(exc)
            else:
                self._report_error("Aktion fehlgeschlagen", exc)
        elif on_done:
            on_done(fut.result())
        if self.cancel_requested and self.busy is None:
            # Während des Aufbaus wurde "Abbrechen" gewählt – jetzt trennen
            self.cancel_requested = False
            self.disconnect_vpn()
        self.emit("changed")
        self.poll_now()
        self._maybe_schedule_reconnect()

    # ------------------------------------------------------------------ derived state
    @property
    def leak_protection(self):
        return bool(C.get(self.config, "WireGuard", "LeakProtection")) if self.config else True

    @property
    def _leak_applied(self):
        """Kill-Switch-Einstellung, mit der das bestehende Routing aufgesetzt wurde (eine Änderung wirkt erst danach)."""
        return self.leak_protection if self._routed_leak is None else self._routed_leak

    @property
    def kill_switch_active(self):
        """True nur, wenn der Kill-Switch nachweislich gerade wirkt – im Zustand "clean" gibt es kein Routing."""
        return self.available and self.config is not None and self.code != A.CLEAN and self._leak_applied

    @property
    def current_host(self):
        host = self.state.get("host") or ""
        if not host and self.config:
            host = (self.config.get("Rest") or {}).get("Host") or ""
        return host or self.settings["last_server"] or ""

    @property
    def has_token(self):
        if not self.config:
            return None
        return bool((self.config.get("Rest") or {}).get("AccessToken"))

    @property
    def connected_since(self):
        if self.code != A.CONNECTED:
            return None
        return parse_go_time(self.state.get("timestamp"))

    def phase(self):
        if not self.available:
            return "unavailable"
        code = self.code
        if self.busy in ("connect", "reconnect"):
            return "connecting"
        if self.busy == "disconnect" or code == A.DISCONNECTING:
            return "disconnecting"
        if code == A.CONNECTED:
            return "connected"
        if code == A.CONNECTING:
            return "connecting"
        if code == A.DPD_TIMEOUT:
            return "reconnecting"
        if self.want_connected and (self.reconnect_at or self.daemon_reconnect_until > time.monotonic()):
            return "reconnecting"
        if code == A.ROUTED and self._leak_applied:
            return "blocked"
        return "disconnected"

    def reconnect_in(self):
        """Sekunden bis zum nächsten Verbindungsversuch (eigener oder des Daemons), sonst None."""
        now = time.monotonic()
        if self.reconnect_at:
            return max(0, int(self.reconnect_at - now))
        if self.daemon_reconnect_until > now:
            # daemon_reconnect_until = Abbruch + ReconnectWait + 20 s Puffer
            return max(0, int(self.daemon_reconnect_until - 20 - now))
        return None

    # ------------------------------------------------------------------ polling
    def _tick(self):
        if self._closing:
            return False
        now = time.monotonic()
        if self.reconnect_at and now >= self.reconnect_at and not self.busy:
            self.reconnect_at = None
            if self.want_connected and self.settings["auto_reconnect"] and self.available \
                    and self.code in (A.ROUTED, A.CLEAN):
                self.reconnect_attempt += 1
                self._connect(self.current_host, auto=True)
        self.poll_now()
        return True

    def poll_now(self):
        if self._poll_inflight or self._closing:
            return
        self._poll_inflight = True
        api = self.api
        poll_done = self._for_session(self._poll_done)

        def work():
            try:
                return "ok", api.state()
            except A.Busy:
                return "busy", None
            except A.DaemonUnavailable as e:
                return "down", e
            except A.ApiError as e:
                return "error", e
            except Exception as e:
                # Ohne Ergebnis bliebe _poll_inflight gesetzt und der Zustand würde nie wieder abgefragt
                return "down", A.DaemonUnavailable(f"Unerwarteter Fehler: {e}")

        def done(fut):
            self._idle(poll_done, fut.result())
        try:
            self._poller.submit(work).add_done_callback(done)
        except RuntimeError:
            self._poll_inflight = False

    def _poll_done(self, result):
        self._poll_inflight = False
        kind, value = result
        if kind == "down":
            self._set_unavailable(value.message, value.reason)
            return
        if kind == "error":
            # Antwort erhalten, aber unerwartet – Daemon läuft trotzdem
            value = None
        if not self.available:
            self._daemon_up()
        if kind == "ok" and isinstance(value, dict):
            self._apply_state(value)

    def _set_unavailable(self, reason, kind):
        changed = self.available or reason != self.unavailable_reason
        self.available = False
        self.unavailable_reason = reason
        self.unavailable_kind = kind
        self._stop_watch()
        if changed:
            self.emit("changed")

    def _daemon_up(self):
        self.available = True
        self.unavailable_reason = ""
        self._start_watch()
        self.refresh_config()

        def got_version(v):
            self.daemon_version = v
            self.emit("changed")
        self.run_bg(self.api.version, self._for_session(got_version), lambda e: None)
        if not self.servers or self._servers_cache_age() > SERVERLIST_MAX_AGE:
            self.refresh_servers()
        self.emit("changed")

    def _apply_state(self, st):
        first = not self._have_state
        self._have_state = True
        old_code = self.code
        code = st.get("code") or A.CLEAN
        self.state = st
        self.code = code
        if code == A.CLEAN:
            self._routed_leak = None
        now = time.monotonic()
        if code == A.CONNECTED:
            rx, tx = int(st.get("rx") or 0), int(st.get("tx") or 0)
            if self._last_counters and rx >= self._last_counters[1] and tx >= self._last_counters[2]:
                dt = now - self._last_counters[0]
                if dt > 0.2:
                    self.rx_rate = (rx - self._last_counters[1]) / dt
                    self.tx_rate = (tx - self._last_counters[2]) / dt
            self._last_counters = (now, rx, tx)
            # external_ip(v6) aus dem Zustand nicht übernehmen: Bei bestehender Verbindung ermittelt der Daemon
            # keine Adressen (siehe netinfo); steht dort eine, stammt sie noch aus der Zeit vor dem Tunnel.
        else:
            self._last_counters = None
            self.rx_rate = self.tx_rate = 0.0

        if code != old_code and not first:
            self._on_transition(old_code, code)
        if self._autoconnect_pending and self.available:
            self._autoconnect_pending = False
            if code != A.CONNECTED and code != A.CONNECTING:
                host = self.settings["autoconnect_server"]
                if host in ("", "last"):
                    host = self.settings["last_server"]
                if host:
                    self.connect_vpn(host)
        if code == A.CONNECTED and old_code != A.CONNECTED and not self.want_connected \
                and not self.cancel_requested:
            # Verbindung besteht bereits (z. B. nach Neustart der App)
            self.want_connected = True
        self.emit("changed")
        self._maybe_schedule_reconnect()

    def _on_transition(self, old, new):
        if A.CONNECTED in (old, new):
            self._reset_external_ip()  # vor und nach dem Wechsel gelten verschiedene Adressen
        if new == A.CONNECTED:
            self.reconnect_attempt = 0
            self.reconnect_at = None
            self.daemon_reconnect_until = 0.0
            self.user_disconnected = False
            self.last_error = None
            host = C.short_name(self.state.get("host") or self.current_host)
            self.emit("notify-user", "vpn-state", "VPN verbunden", f"Verbunden mit {host}")
        elif old == A.CONNECTED:
            ours = self.user_disconnected or self.busy in ("connect", "reconnect", "disconnect")
            if new == A.DISCONNECTING and not ours:
                # Ohne vorheriges "dpd timeout" trennt der Daemon nur auf Anweisung eines anderen
                # Clients (z. B. hidemectl) – dann nicht eigenmächtig neu verbinden.
                self.want_connected = False
                self.reconnect_at = None
                self.emit("notify-user", "vpn-state", "VPN getrennt",
                          "Die Verbindung wurde von einem anderen Programm getrennt.")
            elif new != A.DPD_TIMEOUT and not ours:  # bei DPD meldet _on_event bereits
                body = "Die Verbindung wurde unterbrochen."
                if self.kill_switch_active:
                    body += " Der Kill-Switch blockiert ungeschützten Verkehr."
                elif new == A.CLEAN or not self._leak_applied:
                    body += " Dein Datenverkehr ist derzeit nicht geschützt."
                else:
                    body += " Ob der Kill-Switch ungeschützten Verkehr sperrt, ist nicht bestätigt."
                if self.want_connected and self.settings["auto_reconnect"]:
                    body += " Es wird automatisch neu verbunden."
                self.emit("notify-user", "vpn-state", "VPN getrennt", body)
        if new == A.CONNECTING and self.daemon_reconnect_until:
            # Der Daemon versucht selbst die Neuverbindung
            self.daemon_reconnect_until = 0.0

    def _maybe_schedule_reconnect(self):
        if not (self.want_connected and self.settings["auto_reconnect"] and self.available):
            return
        if self.busy or self.reconnect_at or self.code not in (A.ROUTED, A.CLEAN):
            return
        if self.daemon_reconnect_until > time.monotonic():
            return
        delay = min(5 * (2 ** min(self.reconnect_attempt, 5)), 120)
        self.reconnect_at = time.monotonic() + delay
        self.emit("changed")

    # ------------------------------------------------------------------ watch stream
    def _start_watch(self):
        if self._watch_thread and self._watch_thread.is_alive() and not self._watch_stop.is_set():
            return
        self._watch_stop = threading.Event()
        stop = self._watch_stop
        api = self.api
        on_event = self._for_session(self._on_event)

        def run():
            while not stop.is_set():
                try:
                    stream = api.watch()
                except A.ApiError:
                    if stop.wait(3):
                        break
                    continue
                with self._watch_lock:
                    if stop.is_set():  # während des Öffnens beendet – _stop_watch kannte diesen Strom noch nicht
                        stream.close()
                        break
                    self._watch_stream = stream
                try:
                    for event in stream:
                        if stop.is_set():
                            break
                        self._idle(on_event, event)
                finally:
                    stream.close()
                    with self._watch_lock:
                        if self._watch_stream is stream:
                            self._watch_stream = None
                if stop.wait(1):
                    break
                self._idle(self.poll_now)

        self._watch_thread = threading.Thread(target=run, name="hideme-watch", daemon=True)
        self._watch_thread.start()

    def _stop_watch(self):
        with self._watch_lock:
            self._watch_stop.set()
            stream = self._watch_stream
        if stream:
            stream.close()

    def _on_event(self, ev):
        if not isinstance(ev, dict):
            return
        code = ev.get("code") or ""
        if code not in (A.CONFIGURATION_GET, A.LOG_DUMP):
            # Jede eigene Abfrage von Konfiguration oder Protokoll erzeugt ein solches Ereignis;
            # gespeichert würden sie die eigentlichen Ereignisse aus dem Puffer verdrängen.
            self.events.append({"time": datetime.datetime.now(), "code": code, "data": ev})
            del self.events[:-MAX_EVENTS]
        self.emit("event", code, ev)

        if code == A.DPD_TIMEOUT:
            wait = C.seconds(C.get(self.config, "Rest", "ReconnectWait"))
            self.daemon_reconnect_until = time.monotonic() + wait + 20
            self.emit("notify-user", "vpn-state", "Verbindung verloren",
                      f"Keine Antwort vom Server. Neuer Versuch in {int(wait)} s.")
        if code in A.STATE_CODES:
            merged = dict(self.state)
            merged.update(ev)
            if code != A.CONNECTED:
                for key in ("publicKey", "endpoint", "allowedIps", "DNS", "gateway", "rx", "tx"):
                    merged.pop(key, None)
            self._apply_state(merged)
            self.poll_now()
        elif code == A.EXTERNAL_IPS:
            if self.code == A.CONNECTED:
                return  # leer (siehe netinfo) oder noch vor dem Verbinden angefragt – eigenes Ergebnis behalten
            self.ext_ip_checking = False
            self.ext_ip4 = ev.get("external_ip") or None
            self.ext_ip6 = ev.get("external_ipv6") or None
            self.emit("changed")
        elif code == A.CONFIGURATION_SET:
            self.refresh_config()
        elif code == A.TOKEN_UPDATE_DONE and self.busy != "login":
            # Erneuertes Token dauerhaft in der Konfigurationsdatei sichern
            self.update_config({}, quiet=True)
        elif code == A.DNS_LOOKUP:
            self.emit("changed")

    # ------------------------------------------------------------------ configuration
    def refresh_config(self):
        if self._config_fetch_inflight:
            self._config_outdated = True  # die laufende Antwort enthält die neue Änderung womöglich noch nicht
            return
        self._config_fetch_inflight = True
        self._config_outdated = False

        def done(cfg):
            self._config_fetch_inflight = False
            if self._config_outdated:
                self.refresh_config()
            elif isinstance(cfg, dict):
                self.config = cfg
                self.emit("config-changed")
                self.emit("changed")
                self._repair_config(cfg)

        def failed(_exc):
            self._config_fetch_inflight = False
            if self.available:
                GLib.timeout_add_seconds(2, self._for_session(self.refresh_config))

        self.run_bg(self.api.get_configuration, self._for_session(done), self._for_session(failed))

    def _repair_config(self, cfg):
        """Repariert eine durch den hide.me-Daemon selbst beschädigte REST-Konfiguration (siehe netinfo)."""
        patch = C.repair_patch(cfg, self.settings["last_server"])
        if not patch or self._repairing:
            return
        self._repairing = True

        def done():
            self._repairing = False
            self.emit("notice", "Die Daemon-Konfiguration war durch einen Fehler des hide.me-Clients verändert "
                                "und wurde repariert.")
        self.update_config(patch, quiet=True, on_done=done)

    def update_config(self, patch, quiet=False, on_done=None):
        """Sendet eine (Teil-)Konfiguration an den Daemon und speichert sie dort.

        ``on_done`` läuft erst, wenn der Daemon die Änderung bestätigt hat, und nicht bei einem Fehler.
        """
        api = self.api
        reroute = C.patch_needs_reroute(patch)
        old_leak = self.leak_protection
        leak_changed = (patch.get("WireGuard") or {}).get("LeakProtection", old_leak) != old_leak

        def done(not_saved):
            if leak_changed and self.code != A.CLEAN and self._routed_leak is None:
                self._routed_leak = old_leak
            if patch:
                if reroute:
                    self._dirty = True
                if self.code in (A.CONNECTED, A.CONNECTING) and not quiet and C.patch_needs_reconnect(patch):
                    self.pending_changes = True
                elif reroute and self.code == A.ROUTED and not self.busy and not self.want_connected:
                    self._reroute_idle()
            self.refresh_config()
            if on_done:
                on_done()
            if not_saved:
                self._report_not_saved(not_saved, quiet)
            self.emit("changed")

        def failed(exc):
            self._repairing = False
            self._report_error("Einstellung konnte nicht übernommen werden", exc)
            self.refresh_config()

        on_success, on_failure = self._for_session(done), self._for_session(failed)

        def finished(fut):
            exc = fut.exception()
            if exc is not None:
                self._idle(on_failure, exc)
            else:
                self._idle(on_success, fut.result())
        try:
            self._ops.submit(put_config, api, patch).add_done_callback(finished)
        except RuntimeError:
            pass

    def _report_not_saved(self, exc, quiet=False):
        """Meldet eine Änderung, die nur im Arbeitsspeicher des Daemons gilt."""
        if quiet:
            self.emit("notice", "Der Daemon konnte seine Konfiguration nicht speichern – siehe Protokoll.")
        else:
            self.emit("error", "Einstellung nicht dauerhaft gespeichert",
                      f"Die Änderung gilt nur bis zum nächsten Neustart des Daemons.\n\nDetails: {exc.message}")

    def _reroute_idle(self):
        """Wendet geänderte Routing-Einstellungen im Ruhezustand an."""
        keep_blocked = self.settings["block_after_disconnect"]
        api = self.api

        def work():
            R(api.destroy)
            cfg = R(api.get_configuration)
            if keep_blocked and C.get(cfg, "WireGuard", "LeakProtection"):
                R(api.route)

        def done(_r):
            self._dirty = False
            self._routed_leak = None
        self._run_op("config", work, done)

    # ------------------------------------------------------------------ actions
    def connect_vpn(self, host=None):
        if self._refuse_if_busy():
            return
        host = C.fqdn(host or self.current_host)
        if not host:
            self.emit("error", "Kein Server ausgewählt", "Bitte wähle zuerst einen Server aus der Liste.")
            return
        self.want_connected = True
        self.user_disconnected = False
        self.cancel_requested = False
        self.reconnect_attempt = 0
        self.reconnect_at = None
        self.last_error = None
        self._connect(host, auto=False)

    def _connect(self, host, auto):
        host = C.fqdn(host)
        self.settings["last_server"] = C.short_name(host)
        self.settings.add_recent(C.short_name(host))
        dirty = self._dirty
        self._dirty = False
        api = self.api
        timeout = C.seconds(C.get(self.config, "Rest", "RestTimeout")) + 60
        prev = {"code": None, "not_saved": None, "destroyed": False}

        def work():
            st = R(api.state)
            prev["code"] = code = st.get("code")
            if code in (A.CONNECTED, A.CONNECTING, A.DPD_TIMEOUT):
                R(api.disconnect)
                code = A.ROUTED
            prev["not_saved"] = put_config(api, {"Rest": {"Host": host}})
            if dirty and code == A.ROUTED:
                R(api.destroy)
                prev["destroyed"] = True
            return R(api.connect, timeout=timeout)

        def done(result):
            self.pending_changes = False
            if dirty:
                self._routed_leak = None  # Routing wurde neu aufgesetzt
            self._apply_result(result)
            self.check_external_ip(quiet=True)
            if prev["not_saved"]:
                self._report_not_saved(prev["not_saved"], quiet=True)

        def failed(exc):
            if prev["destroyed"]:
                self._routed_leak = None  # auch ein gescheiterter Versuch hat das Routing neu aufgesetzt
            self._dirty = self._dirty or dirty
            msg = exc.message if isinstance(exc, A.ApiError) else str(exc)
            self.last_error = msg
            if self.cancel_requested:
                return  # wird ohnehin gleich getrennt
            if "no Access-Token" in msg:
                self.want_connected = False
                self.reconnect_at = None
                self.emit("notice", "Bitte zuerst mit deinem hide.me-Konto anmelden.")
                self.emit("login-required")
            elif any(s.lower() in msg.lower() for s in AUTH_ERRORS):
                self.want_connected = False
                self.reconnect_at = None
                self.emit("error", "Verbindung fehlgeschlagen", C.explain_error(msg))
            elif auto:
                self.emit("notice", f"Neuverbindung fehlgeschlagen: {msg}")
                return  # Kill-Switch schützt weiter, nächster Versuch folgt
            else:
                self.want_connected = False
                self.emit("error", "Verbindung fehlgeschlagen", C.explain_error(msg))
                self.emit("notify-user", "vpn-error", "VPN-Verbindung fehlgeschlagen", C.explain_error(msg))
            if not auto and prev["code"] == A.CLEAN and not self.settings["block_after_disconnect"]:
                # Ein fehlgeschlagener Verbindungsversuch lässt den Daemon im Zustand "routed" zurück;
                # mit Kill-Switch wäre das Internet dann gesperrt. Ausgangszustand wiederherstellen.
                self._run_op("disconnect", lambda: R(api.destroy))

        self._run_op("reconnect" if auto else "connect", work, done, failed)

    def _apply_result(self, result):
        """Übernimmt den Zustand, den der Daemon mit dem Ergebnis einer Aktion liefert."""
        if isinstance(result, dict):
            self._apply_state(result)

    def _stop_wanting(self):
        self.want_connected = False
        self.user_disconnected = True
        self.reconnect_at = None
        self.daemon_reconnect_until = 0.0
        self.pending_changes = False

    def disconnect_vpn(self):
        if self.busy in ("connect", "reconnect"):
            # Der Daemon kann einen laufenden Aufbau nicht abbrechen; danach sofort trennen
            self.cancel_requested = True
            self.want_connected = False
            self.reconnect_at = None
            self.emit("notice", "Die Verbindung wird nach dem laufenden Aufbau getrennt.")
            self.emit("changed")
            return
        if self._refuse_if_busy():
            return
        self._stop_wanting()
        block = self.settings["block_after_disconnect"] and self.leak_protection
        api = self.api
        dirty = self._dirty

        def work():
            if not block:
                return R(api.destroy)
            result = R(api.disconnect)
            if dirty:
                R(api.destroy)
                result = R(api.route)
            return result

        def done(result):
            self._dirty = False
            self._routed_leak = None
            self._apply_result(result)
            if not block:
                self.check_external_ip(quiet=True)

        self._run_op("disconnect", work, done)

    def toggle(self):
        if self.phase() in ("connected", "connecting", "reconnecting"):
            self.disconnect_vpn()
        else:
            self.connect_vpn()

    def reconnect(self):
        """Neu verbinden, z. B. um geänderte Einstellungen anzuwenden."""
        self.connect_vpn(self.current_host)

    def unblock(self):
        """Hebt die Kill-Switch-Blockade auf (Routing entfernen)."""
        if self._refuse_if_busy():
            return
        self._stop_wanting()
        api = self.api

        def done(result):
            self._apply_result(result)
            self.check_external_ip(quiet=True)
        self._run_op("disconnect", lambda: R(api.destroy), done)

    def block(self):
        """Aktiviert die Blockade ohne Verbindung (Routing + Kill-Switch)."""
        if self._refuse_if_busy():
            return
        self._stop_wanting()
        api = self.api

        def work():
            code = R(api.state).get("code")
            if code in (A.CONNECTED, A.CONNECTING, A.DPD_TIMEOUT):
                R(api.disconnect)  # lässt Routing und Kill-Switch bestehen
            elif code == A.CLEAN:
                R(api.route)
        self._run_op("disconnect", work)

    def destroy(self):
        if self._refuse_if_busy():
            return
        self._stop_wanting()
        api = self.api
        self._run_op("disconnect", lambda: R(api.destroy))

    def shutdown_routing(self):
        if self._refuse_if_busy():
            return
        self._stop_wanting()
        api = self.api
        self._run_op("disconnect", lambda: R(api.shutdown))

    def _reset_external_ip(self):
        """Verwirft die angezeigten Adressen und die Antwort auf eine noch laufende Abfrage."""
        self._ext_ip_query += 1
        self.ext_ip4 = self.ext_ip6 = None
        self.ext_ip_checking = False

    def check_external_ip(self, quiet=False):
        api = self.api
        self._reset_external_ip()
        query = self._ext_ip_query
        self.ext_ip_checking = True
        self.emit("changed")

        if self.code == A.CONNECTED:
            # Der Daemon fragt dafür DNS-Server ab, die nicht antworten – direkt durch den Tunnel fragen
            def got(ips):
                if query != self._ext_ip_query:
                    return
                self.ext_ip_checking = False
                self.ext_ip4, self.ext_ip6 = ips
                self.emit("changed")
                if not quiet and not any(ips):
                    self.emit("notice", "Die öffentliche IP-Adresse konnte nicht ermittelt werden.")
            self.run_bg(netinfo.public_ips, got, lambda _e: got((None, None)))
            return

        def failed(exc):
            if query != self._ext_ip_query:
                return
            self.ext_ip_checking = False
            self.emit("changed")
            if not quiet:
                self._report_error("Öffentliche IP konnte nicht ermittelt werden", exc)

        def done(_r):
            # Ergebnis kommt asynchron als Ereignis "external ips"
            GLib.timeout_add_seconds(15, self._ext_ip_timeout, query)
        self.run_bg(api.external_ips, done, failed)

    def _ext_ip_timeout(self, query):
        if self.ext_ip_checking and query == self._ext_ip_query:
            self.ext_ip_checking = False
            self.emit("changed")
        return False

    # Anmeldung -------------------------------------------------------------
    def login(self, username, password, host, on_done=None, on_error=None):
        api = self.api
        host = C.fqdn(host or self.settings["token_host"] or "free")

        def work():
            cfg = R(api.get_configuration)
            old = (cfg.get("Rest") or {}).get("AccessToken") or ""
            if old:
                # Ein vorhandenes Token hätte bei der Anfrage Vorrang vor Benutzername/Passwort
                put_config(api, {"Rest": {"AccessToken": ""}})
            try:
                token = R(api.request_token, host, username, password)
                if not isinstance(token, str) or not token:
                    raise A.ApiError("Der Server hat kein Token geliefert")
            except Exception:
                if old:
                    put_config(api, {"Rest": {"AccessToken": old}})
                raise
            return put_config(api, {"Rest": {"AccessToken": token}})

        def done(not_saved):
            self._dirty = True
            if self.code == A.CONNECTED:
                self.pending_changes = True
            self.refresh_config()
            self._report_token(not_saved, "Anmeldung erfolgreich – Zugangstoken gespeichert.")
            if on_done:
                on_done()

        def failed(exc):
            self.refresh_config()
            if on_error:
                on_error(exc)
            else:
                self._report_error("Anmeldung fehlgeschlagen", exc)

        return self._run_op("login", work, done, failed)

    def refresh_token(self, on_done=None):
        """Fordert mit dem vorhandenen Token ein neues an (wie ``hide.me token``)."""
        api = self.api
        host = C.fqdn(self.settings["token_host"] or "free")

        def work():
            cur = R(api.get_configuration).get("Rest") or {}
            if not cur.get("Host"):
                put_config(api, {"Rest": {"Host": host}})
            token = R(api.token)
            return put_config(api, {"Rest": {"AccessToken": token}})

        def done(not_saved):
            self.refresh_config()
            self._report_token(not_saved, "Zugangstoken erneuert.")
            if on_done:
                on_done()
        self._run_op("login", work, done)

    def _report_token(self, not_saved, success):
        if not_saved:
            self.emit("error", "Zugangstoken nicht dauerhaft gespeichert",
                      "Das neue Zugangstoken gilt nur bis zum nächsten Neustart des Daemons.\n\n"
                      f"Details: {not_saved.message}")
        else:
            self.emit("notice", success)

    def logout(self):
        api = self.api

        def work():
            problems = []
            not_saved = put_config(api, {"Rest": {"AccessToken": ""}})
            if not_saved:
                problems.append("Das Zugangstoken steht noch in der gespeicherten Konfiguration und gilt nach einem "
                                f"Neustart des Daemons wieder.\nDetails: {not_saved.message}")
            try:
                R(api.delete_token)
            except A.ApiError as e:
                problems.append("Die Token-Datei des Daemons ließ sich nicht löschen; er kann sich damit weiterhin "
                                f"anmelden.\nDetails: {e.message}")
            return problems

        def done(problems):
            self._dirty = True
            self.refresh_config()
            if problems:
                self.emit("error", "Abmeldung unvollständig", "\n\n".join(problems))
            else:
                self.emit("notice", "Abgemeldet – Zugangstoken entfernt.")
        self._run_op("login", work, done)

    # Serverliste -----------------------------------------------------------
    def _servers_cache_path(self):
        return os.path.join(cache_dir(), "serverlist.json")

    def _servers_cache_age(self):
        try:
            return time.time() - os.path.getmtime(self._servers_cache_path())
        except OSError:
            return float("inf")

    def _load_cached_servers(self):
        try:
            with open(self._servers_cache_path(), encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, list):
                self.servers = data
        except (OSError, ValueError):
            pass

    def refresh_servers(self):
        if self.servers_loading:
            return
        self.servers_loading = True
        self.servers_error = None
        self.emit("servers-changed")

        def work():
            return netinfo.fetch_server_list()

        def done(data):
            self.servers_loading = False
            if isinstance(data, list) and data:
                self.servers = data
                try:
                    os.makedirs(cache_dir(), exist_ok=True)
                    with open(self._servers_cache_path(), "w", encoding="utf-8") as fh:
                        json.dump(data, fh)
                except OSError:
                    pass
            self.emit("servers-changed")

        def failed(exc):
            self.servers_loading = False
            self.servers_error = f"Die Serverliste konnte nicht von api.hide.me geladen werden: {exc}"
            self.emit("servers-changed")
        self.run_bg(work, done, failed)

    def find_server(self, host):
        """Sucht einen Eintrag der Serverliste anhand des (Kurz-)Namens."""
        short = C.short_name(host)

        def walk(items):
            for loc in items or []:
                if C.short_name(loc.get("hostname", "")) == short:
                    return loc
                found = walk(loc.get("children"))
                if found:
                    return found
            return None
        return walk(self.servers)

    # Protokoll ---------------------------------------------------------------
    def fetch_log(self, on_done, on_error=None):
        self.run_bg(self.api.log, on_done, on_error)
