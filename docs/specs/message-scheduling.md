# Spec: message scheduling

Status: audited 2026-11-29 (fresh-eyes pass + 38-seam check), revised. Branch `spec/message-scheduling`.

## 1. Problem

A user (or their agent) wants to write a text now and have it sent at a set time later, for example
"text Grace happy birthday at 9am tomorrow".

The obvious place to run the timer is the Mac the user is typing on. On a laptop that often fails:
a closed or sleeping MacBook doesn't run launchd jobs on time. They run when it wakes, so a 9:00 text
goes out at 13:40, or never if the lid stays shut. Some users have a Mac that is always on (the
author's Mac mini). It is signed into the **same Apple ID and phone number**, so a text sent from it
looks exactly like one sent from the laptop. (Checked 2026-11-29: the mini's `chat.db` shows outgoing
messages from the same iMessage address and phone number as the laptop's, over iMessage, RCS and SMS.
This shows the identity matches. It does not show that every chat and contact on the laptop also
exists on the mini; see D3.)

So scheduling has two kinds of **target**:

- **Local**: the queue and the runner are on this Mac. Works for everyone. Only as reliable as this
  Mac being awake.
- **Remote**: the message is handed over SSH to an always-on Mac, which queues and sends it. Once the
  handoff succeeds, the laptop can sleep, go offline or shut down, and the text still goes out,
  **provided the remote's runner is alive** (D10, D15). The author reaches the mini over Tailscale,
  but to the tool a target is just an SSH destination (`ssh mini`). There is no Tailscale-specific
  code.

## 2. Decisions

**D1. One `bluebubble.py`, two kinds of entry point.** Every Mac runs the same file.

- **User commands** (`schedule add|list|cancel|setup|doctor|install-runner|run-due`): what people
  and agents type, documented in README and SKILL.md.
- **Remote ops** (`schedule remote <op>`, op ∈ `preview|enqueue|list|cancel|doctor`): what the
  laptop runs on a remote over SSH. Each one reads a single JSON object on stdin and prints a single
  JSON object on stdout (D4). It **always acts on the queue of the Mac it runs on**, never forwards
  to another target, and never shows a dialog. It refuses to run unless `SSH_CONNECTION` is set, so
  an agent on that Mac can't use it as a way round `hitl` there. That check is a speed bump, not a
  sandbox: see §5. Remote ops are left out of README, SKILL.md and `--help`.

*Why separate remote ops:* reusing `schedule add` on the remote forces the question "does this call
skip the dialog?". Any flag that answers yes becomes a `hitl` bypass on every Mac. A remote op also
cannot forward again, so loops are impossible.

**D2. Config.** `~/.config/bluebubble/config.json` gains a `schedule` block:

```json
{"mode": "hitl",
 "schedule": {"default_target": "mini",
              "late_grace_minutes": 60,
              "targets": {"mini": {"ssh": "mini",
                                   "python": "/opt/homebrew/opt/python@3.14/bin/python3.14",
                                   "bluebubble": "~/BlueBubbleAgentTool/skill/imessage/bluebubble.py"}}}}
```

- `--on local|<name>` overrides `default_target` for one command. With no `schedule` block,
  `default_target` is `local` and `late_grace_minutes` is 60.
- `targets.*` are written by `schedule setup` (D14), not by hand. `ssh` must match
  `^[A-Za-z0-9_.@-]+$`. `python` and `bluebubble` must match `^~?[A-Za-z0-9_./@-]+$` (`~` only as the
  first character; `@` is needed for Homebrew paths like `python@3.14`). Anything else is refused at load, which keeps every argv value in D4
  free of shell metacharacters.
- **Every config write is read-modify-write with an atomic replace** (write `config.json.tmp`, then
  `os.replace`). The existing `set_mode` (which today writes only `{"mode": m}`) changes to this, so
  `bluebubble.py mode ...` no longer wipes the `schedule` block. Same for setup step 4.
- `late_grace_minutes` is read **on the sending Mac** (D9).

**D3. Remote `add` flow: the laptop parses and approves, the remote resolves and queues.**

1. The laptop parses `--at` into a UTC instant (D7) and validates it (past or more than 365 days
   ahead → refused). It generates the entry id (D6), which doubles as the idempotency key.
2. The laptop runs remote op `preview` with `{who, text}`. The remote resolves `who` against its own
   `chat.db` using the existing strict `resolve_one_chat` and returns `{to, guid, service}`. Nothing
   is queued. If it isn't found, the laptop prints "'Grace' not found on mini; send by number, or use
   `--on local`".
3. The laptop applies **its own** write mode (D5). In `hitl` the dialog shows `to`, `service`, the
   text, the send time in the laptop's zone with the zone name, and "will send from mini".
4. If approved, the laptop runs remote op `enqueue` with the full entry (D6, `state: "pending"`). The
   remote writes it (D8) and returns `{id}`.

Local `add` is the same sequence in one process, with no SSH and no preview/enqueue round trip.

*Why resolve on the remote:* that is the `chat.db` that will send. *Why parse time on the laptop:*
"9am" must mean the user's 9am, and the time shown in the dialog must be exactly the time queued.
*Why approve on the laptop:* nobody is at the mini to click a dialog.

**D4. The remote-op wire contract.**

- **Command line:** `ssh -o BatchMode=yes -o ConnectTimeout=15 -o ServerAliveInterval=10
  -o ServerAliveCountMax=3 <ssh> <python> <bluebubble> schedule remote <op>`. `<ssh>`, `<python>`
  and `<bluebubble>` come from the target config, already validated (D2). `<op>` is a fixed literal.
  Nothing else goes on argv: no text, no time, no id, no guid. The laptop kills the call after 60 s
  of wall-clock time.
- **Request (stdin):** a single JSON object `{"protocol": 1, ...op fields}`.
  - `preview`: `{who, text}`
  - `enqueue`: `{entry}`
  - `list`: `{all: bool}`
  - `cancel`: `{id}`, where id must match `^\d{8}-\d{4}-[0-9a-f]{6}$` on both sides
  - `doctor`: `{}`
- **Response (stdout):** a single JSON object `{"protocol": 1, "ok": true|false, "error": "...",
  ...op fields}`. Exit 0 whenever a JSON response was printed, including refusals (`ok: false`).
- **The laptop's reading of a call:** ssh exit 255 → "can't reach <target>". Any other non-zero exit,
  or stdout that isn't one JSON object → "bluebubble on <target> is missing or broken; run
  `schedule setup <target>`". A `protocol` value different from its own → "bluebubble on <target>
  is a different version; run `schedule setup <target>`".
- **Text is carried verbatim.** The existing `\n` unescape applies only to text typed as a CLI
  argument on the laptop, before it goes into JSON. The remote never unescapes.
- **Timeout or dropped connection during `enqueue`:** the laptop says "may have been queued; check
  `schedule list --on mini`", and exits non-zero. The laptop retries `enqueue` at most once, by
  itself, only on ssh exit 255, and with the **same** id. `enqueue` of an id that already exists
  returns `ok: true` with that id and changes nothing, so that retry can't double-queue. A person or
  agent re-running `add` gets a new id, which is why the message says to check `list` first.

`PROTOCOL = 1` is a constant in `bluebubble.py`. It is bumped only when a request/response shape or
the entry format (D6) changes. It is the only compatibility check, so ordinary commits on either Mac
don't break scheduling.

**D5. Approval happens once, when the message is scheduled.**

| Laptop write mode | `schedule add` |
|---|---|
| `read` | Refused. |
| `hitl` | Dialog (D3 step 3). Buttons **Schedule** / **Don't Schedule**. Times out after the existing `DIALOG_TIMEOUT` (120 s), which counts as declined. |
| `yolo` | Queued straight away. |

- The laptop logs every `add` attempt (approved, declined, timed out, refused, queued, failed) in its
  own `sent.log` with `action: "schedule-add"`, the entry id and the target.
- The remote's `enqueue` ignores the remote's `hitl`/`yolo`. It refuses only when the remote's mode
  is `read`.
- **`read` mode on the sending Mac is a kill switch.** While it is set, `run-due` sends nothing:
  pending entries stay pending, and turn `missed` if they pass the grace window (D9). `enqueue` and
  local `add` are refused.

**D6. One JSON file per entry**, at `~/.config/bluebubble/scheduled/<id>.json` on the sending Mac.
The id is `YYYYMMDD-HHMM-<6 random hex>`, with the send time in UTC, so `ls` sorts files by due time.
The laptop generates it (D3 step 1). Fields:

```json
{"id": "20261130-1400-a1b2c3", "state": "pending", "send_at": "2026-11-30T14:00:00Z",
 "created_at": "2026-11-29T21:50:12Z", "created_tz": "America/New_York",
 "who": "Grace", "to": "Grace Hopper", "guid": "iMessage;-;+15555550100", "service": "iMessage",
 "text": "happy birthday!", "approved_by": "hitl", "origin": "<laptop hostname>",
 "result": null,
 "history": [{"time": "2026-11-29T21:50:12Z", "state": "pending"}]}
```

- `result` is set when a send finishes: `{osascript_rc, status, detail}` from `deliver()` (D11).
- `state` always equals the last `history` entry's `state`. Both change together in the same atomic
  write.
- **Retention:** `list` shows pending entries and anything that finished in the last 7 days.
  `--all` shows everything. `run-due` deletes entries that finished more than 90 days ago.

**D7. Time input.** `--at` is parsed on the Mac where `add` was typed, in that Mac's local zone, into
a UTC `send_at`. Standard library only. Accepted forms:

- `2026-11-30 09:00` (also with `T`), or with an explicit offset `2026-11-30T09:00-05:00`
- `09:00`, `9am`, `9:30pm`: the next time that clock time comes round (today if still ahead, else
  tomorrow)
- `tomorrow 09:00`, `tomorrow 9am`
- `+30m`, `+2h`: that much elapsed time. `+1d`: the same clock time N days later.

Rules: a clock time that doesn't exist (spring-forward gap) is refused. One that happens twice
(fall-back) takes the first occurrence (`fold=0`). The past, or more than 365 days ahead, is refused
at parse time only. `enqueue` accepts any `send_at` not already past the grace window, so a slow
dialog click doesn't fail. `created_tz` is the IANA name from `readlink /etc/localtime`, falling back
to the `±HH:MM` offset string. All displays (dialog, `list`, including remote `list`, whose JSON the
laptop renders) show times in the displaying Mac's local zone with the zone abbreviation.

**D8. Queue writes, locking and at-most-once.**

- **Every entry write** is a temp file plus `os.replace`, made while holding `scheduled/.queue.lock`
  (`flock`, blocking, 10 s timeout). That covers enqueue, cancel and every runner transition. Readers
  skip `*.tmp`. The runner logs an unparseable entry and skips it, so one bad file never blocks the
  rest.
- `run-due` holds a second lock, `scheduled/.run.lock` (non-blocking), for its whole run. If it's
  held, the new run exits at once. So only one runner exists at a time.
- States:

```
pending → sending → sent         (deliver() status confirmed)
                  → failed       (osascript rc ≠ 0 and not seen in chat.db, or chat.db shows the
                                  message with an error: Messages says it did not go through)
                  → unconfirmed  (osascript rc 0 or timed out, and not seen in chat.db in time;
                                  or found in `sending` by a later run)
pending → missed     (D9)
pending → cancelled  (`cancel`)
```

- Per due entry the runner: takes the queue lock, re-reads the file, continues only if it is still
  `pending`, writes `sending`, releases the lock, calls `deliver()`, takes the lock again, and writes
  the final state and `result`. A `cancel` arriving while the entry is `sending` is refused ("already
  sending").
- Any entry the runner finds in `sending` must be left by a run that died mid-send, because the run
  lock guarantees no other runner is live. It becomes `unconfirmed` and is never re-sent.
- Only `pending` entries are ever sent. Nothing is retried automatically. `failed` means "Messages
  didn't confirm it". It does not prove the text never reached anyone, so the user checks
  `bluebubble.py read` before re-scheduling.

*Why:* on 2026-11-23 a send that looked stalled had gone out, and a retry texted the same person
twice.

**D9. Late entries.** For a `pending` entry past its `send_at`:

- late by `late_grace_minutes` or less (sending Mac's config, default **60**): send it.
- later than that: mark it `missed` and don't send.

*Why:* "running late, be there at 7" sent at 11pm is worse than not sent. An hour allows for a reboot
or a network blip (user's choice, 2026-11-29).

**D10. The runner.** A LaunchAgent on the sending Mac, label `com.bluebubble.scheduler`, with
`StartInterval` 30, `RunAtLoad` true, running `<python> <bluebubble.py> schedule run-due`, logging to
`~/Library/Logs/bluebubble-scheduler.log`. It is separate from any other job on that Mac.

- **`install-runner [--python PATH]`** writes the plist to `~/Library/LaunchAgents`, runs
  `launchctl bootout gui/$UID/com.bluebubble.scheduler` (ignoring "not loaded"), then
  `launchctl bootstrap gui/$UID <plist>`. So re-running it is safe. `--python` defaults to the first
  of these that exists: `/opt/homebrew/opt/python@3.14/bin/python3.14`, `/opt/homebrew/bin/python3`,
  `/usr/bin/python3`. That one list is used by both install-runner and setup.
- It works over SSH **as long as the user has a GUI login session** on that Mac (the `gui/$UID`
  domain exists only then). If there isn't one, it exits with "log in on this Mac's screen (or turn
  on auto-login), then re-run".
- The python it runs needs **Full Disk Access** (to confirm in `chat.db`) and **Automation →
  Messages**. Both can only be granted at that Mac's screen (Screen Sharing works). Over SSH the
  Automation prompt never appears and osascript hangs, which is why sends happen only in the runner.
- **Heartbeat:** every `run-due` writes `scheduled/.heartbeat` as `{time, python, protocol,
  pending_count}`, before it looks at any entry.
- **Each `run-due`, in order:** heartbeat → probe request, if any (D14) → stale `sending` →
  `unconfirmed` → due entries (D8, D9) → retention pruning (D6).
- `run-due` opens `chat.db` only if an entry is due. Commands that don't resolve or send (`list`,
  `cancel`, `doctor`, `setup`, `install-runner`, remote `list`/`cancel`/`doctor`) never open
  `chat.db` or Contacts. Today's `main()` builds `Ctx()` for every command, so it has to become lazy.

**D11. Shared send code.** Pull the "text first, then each file, confirm each in `chat.db`, stop at
the first failure" loop out of `cmd_send` into `deliver(cid, guid, text, files) → list of per-item
results` (`{item, status, osascript_rc, detail}`). `deliver()` does not log. `cmd_send` keeps logging
exactly as today (`action: "send"`). `run-due` logs once per entry with `action: "scheduled-send"`,
the entry id and the result. Scheduled entries are text-only in v1 (§4), so one item each. The
runner looks up the chat by `guid` in the sending Mac's `chat.db` just before sending (by ROWID,
since ROWIDs differ between Macs). If that guid has gone, the entry is `failed` with "chat not
found".

**D12. User commands.**

```
bluebubble.py schedule add "<who>" "<text>" --at "<time>" [--on <target>] [--dry-run]
bluebubble.py schedule list [--on <target>] [--all]
bluebubble.py schedule cancel <id> [--on <target>]      # only while pending
bluebubble.py schedule setup <target> [--ssh DEST] [--python PATH]   # from the laptop (D14)
bluebubble.py schedule doctor [--on <target>]
bluebubble.py schedule install-runner [--python PATH]   # on the sending Mac (D10)
bluebubble.py schedule run-due                          # what the LaunchAgent runs
```

- `--json` works on all of them.
- `add --dry-run` does D3 steps 1–2 (parse + resolve, remote preview where it applies) and prints
  what would be queued. It shows no dialog and queues nothing.
- `list` prints, before the table, a count of `failed`/`missed`/`unconfirmed` entries from the last 7
  days. The table shows id, local send time, recipient, the first 60 characters of the text, and
  state.
- `setup --ssh` defaults to the target name.

**D13. Fail loudly at schedule time; never fall back.** `add` exits non-zero and queues nothing
anywhere when: the target is unreachable or broken (D4), the protocol differs, the recipient doesn't
resolve, or **the sending Mac's runner looks dead**. Dead means the heartbeat is missing or more than
5 minutes old: "the scheduler on mini hasn't run since 21:14; run `schedule doctor --on mini`". This
check applies to local targets too. `preview` returns the heartbeat age, and local `add` reads it
directly. There is no fallback from remote to local, because that would bring back the "laptop
asleep" failure the user picked remote to avoid.

**D14. `schedule setup <target>`, run from the laptop.** All over SSH with the D4 options:

1. Check that `git` and a python from the D10 list exist on the remote.
2. If `~/BlueBubbleAgentTool` is missing, clone `https://github.com/nolanmak/BlueBubbleAgentTool`
   (default branch). If it's there, `git pull --ff-only`, refusing if the checkout has local changes.
   The laptop's own branch or commit doesn't matter. Compatibility is `PROTOCOL` only (D4). The
   remote path is fixed: there's no custom install location (§3).
3. Run `install-runner --python <resolved>` there.
4. Write the target into the laptop's config: `ssh`, `python` = the resolved interpreter,
   `bluebubble` = `~/BlueBubbleAgentTool/skill/imessage/bluebubble.py`. Make it `default_target` if
   there was none. If the remote has no config, create it as `{"mode": "hitl"}`. Otherwise leave the
   remote's mode alone.
5. Run `doctor --on <target>` and print its report.

Setup is safe to re-run. Re-running it is also how a remote gets updated.

**D15. `doctor` checks, and the reboot problem.** `doctor` (local, or via remote op `doctor`) reports
each of these as ok, warn or fail, with the fix:

| Check | How | Fix printed |
|---|---|---|
| SSH works (remote only) | the remote op answered | — |
| Protocol matches | `protocol` field | re-run setup |
| Runner loaded | `launchctl print gui/$UID/com.bluebubble.scheduler` exit 0 | `install-runner` / log in at the screen |
| Runner alive | heartbeat ≤ 5 min | check `~/Library/Logs/bluebubble-scheduler.log` |
| Full Disk Access and Automation | probe result (below) | grant to `<python>` at the Mac's screen |
| Survives reboot | `defaults read /Library/Preferences/com.apple.loginwindow autoLoginUser` exists; `pmset -g` autorestart = 1 | warn: turn on auto-login (Users & Groups) and "Start up automatically after a power failure" (needs admin, done by the user) |

**Probe:** doctor writes `scheduled/.probe-request` and runs
`launchctl kickstart gui/$UID/com.bluebubble.scheduler`. `run-due` sees the request, deletes it, and
runs two checks, each with a 10 s timeout: reading one row from `chat.db`, and osascript
`tell application "Messages" to get name`. It writes `scheduled/.probe-result.json` with
`{time, python, fda_ok, automation_ok, detail}`. Doctor polls for the result for up to 45 s, else
reports "runner didn't answer". The probe runs before sends, and a hung osascript is killed at 10 s,
so a probe can't block a due send for more than about 20 s.

On a Mac without auto-login, a reboot (power cut, macOS update) stops the runner until someone logs
in at the screen. Entries due in that time become `missed` once past the grace window. FileVault
can stop auto-login from being turned on at all. That is why "survives reboot" is a doctor warning
and not something setup changes. (Checked 2026-11-29: the author's mini has neither auto-login nor
autorestart turned on.)

## 3. Non-goals

- **No recurring messages.** Only one-off sends.
- **No fallback** from remote to local, or between remotes (D13).
- **No editing.** Cancel and schedule a new one.
- **No Tailscale integration.** A target is an SSH destination, and getting SSH working is the
  user's job.
- **No natural-language times** beyond D7.
- **No catch-up after a long outage.** Past the grace window means `missed` (D9).
- **No custom install path on remotes.** It is always `~/BlueBubbleAgentTool` (D14).
- **No sandboxing of agents.** Same threat model as the rest of the tool (§5).

## 4. Deferrals

- **Attachments on scheduled messages.** v1 `enqueue` and `add` refuse `--file`. Trigger: the user
  asks. Not free: it needs a remote file location (`scheduled/files/<id>/`) and its lifecycle (delete
  on sent, cancelled, missed or pruned), copying over `scp` before `enqueue` with paths kept off argv
  (D4), a partial-send state (text sent, a file failed), and a snapshot of each file at schedule time.
  None of that changes the v1 entry format beyond adding a `files` field, so `PROTOCOL` goes to 2
  then.
- **Push notification when a scheduled send fails or is missed.** For now these show in `list`'s
  count line, `doctor`, and the sending Mac's `sent.log`. Trigger: the user asks, or a missed send
  goes unnoticed for a day.

## 5. Accepted risks

- **Remote ops trust anything arriving over SSH.** An agent with a shell on the laptop could run
  `ssh mini … schedule remote enqueue` itself and skip the `hitl` dialog. `SSH_CONNECTION` is easy
  to fake for a local process too. This is the tool's existing threat model: write modes stop
  accidents and well-behaved agents, not a hostile agent with an unrestricted shell. Compensating
  controls: remote ops aren't in README, SKILL.md or `--help`, and SKILL.md tells agents to use only
  user commands. Each entry records `approved_by` and `origin`. `read` mode on the sending Mac stops
  all sends, including anything already queued (D5). Ends if the tool ever claims to sandbox agents.
- **A reboot without auto-login silences the runner** (D15). Mitigated by `doctor`'s warning and by
  D13 refusing new entries while the heartbeat is stale. Already-queued entries can still be missed.
  Ends when the user turns on auto-login and autorestart.

## 6. Open threads

- None blocking. Resolved 2026-11-29: remote setup → D14 (user chose a setup command); late grace →
  60 min (D9, user's choice); audit findings folded into D1–D15.
- The author's mini still needs auto-login and autorestart turned on by the user (D15). This doesn't
  block the build, only the "no matter what" promise.

## 7. Build order

1. **Config and `deliver()` refactor.** Atomic read-modify-write config, `set_mode` included.
   `deliver()` extracted. `Ctx` made lazy. `PROTOCOL` constant. Exit: existing tests pass; a test that
   `mode yolo` keeps a `schedule` block; a test that `send` logs exactly as before.
2. **Time parsing + local queue** (`add`/`list`/`cancel` on `local`). Exit: a unit test for every D7
   form and rule (DST gap refused, fold, `+1d` across DST, "09:00" when it's already 10:00, past and
   365-day refusals). An add→list→cancel round trip in a temp config dir. Atomic writes. Bad files
   skipped.
3. **`run-due`.** Exit: tests with a stubbed `deliver` for pending→sent, failed, unconfirmed, a stale
   `sending` entry, inside and outside grace, `read` mode holding sends, cancel against runner
   ordering (cancel before the `sending` write wins, cancel during `sending` is refused), the run lock
   (a second run exits), and retention pruning.
4. **`install-runner` + heartbeat + probe + local `doctor`.** Exit: the plist passes `plutil -lint`,
   and `install-runner` run twice is idempotent. Manual: a local entry 2 minutes out sends from the
   LaunchAgent, and `doctor` reports all checks.
5. **Remote ops + remote `add`/`list`/`cancel`/`doctor`.** Exit: tests with a stubbed ssh runner
   covering every D4 response shape (exit 255, 127, junk stdout, protocol mismatch, `ok: false`), a
   text full of quotes, `$`, backticks, a literal `\n` and newlines arriving byte-for-byte, and
   `enqueue` idempotency on a repeated id. A remote op refuses without `SSH_CONNECTION`.
6. **`setup`.** Exit: a stubbed-ssh test of the command sequence. Manual: `schedule setup mini`
   from the laptop, then schedule a text 3 minutes out, close the laptop lid, and it arrives on time.
7. **Docs:** README section (including the reboot caveat), SKILL.md user commands, `--help`.

## 8. Glossary

- **Target**: where an entry is queued and sent from: `local` or a named remote in config.
- **Sending Mac**: the Mac that holds the entry and runs the runner. For a remote target, that's the
  remote.
- **Scheduling Mac**: the Mac where `schedule add` was typed. It parses the time, applies its write
  mode and shows the dialog. For a local target it's the same Mac as the sending Mac.
- **Write mode** (`read`/`hitl`/`yolo`): the existing setting. It gates `add` on the scheduling Mac.
  On the sending Mac, `read` refuses enqueues and holds sends (D5). Unrelated to entry **state**
  (D8).
- **User command** vs **remote op**: see D1.
