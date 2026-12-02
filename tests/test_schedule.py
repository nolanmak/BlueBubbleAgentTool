"""Scheduling tests (docs/specs/message-scheduling.md). Synthetic chat.db, temp config dirs, a fake
ssh that runs the "remote" side locally, and a stubbed deliver(); nothing is ever sent."""
import contextlib, datetime as dt, json, os, plistlib, subprocess, sys, tempfile, textwrap, unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_bluebubble import SCRIPT, build_fixture, imsg  # noqa: E402

UTC = dt.timezone.utc
try:
    from zoneinfo import ZoneInfo
    NY = ZoneInfo("America/New_York")
except Exception:  # pragma: no cover
    NY = None

FAKE_SSH = textwrap.dedent("""\
    import json, os, subprocess, sys
    args = sys.argv[1:]
    while args and args[0] == "-o":
        args = args[2:]
    host, cmd = args[0], args[1:]
    mode = os.environ.get("FAKE_SSH_MODE", "ok")
    if mode == "down":
        sys.stderr.write("ssh: connect to host mini: Connection refused"); sys.exit(255)
    if mode == "junk":
        print("zsh: no such file or directory"); sys.exit(127)
    if mode == "oldproto":
        print(json.dumps({"protocol": 0, "ok": True})); sys.exit(0)
    with open(os.environ["FAKE_SSH_LOG"], "a") as f:
        f.write(json.dumps(cmd) + "\\n")
    env = dict(os.environ, SSH_CONNECTION="100.64.0.1 5555 100.64.0.2 22",
               BUBBLE_CONFIG_DIR=os.environ["FAKE_REMOTE_CFG"])
    sys.exit(subprocess.run([os.path.expanduser(c) for c in cmd], env=env).returncode)
""")


def iso(t):
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@unittest.skipIf(NY is None, "zoneinfo unavailable")
class ParseAt(unittest.TestCase):
    now = dt.datetime(2026, 11, 29, 10, 0, tzinfo=NY)  # Sunday 10:00 EST

    def at(self, s, now=None):
        return imsg.parse_at(s, now=now or self.now, zone=NY).astimezone(NY)

    def test_absolute_forms(self):
        self.assertEqual(self.at("2026-11-30 09:00"), dt.datetime(2026, 11, 30, 9, 0, tzinfo=NY))
        self.assertEqual(self.at("2026-11-30T09:00"), dt.datetime(2026, 11, 30, 9, 0, tzinfo=NY))
        self.assertEqual(imsg.parse_at("2026-11-30T09:00-08:00", now=self.now, zone=NY),
                         dt.datetime(2026, 11, 30, 17, 0, tzinfo=UTC))

    def test_clock_times_pick_next_occurrence(self):
        self.assertEqual(self.at("11:30"), dt.datetime(2026, 11, 29, 11, 30, tzinfo=NY))
        self.assertEqual(self.at("09:00"), dt.datetime(2026, 11, 30, 9, 0, tzinfo=NY))  # already past today
        self.assertEqual(self.at("9am"), dt.datetime(2026, 11, 30, 9, 0, tzinfo=NY))
        self.assertEqual(self.at("9:30pm"), dt.datetime(2026, 11, 29, 21, 30, tzinfo=NY))
        self.assertEqual(self.at("12am"), dt.datetime(2026, 11, 30, 0, 0, tzinfo=NY))
        self.assertEqual(self.at("tomorrow 9am"), dt.datetime(2026, 11, 30, 9, 0, tzinfo=NY))
        self.assertEqual(self.at("tomorrow 07:15"), dt.datetime(2026, 11, 30, 7, 15, tzinfo=NY))

    def test_relative(self):
        self.assertEqual(self.at("+30m"), self.now + dt.timedelta(minutes=30))
        self.assertEqual(self.at("+2h"), self.now + dt.timedelta(hours=2))
        self.assertEqual(self.at("+1d"), dt.datetime(2026, 11, 30, 10, 0, tzinfo=NY))

    def test_plus_day_keeps_wall_clock_across_dst(self):
        before = dt.datetime(2027, 3, 13, 9, 0, tzinfo=NY)  # day before spring-forward
        self.assertEqual(self.at("+1d", now=before), dt.datetime(2027, 3, 14, 9, 0, tzinfo=NY))
        self.assertEqual(imsg.parse_at("+1d", now=before, zone=NY) - before.astimezone(UTC), dt.timedelta(hours=23))

    def test_dst_gap_refused_and_overlap_takes_first(self):
        with self.assertRaisesRegex(imsg.ScheduleError, "doesn't exist"):
            self.at("2027-03-14 02:30")
        t = imsg.parse_at("2026-11-29 01:30", now=dt.datetime(2026, 10, 1, tzinfo=NY), zone=NY)
        self.assertIsNotNone(t)
        t = imsg.parse_at("2027-11-07 01:30", now=self.now, zone=NY)
        self.assertEqual(t, dt.datetime(2027, 11, 7, 5, 30, tzinfo=UTC))  # EDT, the first 01:30

    def test_refusals(self):
        for bad in ("2026-11-28 09:00", "+400d", "9", "soon", "25:00", "13pm", "tomorrow"):
            with self.subTest(bad), self.assertRaises(imsg.ScheduleError):
                self.at(bad)


class QueueBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        build_fixture(self.tmp.name)
        self.cfg = os.path.join(self.tmp.name, "cfg")
        os.makedirs(self.cfg)
        stack = contextlib.ExitStack()
        for k, v in {"CFG_DIR": self.cfg, "CFG": os.path.join(self.cfg, "config.json"),
                     "LOG": os.path.join(self.cfg, "sent.log"), "DB": os.path.join(self.tmp.name, "chat.db")}.items():
            stack.enter_context(mock.patch.object(imsg, k, v))
        self.addCleanup(stack.close)
        self.addCleanup(self.tmp.cleanup)

    def entry(self, send_at, text="hi", eid=None):
        send_at = send_at if isinstance(send_at, dt.datetime) else imsg.utcnow() + send_at
        return {"id": eid or imsg.new_entry_id(send_at), "send_at": iso(send_at), "created_at": iso(imsg.utcnow()),
                "created_tz": "UTC", "who": "Grace", "to": "Grace Hopper", "guid": "any;-;+15550001111",
                "service": "iMessage", "text": text, "approved_by": "yolo", "origin": "test"}

    def add(self, delta, **kw):
        eid, created = imsg.q_enqueue(self.entry(delta, **kw))
        self.assertTrue(created)
        return eid

    def state(self, eid):
        return imsg.read_entry(eid)["state"]

    def run_due(self, outcome="confirmed", rc=0, calls=None):
        def fake(cid, guid, text):
            if calls is not None:
                calls.append((cid, guid, text))
            return [{"item": "text", "status": outcome, "osascript_rc": rc, "detail": ""}]
        return imsg.run_due(deliver_fn=fake)

    def logs(self):
        with open(imsg.LOG) as f:
            return [json.loads(l) for l in f]


class Config(QueueBase):
    def test_mode_change_keeps_schedule_block(self):
        imsg.update_cfg(lambda c: c.update(mode="hitl", schedule={"default_target": "mini", "targets": {}}))
        imsg.set_mode("yolo")
        c = imsg.load_cfg()
        self.assertEqual(c["mode"], "yolo")
        self.assertEqual(c["schedule"]["default_target"], "mini")

    def test_target_values_are_validated(self):
        imsg.update_cfg(lambda c: c.update(schedule={"targets": {
            "ok": {"ssh": "mini", "python": "/opt/homebrew/opt/python@3.14/bin/python3.14",
                   "bluebubble": "~/BlueBubbleAgentTool/skill/imessage/bluebubble.py"},
            "evil": {"ssh": "mini", "python": "/usr/bin/python3; rm -rf ~", "bluebubble": "x"},
            "evilhost": {"ssh": "-oProxyCommand=sh", "python": "/usr/bin/python3", "bluebubble": "x"}}}))
        self.assertEqual(imsg.resolve_target("ok")[0], "ok")
        self.assertEqual(imsg.resolve_target(None)[0], "local")
        for bad in ("evil", "evilhost", "missing"):
            with self.subTest(bad), self.assertRaises(imsg.ScheduleError):
                imsg.resolve_target(bad)


class Queue(QueueBase):
    def test_enqueue_is_idempotent_on_id(self):
        e = self.entry(dt.timedelta(hours=1))
        self.assertEqual(imsg.q_enqueue(e), (e["id"], True))
        self.assertEqual(imsg.q_enqueue(dict(e, text="changed")), (e["id"], False))
        self.assertEqual(imsg.read_entry(e["id"])["text"], "hi")

    def test_enqueue_refusals(self):
        for bad in (dict(self.entry(dt.timedelta(hours=1)), id="../../etc/x"),
                    dict(self.entry(dt.timedelta(hours=1)), text="  "),
                    dict(self.entry(dt.timedelta(hours=1)), files=["/tmp/x"]),
                    self.entry(-dt.timedelta(hours=2))):
            with self.subTest(bad.get("id")), self.assertRaises(imsg.ScheduleError):
                imsg.q_enqueue(bad)
        imsg.set_mode("read")
        with self.assertRaisesRegex(imsg.ScheduleError, "read"):
            imsg.q_enqueue(self.entry(dt.timedelta(hours=1)))

    def test_slightly_late_enqueue_accepted(self):  # slow dialog click: inside the grace window
        self.add(-dt.timedelta(minutes=2))

    def test_list_and_cancel(self):
        a, b = self.add(dt.timedelta(hours=1)), self.add(dt.timedelta(hours=2))
        imsg.q_cancel(a)
        entries, problems = imsg.q_list()
        self.assertEqual([(e["id"], e["state"]) for e in entries], [(a, "cancelled"), (b, "pending")])
        self.assertEqual(imsg.read_entry(a)["history"][-1]["state"], "cancelled")
        with self.assertRaisesRegex(imsg.ScheduleError, "already cancelled"):
            imsg.q_cancel(a)

    def test_unreadable_entry_is_skipped(self):
        eid = self.add(dt.timedelta(hours=1))
        with open(os.path.join(imsg.sched_dir(), "20260101-0000-abcdef.json"), "w") as f:
            f.write("{not json")
        open(os.path.join(imsg.sched_dir(), "20260101-0000-abcdef.json.tmp"), "w").close()
        self.assertEqual([e["id"] for e in imsg.q_list()[0]], [eid])


class RunDue(QueueBase):
    def test_due_entry_is_sent_once(self):
        due, later = self.add(-dt.timedelta(seconds=5), text="due"), self.add(dt.timedelta(hours=1))
        calls = []
        self.run_due(calls=calls)
        self.run_due(calls=calls)
        self.assertEqual(calls, [(2, "any;-;+15550001111", "due")])  # guid looked up locally (newest ROWID)
        self.assertEqual((self.state(due), self.state(later)), ("sent", "pending"))
        self.assertEqual([h["state"] for h in imsg.read_entry(due)["history"]], ["pending", "sending", "sent"])
        self.assertEqual(self.logs()[-1]["action"], "scheduled-send")

    def test_outcome_mapping(self):
        cases = [("error", 0, "failed"), ("unconfirmed", 1, "failed"), ("unconfirmed", 0, "unconfirmed"),
                 ("unconfirmed", None, "unconfirmed")]
        for outcome, rc, want in cases:
            with self.subTest(outcome=outcome, rc=rc):
                eid = self.add(-dt.timedelta(seconds=5))
                self.run_due(outcome=outcome, rc=rc)
                self.assertEqual(self.state(eid), want)

    def test_unknown_chat_fails_without_sending(self):
        e = dict(self.entry(-dt.timedelta(seconds=5)), guid="any;-;+19999999999")
        imsg.q_enqueue(e)
        calls = []
        self.run_due(calls=calls)
        self.assertEqual((calls, self.state(e["id"])), ([], "failed"))

    def test_late_entries(self):
        ok = self.add(-dt.timedelta(minutes=59))
        e = self.entry(-dt.timedelta(minutes=61))
        imsg.update_cfg(lambda c: c.update(schedule={"late_grace_minutes": 120}))
        imsg.q_enqueue(e)
        imsg.update_cfg(lambda c: c.update(schedule={"late_grace_minutes": 60}))
        self.run_due()
        self.assertEqual((self.state(ok), self.state(e["id"])), ("sent", "missed"))

    def test_read_mode_holds_sends(self):
        eid = self.add(-dt.timedelta(seconds=5))
        imsg.set_mode("read")
        calls = []
        self.assertEqual(self.run_due(calls=calls)["held"], [eid])
        self.assertEqual((calls, self.state(eid)), ([], "pending"))

    def test_stale_sending_becomes_unconfirmed_never_resent(self):
        eid = self.add(-dt.timedelta(seconds=5))
        e = imsg.read_entry(eid)
        imsg.write_entry(imsg.set_state(e, "sending"))
        calls = []
        self.run_due(calls=calls)
        self.assertEqual((calls, self.state(eid)), ([], "unconfirmed"))

    def test_cancel_before_send_wins_and_cancel_during_send_refused(self):
        eid = self.add(-dt.timedelta(seconds=5))
        imsg.q_cancel(eid)
        calls = []
        self.run_due(calls=calls)
        self.assertEqual((calls, self.state(eid)), ([], "cancelled"))

        eid2 = self.add(-dt.timedelta(seconds=5))
        seen = []

        def cancel_mid_send(cid, guid, text):
            with self.assertRaisesRegex(imsg.ScheduleError, "already sending"):
                imsg.q_cancel(eid2)
            seen.append(text)
            return [{"item": "text", "status": "confirmed", "osascript_rc": 0, "detail": ""}]
        imsg.run_due(deliver_fn=cancel_mid_send)
        self.assertEqual((seen, self.state(eid2)), (["hi"], "sent"))

    def test_second_runner_exits(self):
        eid = self.add(-dt.timedelta(seconds=5))
        with imsg.FileLock(".run.lock", blocking=False):
            calls = []
            self.assertIn("skipped", self.run_due(calls=calls))
            self.assertEqual(calls, [])
        self.assertEqual(self.state(eid), "pending")

    def test_heartbeat_and_pruning(self):
        old = self.add(dt.timedelta(hours=1))
        e = imsg.read_entry(old)
        e["state"] = "sent"
        e["history"].append({"time": iso(imsg.utcnow() - dt.timedelta(days=91)), "state": "sent"})
        imsg.write_entry(e)
        self.assertIsNone(imsg.heartbeat_age())
        self.run_due()
        self.assertLess(imsg.heartbeat_age(), 5)
        self.assertIsNone(imsg.read_entry(old))

    def test_probe_request_is_answered(self):
        open(os.path.join(imsg.sched_dir(), ".probe-request"), "w").close()
        with mock.patch.object(imsg, "run_probe") as probe:
            self.run_due()
        probe.assert_called_once()
        self.assertFalse(os.path.exists(os.path.join(imsg.sched_dir(), ".probe-request")))


class InstallRunner(QueueBase):
    def test_plist_is_valid_and_reinstall_is_safe(self):
        agents = os.path.join(self.tmp.name, "LaunchAgents")
        calls = os.path.join(self.tmp.name, "launchctl.log")
        stub = os.path.join(self.tmp.name, "launchctl")
        with open(stub, "w") as f:
            f.write(f"#!/bin/sh\necho \"$@\" >> {calls}\n")
        os.chmod(stub, 0o755)
        with mock.patch.object(imsg, "LAUNCH_AGENTS", agents), mock.patch.object(imsg, "LAUNCHCTL", [stub]):
            imsg.install_runner(sys.executable)
            r = imsg.install_runner(sys.executable)
        with open(r["plist"], "rb") as f:
            pl = plistlib.load(f)
        self.assertEqual(pl["Label"], "com.bluebubble.scheduler")
        self.assertEqual(pl["ProgramArguments"][-2:], ["schedule", "run-due"])
        self.assertEqual(pl["StartInterval"], 30)
        if sys.platform == "darwin":
            self.assertEqual(subprocess.run(["plutil", "-lint", r["plist"]], capture_output=True).returncode, 0)
        with open(calls) as f:
            log = f.read().split("\n")
        self.assertEqual(sum(l.startswith("bootout") for l in log), 2)
        self.assertEqual(sum(l.startswith("bootstrap") for l in log), 2)
        self.assertEqual(imsg.load_cfg()["mode"], "hitl")


class CLIBase(unittest.TestCase):
    """End to end through the real CLI: laptop config + a 'mini' whose ssh is faked locally."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        build_fixture(self.tmp.name)
        self.laptop = os.path.join(self.tmp.name, "laptop")
        self.mini = os.path.join(self.tmp.name, "mini")
        fake = os.path.join(self.tmp.name, "fake_ssh.py")
        with open(fake, "w") as f:
            f.write(FAKE_SSH)
        self.ssh_log = os.path.join(self.tmp.name, "ssh.log")
        self.env = dict(os.environ,
                        BUBBLE_DB=os.path.join(self.tmp.name, "chat.db"),
                        BUBBLE_ADDRESSBOOK=os.path.join(self.tmp.name, "Sources/*/AddressBook-v22.abcddb"),
                        BUBBLE_CONFIG_DIR=self.laptop, BUBBLE_DIALOG_TIMEOUT="1", TZ="America/New_York",
                        BUBBLE_SSH=f"{sys.executable} {fake}", FAKE_REMOTE_CFG=self.mini, FAKE_SSH_LOG=self.ssh_log)
        self.env.pop("SSH_CONNECTION", None)
        for d, mode in ((self.laptop, "yolo"), (self.mini, "hitl")):
            os.makedirs(os.path.join(d, "scheduled"))
            with open(os.path.join(d, "config.json"), "w") as f:
                json.dump({"mode": mode}, f)
            self.beat(d)
        with open(os.path.join(self.laptop, "config.json"), "w") as f:
            json.dump({"mode": "yolo", "schedule": {"default_target": "mini", "targets": {"mini": {
                "ssh": "mini", "python": sys.executable, "bluebubble": SCRIPT}}}}, f)

    def beat(self, d, age_s=0):
        with open(os.path.join(d, "scheduled", ".heartbeat"), "w") as f:
            json.dump({"time": iso(imsg.utcnow() - dt.timedelta(seconds=age_s))}, f)

    def cli(self, *args, stdin=None, **env):
        return subprocess.run([sys.executable, SCRIPT, *args], env=dict(self.env, **env), input=stdin,
                              capture_output=True, text=True)

    def queued(self, d):
        q = os.path.join(d, "scheduled")
        out = []
        for fn in sorted(os.listdir(q)):
            if fn.endswith(".json") and not fn.startswith("."):
                with open(os.path.join(q, fn)) as f:
                    out.append(json.load(f))
        return out



class CLI(CLIBase):
    def test_remote_add_queues_on_mini_verbatim(self):
        text = 'it\'s "on" $HOME `whoami` ; rm -rf ~ \\n literal\nreal newline 🚀'
        r = subprocess.run([sys.executable, SCRIPT, "schedule", "add", "Grace", "placeholder", "--at", "+1h", "--json"],
                           env=self.env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        # byte-for-byte: drive the wire directly with an awkward text
        with mock.patch.dict(os.environ, self.env), mock.patch.object(imsg, "SSH_CMD", self.env["BUBBLE_SSH"].split()):
            t = {"ssh": "mini", "python": sys.executable, "bluebubble": SCRIPT}
            e = {"id": imsg.new_entry_id(imsg.utcnow() + dt.timedelta(hours=2)), "text": text,
                 "send_at": iso(imsg.utcnow() + dt.timedelta(hours=2)), "guid": "any;-;+15550001111",
                 "who": "Grace", "to": "Grace Hopper", "service": "iMessage"}
            self.assertTrue(imsg.remote_call("mini", t, "enqueue", {"entry": e})["created"])
            self.assertFalse(imsg.remote_call("mini", t, "enqueue", {"entry": e})["created"])
        mini = self.queued(self.mini)
        self.assertEqual(len(mini), 2)
        self.assertEqual(self.queued(self.laptop), [])
        self.assertEqual(mini[0]["to"], "Grace Hopper")
        self.assertEqual(mini[0]["created_tz"], "America/New_York")
        self.assertIn(text, [m["text"] for m in mini])
        with open(self.ssh_log) as f:
            argvs = [json.loads(l) for l in f]
        for argv in argvs:  # only config values + fixed literals ever go on the remote command line
            self.assertEqual(argv[:4], [sys.executable, SCRIPT, "schedule", "remote"])
            self.assertIn(argv[4], ("preview", "enqueue"))
            self.assertEqual(len(argv), 5)

    def test_remote_list_and_cancel(self):
        r = self.cli("schedule", "add", "Grace", "hello", "--at", "tomorrow 9am", "--json")
        eid = json.loads(r.stdout)["id"]
        r = self.cli("schedule", "list")
        self.assertIn(eid, r.stdout)
        self.assertIn("EST", r.stdout)
        self.assertEqual(self.cli("schedule", "cancel", eid).returncode, 0)
        self.assertEqual(self.queued(self.mini)[0]["state"], "cancelled")
        self.assertNotEqual(self.cli("schedule", "cancel", "../../x").returncode, 0)

    def test_local_target(self):
        r = self.cli("schedule", "add", "Grace", "hi", "--at", "+10m", "--on", "local")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(self.queued(self.laptop)), 1)
        self.assertEqual(self.queued(self.mini), [])

    def test_dead_runner_refuses(self):
        self.beat(self.mini, age_s=600)
        r = self.cli("schedule", "add", "Grace", "hi", "--at", "+10m")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("hasn't run", r.stderr)
        self.assertEqual(self.queued(self.mini), [])
        os.remove(os.path.join(self.laptop, "scheduled", ".heartbeat"))
        r = self.cli("schedule", "add", "Grace", "hi", "--at", "+10m", "--on", "local")
        self.assertIn("never run", r.stderr)

    def test_unknown_recipient_on_remote(self):
        r = self.cli("schedule", "add", "Nobody Here", "hi", "--at", "+10m")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("wasn't found on mini", r.stderr)

    def test_wire_failures_are_loud_and_never_fall_back(self):
        for mode, needle in (("down", "Can't reach mini"), ("junk", "missing or broken"),
                             ("oldproto", "different version")):
            with self.subTest(mode):
                r = self.cli("schedule", "add", "Grace", "hi", "--at", "+10m", FAKE_SSH_MODE=mode)
                self.assertNotEqual(r.returncode, 0)
                self.assertIn(needle, r.stderr)
        self.assertEqual(self.queued(self.laptop), [])

    def test_read_mode_refuses_and_is_logged(self):
        with open(os.path.join(self.laptop, "config.json")) as f:
            c = json.load(f)
        c["mode"] = "read"
        with open(os.path.join(self.laptop, "config.json"), "w") as f:
            json.dump(c, f)
        r = self.cli("schedule", "add", "Grace", "hi", "--at", "+10m")
        self.assertIn("disabled", r.stderr)
        with open(os.path.join(self.laptop, "sent.log")) as f:
            last = json.loads(f.readlines()[-1])
        self.assertEqual((last["action"], last["status"]), ("schedule-add", "refused"))

    def test_hitl_dialog_timeout_queues_nothing(self):
        if sys.platform != "darwin":
            self.skipTest("needs osascript")
        with open(os.path.join(self.laptop, "config.json")) as f:
            c = json.load(f)
        c["mode"] = "hitl"
        with open(os.path.join(self.laptop, "config.json"), "w") as f:
            json.dump(c, f)
        r = self.cli("schedule", "add", "Grace", "hi", "--at", "+10m")
        self.assertIn("Not scheduled", r.stderr)
        self.assertEqual(self.queued(self.mini), [])

    def test_dry_run_queues_nothing(self):
        r = self.cli("schedule", "add", "Grace", "hi", "--at", "+10m", "--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Grace Hopper", r.stdout)
        self.assertEqual(self.queued(self.mini), [])

    def test_remote_ops_refuse_without_ssh(self):
        r = self.cli("schedule", "remote", "list", stdin='{"protocol": 1}')
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("only for calls over SSH", r.stderr)

    def test_remote_op_rejects_protocol_mismatch(self):
        r = self.cli("schedule", "remote", "list", stdin='{"protocol": 99}', SSH_CONNECTION="x")
        self.assertEqual(json.loads(r.stdout)["ok"], False)

    def test_remote_ops_hidden_from_help(self):
        self.assertNotIn("remote", self.cli("schedule", "--help").stdout)


class NewConversationSchedule(QueueBase):
    """Scheduled texts that start a new conversation or group (protocol 2 entries)."""

    def new_entry(self, delta=dt.timedelta(minutes=-1), **kw):
        e = self.entry(delta)
        e.update(guid=None, service="auto", to="Alan Turing, +15551234567",
                 recips=[["Alan Turing", "+15550002222"], ["+15551234567", "+15551234567"]], group_name="Trip")
        e.update(kw)
        return e

    def test_runner_starts_the_conversation_and_names_it(self):
        eid, _ = imsg.q_enqueue(self.new_entry())
        calls = []

        def fake_new(recips, text, svc, name):
            calls.append((recips, text, svc, name))
            return ({"item": "text", "status": "confirmed", "osascript_rc": 0, "detail": "",
                     "name_status": "named", "name_detail": ""}, 42, "any;+;fresh")
        s = imsg.run_due(deliver_fn=lambda *a: self.fail("guid path used"), deliver_new_fn=fake_new)
        self.assertEqual(s["sent"], [eid])
        self.assertEqual(calls, [([("Alan Turing", "+15550002222"), ("+15551234567", "+15551234567")],
                                  "hi", "auto", "Trip")])
        e = imsg.read_entry(eid)
        self.assertEqual((e["state"], e["result"]["guid"], e["result"]["name_status"]), ("sent", "any;+;fresh", "named"))
        self.assertEqual(self.logs()[-1]["name_status"], "named")

    def test_compose_left_open_is_unconfirmed_not_failed(self):
        eid, _ = imsg.q_enqueue(self.new_entry())
        imsg.run_due(deliver_new_fn=lambda *a: ({"item": "text", "status": "unconfirmed", "osascript_rc": None,
                                                  "detail": "no permission"}, None, None))
        self.assertEqual(self.state(eid), "unconfirmed")

    def test_bad_new_entries_refused(self):
        bad = [dict(recips=[["x", "555-1234"]]), dict(recips=[]), dict(recips="+15551234567"),
               dict(guid="any;-;+15550001111"), dict(service="sms"),
               dict(recips=[["Alan", "+15550002222"]], service="auto", group_name="Solo"),
               dict(group_name=" "), dict(group_name="x" * 101)]
        for kw in bad:
            with self.subTest(kw):
                with self.assertRaises(imsg.ScheduleError):
                    imsg.q_enqueue(self.new_entry(dt.timedelta(hours=1), **kw))
        with self.assertRaises(imsg.ScheduleError):  # only new groups can be named
            imsg.q_enqueue({**self.entry(dt.timedelta(hours=1)), "group_name": "X"})


class NewConversationCLI(CLIBase):
    def test_remote_new_group_is_resolved_on_mini_and_queued(self):
        r = self.cli("schedule", "add", "Alan, +1 555 123 4567", "trip?", "--at", "+1h", "--new",
                     "--name", "Road Trip", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        [e] = self.queued(self.mini)
        self.assertEqual(e["recips"], [["Alan Turing", "+15550002222"], ["+15551234567", "+15551234567"]])
        self.assertEqual((e["guid"], e["service"], e["group_name"]), (None, "auto", "Road Trip"))
        with open(self.ssh_log) as f:
            for argv in map(json.loads, f):
                self.assertEqual(len(argv), 5)

    def test_local_android_number_over_sms(self):
        r = self.cli("schedule", "add", "555 123 4567", "hey", "--at", "+1h", "--service", "sms", "--on", "local")
        self.assertEqual(r.returncode, 0, r.stderr)
        [e] = self.queued(self.laptop)
        self.assertEqual((e["service"], e["recips"]), ("sms", [["+15551234567", "+15551234567"]]))

    def test_dry_run_shows_name_and_service(self):
        r = self.cli("schedule", "add", "Alan, Grace", "x", "--at", "+1h", "--new", "--name", "Pals", "--dry-run")
        self.assertNotEqual(r.returncode, 0)  # Grace + Alan already have a group
        self.assertIn("already exists", r.stderr)
        r = self.cli("schedule", "add", "Ada, Grace", "x", "--at", "+1h", "--new", "--name", "Pals", "--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Group name: Pals", r.stdout)
        self.assertIn("To (new group): Ada Lovelace <ada@example.com>, Grace Hopper <+15550001111>", r.stdout)
        self.assertEqual(self.queued(self.mini), [])

    def test_name_needs_new(self):
        r = self.cli("schedule", "add", "Ada, Grace", "x", "--at", "+1h", "--name", "Pals")
        self.assertIn("add --new", r.stderr)

    def test_protocol_1_requests_still_work_and_cannot_carry_new_entries(self):
        e = {"id": imsg.new_entry_id(imsg.utcnow() + dt.timedelta(hours=1)), "text": "hi",
             "send_at": iso(imsg.utcnow() + dt.timedelta(hours=1)), "guid": None, "service": "auto",
             "recips": [["Ada", "ada@example.com"]]}
        env = dict(SSH_CONNECTION="x", BUBBLE_CONFIG_DIR=self.mini)
        r = self.cli("schedule", "remote", "enqueue", stdin=json.dumps({"protocol": 1, "entry": e}), **env)
        self.assertEqual((json.loads(r.stdout)["ok"], json.loads(r.stdout)["protocol"]), (False, 1))
        r = self.cli("schedule", "remote", "list", stdin='{"protocol": 1}', **env)
        self.assertEqual((json.loads(r.stdout)["ok"], json.loads(r.stdout)["protocol"]), (True, 1))
        r = self.cli("schedule", "remote", "enqueue", stdin=json.dumps({"protocol": 2, "entry": e}), **env)
        self.assertTrue(json.loads(r.stdout)["ok"], r.stdout)


if __name__ == "__main__":
    unittest.main()
