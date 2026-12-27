# CoinTunes PC (by Mors)

[English](README.md) | **Deutsch**

Windows-Desktop-Tool für **SpeakerBuddy**-Lautsprecherboxen (getestet mit Firmware `01.02.64`).
Es verbindet sich direkt per Bluetooth LE und WLAN mit der Box — Handy oder Original-App werden nicht benötigt.

> Inoffizielles Community-Projekt, nicht mit Lidl oder SpeakerBuddy verbunden. Nutzung auf eigenes Risiko — **bitte zuerst die SD-Karte sichern**.

## Funktionen

- Direkte BLE-Verbindung und Pairing mit der Box (ECDH P-256 + ECDSA-SHA1-Handshake)
- Automatische Wiederverbindung zur zuletzt verwendeten Box (MAC optional gespeichert)
- Zeigt die Kreativmünzen (`C...`) der Box und erlaubt die Auswahl einer **Zielmünze für neue Uploads** — auch leerer / aktuell aufgelegter Münzen
- Verschlüsselt MP3-Dateien zu `.chpt` und überträgt sie per lokalem TCP (WLAN)
- Einzelne Titel löschen (nur Registrierung oder inklusive SD-Datei) und „Münze leeren“
- Reihenfolge in der Playlist ändern (CMD 186, **↑ Hoch / ↓ Runter**)
- Originale Titelnamen, sofern verfügbar:
  - lokaler Katalog `SHA256(mp3).chpt` → ursprünglicher MP3-Dateiname
  - entschlüsselte Namen aus der Original-App (AES über Box-Key/IV)
- Einrichtungsfenster über das Burgermenü (☰):
  - Bluetooth-Verbindung (MAC, Scannen, Verbinden, Trennen)
  - WLAN der Box ändern (2,4-GHz-Suche, SSID/Passwort)
- Dateiauswahl mit **Auswahl löschen**, um eine falsche Auswahl zu verwerfen und neu zu wählen
- SD-Dateiliste (CMD 171) und Zusammenführung mit der Münzliste, wenn die Story-Liste der Box hinterherhängt
- Fortschrittsbalken mit Prozentanzeige, lokales Protokoll

## Voraussetzungen

- Windows 10/11 (64 Bit)
- Bluetooth-LE-Adapter (Windows-Bluetooth aktiv)
- Die Box darf nur mit einem BLE-Gerät gleichzeitig verbunden sein — Bluetooth am Handy ausschalten bzw. die Original-App trennen.
- Für Uploads müssen Box und PC im **selben 2,4-GHz-WLAN/Netzwerk** sein.
- Getestet mit Box-Firmware `01.02.64`; andere Firmware kann abweichend reagieren.

## Schnellstart

1. `CoinTunesPC-v1.3.0-win64.zip` von der **Releases**-Seite herunterladen und entpacken.
2. **Zuerst die SD-Karte der Box sichern** — siehe [Info Nr. 7 – Backup & Sicherheit](#info-nr-7--backup--sicherheit).
3. Box einschalten und Bluetooth am Handy ausschalten.
4. `CoinTunesPC.exe` starten. Windows SmartScreen warnt ggf., weil die EXE nicht signiert ist:
   *Weitere Informationen → Trotzdem ausführen*.
5. Beim ersten Start öffnet sich **Einrichtung (Bluetooth & WLAN)** (auch über das ☰-Menü erreichbar):
   - BLE-MAC der Box eingeben oder **Scannen** und **Verbinden** klicken.
   - Optional unter **WLAN der Box ändern** das 2,4-GHz-WLAN einrichten.
6. Im Hauptfenster:
   - **Münzliste aktualisieren** lädt Münzen und Titelliste.
   - Münze bzw. Zielmünze auswählen.
   - **Dateien zum Übertragen auswählen** und MP3-Dateien auswählen. Bei falscher Auswahl **Auswahl löschen** klicken und neu wählen.
   - **Wichtig:** Münze **vor** dem Übertragen von der Box nehmen! Die Box benötigt keine Münze zum Registrieren; mit aufgelegter Münze startet nach jedem Titel die Wiedergabe und die Box kann einfrieren.
   - **Auf Münze übertragen** klicken und den Dialog bestätigen.

## Dokumentation

### Box öffnen & an die SD-Karte kommen

Bebilderte Anleitung (Deutsch/Englisch): [How_to_open__Wie_öffnen.pdf](docs/How_to_open__Wie_öffnen.pdf)

Sie zeigt:
- Gehäuse öffnen (Schraube entfernen, Kunststoffnasen lösen)
- Licht abstecken und die inneren Schrauben entfernen
- Zugang zur microSD-Karte von vorne
- SD-Karte mit Pinzette herausziehen, **ohne den Moosgummihalter zu beschädigen**

## Info Nr. 7 – Backup & Sicherheit

**Vor der Nutzung mit wichtigen Daten auf der Box unbedingt lesen.**

1. **SD-Karte vor dem ersten Upload/Löschen sichern.**
   - Box vor dem Entnehmen der SD-Karte **ausschalten**.
   - Box wie in [How_to_open__Wie_öffnen.pdf](docs/How_to_open__Wie_öffnen.pdf) geöffnet, Karte vorsichtig mit Pinzette entnehmen; Moosgummihalter nicht beschädigen.
   - Die **komplette** SD-Karte in einen Ordner auf dem PC kopieren (alle Ordner und `system\`-Dateien).
   - Alternativ vor Experimenten eine `_rea_backup`-Kopie von `system\file_list.info`, `system\play_list.info` und den `chapter.info`-Dateien der Münzen anlegen.
2. **Backup aufbewahren, bis alles sicher funktioniert.** Die Box schreibt ihre Listen (`system/file_list.info`, `system/play_list.info`) beim Hinzufügen/Löschen von Titeln. Wird das unterbrochen, können diese Dateien 0 Byte groß werden und die Box zeigt keine Münzliste mehr an.
3. **Box während Uploads, Löschvorgängen oder Listen-Neuschreibens nicht ausschalten.** Warten, bis die App fertig ist und die Box wieder auf die Münzliste antwortet. Eine beschäftigte Box braucht manchmal mehrere Minuten.
4. **Wenn die Münzliste nicht mehr lädt:** erst einige Minuten warten. Wenn es nicht besser wird: Box ausschalten, Karte erneut sichern und das letzte funktionierende SD-Backup zurückspielen bzw. die Listen aus Backup/`chapter.info` neu aufbauen.
5. **Kreativmünze vor dem Upload von der Box nehmen** (roter Hinweis im Bestätigungsdialog). Mit aufgelegter Münze kann die Box nach jedem Titel abspielen bzw. hängen bleiben.
6. **App-Daten sichern (optional):** CoinTunes PC speichert Konfiguration/Log/Katalog in `%APPDATA%\CoinTunesPC\`. Diesen Ordner kopieren, um bekannte Münz-/Titelzuordnungen zu behalten.
7. **Checkliste vor dem ersten Upload:** SD-Karte gesichert → Box im selben WLAN/Netzwerk → Münze von der Box genommen → Zielmünze und Dateien korrekt → **Auf Münze übertragen**.

## Wichtige Hinweise

- **Münze vor dem Übertragen von der Box nehmen.** Der rote Hinweis erscheint im Bestätigungsdialog.
- Die Reihenfolge ergibt sich **alphabetisch nach Dateiname**. Dateien also z. B. `01 ...`, `02 ...` benennen oder nach dem Übertragen mit **↑ Hoch / ↓ Runter** verschieben.
- Die Box reagiert empfindlich auf Unterbrechungen beim Neuschreiben von `system/file_list.info` / `system/play_list.info`. Während Uploads/Löschvorgängen nicht ausschalten. Ein Hänger lässt sich meist offline über die SD-Karte beheben.
- **CMD 185 (SD-Dateien löschen)** kann bei Firmware `01.02.64` die WLAN-Einstellungen der Box zurücksetzen; ist standardmäßig aus.
- Einzelnes Löschen per CMD 197 ist ein Listen-Neuschreiben; die Box braucht danach evtl. einige Sekunden — geduldig warten.
- `C...`-Münzen und deren Ordner sind eigene Inhalte; vorinstallierte `S...`-Münzen werden nicht verändert.

## Datenschutz

- Keine Telemetrie, keine Cloud, keine Internetverbindung. Die App spricht nur per Bluetooth LE und lokalem TCP mit der Box.
- Keine MAC-Adresse, SSID, kein Passwort und keine persönlichen Pfade sind in App/Quellcode fest eingebaut.
- Das WLAN-Passwort wird nur im Speicher für CMD 182 verwendet und **nie gespeichert**.
- Lokale Daten liegen in `%APPDATA%\CoinTunesPC\`:
  - `cointunes_pc.json` — letzte Box-MAC, bekannte Münzordner, zuletzt verwendete Ordner (nur lokal)
  - `cointunes_pc.log` — lokales Diagnoseprotokoll
  - `track_names.json` — lokale SHA256-→-MP3-Dateinamen-Zuordnung
- Ordner löschen setzt die App zurück. Log-/Konfigurationsdateien nicht veröffentlichen.

## Aus Quellcode bauen

```bat
python -m pip install -r requirements.txt pyinstaller
python -m PyInstaller --noconfirm --onefile --windowed --name CoinTunesPC ^
  --collect-all cryptography --collect-submodules winrt app.py
```

Ausführen mit `python app.py`. Offline-Protokolltests: `python selftest.py`.

## Repository-Aufbau

- `app.py` — tkinter-GUI und Ablauf
- `ble_box.py` — BLE-Transport (bleak/WinRT), Pairing, Kommandos
- `protocol.py` — Protokoll/Krypto, `.chpt`-Verschlüsselung, Parser
- `tcp_pusher.py` — lokaler TCP-Upload zur Box
- `selftest.py` — Offline-Selbsttests
- `docs/How_to_open__Wie_öffnen.pdf` — Anleitung: Box öffnen & SD-Karte erreichen (DE/EN)
- `README.md` — englische Dokumentation
- `build_windows.bat` / `requirements.txt` — Build-Hilfen

## Fehlerbehebung

- **Box wird nicht gefunden:** Bluetooth am Handy aus, Box nicht mit anderem Gerät verbunden, im ☰-Menü **Scannen** starten.
- **Münzliste lädt nicht:** Box ist evtl. mit Listen-Neuschreiben beschäftigt; einige Minuten warten. Die App ergänzt auch die SD-Liste (CMD 171).
- **Upload: Verbindung wird abgelehnt:** WLAN-Status der Box im Einrichtungsfenster prüfen; PC muss im selben Netzwerk sein.
- **Box wirkt eingefroren:** kurz vom Strom trennen, warten, erneut versuchen; nicht mit Kommandos bombardieren.
- **SD-Liste lädt nicht / Dateien prüfen:** `system\file_list.info` und `system\play_list.info` dürfen nicht 0 Byte sein; ggf. Backup zurückspielen.

## Lizenz

MIT — siehe [LICENSE](LICENSE). `by Mors`, 2026.
