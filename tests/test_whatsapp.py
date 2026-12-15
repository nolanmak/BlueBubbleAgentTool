"""WhatsApp commands, against a synthetic ChatStorage.sqlite and a fake wa-bridge.
No real WhatsApp account or message is touched."""
import json, os, sqlite3, subprocess, sys, tempfile, textwrap, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "skill", "imessage", "bluebubble.py")

APPLE = 978307200
T0 = 1797300000 - APPLE  # ZLASTMESSAGEDATE is seconds since 2001-01-01

FAKE_BRIDGE = textwrap.dedent("""\
    #!/usr/bin/env python3
    import json, os, sys
    with open(os.environ["FAKE_BRIDGE_LOG"], "a") as f:
        f.write(json.dumps(sys.argv[1:]) + "\\n")
    behavior = os.environ.get("FAKE_BRIDGE", "ok")
    if behavior == "notlinked":
        sys.stderr.write("not linked: run `bluebubble.py wa link` first\\n"); sys.exit(3)
    args = sys.argv[2:]
    files = [args[i + 1] for i, a in enumerate(args) if a == "--file"]
    items = [os.path.basename(p) for p in files] or ["text"]
    for n, item in enumerate(items, 1):
        if behavior == "fail2" and n == 2:
            print(json.dumps({"item": item, "status": "failed", "error": "upload: 413 too large"})); sys.exit(1)
        print(json.dumps({"item": item, "status": "sent", "id": "3EB0%d" % n, "timestamp": "2026-12-15T06:00:00Z"}))
""")


def build_wa_fixture(d):
    db = sqlite3.connect(os.path.join(d, "ChatStorage.sqlite"))
    db.executescript("""
    create table ZWACHATSESSION(Z_PK integer primary key, ZPARTNERNAME varchar, ZCONTACTJID varchar,
      ZSESSIONTYPE integer, ZREMOVED integer, ZHIDDEN integer, ZARCHIVED integer, ZLASTMESSAGEDATE timestamp);
    """)
    rows = [
        (1, None, "status@broadcast", 2, 0, 0, 0, T0 + 1),
        (2, "‎WhatsApp", "0@s.whatsapp.net", 0, 0, 0, 0, T0 + 2),
        (3, "pre-trillionaires chat", "120363425366197976@g.us", 1, 0, 0, 0, T0 + 90),
        (4, "Chris Crimi", "160847229902928@lid", 0, 0, 0, 0, T0 + 80),
        (5, "‪+44 7723 442078‬", "193334211551463@lid", 0, 0, 0, 0, T0 + 70),
        (6, "Book Club 🚀", "120363000000000001@g.us", 1, 0, 0, 0, T0 + 60),
        (7, "Book Club", "120363000000000002@g.us", 1, 0, 0, 0, T0 + 50),
        (8, "Old Group", "120363000000000003@g.us", 1, 1, 0, 0, T0 + 40),  # removed
        (9, None, "120363413559619195@g.us", 1, 0, 0, 0, T0 + 30),       # unnamed group
    ]
    db.executemany("insert into ZWACHATSESSION values (?,?,?,?,?,?,?,?)", rows)
    db.commit()


class WABase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        build_wa_fixture(d)
        bridge = os.path.join(d, "wa-bridge")
        with open(bridge, "w") as f:
            f.write(FAKE_BRIDGE.replace("/usr/bin/env python3", sys.executable))
        os.chmod(bridge, 0o755)
        self.video = os.path.join(d, "Cleo Pay Duncan - new audio.mp4")
        with open(self.video, "wb") as f:
            f.write(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64)
        self.log = os.path.join(d, "bridge.log")
        self.env = dict(os.environ,
                        BUBBLE_WA_DB=os.path.join(d, "ChatStorage.sqlite"),
                        BUBBLE_WA_BRIDGE=bridge,
                        FAKE_BRIDGE_LOG=self.log,
                        BUBBLE_CONFIG_DIR=os.path.join(d, "cfg"),
                        BUBBLE_DIALOG_TIMEOUT="1")

    def tearDown(self):
        self.tmp.cleanup()

    def run_cli(self, *args, **env):
        return subprocess.run([sys.executable, SCRIPT, *args], env={**self.env, **env},
                              capture_output=True, text=True)

    def set_mode(self, m):
        os.makedirs(self.env["BUBBLE_CONFIG_DIR"], exist_ok=True)
        with open(os.path.join(self.env["BUBBLE_CONFIG_DIR"], "config.json"), "w") as f:
            json.dump({"mode": m}, f)

    def bridge_calls(self):
        if not os.path.exists(self.log):
            return []
        with open(self.log) as f:
            return [json.loads(l) for l in f]

    def sent_log(self):
        with open(os.path.join(self.env["BUBBLE_CONFIG_DIR"], "sent.log")) as f:
            return [json.loads(l) for l in f]


class WAChats(WABase):
    def test_lists_sendable_chats_newest_first(self):
        r = self.run_cli("--json", "wa", "chats")
        self.assertEqual(r.returncode, 0, r.stderr)
        chats = json.loads(r.stdout)
        jids = [c["jid"] for c in chats]
        self.assertEqual(jids[0], "120363425366197976@g.us")
        self.assertEqual(chats[0]["kind"], "group")
        self.assertEqual(chats[1]["kind"], "person")
        # status updates, WhatsApp's own account and chats you left are not chats you can send to
        for gone in ("status@broadcast", "0@s.whatsapp.net", "120363000000000003@g.us"):
            self.assertNotIn(gone, jids)
        self.assertIn("120363413559619195@g.us", jids)  # unnamed groups still listed, by ID

    def test_names_lose_invisible_direction_marks(self):
        r = self.run_cli("wa", "chats")
        self.assertIn("+44 7723 442078", r.stdout)
        self.assertNotIn("‪", r.stdout)

    def test_missing_database_is_explained(self):
        r = self.run_cli("wa", "chats", BUBBLE_WA_DB=os.path.join(self.tmp.name, "nope.sqlite"))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("WhatsApp", r.stderr)
        self.assertNotIn("Traceback", r.stderr)


class WASend(WABase):
    def test_read_mode_refuses(self):
        self.set_mode("read")
        r = self.run_cli("wa", "send", "pre-trillionaires chat", "hi")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("read", r.stderr)
        self.assertEqual(self.bridge_calls(), [])
        self.assertEqual(self.sent_log()[-1]["status"], "refused")

    def test_dry_run_resolves_group_and_sends_nothing(self):
        self.set_mode("yolo")
        r = self.run_cli("wa", "send", "PRE-TRILLIONAIRES CHAT", "Cleo Pay!", "--file", self.video, "--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("To: pre-trillionaires chat (WhatsApp group)", r.stdout)
        self.assertIn("120363425366197976@g.us", r.stdout)
        self.assertIn("Cleo Pay!", r.stdout)
        self.assertIn("📎 Cleo Pay Duncan - new audio.mp4", r.stdout)
        self.assertEqual(self.bridge_calls(), [])

    def test_matching_is_strict_not_substring(self):
        self.set_mode("yolo")
        r = self.run_cli("wa", "send", "pre-trill", "hi")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("No WhatsApp chat named 'pre-trill'", r.stderr)
        self.assertEqual(self.bridge_calls(), [])

    def test_same_name_twice_is_refused_with_ids(self):
        self.set_mode("yolo")
        r = self.run_cli("wa", "send", "book club", "hi")  # "Book Club 🚀" and "Book Club" look the same loosely
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("120363000000000001@g.us", r.stderr)
        self.assertIn("120363000000000002@g.us", r.stderr)
        self.assertEqual(self.bridge_calls(), [])

    def test_left_group_is_not_matched(self):
        self.set_mode("yolo")
        r = self.run_cli("wa", "send", "Old Group", "hi")
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self.bridge_calls(), [])

    def test_sends_video_with_caption_and_reports_server_ack(self):
        self.set_mode("yolo")
        r = self.run_cli("wa", "send", "pre-trillionaires chat", "Cleo Pay!", "--file", self.video)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.bridge_calls(), [["send", "--to", "120363425366197976@g.us",
                                                "--text", "Cleo Pay!", "--file", self.video]])
        self.assertIn("Sent to pre-trillionaires chat on WhatsApp", r.stdout)
        self.assertIn("Cleo Pay Duncan - new audio.mp4", r.stdout)
        last = self.sent_log()[-1]
        self.assertEqual((last["channel"], last["status"], last["jid"]),
                         ("whatsapp", "sent", "120363425366197976@g.us"))
        self.assertEqual(last["items"][0]["id"], "3EB01")

    def test_send_by_chat_id_and_by_phone_number(self):
        self.set_mode("yolo")
        self.assertEqual(self.run_cli("wa", "send", "120363413559619195@g.us", "hi").returncode, 0)
        self.assertEqual(self.run_cli("wa", "send", "+1 (555) 123-4567", "hi").returncode, 0)
        calls = self.bridge_calls()
        self.assertEqual(calls[0][:3], ["send", "--to", "120363413559619195@g.us"])
        self.assertEqual(calls[1][:3], ["send", "--to", "+15551234567"])

    def test_partial_failure_lists_what_went_out(self):
        self.set_mode("yolo")
        pdf = os.path.join(self.tmp.name, "b.pdf")
        with open(pdf, "wb") as f:
            f.write(b"%PDF-1.7")
        r = self.run_cli("wa", "send", "Chris Crimi", "--file", self.video, "--file", pdf, FAKE_BRIDGE="fail2")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("Failed: b.pdf: upload: 413 too large", r.stderr)
        self.assertIn("Already sent: Cleo Pay Duncan - new audio.mp4", r.stderr)
        self.assertIn("Don't resend", r.stderr)
        self.assertEqual(self.sent_log()[-1]["status"], "failed")

    def test_not_linked_points_to_link(self):
        self.set_mode("yolo")
        r = self.run_cli("wa", "send", "Chris Crimi", "hi", FAKE_BRIDGE="notlinked")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("bluebubble.py wa link", r.stderr)
        self.assertEqual(self.sent_log()[-1]["status"], "not_linked")

    def test_missing_bridge_points_to_install(self):
        self.set_mode("yolo")
        r = self.run_cli("wa", "send", "Chris Crimi", "hi", BUBBLE_WA_BRIDGE=os.path.join(self.tmp.name, "none"))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("install.sh", r.stderr)

    def test_empty_and_missing_file_refused(self):
        self.set_mode("yolo")
        self.assertIn("empty", self.run_cli("wa", "send", "Chris Crimi", "  ").stderr)
        self.assertIn("Not a file", self.run_cli("wa", "send", "Chris Crimi", "--file", "/nope.mp4").stderr)
        self.assertEqual(self.bridge_calls(), [])

    def test_hitl_dialog_timeout_sends_nothing(self):
        if sys.platform != "darwin":
            self.skipTest("needs the macOS dialog")
        self.set_mode("hitl")
        r = self.run_cli("wa", "send", "Chris Crimi", "hi")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("Not sent", r.stderr)
        self.assertEqual(self.bridge_calls(), [])


class WAPassThrough(WABase):
    def test_status_and_link_go_to_the_bridge(self):
        self.run_cli("wa", "status")
        self.run_cli("wa", "link", "--phone", "+15551234567")
        self.run_cli("wa", "link", "--terminal")
        self.assertEqual(self.bridge_calls(), [["status"], ["link", "--phone", "+15551234567"], ["link"]])

    def test_plain_link_shows_qr_as_an_image(self):
        # A QR code printed in an agent's terminal is too tall to see whole, so it opens as an image.
        self.run_cli("wa", "link")
        qr = os.path.join(self.env["BUBBLE_CONFIG_DIR"], "whatsapp", "link-qr.png")
        self.assertEqual(self.bridge_calls(), [["link", "--qr-image", qr]])


if __name__ == "__main__":
    unittest.main()
