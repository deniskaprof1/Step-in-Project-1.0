"""Read-only shortlist for a human review. Never applies for a job."""
import argparse
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from html import escape
from http.client import HTTPSConnection, HTTPException
import json
import os
from pathlib import Path
from string import Template
import re
import sys


@dataclass(frozen=True)
class Lead:
    source: str
    title: str
    url: str
    topic: str
    price: int | float
    currency: str
    bids: int | None
    flagged: bool
    date_label: str
    old: bool

    @property
    def display_title(self):
        return self.title[:160]

    @property
    def budget(self):
        return f"{self.price:,} {self.currency}".replace(",", " ")

    @property
    def payment(self):
        return "Есть отметка предоплаты, проверь резерв" if self.flagged else "Предоплата не подтверждена"


TOPICS = {
    "Боты": r"\b(?:чат[ -]?)?бот(?:а|у|ы|ов|ом|е)?\b|\b(?:chat[ -]?)?bots?\b",
    "Тексты": r"копирайт|рерайт|написать (?:стать|текст)|copywrit|web(?:site)? copy|content writ",
    "Дизайн": r"дизайн|логотип|вектор|визуализац|\bfigma\b|design|logo|illustrat",
    "Сайты": r"\bсайт|лендинг|в[её]рстка|wordpress|woocommerce|tilda|webflow|web ?site|landing page",
}
EXCLUDE = re.compile(
    r"полная занятость|вакансия|почасов|на постоянную|full[ -]?time|long[ -]?term work|hourly|"
    r"бесплатн\w* тест|(?:unpaid|free) (?:test|trial)", re.I,
)


def identity(row):
    url = str(row.get("projectUrl") or row.get("url") or "").split("?")[0].split("#")[0]
    kwork = re.fullmatch(r"https://kwork\.ru/projects/([0-9]+)", url)
    if kwork:
        return ("Kwork", kwork[1]), url
    pph = re.fullmatch(r"https://www\.peopleperhour\.com/freelance-jobs/[a-zA-Z0-9_/-]+-([0-9]+)", url)
    if pph:
        return ("PeoplePerHour", pph[1]), url
    return None, ""


def select(row, source, url, now: datetime) -> Lead | None:
    if source == "Kwork":
        if row.get("status") != "Сбор предложений":
            return None
        price, currency = row.get("budgetRub"), "RUB"
        created, expiry = row.get("createdAt"), row.get("expiresAt")
        bids, flagged = row.get("proposalsCount"), False
    else:
        if (row.get("projectType") != "fixed_price" or row.get("locationType") != "remote"
                or row.get("whereCanBid") != "ALL" or row.get("status") not in (None, "open")):
            return None
        price, currency = row.get("budget"), row.get("currency")
        created, expiry = row.get("postedDate"), row.get("expiryDate")
        bids, flagged = row.get("proposalCount"), row.get("isPreFunded") is True
        if not re.fullmatch(r"[A-Z]{3}", str(currency)):
            return None
    if expiry:
        try:
            end = datetime.fromisoformat(str(expiry))
        except ValueError:
            return None
        # Unknown timezone: skip the listing if it could already have expired.
        if end.tzinfo is None:
            end = end.replace(tzinfo=UTC) - timedelta(hours=14)
        if end <= now:
            return None
    try:
        posted = datetime.fromisoformat(str(created))
    except ValueError:
        posted = None
    label, old = "Дата не проверена", False
    if posted is not None and posted.tzinfo is not None and posted <= now:
        label = posted.astimezone(UTC).strftime("%d.%m.%Y по выгрузке")
        old = now - posted > timedelta(days=7)
    title = " ".join(str(row.get("title") or "").split())
    title = "".join(c for c in title if c.isprintable())
    if EXCLUDE.search(title + " " + str(row.get("description", ""))):
        return None
    topic = next((k for k, pattern in TOPICS.items() if re.search(pattern, title, re.I)), None)
    if not topic or type(price) not in (int, float) or not 0 < price < 10**12:
        return None
    if currency == "USD" and price < 50:
        return None
    count = bids if type(bids) is int and 0 <= bids < 10**8 else None
    return Lead(source, title, url, topic, price, currency, count, flagged, label, old)


def pick(rows, now=None) -> list[Lead]:
    now = now or datetime.now(UTC)
    grouped: dict[tuple[str, str], Lead | None] = {}
    for row in rows:
        key, url = identity(row)
        if key is None:
            continue
        candidate = select(row, key[0], url, now)
        # Reject conflicting/ineligible duplicates regardless of arrival order.
        prior = grouped.get(key)
        if key not in grouped:
            grouped[key] = candidate
        elif prior and (not candidate or
                        (prior.price, prior.currency, prior.flagged, prior.title) !=
                        (candidate.price, candidate.currency, candidate.flagged, candidate.title)):
            grouped[key] = None
    return sorted((x for x in grouped.values() if x is not None), key=lambda x: (
        x.old, not x.flagged, x.bids if x.bids is not None else float("inf"), x.url,
    ))


def stats(rows, leads: list[Lead]) -> str:
    unique = len({identity(r)[0] for r in rows})
    return (f"Строк: {len(rows)} · Дубли: {len(rows) - unique} · "
            f"Отсеяно: {unique - len(leads)} · На проверку: {len(leads)}")


def details(lead: Lead) -> str:
    count = lead.bids if lead.bids is not None else "н/д"
    date = lead.date_label + (" · старше недели" if lead.old else "")
    return f"Отклики: {count} · {date}"


def digest(leads: list[Lead]) -> str:
    first_by_topic: dict[str, Lead] = {}
    for lead in leads:
        first_by_topic.setdefault(lead.topic, lead)
    first = list(first_by_topic.values())
    shown = (first + [x for x in leads if x not in first])[:5]
    return "\n\n".join(f"{x.topic} · {x.budget} · {x.display_title}\n{details(x)}\n{x.payment}\n{x.url}"
                       for x in shown) or "Нет кандидатов в этих выгрузках."


def page(rows, leads: list[Lead], now: datetime) -> str:
    template = Template(Path(__file__).with_name("report.html").read_text(encoding="utf-8"))
    cards = []
    for n, x in enumerate(leads, 1):
        cards.append(f'<article data-topic="{escape(x.topic)}">'
                     f'<div class="number">{n:02}</div><div><div class="topic">'
                     f'{escape(x.topic)} · {escape(x.source)}</div>'
                     f'<h2><a rel="noreferrer" href="{escape(x.url)}">{escape(x.display_title)} ↗</a></h2>'
                     f'<div class="meta">{escape(details(x))}</div></div>'
                     f'<aside><strong>{escape(x.budget)}</strong><small>{escape(x.payment)}</small>'
                     '</aside></article>')
    return template.substitute(date=now.strftime("%d.%m.%Y · %H:%M UTC"),
                               stats=stats(rows, leads), flagged=sum(x.flagged for x in leads),
                               listings="\n".join(cards) or "<p>Нет кандидатов в этих выгрузках.</p>")


MAX_BYTES = 8_000_000


def decode(payload):
    if len(payload) > MAX_BYTES:
        raise ValueError("Oversized input")
    rows = json.loads(payload)
    if not isinstance(rows, list) or not all(
        isinstance(r, dict) and isinstance(r.get("title"), str) and identity(r)[0]
        for r in rows
    ):
        raise ValueError("Unrecognised export")
    return rows


def fetch(dataset, token):
    if not re.fullmatch(r"[a-zA-Z0-9]{1,64}", dataset) or not token:
        raise ValueError("Dataset ID and Apify credentials required")
    connection = HTTPSConnection("api.apify.com", timeout=20)
    try:
        path = f"/v2/datasets/{dataset}/items?format=json&limit=1000"
        connection.request("GET", path, headers={"Authorization": "Bearer " + token})
        response = connection.getresponse()
        if response.status != 200:
            raise ValueError(f"Apify HTTP {response.status}")
        rows = decode(response.read(MAX_BYTES + 1))
        if response.getheader("X-Apify-Pagination-Total") != str(len(rows)):
            raise ValueError("Incomplete export")
        return rows
    finally:
        connection.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", action="append", help="Existing Apify dataset ID; repeat to combine")
    parser.add_argument("--html", action="store_true", help="Render the whole shortlist as HTML")
    args = parser.parse_args()
    if args.dataset:
        if len(args.dataset) > 10:
            parser.error("At most 10 datasets")
        token = os.getenv("APIFY_TOKEN") or (Path.home() / ".config/apify/token").read_text().strip()
        rows = [row for dataset in dict.fromkeys(args.dataset) for row in fetch(dataset, token)]
    else:
        rows = decode(sys.stdin.buffer.read(MAX_BYTES + 1))
    now = datetime.now(UTC)
    leads = pick(rows, now)
    if args.html:
        print(page(rows, leads, now))
    else:
        print(stats(rows, leads))
        print("По выгрузке, не проверено на бирже. До пяти примеров по темам:")
        print(digest(leads))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, HTTPException, RecursionError, OverflowError) as exc:
        sys.exit(f"Нет отчёта: проверь источник, доступ и формат выгрузки ({type(exc).__name__}).")