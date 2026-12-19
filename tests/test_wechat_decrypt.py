import hashlib
import hmac
import importlib.util
import struct
import tempfile
import unittest
from pathlib import Path

from msgvault.adapters import wechat

HAS_CRYPTO = importlib.util.find_spec("Crypto") is not None

ENC_KEY = bytes(range(32))
SALT = bytes(range(16, 32))
IV = bytes(range(32, 48))


def _mac_key(enc_key, salt):
    return hashlib.pbkdf2_hmac("sha512", enc_key, bytes(b ^ 0x3A for b in salt), 2, dklen=32)


def _hmac_page(enc_key, salt, data):
    return hmac.new(_mac_key(enc_key, salt), data + struct.pack("<I", 1), hashlib.sha512).digest()


def _enc_salted_page(enc_key, plain):
    """Page 1 layout: [16B salt][4000B ct][16B iv][64B hmac]."""
    from Crypto.Cipher import AES

    ct = AES.new(enc_key, AES.MODE_CBC, IV).encrypt(plain[16:4016])
    body = ct + IV
    return SALT + body + _hmac_page(enc_key, SALT, body)


def _enc_plain_page(enc_key, plain, iv):
    """Regular page: [4016B ct][16B iv][64B hmac]."""
    from Crypto.Cipher import AES

    ct = AES.new(enc_key, AES.MODE_CBC, iv).encrypt(plain[:4016])
    body = ct + iv
    return body + _hmac_page(enc_key, SALT, body)


@unittest.skipUnless(HAS_CRYPTO, "pycryptodome not installed")
class SqlcipherDecryptTest(unittest.TestCase):
    def test_verify_and_decrypt_page1(self):
        plain = bytearray(wechat.SQLITE_HDR + b"\x01" * (4096 - 16))
        page1 = _enc_salted_page(ENC_KEY, bytes(plain))
        self.assertTrue(wechat.verify_page1(ENC_KEY, page1))
        self.assertFalse(wechat.verify_page1(bytes([1]) * 32, page1))
        out = wechat.decrypt_page(ENC_KEY, page1, 1)
        self.assertEqual(out[:16], wechat.SQLITE_HDR)
        self.assertEqual(out[16:4016], bytes(plain[16:4016]))
        self.assertEqual(out[4016:], b"\x00" * 80)

    def test_decrypt_db_and_replay_wal(self):
        page1_plain = bytes(wechat.SQLITE_HDR + b"\x02" * (4096 - 16))
        page2_plain = bytes((i % 251 for i in range(4096)))
        page1_enc = _enc_salted_page(ENC_KEY, page1_plain)
        page2_enc = _enc_plain_page(ENC_KEY, page2_plain, IV)

        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            db_enc = root / "x.db"
            db_enc.write_bytes(page1_enc + page2_enc)
            out = root / "x.dec.db"
            pages = wechat.decrypt_db_file(db_enc, out, ENC_KEY)
            self.assertEqual(pages, 2)
            data = out.read_bytes()
            self.assertEqual(data[:16], wechat.SQLITE_HDR)
            self.assertEqual(data[4096:4096 + 4016], page2_plain[:4016])
            self.assertEqual(data[4096 + 4016 : 4096 + 4096], b"\x00" * 80)

            # WAL: 32B header + one frame (24B header + 4096B page) replacing page 2
            new_page2 = bytes((i % 199 for i in range(4096)))
            frame_page = _enc_plain_page(ENC_KEY, new_page2, bytes([9]) * 16)
            wal_header = struct.pack(">IIIIIIII", 0x377F0682, 3007000, 4096, 0, 1, 2, 3, 4)
            frame_header = struct.pack(">IIIIII", 2, 2, 1, 2, 3, 4)
            wal = root / "x.db-wal"
            wal.write_bytes(wal_header + frame_header + frame_page)

            tmp = root / "x.wal.db"
            applied, bad = wechat.replay_wal(out, wal, tmp, ENC_KEY)
            self.assertEqual((applied, bad), (1, 0))
            wal_data = tmp.read_bytes()
            self.assertEqual(wal_data[4096:4096 + 4016], new_page2[:4016])
            self.assertEqual(len(wal_data), 8192)


if __name__ == "__main__":
    unittest.main()
