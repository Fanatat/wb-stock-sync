"""Клиент API продавца WB (только нужные методы) + полный журнал запросов."""
import json
import logging
import random
import time
import urllib.error
import urllib.request
import itertools
import threading

httplog = logging.getLogger("wbstocks.http")
log = logging.getLogger("wbstocks.wb")
_ids = itertools.count(1)


class AuthError(Exception):
    """401/403: токен неверный или без нужных прав — повторять бессмысленно."""


class ApiError(Exception):
    def __init__(self, msg, status=None):
        super().__init__(msg)
        self.status = status


def short(text: str, n: int = 300) -> str:
    text = " ".join(text.split())
    return text if len(text) <= n else text[:n] + "…"


class Client:
    def __init__(self, cfg):
        self.cfg = cfg
        # Общий ограничитель на все потоки: WB может пускать ~1 запрос/с (X-Ratelimit-Limit: 1),
        # а за превышение блокирует на минуту. Поэтому потоки делят одну очередь стартов,
        # а 429 останавливает всех сразу.
        self._lock = threading.Lock()
        self._next_slot = 0.0
        self._blocked_until = 0.0
        self._interval = cfg.rate_interval_sec

    def _acquire(self):
        while True:
            with self._lock:
                now = time.time()
                if now >= self._blocked_until and now >= self._next_slot:
                    self._next_slot = now + self._interval
                    return
                wait = max(self._blocked_until, self._next_slot) - now
            time.sleep(min(wait, 1.0) + random.random() * 0.02)

    def _penalize(self, seconds: float):
        with self._lock:
            self._blocked_until = max(self._blocked_until, time.time() + seconds)
            if self.cfg.rate_interval_sec > 0:      # после 429 идём осторожнее, потом возвращаемся к норме
                self._interval = min(10.0, self._interval * 1.5)

    def _relax(self):
        with self._lock:
            self._interval = max(self.cfg.rate_interval_sec, self._interval * 0.9)

    # --- низкий уровень ------------------------------------------------
    def call(self, method: str, url: str, payload=None):
        """Вернёт (status, text). 429/5xx/сеть повторяет сам, потом отдаёт последнее."""
        data = json.dumps(payload, ensure_ascii=False).encode() if payload is not None else None
        last = (0, "")
        for attempt in range(1, self.cfg.http_retries + 2):
            self._acquire()
            rid = next(_ids)
            headers = {"Authorization": self.cfg.token, "Accept": "application/json",
                       "User-Agent": "wbstocks/1.0"}
            if data is not None:
                headers["Content-Type"] = "application/json"
            masked = dict(headers, Authorization="***")
            httplog.info(json.dumps({"id": rid, "attempt": attempt, "dir": "request", "method": method,
                                     "url": url, "headers": masked,
                                     "body": data.decode() if data else None}, ensure_ascii=False))
            t0 = time.time()
            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            status, text, rh = 0, "", {}
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    status, text, rh = r.status, r.read().decode("utf-8", "replace"), dict(r.headers)
            except urllib.error.HTTPError as e:
                status, text, rh = e.code, e.read().decode("utf-8", "replace"), dict(e.headers)
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                text = f"сетевая ошибка: {e}"
            httplog.info(json.dumps({"id": rid, "dir": "response", "status": status, "headers": rh,
                                     "body": text, "ms": int((time.time() - t0) * 1000)},
                                    ensure_ascii=False))
            last = (status, text)
            if status in (401, 403):
                raise AuthError(f"HTTP {status}: {short(text)}")
            if status == 429 or status >= 500 or status == 0:
                if attempt > self.cfg.http_retries:
                    break
                wait = self._retry_wait(status, rh, attempt)
                log.warning("%s %s -> %s, повтор %d через %.1f с", method, url, status or "сеть", attempt, wait)
                if status == 429:
                    self._penalize(wait)       # ждут все потоки; сам запрос ждёт в _acquire
                else:
                    time.sleep(wait)
                continue
            if status < 300:
                self._relax()
            return last
        return last

    @staticmethod
    def _retry_wait(status, headers, attempt):
        h = {k.lower(): v for k, v in headers.items()}
        for key in ("retry-after", "x-ratelimit-retry", "x-ratelimit-reset"):
            try:
                return min(120.0, float(h[key])) + 0.2 + random.random() * 0.3
            except (KeyError, ValueError):
                pass
        return min(30.0, 2.0 ** attempt) + random.random()

    # --- методы --------------------------------------------------------
    def warehouses(self) -> list:
        status, text = self.call("GET", f"{self.cfg.marketplace_url}/api/v3/warehouses")
        if status != 200:
            raise ApiError(f"список складов: HTTP {status}: {short(text)}", status)
        return json.loads(text)

    def put_stocks(self, warehouse_id: int, items: list) -> tuple[list, dict]:
        """items: [(баркод, chrtId, остаток)]. Вернёт (принятые баркоды, {баркод: причина}).
        Плохой товар не должен валить пачку: при 4xx вычленяем виновных (из ответа WB,
        иначе делением пополам), остальное отправляем снова. Если WB отвергает всё одной и той же
        ошибкой (признак «сломан метод/формат», а не «плохой товар») — делить дальше бессмысленно."""
        url = f"{self.cfg.marketplace_url}/api/v3/stocks/{warehouse_id}"
        key = self.cfg.stock_key
        ok, failed = [], {}
        queue = [list(items)]
        same_error, last_text = 0, None
        while queue:
            part = queue.pop()
            body = {"stocks": [({"chrtId": c, "amount": a} if key == "chrtId" else {"sku": b, "amount": a})
                               for b, c, a in part]}
            status, text = self.call("PUT", url, body)
            if status in (200, 204):
                ok += [b for b, _, _ in part]
                same_error = 0
            elif status in (400, 404, 409, 422):
                named = self._named(text, part)
                if named:
                    for b, why in named.items():
                        failed[b] = f"HTTP {status}: {why}"
                    rest = [p for p in part if p[0] not in named]
                    if rest:
                        queue.append(rest)
                    continue
                same_error = same_error + 1 if text == last_text else 1
                last_text = text
                if same_error >= 3:        # одна и та же ошибка на всё — дробить дальше нет смысла
                    for b, _, _ in part + [x for q in queue for x in q]:
                        failed[b] = f"HTTP {status}: {short(text)}"
                    queue = []
                elif len(part) == 1:
                    failed[part[0][0]] = f"HTTP {status}: {short(text)}"
                else:
                    mid = len(part) // 2
                    queue += [part[:mid], part[mid:]]
            else:   # 429/5xx/сеть после всех повторов клиента
                for b, _, _ in part:
                    failed[b] = f"HTTP {status or 'нет связи'}: {short(text)}"
        return ok, failed

    @staticmethod
    def _named(text: str, part: list) -> dict:
        """Достаёт из тела ошибки WB товары с причинами: [{code,message,data:[{chrtId|sku,..}]}]."""
        try:
            doc = json.loads(text)
        except ValueError:
            return {}
        by_chrt = {c: b for b, c, _ in part}
        by_sku = {b: b for b, _, _ in part}
        found = {}

        def walk(node, why):
            if isinstance(node, dict):
                why = node.get("message") or node.get("code") or node.get("detail") or why
                b = by_chrt.get(node.get("chrtId")) if isinstance(node.get("chrtId"), int) else None
                b = b or (by_sku.get(node.get("sku")) if isinstance(node.get("sku"), str) else None)
                if b:
                    found[b] = str(why or "отклонён WB")
                for v in node.values():
                    if isinstance(v, (dict, list)):
                        walk(v, why)
            elif isinstance(node, list):
                for v in node:
                    walk(v, why)
        walk(doc, None)
        return found

    def barcode_map(self) -> dict:
        """{баркод: chrtId} по всем карточкам (контент-API, только чтение)."""
        url = f"{self.cfg.content_url}/content/v2/get/cards/list?locale=ru"
        cursor = {"limit": 100}
        out = {}
        for _ in range(500):
            status, text = self.call("POST", url, {"settings": {"cursor": cursor, "filter": {"withPhoto": -1}}})
            if status != 200:
                raise ApiError(f"список карточек: HTTP {status}: {short(text)}", status)
            doc = json.loads(text)
            for card in doc.get("cards", []):
                for size in card.get("sizes", []):
                    chrt = size.get("chrtID", size.get("chrtId"))
                    for b in size.get("skus", []) or []:
                        if chrt is not None:
                            out[str(b)] = int(chrt)
            c = doc.get("cursor", {})
            if len(doc.get("cards", [])) < cursor["limit"] or c.get("total", 0) < cursor["limit"]:
                break
            nxt = {"limit": 100, "updatedAt": c.get("updatedAt"), "nmID": c.get("nmID")}
            if nxt == cursor:      # сервер не двигает курсор — не зациклиться
                break
            cursor = nxt
        return out
