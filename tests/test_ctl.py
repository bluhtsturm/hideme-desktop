#!/usr/bin/env python3
"""Testet hidemectl mit einer simulierten API (ohne GTK und ohne Daemon)."""

import contextlib
import io
import os
import sys
import traceback
from unittest.mock import Mock, patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from hideme_desktop import api as A  # noqa: E402
from hideme_desktop import ctl  # noqa: E402

RealClient = A.ControlClient
GOOD = {"Rest": {"Host": "nl.hideservers.net", "Port": 432, "CA": "CA.pem", "APIVersion": "v1.0.0"}}


def fake(state=A.CLEAN):
    client = Mock(spec=RealClient)
    client.state.return_value = {"code": state}
    client.get_configuration.return_value = GOOD
    client.connect.return_value = {"code": A.CONNECTED, "host": "nl.hideservers.net"}
    client.disconnect.return_value = {"code": A.ROUTED}
    return client


def run(client, *argv):
    """Führt hidemectl aus: (Rückgabewert, Ausgabe, Fehlerausgabe)."""
    out, err = io.StringIO(), io.StringIO()
    with patch.object(A, "ControlClient", return_value=client), patch.object(ctl.time, "sleep"), \
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = ctl.main(list(argv))
    return rc, out.getvalue(), err.getvalue()


def test_retries():
    """H11: --retries gilt für den ganzen Verbindungsversuch, auch für die Vorabprüfungen."""
    busy, down = A.Busy("belegt"), A.DaemonUnavailable("startet noch", "missing")
    for method, answers in (("get_configuration", [busy, down, GOOD]), ("state", [down, {"code": A.CLEAN}]),
                            ("set_configuration", [busy, True]), ("connect", [busy, {"code": A.CONNECTED}])):
        c = fake()
        getattr(c, method).side_effect = answers
        rc, _out, err = run(c, "connect", "nl", "--retries", "3")
        assert rc == 0 and c.connect.called, (method, rc, err)
        assert err.count("fehlgeschlagen") == len(answers) - 1, err
    c = fake()
    c.get_configuration.side_effect = busy
    rc, _out, err = run(c, "connect", "--retries", "2")
    assert rc == 1 and c.get_configuration.call_count == 3 and "3/3" in err, err


def test_no_useless_retries():
    """H11: Fehler, an denen eine Wiederholung nichts ändert, beenden den Vorgang sofort."""
    for error in (A.ApiError("no Access-Token"), A.ApiError("bad HTTP status 401"), A.ApiError("kaputt", status=400),
                  A.DaemonUnavailable("Keine Berechtigung", "permission"), A.DaemonUnavailable("CA fehlt", "config")):
        c = fake()
        c.connect.side_effect = error
        rc, _out, _err = run(c, "connect", "--retries", "5")
        assert rc == 1 and c.connect.call_count == 1, error


def test_connect_order():
    """Beim Serverwechsel wird zuerst getrennt und erst danach der neue Server eingestellt."""
    c = fake(A.CONNECTED)
    rc, _out, _err = run(c, "connect", "de")
    names = [call[0] for call in c.method_calls]
    assert rc == 0 and names.index("disconnect") < names.index("set_configuration") < names.index("connect"), names
    c = fake(A.CONNECTED)
    rc, out, _err = run(c, "connect")
    assert rc == 0 and "Bereits verbunden" in out and not c.connect.called


def test_connect_not_saved():
    """H02: Ein Speicherfehler des Daemons ist beim Verbinden nur eine Warnung."""
    c = fake()
    c.set_configuration.side_effect = A.NotSaved("kein Platz")
    rc, _out, err = run(c, "connect", "nl")
    assert rc == 0 and c.connect.called and "Warnung: kein Platz" in err, err
    rc, _out, err = run(c, "config", '{"Rest":{"Port":432}}')
    assert rc == 1 and "kein Platz" in err, "beim ausdrücklichen Setzen bleibt es ein Fehler"


def test_ip_cleanup():
    """H12: hidemectl ip gibt Zeitgeber und Ereignisstrom in jedem Fall frei."""
    event = {"code": A.EXTERNAL_IPS, "external_ip": "192.0.2.1"}
    for error, events, expected in ((A.ApiError("offline"), [], 1), (KeyboardInterrupt(), [], 130),
                                    (None, [], 1), (None, [{"code": "x"}, event], 0)):
        c = fake()
        c.external_ips.side_effect = error
        stream = c.watch.return_value = Mock()
        stream.__iter__ = lambda _s, events=events: iter(events)
        with patch.object(ctl.threading, "Timer") as timer:
            rc, out, _err = run(c, "ip")
        assert rc == expected, (error, rc)
        assert timer.return_value.cancel.called and stream.close.called, error
        assert ("192.0.2.1" in out) == (expected == 0), out


def test_bad_json():
    """H15: Ungültiges JSON ergibt eine verständliche Meldung statt eines Python-Fehlers."""
    for text in ("{", "[1]", "null", "nl"):
        c = fake()
        rc, _out, err = run(c, "config", text)
        assert rc == 2 and err.startswith("Fehler: ") and not c.set_configuration.called, (text, rc, err)
    c = fake()
    rc, _out, _err = run(c, "config", '{"Rest":{"Port":433}}')
    assert rc == 0
    c.set_configuration.assert_called_once_with({"Rest": {"Port": 433}})


def test_logout():
    """H03: hidemectl logout meldet ein möglicherweise verbliebenes Token."""
    rc, out, _err = run(fake(), "logout")
    assert rc == 0 and "entfernt" in out
    for method in ("set_configuration", "delete_token"):
        c = fake()
        getattr(c, method).side_effect = A.ApiError("Grund")
        rc, out, err = run(c, "logout")
        assert rc == 1 and "unvollständig" in err and "Grund" in err and "entfernt" not in out, (out, err)
        assert c.set_configuration.called and c.delete_token.called


def main():
    failed = 0
    for test in [func for name, func in globals().items() if name.startswith("test_")]:
        try:
            test()
            print(f"  OK  {test.__doc__}")
        except Exception:
            failed += 1
            print(f"  FEHLER {test.__doc__}")
            traceback.print_exc()
    print("OK – alle Tests für hidemectl bestanden" if not failed else f"{failed} Fehler")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
