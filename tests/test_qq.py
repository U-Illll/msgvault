import unittest

from msgvault.adapters import qq


class QQAdapterTest(unittest.TestCase):
    def test_normalize_export(self):
        data = {
            "chatInfo": {"name": "高数11班", "type": "group", "selfUid": "u_self", "peerUid": "1124237571"},
            "messages": [
                {
                    "id": "1",
                    "seq": "345",
                    "timestamp": 1792401306000,
                    "sender": {"uid": "u_a", "name": "张三"},
                    "type": "text",
                    "content": {"text": "hello"},
                },
                {
                    "id": "2",
                    "seq": "346",
                    "timestamp": 1792401366000,
                    "sender": {"uid": "u_self", "name": "我"},
                    "type": "image",
                    "content": {"text": "[图片]"},
                },
            ],
        }
        conv, rows = qq.normalize_export(data)
        self.assertEqual(conv, "高数11班")
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["channel"], "qq")
        self.assertEqual(rows[0]["conversation_id"], "1124237571")
        self.assertEqual(rows[0]["ts"], 1792401306)
        self.assertEqual(rows[0]["direction"], "in")
        self.assertEqual(rows[1]["direction"], "out")
        self.assertEqual(rows[1]["type"], "image")

    def test_win_path_to_posix(self):
        self.assertEqual(
            qq.win_path_to_posix("\\\\?\\C:\\Users\\x\\Documents\\a.json"),
            "/mnt/c/Users/x/Documents/a.json",
        )
        self.assertEqual(qq.win_path_to_posix("/tmp/a.json"), "/tmp/a.json")

    def test_task_details_merges_json_strings(self):
        t = {
            "id": 1,
            "taskId": "export_1",
            "state": '{"status": "completed", "fileName": "a.json", "downloadUrl": "/downloads/a.json"}',
        }
        d = qq._task_details(t)
        self.assertEqual(d["fileName"], "a.json")
        self.assertEqual(qq._task_status(t), "completed")


if __name__ == "__main__":
    unittest.main()
