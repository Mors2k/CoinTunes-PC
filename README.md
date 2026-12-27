# CoinTunes PC (by Mors)

Windows desktop tool for **SpeakerBuddy** audio boxes (tested with firmware `01.02.64`).
It talks to the box directly over Bluetooth LE and Wi-Fi — no phone or original companion app is needed.

> Unofficial community project, not affiliated with Lidl or SpeakerBuddy. Use at your own risk and back up your SD card first.

## Features

- Direct BLE connection and pairing with the box (ECDH P-256 + ECDSA-SHA1 handshake)
- Automatic reconnect to the last used box (optional stored MAC)
- Shows the box's creative coins (`C...`) and lets you select a **target coin for new uploads**
- Encrypts MP3 files to `.chpt` and uploads them over local TCP (Wi-Fi)
- Single-track delete (registry only or including the SD file) and "empty coin"
- Reorder tracks in the playlist (up/down via CMD 186)
- Original track names where available:
  - local catalog mapping `SHA256(mp3).chpt` → original MP3 filename
  - decrypted titles from the original companion app (AES via box key/IV)
- Built-in setup screen (hamburger menu ☰):
  - Bluetooth connection (MAC, scan, connect, disconnect)
  - Change the box's Wi-Fi network (2.4 GHz scan, SSID/password)
- SD card file list (CMD 171) and merge into the coin list when the box's story list lags behind
- Progress bar with percentage overlay, local log file

## Requirements

- Windows 10/11 (64-bit)
- Bluetooth LE adapter (Windows Bluetooth on)
- The box must only be connected to one BLE central at a time — turn off Bluetooth on the phone / disconnect the original app while using CoinTunes PC.
- For uploads, the box and PC must be on the **same 2.4-GHz Wi-Fi / network**.
- Box firmware `01.02.64` is the tested version; other firmware versions may behave differently.

## Quick start

1. Download `CoinTunesPC-v1.3.0-win64.zip` from the **Releases** page and extract it.
2. Turn the box on and turn Bluetooth off on your phone.
3. Run `CoinTunesPC.exe`. Windows SmartScreen may warn because the exe is not code-signed:
   *More information → Run anyway*.
4. On first start the **Einrichtung (Bluetooth & WLAN)** window opens (also reachable via the ☰ menu):
   - Choose or enter the box's BLE MAC address (or scan for nearby devices) and click **Verbinden**.
   - Optionally configure the box's 2.4 GHz Wi-Fi under **WLAN der Box ändern**.
5. In the main window:
   - Click **Münzliste aktualisieren** to load the coins and track list.
   - Select a coin / target coin.
   - Click **Dateien zum Übertragen auswählen** and pick the MP3 files.
   - **Important:** take the coin **off** the box before uploading! The box needs no coin to register a title; leaving it on causes playback after each track and can freeze the box.
   - Click **Auf Münze übertragen** and confirm the dialog.

## Important usage notes

- **Remove the coin from the box before transferring.** The red confirmation dialog reminds you.
- Track order is determined by **filename sorted alphabetically**. Name files e.g. `01 ...`, `02 ...` or reorder afterwards with **↑ Hoch / ↓ Runter**.
- The box is sensitive to interruptions while rewriting `system/file_list.info` / `system/play_list.info`. Do not power it off during uploads or registry changes. A wedge can usually be repaired offline from the SD card.
- **CMD 185 (delete SD files)** may reset the box's Wi-Fi settings on firmware `01.02.64`; it is off by default.
- Deleting a track via CMD 197 is a registry rewrite; the box may take some seconds to answer again afterwards — wait patiently.
- The `C...` coins and their folders are user-created content; preinstalled `S...` coins are never modified by this app.

## Privacy

- No telemetry, no cloud service, no internet connection. The app only talks to the box over Bluetooth LE and local TCP.
- No MAC address, SSID, password or personal path is embedded in the app/source.
- The Wi-Fi password is used only in memory to send CMD 182 and is **never saved**.
- Your local data lives in `%APPDATA%\CoinTunesPC\`:
  - `cointunes_pc.json` — last box MAC, known coin folders, last used folders (local only)
  - `cointunes_pc.log` — local diagnostic log
  - `track_names.json` — local SHA256 → MP3 filename mapping
- Delete that folder to reset the app. Do not publish your log/config files when reporting issues.

## Build from source

```bat
python -m pip install -r requirements.txt pyinstaller
python -m PyInstaller --noconfirm --onefile --windowed --name CoinTunesPC ^
  --collect-all cryptography --collect-submodules winrt app.py
```

Run from source with `python app.py`. Offline protocol tests: `python selftest.py`.

## Repository layout

- `app.py` — tkinter GUI and workflow
- `ble_box.py` — BLE transport (bleak/WinRT), pairing handshake, commands
- `protocol.py` — protocol/crypto helpers, `.chpt` encryption, parsers
- `tcp_pusher.py` — local TCP upload to the box
- `selftest.py` — offline self-tests
- `build_windows.bat` / `requirements.txt` — build helper

## Troubleshooting

- **Box not found:** turn off phone Bluetooth, make sure the box isn't connected to another device, start **Scannen** in the ☰ menu.
- **Coin list doesn't load:** the box may be busy rewriting its lists; wait a few minutes. The app also merges the SD list (CMD 171).
- **Upload connection refused:** check the box's Wi-Fi status in the setup window and that the PC is in the same network.
- **Box seems frozen:** power-cycle it, wait, and retry; do not spam commands.

## License

MIT — see [LICENSE](LICENSE). `by Mors`, 2026.
