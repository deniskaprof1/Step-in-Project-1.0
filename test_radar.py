"""Small synthetic fixtures, not actual client listings."""
import json
from datetime import datetime, timezone
import radar
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch


def kw(**changes):
    row = dict(projectId=11, title="Редизайн журнала в Figma", budgetRub=7000,
               maxBudgetRub=21000, status="Сбор предложений", proposalsCount=5,
               projectUrl="https://kwork.ru/projects/11")
    return {**row, **changes}


def pph(**changes):
    row = dict(title="AI chatbot for WhatsApp", projectId="51", currency="USD", budget=250,
               url="https://www.peopleperhour.com/freelance-jobs/ai/chatbot-for-whatsapp-51",
               locationType="remote", projectType="fixed_price", proposalCount=7,
               whereCanBid="ALL", isPreFunded=False)
    return {**row, **changes}


class TestRadar(unittest.TestCase):
    def test_kwork_cli_reports_requested_not_maximum(self):
        result = subprocess.run([sys.executable, str(Path(__file__).with_name("radar.py"))],
                                input=json.dumps([kw()]), text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("7 000 RUB", result.stdout)
        self.assertNotIn("21 000", result.stdout)
        self.assertIn("Дизайн", result.stdout)
        self.assertIn(kw()["projectUrl"], result.stdout)

    def test_four_topics_and_fixed_price_filters(self):
        for title, topic in [("Создать Telegram-бота", "Боты"),
                             ("Дизайн логотипа", "Дизайн"),
                             ("Копирайтер для карточек товара", "Тексты"),
                             ("Вёрстка двух страниц сайта по макетам", "Сайты")]:
            with self.subTest(title=title):
                self.assertEqual([x.topic for x in radar.pick([kw(title=title)])], [topic])
        for row in (kw(status="В работе"), kw(title="Работа в Telegram"),
                    kw(title="Штатный дизайнер, полная занятость"), kw(budgetRub=0),
                    kw(budgetRub=None), kw(budgetRub=True), kw(budgetRub=float("inf")),
                    kw(description="Сначала бесплатное тестовое задание"),
                    kw(title="Вакансия: дизайнер"), kw(title="Настройка рекламы"),
                    kw(projectUrl="https://kwork.ru.example/projects/11")):
            with self.subTest(row=row):
                self.assertEqual(radar.pick([row]), [])

    def test_bot_topic_requires_a_word_boundary(self):
        self.assertEqual(radar.pick([kw(title="Список работ для сметы")]), [])
        self.assertEqual([x.topic for x in radar.pick([kw(title="Бот для сметы")])], ["Боты"])

    def test_filter_checks_title_beyond_display_limit(self):
        title = "Дизайн ".ljust(160, "я") + " full-time"
        self.assertEqual(radar.pick([kw(title=title)]), [])

    def test_pph_payment_is_a_flag_not_a_guarantee(self):
        result = radar.pick([pph()])
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0].budget, "250 USD")
        self.assertEqual(result[0].source, "PeoplePerHour")
        self.assertEqual(result[0].bids, 7)
        self.assertFalse(result[0].flagged)
        self.assertFalse(radar.pick([pph(isPreFunded="false")])[0].flagged)
        self.assertTrue(radar.pick([pph(isPreFunded=True)])[0].flagged)
        self.assertIn("не подтверждена", radar.digest(result))
        for row in (pph(projectType="hourly"), pph(locationType="onsite"),
                    pph(whereCanBid="UK"), pph(status="closed"), pph(currency="?"),
                    pph(budget=40), pph(url="https://peopleperhour.com.evil/jobs/51")):
            self.assertEqual(radar.pick([row]), [])

    def test_duplicate_by_source_and_id_even_with_different_slug(self):
        other = pph(url="https://www.peopleperhour.com/freelance-jobs/design/new-slug-51?campaign=2")
        picked = radar.pick([pph(), other, kw(projectUrl="https://kwork.ru/projects/51")])
        self.assertEqual(len(picked), 2)
        self.assertNotIn("?", "".join(x.url for x in picked))
        for pair in ([kw(), kw(status="В работе")], [kw(status="В работе"), kw()]):
            self.assertEqual(radar.pick(pair), [])

    def test_duplicate_budgets_compare_amount_and_currency_not_format(self):
        rows = [kw(budgetRub=7000), kw(budgetRub=7000.0)]
        self.assertEqual([x.budget for x in radar.pick(rows)], ["7 000 RUB"])
        self.assertEqual([x.budget for x in radar.pick(rows[::-1])], ["7 000.0 RUB"])
        self.assertEqual(radar.pick([pph(), pph(currency="EUR")]), [])

    def test_duplicate_titles_differ_beyond_display_limit(self):
        prefix = "Дизайн ".ljust(160, "я")
        self.assertEqual(radar.pick([kw(title=prefix + " A"), kw(title=prefix + " B")]), [])

    def test_only_rendered_titles_are_truncated_before_escaping(self):
        prefix = "Дизайн ".ljust(159, "я")
        rows = [kw(title=prefix + "<скрытый\tтекст\x1b>")]
        items = radar.pick(rows)
        self.assertEqual(items[0].title, prefix + "<скрытый текст>")
        self.assertIn(prefix + "<\n", radar.digest(items))
        self.assertIn(prefix + "&lt; ↗", radar.page(rows, items, datetime.now(timezone.utc)))

    def test_expiry_and_dates_without_zone_are_conservative(self):
        now = datetime(2026, 12, 14, 12, tzinfo=timezone.utc)
        rows = [pph(expiryDate="2026-12-14T15:00:00+03:00"),
                kw(expiresAt="2026-12-12 14:25:15")]
        self.assertEqual(radar.pick(rows, now), [])
        k = radar.pick([kw(createdAt="2026-12-14 09:00:00")], now)[0]
        self.assertIn("не проверена", k.date_label)
        p = radar.pick([pph(postedDate="2026-11-16T08:01:10.000Z")], now)[0]
        self.assertIn("16.11.2026", p.date_label)
        self.assertTrue(p.old)
        self.assertEqual(radar.pick([pph(expiryDate="garbage")], now), [])

    def test_dataset_read_only_and_reject_partial_input(self):
        with patch("radar.HTTPSConnection") as conn:
            response = conn.return_value.getresponse.return_value
            response.status = 200
            response.getheader.return_value = "1"
            response.read.return_value = json.dumps([kw()]).encode()
            self.assertEqual(radar.fetch("Collection01", "example"), [kw()])
            conn.assert_called_once_with("api.apify.com", timeout=20)
            method, path = conn.return_value.request.call_args.args[:2]
            self.assertEqual(method, "GET")
            self.assertTrue(path.startswith("/v2/datasets/Collection01/items?"))
            self.assertNotIn("example", path)
            response.getheader.return_value = "42"
            with self.assertRaises(ValueError):
                radar.fetch("Collection01", "example")
            response.status = 302
            with self.assertRaises(ValueError):
                radar.fetch("Collection01", "example")
            with self.assertRaises(ValueError):
                radar.fetch("../actors", "example")

    def test_bad_input_is_not_an_empty_success(self):
        for payload in ("{}", "[false]", "[{\"error\":true}]", "{"):
            p = subprocess.run([sys.executable, str(Path(__file__).with_name("radar.py"))],
                               input=payload, text=True, capture_output=True)
            self.assertNotEqual(p.returncode, 0)
            self.assertNotIn("Traceback", p.stderr)
            self.assertFalse(p.stdout)

    def test_rank_stats_and_conflicting_prices(self):
        rows = [kw(proposalsCount=22), kw(projectUrl="https://kwork.ru/projects/12", proposalsCount=2),
                kw(proposalsCount=22), pph(isPreFunded=True), kw(projectUrl="https://kwork.ru/projects/13", status="В работе")]
        items = radar.pick(rows)
        self.assertEqual([x.bids for x in items], [7, 2, 22])
        self.assertEqual(radar.pick([kw(), kw(budgetRub=100)]), [])
        self.assertEqual(radar.stats(rows, items), "Строк: 5 · Дубли: 1 · Отсеяно: 1 · На проверку: 3")
        self.assertIn("Отклики: 7", radar.digest(items))
        self.assertIn("На проверку: 0", radar.stats([], []))

    def test_html_escapes_titles_and_excludes_private_fields(self):
        rows = [pph(title="Chatbot <script>alert(1)</script>", clientName="Sensitive Person"), kw()]
        page = radar.page(rows, radar.pick(rows), datetime.now(timezone.utc))
        self.assertNotIn("<script", page)
        self.assertNotIn("Sensitive Person", page)
        self.assertIn("&lt;script&gt;", page)
        self.assertIn('href="' + kw()["projectUrl"] + '"', page)
        self.assertIn("PeoplePerHour", page)
        self.assertIn("На проверку: 2", page)
        self.assertIn("Предоплата не подтверждена", page)
        self.assertIn("Нет кандидатов", radar.page([], [], datetime.now(timezone.utc)))

    def test_digest_gives_each_topic_a_slot_before_repeating_and_removes_controls(self):
        rows = [kw(projectUrl=f"https://kwork.ru/projects/{n}") for n in range(1, 7)]
        rows += [pph(), kw(title="Написать статью", projectUrl="https://kwork.ru/projects/31"),
                 kw(title="Сайт для кафе\x1b[2J", projectUrl="https://kwork.ru/projects/32")]
        result = radar.digest(radar.pick(rows))
        for category in radar.TOPICS:
            self.assertIn(category, result)
        self.assertNotIn("\x1b", result)
        self.assertEqual(result.count("https://"), 5)
