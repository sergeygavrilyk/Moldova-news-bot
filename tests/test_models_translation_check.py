"""R-23 (28.11.2026): каскади моделей з паузами між циклами, перевірка неперекладеного заголовка,
запис моделі фільтра й перекладу в articles. Без мережі: Gemini, Telegram і БД підмінено."""
import pytest

from test_telegram_send import main  # той самий імпорт main із заглушками відсутніх залежностей


class Err503(Exception):
    code = 503

    def __str__(self):
        return '503 UNAVAILABLE high demand'


class Err429(Exception):
    code = 429

    def __str__(self):
        return '429 RESOURCE_EXHAUSTED'


@pytest.fixture
def sleeps(monkeypatch):
    log = []
    monkeypatch.setattr(main.time, 'sleep', lambda s: log.append(s))
    monkeypatch.setattr(main, 'MODEL_CALLS', [])
    monkeypatch.setattr(main, 'EXHAUSTED_MODELS', set())
    monkeypatch.setattr(main, 'MODEL_USAGE', {"filter": None, "translate": None, "failed_attempts": 0})
    return log


# ---------- 1. Моделі за замовчуванням ----------

def test_default_models():
    assert main.DEFAULT_TRANSLATE_MODELS == "gemini-3.6-flash"
    assert main.DEFAULT_FILTER_MODELS == "gemini-3.5-flash-lite,gemini-3.1-flash-lite"
    assert main.TRANSLATE_CYCLE_PAUSES == (30, 60)
    assert main.FILTER_CYCLE_PAUSES == (30,)


def test_lite_fallback_still_appended_after_failed_runs(monkeypatch):
    monkeypatch.setattr(main, 'TRANSLATE_MODELS', ["gemini-3.6-flash"])
    assert main.choose_translate_models(0) == ["gemini-3.6-flash"]
    assert main.choose_translate_models(3) == ["gemini-3.6-flash", main.TRANSLATE_FALLBACK_MODEL]


# ---------- 2. Цикли й паузи ----------

def test_translate_three_attempts_with_30_and_60(sleeps):
    tried = []

    def call(model):
        tried.append(model)
        raise Err503()
    with pytest.raises(Err503):
        main.run_cascade_cycles("translate", ["gemini-3.6-flash"], call, main.TRANSLATE_CYCLE_PAUSES)
    assert tried == ["gemini-3.6-flash"] * 3
    assert sleeps == [30, 60]  # після єдиної моделі циклу 5 с не чекаємо


def test_translate_ok_on_third_attempt(sleeps):
    answers = iter([Err503(), Err503(), "ok"])

    def call(model):
        a = next(answers)
        if isinstance(a, Exception):
            raise a
        return a
    assert main.run_cascade_cycles("translate", ["gemini-3.6-flash"], call, (30, 60)) == "ok"
    assert sleeps == [30, 60]
    assert [c['outcome'] for c in main.MODEL_CALLS] == ['unavailable', 'unavailable', 'ok']
    assert main.MODEL_USAGE['translate'] == "gemini-3.6-flash"


def test_filter_two_cycles_pause_30_and_5_between_models(sleeps):
    tried = []

    def call(model):
        tried.append(model)
        raise Err503()
    models = ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]
    with pytest.raises(Err503):
        main.run_cascade_cycles("filter", models, call, main.FILTER_CYCLE_PAUSES)
    assert tried == models * 2
    assert sleeps == [5, 30, 5]


def test_quota_stops_without_pauses(sleeps):
    def call(model):
        raise Err429()
    with pytest.raises(main.GeminiQuotaExhausted):
        main.run_cascade_cycles("translate", ["gemini-3.6-flash"], call, (30, 60))
    assert sleeps == []


def test_generate_news_texts_uses_translate_pauses(sleeps, monkeypatch):
    class Resp:
        text = "<b>Заголовок один</b>\nТекст"
    attempts = iter([Err503(), Resp()])

    class Models:
        def generate_content(self, **kw):
            a = next(attempts)
            if isinstance(a, Exception):
                raise a
            return a

    class Client:
        models = Models()
    resp, texts = main.generate_news_texts(Client(), "prompt", 1, ["gemini-3.6-flash"])
    assert texts == ["<b>Заголовок один</b>\nТекст"]
    assert sleeps == [30]


def test_call_gemini_json_uses_filter_pauses(sleeps, monkeypatch):
    class Resp:
        text = '{"keep": []}'
    attempts = iter([Err503(), Err503(), Resp()])

    class Models:
        def generate_content(self, **kw):
            a = next(attempts)
            if isinstance(a, Exception):
                raise a
            return a

    class Client:
        models = Models()
    monkeypatch.setattr(main, 'FILTER_MODELS', ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"])
    assert main.call_gemini_json(Client(), "prompt").text == '{"keep": []}'
    assert sleeps == [5, 30]
    assert main.MODEL_USAGE['filter'] == "gemini-3.5-flash-lite"


# ---------- 3. Перевірка перекладу ----------

RO_TITLE = "Ucraina anunță un atac la peste 1.200 de kilometri de graniță, asupra infrastructurii petroliere rusești"


@pytest.mark.parametrize("text,original,expected", [
    # інцидент 28.11: значок поставлено, заголовок лишився румунським
    (f"<b>🇺🇦 {RO_TITLE}</b>\n\nСили оборони України…", RO_TITLE, "румунські літери"),
    ("<b>Guvernul a aprobat bugetul</b>\nТекст", "Guvernul a aprobat bugetul", "як в оригіналі"),
    ("<b>🔄 [ОНОВЛЕНО]: Guvernul a aprobat bugetul.</b>\nТекст", "Guvernul a aprobat bugetul", "як в оригіналі"),
    ("<b>В Кишиневе прошел митинг</b>\nТекст", "В Кишиневе прошёл митинг", "як в оригіналі"),  # ё = е
    ("<b>Цены на электроэнергию вырастут</b>\nТекст", "Цены на электроэнергию вырастут", "російські літери"),
    ("Ucraina anunță un atac\nТекст без <b>", RO_TITLE, "румунські літери"),
    ("<b>ŞTIRI: Ţara</b>\nТекст", "x", "румунські літери"),  # ş ţ — старе кодування
    # перекладено — проходить
    ("<b>🇺🇦 Україна заявила про удар за понад 1200 км від кордону</b>\nТекст", RO_TITLE, None),
    ("<b>🇺🇦 📄 Уряд продовжив тимчасовий захист для українців</b>\nТекст", "Guvernul a prelungit protecția", None),
    ("<b>PAS отримала 55 мандатів</b>\nPartidul Acțiune și Solidaritate у тексті не перевіряється", "PAS a obținut 55 de mandate", None),
    ("<b>У Кишиневі пройшов мітинг</b>\nТекст", "В Кишиневе прошёл митинг", None),
])
def test_untranslated_title_reason(text, original, expected):
    assert main.untranslated_title_reason(text, original) == expected


# ---------- 4–5. process_backlog: неперекладена новина в чергу, моделі в articles ----------

class FakeCursor:
    def __init__(self, backlog_rows):
        self.backlog_rows = backlog_rows
        self.executed = []
        self._result = []
        self.connection = self

    def execute(self, sql, params=None):
        self.executed.append((' '.join(sql.split()), params))
        s = ' '.join(sql.split())
        if s.startswith("SELECT a.guid, a.title"):
            self._result = self.backlog_rows
        else:
            self._result = []

    def fetchall(self):
        return self._result

    def fetchone(self):
        return None

    def close(self):
        pass

    def cursor(self):
        return self

    def commit(self):
        pass

    def rollback(self):
        pass


def _run_backlog(monkeypatch, texts, titles):
    rows = [(f"g{i}", t, "опис", f"https://x/{i}", ["https://img"], "Radio Moldova", 1000 - i)
            for i, t in enumerate(titles)]
    cur = FakeCursor(rows)
    monkeypatch.setattr(main, 'get_db_connection', lambda read_only=False: cur)
    monkeypatch.setattr(main, 'DRY_RUN', False)
    monkeypatch.setattr(main.time, 'sleep', lambda s: None)
    monkeypatch.setattr(main, 'RUN_STARTED', main.time.time())
    monkeypatch.setattr(main, 'MODEL_USAGE', {"filter": None, "translate": None, "failed_attempts": 0})

    def fake_filter(client, batch, history, stats):
        main.MODEL_USAGE['filter'] = "gemini-3.5-flash-lite"
        return batch, {}
    monkeypatch.setattr(main, 'deduplicate_news', fake_filter)

    def fake_translate(client, prompt, n, models):
        main.MODEL_USAGE['translate'] = "gemini-3.5-flash-lite"
        return None, texts[:n]
    monkeypatch.setattr(main, 'generate_news_texts', fake_translate)
    sent = []
    monkeypatch.setattr(main, 'send_to_telegram', lambda text, url, src, imgs=None: sent.append(text) or True)
    stats = {"funnel": {"duplicates_removed_by_ai": 0}, "backlog": {}, "errors_count": 0, "tokens_used": 0,
             "published": {"total": 0, "ukraine_priority": 0, "with_images": 0, "text_only": 0, "sources": {}}}
    main.process_backlog(stats)
    return cur, sent, stats


def test_untranslated_item_goes_back_to_queue_rest_published(monkeypatch):
    titles = [RO_TITLE, "Guvernul a aprobat bugetul pentru anul viitor", "Primăria Chișinău anunță lucrări"]
    texts = [f"<b>🇺🇦 {RO_TITLE}</b>\nТекст", "<b>Уряд затвердив бюджет на наступний рік</b>\nТекст",
             "<b>Мерія Кишинева оголосила про ремонти</b>\nТекст"]
    cur, sent, stats = _run_backlog(monkeypatch, texts, titles)
    assert sent == texts[1:]
    assert stats["published"]["total"] == 2
    assert stats["errors_count"] == 1
    assert stats["untranslated"] == [{'title': RO_TITLE, 'reason': "румунські літери", 'model': "gemini-3.5-flash-lite"}]
    back = [p for s, p in cur.executed if s.startswith("UPDATE articles SET status = 'pending' WHERE guid = ANY")]
    assert back == [(["g0"],)]
    sent_sql = [p for s, p in cur.executed if s.startswith("UPDATE articles SET status = 'sent'")]
    assert sent_sql == [("gemini-3.5-flash-lite", "g1"), ("gemini-3.5-flash-lite", "g2")]


def test_filter_model_written_for_processing_batch(monkeypatch):
    titles = ["Guvernul a aprobat bugetul pentru anul viitor"]
    cur, sent, stats = _run_backlog(monkeypatch, ["<b>Уряд затвердив бюджет</b>\nТекст"], titles)
    proc = [p for s, p in cur.executed if s.startswith("UPDATE articles SET status = 'processing', filter_model")]
    assert proc == [("gemini-3.5-flash-lite", ["g0"])]


def test_report_shows_untranslated(monkeypatch):
    stats = {
        "execution_time": 1, "errors_count": 1, "gemini_retries": 0,
        "funnel": {"scraped_total": 0, "already_seen": 0, "rejected_by_keywords": 0, "duplicates_removed_by_ai": 0},
        "backlog": {"total_size": 0, "sources": {}},
        "published": {"total": 0, "with_images": 0, "text_only": 0, "ukraine_priority": 0, "sources": {}},
        "untranslated": [{'title': RO_TITLE, 'reason': "румунські літери", 'model': "gemini-3.5-flash-lite"}],
    }
    msg = main.build_analytics_message(stats, None)
    assert "🈳 Переклад не прийнято" in msg
    assert "румунські літери (3.5-flash-lite)" in msg
