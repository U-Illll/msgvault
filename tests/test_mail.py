import email.message
import email.policy
import unittest

from msgvault.adapters import mail


class MailAdapterTest(unittest.TestCase):
    def test_decode_mutf7(self):
        self.assertEqual(mail.decode_mutf7("INBOX"), "INBOX")
        self.assertEqual(mail.decode_mutf7("&XfJT0ZAB-"), "已发送")
        self.assertEqual(mail.decode_mutf7("&V4NXPpCuTvY-"), "垃圾邮件")

    def test_html_to_text(self):
        self.assertEqual(mail.html_to_text("<p>a<br>b</p><script>x</script>"), "a\nb")

    def test_parse_message(self):
        msg = email.message.EmailMessage()
        msg["From"] = "Alice <alice@example.com>"
        msg["To"] = "Bob <bob@example.com>"
        msg["Subject"] = "测试主题"
        msg["Date"] = "Mon, 19 Oct 2026 09:15:06 +0000"
        msg["Message-ID"] = "<abc@example.com>"
        msg.set_content("正文内容")
        msg.add_attachment(b"binary-data", maintype="application", subtype="octet-stream", filename="a.bin")
        raw = msg.as_bytes()

        parsed = mail.parse_message(raw)
        self.assertEqual(parsed["subject"], "测试主题")
        self.assertEqual(parsed["ts"], 1792401306)
        self.assertEqual(parsed["from"]["addr"], "alice@example.com")
        self.assertEqual(parsed["text"], "正文内容")
        self.assertEqual(len(parsed["attachments"]), 1)
        self.assertEqual(parsed["attachments"][0]["filename"], "a.bin")
        self.assertEqual(parsed["attachments"][0]["data"], b"binary-data")

        obj = email.message_from_bytes(raw, policy=email.policy.default)
        mid1 = mail.mailid_of(raw, obj)
        mid2 = mail.mailid_of(raw, obj)
        self.assertTrue(mid1.startswith("IMAP-"))
        self.assertEqual(len(mid1), 5 + 20)
        self.assertEqual(mid1, mid2)
        # different Message-ID -> different id
        msg.replace_header("Message-ID", "<other@example.com>")
        raw2 = msg.as_bytes()
        obj2 = email.message_from_bytes(raw2, policy=email.policy.default)
        self.assertNotEqual(mid1, mail.mailid_of(raw2, obj2))

    def test_no_message_id_fallback_stable(self):
        msg = email.message.EmailMessage()
        msg["From"] = "a@b.com"
        msg["Subject"] = "s"
        msg.set_content("x")
        raw = msg.as_bytes()
        obj = email.message_from_bytes(raw, policy=email.policy.default)
        self.assertEqual(mail.mailid_of(raw, obj), mail.mailid_of(raw, obj))


if __name__ == "__main__":
    unittest.main()
