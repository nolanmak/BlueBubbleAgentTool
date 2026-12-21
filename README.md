# BlueBubbleAgentTool

Let Claude Code (or Codex, or any agent with a shell) **read your iMessages** on macOS, and **send, react and schedule only when you allow it**. It can also **read and search WhatsApp** chats and send WhatsApp messages and files.

`bluebubble` is a single-file Python CLI plus an agent skill. It reads `~/Library/Messages/chat.db` in read-only mode, resolves names from your macOS Contacts, and sends through Messages.app. There are no dependencies beyond the Python 3 that ships with macOS (WhatsApp uses a small bundled Go helper).

What it does:

- **Read**: chats, threads, search and unread, with names from Contacts and the hidden `attributedBody` text decoded.
- **Send**: texts and files to people and groups, new conversations and groups, SMS/RCS for Android.
- **React**: tapback a message (❤️ 👍 👎 😂 ‼️ ❓), confirmed in `chat.db` against the exact message.
- **Schedule**: send later, from this Mac or an always-on one.
- **WhatsApp**: read and search chats with sender names, and send texts and files through a linked device.
- **Guardrails**: every write goes through a write mode (`read`, `hitl` with a native approval dialog, or `yolo`), is confirmed in the database rather than trusted, and is logged.

```text
$ bluebubble.py chats --limit 2
2026-11-23 10:22  Grace Hopper
    Grace Hopper: found the bug, it was a moth
2026-11-23 09:35  Book Club
    me: next week works
```

> Not affiliated with [BlueBubbles](https://bluebubbles.app). This tool needs no server and keeps System Integrity Protection on; it uses only `chat.db`, AppleScript and (for reactions and group names) Accessibility.

## Commands

```bash
bluebubble.py chats  [--limit 20]                       # recent conversations + last message
bluebubble.py read   "<name|number|email|group|A, B>" [--limit 50] [--since 7d|2026-11-01]
bluebubble.py search "<text>" [--who "<name>"] [--since 30d] [--limit 30]
bluebubble.py unread [--limit 30]
bluebubble.py send   "<who>" ["<text>"] [--file PATH ...] [--dry-run]   # gated by write mode
bluebubble.py send   "<A, B, +15551234567>" "<text>" --new [--name "<group name>"]   # start a group / first text
bluebubble.py send   "<name|number>" "<text>" --service sms|rcs|imessage   # one person, over that service
bluebubble.py react  "<who>" love|like|dislike|laugh|emphasize|question [--match "<text>"] [--dry-run]
bluebubble.py mode   [read|hitl|yolo]                   # show / change write mode
bluebubble.py schedule add "<who>" "<text>" --at "<time>" [--new [--name N] | --service S] [--on <target>] [--dry-run]
bluebubble.py schedule list|cancel <id>|doctor [--on <target>]
bluebubble.py schedule setup <target> [--ssh DEST]      # use an always-on Mac as the sender
bluebubble.py wa     chats|read|search|send|link|status|hub ...     # WhatsApp (see below)
bluebubble.py --json <command> ...                      # structured output for agents
```

Most message text on recent macOS lives in an `attributedBody` blob, not the `text` column. `bluebubble` decodes it, so reading and search see all of your messages. Tapback reactions are hidden. Received attachments show as `[attachment: name]`; `--json` adds each file's local path and type so an agent can open it.

### Sending files

```bash
bluebubble.py send "Grace" "here's the deck" --file ~/Downloads/deck.pdf --file ~/Desktop/photo.jpg
```

Messages can't read files from most folders (the send fails with error 25), so each file is first copied into `~/Library/Messages/Attachments/bluebubble/`; the copy is kept because the sent message points at it. The approval dialog lists every file. The text goes first, then each file, and each one counts as sent only once its transfer completes in `chat.db`. If an item fails, the rest are not attempted and the log records which ones went out. Limit: 100 MB per file.

### Reactions

```bash
bluebubble.py react "Grace" love --dry-run                 # shows the message that will get the ❤️
bluebubble.py react "Grace" laugh --match "that meeting"   # their newest message containing that text
```

Messages has no AppleScript command for tapbacks, so `react` opens the exact message by its guid (`imessage://open?message-guid=…`), presses Cmd-T and the reaction's number key (1 ❤️, 2 👍, 3 👎, 4 😂, 5 ‼️, 6 ❓). It counts as done only when `chat.db` shows a new reaction from you pointing at that message's guid; if it landed elsewhere, the command fails and says which message. It refuses to repeat a reaction you already gave, because that would remove it. It needs Accessibility and Automation (System Events) for your terminal app. The BlueBubbles server can react without UI scripting, but only through its Private API, which requires disabling SIP.

## New conversations, group chats and Android

`send` normally goes only to a thread that already exists. Add `--new` to start one:

```bash
bluebubble.py send "Grace, Alan, +1 555 123 4567" "dinner Friday?" --new --name "Dinner Club"   # new named group
bluebubble.py send "+1 555 123 4567" "hi, it's Nolan" --new                  # someone you've never texted
bluebubble.py send "Grace" "hi" --service sms                                 # force a green bubble (Android)
```

- **Recipients** are names from Contacts, phone numbers or emails, separated by `,` `+` or `&`. A bare 10-digit number is US/Canada; anywhere else needs `+<country code>`. A name must match exactly one contact. If that contact has several numbers, the one with the most recent 1:1 thread is used; with no thread, the send fails and lists the numbers so you can pick one.
- **Groups** are started through a Messages compose window, because Messages' AppleScript can't create chats. `bluebubble` opens the window with the recipients and text filled in, checks that the focused field holds exactly that text, and presses Return. Messages then picks the service the same way it does when you type: iMessage if everyone has it, otherwise an SMS/MMS or RCS group (your iPhone relays those). Pressing Return needs a one-time grant: **Accessibility** for your terminal app, and permission for it to control **System Events**. Without them, the window stays open and the send waits up to 2 minutes for you to press Send yourself.
- **Group names** (`--name`, with `--new`). Messages' AppleScript can't set a name, so after the first message is confirmed, `bluebubble` opens the group's **Details** panel and reads what it shows. It types the name only if that panel lists every recipient; it never looks at the sidebar, which would list everyone. The name counts as set only once `chat.db` shows it on the new chat. If any step fails, the message has still gone out: the command exits with code 2 and says to name the group in Messages yourself. Naming in an SMS/MMS group depends on what the carrier supports.
- If a group with exactly those people already exists, `--new` refuses and points you to it (Messages would post there anyway).
- **Android.** Existing SMS/RCS threads already work with plain `send`. For a new Android number, `--new` lets Messages choose (it falls back to green when the number has no iMessage). To force a service for one person (say, a contact who left iPhone but still has an old iMessage thread), use `--service sms` or `--service rcs`. That path uses AppleScript only, with no window or Accessibility grant. SMS and RCS need **Text Message Forwarding** for this Mac on your iPhone (Settings → Apps → Messages → Text Message Forwarding).
- The send counts as confirmed once the message appears in `chat.db` in a chat with exactly those people. On success, the new chat's guid is printed, so you can send to it later by guid. Files (`--file`) go after the text, into the new chat.

## Scheduling

```bash
bluebubble.py schedule add "Grace" "happy birthday!" --at "tomorrow 9am"
bluebubble.py schedule list
bluebubble.py schedule cancel 20261130-1400-a1b2c3
```

`--at` takes `2026-11-30 09:00`, `9am`, `9:30pm`, `tomorrow 9am`, `+30m`, `+2h` or `+1d`, in your local time zone.

A scheduled text is sent by a small background job (a LaunchAgent that checks the queue every 30 seconds). It can run on one of two kinds of **target**:

- **`local`**: this Mac. Set it up with `bluebubble.py schedule install-runner`. A sleeping laptop sends late (or not at all, see below), so this suits a Mac that stays awake.
- **A remote Mac** that is always on and signed into the same Apple ID, such as a Mac mini. Run `bluebubble.py schedule setup mini` from your laptop (where `ssh mini` works, for example over Tailscale). It installs this tool on the mini, starts the job there, and makes `mini` your default target. After that, `schedule add` checks the recipient against the mini's Messages and hands the text to the mini. Your laptop can then sleep or go offline.

How it behaves:

- **Approval happens when you schedule.** In `hitl` mode the dialog shows the recipient, text, send time and target. Once a message is queued it sends without asking again. `read` mode on the sending Mac blocks new entries *and* holds queued ones.
- **At most once.** A message is never retried automatically. If Messages doesn't confirm a send, it's marked `failed` or `unconfirmed`, and you check `bluebubble.py read` before re-scheduling.
- **Late messages.** If the sending Mac was asleep or off, a message more than an hour late is marked `missed` and not sent. Change the window with `"late_grace_minutes"` in the `schedule` block of `config.json`.
- **Fails loudly.** `schedule add` refuses (and queues nothing) if the target can't be reached, runs a different version, can't find the recipient, or its job hasn't run in 5 minutes. It never falls back to another Mac.
- **Reboots.** The job runs only while you're logged in at that Mac's screen. Turn on auto-login and "restart after power failure" (`sudo pmset -a autorestart 1`) on the sending Mac. `schedule doctor` checks this, and checks that the job's python has Full Disk Access and permission to control Messages. Those two permissions can only be granted at that Mac's screen (Screen Sharing works).
- `--new`, `--name` and `--service` work for scheduled texts too: the group is created (and named) when the text sends. With a remote target, the remote Mac resolves the recipients, and its runner's python needs the Accessibility grant to press Send. A remote Mac on an older version refuses these entries, so run `schedule setup <target>` again after updating. Existing guid-addressed entries keep working either way.
- Text only for now; attachments can't be scheduled.

## WhatsApp

`bluebubble.py wa` sends on WhatsApp through **wa-bridge**, a small Go program in `whatsapp/` built on [whatsmeow](https://github.com/tulir/whatsmeow). It pairs once as a WhatsApp *linked device*, the same way WhatsApp Web does. After that it can send to any chat, and the WhatsApp app doesn't need to be open. Reading doesn't use the bridge: chats and messages come from the WhatsApp Mac app's local database, read-only.

```bash
bluebubble.py wa link [--phone +15551234567 | --terminal]   # once: scan the QR code (opens in Preview), or use a pairing code
bluebubble.py wa status                        # linked? as whom
bluebubble.py wa chats [--limit 30]            # chats you can send to, with their IDs
bluebubble.py wa read "<chat name|chat ID>" [--limit 50] [--since 7d|2026-11-01]
bluebubble.py wa search "<text>" [--who "<chat>"] [--since 30d] [--limit 30]
bluebubble.py wa send "<chat name|chat ID|+phone>" ["<text>"] [--file PATH ...] [--dry-run]
bluebubble.py wa logout                        # unlink this Mac
```

- **Reading.** `wa read` and `wa search` show what the WhatsApp Mac app has synced to this Mac, oldest first, in the same format as the iMessage commands. Any part of a chat's name finds it; if several chats match, they are listed and nothing is merged. A group you left is readable by its ID.
- **Sender names.** A name you saved in your contacts wins, then the display name the person chose on WhatsApp, then their phone number. Someone with no name and a hidden number shows as a WhatsApp ID (`…@lid`). `@mentions` are turned into names the same way.
- **Media.** Photos, videos, voice messages, documents and stickers show as a tag such as `[image]` after any caption. `--json` adds the file's path when WhatsApp has downloaded it to this Mac. Joins, renames, polls, calls and reactions aren't shown.
- **The same write modes and send log apply.** In `hitl` the dialog says it's a WhatsApp message.
- **Matching for sends is strict.** The whole chat name must match, ignoring case, emoji and the invisible marks WhatsApp adds to names. If two chats share a name, the send fails and lists their IDs; send by ID instead.
- **Files.** With text plus files, the text becomes the first file's caption. MP4, JPEG and PNG show inline, and MP3, M4A, AAC and OGG go as audio. Everything else, including `.mov`, goes as a document so it arrives intact.
- **Confirmation.** A send counts as done once WhatsApp's server accepts it. The bridge stops at the first failure and the CLI lists what already went out, so nothing is sent twice.
- **Your keys.** The pairing lives in `~/.config/bluebubble/whatsapp/session.db` (owner-only). Anyone with that file can send as you. Unlink with `wa logout`, or from your phone under **Linked devices**.

### Several Macs, one linked device

WhatsApp allows only a few linked devices. To send from several Macs without using more slots, copy one Mac's pairing to the others and let an always-on Mac hold the master keys:

```bash
bluebubble.py wa hub mini      # on every Mac except the hub: sync keys through the Mac at `ssh mini`
bluebubble.py wa hub           # show the setting; --off stops syncing
bluebubble.py wa hub --push    # upload this Mac's keys to the hub and clear its lock (after a failed upload)
```

The keys change with every message sent (that's how WhatsApp's encryption works). If two Macs send from the same old copy, the second one's messages get through to WhatsApp's server but show as "Waiting for this message". With a hub set, each send:

1. Takes a lock on the hub. On the hub itself, a send takes the same lock locally, so sends never overlap.
2. Downloads the newest keys.
3. Sends.
4. Uploads the keys and unlocks.

- **Hub down:** if the hub can't be reached, nothing is sent.
- **Failed upload:** if a send works but its keys can't be uploaded, the lock stays on the hub, marked, and every other Mac refuses to send until `wa hub --push` runs on that Mac.
- **Crashed send:** a lock left by a crash is cleared after 15 minutes.

> **Unofficial client.** whatsmeow isn't made by WhatsApp, and using it breaks WhatsApp's terms. Light personal use is rarely flagged, but WhatsApp can ban accounts that use it. Don't use it for bulk or automated outreach.

## Write modes

The mode is stored in `~/.config/bluebubble/config.json` and defaults to `hitl`.

| Mode   | `send` behavior |
|--------|-----------------|
| `read` | Refuses to send. |
| `hitl` | Pops a native macOS dialog showing the recipient and the exact text. It sends only if you click **Send**. **Don't Send**, or 2 minutes with no click, means nothing is sent. |
| `yolo` | Sends immediately. |

- **Loosening the mode** (`read` → `hitl` → `yolo`) pops its own approval dialog, so an agent can't quietly give itself yolo. Tightening never asks.
- **Recipient matching for sends is strict.** `"Grace"` means Grace's 1:1 chat (by contact name, number or email). `"Grace, Alan"` (or `Grace + Alan`) means the group whose members are *exactly* Grace and Alan; bigger groups that include them are listed, never picked. A group's own name works too, ignoring case and emoji. If more than one chat matches, the send fails instead of guessing. If the same people have iMessage, SMS and RCS threads, the most recently used one is picked.
- **Every send attempt is logged** to `~/.config/bluebubble/sent.log` with its outcome (refused, declined, timeout, error, confirmed, unconfirmed). A send counts as confirmed only once it appears in `chat.db`.

> **Threat model:** the modes stop accidents and well-behaved agents. They are not a sandbox. An agent with unrestricted shell access could edit the config file or call AppleScript itself. The bundled skill tells it not to. For a hard guarantee, don't give the agent an unrestricted shell.

## Install

```bash
git clone https://github.com/nolanmak/BlueBubbleAgentTool ~/BlueBubbleAgentTool
~/BlueBubbleAgentTool/install.sh        # symlinks the skill into ~/.claude/skills (and ~/.codex/skills if present)
```

`install.sh` also builds `wa-bridge` if Go is installed (`brew install go`).

Then:

1. **Full Disk Access.** In **System Settings → Privacy & Security → Full Disk Access**, enable the app hosting or launching the agent, such as Ghostty if you launched the agent from that terminal. You may need to quit and reopen the app before retrying.
2. **Automation permission.** The first send asks to let your terminal control **Messages**. Allow it.
3. **Ask your agent** things like *"what did Grace text me today?"* or *"text Book Club that I'm running late"*.

If macOS denies access to the Messages store, the CLI exits with status 1. In an
interactive terminal it offers to open the Full Disk Access pane. The user grants
access there. With `--json`, the CLI writes an object to stdout with
`"code": "messages_permission_denied"` and an `error` string containing the steps.
Other Messages database failures, including a missing or invalid database, use
`"code": "messages_database_error"` with the database path and SQLite detail.

## Why a CLI and not an MCP server?

The safety gate is a native dialog that only a human can click. That works the same whether the agent calls a CLI or an MCP tool. A CLI is simpler, has no server to run, and works in any agent with a shell. Wrapping it as an MCP server would be about 50 lines if you need it for Claude Desktop.

## Development

```bash
python3 -m unittest discover -s tests -v
(cd whatsapp && go test ./...)
```

The tests build a synthetic `chat.db`, AddressBook and WhatsApp `ChatStorage.sqlite` and `ContactsV2.sqlite`, and use a fake `wa-bridge`, so they never touch your real messages or WhatsApp account. Set `BUBBLE_DB`, `BUBBLE_ADDRESSBOOK`, `BUBBLE_WA_DB`, `BUBBLE_WA_CONTACTS`, `BUBBLE_WA_BRIDGE` and `BUBBLE_CONFIG_DIR` to point the CLI somewhere else.

## License

MIT
