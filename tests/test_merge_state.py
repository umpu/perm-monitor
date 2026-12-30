#!/usr/bin/env python3
"""Тест merge_tg_state_data: guard-поля не теряются при слиянии tg_state."""
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, ".github"))

import merge_state as ms  # noqa: E402


class MergeTgStateTest(unittest.TestCase):
    def test_guard_fields_preserved_and_merged(self):
        ours = {
            "offset": 100, "strangers": ["a"],
            "invalid_recipients": ["111", "222"],
            "invalid_since": {"111": 1000, "222": 500},
            "send_history": {"111": [1, 2], "333": [9]},
            "alerts": {"bad_chat:111": 1000},
        }
        theirs = {
            "offset": 200, "strangers": ["b"],
            "invalid_recipients": ["222", "444"],
            "invalid_since": {"222": 800, "444": 1200},
            "send_history": {"111": [2, 3], "444": [7]},
            "alerts": {"bad_chat:111": 900, "cap:222": 1500},
        }
        m = ms.merge_tg_state_data(ours, theirs)

        # offset/stangers
        self.assertEqual(m["offset"], 200)
        self.assertEqual(m["strangers"], ["a", "b"])
        # invalid_recipients — union
        self.assertEqual(m["invalid_recipients"], ["111", "222", "444"])
        # invalid_since — max по чату, только для invalid
        self.assertEqual(m["invalid_since"], {"111": 1000, "222": 800, "444": 1200})
        # send_history — union по чату, уникальные+сортировка
        self.assertEqual(m["send_history"], {"111": [1, 2, 3], "333": [9], "444": [7]})
        # alerts — max по ключу
        self.assertEqual(m["alerts"], {"bad_chat:111": 1000, "cap:222": 1500})

    def test_all_guard_fields_survive_when_only_offset_changes(self):
        # Ровно баг из задачи: offset разный, а guard-поля должны сохраниться.
        ours = {
            "offset": 10, "strangers": [],
            "invalid_recipients": ["346753965"],
            "invalid_since": {"346753965": 1797332281.0},
            "send_history": {"1132627809": [1797332280.8]},
            "alerts": {"bad_chat:346753965": 1797332281.3},
        }
        theirs = {"offset": 20, "strangers": []}
        m = ms.merge_tg_state_data(ours, theirs)
        self.assertEqual(m["offset"], 20)
        self.assertEqual(m["invalid_recipients"], ["346753965"])
        self.assertEqual(m["invalid_since"], {"346753965": 1797332281.0})
        self.assertEqual(m["send_history"], {"1132627809": [1797332280.8]})
        self.assertEqual(m["alerts"], {"bad_chat:346753965": 1797332281.3})

    def test_none_safe(self):
        m = ms.merge_tg_state_data(
            {"offset": 5},
            {"offset": 3, "invalid_since": None, "send_history": None,
             "alerts": None, "invalid_recipients": None, "strangers": None})
        self.assertEqual(m["offset"], 5)
        self.assertEqual(m["strangers"], [])
        self.assertEqual(m["invalid_recipients"], [])
        self.assertEqual(m["invalid_since"], {})
        self.assertEqual(m["send_history"], {})
        self.assertEqual(m["alerts"], {})

    def test_invalid_since_dropped_for_non_invalid_chats(self):
        m = ms.merge_tg_state_data(
            {"invalid_recipients": ["1"], "invalid_since": {"1": 10, "2": 20}},
            {})
        self.assertEqual(m["invalid_since"], {"1": 10})


class MergeFoundTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_cwd = os.getcwd()
        os.chdir(self.tmp.name)
        self._remote = ms.remote_text

    def tearDown(self):
        ms.remote_text = self._remote
        os.chdir(self.old_cwd)
        self.tmp.cleanup()

    def _write_local(self, lines):
        with open(ms.FOUND, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + ("\n" if lines else ""))

    def _write_remote(self, text):
        ms.remote_text = lambda path: text if path == ms.FOUND else None

    def test_remote_superset_rewrites_local(self):
        # MON-2: локальная версия — строгое подмножество origin/main.
        self._write_local(["base"])
        self._write_remote("base\nremote_new\n")
        self.assertTrue(ms.merge_found(), "файл должен быть переписан")
        with open(ms.FOUND, encoding="utf-8") as f:
            lines = f.read().splitlines()
        self.assertEqual(lines, ["base", "remote_new"])

    def test_race_two_state_commits_keeps_both(self):
        self._write_local(["base", "ours_new"])
        self._write_remote("base\ntheirs_new\n")
        self.assertTrue(ms.merge_found())
        with open(ms.FOUND, encoding="utf-8") as f:
            lines = f.read().splitlines()
        self.assertEqual(set(lines), {"base", "ours_new", "theirs_new"})

    def test_identical_returns_false(self):
        self._write_local(["base", "same"])
        self._write_remote("base\nsame\n")
        self.assertFalse(ms.merge_found())


if __name__ == "__main__":
    unittest.main(verbosity=2)
