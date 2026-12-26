# Änderungen

## 1.0.3

Fehlerbehebungen nach einer externen Durchsicht des Codes. Ein Teil betrifft den mitgelieferten hide.me-Client (siehe
README, „Änderungen am mitgelieferten Client“). Die Pakete enthalten ihn bereits; wer mit einem vorhandenen
`build/hide.me` installiert, muss es neu bauen (`./build.sh`) oder durch das aus diesem Release ersetzen.

**Sicherheit**
- Der Daemon schrieb Zugangstoken, Benutzername, Passwort und privaten Schlüssel im Klartext in sein Protokoll und damit
  ins systemd-Journal. Er nennt jetzt nur noch die Namen geänderter Felder; App und `hidemectl log` blenden solche Werte
  auch bei einem älteren Daemon aus. **Bereits geschriebene Einträge bleiben im Journal** (siehe README, „Sicherheit“).
- Die App behauptete nach einem Verbindungsabbruch, der Kill-Switch schütze, auch wenn gar kein Routing mehr bestand
  oder die Einstellung erst nach dem Verbindungsaufbau geändert wurde.
- „Abgemeldet“ erscheint nur noch, wenn das Token wirklich entfernt ist, sonst „Abmeldung unvollständig“ mit Grund.

**Daemon**
- Eine ungültige Teilkonfiguration wird vollständig abgelehnt statt bis zum Fehler übernommen.
- Schreibfehler beim Speichern der Konfiguration werden gemeldet und zerstören die vorhandene Datei nicht mehr.
- Der YAML-Export verlor ausgeschaltete Optionen (z. B. IPv6, Kill-Switch, DoH); nach dem Import waren sie wieder an.

**App**
- Automatische Neuverbindung ausschalten beendet auch einen bereits geplanten Versuch.
- Nach dem Wechsel der Steueradresse wirken Zustand, Verbindungswunsch und späte Antworten des alten Daemons nicht nach.
- Eine unbrauchbare Steueradresse oder fehlende CA-Datei legte die Zustandsabfrage bis zum Neustart der App lahm.
- Änderungen der Konfiguration während eines laufenden Abrufs gehen nicht mehr verloren.
- Verspätete Antworten zeigen nicht mehr die VPN-Adresse nach dem Trennen oder die eigene Adresse als VPN-Adresse.
- Der Import einer mit „Geheimnisse entfernen“ exportierten Konfiguration löschte den privaten WireGuard-Schlüssel.
- Import und „Standardwerte wiederherstellen“ melden Erfolg erst nach der Bestätigung des Daemons.

**hidemectl**
- `connect --retries` wiederholt auch die Schritte vor dem Verbinden – wichtig beim Systemstart, wenn der Daemon noch
  nicht bereit ist. Fehler, die sich durch Warten nicht ändern, brechen sofort ab.
- `connect SERVER` trennt vor dem Umstellen des Servers, damit die Abmeldung an den bisherigen Server geht.
- `ip` hielt das Programm nach einem Fehler bis zu 20 Sekunden offen.
- `config` meldet ungültiges JSON verständlich, `logout` ein möglicherweise verbliebenes Token.

**Installation und Entwicklung**
- `install.sh` baut hide.me neu, wenn der Quellcode neuer ist als `build/hide.me`, statt das alte Programm zu übernehmen.
- Neue Tests für Steuerlogik, `hidemectl` und die Korrekturen am Client.

## 1.0.2

Ergebnis des ersten Praxistests mit echter VPN-Verbindung: zwei Fehler im hide.me-Daemon (CLI 0.9.14),
um die die App jetzt herumarbeitet.

- **Anmeldung und Verbindungsaufbau scheiterten** mit „tls: no application protocol“: Ruft man die Serverliste
  über den Daemon ab (`/serverList`), überschreibt dieser dauerhaft seine eigene REST-Konfiguration
  (Host `api.hide.me`, Port 443, leere CA, API-Version `v1`). Die App lädt die Serverliste jetzt direkt von
  api.hide.me und repariert eine bereits beschädigte Konfiguration automatisch; `hidemectl connect` ebenso.
- **Öffentliche IP fehlte bei bestehender Verbindung:** Der Daemon fragt dafür fest eingestellte hide.me-DNS-Server
  ab, die durch den Tunnel nicht antworten (außerhalb des Tunnels schon). Die App fragt die Adresse bei bestehender Verbindung jetzt selbst durch den Tunnel ab;
  `hidemectl ip` ebenso.
- Der Mock-Daemon bildet beide Fehler nach, die Tests (API, Oberfläche, echter Daemon) prüfen die Umgehungen.

## 1.0.1

Fehlerbehebungen nach einer vollständigen Durchsicht.

**Verbindung**
- Schlägt ein manueller Verbindungsversuch fehl, blieb der Daemon mit aktivem Kill-Switch im Zustand
  „routed“ zurück – das Internet war gesperrt. Jetzt wird der Ausgangszustand wiederhergestellt
  (außer bei „Nach dem Trennen weiter blockieren“).
- Trennt ein anderes Programm (z. B. `hidemectl disconnect`) die Verbindung, verbindet die App nicht mehr
  eigenmächtig neu.
- „Abbrechen“ während des Verbindungsaufbaus funktioniert: Die Verbindung wird direkt nach dem Aufbau getrennt.
- Aktionen scheitern nicht mehr mit „Daemon beschäftigt“, während der Daemon z. B. die Serverliste lädt –
  sie werden kurz wiederholt.
- „Routing entfernen“, „Routing herunterfahren“ und „Blockieren“ in den Werkzeugen lösten danach eine
  automatische Neuverbindung aus.
- Ohne Zugangstoken erscheinen nicht mehr Fehlermeldung und Anmeldedialog gleichzeitig.

**Daemon / System**
- systemd-Unit: Schreibrecht für `/run/NetworkManager` und `/run/resolvconf`. Ist `/etc/resolv.conf` dorthin
  verlinkt, scheiterte bisher jeder Verbindungsaufbau beim Setzen des DNS.
- `install.sh` startet den Daemon bei einer Aktualisierung neu und entfernt Reste älterer Versionen;
  das .deb startet ihn bei Aktualisierungen ebenfalls neu.
- `build.sh` erkennt zu alte Go-Versionen (< 1.21) und nennt die Alternative (fertiges Programm aus dem Release).
- Neues RPM-Paket für Fedora, openSUSE und RHEL-Derivate: Installationsskripte ohne distributionsspezifische
  Makros, Abhängigkeiten für die Paketnamen beider Distributionen, Bau ohne Go mit vorhandenem `build/hide.me`.
- `/usr/bin/hideme-desktop` und `/usr/bin/hidemectl` sind jetzt relative Verweise.

**Oberfläche**
- Kein falsches „VPN verbunden“ mehr bei jedem Start der App, keine doppelte Meldung bei Verbindungsabbruch.
- Fensterklasse unter X11 entspricht der App-ID – Xfce, MATE, Cinnamon und KDE (X11) zeigen das richtige
  Symbol in der Taskleiste.
- Das Fenster lässt sich wieder auf 360 px verkleinern (die Werkzeugleiste des Protokolls war zu breit).
- Noch nicht übernommene Eingaben in den Einstellungen werden nicht mehr von anderen Änderungen überschrieben.
- Nur noch ein Einstellungsdialog gleichzeitig; „Token erneuern“ nur mit vorhandenem Token.
- Ein weiterer Aufruf mit `--background` öffnet kein Fenster mehr.
- Beim Beenden wartet die App nicht mehr auf laufende Netzwerkaufrufe.
- Uhrzeiten mit wenigen Nachkommastellen werden auch unter Python 3.9/3.10 gelesen („Verbunden seit“).
- Eigene Abfragen verdrängen keine echten Ereignisse mehr aus dem Ereignisprotokoll.
- Die Serverliste wird beim Start aktualisiert, wenn sie älter als sechs Stunden ist.
- „Öffentliche IP“ bleibt nicht mehr dauerhaft auf „wird ermittelt …“ stehen.
- Konfigurationsimport übernimmt keine Benutzernamen/Passwörter mehr in die Daemon-Konfiguration.
- Doppelte Ausführung beim Bestätigen von Eingabefeldern verhindert.

**Entwicklung**
- `tests/run_ui_test.sh` startet den Oberflächentest mit eigener, unsichtbarer Testanzeige; der Test deckt jetzt
  auch Fehlversuche, fremdes Trennen, Abbrechen, Live-Einstellungen und die Mindestbreite des Fensters ab.

**hidemectl**
- `login`: Bei falschem Passwort bleibt das bisherige Token erhalten.
- `connect`: keine minutenlangen Wiederholungen, wenn kein Server eingestellt ist.
- `ip`: bricht nach 20 s ab statt endlos zu warten.

## 1.0.0

Erste Version.
