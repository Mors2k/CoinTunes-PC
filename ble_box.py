"""CoinTunes PC – BLE link to the SpeakerBuddy box (bleak / WinRT backend). Mirrors BleakBox.java."""
from __future__ import annotations

import asyncio
import threading
import time
from collections import deque

from bleak import BleakClient, BleakScanner
from bleak.backends.device import BLEDevice

import protocol as P


class Response:
    __slots__ = ("cmd", "content")

    def __init__(self, cmd: int, content: bytes):
        self.cmd = cmd
        self.content = content


class _SyntheticScanDetails:
    """Bleak's WinRT backend only needs `details.scan.bluetooth_address` to connect by address.
    This lets us connect to a known/paired box WITHOUT scanning (it does not advertise while connected)."""
    def __init__(self, address_int: int):
        self.bluetooth_address = address_int


class _SyntheticDetails:
    def __init__(self, address_int: int):
        self.scan = _SyntheticScanDetails(address_int)
        self.adv = None


def make_direct_device(mac: str) -> BLEDevice:
    address_int = int(mac.replace(":", "").replace("-", ""), 16)
    return BLEDevice(mac.upper(), "Box", _SyntheticDetails(address_int))


def try_enable_bluetooth() -> bool:
    """Best effort: switch the Windows Bluetooth radio on via WinRT."""
    try:
        from winrt.windows.devices.radios import Radio, RadioKind, RadioAccessStatus, RadioState
    except Exception:
        return False
    try:
        loop = asyncio.new_event_loop()
        try:
            radios = loop.run_until_complete(Radio.get_radios_async())
            for r in radios:
                if r.kind == RadioKind.BLUETOOTH:
                    if r.state == RadioState.ON:
                        return True
                    acc = loop.run_until_complete(Radio.request_access_async())
                    if acc == RadioAccessStatus.ALLOWED:
                        loop.run_until_complete(r.set_state_async(RadioState.ON))
                        return True
        finally:
            loop.close()
    except Exception:
        return False
    return False


def _has_our_service(client) -> bool:
    try:
        for s in client.services:
            if str(s.uuid).lower() == P.UUID_SERVICE.lower():
                return any(str(ch.uuid).lower() == P.UUID_NOTIFY.lower() for ch in s.characteristics)
    except Exception:
        return False
    return False


class BleBox:
    def __init__(self, log_cb=None, state_cb=None, placed_cb=None, wifi_cb=None):
        self.log_cb = log_cb or (lambda s: None)
        self.state_cb = state_cb or (lambda text, ready: None)
        self.placed_cb = placed_cb or (lambda coin, folder: None)
        self.wifi_cb = wifi_cb or (lambda state, ssid: None)
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run_loop, name="ble-loop", daemon=True)
        self._thread.start()

        self._client = None
        self._mac = None
        self.auto_reconnect = False
        self._closing = False
        self.ready = False
        self.phase = "IDLE"
        self.max_frame = 20
        self.mtu = 23
        self._is_on_sc = False
        self._sk = None
        self._kp = None
        self._dev_pub = None
        self._dev_sig = None
        self._rx = P.Reassembler()
        self._waiters = {}
        self._write_lock = asyncio.Lock()
        self._connect_lock = asyncio.Lock()
        self._reconnect_task = None
        self._reconnect_attempt = 0
        self._ev_dev_sig = None
        self._ev_app_ok = None
        self._ready_evt = threading.Event()

        self.last_placed_coin = None
        self.last_placed_folder = None
        self.last_placed_sections = []
        self.last_story_push_coin = None
        self.story_push_seq = 0
        self.box_wifi_state = -1
        self.box_wifi_ssid = None

    # ------------------------------------------------------------------ loop plumbing
    def _run_loop(self):
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def _submit(self, coro, timeout=None):
        fut = asyncio.run_coroutine_threadsafe(coro, self.loop)
        return fut.result(timeout)

    def log(self, s: str):
        try:
            self.log_cb(s)
        except Exception:
            pass

    def _set_ready(self, ready: bool, text: str, phase: str):
        self.ready = ready
        self.phase = phase
        if ready:
            self._ready_evt.set()
        else:
            self._ready_evt.clear()
        try:
            self.state_cb(text, ready)
        except Exception:
            pass

    def wait_ready(self, timeout_s: float) -> bool:
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            if self._ready_evt.wait(min(0.5, max(0.01, deadline - time.time()))):
                return True
        return False

    # ------------------------------------------------------------------ scan
    async def _scan_async(self, timeout: float):
        async def _run():
            seen = {}
            def cb(dev, adv):
                name = dev.name or (getattr(adv, "local_name", None) or "")
                seen[dev.address] = {"address": dev.address, "name": name or "",
                                     "rssi": adv.rssi if adv else -127, "device": dev}
            scanner = BleakScanner(detection_callback=cb)
            await scanner.start()
            try:
                await asyncio.sleep(timeout)
            finally:
                try:
                    await scanner.stop()
                except Exception:
                    pass
            return seen
        try:
            seen = await _run()
        except Exception as e:
            if "powered" in str(e).lower() or "radio" in str(e).lower():
                self.log("Bluetooth ist ausgeschaltet – versuche es einzuschalten …")
                if await asyncio.to_thread(try_enable_bluetooth):
                    await asyncio.sleep(2.0)
                    seen = await _run()
                else:
                    raise
            else:
                raise
        out = list(seen.values())
        out.sort(key=lambda d: -d["rssi"])
        return out

    def scan(self, timeout: float = 8.0, wait: float = 25.0):
        return self._submit(self._scan_async(timeout), timeout=wait)

    # ------------------------------------------------------------------ connect / reconnect
    def connect(self, mac: str):
        """Blocking: connect + handshake. On failure, logs and starts ONE background reconnect loop (auto)."""
        self._mac = mac.upper()
        self.auto_reconnect = True
        self._closing = False
        self._submit(self._connect_initial(), timeout=60)

    async def _connect_initial(self):
        self._cancel_reconnect()
        async with self._connect_lock:
            try:
                await self._connect_flow(self._mac)
            except Exception as e:
                self.log(f"Verbindung fehlgeschlagen: {e}")
                self._set_ready(False, f"Nicht verbunden: {e}", "IDLE")
                self._start_reconnect()
                raise

    def disconnect(self):
        self.auto_reconnect = False
        self._mac = None
        try:
            self._submit(self._disconnect_async(), timeout=10)
        except Exception:
            pass

    def shutdown(self):
        self.auto_reconnect = False
        self._closing = True
        try:
            self._submit(self._disconnect_async(), timeout=5)
        except Exception:
            pass
        try:
            self.loop.call_soon_threadsafe(self.loop.stop)
        except Exception:
            pass

    def _cancel_reconnect(self):
        t = self._reconnect_task
        self._reconnect_task = None
        if t is not None and not t.done():
            t.cancel()

    def _start_reconnect(self):
        if not self.auto_reconnect or not self._mac or self._closing:
            return
        t = self._reconnect_task
        if t is not None and not t.done():
            return
        self._reconnect_task = self.loop.create_task(self._reconnect_loop())

    async def _reconnect_loop(self):
        attempt = 0
        try:
            while self.auto_reconnect and self._mac and not self._closing:
                attempt += 1
                await asyncio.sleep(min(1.5 * (1 if attempt < 3 else 2), 5.0))
                if not self.auto_reconnect or self._closing:
                    return
                async with self._connect_lock:
                    if self._client is not None and self.ready:
                        return
                    try:
                        await self._connect_flow(self._mac)
                        self.log("Wiederverbunden.")
                        return
                    except Exception as e:
                        if attempt <= 3 or attempt % 5 == 0:
                            self.log(f"Wiederverbindung fehlgeschlagen (Versuch {attempt}): {e}")
        finally:
            if self._reconnect_task is asyncio.current_task():
                self._reconnect_task = None

    async def _disconnect_async(self):
        self._cancel_reconnect()
        c = self._client
        self._client = None          # disconnect callback of this client will be ignored
        self._fail_waiters("Verbindung getrennt")
        if c is not None:
            try:
                await c.disconnect()
            except Exception:
                pass
        self._is_on_sc = False
        self._rx.reset()
        self._set_ready(False, "Nicht verbunden", "IDLE")

    def _on_disconnected(self, client):
        if client is not self._client:
            return                    # intentional disconnect or stale client
        self._client = None
        self.log("GATT getrennt")
        self._is_on_sc = False
        self._rx.reset()
        self._fail_waiters("Verbindung getrennt")
        self._set_ready(False, "Getrennt – verbinde neu …", "IDLE")
        self._start_reconnect()

    async def _scan_device_async(self, mac: str, timeout: float = 6.0):
        found = {}
        def cb(dev, adv):
            if dev.address.upper() == mac.upper():
                found["dev"] = dev
        scanner = BleakScanner(detection_callback=cb)
        try:
            await scanner.start()
            await asyncio.sleep(timeout)
        except Exception:
            pass
        finally:
            try:
                await scanner.stop()
            except Exception:
                pass
        return found.get("dev")

    async def _open_client(self, mac: str):
        """Connect by synthetic direct address first (works even when a paired box does not advertise);
        if that yields no FFFF/FF02 services, fall back to a real BLE scan + connect."""
        errors = []
        for use_scan in (False, True):
            if use_scan:
                dev = await self._scan_device_async(mac, 6.0)
                if dev is None:
                    errors.append("Scan: Gerät nicht gefunden")
                    continue
            else:
                dev = make_direct_device(mac)
            client = BleakClient(dev, disconnected_callback=self._on_disconnected, timeout=20.0)
            try:
                await client.connect()
            except Exception as e:
                errors.append(f"{'Scan' if use_scan else 'Direkt'}: {e}")
                try:
                    await client.disconnect()
                except Exception:
                    pass
                continue
            deadline = time.time() + 4.0
            while time.time() < deadline and not _has_our_service(client):
                await asyncio.sleep(0.2)
            if _has_our_service(client):
                if use_scan:
                    self.log("Verbindung über Bluetooth-Suche aufgebaut.")
                return client
            svc_list = []
            try:
                svc_list = [str(s.uuid) for s in client.services]
            except Exception:
                pass
            errors.append(f"{'Scan' if use_scan else 'Direkt'}: Dienste unvollständig (FFFF/FF02 fehlt; gesehen: {svc_list})")
            try:
                await client.disconnect()
            except Exception:
                pass
        raise IOError(errors[-1] if errors else "GATT-Verbindung fehlgeschlagen")

    async def _connect_flow(self, mac: str):
        # close a previous client quietly (no reconnect callback)
        old = self._client
        self._client = None
        if old is not None:
            try:
                await old.disconnect()
            except Exception:
                pass
        self._set_ready(False, f"Verbinde mit {mac} …", "CONNECTING")
        try:
            client = await self._open_client(mac)
        except Exception as e:
            self.log(f"Verbindungsaufbau fehlgeschlagen: {e}")
            self._set_ready(False, f"Nicht verbunden: {e}", "IDLE")
            raise IOError(f"GATT-Verbindung fehlgeschlagen: {e}")
        self._client = client
        try:
            # Windows negotiates the ATT MTU shortly AFTER the connection is up (measured: 23 at t+0.7 s, 247 at t+1.0 s).
            # Wait for the real MTU before continuing – post-pair frames MUST be 230 B; the box ignores 20 B frames after pairing.
            deadline = time.time() + 6.0
            while time.time() < deadline:
                try:
                    self.mtu = int(getattr(client, "mtu_size", 23) or 23)
                except Exception:
                    self.mtu = 23
                if self.mtu > 23:
                    break
                await asyncio.sleep(0.15)
            self.log(f"GATT verbunden – MTU {self.mtu}")
            self._rx.reset()
            self._is_on_sc = False
            self.max_frame = 20
            await client.start_notify(P.UUID_NOTIFY, self._on_notify)
        except Exception as e:
            self.log(f"Verbindungsaufbau fehlgeschlagen: {e}")
            if self._client is client:
                self._client = None
            try:
                await client.disconnect()
            except Exception:
                pass
            self._set_ready(False, f"Nicht verbunden: {e}", "IDLE")
            raise
        self._set_ready(False, "Verbunden – Pairing (Handshake) …", "HANDSHAKE")
        try:
            await self._handshake()
        except Exception as e:
            self.log(f"Handshake fehlgeschlagen: {e}")
            if self._client is client:
                self._client = None
            try:
                await client.disconnect()
            except Exception:
                pass
            self._set_ready(False, f"Nicht verbunden: {e}", "IDLE")
            raise
        # post-pair frames: the box expects 230-byte frames (the phone app's size). It needs ATT MTU >= 233.
        deadline = time.time() + 8.0
        while time.time() < deadline:
            try:
                self.mtu = int(getattr(client, "mtu_size", self.mtu) or self.mtu)
            except Exception:
                pass
            if self.mtu >= 233:
                break
            await asyncio.sleep(0.15)
        if self.mtu < 233:
            msg = f"MTU nur {self.mtu} (mindestens 233 fuer 230-B-Frames noetig)"
            self.log(f"Verbindungsaufbau fehlgeschlagen: {msg}")
            if self._client is client:
                self._client = None
            try:
                await client.disconnect()
            except Exception:
                pass
            self._set_ready(False, f"Nicht verbunden: {msg}", "IDLE")
            raise IOError(msg)
        self.max_frame = min(230, self.mtu - 3)
        self._set_ready(True, f"Verbunden & verschluesselt: {mac}", "READY")

    # ------------------------------------------------------------------ handshake
    async def _handshake(self):
        self._kp = P.generate_ec_key()
        app_pub = P.app_public_bytes(self._kp)
        self._dev_pub = None
        self._dev_sig = None
        self._sk = None
        self._ev_dev_sig = asyncio.Event()
        self._ev_app_ok = asyncio.Event()
        self.log(f"Handshake: sende COMMIT_PUBLIC_KEY (161), App-Pubkey ({len(app_pub)} B)")
        await self._send_message(P.CMD_COMMIT_PUBLIC_KEY, app_pub)
        try:
            await asyncio.wait_for(self._ev_dev_sig.wait(), 12.0)
        except asyncio.TimeoutError:
            raise IOError("Handshake-Timeout (keine Antwort der Box)")
        dev_pub = self._dev_pub
        sig = self._dev_sig
        if dev_pub is None or sig is None:
            raise IOError("Handshake unvollstaendig (Box-Pubkey/Signatur fehlt)")
        try:
            dev_key = P.device_public_key(dev_pub)
            ok = P.verify_ecdsa_sha1(dev_pub, sig, dev_key)
        except Exception as e:
            ok = False
            self.log(f"Handshake: Schluessel/Signatur unlesbar: {e}")
        self.log(f"Handshake: Geraetesignatur {'gueltig' if ok else 'UNGUELTIG'} (SHA1={P.to_hex(P.sha1(dev_pub))})")
        if not ok:
            raise IOError("Signatur der Box ungueltig")
        await self._send_message(P.CMD_CHECK_SIGN_IS_SUCCESS, b"\x01")
        self._sk = P.ecdh(self._kp, dev_key)
        app_sig = P.sign_ecdsa_sha1(app_pub, self._kp)
        self.log(f"Handshake: sende SIGN_THE_KEY (163), Signatur ({len(app_sig)} B)")
        await self._send_message(P.CMD_SIGN_THE_KEY, app_sig)
        try:
            await asyncio.wait_for(self._ev_app_ok.wait(), 12.0)
        except asyncio.TimeoutError:
            raise IOError("Keine Pairing-Bestaetigung der Box")
        self._is_on_sc = True
        self.log("Verschluesselte Verbindung aktiv.")

    # ------------------------------------------------------------------ notify / RX
    def _on_notify(self, sender, data: bytearray):
        try:
            payload = self._rx.add(bytes(data))
            if payload is not None:
                self._handle_payload(payload)
        except Exception as e:
            self.log(f"RX-Fehler: {e}")

    def _handle_payload(self, payload: bytes):
        if self._is_on_sc:
            try:
                payload = P.aes_decrypt_zero_iv(payload, self._sk)
            except Exception as e:
                self.log(f"RX: Entschluesselung fehlgeschlagen ({len(payload)} B): {e}")
                return
        if not payload:
            return
        cmd = payload[0]
        content = payload[1:]
        if cmd not in (P.CMD_RES_DEVICE_PUBLIC_KEY, P.CMD_RES_DEVICE_SIGN_THE_KEY):
            self.log(f"RX cmd {cmd} ({len(content)} B)")
        if self.phase == "HANDSHAKE":
            if cmd == P.CMD_RES_DEVICE_PUBLIC_KEY:
                self._dev_pub = content
                self.log(f"RX cmd 1: Geraete-Pubkey ({len(content)} B)")
                return
            if cmd == P.CMD_RES_DEVICE_SIGN_THE_KEY:
                self._dev_sig = content
                self.log(f"RX cmd 2: Signatur ({len(content)} B)")
                if self._ev_dev_sig is not None:
                    self._ev_dev_sig.set()
                return
            if cmd == P.CMD_RES_APP_SIGN_IS_OK:
                ok = len(content) > 0 and content[0] == 1
                self.log(f"Handshake: Box prueft App-Signatur -> {'OK' if ok else 'ABGELEHNT'} ({P.to_hex(content)})")
                if ok and self._ev_app_ok is not None:
                    self._ev_app_ok.set()
                else:
                    self._fail_waiters("Signatur abgelehnt")
                return
        if cmd == P.CMD_RES_NFC_ID_INFO:
            nid = P.clean_nfc_id(content.decode("ascii", errors="replace"))
            self.log(f"RX cmd 7 NFCID={nid}")
            if nid:
                self._call_placed(nid, None)
        elif cmd in (P.CMD_RES_PLAYING_STATE_AND_INFO, P.CMD_RES_PLAYING_STATE_AND_INFO_OLD):
            pc = P.parse_playing_info(content)
            extra = f" [Titel {pc.section_num}, Zustand {pc.play_state}]" if pc else ""
            self.log(f"RX cmd {cmd} Münze={pc.nfc_id if pc else '?'} Ordner={'-' if (not pc or not pc.folder) else pc.folder}{extra}")
            if pc is not None:
                self.last_story_push_coin = pc.nfc_id
                self.story_push_seq += 1
                if pc.section_indices:
                    self.last_placed_sections = list(pc.section_indices)
                self._call_placed(pc.nfc_id, pc.folder or None)
        elif cmd in (P.CMD_RES_WIFI_CONNECT_STATE, P.CMD_RES_WIFI_CONNECT_STATE_ZHUDONG):
            if content:
                code = content[0]
                ssid = content[1:].decode("utf-8", errors="replace").strip()
                self.box_wifi_state = code
                if ssid:
                    self.box_wifi_ssid = ssid
                self.log(f'RX cmd {cmd} WLAN-Status={code} ({P.wifi_state_text(code)}) SSID="{ssid}"')
                try:
                    self.wifi_cb(code, ssid)
                except Exception:
                    pass
        elif cmd in (14, 6, 12, 21):
            self.log(f"RX cmd {cmd} Inhalt: {P.to_hex(content)}")
        self._complete_waiters(cmd, content)

    def _call_placed(self, coin, folder):
        self.last_placed_coin = coin
        self.last_placed_folder = folder
        try:
            self.placed_cb(coin, folder)
        except Exception:
            pass

    # ------------------------------------------------------------------ TX
    async def _send_message(self, cmd: int, content: bytes):
        if self._client is None:
            raise IOError("Nicht mit der Box verbunden")
        plain = bytes([cmd & 0xFF]) + content
        wire = P.aes_encrypt_zero_iv(plain, self._sk) if self._is_on_sc else plain
        frames = P.encode_frames(wire, self.max_frame)
        self.log(f"TX cmd {cmd} ({len(plain)} B{', ' + str(len(wire)) + ' B verschluesselt' if self._is_on_sc else ''}, "
                 f"{len(frames)} Frame{'s' if len(frames) != 1 else ''} x {self.max_frame} B)")
        async with self._write_lock:
            for fr in frames:
                if self._client is None:
                    raise IOError("Nicht mit der Box verbunden")
                last = None
                for _attempt in range(4):
                    try:
                        await asyncio.wait_for(self._client.write_gatt_char(P.UUID_WRITE, fr, response=True), 8.0)
                        last = None
                        break
                    except Exception as e:
                        last = e
                        if self._client is None:
                            break
                        await asyncio.sleep(0.12)
                if last is not None:
                    raise IOError(f"GATT-Schreiben fehlgeschlagen: {last}")
                await asyncio.sleep(0.02)

    # ------------------------------------------------------------------ waiters / requests
    def _add_waiter(self, cmd: int, fut):
        self._waiters.setdefault(cmd, deque()).append(fut)

    def _remove_waiter(self, cmd: int, fut) -> bool:
        q = self._waiters.get(cmd)
        if not q:
            return False
        try:
            q.remove(fut)
            return True
        except ValueError:
            return False

    def _complete_waiters(self, cmd: int, content: bytes):
        q = self._waiters.get(cmd)
        if not q and cmd in (P.CMD_RES_STORY_LIST_EMPTY, P.CMD_RES_STORY_LIST_NULL):
            q = self._waiters.get(P.CMD_RES_STORY_LIST)
        if not q and cmd == P.CMD_RES_PLAYING_STATE_AND_INFO_OLD:
            q = self._waiters.get(P.CMD_RES_PLAYING_STATE_AND_INFO)
        if not q and cmd == P.CMD_RES_WIFI_CONNECT_STATE:
            q = self._waiters.get(P.CMD_RES_WIFI_CONNECT_STATE_ZHUDONG)
        if not q and cmd == P.CMD_DELETE_MULTIPLE_COINS_AND_CHAPTERS:
            q = self._waiters.get(P.CMD_RES_DELETE_MULTIPLE_COINS)
        if not q:
            return
        fut = q.popleft()
        if not fut.done():
            fut.set_result(Response(cmd, content))

    def _fail_waiters(self, msg: str):
        for q in list(self._waiters.values()):
            while q:
                fut = q.popleft()
                if not fut.done():
                    fut.set_exception(IOError(msg))

    async def _request_async(self, cmd: int, content: bytes, expect_cmd: int, timeout_ms: int, tx_timeout: float = 20.0):
        if not self.ready or self._client is None:
            raise IOError("Nicht mit der Box verbunden")
        fut = self.loop.create_future()
        self._add_waiter(expect_cmd, fut)
        try:
            await asyncio.wait_for(self._send_message(cmd, content), tx_timeout)
            return await asyncio.wait_for(fut, timeout_ms / 1000.0)
        except asyncio.TimeoutError:
            self._remove_waiter(expect_cmd, fut)
            raise IOError(f"keine Antwort (cmd {expect_cmd})")
        except Exception:
            self._remove_waiter(expect_cmd, fut)
            raise

    def request(self, cmd: int, content: bytes, expect_cmd: int, timeout_ms: int, tx_timeout: float = 20.0) -> Response:
        if not self.ready or self._client is None:
            raise IOError("Nicht mit der Box verbunden")
        fut = asyncio.run_coroutine_threadsafe(self._request_async(cmd, content, expect_cmd, timeout_ms, tx_timeout), self.loop)
        try:
            return fut.result(timeout=timeout_ms / 1000.0 + tx_timeout + 2.0)
        except asyncio.TimeoutError:
            fut.cancel()
            raise IOError(f"keine Antwort (cmd {expect_cmd})")

    # ------------------------------------------------------------------ high level commands
    def get_story_list(self, timeout_ms: int = 6000) -> Response:
        return self.request(P.CMD_GET_STORY_LIST_INFO, b"", P.CMD_RES_STORY_LIST, timeout_ms)

    def query_placed_coin(self, timeout_ms: int = 2500) -> Response:
        return self.request(P.CMD_GET_PLAYING_STATE_AND_INFO, b"", P.CMD_RES_PLAYING_STATE_AND_INFO, timeout_ms)

    def send_announce(self, payload: bytes, timeout_ms: int = 3000) -> Response:
        return self.request(P.CMD_SEND_DEVICE_SOUND_FILE_INFO, payload, P.CMD_RES_ANNOUNCE, timeout_ms)

    def request_ip(self, timeout_ms: int = 4000) -> Response:
        return self.request(P.CMD_WIFI_IP_ADDRESS_INFO, b"", P.CMD_RES_WIFI_IP, timeout_ms)

    def request_file_key(self, timeout_ms: int = 4000) -> Response:
        return self.request(P.CMD_GET_SEND_SOUND_FILE_INFO, b"", P.CMD_RES_GET_SEND_SOUND_FILE_KEY, timeout_ms)

    def query_wifi_state(self, timeout_ms: int = 1500) -> Response:
        return self.request(P.CMD_GET_WIFI_CONNECT_STATE, b"", P.CMD_RES_WIFI_CONNECT_STATE_ZHUDONG, timeout_ms)

    def get_file_list(self, timeout_ms: int = 9000) -> Response:
        return self.request(P.CMD_GET_PLAY_LIST, b"", P.CMD_RES_DEVICE_FILE_LIST, timeout_ms)

    def scan_wifi_list(self, timeout_ms: int = 6000) -> Response:
        return self.request(P.CMD_WIFI_LIST_INFO, b"", P.CMD_RES_WIFI_LIST_INFO, timeout_ms)

    def connect_wifi(self, ssid: str, password: str, timeout_ms: int = 4000) -> Response:
        """CMD 182 – asks the box to connect to a 2.4 GHz WiFi. Payload = "ssid/password" UTF-8; reply cmd 15/191."""
        return self.request(P.CMD_WIFI_CONNECT_INFO, (ssid + "/" + password).encode("utf-8"),
                            P.CMD_RES_WIFI_CONNECT_STATE_ZHUDONG, timeout_ms)

    def change_section_sequence(self, folder_title: str, old_index: int, new_index: int, timeout_ms: int = 9000) -> Response:
        """CMD 186 – move a track (old section number -> new section number) inside a creative story.
        Payload = [old, new] + encrypted title/folder string (coin.folder, as reported in the story list)."""
        payload = bytes([old_index & 0xFF, new_index & 0xFF]) + folder_title.encode("ascii")
        return self.request(186, payload, P.CMD_RES_CHANGE_SECTION_SEQUENCE, timeout_ms)

    def delete_chapters(self, coin_id: str, position: int = 1, timeout_ms: int = 9000) -> Response:
        return self.request(P.CMD_DELETE_MULTIPLE_COINS_AND_CHAPTERS, P.build_delete_chapters(coin_id, position),
                            P.CMD_RES_DELETE_MULTIPLE_COINS, timeout_ms)

    def delete_files(self, concatenated_ids: str, timeout_ms: int = 12000) -> Response:
        return self.request(P.CMD_DELETE_FILE_STORY_INFO, concatenated_ids.encode("ascii"),
                            P.CMD_RES_DELETE_FILES, timeout_ms)
