"""What the assistant keeps to retrain the model on: a file per conversation, named by when it started and a random id,
with nothing that tells who asked, encrypted for the team; that the panel says so; and how the team takes it."""
import argparse
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from dataclasses import dataclass, field
from datetime import datetime, timezone
from unittest import mock

from iplotDataAccess.appDataAccess import AppDataAccess
from iplotlib.interface.iplotSignalAdapter import AccessHelper

from mint.assistant import controller as ctl
from mint.assistant import record
from mint.assistant.config import AssistantConfig, record_place, state_dir
from mint.assistant.prompt import ChatFormat
from mint.assistant.voice import Voice
from mint.tests.fixtures import write_csv_datasource_config
from mint.tests.qAppSingleton import ensure_qapp
from mint.tests.test_30_assistant_actions import build_window
from mint.tests.test_31_assistant_panel import ChatPanel, StubEngine
from mint.tools.assistant_train import cmd_record_collect

try:
    import cryptography  # noqa: F401
except ImportError:
    cryptography = None

NAME = re.compile(r"^\d{8}T\d{6}Z-[0-9a-f]{32}\.jsonl$")


@dataclass
class Snap:
    now: datetime = field(default_factory=lambda: datetime(2026, 11, 19, 13, 33, tzinfo=timezone.utc))
    rows: list = field(default_factory=list)
    unlisted: list = field(default_factory=list)


class WhereTheRecordsGoTest(unittest.TestCase):

    def config(self, **variables):
        names = ("MINT_ASSISTANT_RECORD", "MINT_ASSISTANT_RECORD_KEY")
        with mock.patch.dict(os.environ, {name: variables.get(name, "") for name in names}):
            return AssistantConfig.from_environment()

    def test_on_this_computer_with_1(self):
        config = self.config(MINT_ASSISTANT_RECORD="1")
        self.assertTrue(config.record)
        self.assertEqual(record_place(config), (os.path.join(state_dir(), "records"), False))

    def test_in_a_folder_shared_by_everyone(self):
        config = self.config(MINT_ASSISTANT_RECORD="/team/records", MINT_ASSISTANT_RECORD_KEY="~/team.pem")
        self.assertTrue(config.record)
        self.assertEqual(record_place(config), ("/team/records", True))
        self.assertEqual(config.record_key, os.path.expanduser("~/team.pem"))

    def test_nowhere_without_it(self):
        for value in ("", "0", "off"):
            with self.subTest(value=value):
                self.assertFalse(self.config(MINT_ASSISTANT_RECORD=value).record)


class ConversationRecordTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = os.path.join(self.tmp.name, "records")

    def keys(self):
        return record.new_key(os.path.join(self.tmp.name, "keys"))

    def conversation(self, *args, **kwargs) -> record.Conversation:
        """A conversation whose file closes before its folder goes."""
        conversation = record.Conversation(*args, **kwargs)
        self.addCleanup(conversation.close)
        return conversation

    def test_a_file_for_each_conversation_named_by_its_start_and_a_random_id(self):
        first, second = self.conversation(self.folder), self.conversation(self.folder)
        self.assertEqual(os.listdir(self.tmp.name), [], "nothing before the first entry")
        first.write_turn("t1", "smooth the pirani", Snap(), ["process r1 smooth"], "model")
        second.write_turn("t1", "zoom on the last hour", Snap(), ["range last 1 hours"], "model")
        names = sorted(os.listdir(self.folder))
        self.assertEqual(len(names), 2)
        self.assertTrue(all(NAME.match(name) for name in names), names)
        self.assertNotEqual(first.id, second.id)
        self.assertEqual([entry["request"] for entry in record.read(first.path)], ["smooth the pirani"])

    def test_nothing_in_it_tells_who_asked(self):
        rows = [{"variable": "CRYO-CP-03:MT0021-XI",
                 "pulse": "imas:hdf5?path=/home/ITER/someone/public/imasdb/test/105027/pf_active_5k"},
                {"variable": "pf_active/coil[1]/current/data", "file": "C:\\Users\\someone\\Documents\\coils.csv"},
                {"variable": "CRYO:JDOE01-XI", "file": "pressures_jdoe.xlsx"}]
        conversation = self.conversation(self.folder)
        with mock.patch.object(record.getpass, "getuser", return_value="jdoe"):
            conversation.write_turn("t1", "plot what jdoe asked for", Snap(rows=rows), ["add r1"], "model")
        with open(conversation.path, encoding="utf-8") as f:
            text = f.read()
        self.assertNotIn("jdoe", text)
        self.assertNotIn("someone", text)
        entry = record.read(conversation.path)[0]
        self.assertEqual(entry["request"], "plot what <user> asked for")
        self.assertEqual(entry["workspace"]["rows"][0], {
            "variable": "CRYO-CP-03:MT0021-XI",
            "pulse": "imas:hdf5?path=/home/ITER/<user>/public/imasdb/test/105027/pf_active_5k"})
        self.assertEqual(entry["workspace"]["rows"][1]["file"], "C:\\Users\\<user>\\Documents\\coils.csv")
        self.assertEqual(entry["workspace"]["rows"][2], {"variable": "CRYO:JDOE01-XI", "file": "pressures_<user>.xlsx"},
                         "a signal name keeps its upper case letters")

    @unittest.skipIf(cryptography is None, "cryptography is not installed")
    def test_only_the_team_reads_a_record_encrypted_with_its_key(self):
        private, public = self.keys()
        os.makedirs(self.folder)
        conversation = self.conversation(self.folder, public, shared=True)
        conversation.write_turn("c1-t1", "smooth the pirani 30s", Snap(), ["process r1 moving_average window=30s"],
                                "model")
        conversation.write("c1-1", "applied", "smooth the pirani 30s", Snap(), ["process r1 moving_average window=30s"])
        with open(conversation.path, encoding="utf-8") as f:
            text = f.read()
        self.assertNotIn("pirani", text)
        with self.assertRaises(record.RecordError):
            record.read(conversation.path)
        self.assertEqual([entry.get("outcome") for entry in record.read(conversation.path, private)], [None, "applied"])
        # What retrains the model is read with the private key.
        from mint.tools.assistant_train import cmd_feedback
        out = os.path.join(self.tmp.name, "feedback.jsonl")
        cmd_feedback(argparse.Namespace(records=[conversation.path], out=out, key=private))
        with open(out, encoding="utf-8") as f:
            self.assertEqual([json.loads(line)["request"] for line in f], ["smooth the pirani 30s"])

    @unittest.skipUnless(cryptography is not None and hasattr(os, "getuid"), "POSIX permissions")
    def test_the_private_key_is_only_for_whoever_made_it(self):
        private, _ = self.keys()
        self.assertEqual(os.stat(private).st_mode & 0o077, 0)

    def test_a_shared_folder_gets_nothing_unencrypted(self):
        os.makedirs(self.folder)
        conversation = self.conversation(self.folder, "", shared=True)
        conversation.write_turn("t1", "smooth the pirani", Snap(), ["process r1 smooth"], "model")
        self.assertEqual(os.listdir(self.folder), [])

    @unittest.skipIf(cryptography is None, "cryptography is not installed")
    def test_a_shared_folder_that_isnt_there_is_not_made(self):
        _, public = self.keys()
        conversation = self.conversation(self.folder, public, shared=True)
        conversation.write_turn("t1", "smooth the pirani", Snap(), ["process r1 smooth"], "model")
        self.assertFalse(os.path.exists(self.folder))

    @unittest.skipUnless(hasattr(os, "getuid"), "Windows keeps a file in use from being removed or replaced")
    def test_a_file_put_in_place_of_the_record_gets_nothing(self):
        os.makedirs(self.folder)
        conversation = self.conversation(self.folder)
        conversation.write_turn("t1", "smooth the pirani", Snap(), ["process r1 smooth"], "model")
        os.remove(conversation.path)
        with open(conversation.path, "w", encoding="utf-8") as f:
            f.write("someone else's\n")
        conversation.write_turn("t2", "abs of the pirani", Snap(), ["process r1 abs"], "model")
        with open(conversation.path, encoding="utf-8") as f:
            self.assertEqual(f.read(), "someone else's\n")

    @unittest.skipUnless(hasattr(os, "getuid"), "links of POSIX")
    def test_a_link_put_in_place_of_the_record_is_not_followed(self):
        os.makedirs(self.folder)
        victim = os.path.join(self.tmp.name, "profile")
        with open(victim, "w", encoding="utf-8") as f:
            f.write("mine\n")
        conversation = self.conversation(self.folder)
        conversation.write_turn("t1", "smooth the pirani", Snap(), ["process r1 smooth"], "model")
        os.remove(conversation.path)
        os.symlink(victim, conversation.path)
        conversation.write_turn("t2", "abs of the pirani", Snap(), ["process r1 abs"], "model")
        with open(victim, encoding="utf-8") as f:
            self.assertEqual(f.read(), "mine\n")

    def test_a_long_conversation_stops_being_kept(self):
        conversation = self.conversation(self.folder)
        with mock.patch.object(record, "MAX_BYTES", 2000):
            for turn in range(40):
                conversation.write_turn(f"t{turn}", "smooth the pirani", Snap(), ["process r1 smooth"], "model")
        self.assertLessEqual(os.path.getsize(conversation.path), 2000)
        self.assertGreater(len(record.read(conversation.path)), 1)


class PendingRecordTest(unittest.TestCase):
    """A record that can't be encrypted, without the package cryptography or the key of the team, waits on this computer
    as it is, and goes encrypted to its folder the next time a conversation can be."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.shared, self.pending = os.path.join(self.tmp.name, "shared"), os.path.join(self.tmp.name, "pending")
        os.makedirs(self.shared)

    def talk(self, request, key="") -> record.Conversation:
        conversation = record.Conversation(self.shared, key, shared=True, pending=self.pending)
        conversation.write_turn("t1", request, Snap(), ["process r1 smooth"], "model")
        conversation.close()
        return conversation

    def test_without_the_key_of_the_team_it_waits_here(self):
        conversation = self.talk("smooth the pirani")

        self.assertTrue(conversation.kept_here)
        self.assertEqual(os.listdir(self.shared), [])
        self.assertEqual(os.listdir(self.pending), [conversation.name])
        self.assertEqual([entry["request"] for entry in record.read(conversation.path)], ["smooth the pirani"])

    @unittest.skipIf(cryptography is None, "cryptography is not installed")
    def test_without_cryptography_it_waits_here_and_goes_encrypted_once_it_can(self):
        private, public = record.new_key(os.path.join(self.tmp.name, "keys"))
        missing = dict.fromkeys(("cryptography", "cryptography.hazmat", "cryptography.hazmat.primitives"))
        with mock.patch.dict(sys.modules, missing):
            waited = self.talk("smooth the pirani", public)
        self.assertTrue(waited.kept_here)
        self.assertEqual(os.listdir(self.shared), [])

        now = self.talk("abs of the pirani", public)

        self.assertFalse(now.kept_here)
        self.assertEqual(os.listdir(self.pending), [])
        self.assertEqual(sorted(os.listdir(self.shared)), sorted([waited.name, now.name]))
        sent = os.path.join(self.shared, waited.name)
        with open(sent, encoding="utf-8") as f:
            self.assertNotIn("pirani", f.read())
        self.assertEqual([entry["request"] for entry in record.read(sent, private)], ["smooth the pirani"])

    @unittest.skipIf(cryptography is None, "cryptography is not installed")
    def test_a_line_cut_short_when_mint_stopped_is_left_out(self):
        private, public = record.new_key(os.path.join(self.tmp.name, "keys"))
        waited = self.talk("smooth the pirani")
        with open(waited.path, "a", encoding="utf-8") as f:
            f.write('{"turn": "t2", "requ')

        self.talk("abs of the pirani", public)

        self.assertEqual([entry["request"] for entry in record.read(os.path.join(self.shared, waited.name), private)],
                         ["smooth the pirani"])

    @unittest.skipIf(cryptography is None, "cryptography is not installed")
    def test_one_that_cant_go_stays_for_the_next_time(self):
        _, public = record.new_key(os.path.join(self.tmp.name, "keys"))
        waited = self.talk("smooth the pirani")
        os.rmdir(self.shared)

        self.assertEqual(record.forward(self.pending, self.shared, public, True), 0)
        self.assertEqual(os.listdir(self.pending), [waited.name])


@unittest.skipIf(ChatPanel is None, "iplotWidgets has no chat panel")
class RecordNoticeTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.app = ensure_qapp()
        AppDataAccess.initialize(write_csv_datasource_config())
        AccessHelper.da = AppDataAccess.get_data_access()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patched = mock.patch.dict(os.environ, {"IPLOT_DUMP_PATH": self.tmp.name})
        patched.start()
        self.addCleanup(patched.stop)
        self.win = build_window()
        self.engine = StubEngine()
        self.ctl = ctl.AssistantController(self.win, AssistantConfig(enabled=True, record=True), ChatPanel,
                                           engine=self.engine)
        self.ctl.format = ChatFormat("chatml")
        self.ctl.workspace.draw = lambda: None
        self.said = []
        show = self.ctl.panel.add_assistant_message
        self.ctl.panel.add_assistant_message = lambda text: (self.said.append(text), show(text))[1]

    def tearDown(self):
        self.ctl.shutdown()  # the record ends, and its file closes before its folder goes
        self.ctl.panel.deleteLater()
        self.win.close()

    def test_the_panel_says_that_what_is_asked_is_kept(self):
        self.ctl.set_visible(True)
        self.assertEqual(self.said[0], Voice.RECORDED)

    def test_nothing_is_said_of_it_when_nothing_is_kept(self):
        self.ctl.config.record = False
        self.ctl.set_visible(True)
        self.assertNotIn(Voice.RECORDED, self.said)

    def test_the_panel_says_once_that_what_is_asked_waits_on_this_computer(self):
        shared = os.path.join(self.tmp.name, "shared")
        os.makedirs(shared)
        self.ctl.config.record_folder = shared  # and no key of the team

        self.ctl._record_turn("smooth the pirani", ["process r1 smooth"])
        self.ctl._record_turn("abs of the pirani", ["process r1 abs"])

        self.assertEqual(self.said.count(Voice.KEPT_HERE), 1)
        self.assertEqual(os.listdir(shared), [])
        self.assertEqual(len(os.listdir(os.path.join(state_dir(), "records", "pending"))), 1)

    def test_nothing_is_said_of_it_when_the_record_goes_where_it_should(self):
        self.ctl._record_turn("smooth the pirani", ["process r1 smooth"])

        self.assertNotIn(Voice.KEPT_HERE, self.said)


@unittest.skipIf(cryptography is None, "cryptography is not installed")
class CollectTest(unittest.TestCase):
    """The team reads the records of the shared folder into one of its own and takes them out of it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.shared, self.out = os.path.join(self.tmp.name, "shared"), os.path.join(self.tmp.name, "out")
        os.makedirs(self.shared)
        self.private, self.public = record.new_key(os.path.join(self.tmp.name, "keys"))

    def recorded(self, request, hours_ago) -> str:
        conversation = record.Conversation(self.shared, self.public, shared=True)
        conversation.write_turn("t1", request, Snap(), ["process r1 smooth"], "model")
        conversation.close()
        then = time.time() - hours_ago * 3600
        os.utime(conversation.path, (then, then))
        return os.path.basename(conversation.path)

    def collect(self, folder, **options):
        cmd_record_collect(argparse.Namespace(**{"folder": folder, "out": self.out, "key": self.private, "idle": 24,
                                                 "ssh": "ssh", **options}))

    def test_a_record_left_for_a_day_is_read_into_the_folder_of_the_team_and_taken_out(self):
        old, fresh = self.recorded("smooth the pirani", 30), self.recorded("abs of the pirani", 1)
        with open(os.path.join(self.shared, "notes.txt"), "w", encoding="utf-8") as f:
            f.write("not a record\n")
        self.collect(self.shared)
        self.assertEqual(sorted(os.listdir(self.shared)), sorted([fresh, "notes.txt"]), "a MINT may still write to it")
        self.assertEqual(os.listdir(self.out), [old])
        self.assertEqual([entry["request"] for entry in record.read(os.path.join(self.out, old))],
                         ["smooth the pirani"], "read without the key")

    def test_one_it_cannot_read_stays(self):
        name = f"20261119T133300Z-{'0' * 32}.jsonl"
        with open(os.path.join(self.shared, name), "w", encoding="utf-8") as f:
            f.write(json.dumps({"format": record.FORMAT, "key": "AAAA"}) + "\n")
        then = time.time() - 30 * 3600
        os.utime(os.path.join(self.shared, name), (then, then))
        self.collect(self.shared)
        self.assertEqual(os.listdir(self.shared), [name])
        self.assertEqual(os.listdir(self.out), [])

    def test_a_folder_on_another_machine_is_reached_with_ssh(self):
        old, fresh = self.recorded("smooth the pirani", 30), self.recorded("abs of the pirani", 1)
        machines = []

        def ssh(argv, **kwargs):
            """That machine, with find, tar and rm, whose folder is the shared one here."""
            machines.append(argv[:-1])
            command = argv[-1]
            self.assertIn("/team/records", command)
            names = command.partition(" -- ")[2].split()
            out = b""
            if command.startswith("find "):
                out = "".join(f"{os.path.getmtime(os.path.join(self.shared, name))} {name}\n"
                              for name in os.listdir(self.shared)).encode()
            elif " tar -cf - -- " in command:
                copy = io.BytesIO()
                with tarfile.open(fileobj=copy, mode="w") as tar:
                    for name in names:
                        tar.add(os.path.join(self.shared, name), arcname=name)
                out = copy.getvalue()
            else:
                self.assertIn(" rm -f -- ", command)
                for name in names:
                    os.remove(os.path.join(self.shared, name))
            return subprocess.CompletedProcess(argv, 0, out, b"")

        with mock.patch("mint.tools.assistant_train.subprocess.run", side_effect=ssh):
            self.collect("someone@codac:/team/records", ssh="ssh -J gateway")
        self.assertEqual(machines, [["ssh", "-J", "gateway", "someone@codac"]] * 3)
        self.assertEqual(os.listdir(self.shared), [fresh])
        self.assertEqual([entry["request"] for entry in record.read(os.path.join(self.out, old))],
                         ["smooth the pirani"])


if __name__ == "__main__":
    unittest.main()
