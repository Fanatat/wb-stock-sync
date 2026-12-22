"""Настройки: .env рядом с проектом + переменные окружения (окружение главнее)."""
import getpass
import os
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load_env_file(path: Path) -> dict:
    out = {}
    if not path.is_file():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


@dataclass
class Config:
    token: str
    marketplace_url: str
    content_url: str
    common_url: str
    warehouse_name: str
    warehouse_id: int | None
    stocks_file: Path
    stale_after_min: float
    interval_sec: float
    workers: int
    chunk: int
    full_resync_min: float
    pass_attempts: int
    http_retries: int
    rate_interval_sec: float
    stock_key: str
    web_host: str
    web_port: int
    log_dir: Path
    state_dir: Path
    assume_fresh: bool = False
    warehouses: tuple = ()          # ((имя склада в WB, id или None), ...); первый — «основной»
    env_path: str | None = None

    def public(self) -> dict:
        """Всё, что можно показать на странице (без токена)."""
        return {
            "marketplace_url": self.marketplace_url,
            "content_url": self.content_url,
            "common_url": self.common_url,
            "warehouse_name": self.warehouse_name,
            "warehouse_id": self.warehouse_id,
            "warehouses": [{"name": n, "id": i} for n, i in self.warehouses],
            "stocks_file": str(self.stocks_file),
            "stale_after_min": self.stale_after_min,
            "interval_sec": self.interval_sec,
            "workers": self.workers,
            "chunk": self.chunk,
        }


def _path(v: str) -> Path:
    p = Path(v).expanduser()
    return p if p.is_absolute() else ROOT / p


DEFAULT_WAREHOUSES = "Основной склад;Склад Подольск"


def parse_warehouses(names: str, ids: str, first_name: str, first_id: int | None) -> tuple:
    """WB_WAREHOUSES="Основной склад;Склад Подольск" (имена как в кабинете WB),
    WB_WAREHOUSE_IDS="Склад Подольск=123;Основной склад=45" — необязательно, если имя однозначно."""
    id_by = {}
    for part in filter(None, (x.strip() for x in ids.split(";"))):
        k, _, v = part.rpartition("=")
        if k.strip() and v.strip().isdigit():
            id_by[k.strip().casefold()] = int(v)
    listed = [x.strip() for x in (names or DEFAULT_WAREHOUSES).split(";") if x.strip()]
    if not names:
        listed[0] = first_name                    # старая настройка WB_WAREHOUSE_NAME
    out = []
    for i, n in enumerate(listed):
        wid = id_by.get(n.casefold(), first_id if i == 0 else None)
        out.append((n, wid))
    return tuple(out)


def load(env_path: str | None = None, need_token: bool = True) -> Config:
    env = load_env_file(Path(env_path) if env_path else ROOT / ".env")
    env.update({k: v for k, v in os.environ.items() if k.startswith("WB_") or k in
                ("STOCKS_FILE", "STALE_AFTER_MIN", "INTERVAL_SEC", "WORKERS", "CHUNK",
                 "FULL_RESYNC_MIN", "PASS_ATTEMPTS", "HTTP_RETRIES", "RATE_INTERVAL_SEC", "WEB_HOST", "WEB_PORT",
                 "LOG_DIR", "STATE_DIR")})
    g = env.get
    token = g("WB_TOKEN", "")
    if not token and need_token:
        if sys.stdin.isatty():
            token = getpass.getpass("Токен WB (ввод не виден): ").strip()
        if not token:
            sys.exit("Нет токена: задайте WB_TOKEN в .env или в окружении.")
    wid = g("WB_WAREHOUSE_ID", "").strip()
    whs = parse_warehouses(g("WB_WAREHOUSES", ""), g("WB_WAREHOUSE_IDS", ""),
                           g("WB_WAREHOUSE_NAME", "Основной склад"), int(wid) if wid else None)
    return Config(
        token=token,
        marketplace_url=g("WB_MARKETPLACE_URL", "https://marketplace-api.wildberries.ru").rstrip("/"),
        content_url=g("WB_CONTENT_URL", "https://content-api.wildberries.ru").rstrip("/"),
        common_url=g("WB_COMMON_URL", "https://common-api.wildberries.ru").rstrip("/"),
        warehouse_name=whs[0][0],
        warehouse_id=whs[0][1],
        warehouses=whs,
        env_path=env_path,
        stocks_file=_path(g("STOCKS_FILE", "exchange/stocks.csv")),
        stale_after_min=float(g("STALE_AFTER_MIN", "60")),
        interval_sec=float(g("INTERVAL_SEC", "60")),
        workers=int(g("WORKERS", "20")),
        chunk=int(g("CHUNK", "1000")),
        full_resync_min=float(g("FULL_RESYNC_MIN", "30")),
        pass_attempts=int(g("PASS_ATTEMPTS", "5")),
        http_retries=int(g("HTTP_RETRIES", "5")),
        rate_interval_sec=float(g("RATE_INTERVAL_SEC", "1.1")),
        stock_key=g("WB_STOCK_KEY", "chrtId"),
        web_host=g("WEB_HOST", "127.0.0.1"),
        web_port=int(g("WEB_PORT", "8080")),
        log_dir=_path(g("LOG_DIR", "logs")),
        state_dir=_path(g("STATE_DIR", "state")),
    )
