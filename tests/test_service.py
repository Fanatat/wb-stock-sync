import json
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path

from wbstocks import config, stocksfile, sync
from tests.mock_wb import MockWB


def make_cfg(tmp: Path, url: str, **over):
    env = {"WB_TOKEN": "SECRET-TOKEN", "WB_MARKETPLACE_URL": url, "WB_CONTENT_URL": url, "WB_COMMON_URL": url,
           "STOCKS_FILE": str(tmp / "stocks.csv"), "STATE_DIR": str(tmp / "state"), "LOG_DIR": str(tmp / "logs"),
           "CHUNK": "10", "WORKERS": "4", "HTTP_RETRIES": "3", "PASS_ATTEMPTS": "3", "RATE_INTERVAL_SEC": "0"}
    env.update(over)
    envf = tmp / "test.env"       # настройки лежат в файле, как в жизни: перечитываются перед каждым проходом
    envf.write_text("".join(f"{k}={v}\n" for k, v in env.items()), encoding="utf-8")
    return config.load(str(envf))


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.wb = MockWB()
        self.cfg = make_cfg(self.tmp, self.wb.url)
        self.s = sync.Syncer(self.cfg, sleep=lambda x: None)

    def tearDown(self):
        self.wb.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self, rows, header=True):
        """rows: (баркод, остаток) — старый вид файла, или (баркод, склад, остаток)."""
        three = bool(rows) and len(rows[0]) == 3
        head = ("баркод;склад;остаток\r\n" if three else "баркод;остаток\r\n") if header else ""
        text = head + "".join(";".join(str(x) for x in r) + "\r\n" for r in rows)
        (self.tmp / "stocks.csv").write_text(text, encoding="utf-8")


class ParseTests(unittest.TestCase):
    def test_bad_rows_and_duplicates(self):
        p = stocksfile.parse_text("баркод;остаток\r\n1;5\r\n2;12,5\r\n3;н/д\r\n4;\r\n5;7\r\n5;7\r\n6;1\r\n6;2\r\n7;-3\r\n")
        self.assertEqual(p.stocks, {"основной": {"1": 5, "5": 7}})
        reasons = {b["barcode"]: b["reason"] for b in p.bad}
        self.assertEqual(set(reasons), {"2", "3", "4", "6", "7"})
        self.assertIn("дубликат", reasons["6"])



class PassTests(Base):
    def test_first_pass_sends_everything_then_only_changes(self):
        self.write([(str(i), i) for i in range(1, 26)])
        st = self.s.run_pass()
        self.assertTrue(st["ok"], st)
        self.assertEqual(st["sent_ok"], 25)
        self.assertEqual(self.wb.stocks["7"], 7)
        self.assertTrue(all(c[1] == "/api/v3/stocks/11" for c in self.wb.calls if c[0] == "PUT"))   # только «Основной склад»
        self.wb.calls.clear()
        self.write([(str(i), i if i != 3 else 99) for i in range(1, 26)])
        st = self.s.run_pass()
        self.assertEqual((st["sent_ok"], st["unchanged"]), (1, 24))
        self.assertEqual(self.wb.stocks["3"], 99)

    def test_bad_rows_skipped_rest_sent(self):
        (self.tmp / "stocks.csv").write_text("баркод;остаток\r\n1;5\r\n2;12,5\r\n3;н/д\r\n4;8\r\n", encoding="utf-8")
        st = self.s.run_pass()
        self.assertEqual(st["sent_ok"], 2)
        self.assertEqual(st["bad_count"], 2)
        self.assertNotIn("2", self.wb.stocks)

    def test_429_is_retried(self):
        self.write([("1", 5)])
        self.wb.fail_429 = 2
        orig = time.sleep
        time.sleep = lambda x: None
        try:
            st = self.s.run_pass()
        finally:
            time.sleep = orig
        self.assertTrue(st["ok"], st)
        self.assertEqual(self.wb.stocks["1"], 5)

    def test_named_rejection_does_not_block_others(self):
        self.write([(str(i), 5) for i in range(1, 8)])
        self.wb.reject = {"3"}
        st = self.s.run_pass()
        self.assertEqual(st["sent_ok"], 6)
        self.assertEqual([f["barcode"] for f in st["failed"]], ["3"])
        self.assertFalse(st["ok"])
        # плохой товар повторяем в следующем проходе, остальные не трогаем
        self.wb.calls.clear()
        st = self.s.run_pass()
        self.assertEqual(sum(c[2] for c in self.wb.calls), 1)

    def test_unknown_barcode_reported_without_request(self):
        self.write([("1", 5), ("99999", 7)])
        st = self.s.run_pass()
        self.assertEqual(st["sent_ok"], 1)
        self.assertEqual([f["barcode"] for f in st["failed"]], ["99999"])
        self.assertIn("нет карточки", st["failed"][0]["reason"])
        self.assertEqual(sum(c[2] for c in self.wb.calls if c[0] == "PUT"), 1)

    def test_systematic_400_does_not_burn_requests(self):
        self.cfg.stock_key = "sku"          # как наш первый прогон: WB отвергает формат целиком
        self.write([(str(i), 5) for i in range(1, 60)])
        st = self.s.run_pass()
        self.assertEqual(st["sent_ok"], 0)
        self.assertEqual(st["failed_count"], 59)
        self.assertLessEqual(len([c for c in self.wb.calls if c[0] == "PUT"]), 12)

    def test_unnamed_400_isolated_by_bisect(self):
        self.write([(str(i), 5) for i in range(1, 8)])
        self.wb.reject_plain = {"5"}
        st = self.s.run_pass()
        self.assertEqual(st["sent_ok"], 6)
        self.assertEqual([f["barcode"] for f in st["failed"]], ["5"])

    def test_stale_file_sets_one(self):
        self.write([(str(i), 0 if i % 2 else 9) for i in range(1, 6)])
        self.s.run_pass()
        old = time.time() - 2 * 3600
        os.utime(self.tmp / "stocks.csv", (old, old))
        st = self.s.run_pass()
        self.assertEqual(st["mode"], "stale")
        self.assertEqual(set(self.wb.stocks.values()), {1})
        self.assertEqual(len(self.wb.stocks), 5)

    def test_missing_file_sets_one_from_known(self):
        self.write([("1", 4), ("2", 0)])
        self.s.run_pass()
        (self.tmp / "stocks.csv").unlink()
        st = self.s.run_pass()
        self.assertEqual(st["mode"], "missing")
        self.assertEqual(self.wb.stocks, {"1": 1, "2": 1})

    def test_recovery_after_stale(self):
        self.write([("1", 4)])
        self.s.run_pass()
        (self.tmp / "stocks.csv").unlink()
        self.s.run_pass()
        self.write([("1", 4)])
        self.s.run_pass()
        self.assertEqual(self.wb.stocks["1"], 4)

    def test_empty_file_sends_nothing(self):
        (self.tmp / "stocks.csv").write_text("баркод;остаток\r\n", encoding="utf-8")
        st = self.s.run_pass()
        self.assertTrue(st["error"])
        self.assertEqual(self.wb.calls, [])

    def test_bad_token_reported(self):
        self.write([("1", 4)])
        self.wb.auth_ok = False
        st = self.s.run_pass()
        self.assertIn("токен", st["error"])

    def test_token_never_in_http_log(self):
        import logging
        from wbstocks.__main__ import setup_logging
        setup_logging(self.cfg.log_dir)
        self.addCleanup(self._drop_log_handlers)
        self.write([("1", 4)])
        self.s.run_pass()
        for h in logging.getLogger("wbstocks.http").handlers:
            h.flush()
        text = (self.cfg.log_dir / "http.log").read_text(encoding="utf-8")
        self.assertIn('"dir": "request"', text)
        self.assertIn('"dir": "response"', text)
        self.assertNotIn("SECRET-TOKEN", text)

    @staticmethod
    def _drop_log_handlers():
        import logging
        for name in ("wbstocks", "wbstocks.http"):
            lg = logging.getLogger(name)
            for h in list(lg.handlers):
                h.close()
                lg.removeHandler(h)

    def test_warehouse_by_name_and_restart_keeps_state(self):
        self.write([("1", 4)])
        self.s.run_pass()
        s2 = sync.Syncer(self.cfg, sleep=lambda x: None)
        self.assertEqual(s2.sent["основной"], {"1": 4})
        self.assertEqual(s2.last["sent_ok"], 1)


class ParseTwoWarehouses(unittest.TestCase):
    def test_columns_by_header_and_names(self):
        text = ("баркод;склад;остаток\r\n1;Основной;5\r\n1;Подольск;7\r\n2;Склад Подольск;3\r\n"
                "3;Подольск;н/д\r\n4;Основной;12,5\r\n5;Тула;9\r\n6;Подольск;2\r\n6;Подольск;4\r\n")
        p = stocksfile.parse_text(text, known={"основной", "подольск"})
        self.assertEqual(p.stocks, {"основной": {"1": 5}, "подольск": {"1": 7, "2": 3}})
        why = {(b["barcode"], b["warehouse"]): b["reason"] for b in p.bad}
        self.assertIn("мы не ведём", why[("5", "Тула")])
        self.assertIn("дубликат", why[("6", "Подольск")])
        self.assertEqual(len(p.bad), 5)       # н/д, 12,5, Тула и две строки дубля



class TwoWarehouses(Base):
    def rows(self):
        return [("1", "Основной", 5), ("2", "Основной", 6), ("1", "Подольск", 50), ("3", "Подольск", 30)]

    def test_each_warehouse_gets_its_own_stock(self):
        self.write(self.rows())
        st = self.s.run_pass()
        self.assertTrue(st["ok"], st)
        self.assertEqual(self.wb.by[11], {"1": 5, "2": 6})
        self.assertEqual(self.wb.by[33], {"1": 50, "3": 30})
        self.assertEqual(self.wb.by.get(22), None)               # «Другой проект» не тронут
        self.assertEqual(st["sent_ok"], 4)
        self.assertEqual({w["name"]: w["sent_ok"] for w in st["warehouses"].values()},
                         {"Основной склад": 2, "Склад Подольск": 2})

    def test_only_changed_pair_is_resent(self):
        self.write(self.rows())
        self.s.run_pass()
        self.wb.calls.clear()
        self.write([("1", "Основной", 5), ("2", "Основной", 6), ("1", "Подольск", 51), ("3", "Подольск", 30)])
        st = self.s.run_pass()
        self.assertEqual((st["sent_ok"], st["unchanged"]), (1, 3))
        self.assertEqual(self.wb.by[33]["1"], 51)
        self.assertEqual(self.wb.by[11]["1"], 5)

    def test_podolsk_failure_does_not_stop_main(self):
        self.wb.reject_wh = {33}
        self.write(self.rows())
        st = self.s.run_pass()
        self.assertEqual(self.wb.by[11], {"1": 5, "2": 6})
        self.assertFalse(st["ok"])
        self.assertEqual({f["warehouse"] for f in st["failed"]}, {"Склад Подольск"})
        self.assertIn("HTTP 404", st["failed"][0]["reason"])
        self.wb.reject_wh = set()
        st = self.s.run_pass()                                    # сам подхватил
        self.assertTrue(st["ok"], st)
        self.assertEqual(self.wb.by[33], {"1": 50, "3": 30})

    def test_podolsk_missing_in_wb_reported_main_ok(self):
        self.wb.extra_wh = []
        self.write(self.rows())
        st = self.s.run_pass()
        self.assertEqual(self.wb.by[11], {"1": 5, "2": 6})
        self.assertIn("не найден однозначно", st["warehouses"]["подольск"]["error"])

    def test_stale_sets_one_on_both(self):
        self.write(self.rows())
        self.s.run_pass()
        old = time.time() - 2 * 3600
        os.utime(self.tmp / "stocks.csv", (old, old))
        st = self.s.run_pass()
        self.assertEqual(st["mode"], "stale")
        self.assertEqual(set(self.wb.by[11].values()), {1})
        self.assertEqual(set(self.wb.by[33].values()), {1})
        self.assertEqual(set(self.wb.by[33]), {"1", "3"})

    def test_old_state_migrates_and_old_file_goes_to_main(self):
        (self.cfg.state_dir).mkdir(parents=True, exist_ok=True)
        (self.cfg.state_dir / "sent.json").write_text(json.dumps({"sent": {"1": 4}, "last_full": time.time()}), encoding="utf-8")
        s2 = sync.Syncer(self.cfg, sleep=lambda x: None)
        self.assertEqual(s2.sent, {"основной": {"1": 4}})
        self.write([("1", 4), ("2", 9)])                          # файл без колонки «склад»
        st = s2.run_pass()
        self.assertEqual(self.wb.by[11], {"2": 9})                # «1» не менялся
        self.assertNotIn(33, self.wb.by)

    def test_settings_reload_without_restart(self):
        env = self.tmp / "live.env"
        base = Path(self.cfg.env_path).read_text(encoding="utf-8")
        env.write_text(base + "WB_WAREHOUSES=Основной склад\n", encoding="utf-8")
        self.cfg.env_path = str(env)
        self.write(self.rows())
        self.s.run_pass()
        self.assertNotIn(33, self.wb.by)                          # Подольск выключен настройкой
        env.write_text(base + "WB_WAREHOUSES=Основной склад;Склад Подольск\n", encoding="utf-8")
        st = self.s.run_pass()                                    # без перезапуска включился
        self.assertEqual(self.wb.by[33], {"1": 50, "3": 30})
        self.assertEqual(len(st["warehouses"]), 2)

    def test_page_shows_both(self):
        from wbstocks import web
        self.write(self.rows())
        self.s.run_pass()
        page = web.render(self.s)
        self.assertIn("Склад Подольск", page)
        self.assertIn("Основной склад", page)


class RateLimitTests(unittest.TestCase):
    def test_many_threads_respect_shared_limit(self):
        tmp = Path(tempfile.mkdtemp())
        wb = MockWB()
        wb.min_gap = 0.25
        try:
            cfg = make_cfg(tmp, wb.url, CHUNK="5", WORKERS="20", RATE_INTERVAL_SEC="0.3")
            (tmp / "stocks.csv").write_text("баркод;остаток\r\n" + "".join(f"{i};{i}\r\n" for i in range(1, 61)), encoding="utf-8")
            st = sync.Syncer(cfg, sleep=lambda x: None).run_pass()
            self.assertTrue(st["ok"], st)
            self.assertEqual(wb.rate_429, 0)       # 12 запросов 20 потоками — ни одного 429
            self.assertEqual(len(wb.stocks), 60)
        finally:
            wb.close()
            shutil.rmtree(tmp, ignore_errors=True)


class WebTests(Base):
    def test_page_renders(self):
        from wbstocks import web
        self.write([("1", 4), ("2", "н/д")])
        self.s.run_pass()
        page = web.render(self.s)
        self.assertIn("Последний проход", page)
        self.assertIn("н/д", page)
        self.assertNotIn("SECRET-TOKEN", page)


if __name__ == "__main__":
    unittest.main()
