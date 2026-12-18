"""Tapback reactions (`bluebubble.py react`). Runs against a synthetic chat.db; the UI step is never
run for real: tests stub the Messages URL open and the keystrokes, and check what chat.db shows."""
import json, os, sqlite3, subprocess, sys, tempfile, unittest
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "skill", "imessage", "bluebubble.py")
sys.path.insert(0, os.path.dirname(SCRIPT))
import bluebubble as imsg  # noqa: E402
from test_bluebubble import NS, T0, build_fixture  # noqa: E402


def add_guids(path):
    """The shared fixture predates reactions: give its messages guids and reaction targets."""
    db = sqlite3.connect(path)
    db.execute("alter table message add column guid text")
    db.execute("alter table message add column associated_message_guid text")
    db.execute("update message set guid = 'G' || ROWID")
    db.execute("update message set associated_message_guid = 'p:0/G1' where ROWID = 6")
    db.commit()
    db.close()


class ReactBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        build_fixture(cls.tmp.name)
        cls.db_path = os.path.join(cls.tmp.name, "chat.db")
        add_guids(cls.db_path)
        cls.env = dict(os.environ,
                       BUBBLE_DB=cls.db_path,
                       BUBBLE_ADDRESSBOOK=os.path.join(cls.tmp.name, "Sources/*/AddressBook-v22.abcddb"),
                       BUBBLE_CONFIG_DIR=os.path.join(cls.tmp.name, "cfg"),
                       BUBBLE_DIALOG_TIMEOUT="1")

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def run_cli(self, *args):
        return subprocess.run([sys.executable, SCRIPT, *args], env=self.env, capture_output=True, text=True)

    def set_mode(self, m):
        os.makedirs(self.env["BUBBLE_CONFIG_DIR"], exist_ok=True)
        with open(os.path.join(self.env["BUBBLE_CONFIG_DIR"], "config.json"), "w") as f:
            json.dump({"mode": m}, f)

    def ctx(self):
        for name, value in (("DB", self.db_path), ("AB", self.env["BUBBLE_ADDRESSBOOK"])):
            patcher = patch.object(imsg, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        return imsg.Ctx()


class Reactions(unittest.TestCase):
    def test_names_and_aliases(self):
        self.assertEqual(imsg.reaction("love"), ("love", 2000, "1"))
        self.assertEqual(imsg.reaction("Heart"), ("love", 2000, "1"))
        self.assertEqual(imsg.reaction("thumbsup"), ("like", 2001, "2"))
        self.assertEqual(imsg.reaction("dislike"), ("dislike", 2002, "3"))
        self.assertEqual(imsg.reaction("haha"), ("laugh", 2003, "4"))
        self.assertEqual(imsg.reaction("!!"), ("emphasize", 2004, "5"))
        self.assertEqual(imsg.reaction("?"), ("question", 2005, "6"))

    def test_unknown_reaction(self):
        with self.assertRaises(ValueError):
            imsg.reaction("fire")

    def test_react_script_compiles(self):
        r = subprocess.run(["osacompile", "-o", "/dev/null", "-e", imsg.REACT_SCRIPT], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_message_url(self):
        self.assertEqual(imsg.message_url("ABC-123"), "imessage://open?message-guid=ABC-123")


class Target(ReactBase):
    def test_latest_from_them_skips_my_messages_tapbacks_and_bare_attachments(self):
        # chat 1: G1 theirs "plain text hello", G2 mine, G6 a tapback, G7 theirs with only an attachment char
        guid, text = imsg.pick_target(self.ctx(), 1)
        self.assertEqual(guid, "G7")
        self.assertEqual(text, "[attachment]")

    def test_match_picks_newest_message_containing_text(self):
        guid, text = imsg.pick_target(self.ctx(), 1, match="HELLO")
        self.assertEqual((guid, text), ("G1", "plain text hello"))

    def test_no_match_raises(self):
        with self.assertRaises(LookupError):
            imsg.pick_target(self.ctx(), 1, match="nothing like this")

    def test_decodes_attributed_body(self):
        guid, text = imsg.pick_target(self.ctx(), 3)
        self.assertEqual(guid, "G4")
        self.assertTrue(text.startswith("group says hi"))


class Confirm(ReactBase):
    def add_tapback(self, rowid, target, rtype, from_me=1, when=T0 + 100):
        db = sqlite3.connect(self.db_path)
        db.execute("insert into message (ROWID, date, is_from_me, text, handle_id, associated_message_type, guid, "
                   "associated_message_guid) values (?,?,?,?,?,?,?,?)",
                   (rowid, when * NS, from_me, "Loved", 1, rtype, f"R{rowid}", target))
        db.execute("insert into chat_message_join values (1, ?)", (rowid,))
        db.commit()
        db.close()
        self.addCleanup(self.remove, rowid)

    def remove(self, rowid):
        db = sqlite3.connect(self.db_path)
        db.execute("delete from message where ROWID=?", (rowid,))
        db.execute("delete from chat_message_join where message_id=?", (rowid,))
        db.commit()
        db.close()

    def confirm(self, target="G1", rtype=2000):
        with patch.object(imsg, "DB", self.db_path):
            return imsg.confirm_reaction_in_db(1, target, rtype, (T0 + 90) * NS, 0)

    def test_confirmed_on_target(self):
        self.add_tapback(100, "p:0/G1", 2000)
        self.assertEqual(self.confirm()[0], "confirmed")

    def test_balloon_part_guid_form(self):
        self.add_tapback(101, "bp:G1", 2000)
        self.assertEqual(self.confirm()[0], "confirmed")

    def test_wrong_message_is_reported(self):
        self.add_tapback(102, "p:0/G7", 2000)
        status, detail = self.confirm()
        self.assertEqual(status, "wrong_target")
        self.assertIn("G7", detail)

    def test_wrong_reaction_kind_is_reported(self):
        self.add_tapback(103, "p:0/G1", 2003)
        self.assertEqual(self.confirm()[0], "wrong_reaction")

    def test_their_tapback_or_an_old_one_does_not_count(self):
        self.add_tapback(104, "p:0/G1", 2000, from_me=0)
        self.add_tapback(105, "p:0/G1", 2000, when=T0 + 50)
        self.assertEqual(self.confirm()[0], "unconfirmed")


class Cli(ReactBase):
    def test_read_mode_refuses_and_logs(self):
        self.set_mode("read")
        r = self.run_cli("react", "Grace", "love")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("read", r.stderr)
        with open(os.path.join(self.env["BUBBLE_CONFIG_DIR"], "sent.log")) as f:
            last = json.loads(f.read().splitlines()[-1])
        self.assertEqual((last["action"], last["status"]), ("react", "refused"))

    def test_dry_run_names_chat_reaction_and_message(self):
        self.set_mode("yolo")
        r = self.run_cli("react", "Grace", "heart", "--match", "hello", "--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("❤️", r.stdout)
        self.assertIn("plain text hello", r.stdout)
        self.assertIn("Grace", r.stdout)

    def test_unknown_reaction_exits_with_choices(self):
        self.set_mode("yolo")
        r = self.run_cli("react", "Grace", "fire", "--dry-run")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("love", r.stderr)

    def test_no_matching_message_exits(self):
        self.set_mode("yolo")
        r = self.run_cli("react", "Grace", "love", "--match", "zzz", "--dry-run")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("zzz", r.stderr)


class AlreadyReacted(Confirm):
    def test_same_reaction_again_is_refused_because_it_would_remove_it(self):
        self.add_tapback(110, "p:0/G1", 2000)
        self.set_mode("yolo")
        r = self.run_cli("react", "Grace", "love", "--match", "hello", "--dry-run")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("remove", r.stderr)

    def test_after_removing_it_you_can_react_again(self):
        self.add_tapback(111, "p:0/G1", 2000, when=T0 + 100)
        self.add_tapback(112, "p:0/G1", 3000, when=T0 + 110)
        self.set_mode("yolo")
        r = self.run_cli("react", "Grace", "love", "--match", "hello", "--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)


class Flow(ReactBase):
    def args(self, **kw):
        base = dict(who="Grace", reaction="love", match="hello", dry_run=False)
        base.update(kw)
        return type("A", (), base)()

    def run_react(self, confirm_result, ui_result=(0, "pressed", "")):
        self.set_mode("yolo")
        with patch.object(imsg, "CFG_DIR", self.env["BUBBLE_CONFIG_DIR"]), \
                patch.object(imsg, "LOG", os.path.join(self.env["BUBBLE_CONFIG_DIR"], "sent.log")), \
                patch.object(imsg, "REACT_DELAY", 0), \
                patch.object(imsg, "open_message", return_value=(0, "")) as opened, \
                patch.object(imsg, "osa_args", return_value=ui_result) as keys, \
                patch.object(imsg, "confirm_reaction_in_db", return_value=confirm_result):
            try:
                imsg.cmd_react(self.ctx(), self.args())
                code = 0
            except SystemExit as e:
                code = e.code
        return code, opened, keys

    def test_success_opens_the_exact_message_and_presses_the_reaction_key(self):
        with patch("sys.stdout") as out:
            code, opened, keys = self.run_react(("confirmed", ""))
        self.assertEqual(code, 0)
        opened.assert_called_once_with("G1")
        self.assertEqual(keys.call_args[0][1:], ("1",))

    def test_wrong_target_fails_loudly(self):
        code, _, _ = self.run_react(("wrong_target", "reacted to G7"))
        self.assertIn("different message", str(code))

    def test_ui_failure_is_reported(self):
        code, _, _ = self.run_react(("unconfirmed", ""), ui_result=(1, "", "not authorized"))
        self.assertIn("Accessibility", str(code))


if __name__ == "__main__":
    unittest.main()
