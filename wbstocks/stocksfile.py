"""Чтение выгрузки остатков: «баркод;склад;остаток» (и старый вид «баркод;остаток»).
Плохие строки пропускаем и возвращаем списком."""
import csv
import io
import re
from dataclasses import dataclass, field
from pathlib import Path

BARCODE_RE = re.compile(r"^[0-9A-Za-z_\-]{1,40}$")
INT_RE = re.compile(r"^\d{1,9}$")
DEFAULT_WH = "основной"        # склад для строк старого файла без колонки «склад»
HEAD_BARCODE = ("баркод", "barcode", "sku")
HEAD_WH = ("склад", "warehouse")
HEAD_AMOUNT = ("остаток", "amount", "stock", "количество")


def norm_wh(name: str) -> str:
    """Ключ склада: «Склад Подольск», «подольск», «Подольск » -> «подольск»; «Основной склад» -> «основной»."""
    return " ".join(w for w in str(name).casefold().replace("ё", "е").split() if w != "склад")


@dataclass
class ParsedFile:
    stocks: dict = field(default_factory=dict)   # ключ склада -> {баркод: остаток} (только хорошие строки)
    names: dict = field(default_factory=dict)    # ключ склада -> как склад назван в файле
    bad: list = field(default_factory=list)      # {"line", "warehouse", "barcode", "amount", "reason"}
    rows: int = 0                                # строк данных в файле (без шапки)

    def valid(self) -> int:
        return sum(len(v) for v in self.stocks.values())


def _decode(raw: bytes) -> str:
    for enc in ("utf-8-sig", "cp1251"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def parse_text(text: str, default_wh: str = DEFAULT_WH, known: set | None = None) -> ParsedFile:
    """known — ключи складов, которые мы ведём; строка с другим складом пропускается (не угадываем)."""
    res = ParsedFile()
    seen: dict[tuple, list] = {}   # (склад, баркод) -> [(строка, остаток)]
    reader = csv.reader(io.StringIO(text), delimiter=";")
    ib, iw, ia, ncols = 0, None, 1, 2
    for lineno, row in enumerate(reader, start=1):
        if not row or all(not c.strip() for c in row):
            continue
        if lineno == 1 and row[0].strip().lower().lstrip("\ufeff") in HEAD_BARCODE:
            cells = [c.strip().lower() for c in row]
            ncols = len(cells)
            ib = 0
            iw = next((i for i, c in enumerate(cells) if c in HEAD_WH), None)
            ia = next((i for i, c in enumerate(cells) if c in HEAD_AMOUNT), 2 if iw is not None else 1)
            continue
        if lineno == 1:   # без шапки: по числу колонок
            ncols = 3 if len(row) >= 3 else 2
            iw, ia = (1, 2) if ncols == 3 else (None, 1)
        res.rows += 1
        barcode = row[ib].strip() if row else ""
        wh_raw = row[iw].strip() if iw is not None and len(row) > iw else ""
        amount = row[ia].strip() if len(row) > ia else ""
        base = dict(line=lineno, warehouse=wh_raw, barcode=barcode, amount=amount)
        if len(row) != ncols:
            res.bad.append(dict(base, reason=f"колонок {len(row)} вместо {ncols}"))
            continue
        key = norm_wh(wh_raw) if iw is not None else default_wh
        if not key:
            res.bad.append(dict(base, reason="не указан склад"))
        elif known is not None and key not in known:
            res.bad.append(dict(base, reason=f"склад «{wh_raw}» мы не ведём"))
        elif not BARCODE_RE.match(barcode):
            res.bad.append(dict(base, reason="некорректный баркод"))
        elif not INT_RE.match(amount):
            res.bad.append(dict(base, reason="остаток не целое неотрицательное число"))
        else:
            res.names.setdefault(key, wh_raw or key)
            seen.setdefault((key, barcode), []).append((lineno, int(amount), wh_raw))
    for (key, barcode), items in seen.items():
        values = {a for _, a, _ in items}
        if len(values) == 1:
            res.stocks.setdefault(key, {})[barcode] = values.pop()      # полный дубль — одна запись
        else:
            # разные остатки на один баркод в одном складе: какой верный — не угадываем, не трогаем товар
            for lineno, amount, wh_raw in items:
                res.bad.append(dict(line=lineno, warehouse=wh_raw, barcode=barcode, amount=str(amount),
                                    reason="дубликат баркода на складе с разными остатками"))
    res.bad.sort(key=lambda b: b["line"])
    return res


def read_file(path: Path, default_wh: str = DEFAULT_WH, known: set | None = None) -> ParsedFile:
    return parse_text(_decode(path.read_bytes()), default_wh, known)
