"""Подбор совпадений между потерянной и найденной вещью.

Оценка от 0 до 100:
    категория   25  (если категории разные, совпадения нет вообще)
    цвет        25
    описание    25  (слова из названия, описания и бренда)
    бренд       10
    место       10
    дата         5
"""
import re
from datetime import date

THRESHOLD = 60   # с какого процента показывать совпадение
HIGH = 75        # с какого процента совпадение считается высоким

CATEGORIES = [
    "Одежда", "Рюкзак или сумка", "Телефон и электроника", "Наушники", "Ключи",
    "Бутылка или ланч-бокс", "Канцелярия и пенал", "Учебники и тетради",
    "Спортивные вещи", "Часы и украшения", "Другое",
]

COLORS = {
    "чёрный": "#2b2118", "белый": "#f5efe1", "серый": "#8b8a84", "красный": "#b23a2a",
    "оранжевый": "#cf6a1f", "жёлтый": "#d9a82e", "зелёный": "#5f7f45", "синий": "#5a7388",
    "фиолетовый": "#7b5a7a", "розовый": "#d4938a", "коричневый": "#7d5233",
}

# Корпуса школы: номер -> название, адрес, число этажей
BUILDINGS = {
    3: {"name": "Корпус 3", "address": "ул. Планетная, 23", "floors": 3},
    4: {"name": "Корпус 4", "address": "ул. Усиевича, 6", "floors": 5},
}

_COMMON_PLACES = ["Столовая", "Спортзал", "Раздевалка", "Библиотека", "Актовый зал", "Школьный двор"]


def places_for(building):
    """Места, которые предлагаются в форме объявления для данного корпуса."""
    b = BUILDINGS.get(building)
    if not b:
        return []
    return _COMMON_PLACES + ["{} этаж".format(n) for n in range(1, b["floors"] + 1)]


PLACES = {k: places_for(k) for k in BUILDINGS}

_STOP = {
    "это", "для", "как", "что", "или", "мой", "моя", "его", "она", "они", "был", "была",
    "нашел", "нашла", "потерял", "потеряла", "около", "возле", "при", "под", "над", "без",
    "все", "очень", "такой",
}


def tokens(text):
    """Слова длиннее двух букв, обрезанные до 5 символов, чтобы «рюкзак» и «рюкзака» совпадали."""
    words = re.findall(r"[a-zа-я0-9]+", (text or "").lower().replace("ё", "е"))
    return {w[:5] for w in words if len(w) >= 3 and w not in _STOP}


def place_tokens(text):
    """Как tokens, но цифры сохраняются: «1 этаж» и «2 этаж» это разные места."""
    words = re.findall(r"[a-zа-я0-9]+", (text or "").lower().replace("ё", "е"))
    return {w[:5] for w in words if (len(w) >= 3 or w.isdigit()) and w not in _STOP}


def _split_colors(value):
    if isinstance(value, (list, tuple, set)):
        return [c for c in value if c]
    return [c for c in (value or "").split(",") if c]


def _days_between(a, b):
    try:
        return (date.fromisoformat(b) - date.fromisoformat(a)).days
    except (TypeError, ValueError):
        return None


def score_pair(lost, found):
    """Сравнивает два объявления (словари) и возвращает баллы по пунктам и общий процент."""
    r = {"category": 0, "color": 0, "text": 0, "brand": 0, "place": 0, "date": 0, "total": 0}
    if lost["category"] != found["category"]:
        return r
    r["category"] = 25

    ca, cb = _split_colors(lost.get("colors")), _split_colors(found.get("colors"))
    if ca and cb:
        r["color"] = round(25 * len(set(ca) & set(cb)) / min(len(ca), len(cb)))
    else:
        r["color"] = 8  # цвет не указан, не знаем

    ta = tokens("{} {} {}".format(lost.get("title"), lost.get("description"), lost.get("brand")))
    tb = tokens("{} {} {}".format(found.get("title"), found.get("description"), found.get("brand")))
    if ta and tb:
        dice = 2 * len(ta & tb) / (len(ta) + len(tb))
        r["text"] = round(25 * min(1.0, dice * 1.7))

    ba, bb = tokens(lost.get("brand")), tokens(found.get("brand"))
    r["brand"] = (10 if ba & bb else 0) if (ba and bb) else 3

    pa, pb = place_tokens(lost.get("place")), place_tokens(found.get("place"))
    la, lb = lost.get("building") or 0, found.get("building") or 0
    if la and lb and la != lb:
        r["place"] = 0  # вещь потеряна в одном корпусе, найдена в другом
    else:
        r["place"] = round(10 * len(pa & pb) / min(len(pa), len(pb))) if (pa and pb) else 3

    diff = _days_between(lost.get("date"), found.get("date"))
    if diff is None:
        r["date"] = 2
    elif -1 <= diff <= 7:
        r["date"] = 5
    elif 7 < diff <= 21:
        r["date"] = 3

    r["total"] = sum(r[k] for k in ("category", "color", "text", "brand", "place", "date"))
    return r
