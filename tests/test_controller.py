#!/usr/bin/env python3
"""Testet die Steuerlogik (controller.py) und den Konfigurationsaustausch der Werkzeuge ohne Daemon und Anzeige.

Benötigt PyGObject mit GTK 4 und libadwaita. Hintergrundaufträge laufen erst, wenn der Test ``run()`` aufruft;
so lassen sich auch Antworten prüfen, die zu einem ungünstigen Zeitpunkt eintreffen.

    python3 -I tests/test_controller.py
"""

import json
import os
import shutil
import sys
import tempfile
import threading
import time
import traceback
from concurrent.futures import Future
from types import SimpleNamespace
from unittest.mock import Mock, patch

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
WORK = tempfile.mkdtemp(prefix="hm-controller-")
os.environ.update(HOME=WORK, XDG_CONFIG_HOME=WORK, XDG_CACHE_HOME=WORK)
from hideme_desktop import api as A  # noqa: E402
from hideme_desktop import controller as ctrl  # noqa: E402
from hideme_desktop.settings import Settings  # noqa: E402
from hideme_desktop.ui import preferences, tools  # noqa: E402

RealClient = A.ControlClient
CONFIG = {"Rest": {"Host": "nl.hideservers.net", "Port": 432, "CA": "CA.pem", "APIVersion": "v1.0.0",
                   "AccessToken": "dG9rZW4="},
          "WireGuard": {"LeakProtection": True}}


class Jobs:
    """Ersatz für ThreadPoolExecutor: sammelt Aufträge und führt sie erst mit run() aus."""

    def __init__(self, **_kw):
        self.waiting = []

    def submit(self, func, *args):
        future = Future()
        self.waiting.append((future, func, args))
        return future

    def shutdown(self, **_kw):
        pass

    def run(self):
        while self.waiting:
            future, func, args = self.waiting.pop(0)
            try:
                result = func(*args)
            except Exception as e:
                future.set_exception(e)
            else:
                future.set_result(result)


class Fixture:
    """Controller mit simulierter API; ``said`` sammelt alles, was der Benutzer zu sehen bekäme."""

    def __init__(self, leak=True, **settings):
        path = os.path.join(tempfile.mkdtemp(dir=WORK), "settings.json")
        self.settings = Settings(path)
        self.settings.data.update(settings)
        self.c = c = ctrl.Controller(self.settings)
        c._idle = lambda func, *args: func(*args)
        c._start_watch = Mock()
        self.said = []
        c.connect("notify-user", lambda _c, _id, title, text: self.said.append(f"{title}: {text}"))
        c.connect("error", lambda _c, title, text: self.said.append(f"{title}: {text}"))
        c.connect("notice", lambda _c, text: self.said.append(text))
        c.available = True
        c.config = json.loads(json.dumps(CONFIG))
        c.config["WireGuard"]["LeakProtection"] = leak

    def state(self, code, **extra):
        self.c._apply_state(dict(extra, code=code))

    def ops(self):
        self.c._ops.run()

    def last(self):
        return self.said[-1] if self.said else ""


def test_kill_switch_message():
    """H05: Schutz wird nur gemeldet, wenn der Kill-Switch wirklich wirkt."""
    for leak, code, active, text in ((True, A.CLEAN, False, "nicht geschützt"),
                                     (True, A.ROUTED, True, "blockiert ungeschützten Verkehr"),
                                     (False, A.ROUTED, False, "nicht geschützt")):
        f = Fixture(leak)
        f.state(A.CONNECTED)
        f.state(code)
        assert text in f.last(), (leak, code, f.last())
        assert f.c.kill_switch_active is active, (leak, code)
    f = Fixture()
    f.state(A.CONNECTED)
    f.c.config = None  # Einstellung unbekannt: nichts behaupten
    f.state(A.ROUTED)
    assert "nicht bestätigt" in f.last() and not f.c.kill_switch_active, f.last()


def test_kill_switch_change():
    """H05: Eine geänderte Kill-Switch-Einstellung gilt erst mit dem nächsten Aufbau des Routings als wirksam."""
    f = Fixture(leak=False)
    c = f.c
    f.state(A.CONNECTED)
    c.update_config({"WireGuard": {"LeakProtection": True}})
    f.ops()
    c.config["WireGuard"]["LeakProtection"] = True
    assert not c.kill_switch_active and c.pending_changes
    f.state(A.ROUTED)
    assert "nicht geschützt" in f.last() and c.phase() != "blocked", f.last()
    c.api.state.return_value = {"code": A.ROUTED}
    c.api.connect.return_value = {"code": A.CONNECTED}
    c.connect_vpn("nl")
    f.ops()
    assert c.api.destroy.called, "Routing wurde nicht neu aufgesetzt"
    assert c.kill_switch_active
    # Scheitert die Verbindung erst nach dem neuen Aufbau, gilt trotzdem schon die neue Einstellung
    c.update_config({"WireGuard": {"LeakProtection": False}})
    f.ops()
    c.config["WireGuard"]["LeakProtection"] = False
    assert c.kill_switch_active
    c.api.connect.side_effect = A.ApiError("no such host")
    c.connect_vpn("nl")
    f.ops()
    f.state(A.ROUTED)
    assert not c.kill_switch_active


def test_auto_reconnect_off():
    """H06: Abschalten der automatischen Neuverbindung beendet auch einen schon geplanten Versuch."""
    f = Fixture()
    f.state(A.CONNECTED)
    f.state(A.ROUTED)
    assert f.c.reconnect_at, "kein Versuch geplant"
    f.settings["auto_reconnect"] = False
    assert f.c.reconnect_at is None and f.c.phase() == "blocked"
    f = Fixture()
    f.state(A.CONNECTED)
    f.state(A.ROUTED)
    f.settings.data["auto_reconnect"] = False  # an den Benachrichtigungen vorbei
    f.c.reconnect_at = time.monotonic() - 1
    f.c._connect = Mock()
    f.c._tick()
    assert not f.c._connect.called


def test_switch_daemon():
    """H07: Ein anderer Daemon beginnt ohne Zustand, Verbindungswunsch und Antworten des alten."""
    f = Fixture()
    c, old = f.c, f.c.api
    f.state(A.CONNECTED, host="nl.hideservers.net")
    c.refresh_config()
    c.check_external_ip()
    c.connect_vpn("de")
    late_ops, late_event = c._ops, c._for_session(c._on_event)
    c.set_control_address(os.path.join(WORK, "zwei.sock"))
    assert c.api is not old and c.config is None and c.busy is None
    assert not c.want_connected and not c.available and c.code == A.CLEAN
    old.state.return_value = {"code": A.CLEAN}
    old.get_configuration.return_value = {"Rest": {"Host": "alt"}}
    old.connect.return_value = {"code": A.CONNECTED}
    with patch.object(ctrl.netinfo, "public_ips", return_value=("192.0.2.1", None)):
        late_ops.run()
        c._bg.run()
    late_event({"code": A.CONNECTED})
    assert c.config is None and c.code == A.CLEAN and c.ext_ip4 is None and not c.events
    c.available = True
    f.state(A.CLEAN)
    assert not c.want_connected and not c.reconnect_at
    current = c.api
    f.state(A.CONNECTED)
    c.set_control_address(os.path.join(WORK, "zwei.sock"))
    assert c.api is current and c.code == A.CONNECTED, "gleiche Adresse: Sitzung bleibt bestehen"


def test_config_refresh():
    """H08: Eine Änderung während des Abrufs der Konfiguration löst einen weiteren Abruf aus."""
    f = Fixture()
    c = f.c
    answers = [dict(CONFIG, Plain={"Servers": [name]}) for name in ("alt", "neu", "zu viel")]
    c.api.get_configuration.side_effect = answers
    c.refresh_config()
    c._on_event({"code": A.CONFIGURATION_SET})
    c._bg.run()
    assert c.config["Plain"]["Servers"] == ["neu"], c.config["Plain"]
    assert c.api.get_configuration.call_count == 2


def test_bad_address():
    """H09: Unbrauchbare Adresse oder CA-Datei wird angezeigt und legt die Zustandsabfrage nicht lahm."""
    missing = os.path.join(WORK, "fehlt.pem")
    broken = os.path.join(WORK, "kaputt.pem")
    with open(broken, "w") as fh:
        fh.write("kein Zertifikat")
    for address, ca in (("https://127.0.0.1:1", missing), ("https://127.0.0.1:1", broken), ("localhost:abc", None),
                        ("https://[::1", None), ("http://a b", None), ("ä" * 80 + ":1", None)):
        f = Fixture()
        f.c.api = RealClient(address, ca)
        f.c.poll_now()
        f.c._poller.run()
        assert not f.c._poll_inflight and not f.c.available and f.c.unavailable_reason, address
        try:
            f.c.api.watch()
        except A.ApiError:
            pass
        else:
            raise AssertionError(address)
    f = Fixture()
    f.c.api.state.side_effect = RuntimeError("unerwartet")
    f.c.poll_now()
    f.c._poller.run()
    assert not f.c._poll_inflight and "unerwartet" in f.c.unavailable_reason


def test_external_ip():
    """H10: Eine verspätete Antwort zeigt nie die Adresse aus der Zeit vor oder nach dem Tunnel."""
    f = Fixture()
    c = f.c
    f.state(A.CONNECTED)
    c.check_external_ip()
    f.state(A.CLEAN)
    with patch.object(ctrl.netinfo, "public_ips", return_value=("192.0.2.25", None)):
        c._bg.run()
    assert c.ext_ip4 is None, "VPN-Adresse nach dem Trennen"
    f.state(A.CONNECTED, external_ip="198.51.100.7")
    c._on_event({"code": A.EXTERNAL_IPS, "external_ip": "198.51.100.7"})
    assert c.ext_ip4 is None, "echte Adresse als VPN-Adresse"
    with patch.object(ctrl.netinfo, "public_ips", side_effect=[("192.0.2.1", None), ("192.0.2.2", None)]):
        c.check_external_ip()
        c.check_external_ip()
        c._bg.waiting.reverse()  # die ältere Abfrage antwortet zuletzt
        c._bg.run()
    assert c.ext_ip4 == "192.0.2.1" and not c.ext_ip_checking, c.ext_ip4


def exchange(cfg):
    """Exportiert cfg ohne Geheimnisse und importiert die Datei wieder.

    Ergebnis: (Inhalt der Datei, übertragene Teilkonfiguration, Meldungen vor und nach der Bestätigung des Daemons)
    """
    path = os.path.join(WORK, "export.json")
    calls, toasts = Mock(), []
    ui = SimpleNamespace(ctl=SimpleNamespace(config=cfg, update_config=calls), toasts=None,
                         strip=SimpleNamespace(get_active=lambda: True))
    ui.ctl.run_bg = lambda job, done, _failed: done(job())
    with patch.multiple(tools, toast=lambda _w, text: toasts.append(text),
                        save_file=lambda _w, _t, _n, cb: cb(path), open_file=lambda _w, _t, cb: cb(path),
                        alert=lambda _w, _t, _x, _b, cb, **_kw: cb("import")):
        tools.ToolsWindow._export(ui, "json")
        with open(path, encoding="utf-8") as fh:
            exported = json.load(fh)
        toasts.clear()
        tools.ToolsWindow._import(ui)
        before = list(toasts)
        calls.call_args.kwargs.get("on_done", lambda: None)()
    return exported, calls.call_args.args[0], before, toasts


def test_import_secrets():
    """H13: Ein Export ohne Geheimnisse löscht beim Import weder Token noch privaten Schlüssel."""
    cfg = {"Rest": {"AccessToken": "geheim", "Username": "geheim", "Password": "geheim", "Port": 433},
           "WireGuard": {"PrivateKey": "geheim", "Name": "vpn"}}
    exported, sent, _before, _after = exchange(cfg)
    assert exported == {"Rest": {"Port": 433}, "WireGuard": {"Name": "vpn"}}, exported
    assert sent == exported, sent
    assert cfg["Rest"]["AccessToken"] == "geheim", "laufende Konfiguration verändert"
    with patch.object(tools, "_strip_secrets", lambda c: {"Rest": dict(c["Rest"], AccessToken=""),  # älterer Export
                                                          "WireGuard": dict(c["WireGuard"], PrivateKey="")}):
        _exported, sent, _before, _after = exchange(cfg)
    assert sent == {"Rest": {"Port": 433}, "WireGuard": {"Name": "vpn"}}, sent


def test_success_after_answer():
    """H14: Import und Zurücksetzen melden Erfolg erst nach der Bestätigung des Daemons."""
    _exported, _sent, before, after = exchange({"WireGuard": {"Name": "vpn"}})
    assert before == [] and after == ["Konfiguration übernommen"], (before, after)
    prefs = SimpleNamespace(ctl=SimpleNamespace(update_config=Mock()), _toast=Mock(), dialog=None, window=None)
    with patch.object(preferences, "alert", lambda _w, _t, _x, _b, cb, **_kw: cb("reset")):
        preferences.Preferences._reset_defaults(prefs)
    assert not prefs._toast.called
    prefs.ctl.update_config.call_args.kwargs["on_done"]()
    assert prefs._toast.called

    f, done = Fixture(), Mock()
    f.c.api.set_configuration.side_effect = A.ApiError("abgelehnt", status=400)
    f.c.update_config({"WireGuard": {"Name": "x"}}, on_done=done)
    f.ops()
    assert not done.called and "abgelehnt" in f.last(), f.last()
    f.c.api.set_configuration.side_effect = None
    f.c.update_config({"WireGuard": {"Name": "x"}}, on_done=done)
    assert not done.called
    f.ops()
    assert done.called


def test_not_saved():
    """H02: Nicht gespeicherte Änderungen werden gemeldet, verhindern aber keine Verbindung."""
    f = Fixture()
    c = f.c
    c.api.set_configuration.side_effect = A.NotSaved("kein Platz")
    c.update_config({"WireGuard": {"Name": "x"}})
    f.ops()
    assert "nicht dauerhaft gespeichert" in f.last() and "kein Platz" in f.last(), f.last()
    c.api.state.return_value = {"code": A.CLEAN}
    c.api.connect.return_value = {"code": A.CONNECTED}
    c.connect_vpn("nl")
    f.ops()
    assert c.code == A.CONNECTED and "nicht speichern" in f.last(), f.last()


def test_logout():
    """H03: Die Abmeldung gilt nur als erfolgreich, wenn kein Token zurückbleibt."""
    f = Fixture()
    f.c.logout()
    f.ops()
    assert f.last().startswith("Abgemeldet"), f.last()
    for method in ("set_configuration", "delete_token"):
        f = Fixture()
        getattr(f.c.api, method).side_effect = A.NotSaved("Grund")
        f.c.logout()
        f.ops()
        assert f.last().startswith("Abmeldung unvollständig") and "Grund" in f.last(), f.last()
        assert f.c.api.delete_token.called and f.c.api.set_configuration.called


def test_watch_stop():
    """Ein beim Beenden gerade erst geöffneter Ereignisstrom wird geschlossen, auch wenn nichts mehr eintrifft."""
    f = Fixture()
    c = f.c
    opening, release, closed = threading.Event(), threading.Event(), threading.Event()
    stream = Mock()
    stream.close.side_effect = closed.set

    def silent(_stream):
        closed.wait(4)
        return iter([])
    stream.__iter__ = silent

    def watch():
        opening.set()
        release.wait(5)
        return stream
    c.api.watch.side_effect = watch
    ctrl.Controller._start_watch(c)
    assert opening.wait(5)
    c._stop_watch()
    release.set()
    c._watch_thread.join(1)
    assert closed.is_set() and not c._watch_thread.is_alive()


def main():
    failed = 0
    tests = [func for name, func in globals().items() if name.startswith("test_")]
    with patch.object(ctrl.concurrent.futures, "ThreadPoolExecutor", Jobs), patch.object(ctrl.time, "sleep"), \
            patch.object(A, "ControlClient", side_effect=lambda *_a: Mock(spec=RealClient)):
        for test in tests:
            try:
                test()
                print(f"  OK  {test.__doc__}")
            except Exception:
                failed += 1
                print(f"  FEHLER {test.__doc__}")
                traceback.print_exc()
    shutil.rmtree(WORK, ignore_errors=True)
    print("OK – alle Tests der Steuerlogik bestanden" if not failed else f"{failed} Fehler")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
