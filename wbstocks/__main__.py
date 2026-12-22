"""Запуск: python3 -m wbstocks [--once] [--env путь] [--assume-fresh]"""
import argparse
import logging
import logging.handlers
import os
import signal
import sys
import threading

from . import config, sync, web


def setup_logging(log_dir):
    log_dir.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    root = logging.getLogger("wbstocks")
    root.setLevel(logging.INFO)
    console = logging.StreamHandler()
    console.setFormatter(fmt)
    f = logging.handlers.RotatingFileHandler(log_dir / "service.log", maxBytes=20_000_000, backupCount=5, encoding="utf-8")
    f.setFormatter(fmt)
    root.addHandler(console)
    root.addHandler(f)
    # полный журнал HTTP — отдельный файл, строки JSON; в консоль не дублируем
    h = logging.getLogger("wbstocks.http")
    h.propagate = False
    hf = logging.handlers.RotatingFileHandler(log_dir / "http.log", maxBytes=20_000_000, backupCount=5, encoding="utf-8")
    hf.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
    h.addHandler(hf)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="wbstocks")
    ap.add_argument("--once", action="store_true", help="один проход и выход")
    ap.add_argument("--env", help="путь к .env (по умолчанию .env рядом с проектом)")
    ap.add_argument("--assume-fresh", action="store_true",
                    help="не считать файл устаревшим по времени изменения (если файл только что скачан/распакован)")
    ap.add_argument("--no-web", action="store_true", help="не поднимать страницу статуса")
    args = ap.parse_args(argv)

    cfg = config.load(args.env)
    cfg.assume_fresh = args.assume_fresh
    setup_logging(cfg.log_dir)
    syncer = sync.Syncer(cfg)

    if args.once:
        st = syncer.run_pass()
        print(f"режим={st['mode']} отправлено={st['sent_ok']} без изменений={st['unchanged']} "
              f"не прошло={st['failed_count']} плохих строк={st['bad_count']}"
              + (f"\nОШИБКА: {st['error']}" if st["error"] else ""))
        return 0 if st["ok"] else 1

    if not args.no_web:
        try:
            web.make_server(syncer, cfg.web_host, cfg.web_port)
            logging.getLogger("wbstocks").info("страница статуса: http://%s:%d/", cfg.web_host, cfg.web_port)
        except OSError as e:      # занятый порт страницы не должен останавливать обмен остатками
            logging.getLogger("wbstocks").error("страница статуса не поднялась (порт %d: %s) — обмен идёт без неё",
                                                cfg.web_port, e)
    stop = threading.Event()
    reexec = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    if hasattr(signal, "SIGHUP"):
        # kill -HUP <pid>: после текущего прохода процесс запускается заново (новый код, те же настройки и токен),
        # состояние на диске. Пауза между проходами — доли секунды, остатки не теряются.
        signal.signal(signal.SIGHUP, lambda *_: (reexec.set(), stop.set()))
    syncer.run_forever(stop)
    if reexec.is_set():
        logging.getLogger("wbstocks").info("SIGHUP: перезапуск процесса между проходами")
        os.environ["WB_TOKEN"] = cfg.token
        os.environ["PYTHONUNBUFFERED"] = "1"
        os.execv(sys.executable, [sys.executable, "-m", "wbstocks"] + sys.argv[1:])
    return 0


if __name__ == "__main__":
    sys.exit(main())
