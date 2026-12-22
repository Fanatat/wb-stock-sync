"""Страница статуса: последний проход, сколько обновлено, что не прошло."""
import html
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CSS = """body{font:15px/1.45 system-ui,sans-serif;margin:0 auto;max-width:980px;padding:16px;color:#1b1f23;background:#fff}
h1{font-size:22px}h2{font-size:17px;margin-top:26px}table{border-collapse:collapse;width:100%}
td,th{border-bottom:1px solid #ddd;padding:5px 8px;text-align:left;vertical-align:top;font-size:14px}
.ok{color:#117a37}.bad{color:#b3261e}.warn{color:#9a6700}.muted{color:#666}
.cards{display:flex;flex-wrap:wrap;gap:10px}.card{border:1px solid #ddd;border-radius:8px;padding:10px 14px;min-width:150px}
.card b{display:block;font-size:22px}
@media(prefers-color-scheme:dark){body{background:#14161a;color:#e6e6e6}td,th,.card{border-color:#333}.muted{color:#999}}"""

MODES = {"normal": "обычный: остатки из файла",
         "stale": "файл старше часа — всем поставлен остаток 1",
         "missing": "файла нет — всем поставлен остаток 1", "?": "—"}


def e(x):
    return html.escape(str(x))


def render(syncer) -> str:
    st, cfg = syncer.last, syncer.cfg
    if not st:
        body = "<p>Первый проход ещё не выполнялся.</p>"
    else:
        if st.get("error"):
            verdict = f'<span class="bad">ошибка: {e(st["error"])}</span>'
        elif st.get("failed_count"):
            verdict = f'<span class="warn">часть товаров не прошла: {st["failed_count"]}</span>'
        else:
            verdict = '<span class="ok">прошёл без ошибок</span>'
        cards = "".join(f'<div class="card">{t}<b>{v}</b></div>' for t, v in (
            ("Обновлено", st.get("sent_ok", 0)), ("Не менялось", st.get("unchanged", 0)),
            ("Не прошло", st.get("failed_count", 0)), ("Плохих строк в файле", st.get("bad_count", 0))))
        fa = f'{st["file_age_min"]} мин назад' if "file_age_min" in st else "файла нет"
        rows_failed = "".join(
            f'<tr><td>{e(f.get("warehouse", ""))}</td><td>{e(f["barcode"])}</td><td>{e(f["amount"])}</td><td>{e(f["reason"])}</td></tr>'
            for f in st.get("failed", [])) or '<tr><td colspan="4" class="muted">нет</td></tr>'
        rows_bad = "".join(
            f'<tr><td>{e(b["line"])}</td><td>{e(b.get("warehouse", ""))}</td><td>{e(b["barcode"])}</td><td>{e(b["amount"])}</td><td>{e(b["reason"])}</td></tr>'
            for b in st.get("bad", [])) or '<tr><td colspan="5" class="muted">нет</td></tr>'
        rows_wh = "".join(
            f'<tr><td>{e(w["name"])}</td><td>{e(w.get("id") or "—")}</td><td>{w["rows"]}</td><td>{w["sent_ok"]}</td>'
            f'<td>{w["unchanged"]}</td><td>{w["failed_count"]}</td>'
            f'<td class="{"bad" if w.get("error") else "ok"}">{e(w.get("error") or "ок")}</td></tr>'
            for w in st.get("warehouses", {}).values()) or '<tr><td colspan="7" class="muted">нет</td></tr>'
        body = f"""<p>Последний проход: <b>{e(st.get("started"))}</b> (шёл {e(st.get("duration_sec"))} с) — {verdict}</p>
<p class="muted">Режим: {e(MODES.get(st.get("mode"), st.get("mode")))} · файл обновлён: {e(st.get("file_mtime", "—"))} ({e(fa)})
· строк в файле: {e(st.get("rows"))}, годных: {e(st.get("valid"))} · {"полная сверка" if st.get("full") else "только изменения"}</p>
<div class="cards">{cards}</div>
<h2>По складам</h2>
<table><tr><th>Склад</th><th>id в WB</th><th>Строк в файле</th><th>Обновлено</th><th>Не менялось</th><th>Не прошло</th><th>Состояние</th></tr>{rows_wh}</table>
<h2>Не прошло на WB (повторим в следующем проходе)</h2>
<table><tr><th>Склад</th><th>Баркод</th><th>Остаток</th><th>Причина</th></tr>{rows_failed}</table>
<h2>Плохие строки файла (пропущены, товар на WB не тронут)</h2>
<table><tr><th>Строка</th><th>Склад</th><th>Баркод</th><th>Остаток</th><th>Причина</th></tr>{rows_bad}</table>"""
    hist = "".join(
        f'<tr><td>{e(h["started"])}</td><td>{e(h["mode"])}</td><td>{h["sent_ok"]}</td><td>{h["failed_count"]}</td>'
        f'<td>{h["bad_count"]}</td><td>{e(h.get("error") or "")}</td></tr>' for h in syncer.history)
    whs = ", ".join(f"{e(n)} (id {e(syncer.wh_ids.get(k) or '?')})" for k, (n, _) in syncer.wh_cfg.items())
    return f"""<!doctype html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="refresh" content="10"><title>Остатки WB</title><style>{CSS}</style></head><body>
<h1>Остатки на Wildberries</h1>{body}
<h2>Последние проходы</h2><table><tr><th>Начало</th><th>Режим</th><th>Обновлено</th><th>Не прошло</th><th>Плохих строк</th><th>Ошибка</th></tr>{hist}</table>
<p class="muted">Склады: {whs} · API: {e(cfg.marketplace_url)} · проход раз в {e(int(cfg.interval_sec))} с</p>
</body></html>"""


def make_server(syncer, host: str, port: int) -> ThreadingHTTPServer:
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            if self.path.split("?")[0] in ("/api/status", "/status.json"):
                data, ctype = json.dumps({"last": syncer.last, "history": syncer.history,
                                          "config": syncer.cfg.public()}, ensure_ascii=False).encode(), "application/json"
            elif self.path.split("?")[0] in ("/", "/index.html"):
                data, ctype = render(syncer).encode(), "text/html"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", f"{ctype}; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    srv = ThreadingHTTPServer((host, port), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv
