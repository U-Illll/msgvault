import json
import tempfile
import unittest
from pathlib import Path

from msgvault.store import (
    append_jsonl,
    iter_jsonl,
    normalize_message,
    read_json,
    slug,
    touch_manifest,
    write_json,
)


class StoreTest(unittest.TestCase):
    def test_slug(self):
        self.assertEqual(slug("a b/c"), "a_b_c")
        self.assertEqual(slug("群聊：测试"), "群聊_测试")
        self.assertEqual(slug(""), "unnamed")

    def test_jsonl_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "x" / "messages.jsonl"
            self.assertEqual(append_jsonl(p, [{"a": 1}, {"a": 2}]), 2)
            self.assertEqual([r["a"] for r in iter_jsonl(p)], [1, 2])
            self.assertEqual(list(iter_jsonl(Path(d) / "missing.jsonl")), [])

    def test_normalize_and_manifest(self):
        row = normalize_message(
            channel="qq",
            conversation="群",
            conversation_id="123",
            msg_id="m1",
            ts=1792401306,
            sender="A",
            sender_id="u1",
            direction="in",
            mtype="text",
            text="hi",
        )
        self.assertEqual(row["time"], "2026-10-19T09:15:06Z")
        self.assertEqual(row["channel"], "qq")
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            touch_manifest(root, "qq", "群", 3)
            touch_manifest(root, "qq", "群2", 2)
            m = read_json(root / "manifest.json")
            self.assertEqual(m["channels"]["qq"]["total"], 5)
            self.assertEqual(m["channels"]["qq"]["conversations"]["群"]["count"], 3)
            write_json(root / "a.json", {"k": 1})
            self.assertEqual(read_json(root / "a.json"), {"k": 1})


if __name__ == "__main__":
    unittest.main()
