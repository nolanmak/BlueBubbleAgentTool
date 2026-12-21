#!/usr/bin/env python3
"""iMessage CLI over ~/Library/Messages/chat.db.

  bluebubble.py chats  [--limit 20]
  bluebubble.py read   <who> [--limit 50] [--since 7d]
  bluebubble.py search <text> [--who X] [--limit 30] [--since 30d]
  bluebubble.py unread [--limit 30]
  bluebubble.py send   <who> [text] [--file PATH ...] [--new [--name N]] [--service sms|rcs|imessage] [--dry-run]
  bluebubble.py mode   [read|hitl|yolo]             # show / change write mode
  bluebubble.py schedule add|list|cancel|setup|doctor|install-runner|run-due ...
  bluebubble.py wa chats|read|search|send|link|status|logout ... # WhatsApp (see whatsapp/)
  --json on any command for machine output.
"""
import argparse, datetime as dt, glob, json, os, re, shlex, sqlite3, subprocess, sys, time, urllib.parse

DB = os.path.expanduser(os.environ.get("BUBBLE_DB", "~/Library/Messages/chat.db"))
AB = os.path.expanduser(os.environ.get("BUBBLE_ADDRESSBOOK", "~/Library/Application Support/AddressBook/Sources/*/AddressBook-v22.abcddb"))
EPOCH = dt.datetime(2001, 1, 1, tzinfo=dt.timezone.utc)
CFG_DIR = os.path.expanduser(os.environ.get("BUBBLE_CONFIG_DIR", "~/.config/bluebubble"))
CFG = os.path.join(CFG_DIR, "config.json")
LOG = os.path.join(CFG_DIR, "sent.log")
MODES = ("read", "hitl", "yolo")  # strictest first
SEND_TIMEOUT = int(os.environ.get("BUBBLE_SEND_TIMEOUT", "60"))
CONFIRM_WAIT = int(os.environ.get("BUBBLE_CONFIRM_WAIT", "20"))
DIALOG_TIMEOUT = int(os.environ.get("BUBBLE_DIALOG_TIMEOUT", "120"))


def connect():
    return sqlite3.connect(f"file:{DB}?mode=ro", uri=True)


def messages_permission_denied(error):
    if sys.platform != "darwin":
        return False
    # Older Python versions expose the message but omit sqlite_errorcode.
    code = getattr(error, "sqlite_errorcode", 0) & 0xff
    detail = str(error).casefold()
    if code in (sqlite3.SQLITE_AUTH, sqlite3.SQLITE_PERM) or detail == "authorization denied":
        return True
    if code not in (sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_IOERR) and detail != "unable to open database file":
        return False
    # SQLite can hide the filesystem error behind a generic open or I/O error.
    try:
        with open(DB, "rb"):
            return False
    except PermissionError:
        return True
    except OSError:
        return False


def messages_host_app():
    """Look for an app bundle executable in the process ancestry."""
    pid = os.getppid()
    while pid > 1:
        try:
            result = subprocess.run(
                ["/bin/ps", "-ww", "-p", str(pid), "-o", "ppid=", "-o", "comm="],
                capture_output=True, text=True, check=True, timeout=1)
            parent, executable = result.stdout.strip().split(maxsplit=1)
            parent = int(parent)
        except (OSError, subprocess.SubprocessError, ValueError):
            return None
        match = re.fullmatch(r"(/.+?\.app)/Contents/MacOS/[^/]+", executable)
        if match:
            bundle = match.group(1)
            # An embedded helper or app does not establish the responsible app.
            if ".app/" not in bundle:
                return os.path.basename(bundle)[:-4]
        if parent == pid:
            return None
        pid = parent
    return None


def messages_database_error(error):
    if not messages_permission_denied(error):
        return ("messages_database_error",
                f"Can't read the Messages database at {DB} ({error}). "
                "Check that the path points to a valid Messages chat.db.")
    host = messages_host_app()
    app = host or "the app you used to launch the agent or this command (for example, your terminal)"
    return ("messages_permission_denied",
            "macOS denied access to the local Messages store. "
            f"In System Settings → Privacy & Security → Full Disk Access, enable access for {app}. "
            "You may need to quit and reopen that app before retrying.")


def offer_full_disk_access_settings():
    if not (sys.stdin.isatty() and sys.stderr.isatty()):
        return
    print("Open Full Disk Access settings? [y/N] ", end="", file=sys.stderr, flush=True)
    try:
        answer = input().strip().casefold()
    except (EOFError, KeyboardInterrupt):
        print(file=sys.stderr)
        return
    if answer in ("y", "yes"):
        try:
            subprocess.run(["/usr/bin/open", "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles"],
                           check=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            print("Could not open System Settings. Open it manually using the steps above.", file=sys.stderr)


def norm(h):
    if not h:
        return ""
    if "@" in h:
        return h.lower()
    d = re.sub(r"\D", "", h)
    return d[-10:]


def load_contacts():
    names = {}
    for path in glob.glob(AB):
        try:
            c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            people = {r[0]: " ".join(x for x in r[1:] if x) or None for r in c.execute(
                "select Z_PK, ZFIRSTNAME, ZLASTNAME from ZABCDRECORD")}
            orgs = dict(c.execute("select Z_PK, ZORGANIZATION from ZABCDRECORD"))
            for owner, val in list(c.execute("select ZOWNER, ZFULLNUMBER from ZABCDPHONENUMBER")) + \
                    list(c.execute("select ZOWNER, ZADDRESS from ZABCDEMAILADDRESS")):
                n = people.get(owner) or orgs.get(owner)
                if n and val:
                    names.setdefault(norm(val), n)
        except sqlite3.Error:
            pass
    return names


def decode_body(blob):
    """Pull plain text out of an NSAttributedString typedstream blob."""
    if not blob:
        return None
    i = blob.find(b"NSString")
    if i < 0:
        return None
    j = blob.find(b"\x2b", i)  # '+' marks the string
    if j < 0:
        return None
    j += 1
    n = blob[j]
    if n == 0x81:
        n = int.from_bytes(blob[j + 1:j + 3], "little"); j += 3
    elif n == 0x82:
        n = int.from_bytes(blob[j + 1:j + 5], "little"); j += 5
    else:
        j += 1
    return blob[j:j + n].decode("utf-8", "replace")


def ts(v):
    if not v:
        return None
    sec = v / 1e9 if v > 1e12 else v
    return (EPOCH + dt.timedelta(seconds=sec)).astimezone()


def since_to_apple(s):
    if not s:
        return None
    m = re.fullmatch(r"(\d+)([hdw])", s)
    if m:
        delta = dt.timedelta(**{{"h": "hours", "d": "days", "w": "weeks"}[m[2]]: int(m[1])})
        t = dt.datetime.now(dt.timezone.utc) - delta
    else:
        t = dt.datetime.fromisoformat(s).astimezone(dt.timezone.utc)
    return int((t - EPOCH).total_seconds() * 1e9)


def split_people(who):
    return [p.strip() for p in re.split(r"\s*(?:,|\+|&)\s*", who) if p.strip()]


class Ctx:
    """chat.db and Contacts are opened on first use, so commands that never read messages
    (schedule list/cancel/doctor, mode) work without Full Disk Access."""
    @property
    def db(self):
        if not hasattr(self, "_db"):
            self._db = connect()
        return self._db

    @property
    def names(self):
        if not hasattr(self, "_names"):
            self._names = load_contacts()
        return self._names

    def name(self, handle):
        return self.names.get(norm(handle)) or handle

    def chat_label(self, chat_id):
        row = self.db.execute("select display_name, chat_identifier from chat where ROWID=?", (chat_id,)).fetchone()
        if row and row[0]:
            return row[0]
        hs = [r[0] for r in self.db.execute(
            "select h.id from chat_handle_join j join handle h on h.ROWID=j.handle_id where j.chat_id=?", (chat_id,))]
        if hs:
            return ", ".join(self.name(h) for h in hs)
        return row[1] if row else "?"

    def members(self):
        if not hasattr(self, "_members"):
            self._members = {}
            for cid, h in self.db.execute(
                    "select j.chat_id, h.id from chat_handle_join j join handle h on h.ROWID=j.handle_id"):
                self._members.setdefault(cid, []).append(h)
        return self._members

    def person_matches(self, q, handle):
        q = q.strip().lower()
        qn = norm(q) if re.search(r"\d{4}", q) else None
        return bool(q) and (q in self.name(handle).lower() or q == handle.lower() or bool(qn and qn == norm(handle)))

    def most_recent(self, ids):
        return self.db.execute(
            f"select cmj.chat_id from chat_message_join cmj join message m on m.ROWID=cmj.message_id "
            f"where cmj.chat_id in ({','.join(map(str, ids))}) order by m.date desc limit 1").fetchone()[0]

    def match_chats(self, who):
        """Chat ROWIDs whose name, participants, or identifier match `who`.
        "A, B" (or "A + B") means chats that include every named person."""
        people = split_people(who)
        if len(people) > 1:
            return {cid for cid, hs in self.members().items()
                    if all(any(self.person_matches(q, h) for h in hs) for q in people)}
        w = who.lower()
        wn = norm(who) if re.search(r"\d{4}", who) else None
        out = set()
        for cid, dn, ident in self.db.execute("select ROWID, display_name, chat_identifier from chat"):
            if (dn and w in dn.lower()) or (ident and w in ident.lower()) or (wn and wn in norm(ident or "")):
                out.add(cid)
        for cid, h in self.db.execute(
                "select j.chat_id, h.id from chat_handle_join j join handle h on h.ROWID=j.handle_id"):
            if w in self.name(h).lower() or w in h.lower() or (wn and wn == norm(h)):
                out.add(cid)
        return out


MSG_SQL = """
select m.ROWID, m.date, m.is_from_me, m.text, m.attributedBody, h.id, cmj.chat_id,
       m.cache_has_attachments, m.is_read, m.associated_message_type
from message m
join chat_message_join cmj on cmj.message_id = m.ROWID
left join handle h on h.ROWID = m.handle_id
"""


def attachments_for(ctx, message_id):
    out = []
    for name, path, mime, size in ctx.db.execute(
            "select a.transfer_name, a.filename, a.mime_type, a.total_bytes from attachment a "
            "join message_attachment_join j on j.attachment_id = a.ROWID where j.message_id = ?", (message_id,)):
        out.append({"name": name, "path": os.path.expanduser(path) if path else None, "mime": mime, "bytes": size})
    return out


def row_to_msg(ctx, r):
    text = r[3] or decode_body(r[4]) or ""
    text = text.replace("\ufffc", "").strip()
    atts = attachments_for(ctx, r[0]) if r[7] else []
    if atts:
        tag = " ".join(f"[attachment: {a['name'] or 'unnamed'}]" for a in atts)
        text = f"{text} {tag}".strip()
    elif r[7]:
        text = f"{text} [attachment]".strip()
    t = ts(r[1])
    msg = {
        "id": r[0], "time": t.isoformat(timespec="minutes") if t else None,
        "from": "me" if r[2] else ctx.name(r[5]), "chat": ctx.chat_label(r[6]),
        "text": text, "read": bool(r[8]) or bool(r[2]),
    }
    if atts:
        msg["attachments"] = atts
    return msg


def print_msgs(msgs, as_json, show_chat=True):
    if as_json:
        print(json.dumps(msgs, ensure_ascii=False, indent=1)); return
    for m in msgs:
        chat = f" [{m['chat']}]" if show_chat else ""
        print(f"{m['time'][:16].replace('T', ' ')}{chat} {m['from']}: {m['text'].replace(chr(10), ' ⏎ ')}")


def cmd_chats(ctx, a):
    rows = ctx.db.execute("""
        select cmj.chat_id, max(m.date) d from chat_message_join cmj
        join message m on m.ROWID=cmj.message_id group by cmj.chat_id order by d desc limit ?""", (a.limit,)).fetchall()
    out = []
    for cid, d in rows:
        last = ctx.db.execute(MSG_SQL + " where cmj.chat_id=? and m.associated_message_type=0 order by m.date desc limit 1",
                              (cid,)).fetchone()
        m = row_to_msg(ctx, last) if last else {"text": "", "from": ""}
        out.append({"chat": ctx.chat_label(cid), "members": [ctx.name(h) for h in ctx.members().get(cid, [])], "guid": ctx.db.execute("select guid from chat where ROWID=?", (cid,)).fetchone()[0], "last": ts(d).isoformat(timespec="minutes"),
                    "preview": f"{m['from']}: {m['text'][:80].replace(chr(10), ' ')}"})
    if a.json:
        print(json.dumps(out, ensure_ascii=False, indent=1))
    else:
        for c in out:
            who = ", ".join(c["members"])
            extra = f"  ({who})" if c["members"] and who != c["chat"] else ""
            print(f"{c['last'][:16].replace('T', ' ')}  {c['chat']}{extra}\n    {c['preview']}")


def query_msgs(ctx, where, params, limit):
    sql = MSG_SQL + " where m.associated_message_type=0 " + where + " order by m.date desc limit ?"
    rows = ctx.db.execute(sql, (*params, limit)).fetchall()
    return [row_to_msg(ctx, r) for r in reversed(rows)]


def chat_filter(ctx, who):
    ids = ctx.match_chats(who)
    if not ids:
        sys.exit(f"No chat matches '{who}'. Try `bluebubble.py chats`.")
    return f" and cmj.chat_id in ({','.join(map(str, ids))})", []


def cmd_read(ctx, a):
    where, params = chat_filter(ctx, a.who)
    s = since_to_apple(a.since)
    if s:
        where += " and m.date >= ?"; params.append(s)
    print_msgs(query_msgs(ctx, where, params, a.limit), a.json)


def cmd_search(ctx, a):
    where, params = (chat_filter(ctx, a.who) if a.who else ("", []))
    s = since_to_apple(a.since)
    if s:
        where += " and m.date >= ?"; params.append(s)
    needle = a.text.lower()
    sql = MSG_SQL + " where m.associated_message_type=0 " + where + " order by m.date desc"
    hits = []
    for r in ctx.db.execute(sql, params):
        t = r[3] or decode_body(r[4]) or ""
        if needle in t.lower():
            hits.append(row_to_msg(ctx, r))
            if len(hits) >= a.limit:
                break
    print_msgs(list(reversed(hits)), a.json)


def cmd_unread(ctx, a):
    print_msgs(query_msgs(ctx, " and m.is_read=0 and m.is_from_me=0", [], a.limit), a.json)


# ---------- write path ----------

def load_cfg():
    try:
        with open(CFG) as f:
            c = json.load(f)
        return c if isinstance(c, dict) else {}
    except (OSError, ValueError):
        return {}


def write_json_atomic(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def update_cfg(fn):
    """Read-modify-write the whole config, so one writer never drops another's keys."""
    os.makedirs(CFG_DIR, exist_ok=True)
    c = load_cfg()
    fn(c)
    write_json_atomic(CFG, c)


def get_mode():
    m = load_cfg().get("mode")
    return m if m in MODES else "hitl"


def set_mode(m):
    update_cfg(lambda c: c.__setitem__("mode", m))


def osa(script, *args):
    r = subprocess.run(["osascript", "-e", script, *args], capture_output=True, text=True)
    return r.returncode, r.stdout.strip(), r.stderr.strip()


def dialog_script(ok, timeout, dialog=None):
    """AppleScript for the approval dialog. `dialog` lets tests stub out the real display dialog."""
    dialog = dialog or (f'display dialog (item 2 of argv) with title (item 1 of argv) '
                        f'buttons {{"Don\'t {ok}", "{ok}"}} default button "{ok}" '
                        f'with icon caution giving up after {timeout}')
    return f"""on run argv
  activate
  try
    set r to {dialog}
  on error errMsg number errNum
    return "error:" & errNum & " " & errMsg
  end try
  if gave up of r then return "timeout"
  return "button:" & (button returned of r)
end run"""


def human_confirm(title, body, ok="Send", dialog=None):
    """Native macOS dialog. Returns (status, detail): approved | declined | timeout | error."""
    t0 = time.time()
    rc, out, err = osa(dialog_script(ok, DIALOG_TIMEOUT, dialog), title, body)
    human_confirm.elapsed = round(time.time() - t0, 1)
    if rc != 0:
        return "error", err or f"osascript exit {rc}"
    human_confirm.raw = out
    if out == f"button:{ok}":
        return "approved", ""
    if out == f"button:Don't {ok}":
        return "declined", ""
    if out == "timeout":
        return "timeout", ""
    return "error", f"dialog returned {out!r}"


def log_attempt(**fields):
    os.makedirs(CFG_DIR, exist_ok=True)
    with open(LOG, "a") as f:
        f.write(json.dumps({"time": dt.datetime.now().astimezone().isoformat(timespec="seconds"), **fields},
                           ensure_ascii=False) + "\n")


def cmd_mode(ctx, a):
    cur = get_mode()
    if not a.new:
        print(cur); return
    if MODES.index(a.new) > MODES.index(cur):
        status, detail = human_confirm(
            "iMessage write mode", f"Allow Claude to change iMessage mode from {cur} to {a.new}?", ok="Allow")
        log_attempt(action="mode", from_mode=cur, to_mode=a.new, status=status, detail=detail,
                    dialog_s=human_confirm.elapsed)
        if status != "approved":
            sys.exit(f"Mode change to {a.new} not approved ({status}{': ' + detail if detail else ''}); still {cur}.")
    set_mode(a.new)
    print(f"mode: {cur} -> {a.new}")


def loose(name):
    """Case-, emoji- and punctuation-insensitive form of a group name."""
    return " ".join(re.sub(r"[^\w\s]", " ", name.casefold()).split())


def resolve_one_chat(ctx, who):
    """Strict matching for sends. "Name" → that person's 1:1 chat or a group with that name.
    "A, B" → the group whose members are exactly A and B (each name must match one member)."""
    members = ctx.members()
    people = split_people(who)
    ids = []
    if len(people) > 1:
        supersets = []
        for cid, hs in members.items():
            if not all(any(ctx.person_matches(q, h) for h in hs) for q in people):
                continue
            exact = len(hs) == len(people) and all(any(ctx.person_matches(q, h) for q in people) for h in hs)
            (ids if exact else supersets).append(cid)
        if not ids:
            hint = ""
            if supersets:
                opts = "\n  ".join(f"{ctx.chat_label(i)} [{', '.join(ctx.name(h) for h in members[i])}]  "
                                   f"guid={ctx.db.execute('select guid from chat where ROWID=?', (i,)).fetchone()[0]}"
                                   for i in supersets[:15])
                hint = f"\nGroups that also include other people (send by guid if you mean one):\n  {opts}"
            sys.exit(f"No group has exactly: {', '.join(people)}.{hint}\n"
                     f"To start a new group with them, add --new.")
    else:
        for cid, dn in ctx.db.execute("select ROWID, display_name from chat"):
            hs = members.get(cid, [])
            if dn:
                if loose(who) and loose(who) == loose(dn):
                    ids.append(cid)
            elif len(hs) == 1 and ctx.person_matches(who, hs[0]):
                ids.append(cid)
        if not ids:
            sys.exit(f"No 1:1 chat or group named '{who}'. For a group, list its members: \"A, B\". "
                     f"To text someone you have no thread with (any phone, Android included), add --new.")
    if len(ids) > 1:
        # same people on several services (iMessage/SMS/RCS): pick the most recently used chat
        sets = {frozenset(ctx.name(h) for h in members.get(i, [])) for i in ids}
        if len(sets) == 1:
            ids = [ctx.most_recent(ids)]
        else:
            opts = "\n  ".join(f"{ctx.chat_label(i)} [{', '.join(ctx.name(h) for h in members.get(i, []))}]" for i in ids[:15])
            sys.exit(f"'{who}' matches {len(ids)} different chats; be more specific:\n  {opts}")
    guid, svc = ctx.db.execute("select guid, service_name from chat where ROWID=?", (ids[0],)).fetchone()
    return ids[0], guid, svc


SEND_FILE_SCRIPT = """on run argv
  set f to POSIX file (item 1 of argv)
  tell application "Messages" to send f to chat id (item 2 of argv)
end run"""
MAX_FILE_BYTES = 100 * 1024 * 1024
STAGING = os.path.expanduser(os.environ.get("BUBBLE_STAGING", "~/Library/Messages/Attachments/bluebubble"))


def stage_file(path):
    """Messages can't read files from most locations (fails with error 25), so copy the file
    into its own attachments folder first. The copy is kept: the sent message points at it."""
    import shutil, uuid
    d = os.path.join(STAGING, str(uuid.uuid4()))
    os.makedirs(d)
    dest = os.path.join(d, os.path.basename(path))
    shutil.copy2(path, dest)
    return dest


def confirm_file_in_db(chat_id, name, after_ns, wait_s):
    """Wait for our outgoing attachment to finish transferring (state 5) or fail."""
    deadline = time.time() + wait_s
    seen = False
    while True:
        db = connect()
        rows = db.execute(
            "select a.transfer_state, m.error from attachment a "
            "join message_attachment_join j on j.attachment_id = a.ROWID "
            "join message m on m.ROWID = j.message_id "
            "join chat_message_join cmj on cmj.message_id = m.ROWID "
            "where cmj.chat_id=? and m.is_from_me=1 and m.date>=? and a.transfer_name=?",
            (chat_id, after_ns, name)).fetchall()
        db.close()
        for state, err in rows:
            seen = True
            if err:
                return "error", f"Messages error {err} for {name}"
            if state == 5:
                return "confirmed", ""
            if state == 6:
                return "error", f"transfer failed for {name}"
        if time.time() >= deadline:
            return "unconfirmed", (f"{name} still transferring after {wait_s}s" if seen
                                   else f"{name} not in chat.db after {wait_s}s")
        time.sleep(1)


def human_size(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


SEND_SCRIPT = """on run argv
  tell application "Messages" to send (item 1 of argv) to chat id (item 2 of argv)
end run"""


def confirm_in_db(chat_id, text, after_ns, wait_s):
    """Poll chat.db for our outgoing message; osascript's exit code alone isn't proof of a send."""
    deadline = time.time() + wait_s
    while True:
        db = connect()
        for t, body, sent, err in db.execute(
                "select m.text, m.attributedBody, m.is_sent, m.error from message m "
                "join chat_message_join cmj on cmj.message_id = m.ROWID "
                "where cmj.chat_id=? and m.is_from_me=1 and m.date>=?", (chat_id, after_ns)):
            if (t or decode_body(body) or "").strip() == text.strip():
                return ("error" if err else "confirmed"), (f"chat.db error {err}" if err else "")
        db.close()
        if time.time() >= deadline:
            return "unconfirmed", f"not in chat.db after {wait_s}s"
        time.sleep(1)


def run_osa(script, *args):
    try:
        r = subprocess.run(["osascript", "-e", script, "--", *args],
                           capture_output=True, text=True, timeout=SEND_TIMEOUT)
        return r.returncode, r.stderr.strip()
    except subprocess.TimeoutExpired:
        return None, f"osascript timed out after {SEND_TIMEOUT}s (often a pending macOS Automation prompt)"


def deliver(cid, guid, items):
    """Send items (("text", str) | ("file", path)) in order to chat `cid`/`guid`, confirming each in
    chat.db. Stops at the first item that isn't confirmed, so nothing is retried blindly.
    Returns one result dict per attempted item. Does not log; callers do."""
    results = []
    for kind, payload in items:
        start_ns = int((dt.datetime.now(dt.timezone.utc) - EPOCH).total_seconds() * 1e9) - 5 * 10**9
        if kind == "text":
            item = "text"
            rc, err = run_osa(SEND_SCRIPT, payload, guid)
            status, detail = confirm_in_db(cid, payload, start_ns, CONFIRM_WAIT if rc in (0, None) else 3)
        else:
            item = os.path.basename(payload)
            rc, err = run_osa(SEND_FILE_SCRIPT, stage_file(payload), guid)
            status, detail = confirm_file_in_db(cid, item, start_ns,
                                                max(CONFIRM_WAIT, 60) if rc in (0, None) else 3)
        if status != "confirmed" and err:
            detail = f"{err}; {detail}"
        results.append({"item": item, "status": status, "osascript_rc": rc, "detail": detail})
        if status != "confirmed":
            break
    return results


# ---------- new conversations: people with no thread yet, new groups, forced service ----------

SERVICES = ("auto", "imessage", "sms", "rcs")
SEND_PARTICIPANT_SCRIPT = """on run argv
  tell application "Messages"
    set svc to item 3 of argv
    if svc is "sms" then
      set acct to 1st account whose service type = SMS
    else if svc is "rcs" then
      set acct to 1st account whose service type = RCS
    else
      set acct to 1st account whose service type = iMessage
    end if
    send (item 1 of argv) to participant (item 2 of argv) of acct
  end tell
end run"""
# Presses Return in Messages only if the focused field holds exactly our text, so a stray
# keystroke can never send something else (another chat's draft, the To: field).
COMPOSE_SEND_SCRIPT = """on run argv
  set want to item 1 of argv
  tell application "Messages" to activate
  tell application "System Events"
    tell process "Messages"
      repeat 30 times
        if frontmost then exit repeat
        delay 0.1
      end repeat
      if not frontmost then return "notfront"
      set got to ""
      repeat 30 times
        try
          set got to value of (value of attribute "AXFocusedUIElement")
        end try
        considering case
          if got is want then exit repeat
        end considering
        delay 0.2
      end repeat
      considering case
        if got is not want then return "mismatch"
      end considering
      key code 36
    end tell
  end tell
  return "pressed"
end run"""
COMPOSE_DELAY = float(os.environ.get("BUBBLE_COMPOSE_DELAY", "2"))


def sendable_handle(s):
    """A phone number or email in the form Messages addresses, or None. Bare 10-digit numbers
    are taken as US/Canada (+1); other countries need a leading +."""
    s = (s or "").strip()
    if "@" in s:
        return s.lower() if re.fullmatch(r"[^@\s,;]+@[^@\s,;]+\.[^@\s,;]+", s) else None
    if not re.fullmatch(r"\+?[\d\s().\-]+", s):
        return None
    d = re.sub(r"\D", "", s)
    if s.startswith("+"):
        return "+" + d if 7 <= len(d) <= 15 else None
    if len(d) == 10:
        return "+1" + d
    if len(d) == 11 and d[0] == "1":
        return "+" + d
    return None


def load_cards():
    """[(name, [phone/email as stored])] per Contacts card."""
    cards = []
    for path in glob.glob(AB):
        try:
            c = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            recs = {r[0]: (" ".join(x for x in r[1:3] if x) or r[3]) for r in c.execute(
                "select Z_PK, ZFIRSTNAME, ZLASTNAME, ZORGANIZATION from ZABCDRECORD")}
            vals = {}
            for owner, val in list(c.execute("select ZOWNER, ZFULLNUMBER from ZABCDPHONENUMBER")) + \
                    list(c.execute("select ZOWNER, ZADDRESS from ZABCDEMAILADDRESS")):
                if recs.get(owner) and val:
                    vals.setdefault(owner, []).append(val)
            cards += [(recs[o], v) for o, v in vals.items()]
        except sqlite3.Error:
            pass
    return cards


def resolve_recipient(ctx, q):
    """One person for a new conversation → (label, handle). A phone number or email is used as
    given. A name must match exactly one Contacts card; if that card has several numbers, the one
    with the most recent 1:1 thread wins, and with no thread the send fails listing them."""
    h = sendable_handle(q)
    if h:
        return ctx.name(h), h
    if re.fullmatch(r"\+?[\d\s().\-]+", q.strip()):
        raise SystemExit(f"Can't use '{q}' as a phone number. Give 10 digits for US/Canada, "
                         f"or +<country code> for anywhere else.")
    ql = q.strip().casefold()
    hits = [(n, v) for n, v in load_cards() if ql in n.casefold()]
    exact = [(n, v) for n, v in hits if n.casefold() == ql]
    hits = exact or hits
    names = sorted({n for n, _ in hits})
    if not hits:
        raise SystemExit(f"No contact named '{q}'. Give their phone number or email instead.")
    if len(names) > 1 or len(hits) > 1:
        raise SystemExit(f"'{q}' matches {len(hits)} contacts ({', '.join(names[:10])}); use the full name or a number.")
    name, raw = hits[0]
    handles, seen = [], set()
    for v in raw:
        s = sendable_handle(v)
        if s and norm(s) not in seen:
            seen.add(norm(s))
            handles.append(s)
    if not handles:
        raise SystemExit(f"{name}'s contact card has no number or email Messages can use "
                         f"({', '.join(raw)}). Give their number with +<country code>.")
    if len(handles) > 1:
        ones = [cid for cid, hs in ctx.members().items()
                if len(hs) == 1 and norm(hs[0]) in seen]
        if not ones:
            raise SystemExit(f"{name} has several numbers/emails and no thread to pick from: "
                             f"{', '.join(handles)}. Use one of them instead of the name.")
        recent = norm(ctx.members()[ctx.most_recent(ones)][0])
        handles = [x for x in handles if norm(x) == recent]
    return name, handles[0]


def compose_url(handles, text):
    from urllib.parse import quote
    return "sms://open?addresses=" + ",".join(quote(h, safe="+@.") for h in handles) + "&body=" + quote(text, safe="")


def confirm_new_in_db(norms, text, after_ns, wait_s):
    """Wait for our outgoing text to show up in a chat whose members are exactly `norms`.
    Returns (status, detail, chat ROWID, chat guid)."""
    want = frozenset(norms)
    deadline = time.time() + wait_s
    while True:
        db = connect()
        try:
            for cid, guid, t, body, err in db.execute(
                    "select c.ROWID, c.guid, m.text, m.attributedBody, m.error from message m "
                    "join chat_message_join cmj on cmj.message_id = m.ROWID join chat c on c.ROWID = cmj.chat_id "
                    "where m.is_from_me=1 and m.date>=? order by m.date desc", (after_ns,)).fetchall():
                if (t or decode_body(body) or "").strip() != text.strip():
                    continue
                hs = frozenset(norm(r[0]) for r in db.execute(
                    "select h.id from chat_handle_join j join handle h on h.ROWID=j.handle_id where j.chat_id=?", (cid,)))
                if hs == want:
                    if err:
                        return "error", f"chat.db error {err}", cid, guid
                    return "confirmed", "", cid, guid
        finally:
            db.close()
        if time.time() >= deadline:
            return "unconfirmed", f"not in chat.db after {wait_s}s", None, None
        time.sleep(1)


def deliver_new(recips, text, service, name=None):
    """Start (or continue) the conversation with exactly `handles` by sending `text`.
    service auto → Messages' compose window, which picks iMessage or SMS/RCS per recipient the way
    it does when you type a message yourself; this is the only way to start a group.
    service sms|rcs|imessage (one person only) → AppleScript to that account; no UI involved.
    With `name`, the new group is then named (name_group); the outcome is in result["name_status"].
    Returns (result dict, chat ROWID or None, chat guid or None)."""
    handles = [h for _, h in recips]
    start_ns = int((dt.datetime.now(dt.timezone.utc) - EPOCH).total_seconds() * 1e9) - 5 * 10**9
    norms = [norm(h) for h in handles]
    if service != "auto":
        rc, err = run_osa(SEND_PARTICIPANT_SCRIPT, text, handles[0], service)
        if rc not in (0, None) and "account" in err.lower():
            err += (f" (no {service.upper()} account in Messages: turn on Text Message Forwarding for this Mac "
                    f"on your iPhone: Settings → Apps → Messages → Text Message Forwarding)")
        status, detail, cid, guid = confirm_new_in_db(norms, text, start_ns, CONFIRM_WAIT if rc in (0, None) else 3)
        how = f"AppleScript ({service})"
    else:
        try:
            subprocess.run(["open", "-b", "com.apple.MobileSMS", compose_url(handles, text)],
                           capture_output=True, text=True, timeout=30, check=True)
        except (OSError, subprocess.SubprocessError) as e:
            return {"item": "text", "status": "error", "osascript_rc": None,
                    "detail": f"couldn't open a Messages compose window: {e}"}, None, None
        time.sleep(COMPOSE_DELAY)
        rc, out, err = osa_args(COMPOSE_SEND_SCRIPT, text)
        pressed = rc == 0 and out == "pressed"
        how = "compose window"
        if pressed:
            status, detail, cid, guid = confirm_new_in_db(norms, text, start_ns, CONFIRM_WAIT)
        else:
            why = ("Messages didn't come to the front" if out == "notfront" else
                   "the compose field didn't hold the expected text" if out == "mismatch" else
                   f"no permission to press Send ({err or out}). Grant your terminal Accessibility "
                   f"(System Settings → Privacy & Security → Accessibility) and allow it to control System Events")
            print(f"Couldn't press Send automatically: {why}.\nThe message is waiting in a Messages compose "
                  f"window. Press Send there within {DIALOG_TIMEOUT}s, or close it to cancel.", file=sys.stderr)
            status, detail, cid, guid = confirm_new_in_db(norms, text, start_ns, DIALOG_TIMEOUT)
            if status != "confirmed":
                detail = f"{why}; {detail}; the compose window may still be open in Messages"
        if not pressed:
            rc, err = None, ""
    if status != "confirmed" and err:
        detail = f"{err}; {detail}"
    res = {"item": "text", "status": status, "osascript_rc": rc, "detail": detail, "via": how}
    if name and status == "confirmed":
        res["name_status"], res["name_detail"] = name_group(cid, recips, name)
    return res, cid, guid


# Group names: Messages' AppleScript `name` is read-only, so the name is set through the Details panel
# with Accessibility. Two steps, with a check between them: open Details and read what it shows, confirm
# in Python that it is this group (every recipient appears), and only then type the name.
# Both scripts look only inside the Details popover, never the whole window: the sidebar lists every
# conversation, so a check against the whole window would always "find" the recipients.
FIND_POPOVER = """on findPopover(w)
  tell application "System Events"
    repeat with el in (UI elements of w)
      try
        if role of el is "AXPopover" then return el
      end try
    end repeat
    repeat with el in (entire contents of w)
      try
        if role of el is "AXPopover" then return el
      end try
    end repeat
  end tell
  return missing value
end findPopover
"""
DETAILS_SCRIPT = FIND_POPOVER + """on run argv
  tell application "Messages" to activate
  tell application "System Events"
    tell process "Messages"
      repeat 30 times
        if frontmost then exit repeat
        delay 0.1
      end repeat
      if not frontmost then return "notfront"
      set opened to false
      repeat with mb in menu bar items of menu bar 1
        try
          repeat with mi in menu items of menu 1 of mb
            set n to name of mi
            if n is not missing value and (n contains "Details" or n contains "Get Info") then
              if enabled of mi then
                click mi
                set opened to true
              end if
              exit repeat
            end if
          end repeat
        end try
        if opened then exit repeat
      end repeat
      if not opened then
        repeat with b in (buttons of toolbar 1 of front window)
          set d to ""
          try
            set d to (description of b) as text
          end try
          if d contains "Details" or d contains "Info" then
            click b
            set opened to true
            exit repeat
          end if
        end repeat
      end if
      if not opened then return "nodetails"
      set pop to missing value
      repeat 10 times
        delay 0.3
        set pop to my findPopover(front window)
        if pop is not missing value then exit repeat
      end repeat
      if pop is missing value then return "nopanel"
      set out to {}
      repeat with el in (entire contents of pop)
        repeat with k in {"AXValue", "AXTitle", "AXDescription"}
          try
            set v to value of attribute (k as text) of el
            if v is not missing value and (v as text) is not "" then set end of out to (v as text)
          end try
        end repeat
      end repeat
      set AppleScript's text item delimiters to linefeed
      return "ok" & linefeed & (out as text)
    end tell
  end tell
end run"""
SET_NAME_SCRIPT = FIND_POPOVER + """on run argv
  set newName to item 1 of argv
  tell application "System Events"
    tell process "Messages"
      if not frontmost then return "notfront"
      set pop to my findPopover(front window)
      if pop is missing value then return "nopanel"
      set fld to missing value
      repeat with el in (entire contents of pop)
        try
          if role of el is "AXTextField" then
            set hint to ""
            try
              set hint to (value of attribute "AXPlaceholderValue" of el) as text
            end try
            try
              set hint to hint & " " & ((description of el) as text)
            end try
            if hint contains "name" then
              set fld to el
              exit repeat
            end if
          end if
        end try
      end repeat
      if fld is missing value then
        key code 53
        return "nofield"
      end if
      set focused of fld to true
      set value of fld to newName
      delay 0.3
      key code 36
      delay 0.5
      key code 53
    end tell
  end tell
  return "set"
end run"""


def panel_shows(lines, recips):
    """Does the Details panel text mention every recipient (contact name, email, or phone digits)?"""
    low = [l.casefold() for l in lines]
    digits = [re.sub(r"\D", "", l) for l in lines]
    for label, h in recips:
        ok = any(label.casefold() in l for l in low) or ("@" in h and any(h in l for l in low)) or \
            ("@" not in h and any(norm(h) in d for d in digits if len(d) >= 10))
        if not ok:
            return False
    return True


def display_names():
    db = connect()
    try:
        return dict(db.execute("select ROWID, display_name from chat"))
    finally:
        db.close()


def name_group(cid, recips, name, wait_s=None):
    """Name the just-created group `cid`. Returns (status, detail): named | skipped | unconfirmed | error.
    Never types a name unless the open Details panel shows every recipient."""
    wait_s = CONFIRM_WAIT if wait_s is None else wait_s
    before = display_names()
    rc, out, err = osa_args(DETAILS_SCRIPT)
    if rc != 0 or not out.startswith("ok"):
        why = {"notfront": "Messages didn't come to the front", "nopanel": "the Details panel didn't open",
               "nodetails": "couldn't find Messages' Details command"}.get(out, err or out)
        return "skipped", f"{why}. Name it in Messages: open the group, click Details, type the name"
    if not panel_shows(out.splitlines()[1:], recips):
        osa_args('tell application "System Events" to key code 53')
        return "skipped", ("the open Details panel isn't clearly this group, so no name was typed. "
                           "Name it in Messages: open the group, click Details, type the name")
    rc, out, err = osa_args(SET_NAME_SCRIPT, name)
    if rc != 0 or out != "set":
        return "skipped", f"no group-name field in Details ({err or out}). Name it in Messages yourself"
    deadline = time.time() + wait_s
    while True:
        after = display_names()
        if after.get(cid) == name:
            return "named", ""
        wrong = [k for k, v in after.items() if v == name and before.get(k) != name and k != cid]
        if wrong:
            return "error", (f"the name went to another chat (ROWID {wrong[0]}), not the new group. "
                             f"Check that chat in Messages and change its name back")
        if time.time() >= deadline:
            return "unconfirmed", f"name typed but not in chat.db after {wait_s}s; check the group in Messages"
        time.sleep(1)


def osa_args(script, *args):
    try:
        r = subprocess.run(["osascript", "-e", script, "--", *args],
                           capture_output=True, text=True, timeout=SEND_TIMEOUT)
        return r.returncode, r.stdout.strip(), r.stderr.strip()
    except subprocess.TimeoutExpired:
        return None, "", f"osascript timed out after {SEND_TIMEOUT}s (often a pending macOS permission prompt)"


SVC_NOTE = {"auto": "iMessage or SMS/RCS, as Messages decides", "imessage": "iMessage",
            "sms": "SMS (green bubble)", "rcs": "RCS (green bubble)"}


def plan_new(ctx, who, service, new, text, name=None):
    """Resolve and check the recipients of a new conversation. Exits (SystemExit) on any problem.
    Returns {recips: [(label, handle)], handles, kind, label, service, name}."""
    service = service or "auto"
    people = split_people(who)
    if len(people) > 1 and service != "auto":
        sys.exit("--service works for one person only; a group's service is picked by Messages.")
    if name is not None:
        name = " ".join(name.split())
        if len(people) < 2:
            sys.exit("--name is for new groups (two or more people).")
        if not name or len(name) > 100:
            sys.exit("--name must be 1-100 characters.")
    if not text.strip():
        sys.exit("A new conversation must start with text; files can follow in the same send.")
    recips = [resolve_recipient(ctx, p) for p in people]
    norms = [norm(h) for _, h in recips]
    if len(set(norms)) != len(norms):
        sys.exit("The same person is listed twice: " + ", ".join(f"{n} <{h}>" for n, h in recips))
    if len(recips) > 1:
        for cid, hs in ctx.members().items():
            if len(hs) > 1 and {norm(h) for h in hs} == set(norms):
                g = ctx.db.execute("select guid from chat where ROWID=?", (cid,)).fetchone()[0]
                sys.exit(f"A group with exactly these people already exists: {ctx.chat_label(cid)} (guid={g}). "
                         f"Send to it without --new; Messages would post there anyway.")
    kind = "new group" if len(recips) > 1 else "new conversation" if new else "direct"
    label = ", ".join(n if n == h else f"{n} <{h}>" for n, h in recips)
    return {"recips": recips, "handles": [h for _, h in recips], "kind": kind, "label": label,
            "service": service, "name": name}


def new_summary_lines(pl):
    lines = [f"To ({pl['kind']}): {pl['label']}"]
    if pl.get("name"):
        lines.append(f"Group name: {pl['name']}")
    return lines + [f"Via: {SVC_NOTE[pl['service']]}"]


def send_new(ctx, a, mode, base, files, text):
    pl = plan_new(ctx, a.who, a.service, a.new, text, a.name)
    recips, service, label = pl["recips"], pl["service"], pl["label"]
    base.update(to=label, handles=pl["handles"], service=service, group_name=pl["name"], text=text,
                files=[f for f, _ in files], action="send-new")
    lines = new_summary_lines(pl) + ["", text]
    lines += [f"📎 {os.path.basename(f)} ({human_size(n)})" for f, n in files]
    summary = "\n".join(lines)
    if a.dry_run:
        print(f"[dry-run, mode={mode}] would send ->\n{summary}"); return
    if mode == "hitl":
        status, detail = human_confirm("Claude wants to send an iMessage", summary)
        if status != "approved":
            log_attempt(**base, status=status, detail=detail, dialog_s=human_confirm.elapsed,
                        dialog_raw=getattr(human_confirm, "raw", None))
            sys.exit(f"Not sent: approval dialog {status}{': ' + detail if detail else ''}.")
    first, cid, guid = deliver_new(recips, text, service, pl["name"])
    results = [first]
    if first["status"] == "confirmed" and files:
        results += deliver(cid, guid, [("file", f) for f, _ in files])
    overall = results[-1]["status"]
    sent = [r["item"] for r in results if r["status"] == "confirmed"]
    skipped = [os.path.basename(f) for f, _ in files[len(results) - 1:]]
    log_attempt(**base, guid=guid, status=overall, items=results, skipped=skipped, detail=results[-1]["detail"],
                dialog_s=getattr(human_confirm, "elapsed", None) if mode == "hitl" else None)
    naming = ""
    if first.get("name_status") == "named":
        naming = f" Named the group \"{pl['name']}\"."
    elif first.get("name_status"):
        naming = f"\nSent, but the group wasn't named: {first['name_detail']}"
    if overall == "confirmed":
        print(f"Sent to {label} (confirmed in chat.db): {', '.join(sent)}. Chat guid: {guid}.{naming}")
        if first.get("name_status") not in (None, "named"):
            sys.exit(2)
        return
    last = results[-1]
    msg = (f"{'Not confirmed' if overall == 'unconfirmed' else 'Failed'}: {last['item']}: {last['detail']}."
           + (f" Already sent: {', '.join(sent)}." if sent else "")
           + (f" Not attempted: {', '.join(skipped)}." if skipped else ""))
    if overall == "unconfirmed":
        msg += " It may still arrive. Check `bluebubble.py read` before retrying."
    sys.exit(msg)


def cmd_send(ctx, a):
    mode = get_mode()
    base = {"action": "send", "mode": mode, "who": a.who}
    if mode == "read":
        log_attempt(**base, status="refused", detail="read mode")
        sys.exit("Write mode is 'read': sending is disabled. The user can enable it with `bluebubble.py mode hitl`.")
    files = []
    for f in a.file or []:
        f = os.path.abspath(os.path.expanduser(f))
        if not os.path.isfile(f):
            sys.exit(f"Not a file: {f}")
        size = os.path.getsize(f)
        if size > MAX_FILE_BYTES:
            sys.exit(f"{os.path.basename(f)} is {human_size(size)}; iMessage's limit is {human_size(MAX_FILE_BYTES)}.")
        files.append((f, size))
    if a.name and not a.new:
        sys.exit("--name is for new groups; add --new.")
    if a.new or a.service:
        if a.who.startswith("any;"):
            sys.exit("--new/--service take people (names, numbers, emails), not a chat guid.")
        return send_new(ctx, a, mode, base, files, (a.text or "").replace("\\n", "\n"))
    if a.who.startswith("any;"):
        row = ctx.db.execute("select ROWID, guid, service_name from chat where guid=?", (a.who,)).fetchone()
        if not row:
            sys.exit(f"No chat with guid {a.who}")
        cid, guid, svc = row
    else:
        cid, guid, svc = resolve_one_chat(ctx, a.who)
    label = ctx.chat_label(cid)
    text = (a.text or "").replace("\\n", "\n")
    if not text.strip() and not files:
        sys.exit("Refusing to send an empty message.")
    base.update(to=label, guid=guid, text=text, files=[f for f, _ in files])
    lines = [f"To: {label} ({svc})", ""]
    if text.strip():
        lines.append(text)
    lines += [f"📎 {os.path.basename(f)} ({human_size(n)})" for f, n in files]
    summary = "\n".join(lines)
    if a.dry_run:
        print(f"[dry-run, mode={mode}] would send ->\n{summary}"); return
    if mode == "hitl":
        status, detail = human_confirm("Claude wants to send an iMessage", summary)
        if status != "approved":
            log_attempt(**base, status=status, detail=detail, dialog_s=human_confirm.elapsed,
                        dialog_raw=getattr(human_confirm, "raw", None))
            sys.exit(f"Not sent: approval dialog {status}{': ' + detail if detail else ''}.")
    dialog_s = getattr(human_confirm, "elapsed", None) if mode == "hitl" else None

    items = ([("text", text)] if text.strip() else []) + [("file", f) for f, _ in files]
    results = deliver(cid, guid, items)
    overall = results[-1]["status"]
    sent = [r["item"] for r in results if r["status"] == "confirmed"]
    skipped = ["text" if k == "text" else os.path.basename(p) for k, p in items[len(results):]]
    log_attempt(**base, status=overall, items=results, skipped=skipped, dialog_s=dialog_s,
                detail=results[-1]["detail"])
    if overall == "confirmed":
        print(f"Sent to {label} (confirmed in chat.db): {', '.join(sent)}.")
        return
    last = results[-1]
    msg = (f"{'Not confirmed' if overall == 'unconfirmed' else 'Failed'}: {last['item']}: {last['detail']}."
           + (f" Already sent: {', '.join(sent)}." if sent else "")
           + (f" Not attempted: {', '.join(skipped)}." if skipped else ""))
    if overall == "unconfirmed":
        msg += " It may still arrive. Check `bluebubble.py read` before retrying."
    sys.exit(msg)


# ---------- WhatsApp (whatsapp/ builds wa-bridge, a linked device on whatsmeow) ----------

WA_DB = os.path.expanduser(os.environ.get(
    "BUBBLE_WA_DB", "~/Library/Group Containers/group.net.whatsapp.WhatsApp.shared/ChatStorage.sqlite"))
WA_CONTACTS = os.path.expanduser(os.environ.get(
    "BUBBLE_WA_CONTACTS", os.path.join(os.path.dirname(WA_DB), "ContactsV2.sqlite")))
WA_BRIDGE = os.path.expanduser(os.environ.get(
    "BUBBLE_WA_BRIDGE", os.path.join(os.path.dirname(os.path.realpath(__file__)), "bin", "wa-bridge")))
WA_SEND_TIMEOUT = int(os.environ.get("BUBBLE_WA_SEND_TIMEOUT", "600"))
WA_SESSION = os.path.expanduser(os.environ.get("BUBBLE_WA_SESSION", os.path.join(CFG_DIR, "whatsapp", "session.db")))
WA_LOCK_WAIT = float(os.environ.get("BUBBLE_WA_LOCK_WAIT", "120"))
WA_LOCK_STALE = WA_SEND_TIMEOUT + 300  # a lock older than any send could take was left by a crash
WA_NOT_LINKED = 3
INVISIBLE = dict.fromkeys(map(ord, "‎‏‪‫‬‭‮⁦⁧⁨⁩"))
PHONE_RE = re.compile(r"^\+?[0-9 ()\-.]{7,}$")


def wa_connect():
    if not os.path.exists(WA_DB):
        sys.exit(f"WhatsApp's chat database isn't at {WA_DB}. Is the WhatsApp Mac app installed and signed in?")
    return sqlite3.connect(f"file:{WA_DB}?mode=ro", uri=True)


def wa_chats():
    """Chats in the WhatsApp Mac app you can send to, newest first."""
    db = wa_connect()
    try:
        rows = db.execute("""select ZPARTNERNAME, ZCONTACTJID, ZSESSIONTYPE, ZLASTMESSAGEDATE from ZWACHATSESSION
            where coalesce(ZREMOVED,0)=0 and ZSESSIONTYPE in (0,1) and ZCONTACTJID is not null
              and ZCONTACTJID not like '%@broadcast' and ZCONTACTJID!='0@s.whatsapp.net'
            order by ZLASTMESSAGEDATE desc""").fetchall()
    except sqlite3.Error as e:
        sys.exit(f"Can't read WhatsApp's chat database ({e}).")
    return [{"name": (n or "").translate(INVISIBLE).strip(), "jid": j, "kind": "group" if t == 1 else "person",
             "last": dt.datetime.fromtimestamp((d or 0) + EPOCH.timestamp()).astimezone().isoformat(timespec="minutes")}
            for n, j, t, d in rows]


def cmd_wa_chats(ctx, a):
    out = wa_chats()[:a.limit]
    if a.json:
        print(json.dumps(out, ensure_ascii=False, indent=1)); return
    for c in out:
        label = c["name"] or "(unnamed group)"
        print(f"{c['last'][:16].replace('T', ' ')}  {label}  [{c['kind']}]  {c['jid']}")


def wa_resolve(who):
    """Strict: a chat ID, a phone number, or a chat whose whole name matches (ignoring case and emoji)."""
    if "@" in who:
        hit = next((c for c in wa_chats() if c["jid"] == who), None)
        return hit or {"name": who, "jid": who, "kind": "group" if who.endswith("@g.us") else "person"}
    if PHONE_RE.match(who.strip()):
        num = "+" + re.sub(r"\D", "", who)
        return {"name": num, "jid": num, "kind": "person"}
    hits = [c for c in wa_chats() if c["name"] and loose(c["name"]) == loose(who)]
    if not hits:
        sys.exit(f"No WhatsApp chat named '{who}'. Names must match in full; see `bluebubble.py wa chats`.")
    if len(hits) > 1:
        opts = "\n  ".join(f"{c['name']}  {c['jid']}" for c in hits)
        sys.exit(f"'{who}' matches {len(hits)} WhatsApp chats; send to one by its ID:\n  {opts}")
    return hits[0]


# ---------- WhatsApp reading (the WhatsApp Mac app's own database, read-only) ----------

WA_SYSTEM_TYPES = (6, 10)  # joins, renames, "messages are encrypted": nobody said these
WA_MEDIA = {1: "image", 2: "video", 3: "voice message", 4: "contact", 5: "location", 8: "document", 11: "gif",
            15: "sticker"}
WA_MSG_SQL = """select m.Z_PK, m.ZMESSAGEDATE, m.ZISFROMME, m.ZTEXT, m.ZMESSAGETYPE, m.ZFROMJID, g.ZMEMBERJID,
      s.ZPARTNERNAME, s.ZCONTACTJID, s.ZSESSIONTYPE, mi.ZTITLE, mi.ZMEDIALOCALPATH, mi.ZVCARDSTRING, mi.ZFILESIZE
    from ZWAMESSAGE m join ZWACHATSESSION s on s.Z_PK = m.ZCHATSESSION
    left join ZWAGROUPMEMBER g on g.Z_PK = m.ZGROUPMEMBER
    left join ZWAMEDIAITEM mi on mi.Z_PK = m.ZMEDIAITEM
    where s.ZSESSIONTYPE in (0,1) and m.ZMESSAGETYPE not in (6,10)"""


def wa_clean(name):
    return (name or "").translate(INVISIBLE).strip()


def wa_names(db):
    """WhatsApp ID -> name. A name you saved wins over the display name the person chose."""
    names = {}

    def learn(db, sql):
        try:
            for jid, name in db.execute(sql):
                if jid and wa_clean(name):
                    names[jid] = wa_clean(name)
        except sqlite3.Error:
            pass  # older or newer WhatsApp without this table: fall back to what the others give

    learn(db, "select ZJID, ZPUSHNAME from ZWAPROFILEPUSHNAME")
    learn(db, "select ZMEMBERJID, ZCONTACTNAME from ZWAGROUPMEMBER")
    if os.path.exists(WA_CONTACTS):
        try:
            ab = sqlite3.connect(f"file:{WA_CONTACTS}?mode=ro", uri=True)
        except sqlite3.Error:
            return names
        learn(ab, "select ZLID, ZFULLNAME from ZWAADDRESSBOOKCONTACT")
        learn(ab, "select ZWHATSAPPID, ZFULLNAME from ZWAADDRESSBOOKCONTACT")
    return names


def wa_name(names, jid):
    if not jid:
        return "unknown"
    if jid in names:
        return names[jid]
    num, _, server = jid.partition("@")
    return "+" + num if server == "s.whatsapp.net" and num.isdigit() else jid


def wa_row_to_msg(names, r, media_root):
    pk, date, from_me, text, mtype, from_jid, member_jid, partner, chat_jid, stype, title, path, mime, size = r
    text = (text or title or "").strip()
    text = re.sub(r"@(\d{5,})", lambda m: "@" + next(
        (names[j] for j in (m[1] + "@lid", m[1] + "@s.whatsapp.net") if j in names), m[1]), text)
    if mtype in WA_MEDIA:
        text = f"{text} [{WA_MEDIA[mtype]}]".strip()
    elif mtype == 14 and not text:
        text = "[deleted message]"
    if not text:
        return None  # polls, calls and other kinds this reader doesn't understand
    chat = wa_clean(partner) or chat_jid
    if from_me:
        who = "me"
    elif stype == 1:
        who = wa_name(names, member_jid or (from_jid if from_jid != chat_jid else None))
    else:
        who = wa_clean(partner) or wa_name(names, chat_jid)
    t = dt.datetime.fromtimestamp((date or 0) + EPOCH.timestamp()).astimezone()
    msg = {"id": pk, "time": t.isoformat(timespec="minutes"), "from": who, "chat": chat, "text": text}
    if path:
        msg["attachments"] = [{"name": os.path.basename(path), "path": os.path.join(media_root, path),
                               "mime": mime if mtype != 4 else None, "bytes": size}]
    return msg


def wa_read_chat(who):
    """A chat to read: its ID, its whole name, or (unlike sending) any part of its name."""
    if "@" in who:
        return who
    chats = [c for c in wa_chats() if c["name"]]
    q = loose(who)
    hits = [c for c in chats if loose(c["name"]) == q] or [c for c in chats if q and q in loose(c["name"])]
    if not hits:
        sys.exit(f"No WhatsApp chat matches '{who}'. See `bluebubble.py wa chats`.")
    if len(hits) > 1:
        opts = "\n  ".join(f"{c['name']}  {c['jid']}" for c in hits)
        sys.exit(f"'{who}' matches {len(hits)} WhatsApp chats; narrow the name or read one by its ID:\n  {opts}")
    return hits[0]["jid"]


def wa_messages(a, who, needle=None):
    where, params = "", []
    if who:
        where += " and s.ZCONTACTJID = ?"; params.append(wa_read_chat(who))
    since = since_to_apple(a.since)
    if since:
        where += " and m.ZMESSAGEDATE >= ?"; params.append(since / 1e9)
    db = wa_connect()
    media_root = os.path.join(os.path.dirname(WA_DB), "Message")
    out = []
    try:
        names = wa_names(db)
        for r in db.execute(WA_MSG_SQL + where + " order by m.ZMESSAGEDATE desc, m.Z_PK desc", params):
            if len(out) >= a.limit:
                break
            if needle and needle not in f"{r[3] or ''} {r[10] or ''}".casefold():
                continue
            msg = wa_row_to_msg(names, r, media_root)
            if msg:
                out.append(msg)
    except sqlite3.Error as e:
        sys.exit(f"Can't read WhatsApp's chat database ({e}).")
    return list(reversed(out))


def cmd_wa_read(ctx, a):
    print_msgs(wa_messages(a, a.who), a.json)


def cmd_wa_search(ctx, a):
    print_msgs(wa_messages(a, a.who, a.text.casefold()), a.json)


def bridge_path():
    if not os.access(WA_BRIDGE, os.X_OK):
        sys.exit(f"wa-bridge isn't built ({WA_BRIDGE}). Run ./install.sh in the BlueBubbleAgentTool repo (needs Go).")
    return WA_BRIDGE


class HubError(Exception):
    pass


class WAHub:
    """One linked device shared by several Macs. Its keys change with every send, so the Mac that
    sends must start from the newest copy. The hub (an always-on Mac) holds the master copy: a send
    locks it, downloads the keys, sends, uploads the keys, and unlocks. On the hub itself (no hub
    set) a send only takes the same lock, so it never overlaps a send from another Mac."""

    def __init__(self, dest):
        self.dest = dest
        self.base = '"$HOME/.config/bluebubble/whatsapp"' if dest else shlex.quote(os.path.dirname(WA_SESSION))
        self.held = False

    def sh(self, script, data=None):
        cmd = ([*SSH_CMD, "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", self.dest, script] if self.dest
               else ["sh", "-c", script])
        try:
            r = subprocess.run(cmd, input=data, capture_output=True, timeout=120)
        except subprocess.TimeoutExpired:
            raise HubError(f"Can't reach the WhatsApp key hub ({self.dest}): no answer in 120s.")
        if self.dest and r.returncode == 255:
            raise HubError(f"Can't reach the WhatsApp key hub ({self.dest}): "
                           f"{r.stderr.decode(errors='replace').strip()[-200:]}")
        return r.returncode, r.stdout, r.stderr.decode(errors="replace").strip()

    def owner(self, upload_failed=False):
        return json.dumps({"host": os.uname().nodename, "time": time.time(), "upload_failed": upload_failed})

    def acquire(self):
        b, deadline = self.base, time.time() + WA_LOCK_WAIT
        while True:
            rc, out, err = self.sh(f"mkdir -p {b} && mkdir {b}/hub.lock 2>/dev/null && "
                                   f"printf %s {shlex.quote(self.owner())} > {b}/hub.lock/owner.json && echo ACQUIRED"
                                   f" || cat {b}/hub.lock/owner.json 2>/dev/null")
            if out.startswith(b"ACQUIRED"):
                self.held = True
                return
            try:
                info = json.loads(out)
            except ValueError:
                info = {"time": time.time()}  # just created by someone else; owner not written yet
            if info.get("upload_failed"):
                raise HubError(f"{info.get('host', 'Another Mac')} sent a WhatsApp message but couldn't upload its "
                               f"keys, so the hub's keys are out of date. On that Mac, run `bluebubble.py wa hub --push`.")
            if time.time() - info.get("time", 0) > WA_LOCK_STALE:
                self.sh(f"rm -rf {b}/hub.lock")
                continue
            if time.time() >= deadline:
                raise HubError(f"another Mac is sending on WhatsApp ({info.get('host', '?')}); try again in a minute.")
            time.sleep(1)

    def release(self):
        if self.held:
            self.sh(f"rm -rf {self.base}/hub.lock")
            self.held = False

    def pull(self):
        if not self.dest:
            return
        rc, out, err = self.sh(f"cat {self.base}/session.db")
        if rc != 0 or not out:
            raise HubError(f"The hub ({self.dest}) has no WhatsApp keys: {err or 'empty'}. "
                           f"On a linked Mac, run `bluebubble.py wa hub --push`.")
        os.makedirs(os.path.dirname(WA_SESSION), mode=0o700, exist_ok=True)
        tmp = WA_SESSION + ".pull"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(out)
        os.chmod(tmp, 0o600)
        os.replace(tmp, WA_SESSION)

    def push(self):
        """Upload this Mac's keys. On failure the lock stays, marked, so no Mac sends with stale keys."""
        if not self.dest:
            return None
        with open(WA_SESSION, "rb") as f:
            data = f.read()
        b = self.base
        rc, out, err = self.sh(f"umask 077 && mkdir -p {b} && cat > {b}/session.db.up && "
                               f"mv {b}/session.db.up {b}/session.db", data)
        if rc != 0:
            try:
                self.sh(f"mkdir -p {b}/hub.lock && printf %s {shlex.quote(self.owner(True))} > {b}/hub.lock/owner.json")
            except HubError:
                pass
            self.held = False  # deliberately left locked
            return err or f"exit {rc}"
        return None


def wa_hub():
    return WAHub(load_cfg().get("wa_hub"))


def cmd_wa_hub(ctx, a):
    cur = load_cfg().get("wa_hub")
    if a.push:
        if not cur:
            sys.exit("No hub is set, so there's nothing to push to.")
        hub = WAHub(cur)
        try:
            err = hub.push()
            if err:
                sys.exit(f"Couldn't upload the keys to {cur}: {err}")
            hub.sh(f"rm -rf {hub.base}/hub.lock")
        except HubError as e:
            sys.exit(str(e))
        print(f"Uploaded this Mac's WhatsApp keys to {cur} and cleared its lock.")
        return
    if a.off:
        update_cfg(lambda c: c.pop("wa_hub", None))
        print("no hub: this Mac's keys are its own")
        return
    if a.dest:
        if not SSH_DEST_RE.match(a.dest):
            sys.exit(f"Not an ssh destination: {a.dest}")
        update_cfg(lambda c: c.__setitem__("wa_hub", a.dest))
        print(f"WhatsApp key hub: {a.dest}. Every send here syncs its keys through it.")
        return
    print(f"WhatsApp key hub: {cur}" if cur else "no hub: this Mac's keys are its own (sends still take the local lock)")


def run_bridge_synced(cmd):
    """Run a send with the newest keys. Returns (completed process or None on timeout, push error)."""
    hub = wa_hub()
    hub.acquire()
    try:
        hub.pull()
    except HubError:
        hub.release()
        raise
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=WA_SEND_TIMEOUT,
                           env=dict(os.environ, BUBBLE_WA_SESSION=WA_SESSION))
    except subprocess.TimeoutExpired:
        r = None
    push_err = hub.push()  # even after a failure: the keys may have moved
    if push_err is None:
        hub.release()
    return r, push_err


def cmd_wa_send(ctx, a):
    mode = get_mode()
    base = {"action": "send", "channel": "whatsapp", "mode": mode, "who": a.who}
    if mode == "read":
        log_attempt(**base, status="refused", detail="read mode")
        sys.exit("Write mode is 'read': sending is disabled. The user can enable it with `bluebubble.py mode hitl`.")
    files = []
    for f in a.file or []:
        f = os.path.abspath(os.path.expanduser(f))
        if not os.path.isfile(f):
            sys.exit(f"Not a file: {f}")
        files.append((f, os.path.getsize(f)))
    text = (a.text or "").replace("\\n", "\n")
    if not text.strip() and not files:
        sys.exit("Refusing to send an empty message.")
    chat = wa_resolve(a.who)
    kind = "WhatsApp group" if chat["kind"] == "group" else "WhatsApp"
    base.update(to=chat["name"], jid=chat["jid"], text=text, files=[f for f, _ in files])
    lines = [f"To: {chat['name']} ({kind})  {chat['jid']}", ""]
    if text.strip():
        lines.append(text + ("   (caption on the first file)" if files else ""))
    lines += [f"📎 {os.path.basename(f)} ({human_size(n)})" for f, n in files]
    summary = "\n".join(lines)
    if a.dry_run:
        print(f"[dry-run, mode={mode}] would send ->\n{summary}"); return
    bridge = bridge_path()
    if mode == "hitl":
        status, detail = human_confirm("Claude wants to send a WhatsApp message", summary)
        if status != "approved":
            log_attempt(**base, status=status, detail=detail, dialog_s=human_confirm.elapsed)
            sys.exit(f"Not sent: approval dialog {status}{': ' + detail if detail else ''}.")
    cmd = [bridge, "send", "--to", chat["jid"]]
    if text.strip():
        cmd += ["--text", text]
    for f, _ in files:
        cmd += ["--file", f]
    try:
        r, push_err = run_bridge_synced(cmd)
    except HubError as e:
        log_attempt(**base, status="hub_error", detail=str(e))
        sys.exit(f"Not sent: {e}")
    hub_note = ("" if not push_err else
                f" The keys couldn't be uploaded to the hub ({load_cfg().get('wa_hub')}): {push_err}. "
                f"No other Mac can send on WhatsApp until you run `bluebubble.py wa hub --push` on this Mac.")
    if r is None:
        log_attempt(**base, status="unconfirmed", detail=f"timeout {WA_SEND_TIMEOUT}s", hub_error=push_err)
        sys.exit(f"wa-bridge timed out after {WA_SEND_TIMEOUT}s. Some of it may have gone out; "
                 f"check WhatsApp before retrying.{hub_note}")
    results = []
    for line in r.stdout.splitlines():
        try:
            results.append(json.loads(line))
        except ValueError:
            pass
    sent = [x["item"] for x in results if x.get("status") == "sent"]
    if r.returncode == WA_NOT_LINKED:
        log_attempt(**base, status="not_linked", detail=r.stderr.strip())
        sys.exit("WhatsApp isn't linked on this Mac. The user must run `bluebubble.py wa link` once "
                 "and scan the QR code with their phone (or use --phone for a pairing code).")
    if r.returncode == 0 and results and len(sent) == len(results):
        log_attempt(**base, status="sent", items=results, hub_error=push_err)
        if push_err:
            sys.exit(f"The message was sent to {chat['name']} ({', '.join(sent)}).{hub_note}")
        print(f"Sent to {chat['name']} on WhatsApp (accepted by WhatsApp's server): {', '.join(sent)}.")
        return
    failed = next((x for x in results if x.get("status") == "failed"), None)
    done = {x["item"] for x in results}
    names = (["text"] if text.strip() and not files else []) + [os.path.basename(f) for f, _ in files]
    skipped = [n for n in names if n not in done]
    detail = f"{failed['item']}: {failed.get('error', '')}" if failed else (r.stderr.strip() or f"exit {r.returncode}")
    log_attempt(**base, status="failed", items=results, skipped=skipped, detail=detail, hub_error=push_err)
    sys.exit(f"Failed: {detail}."
             + (f" Already sent: {', '.join(sent)}. Don't resend those." if sent else "")
             + (f" Not attempted: {', '.join(skipped)}." if skipped else "") + hub_note)


def cmd_wa_passthrough(ctx, a):
    """link / status / logout run the bridge in this terminal (link shows a QR code)."""
    args = []
    if a.wcmd == "link" and a.phone:
        args = ["--phone", a.phone]
    elif a.wcmd == "link" and not a.terminal:
        args = ["--qr-image", os.path.join(CFG_DIR, "whatsapp", "link-qr.png")]
    r = subprocess.run([bridge_path(), a.wcmd, *args], env=dict(os.environ, BUBBLE_WA_SESSION=WA_SESSION))
    raise SystemExit(r.returncode)

# ---------- tapback reactions ----------
# Messages' AppleScript has no reaction command, so `react` drives the app the way a person would:
# open the exact message by its guid (imessage://open?message-guid=...), press Cmd-T for the Tapback
# picker, then the reaction's number key. chat.db is the proof: a new reaction row from us must point
# at that message's guid, or the command fails loudly. Needs Accessibility for the terminal app.

REACTIONS = (("love", "❤️", ("heart", "loved")),
             ("like", "👍", ("thumbsup", "thumbs-up", "liked")),
             ("dislike", "👎", ("thumbsdown", "thumbs-down", "disliked")),
             ("laugh", "😂", ("haha", "lol", "laughed")),
             ("emphasize", "‼️", ("!!", "emphasized", "exclaim")),
             ("question", "❓", ("?", "questioned")))
REACT_DELAY = float(os.environ.get("BUBBLE_REACT_DELAY", "1.5"))
REACT_SCRIPT = """on run argv
  set k to item 1 of argv
  tell application "Messages" to activate
  tell application "System Events"
    tell process "Messages"
      repeat 30 times
        if frontmost then exit repeat
        delay 0.1
      end repeat
      if not frontmost then return "notfront"
      keystroke "t" using command down
      delay 0.6
      keystroke k
    end tell
  end tell
  return "pressed"
end run"""


def reaction(name):
    """Canonical (name, chat.db associated_message_type, Tapback picker key) for a reaction or alias."""
    q = (name or "").strip().lower()
    for i, (canon, _emoji, aliases) in enumerate(REACTIONS):
        if q == canon or q in aliases:
            return canon, 2000 + i, str(i + 1)
    raise ValueError(name)


def reaction_emoji(canon):
    return next(e for c, e, _ in REACTIONS if c == canon)


def message_url(guid):
    return "imessage://open?message-guid=" + urllib.parse.quote(guid, safe="-")


def open_message(guid):
    r = subprocess.run(["open", message_url(guid)], capture_output=True, text=True)
    return r.returncode, r.stderr.strip()


def clean_text(text, body, has_attachment):
    t = (text or decode_body(body) or "").replace("￼", "").strip()
    return t or ("[attachment]" if has_attachment else "")


def pick_target(ctx, chat_id, match=None):
    """(guid, text) of the newest message from the other side in this chat, skipping tapbacks;
    with `match`, the newest one whose text contains it (case-insensitive). LookupError if none."""
    want = (match or "").strip().lower()
    for guid, text, body, att in ctx.db.execute(
            "select m.guid, m.text, m.attributedBody, m.cache_has_attachments from message m "
            "join chat_message_join cmj on cmj.message_id = m.ROWID "
            "where cmj.chat_id=? and m.is_from_me=0 and coalesce(m.associated_message_type, 0)=0 "
            "order by m.date desc limit 500", (chat_id,)):
        t = clean_text(text, body, att)
        if guid and t and (not want or want in t.lower()):
            return guid, t
    raise LookupError(match)


def reaction_target(assoc):
    """'p:0/GUID' or 'bp:GUID' -> 'GUID'."""
    assoc = assoc or ""
    return assoc.split("/", 1)[1] if "/" in assoc else assoc.split(":", 1)[-1]


def my_reaction_on(ctx, chat_id, guid):
    """The reaction type I currently have on `guid` (2000-2005), or None. 3000+ rows are removals."""
    for assoc, kind in ctx.db.execute(
            "select m.associated_message_guid, m.associated_message_type from message m "
            "join chat_message_join cmj on cmj.message_id = m.ROWID "
            "where cmj.chat_id=? and m.is_from_me=1 and m.associated_message_type between 2000 and 3006 "
            "order by m.date desc", (chat_id,)):
        if reaction_target(assoc) == guid:
            return kind if kind < 3000 else None
    return None


def confirm_reaction_in_db(chat_id, target_guid, rtype, after_ns, wait_s):
    """Poll chat.db for our new tapback. confirmed | wrong_target | wrong_reaction | unconfirmed."""
    deadline = time.time() + wait_s
    while True:
        db = connect()
        rows = db.execute(
            "select m.associated_message_guid, m.associated_message_type from message m "
            "join chat_message_join cmj on cmj.message_id = m.ROWID "
            "where cmj.chat_id=? and m.is_from_me=1 and m.date>=? "
            "and m.associated_message_type between 2000 and 3006", (chat_id, after_ns)).fetchall()
        db.close()
        hits = [(reaction_target(a), k) for a, k in rows]
        if (target_guid, rtype) in hits:
            return "confirmed", ""
        for g, k in hits:
            if g != target_guid:
                return "wrong_target", f"reacted to message {g}, not {target_guid}"
        for g, k in hits:
            return "wrong_reaction", f"chat.db shows reaction type {k}, not {rtype}"
        if time.time() >= deadline:
            return "unconfirmed", f"no reaction in chat.db after {wait_s}s"
        time.sleep(1)


def cmd_react(ctx, a):
    mode = get_mode()
    base = {"action": "react", "mode": mode, "who": a.who, "reaction": a.reaction}
    if mode == "read":
        log_attempt(**base, status="refused", detail="read mode")
        sys.exit("Write mode is 'read': reactions are disabled. The user can enable it with `bluebubble.py mode hitl`.")
    try:
        canon, rtype, key = reaction(a.reaction)
    except ValueError:
        sys.exit(f"Unknown reaction {a.reaction!r}. Use one of: {', '.join(c for c, _, _ in REACTIONS)}.")
    if a.who.startswith("any;"):
        row = ctx.db.execute("select ROWID, guid, service_name from chat where guid=?", (a.who,)).fetchone()
        if not row:
            sys.exit(f"No chat with guid {a.who}")
        cid, _guid, _svc = row
    else:
        cid, _guid, _svc = resolve_one_chat(ctx, a.who)
    label = ctx.chat_label(cid)
    try:
        tguid, text = pick_target(ctx, cid, a.match)
    except LookupError:
        sys.exit(f"No message from them in {label} matches {a.match!r}." if a.match
                 else f"No message from them in {label} to react to.")
    emoji = reaction_emoji(canon)
    shown = text if len(text) <= 200 else text[:200] + "…"
    summary = f"{emoji} {canon} on this message in {label}:\n“{shown}”"
    base.update(to=label, target=tguid, text=text)
    if my_reaction_on(ctx, cid, tguid) == rtype:
        sys.exit(f"You already gave that message a {emoji} {canon}; reacting again would remove it.")
    if a.dry_run:
        print(f"[dry-run, mode={mode}] would react ->\n{summary}"); return
    if mode == "hitl":
        status, detail = human_confirm("Claude wants to react in iMessage", summary, ok="React")
        if status != "approved":
            log_attempt(**base, status=status, detail=detail, dialog_s=human_confirm.elapsed)
            sys.exit(f"Not reacted: approval dialog {status}{': ' + detail if detail else ''}.")
    start_ns = int((dt.datetime.now(dt.timezone.utc) - EPOCH).total_seconds() * 1e9) - 5 * 10**9
    rc, err = open_message(tguid)
    if rc != 0:
        log_attempt(**base, status="error", detail=f"open: {err}")
        sys.exit(f"Couldn't open the message in Messages: {err or rc}.")
    time.sleep(REACT_DELAY)
    rc, out, err = osa_args(REACT_SCRIPT, key)
    if rc != 0 or out != "pressed":
        why = "Messages didn't come to the front" if out == "notfront" else (err or out or f"exit {rc}")
        log_attempt(**base, status="error", detail=why)
        sys.exit(f"Couldn't press the Tapback keys ({why}). Give your terminal app Accessibility and "
                 f"Automation (System Events) access in System Settings > Privacy & Security, then retry.")
    status, detail = confirm_reaction_in_db(cid, tguid, rtype, start_ns, CONFIRM_WAIT)
    log_attempt(**base, status=status, detail=detail)
    if status == "confirmed":
        print(f"Reacted {emoji} to {label}'s message (confirmed in chat.db)."); return
    if status == "wrong_target":
        sys.exit(f"The reaction landed on a different message than intended ({detail}). Open the chat in "
                 f"Messages and tap that reaction again to remove it.")
    if status == "wrong_reaction":
        sys.exit(f"A different reaction landed on the message ({detail}). Check it in Messages.")
    sys.exit(f"Not confirmed: {detail}. Check Messages before retrying.")


# ---------- scheduling (docs/specs/message-scheduling.md) ----------

PROTOCOL = 2
# 1: entries addressed by chat guid. 2: adds entries that start a new conversation (handles instead of a
# guid). A Mac answers in the protocol it was asked in, so older Macs keep working for guid entries and
# refuse new-conversation ones instead of misreading them.
SUPPORTED_PROTOCOLS = (1, 2)
RUNNER_LABEL = "com.bluebubble.scheduler"
REPO_URL = "https://github.com/nolanmak/BlueBubbleAgentTool"
REMOTE_HOME = "~/BlueBubbleAgentTool"
REMOTE_SCRIPT = REMOTE_HOME + "/skill/imessage/bluebubble.py"
PYTHON_CANDIDATES = ("/opt/homebrew/opt/python@3.14/bin/python3.14", "/opt/homebrew/bin/python3", "/usr/bin/python3")
ID_RE = re.compile(r"^\d{8}-\d{4}-[0-9a-f]{6}$")
SSH_DEST_RE = re.compile(r"^[A-Za-z0-9_.@-]+$")
PATH_RE = re.compile(r"^~?[A-Za-z0-9_./@-]+$")
STATES = ("pending", "sending", "sent", "failed", "unconfirmed", "missed", "cancelled")
FINISHED = ("sent", "failed", "unconfirmed", "missed", "cancelled")
HEARTBEAT_MAX_S = 5 * 60
RETENTION_DAYS = 90
LIST_RECENT_DAYS = 7
MAX_AHEAD_DAYS = 365
REMOTE_TIMEOUT = int(os.environ.get("BUBBLE_REMOTE_TIMEOUT", "60"))
PROBE_WAIT = int(os.environ.get("BUBBLE_PROBE_WAIT", "45"))
SSH_CMD = os.environ.get("BUBBLE_SSH", "ssh").split()
LAUNCHCTL = os.environ.get("BUBBLE_LAUNCHCTL", "launchctl").split()
LAUNCH_AGENTS = os.path.expanduser(os.environ.get("BUBBLE_LAUNCH_AGENTS", "~/Library/LaunchAgents"))


class ScheduleError(Exception):
    def __init__(self, msg, kind=""):
        super().__init__(msg)
        self.kind = kind


def sched_dir():
    d = os.path.join(CFG_DIR, "scheduled")
    os.makedirs(d, exist_ok=True)
    return d


def utcnow():
    return dt.datetime.now(dt.timezone.utc)


def iso_z(t):
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_z(s):
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


def local_zone_name():
    tz = os.environ.get("TZ")
    if tz:
        return tz
    try:
        target = os.readlink("/etc/localtime")
        if "zoneinfo/" in target:
            return target.split("zoneinfo/", 1)[1]
    except OSError:
        pass
    return None


def local_zone():
    name = local_zone_name()
    if name:
        try:
            from zoneinfo import ZoneInfo
            return ZoneInfo(name)
        except Exception:
            pass
    return dt.datetime.now().astimezone().tzinfo


def fmt_local(s):
    t = parse_z(s).astimezone(local_zone())
    return t.strftime("%a %b %d %H:%M %Z").strip()


def _localize(naive, zone):
    """Attach `zone` to a wall-clock time. Refuses times that don't exist (DST gap);
    ambiguous times (DST overlap) take the first occurrence (fold=0)."""
    t = naive.replace(tzinfo=zone, fold=0)
    back = t.astimezone(dt.timezone.utc).astimezone(zone)
    if back.replace(tzinfo=None) != naive:
        raise ScheduleError(f"{naive:%Y-%m-%d %H:%M} doesn't exist in {zone} (clocks skip it); pick another time.")
    return t


def _clock(s):
    m = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", s.strip().lower())
    if not m or (m[2] is None and m[3] is None):
        return None
    h, mi = int(m[1]), int(m[2] or 0)
    if m[3]:
        if not 1 <= h <= 12:
            return None
        h = h % 12 + (12 if m[3] == "pm" else 0)
    if h > 23 or mi > 59:
        return None
    return h, mi


def parse_at(s, now=None, zone=None):
    """--at text → aware UTC datetime. See spec D7 for the accepted forms."""
    zone = zone or local_zone()
    now = (now or utcnow()).astimezone(zone)
    raw = s.strip()
    low = raw.lower()
    m = re.fullmatch(r"\+(\d+)\s*([mhd])", low)
    if m:
        n, unit = int(m[1]), m[2]
        if unit == "d":
            t = _localize(now.replace(tzinfo=None, fold=0) + dt.timedelta(days=n), zone)
        else:
            t = now + dt.timedelta(minutes=n if unit == "m" else 60 * n)
    elif low.startswith("tomorrow"):
        c = _clock(low[len("tomorrow"):])
        if not c:
            raise ScheduleError(f"Can't read '{s}'. Try 'tomorrow 9am' or 'tomorrow 09:00'.")
        day = (now + dt.timedelta(days=1)).date()
        t = _localize(dt.datetime(day.year, day.month, day.day, *c), zone)
    elif _clock(low):
        h, mi = _clock(low)
        day = now.date()
        t = None
        for _ in range(2):
            cand = _localize(dt.datetime(day.year, day.month, day.day, h, mi), zone)
            if cand > now:
                t = cand
                break
            day = day + dt.timedelta(days=1)
    else:
        try:
            t = dt.datetime.fromisoformat(raw)
        except ValueError:
            raise ScheduleError(f"Can't read '{s}'. Use '2026-11-30 09:00', '9am', 'tomorrow 9am' or '+30m'.")
        t = _localize(t, zone) if t.tzinfo is None else t
    t = t.astimezone(dt.timezone.utc).replace(microsecond=0)
    if t <= now:
        raise ScheduleError(f"{fmt_local(iso_z(t))} is in the past.")
    if t > now + dt.timedelta(days=MAX_AHEAD_DAYS):
        raise ScheduleError(f"{fmt_local(iso_z(t))} is more than {MAX_AHEAD_DAYS} days away.")
    return t


def new_entry_id(send_at):
    import secrets
    return f"{send_at.astimezone(dt.timezone.utc):%Y%m%d-%H%M}-{secrets.token_hex(3)}"


def sched_cfg():
    sc = load_cfg().get("schedule") or {}
    return sc if isinstance(sc, dict) else {}


def late_grace():
    try:
        return dt.timedelta(minutes=int(sched_cfg().get("late_grace_minutes", 60)))
    except (TypeError, ValueError):
        return dt.timedelta(minutes=60)


def resolve_target(name):
    """Returns ("local", None) or (name, target-config). Validates every value that goes on argv."""
    sc = sched_cfg()
    name = name or sc.get("default_target") or "local"
    if name == "local":
        return "local", None
    t = (sc.get("targets") or {}).get(name)
    if not isinstance(t, dict):
        raise ScheduleError(f"No schedule target '{name}'. Set one up with `bluebubble.py schedule setup {name}`.")
    if not SSH_DEST_RE.match(str(t.get("ssh", ""))):
        raise ScheduleError(f"Target '{name}': bad ssh destination {t.get('ssh')!r}.")
    for k in ("python", "bluebubble"):
        if not PATH_RE.match(str(t.get(k, ""))):
            raise ScheduleError(f"Target '{name}': bad {k} path {t.get(k)!r}.")
    return name, t


# --- queue (always the queue of the Mac this runs on) ---

class FileLock:
    def __init__(self, name, blocking=True, timeout=10):
        self.path = os.path.join(sched_dir(), name)
        self.blocking, self.timeout = blocking, timeout

    def __enter__(self):
        import fcntl
        self.f = open(self.path, "a")
        deadline = time.time() + self.timeout
        while True:
            try:
                fcntl.flock(self.f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except BlockingIOError:
                if not self.blocking:
                    self.f.close()
                    raise
                if time.time() >= deadline:
                    self.f.close()
                    raise ScheduleError("Schedule queue is busy; try again.")
                time.sleep(0.1)

    def __exit__(self, *exc):
        import fcntl
        fcntl.flock(self.f, fcntl.LOCK_UN)
        self.f.close()


def entry_path(eid):
    if not ID_RE.match(eid or ""):
        raise ScheduleError(f"Not a schedule id: {eid!r}")
    return os.path.join(sched_dir(), eid + ".json")


def read_entry(eid):
    try:
        with open(entry_path(eid)) as f:
            return json.load(f)
    except FileNotFoundError:
        return None


def write_entry(e):
    write_json_atomic(entry_path(e["id"]), e)


def set_state(e, state, **extra):
    now = iso_z(utcnow())
    e.update(extra)
    e["state"] = state
    e.setdefault("history", []).append({"time": now, "state": state})
    return e


def all_entries():
    out = []
    for fn in sorted(os.listdir(sched_dir())):
        if not fn.endswith(".json") or not ID_RE.match(fn[:-5]):
            continue
        try:
            with open(os.path.join(sched_dir(), fn)) as f:
                e = json.load(f)
            if not isinstance(e, dict) or e.get("state") not in STATES:
                raise ValueError("bad entry")
            out.append(e)
        except (OSError, ValueError) as ex:
            print(f"skipping unreadable schedule entry {fn}: {ex}", file=sys.stderr)
    return out


def finished_at(e):
    for h in reversed(e.get("history") or []):
        if h.get("state") in FINISHED:
            return parse_z(h["time"])
    return None


ENTRY_FIELDS = ("id", "send_at", "created_at", "created_tz", "who", "to", "guid", "service", "text",
                "approved_by", "origin", "recips", "group_name")


def q_enqueue(entry):
    """Add a pending entry. Idempotent on id. Returns (id, created?)."""
    if get_mode() == "read":
        raise ScheduleError("Write mode is 'read' on this Mac: scheduling is disabled here.")
    if not isinstance(entry, dict):
        raise ScheduleError("entry must be an object")
    e = {k: entry.get(k) for k in ENTRY_FIELDS}
    entry_path(e["id"])
    if entry.get("files"):
        raise ScheduleError("Attachments can't be scheduled yet.")
    if not (isinstance(e["text"], str) and e["text"].strip()):
        raise ScheduleError("Refusing to schedule an empty message.")
    if e["recips"] is not None:
        r = e["recips"]
        if e["guid"] is not None or not isinstance(r, list) or not 1 <= len(r) <= 32 or not all(
                isinstance(x, list) and len(x) == 2 and all(isinstance(y, str) for y in x)
                and sendable_handle(x[1]) == x[1] for x in r):
            raise ScheduleError("bad new-conversation recipients")
        if e["service"] not in SERVICES or (len(r) > 1 and e["service"] != "auto"):
            raise ScheduleError(f"bad service {e['service']!r}")
        gn = e["group_name"]
        if gn is not None and (not isinstance(gn, str) or not gn.strip() or len(gn) > 100 or len(r) < 2):
            raise ScheduleError("bad group name")
    elif not (isinstance(e["guid"], str) and e["guid"]):
        raise ScheduleError("entry has no chat guid")
    elif e["group_name"] is not None:
        raise ScheduleError("only new groups can be named")
    try:
        send_at = parse_z(e["send_at"])
    except (TypeError, ValueError, AttributeError):
        raise ScheduleError(f"bad send_at {e['send_at']!r}")
    if send_at < utcnow() - late_grace():
        raise ScheduleError(f"{fmt_local(e['send_at'])} is already past the late-send window.")
    with FileLock(".queue.lock"):
        if read_entry(e["id"]) is not None:
            return e["id"], False
        e.update(state="pending", result=None, history=[{"time": iso_z(utcnow()), "state": "pending"}])
        write_entry(e)
    return e["id"], True


def q_list(show_all=False):
    cutoff = utcnow() - dt.timedelta(days=LIST_RECENT_DAYS)
    out, problems = [], 0
    for e in all_entries():
        fin = finished_at(e) if e["state"] in FINISHED else None
        if fin and fin >= cutoff and e["state"] in ("failed", "missed", "unconfirmed"):
            problems += 1
        if show_all or e["state"] in ("pending", "sending") or (fin and fin >= cutoff):
            out.append(e)
    out.sort(key=lambda e: e["send_at"])
    return out, problems


def q_cancel(eid):
    with FileLock(".queue.lock"):
        e = read_entry(eid)
        if e is None:
            raise ScheduleError(f"No scheduled message {eid}.")
        if e["state"] == "sending":
            raise ScheduleError(f"{eid} is already sending; it can't be cancelled.")
        if e["state"] != "pending":
            raise ScheduleError(f"{eid} is already {e['state']}.")
        write_entry(set_state(e, "cancelled"))
    return e


# --- runner ---

def heartbeat_path():
    return os.path.join(sched_dir(), ".heartbeat")


def heartbeat_age():
    """Seconds since the runner last ran on this Mac, or None if it never has."""
    try:
        with open(heartbeat_path()) as f:
            return max(0, (utcnow() - parse_z(json.load(f)["time"])).total_seconds())
    except (OSError, ValueError, KeyError):
        return None


def map_result(results):
    """deliver() results for one text → (entry state, result)."""
    r = results[-1] if results else {"status": "unconfirmed", "osascript_rc": None, "detail": "nothing attempted"}
    if r["status"] == "confirmed":
        return "sent", r
    if r["status"] == "error":
        return "failed", r
    if r.get("osascript_rc") not in (0, None):
        return "failed", r
    return "unconfirmed", r


def chat_rowid(guid):
    db = connect()
    try:
        row = db.execute("select ROWID from chat where guid=? order by ROWID desc limit 1", (guid,)).fetchone()
    finally:
        db.close()
    return row[0] if row else None


def run_probe():
    out = {"time": iso_z(utcnow()), "python": sys.executable, "fda_ok": False, "automation_ok": False, "detail": ""}
    try:
        db = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=10)
        db.execute("select ROWID from message limit 1").fetchall()
        db.close()
        out["fda_ok"] = True
    except sqlite3.Error as e:
        out["detail"] += f"chat.db: {e}. "
    try:
        r = subprocess.run(["osascript", "-e", 'tell application "Messages" to get name'],
                           capture_output=True, text=True, timeout=10)
        out["automation_ok"] = r.returncode == 0
        if r.returncode:
            out["detail"] += f"Automation: {r.stderr.strip()}"
    except subprocess.TimeoutExpired:
        out["detail"] += "Automation: osascript hung (permission prompt nobody can answer?)"
    write_json_atomic(os.path.join(sched_dir(), ".probe-result.json"), out)


def run_due(deliver_fn=None, now_fn=utcnow, deliver_new_fn=None):
    deliver_fn = deliver_fn or (lambda cid, guid, text: deliver(cid, guid, [("text", text)]))
    deliver_new_fn = deliver_new_fn or (lambda recips, text, svc, name: deliver_new(recips, text, svc, name))
    try:
        run_lock = FileLock(".run.lock", blocking=False).__enter__()
    except BlockingIOError:
        return {"skipped": "another run is in progress"}
    summary = {"sent": [], "failed": [], "unconfirmed": [], "missed": [], "held": []}
    try:
        entries = all_entries()
        write_json_atomic(heartbeat_path(), {"time": iso_z(now_fn()), "python": sys.executable,
                                             "protocol": PROTOCOL,
                                             "pending_count": sum(e["state"] == "pending" for e in entries)})
        req = os.path.join(sched_dir(), ".probe-request")
        if os.path.exists(req):
            os.remove(req)
            run_probe()
        # Only one runner exists (run lock), so a `sending` entry was left by a run that died mid-send.
        for e in entries:
            if e["state"] == "sending":
                with FileLock(".queue.lock"):
                    cur = read_entry(e["id"])
                    if cur and cur["state"] == "sending":
                        write_entry(set_state(cur, "unconfirmed", result={
                            "status": "unconfirmed", "osascript_rc": None,
                            "detail": "runner stopped mid-send; check `bluebubble.py read` before re-sending"}))
                        summary["unconfirmed"].append(e["id"])
        mode, grace = get_mode(), late_grace()
        for e in sorted(entries, key=lambda e: e["send_at"]):
            if e["state"] != "pending":
                continue
            now = now_fn()
            send_at = parse_z(e["send_at"])
            if send_at > now:
                continue
            with FileLock(".queue.lock"):
                cur = read_entry(e["id"])
                if not cur or cur["state"] != "pending":
                    continue
                if now - send_at > grace:
                    write_entry(set_state(cur, "missed", result={"status": "missed", "osascript_rc": None,
                                                                 "detail": f"found {int((now - send_at).total_seconds() // 60)} min late"}))
                    log_attempt(action="scheduled-send", id=cur["id"], to=cur.get("to"), status="missed")
                    summary["missed"].append(cur["id"])
                    continue
                if mode == "read":
                    summary["held"].append(cur["id"])
                    continue
                write_entry(set_state(cur, "sending"))
            if cur.get("recips"):
                res, _, guid = deliver_new_fn([tuple(x) for x in cur["recips"]], cur["text"], cur.get("service") or "auto",
                                              cur.get("group_name"))
                state, res = map_result([res])
                if guid:
                    res["guid"] = guid
            else:
                cid = chat_rowid(cur["guid"])
                if cid is None:
                    state, res = "failed", {"status": "error", "osascript_rc": None, "detail": "chat not found on this Mac"}
                else:
                    state, res = map_result(deliver_fn(cid, cur["guid"], cur["text"]))
            with FileLock(".queue.lock"):
                cur = read_entry(e["id"]) or cur
                write_entry(set_state(cur, state, result=res))
            log_attempt(action="scheduled-send", id=cur["id"], to=cur.get("to"), guid=cur.get("guid") or res.get("guid"),
                        text=cur["text"], status=state, detail=res.get("detail"), osascript_rc=res.get("osascript_rc"),
                        name_status=res.get("name_status"), name_detail=res.get("name_detail"))
            summary[state].append(cur["id"])
        cutoff = now_fn() - dt.timedelta(days=RETENTION_DAYS)
        for e in entries:
            fin = finished_at(e) if e["state"] in FINISHED else None
            if fin and fin < cutoff:
                with FileLock(".queue.lock"):
                    try:
                        os.remove(entry_path(e["id"]))
                    except FileNotFoundError:
                        pass
    finally:
        run_lock.__exit__(None, None, None)
    return summary


# --- runner install + doctor ---

def default_python():
    for p in PYTHON_CANDIDATES:
        if os.path.exists(p):
            return p
    return sys.executable


def launchctl(*args):
    try:
        r = subprocess.run([*LAUNCHCTL, *args], capture_output=True, text=True, timeout=30)
        return r.returncode, (r.stdout + r.stderr).strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, str(e)


def gui_domain():
    return f"gui/{os.getuid()}"


def install_runner(python=None):
    import plistlib
    python = python or default_python()
    if not os.path.exists(python):
        raise ScheduleError(f"No python at {python}.")
    rc, out = launchctl("print", gui_domain())
    if rc != 0:
        raise ScheduleError("No GUI login session for this user. Log in on this Mac's screen "
                            "(or turn on auto-login), then re-run.")
    os.makedirs(LAUNCH_AGENTS, exist_ok=True)
    plist = os.path.join(LAUNCH_AGENTS, RUNNER_LABEL + ".plist")
    log = os.path.expanduser("~/Library/Logs/bluebubble-scheduler.log")
    os.makedirs(os.path.dirname(log), exist_ok=True)
    env = {"HOME": os.path.expanduser("~"), "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"}
    for k in ("BUBBLE_CONFIG_DIR", "BUBBLE_DB", "BUBBLE_ADDRESSBOOK"):
        if k in os.environ:
            env[k] = os.environ[k]
    with open(plist, "wb") as f:
        plistlib.dump({"Label": RUNNER_LABEL,
                       "ProgramArguments": [python, os.path.abspath(__file__), "schedule", "run-due"],
                       "StartInterval": 30, "RunAtLoad": True, "EnvironmentVariables": env,
                       "StandardOutPath": log, "StandardErrorPath": log}, f)
    launchctl("bootout", f"{gui_domain()}/{RUNNER_LABEL}")
    rc, out = launchctl("bootstrap", gui_domain(), plist)
    if rc != 0:
        raise ScheduleError(f"launchctl bootstrap failed: {out}")
    if not os.path.exists(CFG):
        update_cfg(lambda c: c.setdefault("mode", "hitl"))
    return {"plist": plist, "python": python}


def doctor_checks(probe=True):
    checks = [{"check": "protocol", "status": "ok", "detail": f"protocol {PROTOCOL}"}]
    rc, _ = launchctl("print", f"{gui_domain()}/{RUNNER_LABEL}")
    checks.append({"check": "runner loaded", "status": "ok" if rc == 0 else "fail",
                   "detail": "" if rc == 0 else "run `schedule install-runner` (needs a GUI login on this Mac)"})
    age = heartbeat_age()
    alive = age is not None and age <= HEARTBEAT_MAX_S
    checks.append({"check": "runner alive", "status": "ok" if alive else "fail",
                   "detail": (f"last ran {int(age)}s ago" if age is not None else "never ran")
                   + ("" if alive else "; see ~/Library/Logs/bluebubble-scheduler.log")})
    if probe and rc == 0:
        res_path = os.path.join(sched_dir(), ".probe-result.json")
        started = utcnow()
        open(os.path.join(sched_dir(), ".probe-request"), "w").close()
        launchctl("kickstart", f"{gui_domain()}/{RUNNER_LABEL}")
        res = None
        deadline = time.time() + PROBE_WAIT
        while time.time() < deadline:
            try:
                with open(res_path) as f:
                    r = json.load(f)
                if parse_z(r["time"]) >= started - dt.timedelta(seconds=1):
                    res = r
                    break
            except (OSError, ValueError, KeyError):
                pass
            time.sleep(1)
        if res is None:
            checks.append({"check": "permissions", "status": "fail", "detail": "runner didn't answer the probe"})
        else:
            for key, label in (("fda_ok", "Full Disk Access"), ("automation_ok", "Automation → Messages")):
                checks.append({"check": label, "status": "ok" if res[key] else "fail",
                               "detail": "" if res[key] else f"grant it to {res['python']} at this Mac's screen. {res['detail']}"})
    try:
        auto = subprocess.run(["defaults", "read", "/Library/Preferences/com.apple.loginwindow", "autoLoginUser"],
                              capture_output=True, text=True, timeout=10).returncode == 0
        pm = subprocess.run(["pmset", "-g"], capture_output=True, text=True, timeout=10).stdout
        m = re.search(r"autorestart\s+(\d)", pm)
        restart = bool(m and m[1] == "1")
    except (OSError, subprocess.TimeoutExpired):
        auto = restart = False
    missing = [n for n, ok in (("auto-login (System Settings → Users & Groups)", auto),
                               ("restart after power failure (`sudo pmset -a autorestart 1`)", restart)) if not ok]
    checks.append({"check": "survives reboot", "status": "ok" if not missing else "warn",
                   "detail": "" if not missing else "turn on " + " and ".join(missing)})
    return checks


# --- remote ops (run over SSH on the sending Mac; spec D1, D4) ---

_reply_protocol = PROTOCOL


def remote_reply(**kw):
    print(json.dumps({"protocol": _reply_protocol, **kw}, ensure_ascii=False))


def cmd_schedule_remote(ctx, a):
    if not os.environ.get("SSH_CONNECTION"):
        sys.exit("schedule remote is only for calls over SSH from another Mac; use `schedule add/list/cancel`.")
    try:
        req = json.loads(sys.stdin.read() or "{}")
        if not isinstance(req, dict):
            raise ValueError("request must be an object")
    except ValueError as e:
        return remote_reply(ok=False, error=f"bad request: {e}")
    global _reply_protocol
    if req.get("protocol") not in SUPPORTED_PROTOCOLS:
        return remote_reply(ok=False, error=f"protocol mismatch (this Mac speaks {SUPPORTED_PROTOCOLS})")
    _reply_protocol = req["protocol"]
    try:
        if a.op == "preview":
            who = req.get("who")
            if not isinstance(who, str) or not who.strip():
                raise ScheduleError("no recipient")
            if req.get("new"):
                if _reply_protocol < 2:
                    raise ScheduleError("new conversations need protocol 2")
                try:
                    pl = plan_new(ctx, who, req.get("service"), True, str(req.get("text") or ""), req.get("name"))
                except SystemExit as e:
                    raise ScheduleError(str(e.code))
                return remote_reply(ok=True, to=pl["label"], kind=pl["kind"], recips=pl["recips"],
                                    service=pl["service"], name=pl["name"],
                                    heartbeat_age=heartbeat_age(), mode=get_mode())
            try:
                cid, guid, svc = resolve_one_chat(ctx, who)
            except SystemExit as e:
                raise ScheduleError(str(e.code))
            return remote_reply(ok=True, to=ctx.chat_label(cid), guid=guid, service=svc,
                                heartbeat_age=heartbeat_age(), mode=get_mode())
        if a.op == "enqueue":
            if _reply_protocol < 2 and isinstance(req.get("entry"), dict) and req["entry"].get("recips"):
                raise ScheduleError("new-conversation entries need protocol 2")
            eid, created = q_enqueue(req.get("entry"))
            return remote_reply(ok=True, id=eid, created=created)
        if a.op == "list":
            entries, problems = q_list(bool(req.get("all")))
            return remote_reply(ok=True, entries=entries, problems=problems)
        if a.op == "cancel":
            e = q_cancel(str(req.get("id", "")))
            return remote_reply(ok=True, id=e["id"])
        if a.op == "doctor":
            return remote_reply(ok=True, checks=doctor_checks())
    except sqlite3.Error as e:
        code, message = messages_database_error(e)
        return remote_reply(ok=False, error=message, code=code)
    except ScheduleError as e:
        return remote_reply(ok=False, error=str(e))


def remote_call(name, t, op, payload, timeout=None, protocol=1):
    cmd = [*SSH_CMD, "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "-o", "ServerAliveInterval=10",
           "-o", "ServerAliveCountMax=3", t["ssh"], t["python"], t["bluebubble"], "schedule", "remote", op]
    try:
        r = subprocess.run(cmd, input=json.dumps({"protocol": protocol, **payload}, ensure_ascii=False),
                           capture_output=True, text=True, timeout=timeout or REMOTE_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise ScheduleError(f"{name} didn't answer within {timeout or REMOTE_TIMEOUT}s.", "timeout")
    if r.returncode == 255:
        raise ScheduleError(f"Can't reach {name} over ssh: {r.stderr.strip()[-300:]}", "unreachable")
    try:
        resp = json.loads(r.stdout.strip().splitlines()[-1])
        if not isinstance(resp, dict):
            raise ValueError
    except (ValueError, IndexError):
        raise ScheduleError(f"bluebubble on {name} is missing or broken; run `bluebubble.py schedule setup {name}`. "
                            f"({(r.stderr or r.stdout).strip()[-300:]})", "broken")
    if resp.get("protocol") != protocol:
        raise ScheduleError(f"bluebubble on {name} is a different version; run `bluebubble.py schedule setup {name}`.",
                            "protocol")
    if not resp.get("ok"):
        raise ScheduleError(f"{name}: {resp.get('error')}", "refused")
    return resp


def runner_dead_msg(where, age):
    if age is None:
        return f"The scheduler on {where} has never run. Run `bluebubble.py schedule doctor{'' if where == 'this Mac' else ' --on ' + where}`."
    return (f"The scheduler on {where} hasn't run for {int(age // 60)} min, so a scheduled text wouldn't go out. "
            f"Run `bluebubble.py schedule doctor{'' if where == 'this Mac' else ' --on ' + where}`.")


# --- user commands ---

def cmd_schedule_add(ctx, a):
    mode = get_mode()
    base = {"action": "schedule-add", "mode": mode, "who": a.who}
    try:
        name, t = resolve_target(a.on)
        base["target"] = name
        if mode == "read":
            log_attempt(**base, status="refused", detail="read mode")
            sys.exit("Write mode is 'read': scheduling is disabled. The user can enable it with `bluebubble.py mode hitl`.")
        if a.file:
            raise ScheduleError("Attachments can't be scheduled yet; schedule the text and send the file separately.")
        text = (a.text or "").replace("\\n", "\n")
        if not text.strip():
            raise ScheduleError("Refusing to schedule an empty message.")
        send_at = parse_at(a.at)
        eid = new_entry_id(send_at)
        is_new = bool(a.new or a.service or a.name)
        if a.name and not a.new:
            raise ScheduleError("--name is for new groups; add --new.")
        if is_new and a.who.startswith("any;"):
            raise ScheduleError("--new/--service take people (names, numbers, emails), not a chat guid.")
        recips = group_name = None
        if is_new:
            if name == "local":
                try:
                    pl = plan_new(ctx, a.who, a.service, a.new, text, a.name)
                except SystemExit as e:
                    raise ScheduleError(str(e.code))
                age, where = heartbeat_age(), "this Mac"
            else:
                pl = remote_call(name, t, "preview", {"who": a.who, "new": True, "service": a.service,
                                                      "name": a.name, "text": text}, protocol=2)
                age, where = pl.get("heartbeat_age"), name
            recips, group_name = [list(x) for x in pl["recips"]], pl["name"]
            to, guid, svc = pl["label"] if "label" in pl else pl["to"], None, pl["service"]
            new_lines = new_summary_lines({**pl, "label": to})
        elif name == "local":
            if a.who.startswith("any;"):
                row = ctx.db.execute("select ROWID, guid, service_name from chat where guid=?", (a.who,)).fetchone()
                if not row:
                    raise ScheduleError(f"No chat with guid {a.who}")
                cid, guid, svc = row
            else:
                cid, guid, svc = resolve_one_chat(ctx, a.who)
            to, age, where = ctx.chat_label(cid), heartbeat_age(), "this Mac"
        else:
            try:
                pv = remote_call(name, t, "preview", {"who": a.who})
            except ScheduleError as e:
                if "No 1:1 chat" in str(e) or "No group" in str(e):
                    raise ScheduleError(f"{e}\n'{a.who}' wasn't found on {name}; send by phone number, or use --on local.")
                raise
            to, guid, svc, age, where = pv["to"], pv["guid"], pv["service"], pv.get("heartbeat_age"), name
    except ScheduleError as e:
        log_attempt(**base, status="error", detail=str(e))
        sys.exit(str(e))
    import socket
    entry = {"id": eid, "send_at": iso_z(send_at), "created_at": iso_z(utcnow()),
             "created_tz": local_zone_name() or dt.datetime.now().astimezone().strftime("%z"),
             "who": a.who, "to": to, "guid": guid, "service": svc, "text": text,
             "approved_by": mode, "origin": socket.gethostname()}
    if recips:
        entry.update(recips=recips, group_name=group_name)
    base.update(id=eid, to=to, guid=guid, text=text, send_at=entry["send_at"])
    when = fmt_local(entry["send_at"])
    head = "\n".join(new_lines) if recips else f"To: {to} ({svc})"
    summary = f"{head}\nWhen: {when}\nFrom: {'this Mac' if name == 'local' else name}\n\n{text}"
    if a.dry_run:
        if a.json:
            print(json.dumps({"dry_run": True, "target": name, **entry}, ensure_ascii=False, indent=1))
        else:
            print(f"[dry-run, mode={mode}] would schedule ->\n{summary}")
        return
    if age is None or age > HEARTBEAT_MAX_S:
        msg = runner_dead_msg(where, age)
        log_attempt(**base, status="error", detail=msg)
        sys.exit(msg)
    if mode == "hitl":
        status, detail = human_confirm("Claude wants to schedule an iMessage", summary, ok="Schedule")
        if status != "approved":
            log_attempt(**base, status=status, detail=detail, dialog_s=human_confirm.elapsed)
            sys.exit(f"Not scheduled: approval dialog {status}{': ' + detail if detail else ''}.")
    try:
        if name == "local":
            q_enqueue(entry)
        else:
            proto = 2 if recips else 1
            try:
                remote_call(name, t, "enqueue", {"entry": entry}, protocol=proto)
            except ScheduleError as e:
                if e.kind == "unreachable":
                    remote_call(name, t, "enqueue", {"entry": entry}, protocol=proto)  # same id: can't double-queue
                else:
                    raise
    except ScheduleError as e:
        kind = e.kind
        msg = str(e)
        if kind in ("timeout", "unreachable"):
            msg += f"\nIt may have been queued anyway; check `bluebubble.py schedule list --on {name}` before retrying."
        log_attempt(**base, status="error", detail=msg)
        sys.exit(msg)
    log_attempt(**base, status="queued")
    if a.json:
        print(json.dumps({"id": eid, "target": name, "send_at": entry["send_at"], "to": to}, ensure_ascii=False))
    else:
        print(f"Scheduled {eid}: {to} at {when} from {'this Mac' if name == 'local' else name}.")


def print_entries(entries, problems, where):
    if problems:
        print(f"⚠ {problems} scheduled message(s) failed, were missed or are unconfirmed in the last "
              f"{LIST_RECENT_DAYS} days (see below / sent.log on {where}).")
    if not entries:
        print("No scheduled messages.")
    for e in entries:
        text = e["text"].replace("\n", " ⏎ ")
        text = text[:60] + ("…" if len(text) > 60 else "")
        detail = ""
        if e["state"] in ("failed", "unconfirmed", "missed") and e.get("result"):
            detail = f"  ({e['result'].get('detail')})"
        print(f"{e['id']}  {fmt_local(e['send_at'])}  {e['state']:<11} {e.get('to')}: {text}{detail}")


def cmd_schedule_list(ctx, a):
    try:
        name, t = resolve_target(a.on)
        if name == "local":
            entries, problems = q_list(a.all)
        else:
            r = remote_call(name, t, "list", {"all": bool(a.all)})
            entries, problems = r["entries"], r["problems"]
    except ScheduleError as e:
        sys.exit(str(e))
    if a.json:
        print(json.dumps({"target": name, "problems": problems, "entries": entries}, ensure_ascii=False, indent=1))
    else:
        print_entries(entries, problems, "this Mac" if name == "local" else name)


def cmd_schedule_cancel(ctx, a):
    try:
        if not ID_RE.match(a.id):
            raise ScheduleError(f"Not a schedule id: {a.id!r}")
        name, t = resolve_target(a.on)
        if name == "local":
            q_cancel(a.id)
        else:
            remote_call(name, t, "cancel", {"id": a.id})
    except ScheduleError as e:
        sys.exit(str(e))
    log_attempt(action="schedule-cancel", id=a.id, target=name, status="cancelled")
    print(json.dumps({"id": a.id, "cancelled": True}) if a.json else f"Cancelled {a.id}.")


def print_checks(checks, where):
    marks = {"ok": "✓", "warn": "!", "fail": "✗"}
    print(f"Scheduler on {where}:")
    for c in checks:
        print(f"  {marks.get(c['status'], '?')} {c['check']}{': ' + c['detail'] if c.get('detail') else ''}")


def cmd_schedule_doctor(ctx, a):
    try:
        name, t = resolve_target(a.on)
        if name == "local":
            checks = doctor_checks()
        else:
            checks = [{"check": "ssh", "status": "ok", "detail": t["ssh"]}]
            checks += remote_call(name, t, "doctor", {}, timeout=REMOTE_TIMEOUT + PROBE_WAIT)["checks"]
    except ScheduleError as e:
        if a.json:
            print(json.dumps({"ok": False, "error": str(e)}))
        sys.exit(str(e))
    if a.json:
        print(json.dumps({"target": name, "checks": checks}, ensure_ascii=False, indent=1))
    else:
        print_checks(checks, "this Mac" if name == "local" else name)
    if any(c["status"] == "fail" for c in checks):
        sys.exit(1)


def cmd_schedule_install_runner(ctx, a):
    try:
        r = install_runner(a.python)
    except ScheduleError as e:
        sys.exit(str(e))
    print(json.dumps(r) if a.json else f"Runner installed: {r['plist']} (python {r['python']}).")


def cmd_schedule_run_due(ctx, a):
    s = run_due()
    if a.json or any(s.get(k) for k in s):
        print(json.dumps({"time": iso_z(utcnow()), **s}))


def ssh_run(dest, script, timeout=300):
    try:
        r = subprocess.run([*SSH_CMD, "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", dest, script],
                           capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise ScheduleError(f"{dest} didn't answer within {timeout}s.")
    if r.returncode == 255:
        raise ScheduleError(f"Can't reach {dest} over ssh: {r.stderr.strip()[-300:]}")
    return r.returncode, r.stdout.strip(), r.stderr.strip()


def cmd_schedule_setup(ctx, a):
    name = a.target
    dest = a.ssh or name
    try:
        if name == "local" or not re.match(r"^[A-Za-z0-9_-]+$", name):
            raise ScheduleError(f"Bad target name {name!r} (letters, digits, - and _; not 'local').")
        if not SSH_DEST_RE.match(dest):
            raise ScheduleError(f"Bad ssh destination {dest!r}.")
        if a.python and not PATH_RE.match(a.python):
            raise ScheduleError(f"Bad python path {a.python!r}.")
        cands = [a.python] if a.python else list(PYTHON_CANDIDATES)
        rc, out, err = ssh_run(dest, "command -v git >/dev/null || { echo NOGIT; exit 3; }; "
                                     "for p in " + " ".join(cands) + "; do [ -x \"$p\" ] && { echo \"$p\"; exit 0; }; done; "
                                     "echo NOPYTHON; exit 3")
        if out == "NOGIT":
            raise ScheduleError(f"git isn't installed on {dest} (try `xcode-select --install` there).")
        if rc != 0 or not out.startswith("/"):
            raise ScheduleError(f"No python found on {dest} (looked for {', '.join(cands)}).")
        python = out.splitlines()[-1]
        print(f"[1/5] {dest}: git ok, python {python}")
        rc, out, err = ssh_run(dest, f"if [ -d {REMOTE_HOME}/.git ]; then cd {REMOTE_HOME} && "
                                     f"if [ -n \"$(git status --porcelain)\" ]; then echo DIRTY; exit 3; fi && "
                                     f"git pull -q --ff-only && echo UPDATED; "
                                     f"else git clone -q {REPO_URL} {REMOTE_HOME} && echo CLONED; fi")
        if out == "DIRTY":
            raise ScheduleError(f"{REMOTE_HOME} on {dest} has local changes; commit or discard them first.")
        if rc != 0:
            raise ScheduleError(f"Couldn't clone/update on {dest}: {err or out}")
        print(f"[2/5] {REMOTE_HOME} {out.lower()}")
        rc, out, err = ssh_run(dest, f"{python} {REMOTE_SCRIPT} schedule install-runner --python {python}")
        if rc != 0:
            raise ScheduleError(f"install-runner on {dest} failed: {err or out}")
        print(f"[3/5] {out}")

        def put(c):
            sc = c.setdefault("schedule", {})
            sc.setdefault("targets", {})[name] = {"ssh": dest, "python": python, "bluebubble": REMOTE_SCRIPT}
            sc.setdefault("default_target", name)
        update_cfg(put)
        print(f"[4/5] target '{name}' saved (default target: {sched_cfg().get('default_target')})")
        time.sleep(2)
        name_, t = resolve_target(name)
        checks = [{"check": "ssh", "status": "ok", "detail": dest}]
        checks += remote_call(name, t, "doctor", {}, timeout=REMOTE_TIMEOUT + PROBE_WAIT)["checks"]
    except ScheduleError as e:
        sys.exit(str(e))
    print("[5/5] doctor:")
    print_checks(checks, name)
    if any(c["status"] == "fail" for c in checks):
        sys.exit(1)


def main():
    p = argparse.ArgumentParser(description="iMessage access for agents")
    p.add_argument("--json", action="store_true")
    sp = p.add_subparsers(dest="cmd", required=True)
    c = sp.add_parser("chats"); c.add_argument("--limit", type=int, default=20)
    r = sp.add_parser("read"); r.add_argument("who"); r.add_argument("--limit", type=int, default=50); r.add_argument("--since")
    s = sp.add_parser("search"); s.add_argument("text"); s.add_argument("--who"); s.add_argument("--limit", type=int, default=30); s.add_argument("--since")
    u = sp.add_parser("unread"); u.add_argument("--limit", type=int, default=30)
    w = sp.add_parser("send"); w.add_argument("who"); w.add_argument("text", nargs="?", default="")
    w.add_argument("--file", action="append", metavar="PATH", help="attach a file (repeatable)")
    w.add_argument("--new", action="store_true",
                   help="start a conversation: people with no thread yet, or a new group of \"A, B, C\"")
    w.add_argument("--service", choices=SERVICES[1:],
                   help="one person only: send over this service (sms/rcs for Android)")
    w.add_argument("--name", help="with --new: name the new group")
    w.add_argument("--dry-run", action="store_true")
    rx = sp.add_parser("react", help="tapback a message: love, like, dislike, laugh, emphasize, question")
    rx.add_argument("who"); rx.add_argument("reaction")
    rx.add_argument("--match", help="react to their newest message containing this text (default: their newest)")
    rx.add_argument("--dry-run", action="store_true")
    mo = sp.add_parser("mode"); mo.add_argument("new", nargs="?", choices=MODES)
    sc = sp.add_parser("schedule", help="send a text later, from this Mac or an always-on one")
    ssp = sc.add_subparsers(dest="scmd", required=True,
                             metavar="{add,list,cancel,setup,doctor,install-runner,run-due}")
    sa = ssp.add_parser("add"); sa.add_argument("who"); sa.add_argument("text")
    sa.add_argument("--at", required=True, help="'2026-11-30 09:00', '9am', 'tomorrow 9am', '+30m', '+1d'")
    sa.add_argument("--on", help="target: local or a name from `schedule setup`")
    sa.add_argument("--file", action="append", metavar="PATH", help=argparse.SUPPRESS)
    sa.add_argument("--new", action="store_true", help="start a new conversation or group when it sends")
    sa.add_argument("--service", choices=SERVICES[1:], help="one person only: send over this service")
    sa.add_argument("--name", help="name for the new group (with --new)")
    sa.add_argument("--dry-run", action="store_true")
    sl = ssp.add_parser("list"); sl.add_argument("--on"); sl.add_argument("--all", action="store_true")
    sx = ssp.add_parser("cancel"); sx.add_argument("id"); sx.add_argument("--on")
    su = ssp.add_parser("setup"); su.add_argument("target"); su.add_argument("--ssh"); su.add_argument("--python")
    sd = ssp.add_parser("doctor"); sd.add_argument("--on")
    si = ssp.add_parser("install-runner"); si.add_argument("--python")
    srd = ssp.add_parser("run-due")
    sr = ssp.add_parser("remote"); sr.add_argument("op", choices=("preview", "enqueue", "list", "cancel", "doctor"))
    wa = sp.add_parser("wa", help="WhatsApp: read and search chats, and send through a linked device")
    wsp = wa.add_subparsers(dest="wcmd", required=True, metavar="{chats,read,search,send,link,status,logout}")
    wc = wsp.add_parser("chats"); wc.add_argument("--limit", type=int, default=30)
    wr = wsp.add_parser("read"); wr.add_argument("who"); wr.add_argument("--limit", type=int, default=50); wr.add_argument("--since")
    wq = wsp.add_parser("search"); wq.add_argument("text"); wq.add_argument("--who"); wq.add_argument("--limit", type=int, default=30); wq.add_argument("--since")
    ws = wsp.add_parser("send"); ws.add_argument("who"); ws.add_argument("text", nargs="?", default="")
    ws.add_argument("--file", action="append", metavar="PATH", help="attach a file (repeatable); text becomes its caption")
    ws.add_argument("--dry-run", action="store_true")
    wl = wsp.add_parser("link", help="pair once; the QR code opens as an image")
    wl.add_argument("--phone", help="pair with a code for this number instead of a QR code")
    wl.add_argument("--terminal", action="store_true", help="print the QR code in the terminal instead")
    wsp.add_parser("status"); wsp.add_parser("logout")
    wh = wsp.add_parser("hub", help="share one linked device across Macs through an always-on one")
    wh.add_argument("dest", nargs="?", help="ssh destination of the hub, e.g. mini")
    wh.add_argument("--off", action="store_true", help="stop syncing through a hub")
    wh.add_argument("--push", action="store_true", help="upload this Mac's keys to the hub and clear its lock")
    for x in (c, r, s, u, w, rx, mo, sa, sl, sx, su, sd, si, srd, sr, wc, wr, wq, ws):
        x.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    a = p.parse_args()
    if a.cmd == "wa":
        fn = {"chats": cmd_wa_chats, "read": cmd_wa_read, "search": cmd_wa_search, "send": cmd_wa_send,
              "hub": cmd_wa_hub}.get(a.wcmd, cmd_wa_passthrough)
    elif a.cmd == "schedule":
        fn = {"add": cmd_schedule_add, "list": cmd_schedule_list, "cancel": cmd_schedule_cancel,
              "setup": cmd_schedule_setup, "doctor": cmd_schedule_doctor, "install-runner": cmd_schedule_install_runner,
              "run-due": cmd_schedule_run_due, "remote": cmd_schedule_remote}[a.scmd]
    else:
        fn = {"chats": cmd_chats, "read": cmd_read, "search": cmd_search, "unread": cmd_unread, "send": cmd_send,
              "react": cmd_react, "mode": cmd_mode}[a.cmd]
    try:
        fn(Ctx(), a)
    except sqlite3.Error as e:
        code, message = messages_database_error(e)
        if a.json:
            print(json.dumps({"code": code, "error": message}, ensure_ascii=False))
        else:
            print(message, file=sys.stderr)
            if code == "messages_permission_denied":
                offer_full_disk_access_settings()
        raise SystemExit(1)


if __name__ == "__main__":
    main()
