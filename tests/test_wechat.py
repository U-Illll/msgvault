import hashlib
import importlib.util
import sqlite3
import tempfile
import unittest
from pathlib import Path

from msgvault.adapters import wechat
from msgvault.store import iter_jsonl


def _make_decrypted_fixture(root: Path):
    """Build a tiny decrypted WeChat DB set (plaintext content, no zstd needed)."""
    username = "wxid_friend"
    chat_room = "12345@chatroom"
    self_id = "wxid_self"

    (root / "contact").mkdir(parents=True)
    (root / "session").mkdir(parents=True)
    (root / "message").mkdir(parents=True)

    c = sqlite3.connect(root / "contact" / "contact.db")
    c.execute("CREATE TABLE contact (username TEXT, remark TEXT, nick_name TEXT, alias TEXT)")
    c.executemany(
        "INSERT INTO contact VALUES (?,?,?,?)",
        [
            (username, "好友A", "nickA", ""),
            (chat_room, "", "测试群", ""),
            (self_id, "我", "me", ""),
        ],
    )
    c.commit()
    c.close()

    s = sqlite3.connect(root / "session" / "session.db")
    s.execute(
        "CREATE TABLE SessionTable (username TEXT, type INTEGER, summary TEXT, last_timestamp INTEGER, sort_timestamp INTEGER)"
    )
    s.executemany(
        "INSERT INTO SessionTable VALUES (?,?,?,?,?)",
        [(username, 0, "hi", 1792401306, 1792401306), (chat_room, 2, "群消息", 1792401400, 1792401400)],
    )
    s.commit()
    s.close()

    m = sqlite3.connect(root / "message" / "message_0.db")
    m.execute("CREATE TABLE Name2Id (rowid INTEGER PRIMARY KEY, user_name TEXT)")
    m.executemany(
        "INSERT INTO Name2Id VALUES (?,?)",
        [(1, username), (2, self_id), (3, "wxid_other")],
    )
    for user in (username, chat_room):
        table = "Msg_" + hashlib.md5(user.encode()).hexdigest()
        m.execute(
            f"CREATE TABLE {table} (local_id INTEGER PRIMARY KEY, local_type INTEGER, real_sender_id INTEGER, create_time INTEGER, message_content TEXT)"
        )
        if user == username:
            m.executemany(
                f"INSERT INTO {table} VALUES (?,?,?,?,?)",
                [
                    (1, 1, 1, 1792401306, "你好"),
                    (2, 1, 2, 1792401406, "收到"),
                    (3, 3, 1, 1792401506, "img"),  # image: text skipped
                ],
            )
        else:
            m.executemany(
                f"INSERT INTO {table} VALUES (?,?,?,?,?)",
                [(1, 1, 3, 1792401600, "群里第一条")],
            )
    m.commit()
    m.close()
    return self_id


class WechatAdapterTest(unittest.TestCase):
    def test_type_names(self):
        self.assertEqual(wechat._TYPE_NAMES[1], "text")
        self.assertEqual(wechat._TYPE_NAMES[3], "image")

    def test_decode_content_plain(self):
        self.assertEqual(wechat.decode_content("abc"), "abc")
        self.assertEqual(wechat.decode_content(None), "")

    @unittest.skipUnless(importlib.util.find_spec("zstandard"), "zstandard not installed")
    def test_decode_content_zstd(self):
        import zstandard

        blob = zstandard.ZstdCompressor().compress("压缩文本".encode("utf-8"))
        self.assertEqual(wechat.decode_content(blob), "压缩文本")

    def test_export_fixture(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            dec = base / "dec"
            dec.mkdir()
            self_id = _make_decrypted_fixture(dec)

            sessions = wechat.list_sessions({}, decrypted=str(dec))
            self.assertEqual(len(sessions), 2)
            names = {s["name"] for s in sessions}
            self.assertIn("好友A", names)
            self.assertIn("测试群", names)

            out = base / "archive"
            res = wechat.export(
                {"wechat": {"self_id": self_id}},
                out=str(out),
                decrypted=str(dec),
            )
            self.assertEqual(res["chats"], 2)
            self.assertEqual(res["new_messages"], 4)
            self.assertEqual(res["errors"], [])

            files = sorted((out / "wechat").glob("*.jsonl"))
            self.assertEqual(len(files), 2)
            rows = []
            for f in files:
                rows.extend(iter_jsonl(f))
            by_id = {r["id"]: r for r in rows}
            self.assertEqual(by_id["wxid_friend:1"]["text"], "你好")
            self.assertEqual(by_id["wxid_friend:1"]["sender"], "好友A")
            self.assertEqual(by_id["wxid_friend:1"]["direction"], "in")
            self.assertEqual(by_id["wxid_friend:2"]["direction"], "out")
            self.assertEqual(by_id["wxid_friend:3"]["type"], "image")
            self.assertEqual(by_id["wxid_friend:3"]["text"], "")
            self.assertEqual(by_id["12345@chatroom:1"]["conversation"], "测试群")

            # idempotent re-run adds nothing
            res2 = wechat.export(
                {"wechat": {"self_id": self_id}},
                out=str(out),
                decrypted=str(dec),
            )
            self.assertEqual(res2["new_messages"], 0)


if __name__ == "__main__":
    unittest.main()
