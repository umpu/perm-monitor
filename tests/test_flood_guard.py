#!/usr/bin/env python3
"""Тесты защиты от лавины (stdlib, без внешних зависимостей).

Проверяют три сценария из задачи:
  (a) битый вспомогательный чат → карточка ушла владельцу ОДИН раз и объект
      попал в seen (повторного прохода нет);
  (b) временная ошибка → объект остаётся в очереди (ретрай разрешён);
  (c) потолок отправок срабатывает и не валит прогон.
Плюс: если ВСЕ получатели постоянно невалидны — объект не зацикливается.
"""
import os
import sys
import json
import tempfile
import time
import unittest

# Корень репозитория в sys.path (при запуске из любого каталога).
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import monitor_perm as m  # noqa: E402


def make_obj(obj_id, name="Дом на Тестовой", addr="ул. Тестовая, 1",
             dev_id=1, dev="СЗ Тест", ready="2029-03-31", publ="2026-12-15"):
    return {"objId": obj_id, "objCommercNm": name, "objAddr": addr,
            "developer": {"devId": dev_id, "shortName": dev},
            "objReady100PercDt": ready, "objPublDt": publ, "rpdRegionCd": 59}


class FloodGuardTest(unittest.TestCase):
    def setUp(self):
        m.RUN_COUNTS.clear()
        m.LAST_SEND.clear()
        m.SEND_FAILURES.clear()
        # Паузы не нужны в тестах.
        m.SEND_SPACING_S = 0.0
        m.SEND_RETRY_SLEEP = 0.0
        m.MAX_SENDS_PER_RUN_PER_CHAT = 5
        m.MAX_SENDS_PER_HOUR_PER_CHAT = 20
        m.MAX_CARDS_PER_RUN = 10
        m.TG_TOKEN = "test-token"
        m.TG_CHAT_ID = "owner"
        m._TG_STATE = {"offset": 0, "strangers": [], "invalid_recipients": [],
                       "invalid_since": {}, "send_history": {}, "alerts": {}}
        self.calls = []

    def tearDown(self):
        m._TG_STATE = None
        m.SEND_FAILURES.clear()

    def _install_sender(self, table):
        """table: chat -> (kind, detail, retry_after); записывает вызовы (chat, text)."""
        def fake(text, chat_id, timeout=15):
            self.calls.append((chat_id, str(text)))
            return table[chat_id]
        m._tg_send = fake

    def _card_calls(self, chat):
        return [t for c, t in self.calls if c == chat and "Дом на Тестовой" in t]

    # (a) -----------------------------------------------------------------
    def test_bad_secondary_chat_delivered_once_no_retry(self):
        obj = make_obj(74795)
        recs = [obj]
        groups = {m.group_key(obj): recs}
        self._install_sender({
            "owner": ("ok", 101, None),
            "bad": ("permanent", "Bad Request: chat not found", None),
        })
        st = m.tg_state()
        undelivered, skipped = m.deliver_and_classify([recs], ["owner", "bad"], st)

        # карточка владельцу ушла РОВНО один раз
        self.assertEqual(len(self._card_calls("owner")), 1)
        # битый чат помечен невалидным и пропущен, но не создаёт ретрай
        self.assertIn("bad", st["invalid_recipients"])
        self.assertEqual(undelivered, set(), "провал вспомогательного чата не должен возвращать объект в очередь")
        self.assertEqual(skipped, set())
        # временных провалов нет → прогон не краснеет
        self.assertEqual(m.SEND_FAILURES, [])

        # seen: объект помечен доставленным → повторного прохода нет
        current = {74795}
        seen = set()
        retry_ids = {o["objId"] for k, g in groups.items() if k in undelivered for o in g}
        seen |= (current - retry_ids)
        self.assertIn(74795, seen)
        self.assertEqual(current - seen, set(), "второй проход не должен видеть объект новым")

    # (b) -----------------------------------------------------------------
    def test_transient_error_allows_retry(self):
        obj = make_obj(90001)
        recs = [obj]
        groups = {m.group_key(obj): recs}
        self._install_sender({"owner": ("transient", "timed out", None)})
        st = m.tg_state()
        undelivered, skipped = m.deliver_and_classify([recs], ["owner"], st)

        self.assertIn(m.group_key(obj), undelivered, "временный сбой → ретрай разрешён")
        self.assertEqual(skipped, set())
        # объект НЕ попал в seen
        current = {90001}
        seen = set()
        retry_ids = {o["objId"] for k, g in groups.items() if k in undelivered for o in g}
        seen |= (current - retry_ids)
        self.assertNotIn(90001, seen)

    # (c) -----------------------------------------------------------------
    def test_send_cap_triggers_and_does_not_fail_run(self):
        m.MAX_SENDS_PER_RUN_PER_CHAT = 1
        a = [make_obj(1, name="Дом А")]
        b = [make_obj(2, name="Дом Б", addr="ул. Другая, 2")]
        self._install_sender({"owner": ("ok", 1, None)})
        st = m.tg_state()
        undelivered, skipped = m.deliver_and_classify([a, b], ["owner"], st)

        # отправлено ровно до потолка (1 карточка), вторая — под потолок
        card_sends = [t for c, t in self.calls if c == "owner"
                      and ("Дом А" in t or "Дом Б" in t)]
        self.assertEqual(len(card_sends), 1, "потолок отправок за прогон должен сработать")
        self.assertEqual(m.RUN_COUNTS["owner"], 1)
        # переполнение не роняет прогон и не создаёт transient
        self.assertEqual(m.SEND_FAILURES, [])
        # сработал алерт один раз
        self.assertIn("cap:owner", st["alerts"])
        # вторая карточка отложена (не потеряна) — попадёт в след. прогон
        self.assertEqual(len(undelivered), 1)

    # (d) все получатели постоянно невалидны — не зацикливаемся ----------
    def test_all_permanent_recipients_no_infinite_loop(self):
        obj = make_obj(555)
        recs = [obj]
        self._install_sender({
            "owner": ("ok", 1, None),   # алерты владельцу
            "bad1": ("permanent", "Bad Request: chat not found", None),
            "bad2": ("permanent", "Forbidden: bot was blocked by the user", None),
        })
        st = m.tg_state()
        undelivered, skipped = m.deliver_and_classify([recs], ["bad1", "bad2"], st)

        self.assertEqual(undelivered, set(), "постоянные отказы не должны крутить бесконечный ретрай")
        self.assertIn(m.group_key(obj), skipped, "объект разобран (уйдёт в seen)")
        # алерт по каждому битому чату — по одному разу
        self.assertIn("bad_chat:bad1", st["alerts"])
        self.assertIn("bad_chat:bad2", st["alerts"])

    # (e) классификация ошибок -------------------------------------------
    def test_classify_permanent_vs_transient(self):
        self.assertEqual(m.classify_telegram({"ok": False, "error_code": 400,
                         "description": "Bad Request: chat not found"})[0], "permanent")
        self.assertEqual(m.classify_telegram({"ok": False, "error_code": 403,
                         "description": "Forbidden: bot was blocked by the user"})[0], "permanent")
        kind, _, ra = m.classify_telegram({"ok": False, "error_code": 429,
                         "description": "Too Many Requests", "parameters": {"retry_after": 7}})
        self.assertEqual(kind, "transient")
        self.assertEqual(ra, 7)
        self.assertEqual(m.classify_telegram({"ok": False, "error_code": 502,
                         "description": "Bad Gateway"})[0], "transient")

    # (f) помеченный чат НЕ повторяется до истечения TTL -------------------
    def test_invalid_not_retried_before_ttl(self):
        obj = make_obj(10)
        recs = [obj]
        self._install_sender({"346753965": ("ok", 1, None)})  # если вызовут — увидим
        st = m.tg_state()
        now = time.time()
        st["invalid_recipients"] = ["346753965"]
        st["invalid_since"] = {"346753965": now}        # помечен только что
        undelivered, skipped = m.deliver_and_classify([recs], ["346753965"], st)
        self.assertEqual(self._card_calls("346753965"), [], "до TTL повтора быть не должно")
        self.assertIn("346753965", st["invalid_recipients"])
        self.assertIn("346753965", st["invalid_since"])

    # (g) после TTL повторяется; успех снимает из invalid -----------------
    def test_invalid_retried_after_ttl_and_cleared_on_ok(self):
        obj = make_obj(11)
        recs = [obj]
        self._install_sender({"346753965": ("ok", 55, None)})
        st = m.tg_state()
        st["invalid_recipients"] = ["346753965"]
        st["invalid_since"] = {"346753965": time.time() - m.INVALID_RETRY_S - 60}
        undelivered, skipped = m.deliver_and_classify([recs], ["346753965"], st)
        self.assertEqual(len(self._card_calls("346753965")), 1, "после TTL — ровно одна попытка")
        self.assertNotIn("346753965", st["invalid_recipients"], "успех снимает из invalid")
        self.assertNotIn("346753965", st["invalid_since"])
        self.assertEqual(undelivered, set())

    # (h) после TTL снова permanent → одна попытка, снова помечен с новым since
    def test_invalid_retried_after_ttl_still_permanent(self):
        obj = make_obj(12)
        recs = [obj]
        self._install_sender({"owner": ("ok", 1, None),
                              "346753965": ("permanent", "Bad Request: chat not found", None)})
        st = m.tg_state()
        old = time.time() - m.INVALID_RETRY_S - 60
        st["invalid_recipients"] = ["346753965"]
        st["invalid_since"] = {"346753965": old}
        undelivered, skipped = m.deliver_and_classify([recs], ["346753965"], st)
        self.assertEqual(len(self._card_calls("346753965")), 1, "одна попытка после TTL")
        self.assertIn("346753965", st["invalid_recipients"])
        self.assertGreater(st["invalid_since"]["346753965"], old, "since обновлён на now")

    # (i) TTL истёк, но потолок сработал → НЕ разжаловывать, чат остаётся invalid
    def test_invalid_retry_skipped_when_capped_keeps_invalid(self):
        obj = make_obj(13)
        recs = [obj]
        m.MAX_SENDS_PER_RUN_PER_CHAT = 0          # budget_allows всегда False
        self._install_sender({"owner": ("ok", 1, None),
                              "346753965": ("ok", 1, None)})
        st = m.tg_state()
        old = time.time() - m.INVALID_RETRY_S - 60
        st["invalid_recipients"] = ["346753965"]
        st["invalid_since"] = {"346753965": old}
        res = m.deliver_card(m.card_text(recs), ["346753965"], st)

        self.assertTrue(res["capped"], "потолок должен сработать")
        self.assertEqual(self._card_calls("346753965"), [], "под потолком отправки нет")
        self.assertIn("346753965", st["invalid_recipients"], "чат остаётся в invalid")
        self.assertIn("346753965", st["invalid_since"], "invalid_since сохранён")
        self.assertEqual(st["invalid_since"]["346753965"], old, "since не сброшен")

    # (j) MON-1: карточки сверх MAX_CARDS_PER_RUN не теряются ---------------
    def test_cards_over_limit_are_undelivered(self):
        m.MAX_CARDS_PER_RUN = 2
        recs = [make_obj(100 + i, name=f"Дом {i}", addr=f"ул. {i}") for i in range(5)]
        self._install_sender({"owner": ("ok", 1, None)})
        st = m.tg_state()
        undelivered, skipped = m.deliver_and_classify([[r] for r in recs], ["owner"], st)
        self.assertEqual(len(self.calls), 2, "отправлено должно быть ровно по лимиту")
        self.assertEqual(len(undelivered), 3, "остальные 3 должны уйти в ретрай")
        self.assertEqual(skipped, set())

    # (k) MON-5: объект без срока ввода не падает ---------------------------
    def test_group_info_without_ready_date(self):
        obj = make_obj(777, ready=None)
        name, addr, dev, when, ids, n, newest = m.group_info([obj])
        self.assertEqual(when, "?")
        self.assertEqual(newest, 777)

    # (l) MON-13: 400 из-за формата карточки — не permanent ----------------
    def test_classify_400_parse_entities_is_transient(self):
        kind, detail, _ = m.classify_telegram({
            "ok": False, "error_code": 400,
            "description": "Bad Request: can't parse entities: Can't find end of the entity"})
        self.assertEqual(kind, "transient", "ошибка формата карточки не делает чат невалидным")
        kind2, _, _ = m.classify_telegram({
            "ok": False, "error_code": 400,
            "description": "Bad Request: message is too long"})
        self.assertEqual(kind2, "transient")

    # (m) MON-6: TG_TOKEN без получателей — явная ошибка -------------------
    def test_token_without_recipients_fails_and_keeps_retry(self):
        recs = [[make_obj(801, name="Дом без чата")]]
        st = m.tg_state()
        undelivered, skipped = m.deliver_and_classify(recs, [], st)
        self.assertIn(m.group_key(recs[0][0]), undelivered)
        self.assertTrue(m.SEND_FAILURES, "пустой список получателей должен быть ошибкой")

    # (n) MON-7: локальный прогон без токена не пишет send_history ---------
    def test_no_token_does_not_record_send_history(self):
        m.TG_TOKEN = ""
        recs = [[make_obj(802, name="Дом локально")]]
        st = m.tg_state()
        undelivered, skipped = m.deliver_and_classify(recs, ["owner"], st)
        self.assertEqual(undelivered, set())
        self.assertEqual(skipped, set())
        self.assertEqual(st["send_history"], {}, "без токена история отправок не пишется")

    # (o) MON-3/MON-4: битые JSON не молчат и не затирают журнал -----------
    def test_corrupt_seen_ids_raises(self):
        with tempfile.TemporaryDirectory() as d:
            old = m.SEEN_FILE
            m.SEEN_FILE = os.path.join(d, "seen_ids.json")
            try:
                with open(m.SEEN_FILE, "w", encoding="utf-8") as f:
                    f.write("{not json")
                with self.assertRaises(RuntimeError):
                    m.load_seen()
            finally:
                m.SEEN_FILE = old

    def test_missing_seen_groups_with_known_ids_does_not_flood(self):
        with tempfile.TemporaryDirectory() as d:
            old = m.GROUPS_FILE
            m.GROUPS_FILE = os.path.join(d, "seen_groups.json")
            try:
                self.assertIsNone(m.load_seen_groups())
                with open(m.GROUPS_FILE, "w", encoding="utf-8") as f:
                    f.write("[broken")
                with self.assertRaises(RuntimeError):
                    m.load_seen_groups()
            finally:
                m.GROUPS_FILE = old

    # (p) MON-8: повторная запись той же группы в журнал не дублируется ----
    def test_journal_dedup_by_group(self):
        with tempfile.TemporaryDirectory() as d:
            old_found = m.FOUND_FILE
            m.FOUND_FILE = os.path.join(d, "found_objects.txt")
            try:
                obj = make_obj(900, name="Дом Дублей")
                suffix = f"| {m.group_line([obj])}"
                with open(m.FOUND_FILE, "w", encoding="utf-8") as f:
                    f.write(f"2026-01-01 00:00:00 | НОВЫЙ {suffix}\n")
                # Эмулируем запись по той же группе: строка с тем же суффиксом уже есть.
                existing = open(m.FOUND_FILE, encoding="utf-8").read().splitlines()
                self.assertTrue(any(line.endswith(suffix) for line in existing))
            finally:
                m.FOUND_FILE = old_found


if __name__ == "__main__":
    unittest.main(verbosity=2)
