"""Демо без токена и сети: вымышленная выгрузка, локальная заглушка WB и страница статуса."""
import argparse
import sys
import tempfile
import time
from pathlib import Path

from tests.mock_wb import MockWB
from wbstocks import config, sync, web

PORT = 8899


def write_stocks(path: Path, changed: bool) -> None:
    rows = [(str(i), "Основной", i % 40) for i in range(1, 241)]
    rows += [(str(i), "Подольск", i % 15) for i in range(1, 91)]
    if changed:                                   # между проходами продали 12 товаров
        rows = [(b, w, a + 1) if w == "Основной" and int(b) <= 12 else (b, w, a) for b, w, a in rows]
    rows += [("301", "Основной", "12,5"), ("302", "Основной", "н/д"), ("303", "Тула", 9)]   # ошибки выгрузки
    path.write_text("баркод;склад;остаток\n" + "".join(f"{b};{w};{a}\n" for b, w, a in rows), encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--check", action="store_true", help="выполнить проходы и выйти, страницу не поднимать")
    args = ap.parse_args()
    wb = MockWB()
    wb.reject = {"77"}                            # этот товар WB не принимает на обоих складах, остальные должны пройти
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        env = tmp / "demo.env"
        env.write_text(
            f"WB_TOKEN=demo\nWB_MARKETPLACE_URL={wb.url}\nWB_CONTENT_URL={wb.url}\nWB_COMMON_URL={wb.url}\n"
            f"STOCKS_FILE={tmp / 'stocks.csv'}\nSTATE_DIR={tmp / 'state'}\nLOG_DIR={tmp / 'logs'}\n"
            "RATE_INTERVAL_SEC=0\nCHUNK=50\nPASS_ATTEMPTS=2\n", encoding="utf-8")
        syncer = sync.Syncer(config.load(str(env)))
        for changed in (False, True):
            write_stocks(tmp / "stocks.csv", changed)
            st = syncer.run_pass()
            print(f"отправлено {st['sent_ok']}, без изменений {st['unchanged']}, "
                  f"не прошло {st['failed_count']}, плохих строк {st['bad_count']}")
        if not args.check:
            web.make_server(syncer, "127.0.0.1", PORT)
            print(f"Страница статуса: http://127.0.0.1:{PORT}/ · остановить — Ctrl+C")
            try:
                while True:
                    time.sleep(1)
            except KeyboardInterrupt:
                pass
    wb.close()
    return 0 if (st["failed_count"], st["bad_count"]) == (2, 3) else 1


if __name__ == "__main__":
    sys.exit(main())
