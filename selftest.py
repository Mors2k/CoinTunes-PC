"""Offline self-test for the CoinTunes PC protocol layer (no BLE needed). Run: python selftest.py"""
from __future__ import annotations

import hashlib
import socket
import struct
import threading
import time

import protocol as P
import tcp_pusher as T

FAILS = 0


def check(name: str, ok: bool):
    global FAILS
    print(("PASS " if ok else "FAIL ") + name)
    if not ok:
        FAILS += 1


def synth(n: int) -> bytes:
    return bytes(((i * 37 + 11) & 0xFF) for i in range(n))


def padded64(priv) -> bytes:
    nums = priv.public_key().public_numbers()
    return nums.x.to_bytes(32, "big") + nums.y.to_bytes(32, "big")


def main():
    # 1. pairing verify against the real captured log data (same vector as Android SelfTest)
    dev_pub = P.from_hex("F06F3D90DB7D925B6C8CFA6AA524E3BCC23A3A822AD96FCF8BF4EDC2926C0AAF55D295E919B1275173EF7564F68FE59188E10A603404241FF405EEC7DA8EFB59")
    dev_sig = P.from_hex("12A88678A6320A54D012E4DA010997EAE2A1583630752BA51255B90F5C9CC4B4099C27CC25F77D1746DEB63036EB8FE4A172936CB3E260ADFBCD8BCD16F82984")
    dev_key = P.device_public_key(dev_pub)
    check("device pub SHA1 matches test vector", P.to_hex(P.sha1(dev_pub)) == "5CD6890822655F8A9A22CB3CC57AEFA509EAC452")
    check("device ECDSA-SHA1 signature verifies", P.verify_ecdsa_sha1(dev_pub, dev_sig, dev_key))
    bad = bytearray(dev_pub); bad[0] ^= 1
    check("tampered pub key does not verify", not P.verify_ecdsa_sha1(bytes(bad), dev_sig, dev_key))

    # 2. simulated handshake end-to-end
    app = P.generate_ec_key()
    app_pub = P.app_public_bytes(app)
    check("appPub is X||Y minimal (60..64 B)", 60 <= len(app_pub) <= 64)
    box = P.generate_ec_key()
    box_pub = padded64(box)
    box_sig = P.sign_ecdsa_sha1(box_pub, box)   # box signs its 64 B pub; box may not low-S, but verify accepts either
    box_key = P.device_public_key(box_pub)
    check("app verifies box signature", P.verify_ecdsa_sha1(box_pub, box_sig, box_key))
    app_sig = P.sign_ecdsa_sha1(app_pub, app)
    check("box-style verify of app signature", P.verify_ecdsa_sha1(app_pub, app_sig, app.public_key()))
    sec_app = P.ecdh(app, box_key)
    sec_box = P.ecdh(box, app.public_key())
    check("ECDH secrets match (32 B)", sec_app == sec_box and len(sec_app) == 32)
    ct = P.aes_encrypt_zero_iv(b"hello box", sec_app)
    check("AES zero-IV roundtrip", P.aes_decrypt_zero_iv(ct, sec_box) == b"hello box")

    # 3. .chpt encryption identical to the Android/Java implementation
    expected = {512: "4F95369CA6EF25BB5CE29AD15FB36113C890E9FFD3BED7879FAB0077BBEF84CC",
                600: "61C2C84BB11E92CA30E7E174473F7AD3F01816EE160DD7E0087DD02FCEEE32E7",
                1024: "9AEFAFAF0324FF2F28483A4EB139BC9BD3BE370D0677120904E8C80F9BB37605",
                23040: "EE19EE1E4FEA8126424861A8302E683F25D70190460F14DF3B969CF2B10C48AD"}
    for n, exp in expected.items():
        c = P.encrypt_chpt(synth(n), P.DEFAULT_CHPT_KEY, P.DEFAULT_CHPT_IV)
        check(f"chpt n={n} length", len(c) == P.chpt_length(n))
        check(f"chpt n={n} sha256 matches Java", hashlib.sha256(c).hexdigest().upper() == exp)

    # 4. frames
    wire = bytes(range(1, 66))
    fr = P.encode_frames(wire, 20)
    check("encode 65B @20 -> 5 frames of 20", len(fr) == 5 and all(len(f) == 20 for f in fr))
    check("frame0 header", fr[0][0] == 0 and fr[0][2] == 4 and fr[0][4] == 14 and fr[0][19] != 0)
    # single-frame "A5" at 20 bytes
    one = P.encode_frames(b"\xA5", 20)
    exp = bytearray(20); exp[4] = 1; exp[5] = 0xA5; exp[19] = sum(exp[:19]) & 0xFF
    check("encode A5 @20 hand-built match", one[0] == bytes(exp))
    r = P.Reassembler()
    got = None
    for f in P.encode_frames(wire, 230):     # note: outgoing checksum includes byte 0 like incoming (same formula)
        got = r.add(f)
    check("reassembler 65B single frame @230", got == wire)
    # large multi-frame roundtrip + cap
    big = synth(5000)
    got = None
    for f in P.encode_frames(big, 230):
        got = r.add(f)
    check("reassembler 5000B @230", got == big)
    huge = bytes([0]) + bytes([0, 0x00, 0x20]) + bytes([1]) + bytes(20)  # frameLen 0x2000 > MAX_FRAMES
    huge = bytearray(20); huge[2] = 0x00; huge[3] = 0x20; huge[4] = 1; huge[19] = sum(huge[:19]) & 0xFF
    check("reassembler rejects oversized frame count", r.add(bytes(huge)) is None)

    # 5. announce / request / reply layouts
    ann = P.build_announce("20261227", 106, 1, 5312960, "D59E2F17" + "0" * 56, "18BA5AC4" * 8, "C0024440")
    check("announce 542 bytes", len(ann) == 542)
    check("announce date/dur/size", ann[:8] == b"20261227" and struct.unpack_from(">I", ann, 8)[0] == 106
          and struct.unpack_from(">I", ann, 16)[0] == 5312960)
    check("announce section/folder/coin", ann[20:20 + 69].decode() == "D59E2F17" + "0" * 56 + ".chpt"
          and ann[276:276 + 64].decode() == "18BA5AC4" * 8 and ann[532:540] == b"C0024440")
    req = P.build_request("2311DRK48G", "18BA5AC4" * 8, "AB.chpt", 23056, 0, 1, 24000)
    check("request 556 bytes + magic LE", len(req) == 556 and struct.unpack_from("<I", req, 0)[0] == 2054513408
          and req[:4] == bytes([0x00, 0x63, 0x75, 0x7A]))
    check("request filename UTF-16LE", req[284:284 + 14].decode("utf-16-le") == "AB.chpt" and req[284 + 14] == 0)
    check("request size fields LE", struct.unpack_from("<I", req, 540)[0] == 23056 and struct.unpack_from("<I", req, 552)[0] == 24000)
    rep = bytearray(292); struct.pack_into("<I", rep, 0, 2054513410); struct.pack_into("<I", rep, 4, 4); struct.pack_into("<I", rep, 160, 0x1234)
    check("reply rtype/pos parsed", P.reply_type(bytes(rep)) == 4 and P.reply_pos(bytes(rep)) == 0x1234)
    check("CMD197 payload", P.build_delete_chapters("C0024440", 1) == b"C0024440\x01")

    # 6. story list / playing info / file list parsing
    folder = "18BA5AC4818431F9CDF87AA8A5D3AD6A4888A9F6FEDB4BC3D530F356B25D7119"
    line1 = f"C0024440-<{folder}>1-2633082BCC2540B50031068F1A702991AAC8CBA4BD057411F4EB1BFD16C678E2.chpt#11$202612/23840|2-91816960CC743ED0622B4927FFB5842971CD3F037DD58148190E3A502DF71B78.chpt#31$202612/62080"
    line3 = "S0000041-<Benjamin Blumchen>1-1 Titellied.chpt#50$210817|2-2 Die Feuerwehrkapelle.chpt#411$210817"
    st = P.parse_story_list((line1 + "\n" + line3 + "\n").encode("utf-8"))
    check("story list parse 2 lines", len(st) == 2 and st[0].coin_id == "C0024440" and st[0].folder == folder and len(st[0].sections) == 2)
    check("story section fields", st[0].sections[0].index == 1 and st[0].sections[0].duration_sec == 11 and st[0].sections[0].size == 23840
          and st[1].sections[1].size == -1 and st[1].sections[1].duration_sec == 411)
    play = "C0024440:" + chr(2) + chr(4) + ":" + folder + "|1-11-2633.chpt|2-31-9181.chpt:" + chr(0) * 4
    pc = P.parse_playing_info(play.encode("latin-1"))
    check("playing info: id/folder/indices/state", pc is not None and pc.nfc_id == "C0024440" and pc.folder == folder
          and pc.section_indices == [1, 2] and pc.section_num == 2 and pc.play_state == 4)
    pc2 = P.parse_playing_info(b"C0014915:" + bytes([1, 4]) + b":")
    check("playing info empty (14 B form)", pc2 is not None and pc2.nfc_id == "C0014915" and not pc2.section_indices)
    fl_body = ("S0000041-<T>1-1 Titellied.chpt#50$210817/1205840|2-2 Die Feuerwehr.chpt#411$210817/9867024\n"
               "C0014915-<2AD24BE3>1-D59E2F17.chpt#106$202612/4970123\n").encode("utf-8")
    fl = struct.pack(">II", 15104, 1234) + fl_body
    total, used, stories = P.parse_file_list(fl)
    check("cmd8 header + stories", total == 15104 and used == 1234 and len(stories) == 2 and stories[0].sections[1].size == 9867024)
    check("creative folder validation", P.is_creative_folder("18BA5AC4" * 8) and not P.is_creative_folder("0" * 64)
          and not P.is_creative_folder("hello"))

    # 7. IP validation
    check("ip literal valid/reject", T.is_valid_ipv4_literal("192.168.1.50") and not T.is_valid_ipv4_literal("999.1.1.1")
          and not T.is_valid_ipv4_literal("box.local") and not T.is_valid_ipv4_literal("1.2.3"))
    check("box ip rejects non-LAN", not T.is_valid_box_ip("127.0.0.1") and not T.is_valid_box_ip("169.254.1.1") and T.is_valid_box_ip("192.168.1.50"))

    # 8. MP3 duration on a real file (if the sample folder exists)
    mp3dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "MP3")
    try:
        files = [f for f in os.listdir(mp3dir) if f.lower().endswith(".mp3")]
        if files:
            data = open(os.path.join(mp3dir, sorted(files)[0]), "rb").read()
            dur = P.mp3_duration_seconds(data)
            print(f"  mp3 duration sample {sorted(files)[0]}: {dur} s ({len(data)} B)")
            check("mp3 duration plausible", 10 <= dur <= 7200)
    except Exception as e:
        print("  (mp3 sample skipped:", e, ")")

    # 9. TcpPusher loopback (fake box on 127.0.0.1 -> port 60001)
    for mode, expect in ((0, "FINISH"), (1, "EXIST"), (2, "REFUSE")):
        res = _loopback_scenario(mode)
        check(f"TcpPusher loopback {expect}", res == expect)

    print("ALL TESTS PASSED" if FAILS == 0 else f"{FAILS} TEST(S) FAILED")
    raise SystemExit(0 if FAILS == 0 else 1)


def _reply(rtype: int, pos: int = 0) -> bytes:
    b = bytearray(292)
    struct.pack_into("<I", b, 0, P.PTYPE_STATUS)
    struct.pack_into("<I", b, 4, rtype)
    struct.pack_into("<I", b, 160, pos)
    return bytes(b)


def _read_exact(s: socket.socket, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        c = s.recv(n - len(buf))
        if not c:
            raise EOFError
        buf += c
    return buf


def _loopback_scenario(mode: int):
    ss = None
    for _ in range(25):
        cand = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            cand.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            cand.bind(("127.0.0.1", 60001))
            cand.listen(1)
            ss = cand
            break
        except OSError:
            cand.close()
            time.sleep(0.08)
    if ss is None:
        return "SKIP"

    def server():
        try:
            conn, _ = ss.accept()
            conn.settimeout(15)
            try:
                _read_exact(conn, 556)
                if mode == 2:
                    conn.sendall(_reply(P.RTYPE_REFUSE)); time.sleep(0.15); return
                if mode == 1:
                    conn.sendall(_reply(P.RTYPE_EXIST)); time.sleep(0.15); return
                conn.sendall(_reply(P.RTYPE_ACCEPT))
                _read_exact(conn, 556)
                conn.sendall(_reply(P.RTYPE_ACCEPT))
                total = 20000
                got = 0
                while got < total:
                    c = conn.recv(min(8192, total - got))
                    if not c:
                        break
                    got += len(c)
                conn.sendall(_reply(P.RTYPE_FINISH_ALL))
                time.sleep(0.15)
            finally:
                conn.close()
        except Exception:
            pass
        finally:
            try:
                ss.close()
            except Exception:
                pass

    th = threading.Thread(target=server, daemon=True)
    th.start()
    try:
        r = T.push("127.0.0.1", synth(20000), "T.chpt", "FOLDER", "SelfTest")
        if mode == 0:
            return "FINISH" if r["kind"] == "FINISH" else "unexpected:" + str(r)
        if mode == 1:
            return "EXIST" if r["kind"] == "EXIST" else "unexpected:" + str(r)
        return "unexpected-ok"
    except T.DeviceReply as e:
        return "REFUSE" if mode == 2 and "REFUSE" in str(e) else "device:" + str(e)
    except Exception as e:
        return "ERR:" + str(e)
    finally:
        th.join(2.5)


if __name__ == "__main__":
    import os
    main()
