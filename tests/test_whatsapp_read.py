"""`wa read` and `wa search`, against a synthetic ChatStorage.sqlite and ContactsV2.sqlite.
No real WhatsApp message is touched."""
import datetime as dt, json, os, sqlite3

from test_whatsapp import APPLE, T0, WABase

GROUP = "120363425366197976@g.us"
CHRIS = "160847229902928@lid"    # saved contact, also has a display name
DANA = "222222000000001@lid"    # saved contact, no display name
SAM = "333333000000002@lid"      # not saved, display name only
GHOST = "55555000001111@lid"     # not saved, no display name, phone unknown
PHONE = "15555550125@s.whatsapp.net"  # not saved, no display name, addressed by phone
DAY = 86400


def build_wa_messages(d, contacts=True):
    db = sqlite3.connect(os.path.join(d, "ChatStorage.sqlite"))
    db.executescript("""
    create table ZWAGROUPMEMBER(Z_PK integer primary key, ZCHATSESSION integer, ZMEMBERJID varchar,
      ZCONTACTNAME varchar, ZFIRSTNAME varchar);
    create table ZWAPROFILEPUSHNAME(Z_PK integer primary key, ZJID varchar, ZPUSHNAME varchar);
    create table ZWAMEDIAITEM(Z_PK integer primary key, ZMESSAGE integer, ZTITLE varchar, ZMEDIALOCALPATH varchar,
      ZVCARDSTRING varchar, ZFILESIZE integer);
    create table ZWAMESSAGE(Z_PK integer primary key, ZCHATSESSION integer, ZGROUPMEMBER integer, ZMEDIAITEM integer,
      ZISFROMME integer, ZMESSAGETYPE integer, ZMESSAGEDATE timestamp, ZFROMJID varchar, ZTOJID varchar,
      ZPUSHNAME varchar, ZTEXT varchar);
    """)
    db.executemany("insert into ZWAGROUPMEMBER values (?,?,?,?,?)", [
        (871, 3, CHRIS, None, "+IAE="), (212, 3, DANA, None, "+IAE="), (300, 3, SAM, None, None),
        (301, 3, GHOST, None, None), (302, 3, PHONE, None, None)])
    db.executemany("insert into ZWAPROFILEPUSHNAME values (?,?,?)", [
        (1, CHRIS, "chrislikewater"), (2, SAM, "‎Sam")])
    db.executemany("insert into ZWAMEDIAITEM values (?,?,?,?,?,?)", [
        (1, 7, "launch day pic", "Media/120363425366197976@g.us/7/0/pic.jpg", "image/jpeg", 149951),
        (2, 8, None, None, "image/webp", 12254)])
    # pk, session, member, media, from me, type, date, from jid, to jid, push name blob, text
    rows = [
        (1, 3, 871, None, 0, 0, T0 - 30 * DAY, GROUP, None, None, "old news from last month"),
        (2, 3, 212, None, 0, 0, T0 + 10, GROUP, None, None, "Opus is out!!!"),
        (3, 3, 871, None, 0, 0, T0 + 20, GROUP, None, None, "LOL. Told you it would ship\nbefore the holidays"),
        (4, 3, None, None, 1, 0, T0 + 30, None, GROUP, None, "nice one @160847229902928 and @999"),
        (5, 3, 300, None, 0, 0, T0 + 40, GROUP, None, "CMCwotkGGhM=", "What's up guys"),
        (6, 3, None, None, 0, 6, T0 + 45, GROUP, None, None, SAM),            # "X joined" system row
        (7, 3, 871, 1, 0, 1, T0 + 50, GROUP, None, None, None),                 # image with a caption
        (8, 3, 301, 2, 0, 15, T0 + 60, GROUP, None, None, None),                # sticker, nothing on disk
        (9, 3, 302, None, 0, 0, T0 + 70, GROUP, None, None, "hello from a new number"),
        (10, 3, 871, None, 0, 66, T0 + 75, GROUP, None, None, None),            # unknown type, nothing to show
        (11, 4, None, None, 0, 0, T0 + 80, "15555550123@s.whatsapp.net", None, None, "you around? Opus is wild"),
        (12, 4, None, None, 1, 0, T0 + 85, None, "15555550123@s.whatsapp.net", None, "yep"),
        (13, 8, None, None, 0, 0, T0 + 40, "120363000000000003@g.us", None, None, "bye from the group you left"),
        (14, 1, None, None, 0, 0, T0 + 1, "status@broadcast", None, None, "a status update about Opus"),
    ]
    db.executemany("insert into ZWAMESSAGE values (?,?,?,?,?,?,?,?,?,?,?)", rows)
    db.commit()
    if contacts:
        c = sqlite3.connect(os.path.join(d, "ContactsV2.sqlite"))
        c.execute("create table ZWAADDRESSBOOKCONTACT(Z_PK integer primary key, ZFULLNAME varchar, ZLID varchar, "
                  "ZWHATSAPPID varchar)")
        c.executemany("insert into ZWAADDRESSBOOKCONTACT(ZFULLNAME, ZLID, ZWHATSAPPID) values (?,?,?)", [
            ("Chris Crimi", CHRIS, "15555550123@s.whatsapp.net"),
            ("Dana Okafor", DANA, "15555550124@s.whatsapp.net"),
            (None, GHOST, None)])
        c.commit()


class WAReadBase(WABase):
    contacts = True

    def setUp(self):
        super().setUp()
        build_wa_messages(self.tmp.name, self.contacts)

    def read(self, *args, **env):
        r = self.run_cli("--json", "wa", *args, **env)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)


class WARead(WAReadBase):
    def test_group_messages_come_oldest_first_with_sender_names(self):
        msgs = self.read("read", "pre-trillionaires chat")
        self.assertEqual([m["id"] for m in msgs], [1, 2, 3, 4, 5, 7, 8, 9])
        who = {m["id"]: m["from"] for m in msgs}
        self.assertEqual(who[3], "Chris Crimi")   # the name you saved beats the name they chose
        self.assertEqual(who[2], "Dana Okafor")     # saved contact with no display name
        self.assertEqual(who[5], "Sam")          # not saved: their display name, marks stripped
        self.assertEqual(who[4], "me")
        self.assertTrue(all(m["chat"] == "pre-trillionaires chat" for m in msgs))

    def test_sender_with_no_name_anywhere_shows_number_or_id(self):
        who = {m["id"]: m["from"] for m in self.read("read", GROUP)}
        self.assertEqual(who[9], "+15555550125")  # phone-addressed member: the number
        self.assertEqual(who[8], GHOST)            # hidden number and no name: only the WhatsApp ID is known

    def test_plain_output_matches_imessage_read(self):
        r = self.run_cli("wa", "read", "pre-trillionaires chat", "--limit", "20")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("[pre-trillionaires chat] Chris Crimi: LOL. Told you it would ship ⏎ before the holidays",
                      r.stdout)
        self.assertNotIn("+IAE=", r.stdout)
        self.assertNotIn("CMCwotkGGhM=", r.stdout)

    def test_chat_name_can_be_partial(self):
        self.assertEqual(len(self.read("read", "pre trill")), 8)
        self.assertEqual([m["id"] for m in self.read("read", "chris")], [11, 12])

    def test_one_to_one_chat_uses_the_chat_name(self):
        msgs = self.read("read", "Chris Crimi")
        self.assertEqual([(m["from"], m["text"]) for m in msgs], [("Chris Crimi", "you around? Opus is wild"), ("me", "yep")])

    def test_several_matching_chats_are_listed_not_merged(self):
        r = self.run_cli("wa", "read", "book club")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("120363000000000001@g.us", r.stderr)
        self.assertIn("120363000000000002@g.us", r.stderr)
        self.assertEqual(r.stdout, "")

    def test_unknown_chat_is_explained(self):
        r = self.run_cli("wa", "read", "nobody at all")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("wa chats", r.stderr)
        self.assertNotIn("Traceback", r.stderr)

    def test_a_group_you_left_is_readable_by_id_only(self):
        self.assertNotEqual(self.run_cli("wa", "read", "Old Group").returncode, 0)
        self.assertEqual([m["id"] for m in self.read("read", "120363000000000003@g.us")], [13])

    def test_limit_keeps_the_newest(self):
        self.assertEqual([m["id"] for m in self.read("read", GROUP, "--limit", "2")], [8, 9])

    def test_since_drops_older_messages(self):
        day = dt.datetime.fromtimestamp(T0 + APPLE - 5 * DAY).strftime("%Y-%m-%d")
        ids = [m["id"] for m in self.read("read", GROUP, "--since", day)]
        self.assertNotIn(1, ids)
        self.assertIn(2, ids)
        self.assertEqual([m["id"] for m in self.read("read", GROUP, "--since", "9000d")][0], 1)

    def test_system_rows_and_unknown_empty_types_are_hidden(self):
        ids = [m["id"] for m in self.read("read", GROUP)]
        self.assertNotIn(6, ids)
        self.assertNotIn(10, ids)

    def test_media_is_tagged_and_downloaded_files_have_paths(self):
        msgs = {m["id"]: m for m in self.read("read", GROUP)}
        self.assertEqual(msgs[7]["text"], "launch day pic [image]")
        att = msgs[7]["attachments"][0]
        self.assertEqual(att["path"], os.path.join(self.tmp.name, "Message", "Media", GROUP, "7", "0", "pic.jpg"))
        self.assertEqual((att["name"], att["mime"], att["bytes"]), ("pic.jpg", "image/jpeg", 149951))
        self.assertEqual(msgs[8]["text"], "[sticker]")
        self.assertNotIn("attachments", msgs[8])  # never downloaded to this Mac: no path to give

    def test_mentions_become_names(self):
        msgs = {m["id"]: m for m in self.read("read", GROUP)}
        self.assertEqual(msgs[4]["text"], "nice one @Chris Crimi and @999")

    def test_missing_database_is_explained(self):
        r = self.run_cli("wa", "read", GROUP, BUBBLE_WA_DB=os.path.join(self.tmp.name, "nope.sqlite"))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("WhatsApp", r.stderr)
        self.assertNotIn("Traceback", r.stderr)

    def test_reading_needs_no_bridge_and_writes_nothing(self):
        self.read("read", GROUP, BUBBLE_WA_BRIDGE=os.path.join(self.tmp.name, "missing-bridge"))
        self.assertEqual(self.bridge_calls(), [])
        self.assertFalse(os.path.exists(os.path.join(self.env["BUBBLE_CONFIG_DIR"], "sent.log")))


class WAReadWithoutContacts(WAReadBase):
    contacts = False

    def test_falls_back_to_display_names(self):
        who = {m["id"]: m["from"] for m in self.read("read", GROUP)}
        self.assertEqual(who[3], "chrislikewater")
        self.assertEqual(who[5], "Sam")
        self.assertEqual(who[2], DANA)  # no display name and no contacts database: only the ID is known


class WASearch(WAReadBase):
    def test_search_spans_chats_and_ignores_case(self):
        msgs = self.read("search", "opus")
        self.assertEqual([(m["id"], m["chat"], m["from"]) for m in msgs],
                         [(2, "pre-trillionaires chat", "Dana Okafor"), (11, "Chris Crimi", "Chris Crimi")])

    def test_search_skips_status_updates(self):
        self.assertNotIn(14, [m["id"] for m in self.read("search", "opus")])

    def test_search_within_one_chat(self):
        self.assertEqual([m["id"] for m in self.read("search", "opus", "--who", "pre trill")], [2])

    def test_search_finds_captions(self):
        self.assertEqual([m["id"] for m in self.read("search", "launch day")], [7])

    def test_search_limit_and_since(self):
        self.assertEqual([m["id"] for m in self.read("search", "opus", "--limit", "1")], [11])
        self.assertEqual(self.read("search", "old news", "--since", "1d"), [])
        self.assertEqual([m["id"] for m in self.read("search", "old news", "--since", "9000d")], [1])

    def test_no_hits_is_an_empty_result(self):
        self.assertEqual(self.read("search", "zzz-not-there"), [])


if __name__ == "__main__":
    import unittest
    unittest.main()
