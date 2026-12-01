"""Источники вакансий. Каждый источник возвращает список одинаковых словарей:

    uid, source, title, company, region, salary_min, salary_max, currency,
    employment, schedule, url, published
"""
from datetime import timezone

import requests

TRUDVSEM_URL = "https://opendata.trudvsem.ru/api/v1/vacancies"
HH_URL = "https://api.hh.ru/vacancies"
TIMEOUT = 20
USER_AGENT = "hh-vacancy-bot/1.0"

CURRENCIES = {
    "RUR": "₽", "RUB": "₽", "USD": "$", "EUR": "€", "KZT": "₸",
    "BYR": "Br", "BYN": "Br", "UAH": "₴", "UZS": "сум", "AZN": "₼",
}


class AccessDenied(Exception):
    """Источник не пускает без токена или ключа."""


class SourceError(Exception):
    """Временная ошибка источника: сеть, лимиты, неожиданный ответ."""


def _num(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return int(number) if number > 0 else None


def _text(value):
    return str(value).strip() if value else ""


def parse_trudvsem(data):
    out = []
    results = data.get("results") if isinstance(data, dict) else None
    for rec in (results or {}).get("vacancies") or []:
        v = rec.get("vacancy") or {}
        vid = v.get("id")
        if not vid:
            continue
        out.append(
            {
                "uid": f"trudvsem:{vid}",
                "source": "Работа России",
                "title": _text(v.get("job-name")) or "Без названия",
                "company": _text((v.get("company") or {}).get("name")),
                "region": _text((v.get("region") or {}).get("name")),
                "salary_min": _num(v.get("salary_min")),
                "salary_max": _num(v.get("salary_max")),
                "currency": "₽",
                "employment": _text(v.get("employment")),
                "schedule": _text(v.get("schedule")),
                "url": _text(v.get("vac_url")),
                "published": _text(v.get("creation-date")),
            }
        )
    return out


def parse_hh(data):
    out = []
    for item in (data.get("items") if isinstance(data, dict) else None) or []:
        vid = item.get("id")
        if not vid:
            continue
        salary = item.get("salary") or {}
        currency = salary.get("currency") or "RUR"
        out.append(
            {
                "uid": f"hh:{vid}",
                "source": "hh.ru",
                "title": _text(item.get("name")) or "Без названия",
                "company": _text((item.get("employer") or {}).get("name")),
                "region": _text((item.get("area") or {}).get("name")),
                "salary_min": _num(salary.get("from")),
                "salary_max": _num(salary.get("to")),
                "currency": CURRENCIES.get(currency, currency),
                "employment": _text((item.get("employment") or {}).get("name")),
                "schedule": _text((item.get("schedule") or {}).get("name")),
                "url": _text(item.get("alternate_url")),
                "published": _text(item.get("published_at")),
            }
        )
    return out


def _get_json(url, params, headers):
    try:
        r = requests.get(url, params=params, headers=headers, timeout=TIMEOUT)
    except requests.RequestException as e:
        raise SourceError(f"нет связи с источником: {e}")
    if r.status_code in (401, 403):
        raise AccessDenied(f"HTTP {r.status_code}")
    if r.status_code == 429:
        raise SourceError("слишком много запросов (429)")
    if not r.ok:
        raise SourceError(f"HTTP {r.status_code}")
    try:
        return r.json()
    except ValueError:
        raise SourceError("ответ не похож на JSON")


def fetch_trudvsem(keyword, since):
    """Вакансии «Работы России» по ключевому слову, изменённые после since (datetime с часовым поясом)."""
    params = {
        "text": keyword,
        "offset": 0,
        "limit": 100,
        "modifiedFrom": since.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    data = _get_json(TRUDVSEM_URL, params, {"User-Agent": USER_AGENT})
    if isinstance(data, dict) and str(data.get("status", "200")) not in ("200", ""):
        raise SourceError(f"источник ответил статусом {data.get('status')}")
    return parse_trudvsem(data)


def fetch_hh(keyword, since, token, app_name):
    """Вакансии hh.ru через официальное API. Нужен токен приложения с dev.hh.ru."""
    params = {
        "text": keyword,
        "order_by": "publication_time",
        "per_page": 50,
        "date_from": since.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
    headers = {
        "Authorization": f"Bearer {token}",
        "HH-User-Agent": app_name,
        "User-Agent": app_name,
    }
    return parse_hh(_get_json(HH_URL, params, headers))
