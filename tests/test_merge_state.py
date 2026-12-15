#!/usr/bin/env python3
"""Тест merge_tg_state_data: guard-поля не теряются при слиянии tg_state."""
import os
import sys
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
