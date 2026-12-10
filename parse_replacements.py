"""Скачивает PDF с заменами, вырезает блок группы и пишет replacements.json.

Формат результата (читает виджет):
{ "2026-12-10": { "1": null, "2": {"n": "ПДД", "r": "4"}, ... } }
null = пары нет.
"""
import io
import json
import re
import sys
import urllib.request
from datetime import date, timedelta

from pypdf import PdfReader

GROUP = r"СМ\s*23/1"
URL = "https://college-mpk-r897.gosweb.gosuslugi.ru/netcat_files/57/201/{:%d.%m.%Y}.pdf"
OUT = "replacements.json"
DAYS_AHEAD = 7

# начало блока любой группы: "С 26/1", "ПР 25/1", "СМ 23/1", "ОРА 24/1", "Л 24/1"
ANY_GROUP = re.compile(r"^(СМ|ОРА|ПР|Л|С)\s*\d\d/\d")
PAIRS = re.compile(r"^([\d,\-]+)\s*п\.?$")


def parse_pairs(s):
    res = []
    for part in s.split(","):
        part = part.strip()
        if "-" in part:
            a, b = part.split("-")
            res.extend(range(int(a), int(b) + 1))
        elif part:
            res.append(int(part))
    return res


def get_pdf_text(d):
    try:
        with urllib.request.urlopen(URL.format(d), timeout=30) as r:
            data = r.read()
    except Exception as e:
        print(f"{d}: нет файла ({e})")
        return None
    reader = PdfReader(io.BytesIO(data))
    return "\n".join(p.extract_text() or "" for p in reader.pages)


def group_block(text):
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    start = None
    for i, l in enumerate(lines):
        if re.match(GROUP, l):
            start = i
            break
    if start is None:
        return None
    block = [lines[start]]
    for l in lines[start + 1:]:
        if ANY_GROUP.match(l) or l.startswith("Учебная часть"):
            break
        block.append(l)
    return block


def parse_block(block):
    """Возвращает {номер_пары: {n, r} | None}"""
    joined = " ".join(block)
    if "ПРАКТИКА" in joined.upper():
        return {str(i): {"n": "Практика", "r": "—"} for i in range(1, 6)}

    # первая строка: "СМ 23/1 1,4п."  (пары могут быть в этой же строке)
    first = re.sub(GROUP, "", block[0]).strip()
    rest = block[1:]

    groups = []  # список списков пар
    m = PAIRS.match(first)
    if not m:
        print("Нестандартная строка, пропускаю:", block)
        return None
    groups.append(parse_pairs(m.group(1)))
    while rest and PAIRS.match(rest[0]):
        groups.append(parse_pairs(PAIRS.match(rest[0]).group(1)))
        rest = rest[1:]

    n = len(groups)
    subjects = rest[:n]
    tail = rest[n:]
    real = [s for s in subjects if s.upper() != "НЕТ"]
    k = len(real)

    rooms = tail[-k:] if k else []
    if k and len(tail) < 3 * k:
        print("Столбцов меньше ожидаемого, проверь вручную:", block)

    result = {}
    ri = 0
    for pairs, subj in zip(groups, subjects):
        if subj.upper() == "НЕТ":
            val = None
        else:
            room = rooms[ri] if ri < len(rooms) else "?"
            ri += 1
            val = {"n": subj, "r": room}
        for p in pairs:
            result[str(p)] = val
    return result


def main():
    try:
        with open(OUT, encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        data = {}

    today = date.today()
    for i in range(-1, DAYS_AHEAD + 1):
        d = today + timedelta(days=i)
        text = get_pdf_text(d)
        if not text:
            continue
        block = group_block(text)
        if not block:
            print(f"{d}: группы в файле нет — замен нет")
            data.pop(d.isoformat(), None)
            continue
        parsed = parse_block(block)
        print(d, block, "->", parsed)
        if parsed:
            data[d.isoformat()] = parsed

    # чистим старше 14 дней
    cutoff = (today - timedelta(days=14)).isoformat()
    data = {k: v for k, v in data.items() if k >= cutoff}

    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1, sort_keys=True)


if __name__ == "__main__":
    sys.exit(main())
