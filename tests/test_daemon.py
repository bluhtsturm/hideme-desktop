#!/usr/bin/env python3
"""Prüft die Änderungen am mitgelieferten hide.me-Client (siehe README, „Änderungen am mitgelieferten Client“).

Startet das echte Programm als ``hide.me service`` in einem temporären Verzeichnis – ohne Root-Rechte, ohne
Internet und ohne Verbindungsaufbau. Schlägt nach einer Aktualisierung von hide.client.linux/ etwas fehl,
fehlt dort die entsprechende Änderung.

    python3 -I tests/test_daemon.py [build/hide.me]
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from hideme_desktop import api as A  # noqa: E402
from hideme_desktop import cli  # noqa: E402

BIN = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else os.path.join(ROOT, "build", "hide.me"))
if not os.access(BIN, os.X_OK):
    sys.exit(f"{BIN} fehlt – zuerst ./build.sh ausführen")
os.environ["HIDEME_BIN"] = BIN
SECRETS = {"AccessToken": "R0VIRUlNLVRPS0VO", "Username": "GEHEIM-NAME", "Password": "GEHEIM-PASSWORT"}
PRIVATE_KEY = "R0VIRUlNRVItU0NITFVFU1NFTC1HRUhFSU0tMTIzNDU="


def rejected(c, patch):
    before = c.get_configuration()
    try:
        c.set_configuration(patch)
    except A.ApiError as e:
        assert e.status == 400, (e.status, e.message)
    else:
        raise AssertionError(f"hätte abgelehnt werden müssen: {patch}")
    assert c.get_configuration() == before, "abgelehnter Patch hat die Konfiguration verändert"


def not_saved(c, patch):
    try:
        c.set_configuration(patch)
    except A.NotSaved:
        return
    raise AssertionError("Schreibfehler wurde nicht gemeldet")


def test_patch(c, _work, _conf):
    """H01: Eine abgelehnte Teilkonfiguration darf nichts verändern, eine gültige nur die genannten Felder."""
    c.set_configuration({"WireGuard": {"Name": "vorher"}, "Rest": {"Filter": {"ads": True, "blacklist": ["a.de"]}},
                         "Plain": {"Servers": ["1.1.1.1:53", "8.8.8.8:53"]}})
    rejected(c, {"WireGuard": {"Name": "nachher", "ListenPort": "text"}})
    rejected(c, {"Plain": {"Servers": ["9.9.9.9:53"]}, "Rest": {"Filter": {"blacklist": ["b.de"]}, "Port": "text"}})
    rejected(c, {"WireGuard": {"Name": "nachher"}, "Rest": None})  # brachte den Daemon zum Absturz
    c.set_configuration({"WireGuard": {"ListenPort": 1234}, "Rest": {"Filter": {"ads": False}}})
    cfg = c.get_configuration()
    assert (cfg["WireGuard"]["Name"], cfg["WireGuard"]["ListenPort"]) == ("vorher", 1234)
    assert cfg["Rest"]["Filter"] == {"blacklist": ["a.de"]}, cfg["Rest"]["Filter"]
    assert cfg["Plain"]["Servers"] == ["1.1.1.1:53", "8.8.8.8:53"]


def test_save(c, _work, conf):
    """H02: Speicherfehler werden gemeldet und beschädigen die vorhandene Datei nicht."""
    c.set_configuration({"Rest": {"Port": 433}})
    with open(conf) as fh:
        saved = fh.read()
    assert json.loads(saved)["Rest"]["Port"] == 433
    assert os.stat(conf).st_mode & 0o777 == 0o600
    os.mkdir(conf + ".tmp")
    not_saved(c, {"Rest": {"Port": 434}})
    assert c.get_configuration()["Rest"]["Port"] == 434, "die Änderung gilt trotzdem"
    with open(conf) as fh:
        assert fh.read() == saved
    os.rmdir(conf + ".tmp")
    c.set_configuration({})
    with open(conf) as fh:
        assert json.load(fh)["Rest"]["Port"] == 434
    assert not os.path.exists(conf + ".tmp")


def test_delete_token(c, work, _conf):
    """H03: Nur eine wirklich entfernte (oder nie vorhandene) Token-Datei gilt als Erfolg."""
    path = os.path.join(work, "token")
    c.set_configuration({"Rest": {"AccessTokenPath": path}})
    c.delete_token()
    with open(path, "w") as fh:
        fh.write("dG9rZW4=")
    c.delete_token()
    assert not os.path.exists(path)
    os.makedirs(os.path.join(path, "nicht-leer"))
    try:
        c.delete_token()
    except A.ApiError as e:
        assert e.code == "token", e.code
    else:
        raise AssertionError("Löschfehler wurde nicht gemeldet")
    c.set_configuration({"Rest": {"AccessTokenPath": ""}})
    c.delete_token()


def test_yaml(_c, work, _conf):
    """H04: Der Umweg über YAML bewahrt auch Werte, die vom Standard auf 0/false/leer geändert wurden."""
    path = os.path.join(work, "export.yaml")

    def back(cfg):
        with open(path, "w") as fh:
            fh.write(cli.config_to_yaml(cfg))
        return cli.config_file_to_json(path)

    for v4, v6 in ((True, False), (False, True), (True, True)):
        for on in (True, False):
            cfg = back({"WireGuard": {"IPv4": v4, "IPv6": v6, "LeakProtection": on}, "Rest": {"UseDoH": on}})
            wg = cfg["WireGuard"]
            assert (wg["IPv4"], wg["IPv6"], wg["LeakProtection"], cfg["Rest"]["UseDoH"]) == (v4, v6, on, on), wg
    zero = {"WireGuard": {"RPDBPriority": 0}, "Plain": {"Servers": []},
            "Rest": {"CA": "", "AccessTokenPath": "", "AccessTokenUpdateDelay": 0, "ReconnectWait": 0}}
    cfg = back(zero)
    for section, values in zero.items():
        for key, value in values.items():
            assert cfg[section][key] == value, (section, key, cfg[section][key])
    with open(path, "w") as fh:  # ältere Exporte ohne diese Felder: weiterhin Standardwerte
        fh.write("config:\n  wireguard:\n    name: alt\n")
    cfg = cli.config_file_to_json(path)
    assert cfg["WireGuard"]["Name"] == "alt" and cfg["WireGuard"]["LeakProtection"] and cfg["Rest"]["UseDoH"]


def test_log(c, work, _conf):
    """H16: Das Protokoll nennt geänderte Felder, aber keine Werte."""
    c.set_configuration({"Rest": dict(SECRETS), "WireGuard": {"PrivateKey": PRIVATE_KEY}})
    try:
        c.set_configuration({"Rest": dict(SECRETS, Port="text"), "WireGuard": {"PrivateKey": PRIVATE_KEY}})
    except A.ApiError:
        pass
    _status, _ctype, ring = c.request("GET", "/log")  # nicht c.log(): das blendet Geheimnisse zusätzlich aus
    with open(os.path.join(work, "ausgabe"), encoding="utf-8") as fh:
        output = fh.read()
    for text in (ring.decode(), output):
        for secret in list(SECRETS.values()) + [PRIVATE_KEY]:
            assert secret not in text, secret
        assert "Rest.AccessToken" in text and "Configuration POST failed" in text


def main():
    work = tempfile.mkdtemp(prefix="hm-daemon-")
    os.environ["XDG_CACHE_HOME"] = os.path.join(work, "cache")
    conf, sock = os.path.join(work, "config.json"), os.path.join(work, "s.sock")
    with open(conf, "w") as fh:
        fh.write("{}")
    os.chmod(conf, 0o600)
    failed = 0
    with open(os.path.join(work, "ausgabe"), "w") as out:
        proc = subprocess.Popen([BIN, "--caddr", sock, "-c", conf, "service"], cwd=work, stdout=out, stderr=out)
        try:
            for _ in range(50):
                if os.path.exists(sock):
                    break
                time.sleep(0.1)
            client = A.ControlClient(sock)
            for test in (test_patch, test_save, test_delete_token, test_yaml, test_log):
                try:
                    test(client, work, conf)
                    print(f"  OK  {test.__doc__}")
                except (AssertionError, A.ApiError, cli.CliError) as e:
                    failed += 1
                    print(f"  FEHLER {test.__doc__}\n         {type(e).__name__}: {e}")
        finally:
            proc.terminate()
            proc.wait()
            shutil.rmtree(work, ignore_errors=True)
    print("OK – alle Daemon-Tests bestanden" if not failed else f"{failed} Fehler")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
