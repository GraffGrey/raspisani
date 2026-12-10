"""Загружает ежедневные PDF с заменами для группы СМ 23/1.

При временной недоступности PDF или ошибке распознавания прежние данные
не удаляются. Некорректный PDF не должен перезаписывать рабочий JSON.
"""
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import date, timedelta
from pathlib import Path

from pypdf import PdfReader

GROUP_RE = re.compile(r"^СМ\s*23/1\b", re.IGNORECASE)
ANY_GROUP_RE = re.compile(r"^(?:СМ|ОРА|ПР|Л|С)\s*\d{2}/\d\b", re.IGNORECASE)
PAIRS_RE = re.compile(r"^([\d,\-\s]+)\s*п\.?$", re.IGNORECASE)

URL = (
    "https://college-mpk-r897.gosweb.gosuslugi.ru/"
    "netcat_files/57/201/{:%d.%m.%Y}.pdf"
)
OUT = Path("replacements.json")
DAYS_AHEAD = 7
DAYS_BACK = 1
MAX_PAIR_NUMBER = 5
DOWNLOAD_ATTEMPTS = 3
USER_AGENT = "Mozilla/5.0 (compatible; RaspisanieReplacementsBot/1.0)"


class ParseError(Exception):
    """PDF скачан, но его содержимое нельзя безопасно распознать."""


def parse_pairs(value):
    """Разбирает, например, '1,4п.' или '1-3п.' в список номеров пар."""
    result = []
    for part in value.split(","):
        part = part.strip()
        if not part:
            raise ParseError(f"Пустой элемент в списке пар: {value!r}")
        if "-" in part:
            bounds = [x.strip() for x in part.split("-")]
            if len(bounds) != 2 or not all(x.isdigit() for x in bounds):
                raise ParseError(f"Некорректный диапазон пар: {part!r}")
            start, end = map(int, bounds)
            if start > end:
                raise ParseError(f"Обратный диапазон пар: {part!r}")
            result.extend(range(start, end + 1))
        elif part.isdigit():
            result.append(int(part))
        else:
            raise ParseError(f"Некорректный номер пары: {part!r}")

    if not result or len(result) != len(set(result)):
        raise ParseError(f"Пустой список или повторяющиеся пары: {value!r}")
    if any(n < 1 or n > MAX_PAIR_NUMBER for n in result):
        raise ParseError(f"Номер пары вне диапазона 1–{MAX_PAIR_NUMBER}: {value!r}")
    return result


def get_pdf_text(day):
    """Скачивает PDF с повторами; 404 считается обычным отсутствием файла."""
    request = urllib.request.Request(
        URL.format(day),
        headers={"User-Agent": USER_AGENT},
    )
    for attempt in range(1, DOWNLOAD_ATTEMPTS + 1):
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                content = response.read()
            if not content.startswith(b"%PDF-"):
                raise ParseError("Сервер вернул файл, который не похож на PDF")
            reader = PdfReader(io.BytesIO(content), strict=False)
            if reader.is_encrypted:
                raise ParseError("PDF защищён паролем")
            extracted = "\n".join(page.extract_text() or "" for page in reader.pages)
            if not extracted.strip():
                raise ParseError("В PDF не удалось извлечь текст")
            return extracted
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                print(f"{day}: PDF пока отсутствует (HTTP 404)")
                return None
            if exc.code in (400, 401, 403):
                raise ParseError(f"Сервер отклонил запрос: HTTP {exc.code}") from exc
            error = exc
        except ParseError:
            raise
        except Exception as exc:
            error = exc

        if attempt < DOWNLOAD_ATTEMPTS:
            wait = attempt * 3
            print(f"{day}: попытка {attempt} не удалась ({error}); повтор через {wait} с")
            time.sleep(wait)
        else:
            raise ParseError(f"не удалось скачать/прочитать PDF после {attempt} попыток: {error}")

    return None


def group_block(text):
    """Возвращает блок целевой группы или None, если группы в документе нет."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    start = next((i for i, line in enumerate(lines) if GROUP_RE.match(line)), None)
    if start is None:
        return None

    block = [lines[start]]
    for line in lines[start + 1:]:
        if ANY_GROUP_RE.match(line) or line.lower().startswith("учебная часть"):
            break
        block.append(line)
    return block


def parse_block(block):
    """Возвращает {номер_пары: {n, r} | None}; при сомнении бросает ParseError."""
    if not block:
        raise ParseError("Пустой блок группы")

    joined = " ".join(block)
    if "ПРАКТИКА" in joined.upper():
        return {str(i): {"n": "Практика", "r": "—"} for i in range(1, 6)}

    first = GROUP_RE.sub("", block[0], count=1).strip()
    rest = block[1:]

    match = PAIRS_RE.fullmatch(first)
    if not match:
        raise ParseError(f"Нестандартная первая строка блока: {block[0]!r}")

    pair_groups = [parse_pairs(match.group(1))]
    while rest and PAIRS_RE.fullmatch(rest[0]):
        pair_groups.append(parse_pairs(PAIRS_RE.fullmatch(rest[0]).group(1)))
        rest = rest[1:]

    group_count = len(pair_groups)
    if len(rest) < group_count:
        raise ParseError(
            f"Недостаточно строк с названиями предметов: ожидалось {group_count}, "
            f"получено {len(rest)}"
        )

    subjects = rest[:group_count]
    tail = rest[group_count:]
    real_subjects = [subject for subject in subjects if subject.strip().upper() != "НЕТ"]
    room_count = len(real_subjects)

    # В исходном формате PDF после предметов идут три служебных столбца
    # и затем кабинеты. Если столбцов меньше, нельзя надёжно угадывать кабинет.
    if room_count and len(tail) < 3 * room_count:
        raise ParseError(
            f"Недостаточно столбцов для определения кабинетов "
            f"(нужно не менее {3 * room_count}, получено {len(tail)})"
        )

    rooms = tail[-room_count:] if room_count else []
    result = {}
    room_index = 0

    for pairs, subject in zip(pair_groups, subjects):
        subject = subject.strip()
        if not subject:
            raise ParseError("Обнаружено пустое название предмета")
        if subject.upper() == "НЕТ":
            value = None
        else:
            room = rooms[room_index].strip()
            room_index += 1
            if not room:
                raise ParseError(f"Не удалось определить кабинет для предмета {subject!r}")
            value = {"n": subject, "r": room}

        for pair_number in pairs:
            key = str(pair_number)
            if key in result:
                raise ParseError(f"Пара {key} указана более одного раза")
            result[key] = value

    if not result:
        raise ParseError("После разбора не найдено ни одной пары")
    return result


def load_existing():
    if not OUT.exists():
        return {}
    try:
        value = json.loads(OUT.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ParseError(f"Существующий {OUT} повреждён: {exc}") from exc
    if not isinstance(value, dict):
        raise ParseError(f"{OUT} должен содержать JSON-объект")
    return value


def save_atomic(data):
    temp_path = OUT.with_suffix(OUT.suffix + ".tmp")
    temp_path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    os.replace(temp_path, OUT)


def main():
    data = load_existing()
    original = json.dumps(data, ensure_ascii=False, sort_keys=True)

    today = date.today()
    downloaded = 0
    updated = []
    cleared = []
    warnings = []
    errors = []

    for offset in range(-DAYS_BACK, DAYS_AHEAD + 1):
        day = today + timedelta(days=offset)
        day_key = day.isoformat()

        try:
            pdf_text = get_pdf_text(day)
            if pdf_text is None:
                continue
            downloaded += 1

            block = group_block(pdf_text)
            if block is None:
                # Если в документе распознаны другие группы, отсутствие СМ 23/1
                # трактуем как отсутствие замен для этой группы. Если заголовки
                # групп вообще не распознаны, сохраняем старые данные и сигналим.
                has_other_groups = any(
                    ANY_GROUP_RE.match(line.strip())
                    for line in pdf_text.splitlines()
                    if line.strip()
                )
                if has_other_groups:
                    if day_key in data:
                        del data[day_key]
                        cleared.append(day_key)
                    print(f"{day_key}: группа СМ 23/1 отсутствует — запись замен очищена")
                else:
                    warnings.append(f"{day_key}: в PDF не распознаны заголовки групп")
                    print(f"{day_key}: заголовки групп не распознаны; старые данные сохранены")
                continue

            parsed = parse_block(block)
            previous = data.get(day_key)
            data[day_key] = parsed
            if previous != parsed:
                updated.append(day_key)
            print(f"{day_key}: успешно распознано: {json.dumps(parsed, ensure_ascii=False)}")

        except Exception as exc:
            errors.append(f"{day_key}: {exc}")
            print(f"ОШИБКА {day_key}: {exc}")

    # При ошибке распознавания не сохраняем частично обновлённый файл:
    # это предотвращает публикацию неполного набора замен.
    if errors:
        print("\nОбновление отменено: есть ошибки распознавания/загрузки:")
        for error in errors:
            print(f" - {error}")
        return 1

    # Старые записи удаляются только после успешной обработки окна дат.
    cutoff = (today - timedelta(days=14)).isoformat()
    data = {key: value for key, value in data.items() if key >= cutoff}

    current = json.dumps(data, ensure_ascii=False, sort_keys=True)
    if current != original:
        save_atomic(data)
        print(f"\n{OUT} обновлён.")
    else:
        print(f"\nИзменений в {OUT} нет.")

    print(
        "\nИтог: "
        f"PDF обработано: {downloaded}; "
        f"добавлено/обновлено дат: {len(updated)}; "
        f"очищено дат: {len(cleared)}; "
        f"предупреждений: {len(warnings)}."
    )
    for warning in warnings:
        print(f"ПРЕДУПРЕЖДЕНИЕ: {warning}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
