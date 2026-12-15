"""Tests run against a synthetic chat.db + AddressBook; no real messages are touched."""
import io, json, os, sqlite3, subprocess, sys, tempfile, unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import Mock, patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "skill", "imessage", "bluebubble.py")
sys.path.insert(0, os.path.dirname(SCRIPT))
import bluebubble as imsg  # noqa: E402

NS = 10**9
T0 = 785_000_000  # seconds since 2001-01-01 (late 2025)


def typedstream(text):
    """Minimal NSAttributedString typedstream like Messages writes."""
    b = text.encode()
    n = bytes([len(b)]) if len(b) < 0x80 else b"\x81" + len(b).to_bytes(2, "little")
    return (b"\x04\x0bstreamtyped\x81\xe8\x03\x84\x01@\x84\x84\x84\x12NSAttributedString\x00"
            b"\x84\x84\x08NSObject\x00\x85\x92\x84\x84\x84\x08NSString\x01\x94\x84\x01+" + n + b + b"\x86\x84")


def build_fixture(d):
    db = sqlite3.connect(os.path.join(d, "chat.db"))
    db.executescript("""
    create table handle(ROWID integer primary key, id text);
    create table chat(ROWID integer primary key, guid text, display_name text, chat_identifier text, service_name text);
    create table chat_handle_join(chat_id int, handle_id int);
    create table message(ROWID integer primary key, date int, is_from_me int, text text, attributedBody blob,
      handle_id int, cache_has_attachments int default 0, is_read int default 1, associated_message_type int default 0);
    create table chat_message_join(chat_id int, message_id int);
    create table attachment(ROWID integer primary key, filename text, mime_type text, transfer_name text,
      total_bytes int, transfer_state int, is_outgoing int);
    create table message_attachment_join(message_id int, attachment_id int);
    insert into attachment values (1,'~/Library/Messages/Attachments/ab/brief.pdf','application/pdf','brief.pdf',2048,5,0);
    insert into message_attachment_join values (7,1);
    insert into handle values (1,'+15550001111'),(2,'+15550002222'),(3,'ada@example.com');
    insert into chat values
      (1,'any;-;+15550001111',null,'+15550001111','iMessage'),
      (2,'any;-;+15550001111',null,'+15550001111','SMS'),
      (3,'any;+;chat123',null,'chat123','iMessage'),
      (4,'any;+;chat456','Book Club 🚀','chat456','iMessage'),
      (5,'any;-;ada@example.com',null,'ada@example.com','iMessage');
    insert into chat_handle_join values (1,1),(2,1),(3,1),(3,2),(4,2),(4,3),(5,3);
    """)
    msgs = [  # rowid, chat, date, from_me, text, body, handle, read, assoc
        (1, 1, T0 + 10, 0, "plain text hello", None, 1, 1, 0),
        (2, 1, T0 + 20, 1, None, typedstream("decoded from blob"), 1, 1, 0),
        (3, 2, T0 + 5, 0, "old sms", None, 1, 1, 0),
        (4, 3, T0 + 30, 0, None, typedstream("group says hi\nline two"), 2, 0, 0),
        (5, 4, T0 + 40, 0, None, typedstream("x" * 300), 3, 1, 0),
        (6, 1, T0 + 50, 0, "Loved “hello”", None, 1, 1, 2000),
        (7, 1, T0 + 60, 0, "\ufffc", None, 1, 1, 0),
    ]
    for r, c, t, me, txt, body, h, rd, a in msgs:
        db.execute("insert into message values (?,?,?,?,?,?,?,?,?)",
                   (r, t * NS, me, txt, body, h, 1 if r == 7 else 0, rd, a))
        db.execute("insert into chat_message_join values (?,?)", (c, r))
    db.commit()
    ab_dir = os.path.join(d, "Sources", "X"); os.makedirs(ab_dir)
    ab = sqlite3.connect(os.path.join(ab_dir, "AddressBook-v22.abcddb"))
    ab.executescript("""
    create table ZABCDRECORD(Z_PK integer primary key, ZFIRSTNAME text, ZLASTNAME text, ZORGANIZATION text);
    create table ZABCDPHONENUMBER(ZOWNER int, ZFULLNUMBER text);
    create table ZABCDEMAILADDRESS(ZOWNER int, ZADDRESS text);
    insert into ZABCDRECORD values (1,'Grace','Hopper',null),(2,'Alan','Turing',null),(3,'Ada','Lovelace',null),
      (4,'Linus','Torvalds',null),(5,null,null,'Acme Pizza');
    insert into ZABCDPHONENUMBER values (1,'(555) 000-1111'),(2,'+1 555 000 2222'),(1,'555-999-0000'),
      (4,'555 444 0001'),(4,'555 444 0002'),(5,'555-321-0000');
    insert into ZABCDEMAILADDRESS values (3,'Ada@Example.com');
    """)
    ab.commit()


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        build_fixture(cls.tmp.name)
        cls.env = dict(os.environ,
                       BUBBLE_DB=os.path.join(cls.tmp.name, "chat.db"),
                       BUBBLE_ADDRESSBOOK=os.path.join(cls.tmp.name, "Sources/*/AddressBook-v22.abcddb"),
                       BUBBLE_CONFIG_DIR=os.path.join(cls.tmp.name, "cfg"),
                       BUBBLE_DIALOG_TIMEOUT="1")

    def run_cli(self, *args):
        return subprocess.run([sys.executable, SCRIPT, *args], env=self.env, capture_output=True, text=True)

    def set_mode(self, m):
        os.makedirs(self.env["BUBBLE_CONFIG_DIR"], exist_ok=True)
        with open(os.path.join(self.env["BUBBLE_CONFIG_DIR"], "config.json"), "w") as f:
            json.dump({"mode": m}, f)


class Unit(unittest.TestCase):
    def test_decode_short_and_long(self):
        self.assertEqual(imsg.decode_body(typedstream("hi there")), "hi there")
        self.assertEqual(imsg.decode_body(typedstream("y" * 500)), "y" * 500)
        self.assertIsNone(imsg.decode_body(None))
        self.assertIsNone(imsg.decode_body(b"garbage"))

    def test_norm(self):
        self.assertEqual(imsg.norm("+1 (555) 000-1111"), "5550001111")
        self.assertEqual(imsg.norm("A@B.com"), "a@b.com")


class MessagesAccess(Base):
    def run_denied(self, *, connect_error=None, db=None, file_error=None, as_json=True,
                   interactive=False, answer="", host_process="1 /Applications/Ghostty.app/Contents/MacOS/ghostty"):
        args = ["bluebubble.py", "search", "hello", "--since", "5d"]
        if as_json:
            args.append("--json")
        stdout, stderr = io.StringIO(), io.StringIO()
        process = Mock(stdout=host_process + "\n")
        with patch.object(sys, "argv", args), patch.object(sys, "platform", "darwin"), \
                patch.object(imsg.os, "getppid", return_value=42), \
                patch.object(imsg.sqlite3, "connect", return_value=db, side_effect=connect_error), \
                patch("builtins.open", side_effect=file_error), \
                patch("builtins.input", return_value=answer) as prompt, \
                patch.object(imsg.subprocess, "run", return_value=process) as run, \
                redirect_stdout(stdout), redirect_stderr(stderr), \
                patch.object(sys.stdin, "isatty", return_value=interactive), \
                patch.object(stderr, "isatty", return_value=interactive):
            with self.assertRaises(SystemExit) as exited:
                imsg.main()
        self.assertEqual(exited.exception.code, 1)
        return stdout.getvalue(), stderr.getvalue(), prompt, run

    def test_sqlite_auth_on_open_and_first_query(self):
        error = sqlite3.DatabaseError("authorization denied")
        for at_open in (True, False):
            with self.subTest(at_open=at_open):
                db = Mock()
                db.execute.side_effect = error
                out, err, prompt, run = self.run_denied(connect_error=error if at_open else None, db=db)
                result = json.loads(out)
                self.assertEqual(result["code"], "messages_permission_denied")
                self.assertIn("Ghostty", result["error"])
                self.assertIn("Full Disk Access", result["error"])
                self.assertEqual(err, "")
                prompt.assert_not_called()
                self.assertTrue(all(call.args[0][0] == "/bin/ps" for call in run.call_args_list))

    def test_cantopen_with_file_permission_denial_offers_settings(self):
        out, err, prompt, run = self.run_denied(
            connect_error=sqlite3.OperationalError("unable to open database file"),
            file_error=PermissionError(1, "Operation not permitted"),
            as_json=False, interactive=True, answer="y")
        self.assertEqual(out, "")
        self.assertIn("Full Disk Access", err)
        prompt.assert_called_once()
        self.assertEqual(run.call_args.args[0][0], "/usr/bin/open")
        self.assertIn("Privacy_AllFiles", run.call_args.args[0][1])

    def test_unknown_host_guides_user_without_prompting(self):
        error = sqlite3.DatabaseError("custom SQLite error")
        error.sqlite_errorcode = sqlite3.SQLITE_AUTH
        out, err, prompt, _ = self.run_denied(
            connect_error=error, as_json=False, host_process="1 /bin/zsh")
        self.assertEqual(out, "")
        self.assertIn("app you used to launch", err)
        self.assertIn("quit and reopen", err)
        prompt.assert_not_called()

    def test_missing_and_invalid_database_have_no_permission_guidance(self):
        with tempfile.TemporaryDirectory() as directory:
            for contents in (None, b"invalid database"):
                with self.subTest(contents=contents):
                    path = os.path.join(directory, "bad.db")
                    if contents is not None:
                        with open(path, "wb") as f:
                            f.write(contents)
                    with patch.dict(self.env, BUBBLE_DB=path):
                        result = self.run_cli("--json", "search", "hello")
                    self.assertEqual(result.returncode, 1)
                    self.assertEqual(json.loads(result.stdout)["code"], "messages_database_error")
                    self.assertNotIn("Full Disk Access", result.stdout + result.stderr)
                    self.assertNotIn("Traceback", result.stderr)


class Read(Base):
    def test_chats_lists_names_and_hides_tapbacks(self):
        out = json.loads(self.run_cli("--json", "chats").stdout)
        self.assertEqual(out[0]["chat"], "Grace Hopper")
        self.assertNotIn("Loved", out[0]["preview"])
        self.assertIn("Book Club 🚀", [c["chat"] for c in out])

    def test_read_by_name_merges_chats_oldest_first(self):
        msgs = json.loads(self.run_cli("--json", "read", "grace").stdout)
        texts = [m["text"] for m in msgs]
        self.assertEqual(texts[0], "old sms")
        self.assertIn("decoded from blob", texts)
        self.assertIn("group says hi\nline two", texts)

    def test_read_by_phone_any_format(self):
        msgs = json.loads(self.run_cli("--json", "read", "555-000-2222").stdout)
        self.assertTrue(any(m["from"] == "Alan Turing" for m in msgs))

    def test_search_decodes_blobs(self):
        msgs = json.loads(self.run_cli("--json", "search", "DECODED").stdout)
        self.assertEqual([m["text"] for m in msgs], ["decoded from blob"])

    def test_unread(self):
        msgs = json.loads(self.run_cli("--json", "unread").stdout)
        self.assertEqual([m["id"] for m in msgs], [4])

    def test_read_by_participants(self):
        msgs = json.loads(self.run_cli("--json", "read", "Alan, Ada").stdout)
        self.assertEqual({m["chat"] for m in msgs}, {"Book Club 🚀"})

    def test_read_shows_received_attachments(self):
        msgs = json.loads(self.run_cli("--json", "read", "Grace").stdout)
        att = next(m for m in msgs if m["id"] == 7)
        self.assertEqual(att["text"], "[attachment: brief.pdf]")
        self.assertEqual(att["attachments"][0]["mime"], "application/pdf")
        self.assertTrue(att["attachments"][0]["path"].startswith(os.path.expanduser("~")))

    def test_chats_show_group_members(self):
        out = json.loads(self.run_cli("--json", "chats").stdout)
        club = next(c for c in out if c["chat"] == "Book Club 🚀")
        self.assertEqual(sorted(club["members"]), ["Ada Lovelace", "Alan Turing"])

    def test_text_output_is_one_line_per_message(self):
        out = self.run_cli("read", "Alan").stdout
        self.assertIn("group says hi ⏎ line two", out)


class Send(Base):
    def test_read_mode_refuses(self):
        self.set_mode("read")
        r = self.run_cli("send", "Grace", "hi")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("disabled", r.stderr)

    def test_person_picks_most_recent_1to1_not_group(self):
        self.set_mode("hitl")
        r = self.run_cli("send", "Grace", "hi", "--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("To: Grace Hopper (iMessage)", r.stdout)

    def test_group_only_by_exact_name(self):
        self.set_mode("hitl")
        self.assertIn("To: Book Club 🚀", self.run_cli("send", "Book Club", "hi", "--dry-run").stdout)
        self.assertIn("To: Book Club 🚀", self.run_cli("send", "BOOK CLUB", "hi", "--dry-run").stdout)
        self.assertNotEqual(self.run_cli("send", "Book", "hi", "--dry-run").returncode, 0)

    def test_ambiguous_recipient_errors(self):
        self.set_mode("hitl")
        r = self.run_cli("send", "a", "hi", "--dry-run")  # matches several people
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("matches", r.stderr)

    def test_group_by_exact_participants(self):
        self.set_mode("hitl")
        r = self.run_cli("send", "Alan, Ada", "hi", "--dry-run")  # named group "Book Club 🚀"
        self.assertIn("To: Book Club 🚀", r.stdout, r.stderr)
        r = self.run_cli("send", "grace + alan", "hi", "--dry-run")  # unnamed group
        self.assertIn("To: Grace Hopper, Alan Turing", r.stdout, r.stderr)

    def test_participants_subset_does_not_match_bigger_group(self):
        self.set_mode("hitl")
        r = self.run_cli("send", "Alan, Grace, Ada", "hi", "--dry-run")
        self.assertNotEqual(r.returncode, 0)
        r = self.run_cli("send", "Ada, Grace", "hi", "--dry-run")  # no such group
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("No group has exactly", r.stderr)

    def test_superset_groups_are_listed_not_picked(self):
        self.set_mode("hitl")
        r = self.run_cli("send", "Alan", "hi", "--dry-run")  # Alan has no 1:1 chat, only groups
        self.assertNotEqual(r.returncode, 0)

    def test_unnamed_group_by_guid(self):
        self.set_mode("hitl")
        r = self.run_cli("send", "any;+;chat123", "hi", "--dry-run")
        self.assertIn("Grace Hopper, Alan Turing", r.stdout)

    def test_file_only_send_lists_attachment(self):
        self.set_mode("hitl")
        f = os.path.join(self.tmp.name, "brief.pdf")
        with open(f, "wb") as fh:
            fh.write(b"%PDF" + b"0" * 2044)
        r = self.run_cli("send", "Grace", "--file", f, "--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("📎 brief.pdf (2.0 KB)", r.stdout)

    def test_missing_file_refused(self):
        self.set_mode("hitl")
        r = self.run_cli("send", "Grace", "hi", "--file", "/nope/missing.pdf", "--dry-run")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("Not a file", r.stderr)

    def test_oversized_file_refused(self):
        self.set_mode("hitl")
        f = os.path.join(self.tmp.name, "huge.bin")
        with open(f, "wb") as fh:
            fh.truncate(101 * 1024 * 1024)  # sparse, no real disk use
        r = self.run_cli("send", "Grace", "--file", f, "--dry-run")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("limit", r.stderr)

    def test_empty_message_refused(self):
        self.set_mode("yolo")
        self.assertNotEqual(self.run_cli("send", "Grace", "  ", "--dry-run").returncode, 0)

    def test_tightening_mode_needs_no_dialog(self):
        self.set_mode("yolo")
        r = self.run_cli("mode", "read")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.run_cli("mode").stdout.strip(), "read")


@unittest.skipUnless(sys.platform == "darwin", "needs osascript")
class Dialog(unittest.TestCase):
    """Runs the real dialog AppleScript with `display dialog` stubbed by the record it returns."""

    def check(self, stub, expected):
        status, detail = imsg.human_confirm("t", "b", dialog=stub)
        self.assertEqual(status, expected, detail)

    def test_clicking_send_approves(self):  # regression: this path always failed before
        self.check('{button returned:"Send", gave up:false}', "approved")

    def test_timeout(self):
        self.check('{button returned:"", gave up:true}', "timeout")

    def test_dont_send_is_declined(self):
        self.check('{button returned:"Don\'t Send", gave up:false}', "declined")

    def test_dialog_error_is_reported_not_declined(self):
        self.check('run script "error number -128"', "error")

    def test_send_scripts_compile(self):
        for script in (imsg.SEND_SCRIPT, imsg.SEND_FILE_SCRIPT, imsg.SEND_PARTICIPANT_SCRIPT, imsg.COMPOSE_SEND_SCRIPT,
                       imsg.DETAILS_SCRIPT, imsg.SET_NAME_SCRIPT):
            r = subprocess.run(["osacompile", "-o", "/dev/null", "-e", script], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)

    def test_real_dialog_script_compiles(self):
        r = subprocess.run(["osacompile", "-o", "/dev/null", "-e", imsg.dialog_script("Send", 5)],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)


class SendLog(Base):
    def log_lines(self):
        with open(os.path.join(self.env["BUBBLE_CONFIG_DIR"], "sent.log")) as f:
            return [json.loads(l) for l in f]

    def test_refusal_is_logged(self):
        self.set_mode("read")
        self.run_cli("send", "Grace", "hi")
        last = self.log_lines()[-1]
        self.assertEqual((last["action"], last["status"]), ("send", "refused"))

    def test_dialog_timeout_is_logged(self):
        self.set_mode("hitl")
        r = self.run_cli("send", "Grace", "hello there")
        self.assertIn("timeout", r.stderr)
        last = self.log_lines()[-1]
        self.assertEqual((last["status"], last["to"], last["text"]), ("timeout", "Grace Hopper", "hello there"))


class NewConversations(Base):
    """send --new / --service: people with no thread yet, new groups, Android (SMS/RCS)."""

    def dry(self, *args):
        self.set_mode("hitl")
        return self.run_cli("send", *args, "--dry-run")

    def test_new_group_of_names_numbers_and_emails(self):
        r = self.dry("Alan, Ada, +1 (555) 123-4567", "hi all", "--new")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("To (new group): Alan Turing <+15550002222>, Ada Lovelace <ada@example.com>, +15551234567",
                      r.stdout)
        self.assertIn("as Messages decides", r.stdout)

    def test_existing_group_is_not_recreated(self):
        r = self.dry("Alan, Ada", "hi", "--new")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("already exists: Book Club", r.stderr)

    def test_android_number_over_sms(self):
        r = self.dry("555-123-4567", "hey", "--service", "sms")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("To (direct): +15551234567", r.stdout)
        self.assertIn("Via: SMS (green bubble)", r.stdout)

    def test_contact_without_thread_by_name(self):
        r = self.dry("Acme Pizza", "one large", "--new")
        self.assertIn("To (new conversation): Acme Pizza <+15553210000>", r.stdout, r.stderr)

    def test_service_refused_for_groups(self):
        r = self.dry("Alan, Ada", "hi", "--service", "rcs")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("one person only", r.stderr)

    def test_plain_send_to_unknown_number_points_to_new(self):
        r = self.dry("+1 555 123 4567", "hi")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("--new", r.stderr)

    def test_several_numbers_and_no_thread_is_refused(self):
        r = self.dry("Linus", "hi", "--new")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("+15554440001, +15554440002", r.stderr)

    def test_several_numbers_picks_the_one_with_a_thread(self):
        r = self.dry("Grace, Ada", "hi", "--new")
        self.assertIn("Grace Hopper <+15550001111>", r.stdout, r.stderr)

    def test_same_person_twice_is_refused(self):
        r = self.dry("Alan, 555 000 2222", "hi", "--new")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("twice", r.stderr)

    def test_unknown_name_and_bad_number(self):
        self.assertIn("No contact named", self.dry("Zed", "hi", "--new").stderr)
        self.assertIn("country code", self.dry("12345", "hi", "--new").stderr)

    def test_new_needs_text_and_people(self):
        self.assertIn("must start with text", self.dry("Alan, Ada, Grace", "", "--new").stderr)
        self.assertIn("not a chat guid", self.dry("any;+;chat123", "hi", "--new").stderr)

    def test_read_mode_refuses_new(self):
        self.set_mode("read")
        r = self.run_cli("send", "+15551234567", "hi", "--new")
        self.assertIn("disabled", r.stderr)


class NewConversationUnit(unittest.TestCase):
    def test_sendable_handle(self):
        h = imsg.sendable_handle
        self.assertEqual(h("(555) 123-4567"), "+15551234567")
        self.assertEqual(h("1-555-123-4567"), "+15551234567")
        self.assertEqual(h("+44 20 7946 0958"), "+442079460958")
        self.assertEqual(h("Bob@Example.COM"), "bob@example.com")
        for bad in ("12345", "020 7946 0958", "Grace", "a@b", ""):
            self.assertIsNone(h(bad), bad)

    def test_compose_url_encodes_body(self):
        u = imsg.compose_url(["+15551234567", "a@b.co"], "hi & bye\nok?")
        self.assertEqual(u, "sms://open?addresses=+15551234567,a@b.co&body=hi%20%26%20bye%0Aok%3F")

    def test_confirm_matches_exact_member_set(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "chat.db")
            db = sqlite3.connect(path)
            db.executescript("""
            create table handle(ROWID integer primary key, id text);
            create table chat(ROWID integer primary key, guid text);
            create table chat_handle_join(chat_id int, handle_id int);
            create table message(ROWID integer primary key, date int, is_from_me int, text text,
              attributedBody blob, error int default 0);
            create table chat_message_join(chat_id int, message_id int);
            insert into handle values (1,'+15550001111'),(2,'+15550002222'),(3,'+15550003333');
            insert into chat values (1,'any;+;big'),(2,'any;+;new');
            insert into chat_handle_join values (1,1),(1,2),(1,3),(2,1),(2,2);
            insert into message values (1,100,1,'hello',null,0),(2,100,1,'hello',null,0);
            insert into chat_message_join values (1,1),(2,2);
            """)
            db.commit()
            old, imsg.DB = imsg.DB, path
            try:
                st, _, cid, guid = imsg.confirm_new_in_db(["5550002222", "5550001111"], "hello", 50, 0)
                self.assertEqual((st, cid, guid), ("confirmed", 2, "any;+;new"))
                st, *_ = imsg.confirm_new_in_db(["5550001111"], "hello", 50, 0)
                self.assertEqual(st, "unconfirmed")
            finally:
                imsg.DB = old


class GroupNames(Base):
    def test_name_shows_in_dry_run(self):
        self.set_mode("hitl")
        r = self.run_cli("send", "Ada, Grace", "hi", "--new", "--name", "  Book   Club 2 ", "--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Group name: Book Club 2", r.stdout)

    def test_name_refusals(self):
        self.set_mode("hitl")
        self.assertIn("add --new", self.run_cli("send", "Ada, Grace", "hi", "--name", "X", "--dry-run").stderr)
        self.assertIn("two or more", self.run_cli("send", "Ada", "hi", "--new", "--name", "X", "--dry-run").stderr)
        self.assertIn("1-100", self.run_cli("send", "Ada, Grace", "hi", "--new", "--name", "x" * 101,
                                            "--dry-run").stderr)

    def test_panel_check_needs_every_recipient(self):
        recips = [("Grace Hopper", "+15550001111"), ("+15551234567", "+15551234567"), ("Ada", "ada@example.com")]
        lines = ["Grace Hopper", "+1 (555) 123-4567", "ada@example.com", "Add Member"]
        self.assertTrue(imsg.panel_shows(lines, recips))
        self.assertFalse(imsg.panel_shows(lines[:2], recips))
        self.assertFalse(imsg.panel_shows(["(555) 123"], [("+15551234567", "+15551234567")]))


if __name__ == "__main__":
    unittest.main()
