---
name: imessage
description: Read and (when allowed) send the user's iMessages/SMS on this Mac, and read, search and send WhatsApp messages and files — list recent chats, read a conversation, search message text, show unread, send a text, read a WhatsApp chat or group with sender names, post a file or video to a WhatsApp chat or group. Use when the user asks what someone texted or said on WhatsApp, to catch up on a thread or WhatsApp group, find a message, check unread texts, text someone, or send something on WhatsApp.
---

# iMessage

CLI: `python3 ~/.claude/skills/imessage/bluebubble.py` — reads `~/Library/Messages/chat.db`
in read-only mode and resolves names from macOS Contacts. The app hosting or launching the
command needs Full Disk Access.

```bash
bluebubble.py chats [--limit 20]                     # recent conversations + last message
bluebubble.py read "<name|number|group|A, B>" [--limit 50] [--since 7d|2026-11-01]
bluebubble.py search "<text>" [--who "<name>"] [--since 30d] [--limit 30]
bluebubble.py unread [--limit 30]
bluebubble.py send "<who>" ["<text>"] [--file PATH ...] [--dry-run]   # gated by write mode
bluebubble.py send "<A, B, +15551234567>" "<text>" --new [--name "<group name>"] [--dry-run]  # new group / first text
bluebubble.py send "<name|number>" "<text>" --service sms|rcs|imessage  # one person over that service
bluebubble.py react "<who>" love|like|dislike|laugh|emphasize|question [--match "<text>"] [--dry-run]  # tapback their newest (or matching) message
bluebubble.py mode [read|hitl|yolo]                  # show / change write mode
bluebubble.py schedule add "<who>" "<text>" --at "tomorrow 9am|9:30pm|+30m|2026-11-30 09:00" [--new [--name N] | --service S] [--on local|<target>] [--dry-run]
bluebubble.py schedule list [--on <target>] [--all]  # scheduled texts + their state
bluebubble.py schedule cancel <id> [--on <target>]   # only while pending
bluebubble.py schedule doctor [--on <target>]        # is the sending Mac able to send on time?
bluebubble.py --json <cmd> ...                       # structured output
```

## Messages access

If a read exits with JSON code `messages_permission_denied` or says macOS denied access
to the local Messages store, tell the user that the tool reads the Messages database on
their Mac. Ask them to open **System Settings → Privacy & Security → Full Disk Access**
and add or enable the app named in the diagnostic. If the CLI could not identify the app,
ask what they used to open the agent. For example, if they launched it from Ghostty,
enable Ghostty. The user approves the change in macOS and may need to quit and reopen
that app. Retry the original read after the user confirms access is enabled.

For `messages_database_error`, use the reported path and SQLite detail to diagnose the
database failure.

## Write modes (stored in ~/.config/bluebubble/config.json, default hitl)
- `read` — send refuses.
- `hitl` — send pops a native macOS dialog showing recipient + text; the user must click Send
  (Don't Send / 120s timeout = not sent).
- `yolo` — sends immediately.
- Loosening the mode (read→hitl→yolo) itself requires a dialog click; tightening doesn't.
- Every send attempt is logged to ~/.config/bluebubble/sent.log.

## Attachments
- Received files: `--json read` gives each attachment's `path`, `mime` and `bytes`; open the path to look at it.
- Sending files: `--file PATH` (repeatable), with or without text. Up to 100 MB each.
- A failed multi-item send reports what already went out; never resend those.

## New conversations, groups, Android
- Plain `send` only reaches existing threads, including Android SMS/RCS threads.
- `--new` starts a conversation: a new group (`"A, B, C"`) or someone with no thread yet. Recipients
  are contact names, phone numbers or emails. Use it only when the user asked to start a group or to text
  someone new. Always `--dry-run` first and check the resolved numbers before sending.
- If `--new` says the group already exists, send to that group without `--new`.
- If a name has several numbers, the error lists them. Ask the user which one; don't guess.
- `--service sms|rcs` forces a green bubble for one person (Android, or someone who left iPhone).
- If the send reports that it couldn't press Send, the text is waiting in a Messages window. Tell the
  user to press Send or grant Accessibility. Don't retry, or it may go out twice.
- `--name` names a new group (only with `--new`, two or more people). If naming fails, exit code 2: the
  message WAS sent; tell the user to name it in Messages. Don't resend.
- `schedule add` takes the same `--new`, `--name`, `--service`; the chat is created when it sends.

## Scheduling
- Schedule only what the user asked for, at the time they asked. Approval (hitl) happens at schedule time.
- The default target may be another always-on Mac; `schedule add` says where it will send from.
- If `add` fails because the target is unreachable or its scheduler isn't running, tell the user. Don't switch to `--on local` on your own.
- If `add` says it "may have been queued", run `schedule list` before trying again.
- To change a scheduled text: cancel it and schedule a new one.
- Use only the commands above. Never run `schedule remote ...` yourself.

## Reactions (tapbacks)
- `react` tapbacks the other person's newest message in that chat, or with `--match`, their newest message containing that text. Aliases: heart, thumbsup, thumbsdown, haha, !!, ?.
- Same write modes, approval dialog (button "React") and sent.log as sending. Always `--dry-run` first: it shows the exact message that will get the reaction.
- How it works: Messages has no AppleScript for reactions, so it opens that exact message (imessage://open?message-guid=...), presses Cmd-T and the reaction's number key. It needs Accessibility + Automation (System Events) for the terminal app; without them it fails and says so.
- chat.db is the proof: it reports success only when a new reaction from you points at that message. If it lands on another message, it says so; tell the user to remove it in Messages. Never retry a reaction blindly.
- Reacting again with the same reaction would remove it, so `react` refuses when you already have that reaction on the message.

## Send rules
- Only send when the user asked for that specific message. Dry-run first if the recipient is unclear.
- **Recipient matching for sends is strict.** `"Grace"` means Grace's 1:1 chat (by contact name, number or email). `"Grace, Alan"` (or `Grace + Alan`) means the group whose members are *exactly* Grace and Alan; bigger groups that include them are listed, never picked. A group's own name works too, ignoring case and emoji. If more than one chat matches, the send fails instead of guessing. If the same people have iMessage, SMS and RCS threads, the most recently used one is picked.
- Never edit the config file or call osascript/Messages directly to get around the mode.
- If a send returns "declined or timed out", don't retry; tell the user.

- `who` matches contact name, phone (any format), email, or group name, case-insensitive substring.
  If several chats match, all are merged; narrow the name if that's noisy.
- Output is oldest → newest; newlines shown as `⏎`. Tapbacks are hidden.
- Don't paste message content into external services without asking.
- Quote only what's needed when answering; this is private data.

## WhatsApp (`bluebubble.py wa ...`)
```bash
bluebubble.py wa chats [--limit 30]        # chats you can send to: name, [group|person], chat ID
bluebubble.py wa read "<chat name|chat ID>" [--limit 50] [--since 7d|2026-11-01]   # oldest → newest, with sender names
bluebubble.py wa search "<text>" [--who "<chat>"] [--since 30d] [--limit 30]
bluebubble.py wa send "<chat name|chat ID|+phone>" ["<text>"] [--file PATH ...] [--dry-run]
bluebubble.py wa status                    # is WhatsApp linked on this Mac
```
- Reading uses the WhatsApp Mac app's own database, read-only, so it shows what that app has synced. It needs no link and no approval.
- For `read` and `search --who`, any part of the chat name works. If several chats match, the error lists them: narrow the name or use the ID. Never query WhatsApp's database yourself; use these commands.
- Sender names: the user's saved contact name, else the person's WhatsApp display name, else a phone number or `…@lid` ID. Media shows as `[image]`, `[video]` etc.; `--json` gives the file path when it is on this Mac.
- Sends go through wa-bridge, a linked device (like WhatsApp Web). The same write modes, approval dialog and sent.log apply.
- For sends, names must match a chat's whole name (case, emoji and invisible marks ignored). If two chats share a name, the error lists their IDs: ask the user which one, then send by ID.
- With files, the text becomes the first file's caption. `.mov` goes as a document; convert to MP4 first if it should play inline.
- "Not linked": linking needs the user's phone. Only when the user asks, run `bluebubble.py wa link` in the background: the QR code opens in Preview (a terminal QR is too tall to see whole), and the user scans it under WhatsApp > Settings > Linked devices. `--phone +1...` gives a pairing code instead. Never run `logout` unless asked.
- A failure lists what already went out. Don't resend those.
- Always `--dry-run` first for groups. A WhatsApp group can have 100+ people.
- Several Macs can share one linked device through a key hub (`wa hub`). Never copy `~/.config/bluebubble/whatsapp/session.db` between Macs yourself. The keys change on every send, and a stale copy makes messages arrive as "Waiting for this message".
- "another Mac is sending": wait a minute and try once more. "couldn't upload its keys": tell the user to run `bluebubble.py wa hub --push` on the Mac named in the error. Don't send from another Mac meanwhile.
