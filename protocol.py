"""CoinTunes PC – protocol layer (pure Python, no GUI/BLE imports).

Implements the reverse-engineered SpeakerBuddy box protocol: BLE/AES framing, .chpt encryption,
MP3 duration parsing and story-list parsers. No network or personal data access here.
"""
from __future__ import annotations

import hashlib
import struct
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, padding as sympad
from cryptography.hazmat.primitives.asymmetric import ec, utils as asym_utils
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

# --------------------------------------------------------------------------------------------- commands
CMD_RES_DEVICE_PUBLIC_KEY = 1
CMD_RES_DEVICE_SIGN_THE_KEY = 2
CMD_RES_APP_SIGN_IS_OK = 3
CMD_RES_DEVICE_INFO = 4
CMD_RES_WIFI_LIST_INFO = 5
CMD_RES_NFC_ID_INFO = 7
CMD_RES_DEVICE_FILE_LIST = 8
CMD_RES_WIFI_IP = 11
CMD_RES_GET_SEND_SOUND_FILE_KEY = 16
CMD_RES_PLAYING_STATE_AND_INFO_OLD = 22
CMD_RES_STORY_LIST = 24
CMD_RES_DELETE_MULTIPLE_COINS = 174
CMD_RES_DELETE_FILES = 185
CMD_RES_CHANGE_SECTION_SEQUENCE = 186
CMD_RES_ANNOUNCE = 189
CMD_RES_WIFI_CONNECT_STATE = 15
CMD_RES_WIFI_CONNECT_STATE_ZHUDONG = 191
CMD_RES_PLAYING_STATE_AND_INFO = 192
CMD_RES_STORY_LIST_EMPTY = 255
CMD_RES_STORY_LIST_NULL = 0

CMD_COMMIT_PUBLIC_KEY = 161
CMD_CHECK_SIGN_IS_SUCCESS = 162
CMD_SIGN_THE_KEY = 163
CMD_GET_SEND_SOUND_FILE_INFO = 176
CMD_WIFI_IP_ADDRESS_INFO = 183
CMD_DELETE_FILE_STORY_INFO = 185
CMD_SEND_DEVICE_SOUND_FILE_INFO = 189
CMD_DELETE_MULTIPLE_COINS_AND_CHAPTERS = 197
CMD_GET_STORY_LIST_INFO = 198
CMD_GET_PLAYING_STATE_AND_INFO = 192
CMD_GET_WIFI_CONNECT_STATE = 191
CMD_WIFI_LIST_INFO = 181
CMD_WIFI_CONNECT_INFO = 182
CMD_GET_PLAY_LIST = 171
CMD_SET_PLAY_OPERATION = 179

UUID_SERVICE = "0000ffff-0000-1000-8000-00805f9b34fb"
UUID_NOTIFY = "0000ff02-0000-1000-8000-00805f9b34fb"
UUID_WRITE = "0000ff01-0000-1000-8000-00805f9b34fb"

# Device-wide .chpt key/IV published by the box itself (CMD 176 / cmd 16). Public protocol constant, not a secret.
DEFAULT_CHPT_KEY = "8984c090fab78ffaaa8cffbaf98f49fa"
DEFAULT_CHPT_IV = "fbf4d01008ac9101"

P256_ORDER = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551


# ================================================================================================ frames
def encode_frames(wire: bytes, frame_size: int) -> List[bytes]:
    if frame_size <= 6:
        raise ValueError("frame_size must be > 6")
    chunk = frame_size - 6
    n = (len(wire) + chunk - 1) // chunk if wire else 0
    out = []
    for i in range(n):
        piece = wire[i * chunk:(i + 1) * chunk]
        fr = bytearray(frame_size)
        fr[0] = i & 0xFF
        fr[1] = (i >> 8) & 0xFF
        fr[2] = (n - 1) & 0xFF
        fr[3] = ((n - 1) >> 8) & 0xFF
        fr[4] = len(piece)
        fr[5:5 + len(piece)] = piece
        fr[frame_size - 1] = sum(fr[:frame_size - 1]) & 0xFF   # includes frameNum low byte (byte 0)
        out.append(bytes(fr))
    return out


class Reassembler:
    MAX_MESSAGE_BYTES = 256 * 1024
    MAX_FRAMES = 2048

    def __init__(self):
        self.parts: List[bytes] = []
        self.parts_bytes = 0

    def reset(self):
        self.parts = []
        self.parts_bytes = 0

    def add(self, v: bytes) -> Optional[bytes]:
        if v is None or len(v) < 6:
            return None
        n = len(v)
        if (sum(v[:n - 1]) & 0xFF) != v[n - 1]:
            return None
        frame_num = v[0] | (v[1] << 8)
        frame_len = v[2] | (v[3] << 8)
        data_len = min(v[4], max(0, n - 6))
        data = v[5:5 + data_len]
        if frame_num == len(self.parts):
            if frame_len + 1 > self.MAX_FRAMES or self.parts_bytes + len(data) > self.MAX_MESSAGE_BYTES:
                self.reset()
                return None
            self.parts.append(data)
            self.parts_bytes += len(data)
        else:
            self.reset()
            if frame_num != 0:
                return None
            if frame_len + 1 > self.MAX_FRAMES or len(data) > self.MAX_MESSAGE_BYTES:
                return None
            self.parts.append(data)
            self.parts_bytes = len(data)
        if frame_num != frame_len:
            return None
        if len(self.parts) != frame_len + 1:
            self.reset()
            return None
        out = b"".join(self.parts)
        self.reset()
        return out


# ================================================================================================ crypto
def to_hex(b: bytes) -> str:
    return b.hex().upper()


def from_hex(s: str) -> bytes:
    s = s.strip()
    if len(s) & 1:
        s = "0" + s
    return bytes.fromhex(s)


def sha1(data: bytes) -> bytes:
    return hashlib.sha1(data).digest()


def sha256(data: bytes) -> bytes:
    return hashlib.sha256(data).digest()


def aes_encrypt_zero_iv(data: bytes, key: bytes) -> bytes:
    padder = sympad.PKCS7(128).padder()
    padded = padder.update(data) + padder.finalize()
    enc = Cipher(algorithms.AES(key), modes.CBC(b"\x00" * 16)).encryptor()
    return enc.update(padded) + enc.finalize()


def aes_decrypt_zero_iv(data: bytes, key: bytes) -> bytes:
    dec = Cipher(algorithms.AES(key), modes.CBC(b"\x00" * 16)).decryptor()
    plain = dec.update(data) + dec.finalize()
    unpadder = sympad.PKCS7(128).unpadder()
    return unpadder.update(plain) + unpadder.finalize()


def generate_ec_key():
    return ec.generate_private_key(ec.SECP256R1())


def minimal_unsigned(v: int) -> bytes:
    if v == 0:
        return b"\x00"
    return v.to_bytes((v.bit_length() + 7) // 8, "big")


def app_public_bytes(priv) -> bytes:
    nums = priv.public_key().public_numbers()
    return minimal_unsigned(nums.x) + minimal_unsigned(nums.y)


def device_public_key(raw: bytes):
    if raw is None or len(raw) < 16 or (len(raw) & 1):
        raise ValueError(f"invalid public key length: {0 if raw is None else len(raw)}")
    half = len(raw) // 2
    x = int.from_bytes(raw[:half], "big")
    y = int.from_bytes(raw[half:], "big")
    return ec.EllipticCurvePublicNumbers(x, y, ec.SECP256R1()).public_key()


def verify_ecdsa_sha1(raw_pub: bytes, raw_sig: bytes, pub) -> bool:
    if raw_sig is None or len(raw_sig) < 8 or (len(raw_sig) & 1):
        return False
    half = len(raw_sig) // 2
    r = int.from_bytes(raw_sig[:half], "big")
    s = int.from_bytes(raw_sig[half:], "big")
    der = asym_utils.encode_dss_signature(r, s)
    try:
        pub.verify(der, raw_pub, ec.ECDSA(hashes.SHA1()))
        return True
    except InvalidSignature:
        return False


def sign_ecdsa_sha1(message: bytes, priv) -> bytes:
    der = priv.sign(message, ec.ECDSA(hashes.SHA1()))
    r, s = asym_utils.decode_dss_signature(der)
    if s > P256_ORDER // 2:
        s = P256_ORDER - s
    return minimal_unsigned(r) + minimal_unsigned(s)


def ecdh(priv, pub) -> bytes:
    sec = priv.exchange(ec.ECDH(), pub)
    if len(sec) == 32:
        return sec
    return sec[-32:].rjust(32, b"\x00")


def chpt_length(plain_len: int) -> int:
    full = (plain_len // 512) * 512
    rem = plain_len % 512
    return full + (0 if rem == 0 else ((rem + 1 + 15) // 16) * 16)


def encrypt_chpt(plain: bytes, key_ascii: str, iv_ascii: str) -> bytes:
    key = key_ascii.encode("ascii")
    iv = iv_ascii.encode("ascii")
    if len(key) != 32 or len(iv) != 16:
        raise ValueError("invalid .chpt key/iv length")
    out = bytearray()
    off = 0
    total = len(plain)
    while off < total:
        rem = total - off
        if rem >= 512:
            enc = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
            out += enc.update(plain[off:off + 512]) + enc.finalize()
            off += 512
        else:
            padder = sympad.PKCS7(128).padder()
            padded = padder.update(plain[off:]) + padder.finalize()
            enc = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
            out += enc.update(padded) + enc.finalize()
            off = total
    return bytes(out)


# ================================================================================================ MP3
_SR = {0: (11025, 12000, 8000), 2: (22050, 24000, 16000), 3: (44100, 48000, 32000)}
_BR_M1 = (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0)
_BR_M2 = (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, 0)


def mp3_duration_seconds(b: bytes) -> int:
    import math
    n = len(b)
    i = 0
    seconds = 0.0
    if n > 10 and b[0] == 0x49 and b[1] == 0x44 and b[2] == 0x33:
        size = ((b[6] & 0x7F) << 21) | ((b[7] & 0x7F) << 14) | ((b[8] & 0x7F) << 7) | (b[9] & 0x7F)
        i = 10 + size
    while i + 4 <= n:
        if b[i] != 0xFF or (b[i + 1] & 0xE0) != 0xE0:
            i += 1
            continue
        b1 = b[i + 1]
        b2 = b[i + 2]
        ver = (b1 >> 3) & 3
        layer = (b1 >> 1) & 3
        if ver == 1 or layer == 0:
            i += 1
            continue
        bri = (b2 >> 4) & 0x0F
        sri = (b2 >> 2) & 3
        pad = (b2 >> 1) & 1
        if bri in (0, 0x0F) or sri == 3:
            i += 1
            continue
        sr = _SR[ver][sri]
        br = (_BR_M1 if ver == 3 else _BR_M2)[bri]
        if layer == 3:
            length = int(math.floor((12.0 * br * 1000) / sr + pad)) * 4
            samples = 1152 if ver == 3 else 576
        elif layer == 2:
            length = int(math.floor((144.0 * br * 1000) / sr)) + pad
            samples = 1152
        else:
            length = int(math.floor((12.0 * br * 1000) / sr + pad)) * 4
            samples = 384
        if length < 4:
            i += 1
            continue
        seconds += samples / sr
        i += length
    return max(1, int(round(seconds)))


# ================================================================================================ box protocol
def _copy_ascii(dst: bytearray, off: int, max_len: int, s: str):
    src = s.encode("ascii", errors="replace")[:max_len]
    dst[off:off + len(src)] = src


def _copy_utf16le_z(dst: bytearray, off: int, max_len: int, s: str):
    src = s.encode("utf-16-le") + b"\x00\x00"
    src = src[:max_len]
    dst[off:off + len(src)] = src


def build_announce(date_yyyymmdd: str, duration_sec: int, batch_index: int, size: int,
                   section: str, folder: str, coin_id: str) -> bytes:
    b = bytearray(542)
    _copy_ascii(b, 0, 8, date_yyyymmdd)
    struct.pack_into(">I", b, 8, duration_sec)
    struct.pack_into(">I", b, 12, batch_index)
    struct.pack_into(">I", b, 16, size)
    _copy_ascii(b, 20, 256, section + ".chpt")
    _copy_ascii(b, 276, 256, folder)
    _copy_ascii(b, 532, 10, coin_id)
    return bytes(b)


PTYPE_FQUEST = 2054513408
PTYPE_R_FQUEST = 2054513409
PTYPE_STATUS = 2054513410

RTYPE_ACCEPT = 0
RTYPE_REFUSE = 1
RTYPE_FINISH_ALL = 2
RTYPE_FINISH_ONE = 3
RTYPE_EXIST = 4
RTYPE_CONTINUE = 5
RTYPE_NOSD = 6
REPLY_LENGTH = 292


def build_request(user_name: str, dir_name: str, file_name: str,
                  size: int, file_index: int = 0, file_num: int = 1, all_size: Optional[int] = None) -> bytes:
    b = bytearray(556)
    struct.pack_into("<I", b, 0, PTYPE_FQUEST)
    _copy_utf16le_z(b, 4, 24, user_name)
    _copy_utf16le_z(b, 28, 256, dir_name)
    _copy_utf16le_z(b, 284, 256, file_name)
    struct.pack_into("<I", b, 540, size)
    struct.pack_into("<I", b, 544, file_index)
    struct.pack_into("<I", b, 548, file_num)
    struct.pack_into("<I", b, 552, size if all_size is None else all_size)
    return bytes(b)


def reply_type(reply: bytes) -> int:
    return struct.unpack_from("<I", reply, 4)[0] if len(reply) >= 8 else -1


def reply_pos(reply: bytes) -> int:
    return struct.unpack_from("<I", reply, 160)[0] if len(reply) >= 164 else 0


def build_delete_chapters(coin_id: str, *positions: int) -> bytes:
    return coin_id.encode("ascii") + bytes(p & 0xFF for p in positions)


# ------------------------------------------------------------------------------------------------ story list
@dataclass
class Section:
    index: int
    name: str
    duration_sec: int
    date: str
    size: int = -1


@dataclass
class Story:
    coin_id: str
    folder: str
    sections: List[Section] = field(default_factory=list)
    hidden: bool = False


def _parse_story_line(line: str) -> Optional[Story]:
    try:
        dash = line.find("-")
        lt = line.find("<")
        gt = line.find(">")
        if dash <= 0 or lt < dash or gt < lt:
            return None
        coin = line[:dash].strip()
        folder = line[lt + 1:gt].strip()
        rest = line[gt + 1:]
        sections: List[Section] = []
        if rest:
            for part in rest.split("|"):
                if not part:
                    continue
                d = part.find("-")
                if d <= 0:
                    continue
                idx = int(part[:d].strip())
                after = part[d + 1:]
                h = after.find("#")
                dollar = after.find("$")
                if h <= 0 or dollar < h:
                    continue
                name = after[:h]
                dur = int(after[h + 1:dollar].strip())
                tail = after[dollar + 1:]
                slash = tail.find("/")
                if slash >= 0:
                    date = tail[:slash].strip()
                    size = int(tail[slash + 1:].strip())
                else:
                    date = tail.strip()
                    size = -1
                sections.append(Section(idx, name, dur, date, size))
        return Story(coin, folder, sections, False)
    except Exception:
        return None


def parse_story_list(content: bytes) -> List[Story]:
    out: List[Story] = []
    if not content:
        return out
    text = content.decode("utf-8", errors="replace")
    for raw in text.split("\n"):
        line = raw.strip()
        if not line:
            continue
        s = _parse_story_line(line)
        if s is not None:
            out.append(s)
    return out


def parse_file_list(content: bytes):
    """CMD 171 -> cmd 8: 8-byte BE header total/used + same lines as file_list.info (with /size)."""
    if content is None or len(content) < 8:
        return 0, 0, []
    total, used = struct.unpack_from(">II", content, 0)
    return total, used, parse_story_list(content[8:])


def decrypt_box_name(name: str, key_ascii: str, iv_ascii: str) -> Optional[str]:
    """Original companion app stores creative folder/section titles AES-CBC/PKCS7 encrypted as hex (key/iv = CMD 176 ASCII).
    Returns the decrypted name, or None for non-encrypted names (e.g. our SHA256 hashes)."""
    try:
        base = (name or "").strip()
        if base.lower().endswith(".chpt"):
            base = base[:-5]
        if len(base) < 32 or len(base) % 32 != 0:
            return None
        ct = bytes.fromhex(base)
        key = (key_ascii or "").encode("ascii")
        iv = (iv_ascii or "").encode("ascii")
        if len(key) != 32 or len(iv) != 16:
            return None
        dec = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
        pt = dec.update(ct) + dec.finalize()
        unp = sympad.PKCS7(128).unpadder()
        raw = unp.update(pt) + unp.finalize()
        text = raw.decode("utf-8").strip()
        if not text or any((ord(c) < 32 and c not in "\t\n\r") for c in text):
            return None
        return text[:120]
    except Exception:
        return None


def clean_nfc_id(raw: str) -> str:
    out = []
    for ch in raw or "":
        if ch.isalnum() and ch.isascii():
            out.append(ch.upper())
        elif out:
            break
    return "".join(out)


@dataclass
class PlacedCoin:
    nfc_id: str
    folder: Optional[str]
    section_indices: List[int] = field(default_factory=list)
    section_num: int = 0
    play_state: int = 0


def parse_playing_info(content: bytes) -> Optional[PlacedCoin]:
    """CMD 192 / 22 content: <NFCID>:<sectionNum byte><playState byte>:<folder>|<idx>-<dur>-<name>|...:<states>"""
    if not content:
        return None
    c1 = content.find(b":")
    if c1 <= 0:
        return None
    nfc = clean_nfc_id(content[:c1].decode("ascii", errors="replace"))
    if not nfc:
        return None
    sec_num = content[c1 + 1] if c1 + 1 < len(content) else 0
    play_state = content[c1 + 2] if c1 + 2 < len(content) else 0
    s = content.decode("utf-8", errors="replace")
    c2 = s.find(":", c1 + 1)
    folder = None
    indices: List[int] = []
    if c2 > c1:
        rest = s[c2 + 1:]
        colon = rest.find(":")
        list_part = rest[:colon] if colon >= 0 else rest
        parts = list_part.split("|")
        folder = parts[0].strip()
        for p in parts[1:]:
            d = p.find("-")
            if d > 0:
                try:
                    indices.append(int(p[:d].strip()))
                except ValueError:
                    pass
    return PlacedCoin(nfc, folder, indices, sec_num & 0xFF, play_state & 0xFF)


def parse_wifi_list(content: bytes):
    """CMD 181 -> cmd 5: 'SSID/rssi|SSID/rssi|...' -> [(ssid, rssi)] best rssi per ssid."""
    out = []
    best = {}
    for part in content.decode("utf-8", errors="replace").split("|"):
        part = part.strip()
        if not part:
            continue
        slash = part.rfind("/")
        ssid = part[:slash] if slash >= 0 else part
        rssi = 0
        if slash >= 0:
            try:
                rssi = int(part[slash + 1:].strip())
            except ValueError:
                rssi = 0
        if not ssid:
            continue
        if ssid not in best or rssi > best[ssid]:
            best[ssid] = rssi
    for ssid, rssi in best.items():
        out.append((ssid, rssi))
    return out


def wifi_state_text(state: int) -> str:
    return {0: "verbunden", 1: "verbindet", 2: "getrennt", 3: "Serverfehler", 4: "WLAN aus",
            5: "falsches Passwort"}.get(state, "unbekannt")


def is_creative_folder(f: Optional[str]) -> bool:
    if not f:
        return False
    f = f.strip()
    if len(f) < 16 or len(f) > 128 or (len(f) & 1):
        return False
    non_zero = False
    for c in f:
        if c in "0123456789abcdefABCDEF":
            if c != "0":
                non_zero = True
        else:
            return False
    return non_zero
