"""Локальная заглушка API Wildberries для тестов и демо."""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class MockWB:
    """Минимальная заглушка WB: склады + PUT остатков с подставляемыми сбоями."""

    def __init__(self):
        self.by = {}               # id склада -> {баркод: остаток}
        self.stocks = self.by.setdefault(11, {})      # «Основной склад»
        self.calls = []            # (метод, путь, число товаров)
        self.fail_429 = 0          # сколько ближайших PUT ответить 429
        self.reject = set()        # баркоды, которые WB отвергает (409 с перечнем)
        self.reject_plain = set()  # отвергает 400 без перечня (ищем делением пополам)
        self.auth_ok = True
        self.extra_wh = [{"id": 33, "name": "Склад Подольск"}]
        self.reject_wh = set()     # id складов, куда WB отвечает 404
        self.min_gap = 0.0        # чаще раза в min_gap секунд — 429
        self.last_t = 0.0
        self.rate_429 = 0
        self.lock = threading.Lock()
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, doc=None, headers=None):
                data = json.dumps(doc).encode() if doc is not None else b""
                self.send_response(code)
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                if not outer.auth_ok:
                    return self._send(401, {"title": "unauthorized"})
                if self.path == "/api/v3/warehouses":
                    return self._send(200, [{"id": 11, "name": "Основной склад"}, {"id": 22, "name": "Другой проект"}] + outer.extra_wh)
                self._send(404)

            def do_POST(self):
                req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if "/content/v2/get/cards/list" in self.path:
                    outer.calls.append(("POST", self.path, 0))
                    cur = req["settings"]["cursor"]
                    after = cur.get("nmID") or 0
                    cards = [{"nmID": i, "sizes": [{"chrtID": 1000 + i, "skus": [str(i)]}]}
                             for i in range(after + 1, 400)][:cur["limit"]]
                    last = cards[-1]["nmID"] if cards else after
                    return self._send(200, {"cards": cards, "cursor": {"total": len(cards), "nmID": last,
                                                                       "updatedAt": "2026-12-03T00:00:00Z"}})
                self._send(404)

            def do_PUT(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                items = body["stocks"]
                if any("sku" in i for i in items):
                    return self._send(400, {"code": "SKUUploadDisabled", "message": "use chrtId"})
                for i in items:
                    i["sku"] = str(i["chrtId"] - 1000)     # дальше мок работает по баркоду
                with outer.lock:
                    outer.calls.append(("PUT", self.path, len(items)))
                    if not outer.auth_ok:
                        return self._send(401, {"title": "unauthorized"})
                    if outer.min_gap and time.time() - outer.last_t < outer.min_gap:
                        outer.rate_429 += 1
                        return self._send(429, {"title": "limited"}, {"X-Ratelimit-Retry": "1"})
                    outer.last_t = time.time()
                    if outer.fail_429 > 0:
                        outer.fail_429 -= 1
                        return self._send(429, {"title": "too many"}, {"Retry-After": "0"})
                    bad = [i for i in items if i["sku"] in outer.reject]
                    if bad:
                        return self._send(409, [{"code": "SkuNotFound", "message": "нет такого",
                                                 "data": [{"chrtId": int(i["sku"]) + 1000, "amount": i["amount"]} for i in bad]}])
                    if any(i["sku"] in outer.reject_plain for i in items):
                        return self._send(400, {"title": "bad request"})
                    wid = int(self.path.rsplit("/", 1)[1])
                    if wid in outer.reject_wh:
                        return self._send(404, {"title": "warehouse not found"})
                    for i in items:
                        outer.by.setdefault(wid, {})[i["sku"]] = i["amount"]
                self._send(204)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_port}"

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()
