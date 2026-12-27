"""CoinTunes PC – TCP file push to the box (port 60000 + last IP octet). Mirrors TcpPusher.java."""
from __future__ import annotations

import socket
import time
from typing import Callable, Optional

from protocol import (REPLY_LENGTH, RTYPE_ACCEPT, RTYPE_CONTINUE, RTYPE_EXIST, RTYPE_FINISH_ALL,
                      RTYPE_FINISH_ONE, RTYPE_NOSD, RTYPE_REFUSE, build_request, reply_pos, reply_type)

STREAM_STALL_MS = 15000
MAX_BYTES_PER_SEC = 450 * 1024


class ConnectFailed(IOError):
    """TCP connect failed (refused/timeout): nothing was sent, retry / re-announce is safe."""


class DeviceReply(IOError):
    """The box answered, but refused or reported an error."""


def is_valid_ipv4_literal(ip: str) -> bool:
    if not ip or not isinstance(ip, str):
        return False
    parts = ip.strip().split(".")
    if len(parts) != 4:
        return False
    for p in parts:
        if not p or len(p) > 3 or not all("0" <= ch <= "9" for ch in p):
            return False
        if int(p) > 255:
            return False
    return True


def is_valid_box_ip(ip: str) -> bool:
    if not is_valid_ipv4_literal(ip):
        return False
    a, b = (int(x) for x in ip.strip().split(".")[:2])
    if a in (0, 127) or a >= 224:
        return False
    if a == 169 and b == 254:
        return False
    return True


def _timing(t0, t_conn, t_acc1, t_acc2, t_start, t_end, t_finish, sent) -> str:
    def ms(t):
        return "–" if not t else f"{int((t - t0) * 1000)} ms"
    sb = ["; Zeit: Verbindung ", ms(t_conn), ", ACCEPT1 ", ms(t_acc1), ", ACCEPT2 ", ms(t_acc2)]
    if t_start and t_end and t_end >= t_start:
        ms_send = max(1, int((t_end - t_start) * 1000))
        sb.append(f", Senden {ms_send} ms für {sent} B ({sent / 1024.0 / (ms_send / 1000.0):.1f} KB/s)")
        if t_finish:
            sb.append(f", Warten auf FINISH {int((t_finish - t_end) * 1000)} ms")
    return "".join(sb)


def _read_fully(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise IOError(f"Verbindung vom Geraet geschlossen ({len(buf)}/{n} Bytes)")
        buf += chunk
    return bytes(buf)


def push(ip: str, chpt: bytes, file_name: str, folder: str, user_name: str,
         progress_cb: Optional[Callable[[int, int], None]] = None,
         cancel_cb: Optional[Callable[[], bool]] = None) -> dict:
    """Returns {'kind': 'FINISH'|'EXIST', 'detail': str}. Raises ConnectFailed / DeviceReply / IOError."""
    if not is_valid_ipv4_literal(ip):
        raise ConnectFailed(f"Ungueltige IP: {ip}")
    ip_l = ip.strip()
    port = 60000 + int(ip_l.rsplit(".", 1)[1])

    t0 = time.time()
    t_conn = t_acc1 = t_acc2 = t_start = t_end = t_finish = 0.0
    sent_total = 0
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 256 * 1024)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 64 * 1024)
        except OSError:
            pass
        sock.settimeout(8.0)
        try:
            sock.connect((ip_l, port))
        except OSError as ce:
            raise ConnectFailed(f"TCP-Verbindung zu {ip_l}:{port} fehlgeschlagen ({ce})")
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        t_conn = time.time()
        sock.settimeout(30.0)
        total = len(chpt)
        file_start = 0
        accepted_once = False
        streamed = False

        def send_request(size: int, all_size: int):
            sock.sendall(build_request(user_name, folder, file_name, size, 0, 1, all_size))

        send_request(total, total)
        while True:
            if streamed:
                sock.settimeout(120.0)
            rep = _read_fully(sock, REPLY_LENGTH)
            now = time.time()
            rtype = reply_type(rep)
            pos = reply_pos(rep)
            if rtype == RTYPE_ACCEPT:
                if not accepted_once:
                    accepted_once = True
                    t_acc1 = now
                    send_request(total - file_start, total)
                elif not streamed:
                    if t_acc2 == 0:
                        t_acc2 = now
                    time.sleep(0.5)
                    t_start = time.time()
                    sent_total = _stream(sock, chpt, file_start, total, progress_cb, cancel_cb)
                    t_end = time.time()
                    streamed = True
            elif rtype == RTYPE_CONTINUE:
                file_start = pos if 0 < pos < total else 0
                if not accepted_once:
                    accepted_once = True
                    t_acc1 = now
                    send_request(total - file_start, total)
                else:
                    time.sleep(0.5)
                    t_start = time.time()
                    sent_total = _stream(sock, chpt, file_start, total, progress_cb, cancel_cb)
                    t_end = time.time()
                    streamed = True
            elif rtype in (RTYPE_FINISH_ALL, RTYPE_FINISH_ONE):
                if not streamed:
                    raise DeviceReply("Geraet meldet FINISH, bevor Daten gesendet wurden")
                t_finish = now
                return {"kind": "FINISH",
                        "detail": f"vom Geraet bestaetigt (Typ {rtype})" + _timing(t0, t_conn, t_acc1, t_acc2, t_start, t_end, t_finish, sent_total)}
            elif rtype == RTYPE_EXIST:
                return {"kind": "EXIST",
                        "detail": "Datei war bereits vorhanden - vom Geraet neu registriert" + _timing(t0, t_conn, t_acc1, t_acc2, t_start, t_end, now, sent_total)}
            elif rtype == RTYPE_REFUSE:
                raise DeviceReply("Geraet hat die Uebertragung abgelehnt (REFUSE)" + _timing(t0, t_conn, t_acc1, t_acc2, t_start, t_end, 0, sent_total))
            elif rtype == RTYPE_NOSD:
                raise DeviceReply("Geraet meldet: keine SD-Karte (NOSD)")
            else:
                raise DeviceReply(f"Unerwartete Antwort des Geraets (Typ {rtype})")
    except (ConnectFailed, DeviceReply):
        raise
    except TimeoutError:
        if t_start and not t_end:
            raise IOError(f"Datenübertragung hängt seit {STREAM_STALL_MS // 1000} s ohne Fortschritt (Box-WLAN eingefroren?)"
                          + _timing(t0, t_conn, t_acc1, t_acc2, t_start, t_end, 0, sent_total))
        raise IOError("Zeitüberschreitung beim Warten auf die Box" + _timing(t0, t_conn, t_acc1, t_acc2, t_start, t_end, 0, sent_total))
    except OSError as e:
        raise IOError(str(e) + _timing(t0, t_conn, t_acc1, t_acc2, t_start, t_end, 0, sent_total))
    finally:
        try:
            sock.close()
        except OSError:
            pass


def _stream(sock: socket.socket, data: bytes, start: int, total: int,
            cb: Optional[Callable[[int, int], None]], cancel_cb: Optional[Callable[[], bool]]) -> int:
    pos = max(0, start)
    t_begin_ns = time.monotonic_ns()
    sock.settimeout(STREAM_STALL_MS / 1000.0)
    chunk = 6144
    while pos < total:
        if cancel_cb is not None and cancel_cb():
            raise IOError("vom Benutzer abgebrochen")
        n = min(chunk, total - pos)
        sock.sendall(data[pos:pos + n])
        pos += n
        if cb is not None:
            cb(pos, total)
        if MAX_BYTES_PER_SEC > 0:
            expected_s = (pos - start) / float(MAX_BYTES_PER_SEC)
            elapsed_s = (time.monotonic_ns() - t_begin_ns) / 1e9
            if expected_s > elapsed_s:
                time.sleep(min(0.04, expected_s - elapsed_s))
    if cb is not None:
        cb(total, total)
    return total - start
