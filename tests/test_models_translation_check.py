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
    assert main.DEFAULT_TRANSLATE_MODELS == "gemini-3.6-flash,gemma-4-31b-it,gemini-4-hydrogen"
    assert main.TRANSLATE_PRIMARY_MODEL == "gemini-3.6-flash"
    assert main.DEFAULT_FILTER_MODELS == "gemma-4-31b-it,gemini-4-hydrogen,gemini-3.6-flash,gemini-3.5-flash-lite"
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


FILTER_CASCADE = ["gemma-4-31b-it", "gemini-4-hydrogen", "gemini-3.6-flash", "gemini-3.5-flash-lite"]


class ReadTimeout(Exception):
    pass


@pytest.mark.parametrize("error", [Err503, ReadTimeout])
def test_filter_no_retry_after_503(sleeps, error):
    """R-28: 4 моделі по 503 / таймауту -> 4 виклики, а не 8, і без паузи 30 с."""
    tried = []

    def call(model):
        tried.append(model)
        raise error()
    with pytest.raises(error):
        main.run_cascade_cycles("filter", FILTER_CASCADE, call, main.FILTER_CYCLE_PAUSES)
    assert tried == FILTER_CASCADE
    assert sleeps == [5, 5, 5]


def test_filter_second_cycle_only_for_other_errors(sleeps):
    """Зіпсована відповідь чи обрив з'єднання — ще одна спроба; моделі з 503 і 429 удруге не викликаємо."""
    errors = {"gemma-4-31b-it": ValueError("зіпсований JSON"), "gemini-4-hydrogen": Err503(),
              "gemini-3.6-flash": Err429(), "gemini-3.5-flash-lite": ConnectionError("connection reset")}
    tried = []

    def call(model):
        tried.append(model)
        raise errors[model]
    with pytest.raises(ConnectionError):
        main.run_cascade_cycles("filter", FILTER_CASCADE, call, main.FILTER_CYCLE_PAUSES)
    assert tried == FILTER_CASCADE + ["gemma-4-31b-it", "gemini-3.5-flash-lite"]
    assert 30 in sleeps


def test_filter_503_and_quota_give_up_at_once(sleeps):
    def call(model):
        raise Err429() if model == "gemini-3.6-flash" else Err503()
    with pytest.raises(Err503):
        main.run_cascade_cycles("filter", FILTER_CASCADE, call, main.FILTER_CYCLE_PAUSES)
    assert len(main.MODEL_CALLS) == 4
    assert 30 not in sleeps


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
    attempts = iter([ConnectionError("connection reset"), ConnectionError("connection reset"), Resp()])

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
    def __init__(self, backlog_rows, used_today=0):
        self.backlog_rows = backlog_rows
        self.used_today = used_today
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
        last = self.executed[-1][0] if self.executed else ''
        if last.startswith("SELECT count(*) FROM model_calls WHERE model"):
            return (self.used_today,)
        return None

    def close(self):
        pass

    def cursor(self):
        return self

    def commit(self):
        pass

    def rollback(self):
        pass


def _run_backlog(monkeypatch, texts, titles, used_today=0, runs_after=0, translate=None, models=None):
    rows = [(f"g{i}", t, "опис", f"https://x/{i}", ["https://img"], "Radio Moldova", 1000 - i)
            for i, t in enumerate(titles)]
    cur = FakeCursor(rows, used_today)
    monkeypatch.setattr(main, 'runs_left_today', lambda now=None: runs_after)
    monkeypatch.setattr(main, 'TRANSLATE_MODELS', models or ["gemini-3.6-flash"])
    monkeypatch.setattr(main, 'EXHAUSTED_MODELS', set())
    monkeypatch.setattr(main, 'MODEL_CALLS', [])
    monkeypatch.setattr(main, 'get_db_connection', lambda read_only=False: cur)
    monkeypatch.setattr(main, 'DRY_RUN', False)
    monkeypatch.setattr(main.time, 'sleep', lambda s: None)
    monkeypatch.setattr(main, 'RUN_STARTED', main.time.time())
    monkeypatch.setattr(main, 'MODEL_USAGE', {"filter": None, "translate": None, "failed_attempts": 0})

    def fake_filter(client, batch, history, stats):
        main.MODEL_USAGE['filter'] = "gemini-3.5-flash-lite"
        return batch, {}
    monkeypatch.setattr(main, 'deduplicate_news', fake_filter)

    calls = []

    def fake_translate(client, prompt, n, models, pauses=None):
        calls.append((list(models), tuple(pauses)))
        main.MODEL_USAGE['translate'] = "gemini-3.5-flash-lite"
        return None, texts[:n]
    monkeypatch.setattr(main, 'generate_news_texts', translate or fake_translate)
    sent = []
    monkeypatch.setattr(main, 'send_to_telegram', lambda text, url, src, imgs=None: sent.append(text) or True)
    stats = {"funnel": {"duplicates_removed_by_ai": 0}, "backlog": {}, "errors_count": 0, "tokens_used": 0,
             "published": {"total": 0, "ukraine_priority": 0, "with_images": 0, "text_only": 0, "sources": {}}}
    main.process_backlog(stats)
    stats['_translate_calls'] = calls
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


# ---------- R-24: денний бюджет 3.6-flash, «розподіл на день»; резерв — з R-25 Gemma і Hydrogen перед 3.8-flash і lite ----------

RESERVE = ["gemma-4-31b-it", "gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.5-flash-lite"]


def test_budget_constants():
    assert main.TRANSLATE_DAILY_BUDGET == 18
    assert main.TRANSLATE_BUDGET_FALLBACK_MODELS == RESERVE
    assert main.RUN_HOURS_LOCAL == (9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 21)


@pytest.mark.parametrize("hour,left", [(9, 10), (13, 6), (18, 1), (19, 1), (21, 0), (23, 0), (7, 11)])
def test_runs_left_today(hour, left):
    now = main.datetime.datetime(2026, 11, 29, hour, 5, tzinfo=main.ZoneInfo("Europe/Warsaw"))
    assert main.runs_left_today(now) == left


@pytest.mark.parametrize("used,after,allowed", [
    (0, 10, 3),    # ранок: квоти досить — до 3 спроб
    (12, 5, 1),    # 18-12=6, лишити 5 на 5 запусків -> 1
    (10, 5, 3),    # 8-5=3
    (11, 5, 2),    # 7-5=2
    (17, 3, 1),    # лишилась 1 — хоча б одна спроба
    (18, 0, 0),    # бюджет вичерпано
    (25, 0, 0),
    (16, 0, 2),    # останній запуск дня: усе, що лишилось, але не більше 3
])
def test_primary_attempts_allowed(used, after, allowed):
    assert main.primary_attempts_allowed(used, after) == allowed


def test_plan_translation_modes(monkeypatch):
    monkeypatch.setattr(main, 'EXHAUSTED_MODELS', set())
    assert main.plan_translation(["gemini-3.6-flash"], 0, 10) == (["gemini-3.6-flash"], (30, 60), 'primary')
    assert main.plan_translation(["gemini-3.6-flash"], 11, 5) == (["gemini-3.6-flash"], (30,), 'primary')
    assert main.plan_translation(["gemini-3.6-flash"], 12, 5) == (["gemini-3.6-flash"], (), 'primary')
    assert main.plan_translation(["gemini-3.6-flash"], 18, 0) == (main.TRANSLATE_BUDGET_FALLBACK_MODELS, (30, 60), 'budget')
    monkeypatch.setattr(main, 'EXHAUSTED_MODELS', {"gemini-3.6-flash"})
    assert main.plan_translation(["gemini-3.6-flash"], 3, 5)[2] == 'quota'


def test_backlog_budget_exhausted_uses_fallback(monkeypatch):
    cur, sent, stats = _run_backlog(monkeypatch, ["<b>Уряд затвердив бюджет</b>\nТекст"],
                                    ["Guvernul a aprobat bugetul pentru anul viitor"], used_today=18)
    assert stats['_translate_calls'] == [(RESERVE, (30, 60))]
    assert stats['translate_fallback'] == 'budget'
    assert stats['translate_budget'] == {"model": "gemini-3.6-flash", "budget": 18, "used": 18}
    q = [s for s, p in cur.executed if s.startswith("SELECT count(*) FROM model_calls WHERE model")]
    assert q and "America/Los_Angeles" in q[0]


def test_backlog_pacing_limits_attempts(monkeypatch):
    cur, sent, stats = _run_backlog(monkeypatch, ["<b>Уряд затвердив бюджет</b>\nТекст"],
                                    ["Guvernul a aprobat bugetul pentru anul viitor"], used_today=12, runs_after=5)
    assert stats['_translate_calls'] == [(["gemini-3.6-flash"], ())]
    assert 'translate_fallback' not in stats


def test_backlog_429_switches_to_fallback_in_same_chunk(monkeypatch):
    calls = []

    def fake_translate(client, prompt, n, models, pauses=None):
        calls.append(list(models))
        if models[0] == "gemini-3.6-flash":
            main.EXHAUSTED_MODELS.add("gemini-3.6-flash")
            raise main.GeminiQuotaExhausted("429")
        main.MODEL_USAGE['translate'] = "gemini-3.8-flash"
        return None, ["<b>Уряд затвердив бюджет</b>\nТекст"][:n]
    cur, sent, stats = _run_backlog(monkeypatch, None, ["Guvernul a aprobat bugetul pentru anul viitor"],
                                    used_today=3, runs_after=5, translate=fake_translate)
    assert calls == [["gemini-3.6-flash"], RESERVE]
    assert len(sent) == 1
    assert stats['translate_fallback'] == 'quota'


def test_budget_counts_current_run_calls(monkeypatch):
    monkeypatch.setattr(main, 'MODEL_CALLS', [{'model': 'gemini-3.6-flash'}, {'model': 'gemini-3.6-flash'},
                                              {'model': 'gemini-3.5-flash-lite'}])
    assert main.run_model_calls_count('gemini-3.6-flash') == 2


def test_report_budget_lines():
    stats = {
        "execution_time": 1, "errors_count": 0, "gemini_retries": 0,
        "funnel": {"scraped_total": 0, "already_seen": 0, "rejected_by_keywords": 0, "duplicates_removed_by_ai": 0},
        "backlog": {"total_size": 0, "sources": {}},
        "published": {"total": 1, "with_images": 1, "text_only": 0, "ukraine_priority": 0, "sources": {}},
        "translate_budget": {"model": "gemini-3.6-flash", "budget": 18, "used": 18},
        "translate_fallback": "budget",
    }
    msg = main.build_analytics_message(stats, None)
    assert "💰 Бюджет 3.6-flash на добу Google: 18 з 18" in msg
    assert "↪️ Переклад на резерві (gemma-4-31b-it → 4-hydrogen → 3.8-flash → 3.5-flash-lite): бюджет за добу вичерпано" in msg


# ---------- R-25: Gemma 4 і Gemini 4 Hydrogen після 3.6-flash, перед lite ----------

CASCADE = ["gemini-3.6-flash", "gemma-4-31b-it", "gemini-4-hydrogen"]
TITLE = "Guvernul a aprobat bugetul pentru anul viitor"
TEXT = "<b>Уряд затвердив бюджет</b>\nТекст"


def test_spare_models_tried_after_primary(sleeps):
    tried = []

    def call(model):
        tried.append(model)
        if model != "gemini-4-hydrogen":
            raise Err503()
        return "ok"
    assert main.run_cascade_cycles("translate", CASCADE, call, (30, 60)) == "ok"
    assert tried == CASCADE
    assert main.MODEL_USAGE['translate'] == "gemini-4-hydrogen"


def test_lite_goes_last_after_failed_runs(monkeypatch):
    monkeypatch.setattr(main, 'TRANSLATE_MODELS', list(CASCADE))
    assert main.choose_translate_models(2) == CASCADE
    assert main.choose_translate_models(3) == CASCADE + ["gemini-3.5-flash-lite"]


def test_budget_follows_primary_when_memory_reorders_cascade(monkeypatch):
    """3.6-flash відкладено «пам'яттю» в кінець: бюджет усе одно рахує 3.6-flash, а не Gemma."""
    reordered = ["gemma-4-31b-it", "gemini-4-hydrogen", "gemini-3.6-flash"]
    cur, sent, stats = _run_backlog(monkeypatch, [TEXT], [TITLE], used_today=18, models=reordered)
    assert stats['_translate_calls'] == [(RESERVE, (30, 60))]  # бюджет вичерпано — 3.6-flash не викликаємо
    assert stats['translate_budget']['model'] == "gemini-3.6-flash"
    params = [p for q, p in cur.executed if q.startswith("SELECT count(*) FROM model_calls WHERE model")]
    assert params == [("gemini-3.6-flash",)]


def test_budget_follows_primary_after_spare_answered(monkeypatch):
    """Частину 1 переклала Gemma — вона перша для частини 2, але бюджет і 429 — за 3.6-flash."""
    calls = []

    def fake_translate(client, prompt, n, models, pauses=None):
        calls.append(list(models))
        main.MODEL_USAGE['translate'] = "gemma-4-31b-it"
        if len(calls) == 1:
            main.EXHAUSTED_MODELS.add("gemini-3.6-flash")  # 429 основної, відповіла Gemma
        return None, [TEXT] * n
    monkeypatch.setattr(main, 'choose_batch_size', lambda runs: 6)
    cur, sent, stats = _run_backlog(monkeypatch, None, [f"{TITLE} {i}" for i in range(6)],
                                    translate=fake_translate, models=list(CASCADE))
    assert calls == [CASCADE, RESERVE]
    assert len(sent) == 6
    assert stats['translate_fallback'] == 'quota'


def test_primary_429_and_spares_503_still_reach_reserve(monkeypatch):
    calls = []

    def fake_translate(client, prompt, n, models, pauses=None):
        calls.append(list(models))
        if len(calls) == 1:
            main.EXHAUSTED_MODELS.add("gemini-3.6-flash")
            raise Err503()
        main.MODEL_USAGE['translate'] = "gemini-3.5-flash-lite"
        return None, [TEXT] * n
    cur, sent, stats = _run_backlog(monkeypatch, None, [TITLE], translate=fake_translate, models=list(CASCADE))
    assert calls == [CASCADE, RESERVE]
    assert len(sent) == 1


def test_503_without_429_leaves_news_in_queue(monkeypatch):
    """Без 429 резерв з lite не вмикається: R-17 діє, як раніше."""
    calls = []

    def fake_translate(client, prompt, n, models, pauses=None):
        calls.append(list(models))
        raise Err503()
    cur, sent, stats = _run_backlog(monkeypatch, None, [TITLE], translate=fake_translate, models=list(CASCADE))
    assert calls == [CASCADE]
    assert sent == []
    assert stats['translation_deferred'] == 1


def _hanging(monkeypatch, tried, seconds=180):
    clock = [1000.0]
    monkeypatch.setattr(main, 'RUN_STARTED', clock[0])
    monkeypatch.setattr(main.time, 'time', lambda: clock[0])
    monkeypatch.setattr(main.time, 'sleep', lambda s: clock.__setitem__(0, clock[0] + s))

    def call(model):
        tried.append(model)
        clock[0] += seconds
        raise Err503()
    return clock, call


def test_hanging_translation_fits_job_timeout(monkeypatch, sleeps):
    """Усі моделі «висять» по 180 с: після 13 хв нових спроб немає, до timeout-minutes: 20 ще є запас."""
    tried = []
    clock, call = _hanging(monkeypatch, tried)
    with pytest.raises(Err503):
        main.run_cascade_cycles("translate", CASCADE, call, (30, 60))
    assert len(tried) < 9
    assert clock[0] - main.RUN_STARTED <= main.RUN_TIME_BUDGET_SECONDS + 180 + 60


def test_time_limit_does_not_touch_filter(monkeypatch, sleeps):
    tried = []
    clock, call = _hanging(monkeypatch, tried)
    clock[0] += main.RUN_TIME_BUDGET_SECONDS + 1
    with pytest.raises(Err503):
        main.run_cascade_cycles("filter", ["a", "b"], call, main.FILTER_CYCLE_PAUSES)
    assert tried == ["a", "b"]  # друга модель викликана попри ліміт; повтору після 503 немає (R-28)
