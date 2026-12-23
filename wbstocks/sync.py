"""Один проход синхронизации и бесконечный цикл."""
import json
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import config as configmod
from . import stocksfile
from .stocksfile import norm_wh
from .wb import ApiError, AuthError, Client

log = logging.getLogger("wbstocks.sync")
try:
    MSK = ZoneInfo("Europe/Moscow")
except ZoneInfoNotFoundError:  # чистый Python на Windows без пакета tzdata
    MSK = timezone(timedelta(hours=3), "MSK")
MAP_REFRESH_SEC = 600   # незнакомые баркоды перепроверяем не чаще раза в 10 минут
LIST_CAP = 500   # сколько строк «не прошло / плохих» хранить для страницы


def now_str(ts: float | None = None) -> str:
    return datetime.fromtimestamp(ts or time.time(), MSK).strftime("%Y-%m-%d %H:%M:%S МСК")


NO_CARD = "в WB нет карточки с таким баркодом (контент-API)"


def _permanent(reason: str) -> bool:
    """4xx (кроме 429) — WB отверг товар; в этом проходе повторять нечего."""
    return reason == NO_CARD or (reason.startswith("HTTP 4") and not reason.startswith("HTTP 429"))


class Syncer:
    """Ведёт остатки на нескольких складах WB. Состояние хранится по складам (ключ — norm_wh)."""

    # настройки, которые можно менять без остановки сервиса: подхватываются перед каждым проходом
    HOT = ("warehouses", "warehouse_name", "warehouse_id", "stocks_file", "stale_after_min", "interval_sec",
           "workers", "chunk", "full_resync_min", "pass_attempts")

    def __init__(self, cfg, client: Client | None = None, sleep=time.sleep):
        self.cfg = cfg
        self.client = client or Client(cfg)
        self.sleep = sleep
        self.lock = threading.Lock()
        self.wh_ids: dict[str, int] = {}       # ключ склада -> id в WB
        self._apply_warehouses()
        cfg.state_dir.mkdir(parents=True, exist_ok=True)
        self.sent_path = cfg.state_dir / "sent.json"
        self.status_path = cfg.state_dir / "status.json"
        self.sent: dict[str, dict[str, int]] = {}      # ключ склада -> {баркод: последний принятый остаток}
        self.chrt_path = cfg.state_dir / "chrt.json"
        self.chrt: dict[str, int] = {}      # баркод -> chrtId (WB принимает остатки только по chrtId)
        self.chrt_at = 0.0
        self.last_full: dict[str, float] = {}
        self.last: dict = {}
        self.history: list = []
        self._load()

    @property
    def warehouse_id(self):      # для страницы: id первого склада
        return self.wh_ids.get(self.keys[0]) if self.keys else None

    def _apply_warehouses(self):
        self.wh_cfg = {norm_wh(n): (n, i) for n, i in self.cfg.warehouses}
        self.keys = list(self.wh_cfg)
        for k, (_, i) in self.wh_cfg.items():
            if i:
                self.wh_ids[k] = i

    def reload_config(self):
        """Перечитать .env/окружение между проходами: токен и адреса не трогаем, остальное — на лету."""
        try:
            new = configmod.load(self.cfg.env_path, need_token=False)
        except Exception as e:      # битый .env не должен останавливать сервис
            log.warning("настройки не перечитаны: %r", e)
            return
        changed = [k for k in self.HOT if getattr(new, k) != getattr(self.cfg, k)]
        for k in changed:
            setattr(self.cfg, k, getattr(new, k))
        if changed:
            log.info("настройки обновлены на лету: %s", ", ".join(changed))
            self._apply_warehouses()

    # --- состояние на диске -------------------------------------------
    def _load(self):
        try:
            doc = json.loads(self.sent_path.read_text(encoding="utf-8"))
            sent, lf = doc["sent"], doc.get("last_full", {})
            if sent and not isinstance(next(iter(sent.values())), dict):    # старый формат: один склад
                sent = {self.keys[0]: sent}
            self.sent = sent
            self.last_full = lf if isinstance(lf, dict) else {self.keys[0]: lf}
        except (OSError, ValueError, KeyError, StopIteration):
            pass
        try:
            doc = json.loads(self.chrt_path.read_text(encoding="utf-8"))
            self.chrt, self.chrt_at = doc["map"], doc.get("at", 0.0)
        except (OSError, ValueError, KeyError):
            pass
        try:
            doc = json.loads(self.status_path.read_text(encoding="utf-8"))
            self.last, self.history = doc.get("last", {}), doc.get("history", [])
        except (OSError, ValueError):
            pass

    @staticmethod
    def _write(path, doc):
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)

    def _save(self):
        self._write(self.sent_path, {"sent": self.sent, "last_full": self.last_full})
        self._write(self.chrt_path, {"map": self.chrt, "at": self.chrt_at})
        self._write(self.status_path, {"last": self.last, "history": self.history})

    # --- склады ---------------------------------------------------------
    def resolve_warehouse(self, key: str) -> int:
        if key in self.wh_ids:
            return self.wh_ids[key]
        name = self.wh_cfg[key][0]
        items = self.client.warehouses()
        hit = [w for w in items if norm_wh(w.get("name", "")) == key]
        if len(hit) != 1:
            names = ", ".join(f'«{w.get("name")}» (id {w.get("id")})' for w in items) or "список пуст"
            raise ApiError(f"склад «{name}» не найден однозначно. Есть: {names}. "
                           f"Задайте WB_WAREHOUSE_IDS=\"{name}=<id>\" или поправьте WB_WAREHOUSES.")
        self.wh_ids[key] = int(hit[0]["id"])
        log.info("склад «%s» = id %s", hit[0]["name"], self.wh_ids[key])
        return self.wh_ids[key]

    # --- цель прохода -----------------------------------------------------
    def _read(self, st: dict):
        """Файл → (parsed|None, stale). При ошибке чтения возвращает ('error', ...)."""
        path = self.cfg.stocks_file
        parsed, mtime = None, None
        if path.is_file():
            mtime = path.stat().st_mtime
            st["file_mtime"] = now_str(mtime)
            st["file_age_min"] = round((time.time() - mtime) / 60, 1)
        stale = mtime is None or (not self.cfg.assume_fresh and
                                  time.time() - mtime > self.cfg.stale_after_min * 60)
        if mtime is not None:
            try:
                parsed = stocksfile.read_file(path, default_wh=self.keys[0], known=set(self.keys))
            except OSError as e:
                if not stale:
                    st["error"] = f"файл не читается: {e}"
                    return "error", stale
        return parsed, stale

    def _wh_targets(self, key: str, parsed, stale: bool, st: dict):
        """Что слать на склад: {баркод: остаток} или None (нечего слать, причина в строке ошибки)."""
        if stale:
            known = set(self.sent.get(key, {}))
            if parsed:
                known |= set(parsed.stocks.get(key, {}))
            if not known and key == self.keys[0]:      # первый запуск без файла: берём карточки (только чтение)
                self._refresh_map(force=True)
                known = set(self.chrt)
            if not known:      # склад, на который мы ещё ничего не писали, «1 всем» не ставим
                return None if key == self.keys[0] else {}
            return {s: 1 for s in known}
        return dict(parsed.stocks.get(key, {}))

    def _refresh_map(self, need: set | None = None, force: bool = False):
        """Карта баркод→chrtId. Обновляем, если её нет, если в файле есть незнакомые баркоды
        (но не чаще раза в MAP_REFRESH_SEC), и раз в полную сверку."""
        now = time.time()
        missing = bool(need) and any(b not in self.chrt for b in need)
        if force or not self.chrt or (missing and now - self.chrt_at >= MAP_REFRESH_SEC) \
                or now - self.chrt_at >= self.cfg.full_resync_min * 60:
            fresh = self.client.barcode_map()
            log.info("карточки WB: %d баркодов с chrtId", len(fresh))
            if fresh:
                self.chrt, self.chrt_at = fresh, now

    # --- проход -------------------------------------------------------------
    def run_pass(self) -> dict:
        with self.lock:
            self.reload_config()
            st = {"started": now_str(), "mode": "?", "sent_ok": 0, "unchanged": 0, "failed_count": 0,
                  "failed": [], "bad": [], "bad_count": 0, "error": None, "rows": 0, "valid": 0,
                  "warehouses": {}}
            t0 = time.time()
            try:
                parsed, stale = self._read(st)
                if parsed == "error":
                    pass
                elif parsed is not None and not stale and parsed.rows == 0:
                    st["mode"] = "normal"
                    st["error"] = "файл пуст (нет ни одной строки данных) — ничего не отправляю"
                else:
                    if stale:
                        st["mode"] = "missing" if parsed is None and not self.cfg.stocks_file.is_file() else "stale"
                    else:
                        st["mode"] = "normal"
                    if parsed:
                        st["rows"], st["valid"] = parsed.rows, parsed.valid()
                        st["bad"], st["bad_count"] = parsed.bad[:LIST_CAP], len(parsed.bad)
                    self._all_warehouses(parsed, stale, st)
            except AuthError as e:
                st["error"] = f"WB не принял токен: {e}"
            except ApiError as e:
                st["error"] = str(e)
            except Exception as e:     # цикл не должен умирать от неожиданного
                log.exception("проход упал")
                st["error"] = f"внутренняя ошибка: {e!r}"
            errs = [f"{r['name']}: {r['error']}" for r in st["warehouses"].values() if r.get("error")]
            if errs:
                st["error"] = "; ".join(([st["error"]] if st["error"] else []) + errs)
            st["warehouse_id"] = self.warehouse_id
            st["finished"] = now_str()
            st["duration_sec"] = round(time.time() - t0, 1)
            st["ok"] = not st["error"] and st["failed_count"] == 0
            self.last = st
            summary = {k: st[k] for k in ("started", "duration_sec", "mode", "sent_ok", "unchanged",
                                           "failed_count", "bad_count", "error", "ok")}
            summary["warehouses"] = {k: {"sent_ok": r["sent_ok"], "failed_count": r["failed_count"],
                                         "error": r.get("error")} for k, r in st["warehouses"].items()}
            self.history = ([summary] + self.history)[:50]
            self._save()
            log.info("проход: режим=%s отправлено=%d без изменений=%d не прошло=%d плохих строк=%d%s",
                     st["mode"], st["sent_ok"], st["unchanged"], st["failed_count"], st["bad_count"],
                     f" ОШИБКА: {st['error']}" if st["error"] else "")
            return st

    def _all_warehouses(self, parsed, stale: bool, st: dict):
        """Склады идут по очереди (лимит WB общий), внутри склада пачки уходят параллельно.
        Сбой одного склада не мешает другому."""
        for key in self.keys:
            name = self.wh_cfg[key][0]
            r = {"name": name, "id": None, "sent_ok": 0, "unchanged": 0, "failed_count": 0, "failed": [],
                 "error": None, "rows": len(parsed.stocks.get(key, {})) if parsed else 0}
            st["warehouses"][key] = r
            try:
                wid = self.resolve_warehouse(key)
                r["id"] = wid
                targets = self._wh_targets(key, parsed, stale, st)
                if targets is None:
                    r["error"] = "файла нет/устарел, а список баркодов неизвестен — ставить 1 некому" \
                        if stale else "нет данных"
                else:
                    self._send(key, wid, targets, r, st["mode"])
            except AuthError:
                raise
            except ApiError as e:
                r["error"] = str(e)
            except Exception as e:
                log.exception("склад %s: проход упал", name)
                r["error"] = f"внутренняя ошибка: {e!r}"
            st["sent_ok"] += r["sent_ok"]
            st["unchanged"] += r["unchanged"]
            st["failed_count"] += r["failed_count"]
            st["failed"] += [dict(f, warehouse=name) for f in r["failed"]]
        st["failed"] = st["failed"][:LIST_CAP]
        st["full"] = any(r.get("full") for r in st["warehouses"].values())

    def _send(self, key: str, wid: int, targets: dict, st: dict, mode: str):
        sent = self.sent.setdefault(key, {})
        now = time.time()
        full = (not sent) or now - self.last_full.get(key, 0.0) >= self.cfg.full_resync_min * 60
        st["full"] = full
        pending = sorted((s, a) for s, a in targets.items() if full or sent.get(s) != a)
        st["unchanged"] = len(targets) - len(pending)
        st["not_in_file"] = len(set(sent) - set(targets)) if mode == "normal" else 0
        self._refresh_map(need={s for s, _ in pending})
        final: dict[str, str] = {s: NO_CARD for s, _ in pending if s not in self.chrt}   # слать нечего
        pending = [(s, a) for s, a in pending if s in self.chrt]
        ok_total = 0
        transient: dict[str, str] = {}
        for rnd in range(1, self.cfg.pass_attempts + 1):
            if not pending:
                break
            chunks = [pending[i:i + self.cfg.chunk] for i in range(0, len(pending), self.cfg.chunk)]
            round_failed: dict[str, str] = {}
            with ThreadPoolExecutor(max_workers=max(1, self.cfg.workers)) as pool:
                for ok, bad in pool.map(lambda c: self.client.put_stocks(wid, [(b, self.chrt[b], a) for b, a in c]), chunks):
                    for s in ok:
                        sent[s] = targets[s]
                    ok_total += len(ok)
                    round_failed.update(bad)
            final.update({s: r for s, r in round_failed.items() if _permanent(r)})
            transient = {s: r for s, r in round_failed.items() if not _permanent(r)}
            log.info("%s, круг %d: отправлено %d, не прошло %d (повторим %d)",
                     self.wh_cfg[key][0], rnd, len(pending) - len(round_failed), len(round_failed), len(transient))
            pending = [(s, a) for s, a in pending if s in transient]
            if pending and rnd < self.cfg.pass_attempts:
                self.sleep(min(30, 2 ** rnd))
        failed = {**final, **transient}
        st["sent_ok"] = ok_total
        st["failed_count"] = len(failed)
        st["failed"] = [{"barcode": s, "amount": targets[s], "reason": r}
                        for s, r in sorted(failed.items())][:LIST_CAP]
        if full:
            self.last_full[key] = now   # упавшие и так повторятся: их нет в sent, их подберёт сравнение

    # --- цикл ---------------------------------------------------------------
    def run_forever(self, stop: threading.Event):
        while not stop.is_set():
            t0 = time.time()
            self.run_pass()
            stop.wait(max(1.0, self.cfg.interval_sec - (time.time() - t0)))
