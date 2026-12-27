"""R-26 / R-27 (15.12.2026): початок тексту опублікованої новини в підказці фільтру, новий каскад фільтра.
Без мережі: Gemini і БД підмінено."""
import json

import pytest
from test_models_translation_check import Err503, sleeps  # noqa: F401
from test_telegram_send import main

FILTER_CASCADE = ["gemma-4-31b-it", "gemini-4-hydrogen", "gemini-3.6-flash", "gemini-3.5-flash-lite"]
GOOD = json.dumps({"keep": [0], "rejected": [], "updates": []})


class Client:
    """answers: {модель: текст відповіді або виняток}; запам'ятовує порядок моделей і промпти."""
    def __init__(self, answers):
        self.answers, self.tried, self.prompts = answers, [], []
        self.models = self

    def generate_content(self, model, contents, config):
        self.tried.append(model)
        self.prompts.append(contents)
        answer = self.answers.get(model, Err503())
        if isinstance(answer, Exception):
            raise answer
        return type('Resp', (), {'text': answer, 'usage_metadata': None})()


@pytest.fixture
def cascade(monkeypatch, sleeps):  # noqa: F811
    monkeypatch.setattr(main, 'FILTER_MODELS', list(FILTER_CASCADE))


def _filter(client, **extra):
    articles = [{"guid": "g0", "title": "Новина", "description": "опис", **extra}]
    return main.deduplicate_news(client, articles, ["історія"], {"tokens_used": 0, "errors_count": 0})


def test_filter_models_tried_in_owner_order(cascade):
    client = Client({"gemini-3.5-flash-lite": GOOD})
    kept, _ = _filter(client)
    assert client.tried == FILTER_CASCADE
    assert [a["guid"] for a in kept] == ["g0"]
    assert main.MODEL_USAGE['filter'] == "gemini-3.5-flash-lite"


@pytest.mark.parametrize("bad", ["Ось результат:", '{"keep": [0', "[0]", '{"rejected": []}', '{"keep": "0"}'])
def test_broken_json_goes_to_next_model(cascade, bad):
    client = Client({"gemma-4-31b-it": bad, "gemini-4-hydrogen": GOOD})
    kept, _ = _filter(client)
    assert client.tried == FILTER_CASCADE[:2]
    assert len(kept) == 1
    assert main.MODEL_CALLS[0]['outcome'] == 'bad_response'


def test_json_in_code_fence_accepted(cascade):
    client = Client({"gemma-4-31b-it": f"```json\n{GOOD}\n```"})
    kept, _ = _filter(client)
    assert client.tried == ["gemma-4-31b-it"]
    assert len(kept) == 1


def test_all_filter_models_down_publishes_nothing(cascade):
    client = Client({})
    assert _filter(client) == (None, {})
    assert client.tried == FILTER_CASCADE


class Cur:
    def __init__(self, rows):
        self.rows = rows

    def execute(self, sql, params=None):
        self.sql = ' '.join(sql.split())

    def fetchall(self):
        return self.rows


def test_hint_has_published_description_and_same_threshold():
    cur = Cur([("g1", "Заголовок", "Початок тексту", 0.8500001), ("g2", "Інша", None, 0.91), ("g3", "Нижче", "x", 0.846)])
    assert main.GREY_ZONE_MIN_SIMILARITY == 0.85
    assert main.find_similar_published(cur, ["g1", "g2", "g3"]) == {
        "g1": {"title": "Заголовок", "description": "Початок тексту", "similarity": 0.85},
        "g2": {"title": "Інша", "description": "", "similarity": 0.91},
    }
    assert "SELECT a.title, a.description, 1 -" in cur.sql


def test_hint_text_reaches_prompt_verbatim(cascade):
    client = Client({"gemma-4-31b-it": GOOD})
    _filter(client, similar_published={"title": "Т", "description": "Президентка підписала укази", "similarity": 0.86})
    prompt = client.prompts[0]
    assert '("title" — її заголовок, "description" — початок її тексту, "similarity" — схожість від 0 до 1)' in prompt
    assert "Президентка підписала укази" in prompt


def test_filter_calls_reduce_translation_budget(monkeypatch):
    """Квота 3.6-flash спільна: спроби фільтра входять у денний бюджет перекладу."""
    monkeypatch.setattr(main, 'MODEL_CALLS', [{'task': 'filter', 'model': 'gemini-3.6-flash'},
                                              {'task': 'translate', 'model': 'gemini-3.6-flash'}])
    assert main.run_model_calls_count(main.TRANSLATE_PRIMARY_MODEL) == 2


def test_hanging_filter_and_translation_fit_job_timeout(monkeypatch, sleeps):  # noqa: F811
    """Найгірший випадок: усі моделі фільтра «висять» по 90 с, потім переклад по 180 с — менше ніж 20 хв job."""
    clock = [0.0]
    monkeypatch.setattr(main, 'RUN_STARTED', 0.0)
    monkeypatch.setattr(main.time, 'time', lambda: clock[0])
    monkeypatch.setattr(main.time, 'sleep', lambda s: clock.__setitem__(0, clock[0] + s))

    def hang(seconds):
        def call(model):
            clock[0] += seconds
            raise Err503()
        return call
    clock[0] = 60  # збір RSS
    with pytest.raises(Err503):
        main.run_cascade_cycles("filter", FILTER_CASCADE, hang(main.FILTER_TIMEOUT_MS / 1000), main.FILTER_CYCLE_PAUSES)
    with pytest.raises(Err503):
        main.run_cascade_cycles("translate", list(main.TRANSLATE_MODELS), hang(180), main.TRANSLATE_CYCLE_PAUSES)
    assert clock[0] < 18 * 60


def test_off_topic_category_has_no_local_news_wording(cascade):
    """R-30 (27.12.2026): у поясненні категорії «Не за тематикою» — лише посилання на КРОК 5."""
    client = Client({"gemma-4-31b-it": GOOD})
    _filter(client)
    prompt = client.prompts[0]
    assert '"Не за тематикою" — не належить до жодної з чотирьох категорій КРОКУ 5,\n' in prompt
    assert "дрібна місцева подія" not in prompt
    assert "анонс тощо" not in prompt
