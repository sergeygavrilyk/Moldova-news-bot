"""T-38 / R-29 (26.12.2026): чорний список російських ЗМІ. Без мережі: сторінки, RSS і БД підмінено."""
import time

import feedparser
import pytest
from test_telegram_send import main

import blacklist


# ---------- правило: видання вказане як джерело ----------
@pytest.mark.parametrize("text, outlet", [
    # реальні фрази зі стрічок 24–26.12.2026
    ("Путин предоставил гражданство РФ 14 иностранцам. Об этом сообщает РБК со ссылкой на указ", "РБК"),
    ("printr-un decret semnat pe 24 decembrie, scrie RBC.", "РБК"),
    ("погибли более 10 человек. Об этом сообщает Новая газета Европа.", "Новая газета Европа"),
    ("președintelui venezuelean Nicolas Maduro, transmite publicația The Moscow Times.", "The Moscow Times"),
    ("в июле 2026 года, передает meduza.io", "Meduza"),
    ("„măsurile restrictive temporare”, transmite meduza.io.", "Meduza"),
    # форми цитування
    ("передает российское государственное агентство ТАСС", "ТАСС"),
    ("ТАСС сообщает о встрече", "ТАСС"),
    ("пишет газета со ссылкой на источник в ТАСС", "ТАСС"),
    ("сообщают Reuters и ТАСС", "ТАСС"),
    ("по данным Интерфакса, рейс отменён", "Интерфакс"),
    ("заявил Песков, цитирует РИА Новости", "РИА Новости"),
    ("пишет «Коммерсантъ»", "Коммерсантъ"),
    ("адвокат рассказал «Медиазоне»", "Медиазона"),
    ("пишут «Известия»", "Известия"),
    ("сообщает телеканал «Дождь»", "Дождь"),
    ("potrivit agenției ruse de presă TASS", "ТАСС"),
    ("relatează Interfax", "Интерфакс"),
    ("according to Russian state news agency TASS", "ТАСС"),
    ("the ministry told Interfax", "Интерфакс"),
    ("TASS reported on Friday", "ТАСС"),
    # розширення 26.12.2026, 19:02: слова цитування
    ("заявил Песков в интервью ТАСС", "ТАСС"), ("сказал он в интервью телеканалу RT", "RT"), ("по информации РБК, сделка сорвалась", "РБК"),
    ("conform TASS, avionul a aterizat", "ТАСС"), ("conform agenției ruse de presă Interfax", "Интерфакс"), ("a declarat pentru TASS ministrul", "ТАСС"),
    # розширення 26.12.2026, 19:02: ⚠️ без лапок
    ("пишет RT", "RT"), ("RT сообщает", "RT"), ("сообщает Telegram-канал Mash", "Mash"), ("Telegram-канал Baza сообщил", "Baza"), ("передает SHOT", "SHOT"),
    ("пишут Известия", "Известия"), ("Известия сообщают", "Известия"), ("сообщает Первый канал", "Первый канал"), ("Россия 24 передает", "Россия 24"),
    ("рассказал в эфире телеканала Дождь", "Дождь"), ("телеканал Дождь сообщает", "Дождь"), ("сообщает телеканал 360", "360"),
    ("сообщает телеканал Звезда", "Красная звезда / Звезда"), ("transmite RT", "RT"), ("according to RT", "RT"), ("сообщает корреспондент ТАСС", "ТАСС"),
    # спершу людина, далі — справжнє посилання
    ("Директор ТАСС заявил об этом. Позже ТАСС сообщил подробности", "ТАСС"),
])
def test_cited_outlet_is_found(text, outlet):
    assert blacklist.cited_outlet(text) == outlet


@pytest.mark.parametrize("text", [
    # згадка без посилання як на джерело
    "Молдова заблокировала сайт Sputnik",
    "СИБ сообщила о блокировке сайта ТАСС",
    "Заблокированы сайты tass.ru, lenta.ru и rbc.ru, сообщила СИБ",
    "ЕС ввёл санкции против директора RT Маргариты Симоньян, сообщает Reuters",
    "Potrivit SIS, TASS a fost blocat în Moldova",
    "главный редактор «Новой газеты Европа» Кирилл Мартынов",
    # українські й молдовські видання з подібними назвами
    "сообщает РБК-Украина", "сообщает «РБК-Украина»", "передает Интерфакс-Украина", "пишет rbc.ua", "interfax.com.ua сообщает",
    "Interfax-Ukraine reports", "according to RBC-Ukraine", "пишет «Молдавские ведомости»", "Молдавские ведомости сообщают", "пишет vedomosti.md",
    "pravda.com.ua пишет", "сообщает «Украинская правда»", "NTV Moldova scrie", "Radio Europa Liberă scrie", "сообщает Радио Свобода",
    # звичайні слова
    "по данным 360 опрошенных", "Дождь передает прохладу", "Лента магазинов сообщает", "Business Insider scrie",
    "according to Sputnik V trials",
    # реальні фрази з новими словами цитування (Newsmaker, Point MD, 26.12.2026)
    "Майя Санду рассказала в интервью GagauzMedia, что холод", "Попшой рассказал в интервью государственному информационному агентству Moldpres, пишет",
    "Ранее в интервью TVR Moldova министр объяснил", "«В целом было хорошо. Мир, стабильность.", "a declarat pentru AFP directoarea generală",
    "a declarat pentru NewsMaker că nu a primit nicio sesizare", "a continua studiile conform programei ucrainene",
    # без лапок, але не видання
    "Звезда сообщила о свадьбе", "Дождь передал привет", "рассказал Маяковский", "сообщает Спутниковая служба", "по данным NTV, в Стамбуле землетрясение",
    "conform Baza de date", "Мир сообщил о победе", "по данным 360 компаний", "ЕС запретил RT, сообщает Reuters", "передает RTR Moldova", "в интервью РБК-Украина",
    "по информации Интерфакс-Украина",
    # людина з видання, а не саме видання
    "Гендиректор ТАСС заявил о санкциях", "Бывший сотрудник RT рассказал Reuters", "Главный редактор «Дождя» рассказал о суде", "Directorul TASS a transmis condoleanțe",
    # інший абзац
    "<p>Об этом сообщает</p><p>ТАСС и другие сайты заблокированы</p>",
])
def test_mention_or_similar_name_is_not_blocked(text):
    assert blacklist.cited_outlet(text) is None


@pytest.mark.parametrize("label, domain", [(o[0], d) for o in blacklist.OUTLETS for d in o[3]])
def test_every_site_is_blocked_by_link_and_by_citation(label, domain):
    assert blacklist.cited_outlet(f'<p>Подробнее <a href="https://www.{domain}/news/1">тут</a></p>')
    assert blacklist.cited_outlet(f"передает {domain}")
    assert blacklist.cited_outlet(f"заблокирован сайт {domain}") is None


def test_every_outlet_has_a_way_to_be_found():
    labels = [o[0] for o in blacklist.OUTLETS]
    assert len(labels) == len(set(labels))
    assert all(free or quoted or domains for _, free, quoted, domains in blacklist.OUTLETS)


@pytest.mark.parametrize("name", [
    "Russia Today", "Sputnik", "РИА Новости", "РИА ФАН", "Российская газета", "Лента.ру", "Lenta.ru", "Pervîi Canal", "РТР-Планета", "НТВ", "РЕН ТВ",
    "ТВ Центр", "Царьград", "EADaily", "Фонд стратегической культуры", "Fondsk", "NewsFront", "RuBaltic", "SouthFront", "Katehon",
    "New Eastern Outlook", "Oriental Review", "Voice of Europe", "Readovka", "Euromore", "African Initiative", "ИнфоРос", "медиагруппа «Патриот»",
    "ТВ-Новости", "ТАСС", "Интерфакс", "Комсомольская правда", "Аргументы и факты", "Московский комсомолец", "Правда.ру", "Regnum",
    "Парламентская газета", "Независимая газета", "ВГТРК", "Вести", "Смотрим", "Москва 24", "ПолитНавигатор", "РИА Новости Крым",
    "Крымская газета", "Крым 24", "РБК", "Коммерсантъ", "Ведомости", "Газета.Ru", "URA.RU", "Украина.ру", "Рыбарь", "Meduza",
    "The Moscow Times", "Новая газета Европа", "The Insider", "Медиазона", "Важные истории",
    "«RT»", "«Спутник»", "«Известия»", "«Первый канал»", "«Россия 1»", "«Россия 24»", "«Спас»", "«Звезда»", "«Красная звезда»", "«Россия сегодня»",
    "«Маяк»", "«Мир»", "«Пятый канал»", "«360»", "«Взгляд»", "«Life»", "«Mash»", "«Baza»", "«SHOT»", "«Дождь»", "«NTV»",
    # ті самі ⚠️ без лапок
    "RT", "Спутник", "Известия", "Первый канал", "Россия 1", "Россия 24", "Спас", "Звезда", "Красная звезда", "Россия сегодня",
    "Маяк", "Мир", "Пятый канал", "телеканал 360", "Взгляд", "Life", "Mash", "Baza", "SHOT", "Дождь",
])
def test_every_name_from_the_list_is_found(name):
    assert blacklist.cited_outlet(f"Об этом сообщает {name}.")


def test_long_text_is_checked_quickly():
    text = "сообщает российское государственное информационное агентство в эфире и " * 700
    started = time.time()
    assert blacklist.cited_outlet(text) is None
    assert time.time() - started < 5


# ---------- сторінка статті ----------
NEWSMAKER_PAGE = """<html><head><meta property="og:image" content="https://newsmaker.md/a.jpg"></head><body><nav><a href="https://rbc.ru">x</a></nav>
<div class="elementor-widget elementor-widget-theme-post-content"><div class="inner"><p>{own}</p><img src="x.jpg"><br></div><p>Кінець.</p></div>
<div class="elementor-widget elementor-widget-theme-post-content"><p>Інша стаття. Об этом сообщает ТАСС.</p></div></body></html>"""


def test_only_this_article_is_read_from_the_page():
    clean = blacklist.article_html("Newsmaker", NEWSMAKER_PAGE.format(own="Сообщает полиция &amp; мэрия."))
    assert "Кінець" in clean and "Інша стаття" not in clean
    assert blacklist.cited_outlet(clean) is None
    assert blacklist.cited_outlet(blacklist.article_html("Newsmaker", NEWSMAKER_PAGE.format(own="Пишет РБК."))) == "РБК"


def test_radio_moldova_article_and_unknown_layout():
    page = '<article class="prose"><h2>T</h2><p>transmite publicația <a href="https://ru.themoscowtimes.com/x">The Moscow Times</a>.</p></article>'
    assert blacklist.cited_outlet(blacklist.article_html("Radio Moldova", page)) == "The Moscow Times"
    assert blacklist.article_html("Radio Moldova", "<html><body><p>інша верстка</p></body></html>") is None
    assert blacklist.article_html("Newsmaker", None) is None


# ---------- перед публікацією: pick_batch ----------
class DB:
    def __init__(self):
        self.sql, self.commits = [], 0

    def execute(self, sql, params=None):
        self.sql.append((" ".join(sql.split()), params))

    def fetchall(self):
        return []

    def fetchone(self):
        return None

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass

    def close(self):
        pass

    def cursor(self):
        return self


def new_stats():
    return {"funnel": {"scraped_total": 0, "already_seen": 0, "rejected_by_keywords": 0, "duplicates_removed_by_ai": 0},
            "backlog": {"total_size": 0, "sources": {}}, "published": {"total": 0, "ukraine_priority": 0, "with_images": 0, "text_only": 0, "sources": {}},
            "errors_count": 0, "gemini_retries": 0, "execution_time": 1}


def article(guid, source, description="Опис"):
    return {"guid": guid, "title": f"Новина {guid}", "description": description, "url": f"https://site/{guid}", "source": source}


def test_blocked_article_is_replaced_by_the_next_one(monkeypatch):
    pages = {"https://site/1": NEWSMAKER_PAGE.format(own="Пишет РБК."), "https://site/2": NEWSMAKER_PAGE.format(own="Сообщает мэрия.")}
    monkeypatch.setattr(main, "fetch_page", lambda scraper, url, timeout=10: pages[url])
    monkeypatch.setattr(main, "new_page_scraper", lambda: None)
    db, stats = DB(), new_stats()
    batch = main.pick_batch(db, db, [article("1", "Newsmaker"), article("2", "Newsmaker"), article("3", "Point MD"), article("4", "Point MD")], 2, stats)
    assert [a["guid"] for a in batch] == ["2", "3"]
    (sql, params), = db.sql
    assert "status = 'rejected'" in sql and "embedding = NULL" in sql and params == ("Чорний список", "1")
    assert stats["funnel"]["rejected_by_rule"] == {"чорний список: РБК": 1}
    assert "blacklist_unchecked" not in stats


def test_page_not_opened_article_goes_out_with_a_note(monkeypatch):
    monkeypatch.setattr(main, "fetch_page", lambda scraper, url, timeout=10: None)
    monkeypatch.setattr(main, "new_page_scraper", lambda: None)
    db, stats = DB(), new_stats()
    assert len(main.pick_batch(db, db, [article("1", "Radio Moldova")], 3, stats)) == 1
    assert stats["blacklist_unchecked"] == 1 and db.sql == []
    # уривок перевіряється навіть без сторінки
    assert main.pick_batch(db, db, [article("2", "Radio Moldova", "transmite TASS")], 3, stats) == []


# ---------- під час збору: scrape_feeds ----------
def test_full_text_from_rss_is_checked_and_saved_as_rejected(monkeypatch):
    now = time.strftime("%a, %d %b %Y %H:%M:%S GMT", time.gmtime())
    rss = f"""<?xml version="1.0" encoding="UTF-8"?><rss xmlns:content="http://purl.org/rss/1.0/modules/content/" version="2.0"><channel><title>P</title>
    <item><title><![CDATA[Минюст внёс в реестр новых людей]]></title><description><![CDATA[Список пополнился]]></description><link>https://point.md/1</link>
    <guid>https://point.md/1</guid><pubDate>{now}</pubDate><content:encoded>&lt;p&gt;Об этом передает tass.ru&lt;/p&gt;</content:encoded></item>
    <item><title><![CDATA[В Кишинёве открыли новую школу]]></title><description><![CDATA[Школа на 500 мест]]></description><link>https://point.md/2</link>
    <guid>https://point.md/2</guid><pubDate>{now}</pubDate><content:encoded>&lt;p&gt;пишет stiri.md&lt;/p&gt;</content:encoded></item></channel></rss>"""
    if not hasattr(feedparser, "parse"):
        pytest.skip("feedparser не встановлено")

    class Scraper:
        def get(self, *a, **k):
            return type("R", (), {"status_code": 200, "content": rss.encode()})()

    class Models:
        def embed_content(self, **k):
            embedded.append(k["contents"])
            raise RuntimeError("без мережі")

    embedded, db, stats = [], DB(), new_stats()
    monkeypatch.setattr(main, "get_db_connection", lambda *a, **k: db)
    monkeypatch.setattr(main, "get_active_sources", lambda: [(4, "Point MD", "https://point.md/rss", "ok")])
    monkeypatch.setattr(main.cloudscraper, "create_scraper", lambda **k: Scraper())
    monkeypatch.setattr(main, "client", type("C", (), {"models": Models()})())
    main.scrape_feeds(stats)

    inserts = [(s, p) for s, p in db.sql if s.startswith("INSERT INTO articles")]
    assert len(inserts) == 2
    assert "'rejected'" in inserts[0][0] and "embedding" not in inserts[0][0] and "Чорний список" in inserts[0][1]
    assert "'pending'" in inserts[1][0]
    assert len(embedded) == 1  # на заблоковану новину запит до Gemini не витрачається
    assert stats["blacklisted"] == [{"title": "Минюст внёс в реестр новых людей", "outlet": "ТАСС", "source": "Point MD"}]


# ---------- звіти ----------
def test_run_report_shows_outlet_and_title():
    stats = new_stats()
    main.count_blacklisted(stats, "Заголовок <новини>", "РБК", "Newsmaker")
    stats["blacklist_unchecked"] = 1
    text = main.build_analytics_message(stats, None)
    assert "Відсіяно кодом: 1 (чорний список: РБК 1)" in text
    assert "• Заголовок &lt;новини&gt; → РБК (Newsmaker)" in text
    assert "сторінку статті не вдалося перевірити — 1" in text
    assert "Чорний список" not in main.build_analytics_message(new_stats(), None)


def test_weekly_report_keeps_the_reason():
    class Weekly(DB):
        answers = iter([(1, 0, 0, 0, 0), (None,)])

        def fetchone(self):
            return next(self.answers)

        def fetchall(self):
            return [("Чорний список", 2)] if "rejection_reason, COUNT" in self.sql[-1][0] else []

    assert "Чорний список 2" in main.build_weekly_report(Weekly())
