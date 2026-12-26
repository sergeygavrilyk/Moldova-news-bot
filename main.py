import datetime
from zoneinfo import ZoneInfo
import feedparser
import logging
import requests
import os
import time
import calendar
import json
import re
import html as html_lib
import random
import sys
import psycopg2
from urllib.parse import urlparse, urljoin
from dotenv import load_dotenv
from google import genai
from google.genai import types
import cloudscraper
from tenacity import retry, stop_after_attempt, wait_exponential, retry_if_exception_type
from typing import Literal
from pydantic import BaseModel, Field
import blacklist

# D-04: фіксований перелік причин відхилення (відповідає крокам промпту фільтра)
REJECTION_CATEGORIES = ("Дублікат", "Вже публікувалось", "Спорт", "Реклама", "Світовий шум", "Не за тематикою")
NO_REASON = "Без причини"  # модель не повернула новину ні в keep, ні в rejected

class RejectedItem(BaseModel):
    id: int
    entities_found: list[str] = Field(description="3-5 ключових фігурантів, компаній, цифр або локацій")
    reason: Literal["Дублікат", "Вже публікувалось", "Спорт", "Реклама", "Світовий шум", "Не за тематикою"]
    detail: str = Field(description="коротке пояснення українською, до 12 слів")

class NewsFilterResponse(BaseModel):
    keep: list[int]
    rejected: list[RejectedItem]
    updates: list[int] = Field(description="ID з keep, які є кардинальною розв'язкою події з HISTORY; [] якщо таких немає")

feedparser.USER_AGENT = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'

# ================= 1. НАЛАШТУВАННЯ =================
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S'
)

load_dotenv()

TELEGRAM_BOT_TOKEN = os.getenv('TELEGRAM_BOT_TOKEN')
TELEGRAM_CHANNEL_ID = os.getenv('TELEGRAM_CHANNEL_ID')
GEMINI_API_KEY = os.getenv('GEMINI_API_KEY')
ADMIN_CHAT_ID = os.getenv('ADMIN_CHAT_ID') 
# T-11: тестовий запуск — увесь цикл, але БД лише на читання, а пости йдуть в адмін-чат з позначкою «ТЕСТ»
DRY_RUN = os.getenv('DRY_RUN', '').strip().lower() in ('1', 'true', 'yes')
DRY_RUN_NEW_ARTICLES = []  # нові статті з RSS у тестовому запуску (у БД не записуються)
DATABASE_URL = os.getenv('DATABASE_URL')


MAX_AGE_SECONDS = 43200 # 12 годин
BATCH_SIZE = 3
# Надолуження (R-17, 05.11.2026, рішення власника): за кожен попередній запуск поспіль, що нічого не опублікував
# через збій (published_total = 0 і errors_count > 0 у run_analytics), партія більша на BATCH_SIZE; стеля MAX_BATCH_SIZE.
# Накопичені новини лишаються 'pending' і щоразу заново проходять фільтр Gemini (дублі, історія).
MAX_BATCH_SIZE = 12
# Переклад частинами: один запит до Gemini на TRANSLATE_CHUNK_SIZE новин (довгий запит частіше падає / плутає '|||').
TRANSLATE_CHUNK_SIZE = 3
# Резерв lite для перекладу (R-17): вмикається, лише якщо стільки останніх запусків поспіль переклад не вдався
# (503 / таймаут / квота — за таблицею model_calls).
LITE_FALLBACK_AFTER_FAILED_RUNS = 3
TRANSLATE_FALLBACK_MODEL = os.getenv('GEMINI_TRANSLATE_FALLBACK_MODEL') or "gemini-3.5-flash-lite"
# Після стількох секунд від старту запуску нові частини перекладу і нові пости не беремо (job: timeout-minutes 20; D-30)
RUN_TIME_BUDGET_SECONDS = 13 * 60
RUN_STARTED = time.time()
# Таймаут 180 с на запит: модель, що «зависла», не блокує запуск — каскад перейде до наступної
client = genai.Client(api_key=GEMINI_API_KEY, http_options=types.HttpOptions(timeout=180_000))

# --- МОДЕЛІ GEMINI (каскад: перша доступна модель зі списку) ---
# На безкоштовному тарифі у кожної моделі своя денна квота
# (flash-моделі ~20 запитів/добу, lite-моделі ~500), тому використовуємо їх по черзі.
# Змінити без правки коду: GitHub -> Settings -> Secrets and variables -> Actions -> Variables
# (GEMINI_FILTER_MODELS / GEMINI_TRANSLATE_MODELS, назви через кому).
# Перевірено 30.10.2026 (workflow "Check Gemini models"): gemini-2.5-flash / 2.5-flash-lite — 404 для нових ключів,
# gemini-3.8-flash — періодично 503 (перевантаження).
# Знято з обігу 08.10.2026 (docs/deprecations): gemini-3.5-flash -> переадресація на 3.6-flash,
# gemini-3.7-flash -> на 3.8-flash — НЕ використовувати (фактично витрачають квоту інших моделей).
# Фільтр до 15.12.2026: lite-моделі. gemini-3-flash-preview прибрано 28.11.2026 (рішення власника, R-23): за model_calls
# 16–28.11 відповідала лише в 10 % спроб, кожна відмова 504 тримала запуск ~90 с.
# gemini-3.1-flash-lite: відключення не раніше 07.05.2027.
# Переклад (R-16, 04.11.2026): 3.6-flash першою — за model_calls 30.10–04.11 вона відповідала в 64 % спроб,
# 3.8-flash — лише в 23 % (решта 503/504 з очікуванням ~1 хв); квота жодного разу не вичерпувалась.
# Переклад БЕЗ lite (05.11.2026, рішення власника): 3.5-flash-lite перекладає погано («держзраку» 03.11,
# «Дорин Жунгиету» 30.10). Якщо обидві flash-моделі недоступні — партія лишається 'pending' до наступного
# запуску (надолуження +3). Lite — лише аварійний резерв: LITE_FALLBACK_AFTER_FAILED_RUNS невдалих запусків поспіль.
# Переклад лише 3.6-flash, до 3 спроб (28.11.2026, рішення власника, R-23): за model_calls з 09.11 повтор
# 3.6-flash урятував переклад у 21 запуску, а 3.8-flash — у 6; 3.8-flash 23–28.11 відповіла 1 раз з 33.
# Фільтр (15.12.2026, рішення власника, R-27): Gemma 4 31B -> Gemini 4 Hydrogen -> 3.6-flash -> 3.5-flash-lite
# (було 3.5-flash-lite -> 3.1-flash-lite). Квоти Hydrogen і 3.6-flash (по 20 на добу) спільні з перекладом:
# model_calls_today рахує спроби моделі в обох задачах, тож фільтр зменшує і денний бюджет перекладу (R-24).
DEFAULT_FILTER_MODELS = "gemma-4-31b-it,gemini-4-hydrogen,gemini-3.6-flash,gemini-3.5-flash-lite"
# Запасні моделі перекладу після 3.6-flash, перед lite (15.12.2026, рішення власника, R-25): Gemma 4 31B і
# Gemini 4 Hydrogen — у кожної своя денна квота. У хорватському боті 12–15.12 вони відповіли 9 з 28 і 10 з 19 разів.
DEFAULT_TRANSLATE_MODELS = "gemini-3.6-flash,gemma-4-31b-it,gemini-4-hydrogen"

def parse_models(env_name, default):
    raw = os.getenv(env_name) or default
    return [m.strip() for m in raw.split(',') if m.strip()]

FILTER_MODELS = parse_models('GEMINI_FILTER_MODELS', DEFAULT_FILTER_MODELS)
TRANSLATE_MODELS = parse_models('GEMINI_TRANSLATE_MODELS', DEFAULT_TRANSLATE_MODELS)
# Основна модель перекладу — саме її спроби рахує денний бюджет (R-24). Окрема константа, бо порядок каскаду
# змінюється в запуску: «пам'ять» (apply_model_memory) і модель, що відповіла, стає першою для наступних частин.
TRANSLATE_PRIMARY_MODEL = TRANSLATE_MODELS[0]

# Повтори каскаду (R-23, 28.11.2026, рішення власника): якщо всі моделі відмовили не через квоту — пауза
# і ще один цикл. Скільки пауз — стільки повторів: фільтр 2 цикли (пауза 30 с), переклад 3 спроби (30 с, 60 с).
# Було (D-26, PR #20): 2 цикли з паузою ~5 с (фільтр) / ~15 с (переклад) + 5 с після кожної моделі.
# 503 «high demand» — короткі хвилі перевантаження, тож повтор через паузу має більше шансів.
FILTER_CYCLE_PAUSES = (30,)
TRANSLATE_CYCLE_PAUSES = (30, 60)
# Чи повторювати в наступному циклі модель, яка не відповіла (503 / 504 / таймаут). Фільтр — ні (15.12.2026,
# рішення власника, R-28; як у хорватському боті — його R-19): кожен повтор коштує запит денної квоти. Другий цикл
# фільтра лишається для інших збоїв (зіпсований JSON, обрив з'єднання). Переклад — без змін (R-23, R-24).
RETRY_AFTER_503 = {"filter": False, "translate": True}

# Денний бюджет основної моделі перекладу (R-24, 28.11.2026, рішення власника). Безкоштовний тариф: у кожної
# flash-моделі 20 запитів на добу Google (скидається опівночі за тихоокеанським часом = 09:00 Europe/Warsaw),
# і відмови 503/504 теж рахуються (AI Studio 28.11 = model_calls: 3.6-flash 14, 3.8-flash 7). Тому:
# - коли за добу Google у TRANSLATE_PRIMARY_MODEL (3.6-flash) уже TRANSLATE_DAILY_BUDGET спроб (2 — запас на тестові
#   запуски й перевірки, яких немає в model_calls) або вона відповіла 429 — переклад іде на
#   TRANSLATE_BUDGET_FALLBACK_MODELS: Gemma 4 і Gemini 4 Hydrogen (R-25), 3.8-flash (свої 20 на добу),
#   потім 3.5-flash-lite (500 на добу);
# - «розподіл на день»: у частині перекладу до 3 спроб основної моделі, але так, щоб на кожен наступний запуск
#   цього дня лишилось хоча б по 1 спробі (години запусків — RUN_HOURS_LOCAL, як у cron-job.org).
TRANSLATE_DAILY_BUDGET = 18
TRANSLATE_BUDGET_FALLBACK_MODELS = ["gemma-4-31b-it", "gemini-4-hydrogen", "gemini-3.8-flash", TRANSLATE_FALLBACK_MODEL]
# Розклад cron-job.org «0 9-18,21 * * *» за часом власника. Змінили розклад — оновіть цей список (RUNBOOK §3).
RUN_HOURS_LOCAL = (9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 21)
RUN_SCHEDULE_TZ = "Europe/Warsaw"
# D-23: таймаут одного запиту фільтра. Основна модель фільтра часто «висить» ~180 с і віддає 504;
# вдалі відповіді — у 10 з 11 випадків до 80 с (дані model_calls 30.10–03.11). Переклад — 180 с (клієнт).
FILTER_TIMEOUT_MS = 90_000

EXHAUSTED_MODELS = set()  # моделі, чия квота вичерпана в цьому запуску — більше не смикаємо
MODEL_USAGE = {"filter": None, "translate": None, "failed_attempts": 0}
# ===================================================

def translate_time_is_up(task):
    """Переклад: після RUN_TIME_BUDGET_SECONDS нових спроб не починаємо (R-25). З трьома моделями і 3 циклами
    «зависання» по 180 с інакше перевищили б timeout-minutes: 20 — GitHub убив би запуск без звіту (D-30)."""
    return task == "translate" and time.time() - RUN_STARTED > RUN_TIME_BUDGET_SECONDS

class GeminiQuotaExhausted(Exception):
    """Усі моделі каскаду вичерпали квоту — повторювати в цьому запуску марно."""

def is_quota_error(error):
    return getattr(error, 'code', None) == 429 or 'RESOURCE_EXHAUSTED' in str(error)

# Статистика викликів моделей (T-22): кожна спроба -> рядок у таблиці model_calls наприкінці запуску
MODEL_CALLS = []

def classify_model_error(error):
    """Тип збою моделі для статистики: quota | unavailable | timeout | bad_response | error."""
    code = getattr(error, 'code', None)
    text = str(error)
    if code == 429 or 'RESOURCE_EXHAUSTED' in text:
        return 'quota', code or 429
    if code in (500, 502, 503, 504) or 'UNAVAILABLE' in text or 'overloaded' in text.lower() or 'high demand' in text.lower():
        return 'unavailable', code or 503
    if 'timeout' in type(error).__name__.lower() or 'timed out' in text.lower() or 'timeout' in text.lower():
        return 'timeout', None
    if isinstance(error, ValueError):  # порожня відповідь, неправильна кількість текстів тощо
        return 'bad_response', None
    return 'error', code if isinstance(code, int) else None

def record_model_call(task, model, outcome, started, http_code=None, error=None):
    MODEL_CALLS.append({
        'task': task, 'model': model, 'outcome': outcome, 'http_code': http_code,
        'latency_ms': int((time.time() - started) * 1000),
        'error': _mask_token(error)[:300] if error is not None else None,
    })

def model_calls_summary():
    """Коротко для звіту адміну: «3.8-flash ✅ | 3.6-flash 503×2»."""
    marks = {'ok': '✅', 'quota': '⛽', 'unavailable': '503', 'timeout': '⏱', 'bad_response': '⚠️', 'error': '❌'}
    counts = {}
    for c in MODEL_CALLS:
        key = (c['task'], c['model'].replace('gemini-', ''), c['outcome'])
        counts[key] = counts.get(key, 0) + 1
    parts = []
    for (task, model, outcome), n in counts.items():
        mark = marks.get(outcome, outcome)
        parts.append(f"{model} {mark}" + (f"×{n}" if n > 1 else ""))
    return ' | '.join(parts)

def run_model_cascade(task, models, call):
    """Пробує моделі по черзі. Квота вичерпана (429) -> модель пропускається до кінця запуску
    і одразу береться наступна; інша помилка -> пауза 5 с і наступна модель (після останньої моделі
    паузи немає — далі пауза між циклами в run_cascade_cycles)."""
    available = [m for m in models if m not in EXHAUSTED_MODELS]
    if not available:
        raise GeminiQuotaExhausted(f"{task}: квоту вичерпано для всіх моделей ({', '.join(models)})")

    last_error = None
    for pos, model in enumerate(available):
        if last_error is not None and translate_time_is_up(task):
            logging.warning(f"⏱ {task}: запуск триває понад {RUN_TIME_BUDGET_SECONDS // 60} хв — решту моделей не пробуємо")
            raise last_error
        started = time.time()
        try:
            result = call(model)
            record_model_call(task, model, 'ok', started)
            MODEL_USAGE[task] = model
            logging.info(f"🤖 {task}: відповіла модель {model}")
            return result
        except Exception as e:
            last_error = e
            outcome, http_code = classify_model_error(e)
            record_model_call(task, model, outcome, started, http_code, e)
            MODEL_USAGE["failed_attempts"] += 1
            if is_quota_error(e):
                EXHAUSTED_MODELS.add(model)
                logging.warning(f"⛽ {task}: квоту моделі {model} вичерпано — переходимо до наступної")
            else:
                logging.warning(f"⚠️ {task}: модель {model} недоступна ({e}). Перемикаємось...")
                if pos < len(available) - 1:
                    time.sleep(5)

    if all(m in EXHAUSTED_MODELS for m in available):
        raise GeminiQuotaExhausted(f"{task}: квоту вичерпано для всіх моделей ({', '.join(models)})")
    # Інша помилка — її підхопить run_cascade_cycles і повторить каскад після паузи
    raise last_error

def run_cascade_cycles(task, models, call, pauses):
    """Каскад моделей, повторений після кожної паузи з pauses (секунди): len(pauses) + 1 циклів.
    Квота вичерпана для всіх моделей -> одразу здаємося (повтори в цьому запуску не допоможуть).
    RETRY_AFTER_503[task] = False -> модель, що не відповіла (503 / 504 / таймаут), у наступний цикл не йде;
    якщо таких моделей — увесь каскад, здаємося одразу, без паузи (R-28)."""
    for cycle in range(len(pauses) + 1):
        calls_before = len(MODEL_CALLS)
        try:
            return run_model_cascade(task, models, call)
        except GeminiQuotaExhausted:
            raise
        except Exception as e:
            if cycle >= len(pauses) or translate_time_is_up(task):
                raise
            if not RETRY_AFTER_503[task]:
                silent = {c['model'] for c in MODEL_CALLS[calls_before:] if c['outcome'] in MODEL_FAILURE_OUTCOMES}
                models = [m for m in models if m not in silent and m not in EXHAUSTED_MODELS]
                if not models:
                    raise
            logging.warning(f"🔁 {task}: усі моделі відмовили ({type(e).__name__}) — пауза {pauses[cycle]} с і ще одна спроба")
            time.sleep(pauses[cycle])

# «Пам'ять» про недоступні моделі (I-07, як у хорватському боті — його T-21/R-19): модель, яка в останніх
# MODEL_DEMOTE_AFTER_RUNS запусках, де її пробували (за MODEL_MEMORY_LOOKBACK_HOURS), не відповіла жодного разу
# (503 / таймаут / квота), іде в кінець каскаду, доки з її останньої спроби не мине MODEL_PROBE_INTERVAL_SECONDS, —
# тоді одна пробна спроба на звичному місці. Запуски, де модель не пробували (відповіла попередня), серію не
# переривають. Дані — таблиця model_calls (рядки одного запуску мають однаковий created_at). Каскад не коротшає.
MODEL_DEMOTE_AFTER_RUNS = 2
MODEL_MEMORY_LOOKBACK_HOURS = 24
# «Раз на 3 години»: остання спроба о 09:01 → відкладена о 10:01 і 11:01, пробна спроба о 12:01.
# Мінус 10 хв — запас на «плаваючий» старт запусків (cron-job.org + черга GitHub Actions).
MODEL_PROBE_INTERVAL_SECONDS = 3 * 60 * 60 - 10 * 60
MODEL_FAILURE_OUTCOMES = {'unavailable', 'timeout', 'quota'}

def demoted_models(rows, task, now):
    """rows: (created_at, task, model, outcome) з model_calls; now — naive UTC datetime.
    Повертає моделі, які треба відкласти в кінець каскаду для цієї задачі."""
    runs = {}
    for created_at, row_task, model, outcome in rows:
        if row_task != task or not model or created_at is None:
            continue
        if (now - created_at).total_seconds() > MODEL_MEMORY_LOOKBACK_HOURS * 3600:
            continue
        runs.setdefault((created_at, model), set()).add(outcome)
    per_model = {}
    for (created_at, model), seen in sorted(runs.items()):
        per_model.setdefault(model, []).append((created_at, 'ok' not in seen and bool(seen & MODEL_FAILURE_OUTCOMES)))
    demoted = set()
    for model, tried in per_model.items():
        last = tried[-MODEL_DEMOTE_AFTER_RUNS:]
        if (len(last) == MODEL_DEMOTE_AFTER_RUNS and all(failed for _, failed in last)
                and (now - last[-1][0]).total_seconds() < MODEL_PROBE_INTERVAL_SECONDS):
            demoted.add(model)
    return demoted

def reorder_cascade(cascade, demoted):
    """Відкладені моделі — в кінець (у початковому порядку); каскад не коротшає."""
    return [m for m in cascade if m not in demoted] + [m for m in cascade if m in demoted]

def load_model_memory_rows():
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT created_at, task, model, outcome FROM model_calls "
            "WHERE created_at > NOW() - make_interval(hours => %s)", (MODEL_MEMORY_LOOKBACK_HOURS,))
        rows = cursor.fetchall() or []
        cursor.close()
        return rows
    finally:
        conn.close()

def apply_model_memory(stats, rows, now=None):
    global FILTER_MODELS, TRANSLATE_MODELS
    now = now or datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)
    demoted_all = []
    for task, cascade in (("filter", FILTER_MODELS), ("translate", TRANSLATE_MODELS)):
        demoted = demoted_models(rows, task, now) & set(cascade)
        if not demoted:
            continue
        reordered = reorder_cascade(cascade, demoted)
        if task == "filter":
            FILTER_MODELS = reordered
        else:
            TRANSLATE_MODELS = reordered
        demoted_all += [f"{task}: {m}" for m in cascade if m in demoted]
        logging.warning(f"⏬ {task}: моделі {', '.join(sorted(demoted))} відкладено в кінець каскаду: {', '.join(reordered)}")
    if stats is not None:
        stats["demoted_models"] = demoted_all

class _ReadOnlyCursor:
    """DRY_RUN: SELECT виконується по-справжньому, INSERT/UPDATE/DELETE/DDL — лише пишуться в лог."""
    _WRITE = ('INSERT', 'UPDATE', 'DELETE', 'ALTER', 'CREATE', 'DROP', 'TRUNCATE', 'VACUUM')

    def __init__(self, cursor):
        self._cursor, self._skipped = cursor, False

    def execute(self, sql, params=None):
        first = sql.lstrip().split(None, 1)[0].upper() if sql.strip() else ''
        if first in self._WRITE:
            self._skipped = True
            logging.debug(f"🧪 DRY_RUN: пропущено запис у БД: {' '.join(sql.split())[:80]}")
            return None
        self._skipped = False
        return self._cursor.execute(sql, params)

    def fetchall(self):
        return [] if self._skipped else self._cursor.fetchall()

    def fetchone(self):
        return None if self._skipped else self._cursor.fetchone()

    def close(self):
        self._cursor.close()

class _ReadOnlyConnection:
    def __init__(self, conn):
        self._conn = conn

    def cursor(self):
        return _ReadOnlyCursor(self._conn.cursor())

    def commit(self):
        pass  # у тестовому запуску нічого не зберігаємо

    def rollback(self):
        self._conn.rollback()

    def close(self):
        self._conn.rollback()
        self._conn.close()

def get_db_connection(read_only=False):
    conn = psycopg2.connect(DATABASE_URL)
    return _ReadOnlyConnection(conn) if (DRY_RUN or read_only) else conn

# Токени за календарні періоди за часом власника: день — з 00:00, тиждень — з понеділка, місяць — з 1-го числа.
# run_analytics.timestamp — UTC без часового поясу.
TOKENS_REPORT_TZ = "Europe/Zagreb"
TOKENS_PERIODS_SQL = """
    WITH b AS (SELECT (NOW() AT TIME ZONE %(tz)s) AS local_now)
    SELECT
        COALESCE(SUM(tokens_used) FILTER (WHERE (timestamp AT TIME ZONE 'UTC' AT TIME ZONE %(tz)s) >= date_trunc('day', b.local_now)), 0),
        COALESCE(SUM(tokens_used) FILTER (WHERE (timestamp AT TIME ZONE 'UTC' AT TIME ZONE %(tz)s) >= date_trunc('week', b.local_now)), 0),
        COALESCE(SUM(tokens_used) FILTER (WHERE (timestamp AT TIME ZONE 'UTC' AT TIME ZONE %(tz)s) >= date_trunc('month', b.local_now)), 0)
    FROM run_analytics, b
    WHERE timestamp >= NOW() - INTERVAL '32 days'
"""

def _breakdown(counts):
    """« (Спорт 3, Дублікат 1)» — за спаданням, однакові — за назвою."""
    if not counts:
        return ""
    parts = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    return " (" + ", ".join(f"{k} {v}" for k, v in parts) + ")"

def build_analytics_message(stats, tokens):
    """Звіт після запуску — у форматі хорватського бота (запит власника 08.11) + рядки, яких у хорватському немає."""
    esc = lambda v: html_lib.escape(str(v), quote=False)
    funnel, backlog, published = stats['funnel'], stats['backlog'], stats['published']
    scraped_src = ", ".join(f"{k}: {v}" for k, v in funnel.get('scraped_by_source', {}).items()) or "Немає"
    backlog_src = ", ".join(f"{k}: {v}" for k, v in backlog['sources'].items()) or "Порожньо"
    pub_src = ", ".join(f"{k}: {v}" for k, v in published['sources'].items()) or "Немає"
    models_str = f"фільтр — {(MODEL_USAGE['filter'] or '—').replace('gemini-', '')} | переклад — {(MODEL_USAGE['translate'] or '—').replace('gemini-', '')}"

    seen_parts = []
    if funnel.get('already_rejected'):
        seen_parts.append(f"з них відхилені фільтром раніше: {funnel['already_rejected']}")
    if funnel.get('semantic_duplicates'):
        seen_parts.append(f"смислові дублі: {funnel['semantic_duplicates']}")
    seen_str = f" ({', '.join(seen_parts)})" if seen_parts else ""

    lines = []
    if DRY_RUN:
        lines += ["🧪 <b>ТЕСТОВИЙ ЗАПУСК (DRY_RUN)</b> — нічого не опубліковано й не записано в БД", ""]
    lines += [
        "📊 <b>Звіт Moldova News Bot</b>",
        "",
        f"⏱ Час виконання: {stats['execution_time']} сек",
        f"⚠️ Помилок: {stats['errors_count']} | Повторних спроб Gemini: {stats['gemini_retries']}",
        "",
        "🔍 <b>Воронка:</b>",
        f"▪️ Переглянуто RSS-записів: {funnel['scraped_total']}",
        f"▪️ За джерелами: {esc(scraped_src)}",
    ]
    if stats.get('failed_sources'):
        lines.append(f"🔴 Недоступні джерела: {esc(', '.join(stats['failed_sources']))}")
    lines += [
        f"▪️ Уже відомі/застарілі: {funnel['already_seen']}{seen_str}",
        f"▪️ Відсіяно кодом: {funnel['rejected_by_keywords']}{esc(_breakdown(funnel.get('rejected_by_rule')))}",
        f"▪️ Відхилено Gemini: {funnel['duplicates_removed_by_ai']}{esc(_breakdown(funnel.get('rejected_reasons')))}",
    ]
    if funnel.get('left_pending_by_filter'):
        lines.append(f"▪️ Фільтр не повернув (лишились у черзі): {funnel['left_pending_by_filter']}")
    lines.append("")
    details = rejection_details_block(funnel.get('rejected_details', []))
    lines += (details.split("\n") if details else ["❌ <b>Причини відхилення:</b>", "Немає деталей"])
    if stats.get('blacklisted'):
        lines += ["", "⛔ <b>Чорний список (джерело новини — російське ЗМІ):</b>"]
        lines += [f"• {esc(_short(b['title'], 70))} → {esc(b['outlet'])} ({esc(b['source'])})" for b in stats['blacklisted']]
    if stats.get('blacklist_unchecked'):
        lines += ["", f"⚠️ Чорний список: сторінку статті не вдалося перевірити — {stats['blacklist_unchecked']} (перевірено лише уривок з RSS)"]
    lines += [
        "",
        f"📥 <b>Беклог: {backlog['total_size']}</b>",
        f"▪️ {esc(backlog_src)}",
        "",
        f"✅ <b>{'Підготовлено (тест, не опубліковано)' if DRY_RUN else 'Опубліковано'}: {published['total']}</b>",
        f"▪️ Із фото: {published['with_images']} (з них зі сторінки статті: {published.get('og_images_found', 0)}) | Текстом: {published['text_only']}",
        f"▪️ Український пріоритет: {published['ukraine_priority']}",
        f"▪️ Джерела: {esc(pub_src)}",
    ]
    if stats.get('batch_size', BATCH_SIZE) > BATCH_SIZE:
        lines.append(f"⏩ Надолуження: партія {stats['batch_size']} новин (попередні запуски нічого не опублікували)")
    if stats.get('lite_fallback'):
        lines.append(f"🆘 Резерв {TRANSLATE_FALLBACK_MODEL} для перекладу: {LITE_FALLBACK_AFTER_FAILED_RUNS} запуски поспіль без перекладу")
    if stats.get('translation_deferred'):
        lines.append(f"⏸ Переклад відкладено: {stats['translation_deferred']} новин лишились у черзі (моделі перекладу недоступні)")
    if stats.get('untranslated'):
        lines.append(f"🈳 Переклад не прийнято (заголовок не перекладено), новини лишились у черзі: {len(stats['untranslated'])}")
        for u in stats['untranslated']:
            lines.append(f"• {esc(_short(u['title'], 70))} → {esc(u['reason'])} ({esc((u.get('model') or '—').replace('gemini-', ''))})")
    if published.get('uncertain'):
        lines.append(f"❓ Telegram не підтвердив відправку: {published['uncertain']} (пост міг вийти — перевірте канал; повторно не надсилались)")
    if stats.get('send_deferred'):
        lines.append(f"⏱ Ліміт часу запуску: {stats['send_deferred']} перекладених новин не надіслано, лишились у черзі")
    lines += ["", f"🤖 <b>Моделі:</b> {esc(models_str)}"]
    if stats.get('translate_budget'):
        tb = stats['translate_budget']
        lines.append(f"💰 Бюджет {esc(tb['model'].replace('gemini-', ''))} на добу Google: {tb['used']} з {tb['budget']}")
    if stats.get('translate_fallback'):
        why = "бюджет за добу вичерпано" if stats['translate_fallback'] == 'budget' else "ліміт Google (429)"
        chain = " → ".join(m.replace('gemini-', '') for m in TRANSLATE_BUDGET_FALLBACK_MODELS)
        lines.append(f"↪️ Переклад на резерві ({esc(chain)}): {why}")
    if EXHAUSTED_MODELS:
        lines.append(f"⛽ Квоту вичерпано: {esc(', '.join(sorted(EXHAUSTED_MODELS)))}")
    if MODEL_CALLS:
        lines.append(f"🧾 Спроби: {esc(model_calls_summary())}")
    if stats.get('demoted_models'):
        lines.append(
            f"⏬ Відкладено в кінець каскаду (не відповідали {MODEL_DEMOTE_AFTER_RUNS} запуски поспіль; пробна спроба — раз на 3 год): "
            f"{esc(', '.join(stats['demoted_models']))}")
    if tokens is not None:
        day, week, month = tokens
        lines += ["", f"🪙 Токени (сьогодні / тиждень / місяць): {int(day):,} / {int(week):,} / {int(month):,}"]
    return "\n".join(lines)

def send_analytics_to_admin(stats):
    if not ADMIN_CHAT_ID: return
    tokens = None
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute(TOKENS_PERIODS_SQL, {"tz": TOKENS_REPORT_TZ})
        tokens = cursor.fetchone()
        cursor.close()
        conn.close()
    except Exception as e:
        logging.error(f"Помилка підрахунку токенів для звіту: {e}")
    try:
        message = build_analytics_message(stats, tokens)
        # Telegram приймає до 4096 символів: довгий звіт ділимо по рядках на кілька повідомлень
        for chunk in split_message_lines(message):
            send_admin_html(chunk)
    except Exception as e:
        logging.error(f"Помилка відправки статистики в Telegram: {e}")

# D-01: після SOURCE_ERROR_LIMIT помилок поспіль джерело переходить у 'error' і опитується
# лише раз на SOURCE_RETRY_HOURS год; щойно стрічка запрацює — автоматично повертається в 'ok'.
# Статус 'disabled' (вимкнено вручну) бот не чіпає.
SOURCE_ERROR_LIMIT = 3
SOURCE_RETRY_HOURS = 6

def rejection_details_block(details):
    """Звіт адміну: кожна відхилена новина — заголовок → категорія (пояснення моделі) | сутності."""
    if not details:
        return ""
    esc = lambda v: html_lib.escape(str(v or ''), quote=False)
    lines = ["❌ <b>Причини відхилення:</b>"]
    for d in details:
        line = f"• {esc(_short(d.get('title'), 70))} → {esc(d.get('reason'))}"
        if d.get('detail'):
            line += f" ({esc(_short(d['detail'], 120))})"
        if d.get('entities'):
            line += f" | Сутності: {esc(_short(', '.join(d['entities'][:5]), 120))}"
        lines.append(line)
    return "\n".join(lines)

def split_message_lines(text, limit=4000):
    """Ділить текст на частини ≤ limit символів по межах рядків (теги не розриваються, якщо кожен рядок їх закриває)."""
    chunks, current = [], ""
    for line in text.split("\n"):
        while len(line) > limit:  # надто довгий рядок — ріжемо як є
            if current:
                chunks.append(current); current = ""
            chunks.append(line[:limit]); line = line[limit:]
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > limit:
            chunks.append(current); current = line
        else:
            current = candidate
    if current.strip():
        chunks.append(current)
    return chunks

def get_active_sources():
    """Джерела для опитування: усі 'ok' + 'error', з останньої спроби яких минуло SOURCE_RETRY_HOURS год."""
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT id, name, url, status FROM sources WHERE status = 'ok' "
            "OR (status = 'error' AND (last_checked IS NULL OR last_checked < NOW() - make_interval(hours => %s))) "
            "ORDER BY id",
            (SOURCE_RETRY_HOURS,)
        )
        sources = cursor.fetchall()
        cursor.close()
        conn.close()
        return sources
    except Exception as e:
        logging.error(f"Помилка читання PostgreSQL: {e}")
        return []

def notify_source_status(source_name, became_ok, error_text=None, error_count=None):
    """D-01: сповіщення адміну, коли джерело вимикається через помилки або знову запрацювало.
    У тестовому запуску статуси в БД не змінюються, тож і сповіщень немає."""
    esc = lambda v: html_lib.escape(str(v or ''), quote=False)
    if became_ok:
        msg = f"✅ <b>Джерело знову працює:</b> {esc(source_name)}\nПовернуто в роботу автоматично."
    else:
        msg = (f"🔴 <b>Джерело вимкнено:</b> {esc(source_name)}\n"
               f"{error_count} помилок поспіль. Остання: <code>{esc(_short(_mask_token(error_text), 300))}</code>\n"
               f"Бот пробуватиме його раз на {SOURCE_RETRY_HOURS} год і сам поверне, коли стрічка запрацює.")
    logging.warning(html_to_plain(msg))
    if not DRY_RUN:
        send_admin_html(msg)

def clean_description(raw, max_len=1500):
    """Опис з RSS без HTML-розмітки й зайвих пробілів (D-15): менше токенів, чистіші ембединги."""
    text = re.sub(r'<[^>]+>', ' ', raw or '')
    text = html_lib.unescape(text)
    text = re.sub(r'\s+', ' ', text).strip()
    return text[:max_len]

UNSUPPORTED_IMAGE_FORMATS = ('.webp', '.avif', '.svg')  # Telegram їх не приймає як фото

def extract_image_urls(entry):
    unsupported_formats = UNSUPPORTED_IMAGE_FORMATS
    urls = []
    if 'media_content' in entry:
        for media in entry.media_content:
            url = media.get('url')
            if url and not url.lower().endswith(unsupported_formats) and url not in urls: 
                urls.append(url)
    if 'enclosures' in entry:
        for enc in entry.enclosures:
            if enc.get('type', '').startswith('image/'):
                url = enc.get('href')
                if url and not url.lower().endswith(unsupported_formats) and url not in urls: 
                    urls.append(url)
    return urls[:10]

# --- Фото зі сторінки статті (og:image), якщо в RSS картинки немає ---
_OG_META_RE = re.compile(r'<meta\b[^>]*?\b(?:property|name)\s*=\s*["\'](?:og:image|og:image:url|twitter:image)["\'][^>]*>', re.I)
_CONTENT_RE = re.compile(r'\bcontent\s*=\s*["\']([^"\']+)["\']', re.I)

def find_og_image(page_html, page_url):
    """Головне зображення статті з meta og:image / twitter:image.
    Пропускає непідтримувані Telegram формати і явні логотипи сайту."""
    for tag in _OG_META_RE.findall(page_html[:300000]):
        m = _CONTENT_RE.search(tag)
        if not m:
            continue
        url = urljoin(page_url, html_lib.unescape(m.group(1).strip()))
        if not url.lower().startswith(('http://', 'https://')):
            continue
        path = urlparse(url).path.lower()
        if path.endswith(UNSUPPORTED_IMAGE_FORMATS) or 'logo' in path:
            continue
        return url
    return None

def fetch_page(scraper, page_url, timeout=10):
    """HTML сторінки статті або None."""
    try:
        response = scraper.get(page_url, timeout=timeout)
        return response.text if response.status_code == 200 else None
    except Exception as e:
        logging.warning(f"Сторінку статті не отримано ({page_url}): {e}")
        return None

def fetch_og_image(scraper, page_url, timeout=10):
    page_html = fetch_page(scraper, page_url, timeout)
    return find_og_image(page_html, page_url) if page_html else None

def new_page_scraper():
    return cloudscraper.create_scraper(browser={'browser': 'chrome', 'platform': 'windows', 'mobile': False})

def count_blacklisted(stats, title, outlet, source_name):
    """Чорний список (T-38): у звіті — «Відсіяно кодом: 1 (чорний список: РБК 1)» і рядок із заголовком."""
    stats["funnel"]["rejected_by_keywords"] += 1
    by_rule = stats["funnel"].setdefault("rejected_by_rule", {})
    rule = f"чорний список: {outlet}"
    by_rule[rule] = by_rule.get(rule, 0) + 1
    stats.setdefault("blacklisted", []).append({"title": title, "outlet": outlet, "source": source_name})
    logging.info(f"⛔ Чорний список [{outlet}] ({source_name}): {title}")

def quality_rejection_reason(title, description, url):
    """Чому код відсіює новину (None — пропускає). Правила й порядок ті самі, що були в is_quality_article;
    причина йде лише у звіт адміну: «Відсіяно кодом: 4 (URL /sport/ 2, foto 1, КАПС у заголовку 1)»."""
    unwanted_url_categories = ['/lume/', '/sport/', '/divertisment/', '/lifestyle/', '/magazin/', '/showbiz/', '/horoscop/', '/fun/']
    for category in unwanted_url_categories:
        if category in url.lower(): return f"URL {category}"
    
    unwanted_keywords = [
        # --- Реклама та промо (Румунські + Англійські) ---
        'publicitate', 'sponsorizat', 'promo', 'native', 'anunturi', 'advertisement', 'sponsored',
        
        # --- Гороскопи та розіграші ---
        'horoscop', 'horoscope', 'loterie', 'lottery', 'castiga', 'win', 'loto', 'anunturi',
        
        # --- Медіа та галереї ---
        'foto', 'video', 'photo', 'gallery', 'galerie',
        
        # --- Спорт (Румунські + Англійські дисципліни та терміни) ---
        'sport', 'fotbal', 'football', 'soccer', 
        'meci', 'match', 'game', 
        'tenis', 'tennis', 
        'campionat', 'championship', 
        'liga', 'league', 
        'turneu', 'tournament', 
        'judo', 'box', 'boxing', 
        'fotbalist', 'sportiv', 'athlete', 'campion'
    ]
    
    text_to_check = f"{title} {description} {url}".lower()
    for word in unwanted_keywords:
        if re.search(rf'\b{word}\b', text_to_check): return word
        
    if len(title.strip()) < 15 or len(text_to_check.strip()) < 20: return "короткий текст"
    if "!!!" in title or "???" in title: return "!!!/???"
    
    letters = [c for c in title if c.isalpha()]
    if letters and (sum(1 for c in letters if c.isupper()) / len(letters)) > 0.4: return "КАПС у заголовку"
    
    return None

def is_quality_article(title, description, url):
    return quality_rejection_reason(title, description, url) is None

SAFETY_OFF = [
    types.SafetySetting(category="HARM_CATEGORY_HARASSMENT", threshold="BLOCK_NONE"),
    types.SafetySetting(category="HARM_CATEGORY_HATE_SPEECH", threshold="BLOCK_NONE"),
    types.SafetySetting(category="HARM_CATEGORY_SEXUALLY_EXPLICIT", threshold="BLOCK_NONE"),
    types.SafetySetting(category="HARM_CATEGORY_DANGEROUS_CONTENT", threshold="BLOCK_NONE"),
]

# Повтори каскаду — run_cascade_cycles (FILTER_CYCLE_PAUSES / TRANSLATE_CYCLE_PAUSES): лише для тимчасових
# збоїв. Якщо квоту вичерпано для всіх моделей — одразу здаємося.
def parse_filter_json(text):
    """JSON-об'єкт відповіді фільтра (модель інколи загортає його в ```); ValueError, якщо це не він."""
    text = text.strip()
    if "```json" in text:
        text = text.split("```json")[1].split("```")[0].strip()
    elif "```" in text:
        text = text.split("```")[1].split("```")[0].strip()
    data = json.loads(text)
    if not isinstance(data, dict) or not isinstance(data.get("keep"), list):
        raise ValueError("Відповідь фільтра без списку keep")
    return data

def call_gemini_json(client, prompt):
    # Фільтр/дедуплікація: JSON за схемою NewsFilterResponse, каскад FILTER_MODELS (R-27)
    def call(model):
        response = client.models.generate_content(
            model=model,
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=NewsFilterResponse,
                temperature=0.0,
                safety_settings=SAFETY_OFF,
                http_options=types.HttpOptions(timeout=FILTER_TIMEOUT_MS),
            )
        )
        # ЗАХИСТ: Перевірка на порожню відповідь
        if not response or not getattr(response, 'text', None):
            raise ValueError(f"Порожня відповідь (None) з моделі {model}")
        parse_filter_json(response.text)  # зіпсований JSON -> наступна модель, а не втрачений запуск (R-27)
        return response

    return run_cascade_cycles("filter", FILTER_MODELS, call, FILTER_CYCLE_PAUSES)

def generate_news_texts(client, prompt, expected_count, models=None, pauses=None):
    # Переклад: 3.6-flash, далі Gemma 4 і Gemini 4 Hydrogen (R-25); lite — лише останній резерв (TRANSLATE_MODELS)
    def call(model):
        response = client.models.generate_content(
            model=model,
            contents=prompt,
            config=types.GenerateContentConfig(
                temperature=0.0,
                safety_settings=SAFETY_OFF
            )
        )

        if not response or not getattr(response, 'text', None):
            raise ValueError(f"Порожня відповідь від {model}")

        logging.info(f"Текст від Gemini ({model}):\n{response.text}")

        # --- ЖОРСТКЕ ВИДАЛЕННЯ ГАЛЮЦИНАЦІЙ ШІ ---
        HOMOGLYPHS = {
            'ά': 'а', 'α': 'а', 'ό': 'о', 'ο': 'о',
            'έ': 'е', 'ε': 'е', 'ί': 'і', 'ι': 'і',
            'ή': 'и', 'η': 'и', 'ν': 'н', 'Ν': 'Н',
            'ב': 'б', 'ب': 'б',
            'є́': 'є', 'і́': 'і'
        }

        clean_text = response.text
        clean_text = clean_text.replace('\u0301', '') # Видалення невидимого наголосу

        for bad_char, good_char in HOMOGLYPHS.items():
            clean_text = clean_text.replace(bad_char, good_char)

        texts = [t.strip() for t in clean_text.strip().split('|||') if t.strip()]

        if len(texts) != expected_count:
            raise ValueError(f"Невірна кількість текстів від {model}: очікували {expected_count}, отримали {len(texts)}")

        return response, texts

    return run_cascade_cycles("translate", models or TRANSLATE_MODELS, call,
                              TRANSLATE_CYCLE_PAUSES if pauses is None else pauses)

# ================= TELEGRAM HTML (D-12, D-19) =================
# Теги, які розуміє Telegram parse_mode=HTML
_TG_TAG_RE = re.compile(r'<(/?)(b|strong|i|em|u|ins|s|strike|del|a|code|pre)\b([^<>]*)>', re.I)
# & що не є дозволеною сутністю (Telegram знає лише &lt; &gt; &amp; &quot; і числові)
_TG_BAD_AMP_RE = re.compile(r'&(?!(?:lt|gt|amp|quot|#\d+|#x[0-9a-fA-F]+);)')

def sanitize_telegram_html(text):
    """Робить текст безпечним для parse_mode=HTML: екранує & < > поза дозволеними тегами,
    відкидає закриваючі теги без пари, закриває незакриті. Повторний виклик нічого не змінює."""
    text = _TG_BAD_AMP_RE.sub('&amp;', text)
    out, stack, pos = [], [], 0
    for m in _TG_TAG_RE.finditer(text):
        out.append(text[pos:m.start()].replace('<', '&lt;').replace('>', '&gt;'))
        closing, name = m.group(1) == '/', m.group(2).lower()
        if not closing:
            stack.append(name)
            out.append(m.group(0))
        elif name in stack:
            while stack:  # закриваємо і все, що відкрите всередині (правильна вкладеність)
                top = stack.pop()
                out.append(f'</{top}>')
                if top == name:
                    break
        pos = m.end()
    out.append(text[pos:].replace('<', '&lt;').replace('>', '&gt;'))
    out.extend(f'</{tag}>' for tag in reversed(stack))
    return ''.join(out)

def crop_html(text, limit):
    """Обрізає HTML-текст до ~limit символів по межі абзацу / речення / слова,
    не розриваючи тегів і сутностей; незакриті теги закриваються."""
    if len(text) <= limit:
        return text
    cut = text[:limit]
    lt, gt = cut.rfind('<'), cut.rfind('>')
    if lt > gt:                      # обірваний тег у кінці
        cut = cut[:lt]
    amp = cut.rfind('&')
    if amp != -1 and ';' not in cut[amp:]:  # обірвана сутність
        cut = cut[:amp]
    floor = int(len(cut) * 0.6)      # не відкидаємо більше 40 % тексту заради красивої межі
    for sep in ('\n\n', '. ', '! ', '? ', '.\n', '\n', ' '):
        i = cut.rfind(sep)
        if i >= floor:
            cut = cut[:i + 1] if sep[0] in '.!?' else cut[:i]
            break
    cut = cut.rstrip()
    if not cut.endswith(('.', '!', '?', '…')):
        cut += '…'
    return sanitize_telegram_html(cut)

def html_to_plain(text):
    """Запасний варіант, якщо Telegram усе ж не прийняв розмітку: чистий текст без сирих тегів,
    посилання <a href=X>Y</a> -> «Y: X»."""
    text = re.sub(r'<a\b[^>]*href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', r'\2: \1', text, flags=re.I | re.S)
    text = re.sub(r'<[^>]+>', '', text)
    return html_lib.unescape(text)

def _mask_token(s):
    return str(s).replace(TELEGRAM_BOT_TOKEN, '***') if TELEGRAM_BOT_TOKEN else str(s)

class TelegramRetryableError(Exception):
    """Запит точно не дійшов до Telegram (немає з'єднання) або 429 — є сенс повторити."""

class TelegramUncertainError(Exception):
    """D-30: Telegram міг уже опублікувати повідомлення (5xx, таймаут читання, обрив з'єднання під час запиту).
    Не повторюємо і не шлемо текстом — інакше в каналі дублі (інцидент 19.11.2026)."""

# Обрив уже встановленого з'єднання — запит міг дійти до Telegram
_SENT_MAYBE_MARKERS = ('Connection aborted', 'RemoteDisconnected', 'Connection reset')

def _post_telegram(api_url, payload):
    try:
        return requests.post(api_url, data=payload, timeout=60)
    except requests.ConnectTimeout as e:
        raise TelegramRetryableError(f"Мережева помилка Telegram: {_mask_token(e)}")
    except requests.ConnectionError as e:
        if any(m in str(e) for m in _SENT_MAYBE_MARKERS):
            raise TelegramUncertainError(f"Мережева помилка Telegram: {_mask_token(e)}")
        raise TelegramRetryableError(f"Мережева помилка Telegram: {_mask_token(e)}")
    except requests.RequestException as e:
        # ReadTimeout та інше: запит відправлено, відповіді не дочекались
        raise TelegramUncertainError(f"Мережева помилка Telegram: {_mask_token(e)}")

# D-16: повторюємо лише тимчасові помилки; 4xx (погане фото тощо) — одразу у фолбек.
# D-30: повтор — лише коли запит точно не дійшов (немає з'єднання) і на 429; 5xx/таймаут — TelegramUncertainError без повтору.
@retry(stop=stop_after_attempt(4), wait=wait_exponential(multiplier=2, min=3, max=30),
       retry=retry_if_exception_type(TelegramRetryableError), reraise=True)
def execute_telegram_request(api_url, payload):
    resp = _post_telegram(api_url, payload)

    # ЗАХИСТ ВІД ЗЛАМАНИХ ТЕГІВ: відправляємо чистим текстом, а не сирими тегами
    if resp.status_code == 400 and "parse entities" in resp.text.lower():
        logging.warning(f"⚠️ Telegram не прийняв HTML-розмітку ({resp.text[:200]}). Відправляємо чистим текстом...")
        if 'media' in payload:
            media_objs = json.loads(payload['media'])
            media_objs[0].pop('parse_mode', None)
            if 'caption' in media_objs[0]:
                media_objs[0]['caption'] = html_to_plain(media_objs[0]['caption'])
            payload['media'] = json.dumps(media_objs)
        payload.pop('parse_mode', None)
        for key in ('text', 'caption'):
            if key in payload:
                payload[key] = html_to_plain(payload[key])
        resp = _post_telegram(api_url, payload)

    if resp.status_code == 200:
        return True
    if resp.status_code == 429:
        try:
            retry_after = int(resp.json().get('parameters', {}).get('retry_after', 5))
        except Exception:
            retry_after = 5
        retry_after = min(max(retry_after, 1), 60)
        logging.warning(f"⏳ Telegram 429: забагато запитів, чекаємо {retry_after} с")
        time.sleep(retry_after)
        raise TelegramRetryableError(f"Telegram 429: {resp.text[:200]}")
    if resp.status_code >= 500:
        raise TelegramUncertainError(f"Telegram {resp.status_code}: {resp.text[:200]}")
    raise Exception(f"Telegram Error {resp.status_code}: {resp.text[:300]}")

def normalize_reason(raw):
    """Зводить будь-яку причину від моделі до однієї з REJECTION_CATEGORIES (D-04).
    Страховка на випадок, якщо модель відповість не за переліком."""
    if raw in REJECTION_CATEGORIES:
        return raw
    text = (raw or '').lower()
    if any(k in text for k in ('істор', 'вже ', 'висвітлюва', 'згадува', 'публікува')):
        return "Вже публікувалось"
    if 'дубл' in text:
        return "Дублікат"
    if 'спорт' in text:
        return "Спорт"
    if 'реклам' in text or 'промо' in text:
        return "Реклама"
    if any(k in text for k in ('шум', 'лайфстайл', 'світськ', 'третіх країн')):
        return "Світовий шум"
    return "Не за тематикою" if text.strip() else NO_REASON

def deduplicate_news(client, articles, recent_history=None, stats=None):
    if not articles: return articles, {}
    logging.info("Аналіз на дублікати та збір причин відхилення через Gemini...")
    
    history = recent_history[-75:] if recent_history else []
    prompt_data = [{"id": i, "title": a["title"], "description": a.get("description", "")} for i, a in enumerate(articles)]
    # D-29: підказка «сірої зони» — лише для кандидатів, у яких вона є
    for entry, a in zip(prompt_data, articles):
        if a.get("similar_published"):
            entry["similar_published"] = a["similar_published"]
    # Список кандидатів у лог — щоб бачити, що саме отримав фільтр
    titles_log = "\n".join([f"[{i}] {a['title']}" for i, a in enumerate(articles)])
    logging.info(f"📋 Кандидати на фільтрацію (Молдова):\n{titles_log}")
    
    prompt = f"""Ти — суворий і безжальний головний редактор Telegram-каналу для української діаспори, яка проживає в Молдові. Твоя мета — дати читачам максимально повну та корисну картину дня, відсікаючи інформаційне сміття. Твоє завдання — відфільтрувати список новин-кандидатів.

    АЛГОРИТМ ВІДБОРУ (Оцінюй кожну новину суворо за цими кроками у заданому порядку):

    КРОК 1. ІДЕНТИФІКАЦІЯ "КОРЕНЕВОЇ ПОДІЇ" (ОСНОВА):
    Читаючи кожну новину, визначай її "корінь" (головну фізичну подію: ХТО, ЩО і ДЕ). 
    Наприклад: реакція міністерства, перевірка соцслужб чи коментарі свідків ДТП у Кишиневі — це НЕ різні події. Це "гілки", що ростуть з одного "кореня". 

    КРОК 2. КЛАСТЕРИЗАЦІЯ ДУБЛІВ (МІЖ ДЖЕРЕЛАМИ): 
    Переглянь список <CANDIDATES>. Якщо ти бачиш кілька новин, які стосуються ОДНІЄЇ кореневої події, збери їх у кластер. 
    З цього кластера ЗАЛИШ ТІЛЬКИ ОДИН ID (ту статтю, яка є найбільш загальною, об'ємною і підсумовує ситуацію найкраще). Всі інші ID з цього кластера — відхиляй.

    КРОК 3. ФІЛЬТР ІСТОРІЇ (АНТИ-СПАМ): 
    Порівняй залишених кандидатів зі списком <HISTORY>. Якщо "коренева подія" кандидата ВЖЕ згадувалася в історії — БЕЗЖАЛЬНО ВІДХИЛЯЙ кандидата. 
    Ми НЕ публікуємо "нові подробиці", "реакції влади" чи "продовження розслідування" вчорашніх подій. Це інформаційний шум. 
    (ЗАЛИШАЙ кандидатів з історією ТІЛЬКИ у випадку кардинальної розв'язки: наприклад, злочинця спіймали, суд виніс остаточний вирок, потерпілий помер). Кожного такого кандидата додай також у масив "updates" — система позначить його як оновлення.
    Якщо в кандидата є поле "similar_published" — система знайшла вже опубліковану новину, дуже схожу за змістом ("title" — її заголовок, "description" — початок її тексту, "similarity" — схожість від 0 до 1). ОБОВ'ЯЗКОВО порівняй з нею кореневу подію кандидата, навіть якщо вони написані різними мовами (румунська, російська, англійська). Якщо це та сама коренева подія — відхиляй як "Вже публікувалось". Схожість — лише підказка: різні події на одну тему не відхиляй.

    КРОК 4. СТОП-ТЕМИ (ЩО БЕЗЖАЛЬНО ВІДХИЛЯТИ): 
    1. СПОРТ: Будь-які матчі, турніри, результати, трансфери, спортсмени.
    2. РЕКЛАМА: Спонсорські матеріали, промо-акції, розіграші.
    3. СВІТОВИЙ ШУМ ТА ЛАЙФСТАЙЛ: Абстрактна наука (як-от дослідження Гарварда), поради дієтологів, рецепти, психологія та події в третіх країнах, ЯКЩО вони не стосуються безпосередньо Молдови чи України.

    КРОК 5. ТЕМАТИКА (ЩО ЗАЛИШИТИ): 
    Залишай ТІЛЬКИ ті новини, які пройшли Кроки 1-4 і належать до однієї з чотирьох категорій:
    1. ВАЖЛИВІ МОЛДОВСЬКІ НОВИНИ: Будь-які резонансні події всередині Молдови (кримінал, надзвичайні ситуації, політика, економіка, суспільство, а також культура та цікаві технологічні новини) — НАВІТЬ ЯКЩО там не згадуються українці. Це основа каналу.
    2. УКРАЇНЦІ В МОЛДОВІ: Події всередині країни, пов'язані з діаспорою, статусом захисту, кордоном, виплатами чи допомогою.
    3. ЄВРОПЕЙСЬКІ ТА СВІТОВІ РІШЕННЯ: Документи, закони та допомога, що безпосередньо впливають на ситуацію в Молдові чи на українців у ній. Оновлення по рішенню ЄС (Директива 2001/55). Виплати українцям та правила перетину кордону.
    4. ВАЖЛИВЕ В УКРАЇНІ: Головні події на Батьківщині (заяви перших осіб, стан енергосистеми та зв'язку, хід бойових дій, війна, енергетика, економіка, життя, політика, технології, оборона), які хвилюють діаспору.

    <CANDIDATES>
    {json.dumps(prompt_data, ensure_ascii=False, indent=2)}
    </CANDIDATES>

    <HISTORY>
    {json.dumps(history, ensure_ascii=False, indent=2)}
    </HISTORY>
    
    Поверни результат СУВОРО у форматі валідного JSON-об'єкта з трьома ключами:
    1. "keep": масив ID новин, які треба ЗАЛИШИТИ (наприклад, [0, 2, 5]).
    2. "rejected": масив об'єктів для всіх інших відхилених новин, де кожен об'єкт містить: 
       - "id": номер новини,
       - "entities_found": масив з 3-5 ключових сутностей (назви компаній, суми, імена, точні локації),
       - "reason": ОДНА категорія СУВОРО з переліку (дослівно):
           "Дублікат" — та сама коренева подія, що й в іншого кандидата (КРОК 2);
           "Вже публікувалось" — коренева подія вже є в <HISTORY> (КРОК 3);
           "Спорт", "Реклама", "Світовий шум" — стоп-теми (КРОК 4; «Світовий шум» включає лайфстайл і події в третіх країнах);
           "Не за тематикою" — не належить до жодної з чотирьох категорій КРОКУ 5 (дрібна місцева подія, анонс тощо),
       - "detail": коротке пояснення українською, до 12 слів.
    3. "updates": масив ID з "keep", які є кардинальною розв'язкою події, що вже є в <HISTORY> (наприклад, [2]). Якщо таких немає — порожній масив [].
       
    Більше ніякого тексту, тільки чистий JSON.
    """
    
    try:  
        response = call_gemini_json(client, prompt)  
        if stats is not None and getattr(response, 'usage_metadata', None): 
            stats["tokens_used"] += response.usage_metadata.total_token_count
            
        logging.info(f"Відповідь Gemini (фільтрація): {response.text.strip()}")
        data = parse_filter_json(response.text)
        
        # dict.fromkeys — прибираємо повтори ID, зберігаючи порядок (D-13: інакше новина вийде двічі)
        keep_ids = list(dict.fromkeys(int(item) for item in data.get("keep", []) if str(item).isdigit()))
        rejected_items = data.get("rejected", []) # Список об'єктів [{"id": X, "reason": "..."}, ...]
        
        filtered_articles = [articles[i] for i in keep_ids if i < len(articles)]  

        # Q-05 п.2: позначку «оновлено» визначає фільтр (він бачить HISTORY), а не перекладач
        update_ids = {int(x) for x in data.get("updates", []) if str(x).isdigit()} & set(keep_ids)
        for i in keep_ids:
            if i < len(articles):
                articles[i]['is_update'] = i in update_ids
        
        # Зберігаємо відхилені товари у вигляді словника {index: reason} для подальшого запису в БД
        reasons_map = {}
        for item in rejected_items:
            if isinstance(item, dict) and str(item.get('id', '')).isdigit():
                idx = int(item['id'])
                category = normalize_reason(item.get('reason'))
                reasons_map[idx] = category
                if idx < len(articles):
                    # пояснення моделі — для звіту адміну «❌ Причини відхилення» (у БД пишеться лише категорія)
                    entities = item.get('entities_found') or []
                    articles[idx]['reject_detail'] = str(item.get('detail') or '').strip()
                    articles[idx]['reject_entities'] = [str(x).strip() for x in entities if str(x).strip()] if isinstance(entities, list) else []
                    logging.info(f"   ✖ [{idx}] {category}: {item.get('detail', '')} | {articles[idx]['title'][:70]}")
                
        removed_count = len(articles) - len(filtered_articles)
        if removed_count > 0: 
            logging.info(f"🗑️ Відсіяно ШІ (дублі/спам/історія): {removed_count}")  
            
        return filtered_articles, reasons_map  
        
    except Exception as e:
        # Фільтр не спрацював -> НЕ публікуємо неперевірене (AUDIT A4 / T-06).
        # Повертаємо None: статті лишаються 'pending' і підуть у фільтр наступного запуску.
        logging.error(f"❌ Помилка Gemini API у deduplicate_news: {e}. Публікацію в цьому запуску пропущено, статті лишаються в черзі.")
        if stats is not None:
            stats["errors_count"] += 1
        return None, {}

# Ключові слова «українських» новин (румунською й російською) — для пріоритету в черзі та статистики
UKRAINE_KEYWORDS = [r'\bucrain', r'\bzelenski', r'\bkiev', r'\bkiiv', r'\bodesa', r'\bodessa', r'\brefugiat', r'\bprotectie temporara', r'\bprotecție temporară', r'\bprivremen\w*\s+protectie', r'\bукраин', r'\bзеленск', r'\bкиев', r'\bодесс', r'\bбеженц']

def is_ukraine_related(item):
    text = (item.get('title', '') + " " + item.get('description', '')).lower()
    return any(re.search(kw, text) for kw in UKRAINE_KEYWORDS)

def prioritize_ukraine_news(backlog_items):
    """Українські новини — на початок черги, порядок усередині груп зберігається."""
    ukraine_news = [item for item in backlog_items if is_ukraine_related(item)]
    other_news = [item for item in backlog_items if not is_ukraine_related(item)]
    return ukraine_news + other_news

def scrape_feeds(stats):
    conn = get_db_connection()
    cursor = conn.cursor()
    scraper = cloudscraper.create_scraper(browser={'browser': 'chrome', 'platform': 'windows', 'mobile': False})
      
    active_sources = get_active_sources()
    if not active_sources:
        conn.close()
        return
          
    now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)  # час у БД — UTC
    current_time = time.time()

    # ОПТИМІЗАЦІЯ: кешуємо в пам'ять лише недавні URL та заголовки (за останні 3 дні), 
    # щоб уникнути витоку пам'яті та сповільнення при зростанні бази.
    cursor.execute("SELECT url FROM articles WHERE created_at >= NOW() - INTERVAL '3 days'")
    db_urls = {row[0] for row in cursor.fetchall()}
      
    cursor.execute("SELECT title FROM articles WHERE created_at >= NOW() - INTERVAL '3 days'")
    db_titles = {row[0] for row in cursor.fetchall()}

    # Для звіту: скільки з «уже відомих» фільтр Gemini відхилив раніше
    cursor.execute("SELECT url, title FROM articles WHERE created_at >= NOW() - INTERVAL '3 days' AND status = 'rejected'")
    rejected_rows = cursor.fetchall() or []
    rejected_urls = {row[0] for row in rejected_rows}
    rejected_titles = {row[1] for row in rejected_rows}

    for source_id, source_name, feed_url, source_status in active_sources:
        if "scraped_by_source" not in stats["funnel"]: stats["funnel"]["scraped_by_source"] = {}
        source_count = 0    
        try:   
            response = scraper.get(feed_url, headers={'Accept': 'application/rss+xml, application/xml, text/xml, */*'}, timeout=15)
            if response.status_code not in [200, 301, 302]: raise Exception(f"HTTP {response.status_code}")
            # D-20: байти, а не текст — feedparser сам візьме кодування з XML-заголовка
            feed = feedparser.parse(response.content)
            # D-18: порожня стрічка (або HTML-сторінка замість RSS) — це помилка джерела, а не «нічого нового»
            if not feed.entries:
                raise Exception("Порожня стрічка: 0 записів (можливо, сайт віддав сторінку замість RSS)")
            cursor.execute("UPDATE sources SET status = 'ok', error_count = 0, last_error_log = NULL, last_checked = %s WHERE id = %s", (now, source_id))
            conn.commit()
            if source_status == 'error':
                notify_source_status(source_name, became_ok=True)
        except Exception as e:
            conn.rollback()  # на випадок, якщо впав сам UPDATE — інакше наступні запити не виконаються
            logging.warning(f"⚠️ Джерело {source_name} недоступне: {e}")
            stats.setdefault("failed_sources", []).append(source_name)
            try:
                cursor.execute("UPDATE sources SET error_count = error_count + 1, last_error_log = %s, last_checked = %s WHERE id = %s", (str(e)[:1000], now, source_id))
                cursor.execute("SELECT error_count FROM sources WHERE id = %s", (source_id,))
                row = cursor.fetchone()
                error_count = row[0] if row else 0
                if source_status == 'ok' and error_count >= SOURCE_ERROR_LIMIT:
                    cursor.execute("UPDATE sources SET status = 'error' WHERE id = %s", (source_id,))
                    conn.commit()
                    notify_source_status(source_name, became_ok=False, error_text=e, error_count=error_count)
                else:
                    conn.commit()
            except Exception as db_err:
                logging.error(f"Помилка оновлення статусу джерела {source_name}: {db_err}")
                conn.rollback()
            continue
              
        for entry in feed.entries[:15]:   
            stats["funnel"]["scraped_total"] += 1
            source_count += 1
            url = entry.link
            title = entry.title
            guid = getattr(entry, 'id', url)
              
            if url in db_urls or title in db_titles:
                stats["funnel"]["already_seen"] += 1
                if url in rejected_urls or title in rejected_titles:
                    stats["funnel"]["already_rejected"] = stats["funnel"].get("already_rejected", 0) + 1
                continue
              
            article_time = time.time()
            published_at = None  # D-14: час публікації на сайті (UTC); None — у стрічці дати немає
            if hasattr(entry, 'published_parsed') and entry.published_parsed:
                article_time = calendar.timegm(entry.published_parsed)
                if current_time - article_time > MAX_AGE_SECONDS:
                    stats["funnel"]["already_seen"] += 1
                    continue
                # Дата «з майбутнього» (неправильний часовий пояс у стрічці) -> вважаємо, що опубліковано зараз
                published_at = datetime.datetime.fromtimestamp(min(article_time, current_time), datetime.timezone.utc).replace(tzinfo=None)
                  
            description = clean_description(entry.get('summary', '')) or title
            code_reason = quality_rejection_reason(title, description, url)
            if code_reason:
                stats["funnel"]["rejected_by_keywords"] += 1
                by_rule = stats["funnel"].setdefault("rejected_by_rule", {})
                by_rule[code_reason] = by_rule.get(code_reason, 0) + 1
                logging.info(f"Відсіяно кодом [{code_reason}]: {title}")
                continue

            # --- ЧОРНИЙ СПИСОК (T-38): новина посилається на російське ЗМІ як на джерело ---
            # Без вектора: та сама подія з іншого, дозволеного джерела не має вважатися дублем заблокованої.
            outlet = blacklist.cited_outlet(title, entry.get('summary', ''), blacklist.entry_full_text(entry))
            if outlet:
                count_blacklisted(stats, title, outlet, source_name)
                try:
                    cursor.execute('''
                        INSERT INTO articles (guid, source_id, title, description, url, status, rejection_reason, published_at)
                        VALUES (%s, %s, %s, %s, %s, 'rejected', %s, %s)
                        ON CONFLICT (guid) DO NOTHING
                    ''', (guid, source_id, title, description, url, blacklist.BLACKLIST_REASON, published_at))
                    conn.commit()
                except Exception as e:
                    logging.error(f"Помилка запису в БД (чорний список): {e}")
                    conn.rollback()
                db_urls.add(url)
                db_titles.add(title)
                continue

            # --- 1. ВЕКТОР (EMBEDDING) ДЛЯ СЕМАНТИЧНОГО ПОШУКУ ДУБЛІВ ---
            try:
                embed_response = client.models.embed_content(
                    model="gemini-embedding-001",
                    contents=f"{title}. {description}"
                )
                vector = embed_response.embeddings[0].values
                # Вектор як рядок для PostgreSQL: "[0.1, 0.2, ...]"
                vector_str = f"[{','.join(map(str, vector))}]"
            except Exception as e:
                logging.error(f"Помилка генерації вектора для {url}: {e}")
                vector_str = None

            # --- 2. ПЕРЕВІРКА НА СМИСЛОВИЙ ДУБЛЬ У БД (схожість > 90%) ---
            is_semantic_duplicate = False
            if vector_str:
                try:
                    # Косинусна схожість = 1 - відстань
                    cursor.execute("""
                        SELECT title, 1 - (embedding <=> %s::vector) AS similarity 
                        FROM articles 
                        WHERE created_at > NOW() - INTERVAL '3 days' 
                          AND embedding IS NOT NULL
                        ORDER BY embedding <=> %s::vector
                        LIMIT 1
                    """, (vector_str, vector_str))
                    
                    match = cursor.fetchone()
                    if match and match[1] > 0.90:  # поріг схожості 90%
                        logging.info(f"🛑 Векторний фільтр відсіяв дубль (схожість {match[1]:.2f}): {title[:40]}... -> схоже на: {match[0][:40]}...")
                        is_semantic_duplicate = True
                except Exception as e:
                    logging.error(f"Помилка векторного пошуку: {e}")
                    conn.rollback()  # скидаємо транзакцію, інакше наступні запити не виконаються

            if is_semantic_duplicate:
                stats["funnel"]["already_seen"] += 1
                stats["funnel"]["semantic_duplicates"] = stats["funnel"].get("semantic_duplicates", 0) + 1
                continue

            # --- 3. ЗАПИС НОВОЇ СТАТТІ ТА ЇЇ ВЕКТОРА ---
            images = extract_image_urls(entry)
            try:
                cursor.execute('''
                    INSERT INTO articles (guid, source_id, title, description, url, image_urls, status, embedding, published_at)
                    VALUES (%s, %s, %s, %s, %s, %s, 'pending', %s, %s)
                    ON CONFLICT (guid) DO NOTHING
                ''', (guid, source_id, title, description, url, json.dumps(images), vector_str, published_at))
                # Комітимо КОЖНУ статтю окремо: помилка наступної вставки (rollback)
                # більше не скасовує все, що вже зібрано в цьому запуску (AUDIT A3 / T-05)
                conn.commit()
            except Exception as e:
                logging.error(f"Помилка запису в БД: {e}")
                conn.rollback()

            if DRY_RUN:  # у БД нічого не записано — передаємо статтю у відбір напряму
                DRY_RUN_NEW_ARTICLES.append({
                    'guid': guid, 'title': title, 'description': description, 'url': url,
                    'image_urls': images, 'source': source_name, 'timestamp': article_time,
                })
              
            db_urls.add(url)
            db_titles.add(title)
              
        stats["funnel"]["scraped_by_source"][source_name] = source_count
              
    conn.commit()
    cursor.close()          
    conn.close()

def failed_runs_streak(last_runs):
    """Скільки останніх запусків поспіль нічого не опублікували через збій (published_total = 0 і errors_count > 0).
    last_runs — [(published_total, errors_count), ...] від найновішого."""
    streak = 0
    for published, errors in last_runs or []:
        if (published or 0) == 0 and (errors or 0) > 0:
            streak += 1
        else:
            break
    return streak

def choose_batch_size(last_runs):
    """Партія: BATCH_SIZE + BATCH_SIZE за кожен невдалий запуск поспіль, але не більше MAX_BATCH_SIZE."""
    return min(MAX_BATCH_SIZE, BATCH_SIZE * (1 + failed_runs_streak(last_runs)))

def get_last_runs(cursor, limit=MAX_BATCH_SIZE // BATCH_SIZE):
    """[(published_total, errors_count), ...] останніх запусків від найновішого; [] якщо запит упав."""
    try:
        cursor.execute("SELECT published_total, errors_count FROM run_analytics ORDER BY timestamp DESC LIMIT %s", (limit,))
        return cursor.fetchall() or []
    except Exception as db_err:
        logging.error(f"Помилка читання попередніх запусків: {db_err}")
        conn_rollback(cursor)
        return []

def translation_failed_streak(cursor, limit=LITE_FALLBACK_AFTER_FAILED_RUNS):
    """Скільки останніх запусків поспіль переклад не вдався (жодна модель не відповіла) — за model_calls.
    Рядки одного запуску мають однаковий created_at."""
    try:
        cursor.execute(
            "SELECT bool_or(outcome = 'ok') FROM model_calls WHERE task = 'translate' "
            "GROUP BY created_at ORDER BY created_at DESC LIMIT %s", (limit,))
        rows = cursor.fetchall() or []
    except Exception as db_err:
        logging.error(f"Помилка читання model_calls: {db_err}")
        conn_rollback(cursor)
        return 0
    streak = 0
    for (any_ok,) in rows:
        if any_ok:
            break
        streak += 1
    return streak

def choose_translate_models(failed_streak):
    """Каскад TRANSLATE_MODELS; lite додається в кінець лише після LITE_FALLBACK_AFTER_FAILED_RUNS невдалих запусків поспіль."""
    models = list(TRANSLATE_MODELS)
    if failed_streak >= LITE_FALLBACK_AFTER_FAILED_RUNS and TRANSLATE_FALLBACK_MODEL not in models:
        models.append(TRANSLATE_FALLBACK_MODEL)
    return models

GOOGLE_DAY_START_SQL = ("((date_trunc('day', now() AT TIME ZONE 'America/Los_Angeles')) "
                        "AT TIME ZONE 'America/Los_Angeles') AT TIME ZONE 'UTC'")

def model_calls_today(cursor, model):
    """Скільки запитів до моделі вже було за поточну добу Google (з півночі за тихоокеанським часом).
    Помилка БД -> 0 (бот працює далі; від перевищення захищає перемикання на 429)."""
    try:
        cursor.execute(f"SELECT count(*) FROM model_calls WHERE model = %s AND created_at >= {GOOGLE_DAY_START_SQL}", (model,))
        row = cursor.fetchone()
        return int(row[0]) if row and row[0] is not None else 0
    except Exception as db_err:
        logging.error(f"Помилка підрахунку запитів моделі {model} за добу: {db_err}")
        conn_rollback(cursor)
        return 0

def runs_left_today(now=None):
    """Скільки запусків за розкладом RUN_HOURS_LOCAL лишилось сьогодні після поточного."""
    now = now or datetime.datetime.now(ZoneInfo(RUN_SCHEDULE_TZ))
    return sum(1 for h in RUN_HOURS_LOCAL if h > now.hour)

def primary_attempts_allowed(used_today, runs_after, budget=None, max_attempts=None):
    """«Розподіл на день»: до max_attempts спроб, але щоб на кожен наступний запуск лишилось хоча б по 1;
    0 — бюджет вичерпано."""
    budget = TRANSLATE_DAILY_BUDGET if budget is None else budget
    max_attempts = len(TRANSLATE_CYCLE_PAUSES) + 1 if max_attempts is None else max_attempts
    remaining = budget - used_today
    if remaining <= 0:
        return 0
    return max(1, min(max_attempts, remaining - runs_after))

def plan_translation(models, used_today, runs_after):
    """Каскад і паузи для однієї частини перекладу: (models, pauses, mode).
    mode: 'primary' — звичайний каскад (циклів — за «розподілом на день» основної моделі); 'budget' / 'quota' —
    резерв TRANSLATE_BUDGET_FALLBACK_MODELS, бо бюджет за добу вичерпано або основна модель відповіла 429."""
    if TRANSLATE_PRIMARY_MODEL in EXHAUSTED_MODELS:
        return list(TRANSLATE_BUDGET_FALLBACK_MODELS), TRANSLATE_CYCLE_PAUSES, 'quota'
    allowed = primary_attempts_allowed(used_today, runs_after)
    if allowed == 0:
        return list(TRANSLATE_BUDGET_FALLBACK_MODELS), TRANSLATE_CYCLE_PAUSES, 'budget'
    return list(models), TRANSLATE_CYCLE_PAUSES[:allowed - 1], 'primary'

def run_model_calls_count(model):
    """Запити до моделі в поточному запуску (у model_calls вони потрапляють лише наприкінці запуску)."""
    return sum(1 for c in MODEL_CALLS if c['model'] == model)

def conn_rollback(cursor):
    """Після помилки запиту транзакцію треба скинути, інакше наступні запити не виконаються."""
    conn = getattr(cursor, 'connection', None)
    try:
        if conn is not None:
            conn.rollback()
    except Exception:
        pass

# D-29 (11.11.2026, рішення власника): «сіра зона» векторної схожості. Та сама подія різними мовами
# дає 0,85–0,90 і проходить векторний фільтр (поріг 0.90 у scrape_feeds). Для таких кандидатів фільтр
# Gemini отримує підказку similar_published — найсхожіший опублікований пост за 3 дні.
GREY_ZONE_MIN_SIMILARITY = 0.85

def find_similar_published(cursor, guids, min_similarity=GREY_ZONE_MIN_SIMILARITY):
    """D-29: {guid: {"title", "description", "similarity"}} — найсхожіший опублікований ('sent') пост за 3 дні,
    якщо схожість >= min_similarity. description — опис з RSS (R-26), щоб фільтр порівнював факти, а не лише заголовки. Кандидати без вектора в БД (напр., нові статті в DRY_RUN) — без підказки."""
    if not guids:
        return {}
    try:
        cursor.execute("""
            SELECT c.guid, nn.title, nn.description, nn.similarity
            FROM articles c
            CROSS JOIN LATERAL (
                SELECT a.title, a.description, 1 - (a.embedding <=> c.embedding) AS similarity
                FROM articles a
                WHERE a.status = 'sent'
                  AND a.created_at > NOW() - INTERVAL '3 days'
                  AND a.embedding IS NOT NULL
                  AND a.guid <> c.guid
                ORDER BY a.embedding <=> c.embedding
                LIMIT 1
            ) nn
            WHERE c.guid = ANY(%s) AND c.embedding IS NOT NULL
        """, (list(guids),))
        rows = cursor.fetchall()
    except Exception as e:
        logging.error(f"Помилка пошуку схожих опублікованих постів (D-29): {e}")
        conn_rollback(cursor)
        return {}
    return {
        guid: {"title": title, "description": description or "", "similarity": round(float(sim), 2)}
        for guid, title, description, sim in rows
        if sim is not None and float(sim) >= min_similarity
    }

def pick_batch(conn, cursor, candidates, batch_size, stats):
    """Перші batch_size схвалених новин, які пройшли чорний список (T-38). Джерела з уривком у RSS
    (blacklist.PAGE_CHECK_SOURCES) перевіряються за сторінкою статті; заблокована новина -> 'rejected', на її місце — наступна.
    Сторінка не відкрилась -> новина виходить, у звіті — позначка."""
    batch, scraper = [], None
    for item in candidates:
        if len(batch) >= batch_size:
            break
        source = item.get('source', '')
        parts = [item.get('title', ''), item.get('description', '')]
        if source in blacklist.PAGE_CHECK_SOURCES:
            scraper = scraper or new_page_scraper()
            item['page_html'] = fetch_page(scraper, item['url'])
            article = blacklist.article_html(source, item['page_html'])
            if article:
                parts.append(article)
            else:
                stats["blacklist_unchecked"] = stats.get("blacklist_unchecked", 0) + 1
                logging.warning(f"⚠️ Чорний список: текст статті не отримано, перевірено лише уривок: {item['url']}")
        outlet = blacklist.cited_outlet(*parts)
        if not outlet:
            batch.append(item)
            continue
        count_blacklisted(stats, item.get('title', ''), outlet, source)
        try:
            cursor.execute("UPDATE articles SET status = 'rejected', rejection_reason = %s, embedding = NULL WHERE guid = %s",
                           (blacklist.BLACKLIST_REASON, item['guid']))
            conn.commit()
        except Exception as db_err:
            logging.error(f"Помилка запису в БД (чорний список): {db_err}")
            conn.rollback()
    return batch

def process_backlog(stats):
    conn = get_db_connection()
    cursor = conn.cursor()
    batch_size = choose_batch_size(get_last_runs(cursor))
    stats["batch_size"] = batch_size
    if batch_size > BATCH_SIZE:
        logging.info(f"⏩ Попередні запуски нічого не опублікували через збій — беремо до {batch_size} новин")
    
    # --- Відновлення статей, що зависли в статусі 'processing' ---
    try:
        cursor.execute("""
            UPDATE articles 
            SET status = 'pending' 
            WHERE status = 'processing' 
              AND created_at < NOW() - INTERVAL '30 minutes'
        """)
        conn.commit()
    except Exception as db_err:
        logging.error(f"Помилка відновлення завислих processing: {db_err}")
    # ----------------------------------------------------------

    # --- Автоматичне очищення старого беклогу ---
    try:
        # D-14: вік рахуємо від публікації на сайті (якщо відома), а не від моменту збору
        cursor.execute(
            "UPDATE articles SET status = 'expired' WHERE status = 'pending' "
            "AND COALESCE(published_at, created_at) < NOW() - make_interval(secs => %s)",
            (MAX_AGE_SECONDS,)
        )
        conn.commit()
    except Exception as db_err:
        logging.error(f"Помилка очищення старого беклогу: {db_err}")
    # ----------------------------------------------------
      
    cursor.execute("""
        SELECT a.guid, a.title, a.description, a.url, a.image_urls, s.name,
               EXTRACT(EPOCH FROM COALESCE(a.published_at, a.created_at)) as timestamp
        FROM articles a JOIN sources s ON a.source_id = s.id 
        WHERE a.status = 'pending' ORDER BY COALESCE(a.published_at, a.created_at) DESC
    """)
    rows = cursor.fetchall()
    backlog = []
    for r in rows:
        backlog.append({
            'guid': r[0], 'title': r[1], 'description': clean_description(r[2]) or r[1], 'url': r[3], 
            'image_urls': r[4] if r[4] else [], 'source': r[5], 'timestamp': r[6] or time.time()
        })
          
    if DRY_RUN and DRY_RUN_NEW_ARTICLES:
        known = {item['guid'] for item in backlog}
        backlog.extend(a for a in DRY_RUN_NEW_ARTICLES if a['guid'] not in known)
        logging.info(f"🧪 DRY_RUN: до черги додано {len(DRY_RUN_NEW_ARTICLES)} нових статей з RSS (без запису в БД)")

    stats["backlog"]["total_size"] = len(backlog)
    source_counts = {}
    for item in backlog: source_counts[item.get('source', 'Невідомо')] = source_counts.get(item.get('source', 'Невідомо'), 0) + 1
    stats["backlog"]["sources"] = source_counts

    if not backlog:
        cursor.close()
        conn.close()
        return

    backlog.sort(key=lambda x: x.get('timestamp', 0), reverse=True)
      
    all_sources = list(dict.fromkeys(item['source'] for item in backlog))
    all_sources.sort()
    if not all_sources:
        cursor.close()
        conn.close()
        return
          
    ordered_sources = all_sources.copy()
    random.shuffle(ordered_sources) 
      
    candidate_batch = []
    used_urls = set()
    
    # ОПТИМІЗАЦІЯ: оскільки prioritize_ukraine_news виносить українські новини на початок,
    # перевіряємо їх і робимо ранній вихід (break), коли вони закінчуються.
    sorted_backlog = prioritize_ukraine_news(backlog)
    for item in sorted_backlog:
        if is_ukraine_related(item):
            if item['url'] not in used_urls:
                candidate_batch.append(item)
                used_urls.add(item['url'])
        else:
            # Зустріли першу не-українську новину — далі йдуть інші, виходимо з циклу пріоритету
            break
                  
    while len(candidate_batch) < 40:
        added_this_round = False
        for src in ordered_sources:
            for item in backlog:
                if item.get('source') == src and item['url'] not in used_urls:
                    candidate_batch.append(item)
                    used_urls.add(item['url'])
                    added_this_round = True
                    break 
            if len(candidate_batch) >= 40: break
        if not added_this_round: break 
              
    candidate_batch = candidate_batch[:40]
    if not candidate_batch:
        cursor.close()
        conn.close()
        return

    cursor.execute("SELECT title FROM articles WHERE status = 'sent' ORDER BY created_at DESC LIMIT 75")
    recent_history_titles = [row[0] for row in cursor.fetchall()]

    # D-29: підказка фільтру для кандидатів у «сірій зоні» схожості з опублікованими
    similar = find_similar_published(cursor, [item['guid'] for item in candidate_batch])
    for item in candidate_batch:
        item.pop('similar_published', None)
        if item['guid'] in similar:
            item['similar_published'] = similar[item['guid']]
    if similar:
        logging.info(f"🔎 Сіра зона схожості (≥ {GREY_ZONE_MIN_SIMILARITY}): підказка для {len(similar)} кандидатів")

    # Зберігаємо ID всіх 40 новин, які ми відправили на перевірку
    evaluated_guids = {item['guid']: item for item in candidate_batch}
    
    len_before = len(candidate_batch)
    candidate_batch, reasons_map = deduplicate_news(client, candidate_batch, recent_history_titles, stats)
    if candidate_batch is None:
        # Фільтр Gemini недоступний: нічого не відхиляємо і не публікуємо (статті лишаються 'pending')
        cursor.close()
        conn.close()
        return
    stats["funnel"]["duplicates_removed_by_ai"] += (len_before - len(candidate_batch))

    # --- ВИПРАВЛЕННЯ БЕКЛОГУ: позначаємо відхилені новини як rejected з причиною ---
    approved_guids = {item['guid'] for item in candidate_batch}

    if DRY_RUN:
        send_dry_run_filter_report(list(evaluated_guids.values()), approved_guids, reasons_map, candidate_batch, batch_size)

    # Кандидати, яких немає серед схвалених, — відхилені: статус rejected і причина в БД.
    # D-27 (M4): новину, якої фільтр не повернув ні в keep, ні в rejected, не відхиляємо —
    # вона лишається 'pending' і піде у фільтр наступного запуску (застаріле прибере expired через 12 год)
    try:
        for idx, item in enumerate(evaluated_guids.values()):
            guid = item['guid']
            if guid not in approved_guids:
                if idx not in reasons_map:
                    stats["funnel"]["left_pending_by_filter"] = stats["funnel"].get("left_pending_by_filter", 0) + 1
                    stats["funnel"]["duplicates_removed_by_ai"] -= 1
                    logging.warning(f"⏸ Фільтр не повернув новину [{idx}] — лишається в черзі: {item.get('title', '')[:70]}")
                    continue
                reason = reasons_map[idx]
                stats["funnel"].setdefault("rejected_reasons", {})
                stats["funnel"]["rejected_reasons"][reason] = stats["funnel"]["rejected_reasons"].get(reason, 0) + 1
                stats["funnel"].setdefault("rejected_details", []).append({
                    'title': item.get('title', ''), 'reason': reason,
                    'detail': item.get('reject_detail', ''), 'entities': item.get('reject_entities', []),
                })
                cursor.execute(
                    "UPDATE articles SET status = 'rejected', rejection_reason = %s, filter_model = %s WHERE guid = %s",
                    (reason, MODEL_USAGE.get('filter'), guid)
                )
        conn.commit()
    except Exception as db_err:
        logging.error(f"Помилка оновлення статусу rejected та причин: {db_err}")
    # ---------------------------------------------------------------------

    batch = pick_batch(conn, cursor, candidate_batch, batch_size, stats)
    if not batch:
        cursor.close()
        conn.close()
        return
      
    used_sources_log = list(dict.fromkeys(item.get('source') for item in batch))
    logging.info(f"🔄 Обрано {len(batch)} новин. Фактичні джерела: {', '.join(used_sources_log)}")
      
    # ЗАХИСТ ВІД ДУБЛЮВАННЯ: одразу переводимо обрану партію в статус 'processing'
    batch_guids = [item['guid'] for item in batch]
    try:
        cursor.execute("UPDATE articles SET status = 'processing', filter_model = %s WHERE guid = ANY(%s)",
                       (MODEL_USAGE.get('filter'), batch_guids))
        conn.commit()
    except Exception as db_err:
        logging.error(f"Помилка встановлення статусу processing: {db_err}")

    # --- ФОТО ЗІ СТОРІНКИ СТАТТІ: до перекладу, бо від наявності фото залежить ліміт тексту (900/2500) ---
    page_scraper = None
    for item in batch:
        if item.get('image_urls'):
            continue
        if item.get('page_html'):  # сторінку вже завантажено для чорного списку
            og_image = find_og_image(item['page_html'], item['url'])
        else:
            page_scraper = page_scraper or new_page_scraper()
            og_image = fetch_og_image(page_scraper, item['url'])
        if not og_image:
            continue
        item['image_urls'] = [og_image]
        stats["published"]["og_images_found"] = stats["published"].get("og_images_found", 0) + 1
        logging.info(f"🖼 Фото зі сторінки статті: {item['url']} -> {og_image}")
        try:
            cursor.execute("UPDATE articles SET image_urls = %s WHERE guid = %s", (json.dumps([og_image]), item['guid']))
            conn.commit()
        except Exception as db_err:
            logging.error(f"Помилка збереження og:image: {db_err}")
            conn.rollback()
          
    translate_models = choose_translate_models(translation_failed_streak(cursor))
    if TRANSLATE_FALLBACK_MODEL in translate_models and TRANSLATE_FALLBACK_MODEL not in TRANSLATE_MODELS:
        stats["lite_fallback"] = True
        logging.warning(f"🆘 {LITE_FALLBACK_AFTER_FAILED_RUNS} запуски поспіль без перекладу — дозволено резерв {TRANSLATE_FALLBACK_MODEL}")

    def return_to_pending(guids):
        try:
            cursor.execute("UPDATE articles SET status = 'pending' WHERE guid = ANY(%s)", (guids,))
            conn.commit()
            logging.info(f"🔄 {len(guids)} статей повернуто в 'pending' для наступного запуску.")
        except Exception as db_err:
            logging.error(f"Помилка повернення статусу в БД: {db_err}")

    # R-24: денний бюджет основної моделі перекладу і «розподіл на день»
    budget_model = TRANSLATE_PRIMARY_MODEL
    budget_used_db = model_calls_today(cursor, budget_model)
    runs_after = runs_left_today()

    # Переклад частинами по TRANSLATE_CHUNK_SIZE: якщо частина не перекладена — вона й решта партії лишаються в черзі
    time_is_up = False
    for start in range(0, len(batch), TRANSLATE_CHUNK_SIZE):
        chunk = batch[start:start + TRANSLATE_CHUNK_SIZE]
        rest_guids = batch_guids[start:]
        if start > 0 and time.time() - RUN_STARTED > RUN_TIME_BUDGET_SECONDS:
            logging.warning(f"⏱ Запуск триває понад {RUN_TIME_BUDGET_SECONDS // 60} хв — решта партії ({len(rest_guids)}) лишається в черзі")
            stats["translation_deferred"] = len(rest_guids)
            return_to_pending(rest_guids)
            break

        time.sleep(15)
        try:
            prompt = build_translate_prompt(chunk)
            used_today = budget_used_db + run_model_calls_count(budget_model)
            chunk_models, chunk_pauses, mode = plan_translation(translate_models, used_today, runs_after)
            logging.info(f"💰 {budget_model}: за добу Google {used_today} з {TRANSLATE_DAILY_BUDGET}, запусків сьогодні ще {runs_after} "
                         f"→ каскад {', '.join(chunk_models)}, спроб {len(chunk_pauses) + 1}")
            try:
                response, generated_texts = generate_news_texts(client, prompt, len(chunk), chunk_models, chunk_pauses)
            except Exception:
                # 429 основної моделі: запасні могли відмовити з 503 — тоді це не GeminiQuotaExhausted (R-25)
                if mode != 'primary' or budget_model not in EXHAUSTED_MODELS or translate_time_is_up("translate"):
                    raise
                # Основна модель відповіла 429 — одразу резерв (R-24)
                chunk_models, chunk_pauses, mode = plan_translation(translate_models, used_today, runs_after)
                logging.warning(f"⛽ {budget_model}: 429 — переклад на резерві {', '.join(chunk_models)}")
                response, generated_texts = generate_news_texts(client, prompt, len(chunk), chunk_models, chunk_pauses)
            if mode != 'primary':
                stats["translate_fallback"] = mode
            if getattr(response, 'usage_metadata', None): stats["tokens_used"] += response.usage_metadata.total_token_count
        except Exception as e:
            logging.error(f"❌ Помилка Gemini під час перекладу: {e}")
            stats["errors_count"] += 1
            stats["translation_deferred"] = len(rest_guids)
            return_to_pending(rest_guids)
            break

        # Модель, що відповіла, — першою для наступних частин (не чекати знову на недоступні)
        ok_model = MODEL_USAGE.get('translate')
        chunk_model = ok_model  # пишеться в articles.translate_model (R-23)
        if ok_model in translate_models:
            translate_models = [ok_model] + [m for m in translate_models if m != ok_model]

        for idx, item in enumerate(chunk):
            if idx >= len(generated_texts): break 
            # D-30: ліміт часу і перед кожним постом — щоб GitHub не вбив запуск (тоді немає звіту, стаття лишається 'processing')
            if time.time() - RUN_STARTED > RUN_TIME_BUDGET_SECONDS:
                left_guids = batch_guids[start + idx:]
                logging.warning(f"⏱ Запуск триває понад {RUN_TIME_BUDGET_SECONDS // 60} хв — решта постів ({len(left_guids)}) лишається в черзі")
                stats["send_deferred"] = len(left_guids)
                return_to_pending(left_guids)
                time_is_up = True
                break
            
            # R-23: неперекладений заголовок — новину не публікуємо, вона повертається в чергу
            untranslated = untranslated_title_reason(generated_texts[idx], item.get('title'))
            if untranslated:
                logging.warning(f"🈳 Переклад не прийнято ({untranslated}, {chunk_model}): {item.get('title', '')[:70]} — новина лишається в черзі")
                stats["errors_count"] += 1
                stats.setdefault("untranslated", []).append(
                    {'title': item.get('title', ''), 'reason': untranslated, 'model': chunk_model})
                return_to_pending([item['guid']])
                continue

            images = item.get('image_urls', [])
            post_text = apply_update_prefix(generated_texts[idx], item.get('is_update', False))
            sent = send_to_telegram(post_text, item['url'], item.get('source', 'Джерело'), images)
            if sent == SEND_UNCERTAIN:
                stats["errors_count"] += 1
                stats["published"]["uncertain"] = stats["published"].get("uncertain", 0) + 1
                try:
                    cursor.execute("UPDATE articles SET status = 'uncertain', translate_model = %s WHERE guid = %s",
                                   (chunk_model, item['guid']))
                    conn.commit()
                except Exception as db_err:
                    logging.error(f"Помилка оновлення статусу uncertain в БД: {db_err}")
            elif sent:
                try:
                    cursor.execute("UPDATE articles SET status = 'sent', translate_model = %s WHERE guid = %s",
                                   (chunk_model, item['guid']))
                    conn.commit()
                    stats["published"]["total"] += 1
                    if is_ukraine_related(item):
                        stats["published"]["ukraine_priority"] += 1
                    if images: stats["published"]["with_images"] += 1
                    else: stats["published"]["text_only"] += 1
                    stats["published"]["sources"][item.get('source', 'Джерело')] = stats["published"]["sources"].get(item.get('source', 'Джерело'), 0) + 1
                      
                    # Пауза між постами (ліміти Telegram, R-09); після останнього поста запуску чекати нема чого (D-17)
                    if start + idx < len(batch) - 1:
                        time.sleep(10 if DRY_RUN else 45)
                except Exception as db_err: 
                    logging.error(f"Помилка БД: {db_err}")
            else:
                stats["errors_count"] += 1
                try:
                    cursor.execute("UPDATE articles SET status = 'failed', translate_model = %s WHERE guid = %s",
                                   (chunk_model, item['guid']))
                    conn.commit()
                except Exception as db_err:
                    logging.error(f"Помилка оновлення статусу failed в БД: {db_err}")
        if time_is_up:
            break

    stats["translate_budget"] = {"model": budget_model, "budget": TRANSLATE_DAILY_BUDGET,
                                 "used": budget_used_db + run_model_calls_count(budget_model)}
    cursor.close()
    conn.close()

def build_translate_prompt(batch):
    """Промпт перекладу для партії новин (текст промпту без змін — винесено з process_backlog для перекладу частинами)."""
    prompt = f"Ось список із {len(batch)} новин. Ти — досвідчений головний редактор Telegram-каналу для українців, які живуть у Молдові (діаспора, біженці). Твоє завдання — перекласти та адаптувати ці новини українською мовою.\n\n"
    prompt += """СУВОРІ ПРАВИЛА ПЕРЕКЛАДУ ТА ФОРМАТУВАННЯ:
    1. ГЕОГРАФІЯ: Зберігай оригінальну країну події. Якщо подія сталася в Молдові — пиши про Молдову, якщо в іншій країні (світові новини) — так і залишай. "Молдовани" — це місцеві жителі. НІКОЛИ не замінюй слова "молдовани" або "Молдова" на "українці" чи "Україна", якщо цього немає в оригінальному тексті.
    2. ДЕТАЛІЗАЦІЯ ДОКУМЕНТІВ (ДИРЕКТИВА 2001/55/ЄС): Якщо новина стосується тимчасового захисту, прав біженців, виплат чи документів, ПЕРЕКЛАДАЙ ЇЇ МАКСИМАЛЬНО ДЕТАЛЬНО. Не скорочуй жодної цифри, дати чи юридичної назви. Додай на початок заголовка емодзі 📄 (порядок значків — правило 11).
    3. ПРІОРИТЕТ "УКРАЇНА": Якщо в оригінальній новині згадується Україна, українці, війна або біженці — обов'язково постав емодзі 🇺🇦 на початок заголовка (порядок значків — правило 11) та винеси цю інформацію у перший абзац.
    4. ЧИСТОТА МОВИ: Перекладай живою та природною українською мовою. КАТЕГОРИЧНО ЗАБОРОНЕНО вигадувати неіснуючі слова (наприклад, замість кальки "бізшрний" чи "бізарний" використовуй існуючі аналоги: "дивний", "курйозний", "химерний"). Усі слова у твоєму тексті мають існувати в словнику української мови. Перекладай українською мовою АБСОЛЮТНО ВЕСЬ текст. Жодного румунського чи російського слова не повинно залишитись (крім власних назв).
    5. ТОПОНІМИ, ІМЕНА ТА НАЗВИ: Усі молдовські імена, прізвища, назви вулиць та міст (наприклад, Кишинів, Бєльці, Тирасполь) обов'язково транслітеруй українською. Абревіатури, назви партій, компаній і брендів залишай в оригінальному написанні латиницею (наприклад, PAS, BNM, Binance, Energocom). Інших латинських слів у тексті бути не повинно (крім хештегів у кінці).
    6. СТИЛЬ ТА СТРУКТУРА: Пиши у стилі сучасного новинного Telegram-каналу. Уникай сухого поліцейського сленгу та дослівного перекладу юридичних термінів. Абзаци мають бути короткими (не більше 3-4 речень). Головну думку подавай у першому абзаці (принцип перевернутої піраміди).
    7. НІЯКОГО ШІ-КОНТЕКСТУ: Видавай СУВОРО лише готовий текст новини. Жодних вступних фраз, привітань, коментарів чи висновків від себе. Зберігай абсолютну журналістську об'єктивність.
    8. АКЦЕНТИ: Виділяй жирним шрифтом (в тегах <b>) ключові суми штрафів, дати, імена посадовців або назви законів.
    9. ХЕШТЕГИ: В самому кінці тексту обов'язково додай 2-3 хештеги з нового рядка. Перший хештег — місце події латиницею:
       - подія в Молдові: місто або регіон (наприклад, #Chisinau, #Balti, #Tiraspol, #Orhei); якщо точне місто невідоме або подія загальнонаціональна (закони, міжнародні суди, статистика по країні) — ТІЛЬКИ #Moldova;
       - подія за межами Молдови, яка стосується Молдови (рішення ЄС щодо Молдови, кордон, допомога) — #Moldova;
       - подія за межами Молдови, яка Молдови не стосується — країна або регіон латиницею (наприклад, #Ukraine, #Romania, #EU).
       КАТЕГОРИЧНО ЗАБОРОНЕНО ставити хештег країни (наприклад, #Moldova), якщо ти вже поставив хештег конкретного міста! Другі хештеги — тематичні (наприклад, #Україна, #ТимчасовийЗахист, #Кримінал, #ДТП, #Суспільство). Категорично ЗАБОРОНЕНО ставити хештеги #ТимчасовийЗахист або #Україна, якщо в самому тексті новини про це не йдеться. КАТЕГОРИЧНО ЗАБОРОНЕНО ставити хештег #Chisinau, якщо подія не сталася фізично на вулицях Кишинева (не ліпи хештег столиці на всі підряд новини!).
    10. ПОЗНАЧКА «ОНОВЛЕНО»: НЕ додавай «🔄 [ОНОВЛЕНО]» самостійно — система ставить її автоматично.
    11. ПОРЯДОК ЗНАЧКІВ У ЗАГОЛОВКУ: якщо підходить кілька значків, став їх на самому початку заголовка в такому порядку: спершу 🇺🇦, потім 📄, потім текст заголовка. Наприклад: <b>🇺🇦 📄 Уряд продовжив тимчасовий захист для українців</b>
    """
    
    for idx, item in enumerate(batch):
        has_image = "Так" if item.get('image_urls') else "Ні"
        prompt += f"=== НОВИНА {idx+1} ===\nМає картинку: {has_image}\nЗаголовок: {item['title']}\nОпис: {item['description']}\n\n"
    
    prompt += f"""
    Для кожної новини виконай наступні вимоги:
    
    1. ЗАГОЛОВОК: Переклади оригінальний заголовок максимально точно та близько до тексту. КАТЕГОРИЧНО ЗАБОРОНЕНО вигадувати від себе "креатив", метафори чи клікбейт. Заголовок має бути обов'язково виділений тегами <b>.
    
    2. ОБ'ЄМ ТА ПРЯМИЙ ПЕРЕКЛАД (АНТИ-ВОДА):
       - Твоє головне завдання — ПРЯМИЙ ПЕРЕКЛАД наявного тексту. Якщо в оригіналі лише 300 символів — переклади ці 300 символів і зупинись. КАТЕГОРИЧНО ЗАБОРОНЕНО штучно розтягувати текст, додавати "воду", висновки чи контекст, якого немає в оригіналі.
       - ЛІМІТИ ТЕЛЕГРАМА: 
         Якщо "Має картинку: Так" -> суворий ліміт 800 символів. Якщо оригінал довший, стисни головну суть, щоб влізти в цей ліміт.
         Якщо "Має картинку: Ні" -> суворий ліміт 2500 символів. Якщо оригінал довший, передай головну суть до цього ліміту.
       - ОБРІЗАНИЙ ТЕКСТ В RSS: Іноді текст обривається на півслові або закінчується трьома крапками (...) через ліміти сайтів. Якщо бачиш обірване речення в кінці — просто видали його або заверши логічно. КАТЕГОРИЧНО ЗАБОРОНЕНО друкувати фрази з трьома крапками (наприклад, "Вулиця ..."). КАТЕГОРИЧНО ЗАБОРОНЕНО вигадувати неіснуючі імена, цитати, точні цифри чи дати, яких не було в оригіналі.
       
    3. СТРУКТУРА: Дроби текст на короткі абзаци (по 3-4 речення). Для розширених текстів використовуй марковані списки (з символом • або -).
    
    4. TELEGRAM HTML: Використовуй ТІЛЬКИ ці теги: <b>, <i>, <u>, <s>. Ніяких тегів <p>, <br>, <h1>, <li> і ніякої Markdown-розмітки.
    
    5. ФОРМАТ ВИВОДУ: Розділяй готові тексти новин СУВОРО рядком `|||`.
    """
    return prompt

UPDATE_PREFIX = "🔄 [ОНОВЛЕНО]: "
_MODEL_UPDATE_PREFIX_RE = re.compile(r'🔄\s*\[ОНОВЛЕНО\]\s*:?\s*')

def apply_update_prefix(text, is_update):
    """Q-05 п.2: прибирає позначку, якщо модель поставила її сама, і ставить префікс,
    лише коли фільтр визначив новину як оновлення події з історії.
    Підсумковий порядок: <b>🔄 [ОНОВЛЕНО]: 🇺🇦 📄 Заголовок</b>"""
    text = _MODEL_UPDATE_PREFIX_RE.sub('', text).lstrip()
    if not is_update:
        return text
    if text.lower().startswith('<b>'):
        return text[:3] + UPDATE_PREFIX + text[3:]
    return UPDATE_PREFIX + text

# Перевірка перекладу (R-23, 28.11.2026, рішення власника; частина D-25). Заголовок вважається неперекладеним, якщо в
# ньому є румунські літери (ă â î ș ț; ş ţ — ті самі літери в старому кодуванні), російські літери, яких немає
# в українській (ы э ъ ё), або він збігається з оригіналом. Така новина не публікується і повертається в чергу,
# решта новин частини публікується. Інцидент 28.11: резервна 3.5-flash-lite лишила румунський заголовок.
UNTRANSLATED_RO_LETTERS_RE = re.compile(r'[ăâîșțşţĂÂÎȘȚŞŢ]')
UNTRANSLATED_RU_LETTERS_RE = re.compile(r'[ыэъёЫЭЪЁ]')
_POST_TITLE_RE = re.compile(r'\s*<b>(.*?)</b>', re.I | re.S)

def post_title(text):
    """Заголовок готового тексту: перший <b>…</b> на початку, інакше — перший непорожній рядок; без тегів і «ОНОВЛЕНО»."""
    text = text or ''
    m = _POST_TITLE_RE.match(text)
    if m:
        raw = m.group(1)
    else:
        raw = next((line for line in text.splitlines() if line.strip()), '')
    return _MODEL_UPDATE_PREFIX_RE.sub('', html_to_plain(raw)).strip()

def _title_key(title):
    """Для порівняння з оригіналом: без значків, розділових знаків і регістру; «ё» = «е»."""
    return ' '.join(re.sub(r'[^\w]+', ' ', (title or '').casefold().replace('ё', 'е')).split())

def untranslated_title_reason(text, original_title):
    """None — заголовок перекладено; інакше — причина для логу й звіту."""
    title = post_title(text)
    if UNTRANSLATED_RO_LETTERS_RE.search(title):
        return "румунські літери"
    if UNTRANSLATED_RU_LETTERS_RE.search(title):
        return "російські літери"
    key = _title_key(title)
    if key and key == _title_key(original_title):
        return "як в оригіналі"
    return None

DRY_RUN_HEADER = "🧪 <b>ТЕСТ — не опубліковано в каналі</b>\n\n"

def target_chat_id():
    """Куди надсилати пости: у тестовому запуску — в адмін-чат, інакше — в канал."""
    return ADMIN_CHAT_ID if DRY_RUN else TELEGRAM_CHANNEL_ID

def send_admin_html(html_text):
    """Службове повідомлення адміну (HTML), без падіння бота при помилці."""
    if not ADMIN_CHAT_ID:
        logging.info(html_to_plain(html_text))
        return False
    try:
        return execute_telegram_request(f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
                                        {'chat_id': ADMIN_CHAT_ID, 'text': html_text[:4000], 'parse_mode': 'HTML'})
    except Exception as e:
        logging.error(f"Не вдалося надіслати повідомлення адміну: {_mask_token(e)}")
        return False

def _short(text, limit):
    """Скорочує рядок по межі слова (для звітів)."""
    text = str(text or '')
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(' ', 1)[0]
    return (cut if len(cut) > limit * 0.6 else text[:limit]).rstrip(' ,.;:') + '…'

def send_dry_run_filter_report(evaluated, approved_guids, reasons_map, kept_ordered, batch_size=BATCH_SIZE):
    """DRY_RUN: що фільтр залишив і що відкинув (з категоріями) — щоб оцінити зміни промпту."""
    esc = lambda s: html_lib.escape(str(s or ''), quote=False)
    lines = [f"🧪 <b>ТЕСТ: фільтр Gemini</b> ({MODEL_USAGE.get('filter') or '—'})", "",
             f"✅ <b>Залишено {len(kept_ordered)}</b> (у пости підуть перші {batch_size}):"]
    for i, item in enumerate(kept_ordered):
        mark = "🔄 " if item.get('is_update') else ""
        lines.append(f"{i + 1}. {mark}{esc(_short(item['title'], 110))} <i>({esc(item.get('source'))})</i>")
    lines += ["", "✖ <b>Відкинуто:</b>"]
    for idx, item in enumerate(evaluated):
        if item['guid'] not in approved_guids:
            label = reasons_map.get(idx, "у черзі — фільтр не повернув")
            lines.append(f"• [{esc(label)}] {esc(_short(item['title'], 100))}")
    send_admin_html("\n".join(lines))

_TRAILING_HASHTAGS_RE = re.compile(r'(?:\s*#[^\s#<>]+)+\s*$')

def split_trailing_hashtags(text):
    """Відокремлює хештеги в самому кінці тексту (хоч в один рядок, хоч кожен з нового).
    Повертає (текст без хештегів, «#тег1 #тег2» одним рядком). Якщо «хештегів» підозріло
    багато (> 200 символів) — нічого не відокремлює."""
    match = _TRAILING_HASHTAGS_RE.search(text or '')
    if not match or len(match.group(0)) > 200:
        return (text or '').rstrip(), ''
    hashtags = ' '.join(re.findall(r'#[^\s#<>]+', match.group(0)))
    return text[:match.start()].rstrip(), hashtags

def visible_len(html_text):
    """Довжина тексту так, як її рахує Telegram (без HTML-тегів, сутності — один символ)."""
    return len(html_lib.unescape(re.sub(r'<[^>]+>', '', html_text or '')))

# D-30: результат send_to_telegram, коли Telegram не підтвердив відправку (пост міг уже вийти).
# Стаття отримує статус 'uncertain' і більше не надсилається.
SEND_UNCERTAIN = 'uncertain'

def send_to_telegram(text, url, source_name, image_urls=None):
    # 1. ХЕШТЕГИ В КІНЦІ ТЕКСТУ (D-22): беремо лише самі хештеги, а не весь останній абзац —
    # модель інколи ставить їх з нового рядка без порожнього рядка, і тоді «абзацом» ставав увесь текст
    text, hashtags = split_trailing_hashtags(text)
    extracted_tags = f"\n\n{hashtags}" if hashtags else ""

    # Список зображень: None/рядок -> список
    if not image_urls: image_urls = []
    elif isinstance(image_urls, str): image_urls = [image_urls]
    
    crop_msg = "\n\n👉 <i>Деталі за посиланням нижче</i> 👇"

    # D-12: текст від Gemini — у безпечний HTML (екранування & < >, закриті теги)
    text = sanitize_telegram_html(text)
    extracted_tags = sanitize_telegram_html(extracted_tags)

    # D-19: URL і назва джерела — з екрануванням
    safe_url = html_lib.escape(url or '', quote=True)
    safe_source = html_lib.escape(source_name or 'Джерело', quote=False)
    footer = f"{extracted_tags}\n\n🔗 Джерело: <a href=\"{safe_url}\">{safe_source}</a>"
    header = DRY_RUN_HEADER if DRY_RUN else ""

    # 2. ЛІМІТ ТЕКСТУ (D-22): Telegram рахує видимі символи — підпис до фото ≤ 1024, повідомлення ≤ 4096.
    # Бюджет тексту = ліміт (із запасом) − шапка − хештеги − «Джерело»; не менше 300 символів.
    total_limit = 1000 if image_urls else 4000
    budget = max(total_limit - visible_len(header) - visible_len(footer), 300)
    if visible_len(text) > budget:
        # crop_html рахує символи разом із тегами, тож видимий текст гарантовано вкладеться
        text = crop_html(text, budget - visible_len(crop_msg)) + crop_msg

    full_message = f"{header}{text}{footer}"

    if DRY_RUN and not ADMIN_CHAT_ID:
        logging.info(f"🧪 DRY_RUN (ADMIN_CHAT_ID не задано) — пост лише в лозі:\n{full_message}")
        return True

    payload = {'chat_id': target_chat_id()}
    
    # 3. ФОРМАТ: текст | одне фото з підписом | альбом (підпис — до першого фото)
    if len(image_urls) == 0:
        payload['parse_mode'] = 'HTML'
        payload['text'] = full_message
        api_url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    elif len(image_urls) == 1:
        payload['parse_mode'] = 'HTML'
        payload['caption'] = full_message
        payload['photo'] = image_urls[0]
        api_url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendPhoto"
    else:
        media = []
        for idx, img_url in enumerate(image_urls):
            media_item = {'type': 'photo', 'media': img_url}
            if idx == 0: 
                media_item['caption'] = full_message
                media_item['parse_mode'] = 'HTML'
            media.append(media_item)
        payload['media'] = json.dumps(media)
        api_url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMediaGroup"

    # 4. ВІДПРАВКА ТА ЗАХИСТ ВІД ЗЛАМАНОГО HTML
    try: 
        return execute_telegram_request(api_url, payload)
    except TelegramUncertainError as e:
        # D-30: пост міг уже вийти — без повтору і без текстового фолбеку
        logging.warning(f"❓ Telegram не підтвердив відправку, пост міг уже вийти ({e}). Повторно не надсилаємо")
        return SEND_UNCERTAIN
    except Exception as e: 
        # ФОЛБЕК: Якщо відхилено фото/медіагрупу, відправляємо як голий текст
        if len(image_urls) > 0:
            logging.warning(f"⚠️ Telegram відхилив медіа ({e}). Відправляємо як текст...")
            payload_text = {'chat_id': target_chat_id(), 'text': full_message, 'parse_mode': 'HTML'}
            api_url_text = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
            try:
                return execute_telegram_request(api_url_text, payload_text)
            except TelegramUncertainError as text_e:
                logging.warning(f"❓ Telegram не підтвердив відправку тексту, пост міг уже вийти ({text_e}). Повторно не надсилаємо")
                return SEND_UNCERTAIN
            except Exception as text_e:
                logging.error(f"❌ Критична помилка відправки тексту: {text_e}")
                return False
        else:
            logging.error(f"❌ Критична помилка Telegram API: {e}")
            return False

# ================= ТИЖНЕВИЙ ЗВІТ АДМІНУ (I-06) =================
# Надсилається з першого запуску понеділка (UTC) — окремий розклад не потрібен.
# Вручну: GitHub Actions -> «Run Moldova News Bot» -> «weekly_report» (лише звіт, без новин),
# або локально: python main.py --weekly-report. Звіт лише читає БД.
WEEKLY_REPORT_DAYS = 7
OUTCOME_MARKS = {'unavailable': '503', 'quota': '⛽', 'timeout': '⏱', 'bad_response': '⚠️', 'error': '❌'}

def weekly_report_due():
    """Перший запуск понеділка (UTC): сьогодні понеділок і в run_analytics ще немає записів за сьогодні."""
    if DRY_RUN:
        return False
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("""
            SELECT EXTRACT(ISODOW FROM NOW() AT TIME ZONE 'UTC')::int,
                   (SELECT COUNT(*) FROM run_analytics WHERE timestamp >= date_trunc('day', NOW() AT TIME ZONE 'UTC'))
        """)
        weekday, runs_today = cursor.fetchone()
        cursor.close()
        conn.close()
        return weekday == 1 and runs_today == 0
    except Exception as e:
        logging.error(f"Не вдалося перевірити, чи час тижневого звіту: {e}")
        return False

def _pct(part, whole):
    return f"{round(100 * part / whole)}%" if whole else "—"

def build_weekly_report(cursor, days=WEEKLY_REPORT_DAYS, on_demand=False):
    """Тижневий звіт (HTML) за останні `days` днів: запуски, пости по джерелах, причини відхилень,
    моделі Gemini, вичерпані квоти, стан джерел. Лише SELECT."""
    esc = lambda v: html_lib.escape(str(v if v is not None else ''), quote=False)
    since = f"NOW() - make_interval(days => {int(days)})"

    cursor.execute(f"""
        SELECT COUNT(*), COALESCE(SUM(errors_count), 0), COUNT(*) FILTER (WHERE errors_count > 0),
               COALESCE(SUM(tokens_used), 0), COALESCE(AVG(execution_time), 0)
        FROM run_analytics WHERE timestamp >= {since}
    """)
    runs, errors, runs_with_errors, tokens, avg_time = cursor.fetchone()

    cursor.execute(f"""
        SELECT s.name, a.status, COUNT(*),
               COUNT(*) FILTER (WHERE jsonb_typeof(a.image_urls) = 'array' AND jsonb_array_length(a.image_urls) > 0)
        FROM articles a JOIN sources s ON s.id = a.source_id
        WHERE a.created_at >= {since}
        GROUP BY s.name, a.status
    """)
    by_source, by_status = {}, {}
    for name, status, n, photos in cursor.fetchall():
        src = by_source.setdefault(name, {})
        src[status] = src.get(status, 0) + n
        if status == 'sent':
            src['photos'] = src.get('photos', 0) + photos
        by_status[status] = by_status.get(status, 0) + n

    cursor.execute(f"""
        SELECT rejection_reason, COUNT(*) FROM articles
        WHERE status = 'rejected' AND created_at >= {since} GROUP BY rejection_reason
    """)
    reasons = {}
    for raw, n in cursor.fetchall():
        if raw == blacklist.BLACKLIST_REASON:
            reason = raw
        else:
            reason = NO_REASON if raw in (None, '', NO_REASON) else normalize_reason(raw)  # старі причини — до D-04
        reasons[reason] = reasons.get(reason, 0) + n

    cursor.execute(f"""
        SELECT task, model, outcome, COUNT(*), COUNT(DISTINCT (created_at)::date)
        FROM model_calls WHERE created_at >= {since} GROUP BY task, model, outcome
    """)
    model_rows = cursor.fetchall()
    cursor.execute("SELECT MIN(created_at) FROM model_calls")
    calls_since = cursor.fetchone()[0]

    cursor.execute("SELECT name, status, error_count, last_error_log FROM sources ORDER BY name")
    sources = cursor.fetchall()

    # ---------- формування тексту ----------
    today = datetime.datetime.now(datetime.timezone.utc)
    period = f"{(today - datetime.timedelta(days=days)).strftime('%d.%m')} – {today.strftime('%d.%m.%Y')}"
    lines = [f"📅 <b>Тижневий звіт бота (Молдова)</b>{' — на вимогу' if on_demand else ''}",
             f"<i>{period}, час UTC</i>", ""]

    lines.append(f"🚀 Запусків: {runs} | з помилками: {runs_with_errors} (помилок {errors}) | ⏱ у сер. {round(avg_time or 0)} с")
    lines.append(f"🪙 Токени: {int(tokens):,}")
    lines.append("")

    sent = by_status.get('sent', 0)
    photos = sum(v.get('photos', 0) for v in by_source.values())
    lines.append(f"✅ <b>Опубліковано: {sent}</b> (з фото {_pct(photos, sent)})")
    for name, v in sorted(by_source.items(), key=lambda kv: (-kv[1].get('sent', 0), kv[0])):
        extra = []
        if v.get('rejected'): extra.append(f"відхилено {v['rejected']}")
        if v.get('failed'): extra.append(f"не надіслано {v['failed']}")
        if v.get('uncertain'): extra.append(f"не підтверджено {v['uncertain']}")
        sent_n = v.get('sent', 0)
        photo_part = f" (фото {_pct(v.get('photos', 0), sent_n)})" if sent_n else ""
        lines.append(f"▪️ {esc(name)} — {sent_n}{photo_part}{', ' + ', '.join(extra) if extra else ''}")
    total = sum(by_status.values())
    lines.append(f"📦 Зібрано {total} | відхилено {by_status.get('rejected', 0)} | застаріли {by_status.get('expired', 0)}"
                 f" | не надіслано {by_status.get('failed', 0)} | не підтверджено {by_status.get('uncertain', 0)} | у черзі {by_status.get('pending', 0) + by_status.get('processing', 0)}")
    lines.append("")

    rejected_total = sum(reasons.values())
    lines.append(f"✖ <b>Причини відхилень ({rejected_total}):</b>")
    lines.append(" · ".join(f"{esc(r)} {n} ({_pct(n, rejected_total)})" for r, n in sorted(reasons.items(), key=lambda kv: -kv[1])) or "—")
    lines.append("")

    since_note = ""
    if calls_since and calls_since > today.replace(tzinfo=None) - datetime.timedelta(days=days):
        since_note = f" (дані з {calls_since.strftime('%d.%m')})"
    lines.append(f"🤖 <b>Моделі Gemini</b>{since_note}:")
    if not model_rows:
        lines.append("немає даних")
    stats_by = {}
    quota = {}
    for task, model, outcome, n, days_n in model_rows:
        st = stats_by.setdefault(task, {}).setdefault(model, {})
        st[outcome] = st.get(outcome, 0) + n
        if outcome == 'quota':
            q = quota.setdefault(model, [0, 0])
            q[0] += n; q[1] = max(q[1], days_n)
    for task, title in (('filter', 'Фільтр'), ('translate', 'Переклад')):
        models = stats_by.get(task)
        if not models:
            continue
        ok_total = sum(m.get('ok', 0) for m in models.values())
        lines.append(f"<b>{title}</b> (успішних {ok_total}):")
        for model, st in sorted(models.items(), key=lambda kv: -sum(kv[1].values())):
            tries = sum(st.values())
            fails = " · ".join(f"{OUTCOME_MARKS.get(o, o)}×{n}" for o, n in sorted(st.items(), key=lambda kv: -kv[1]) if o != 'ok')
            lines.append(f"▪️ {esc(model.replace('gemini-', ''))} — виконала {_pct(st.get('ok', 0), ok_total)} | "
                         f"спроб {tries}, вдалих {st.get('ok', 0)} ({_pct(st.get('ok', 0), tries)})"
                         f"{' | ' + fails if fails else ''}")
    lines.append("")

    if quota:
        lines.append("⛽ <b>Вичерпані квоти:</b> " + " · ".join(
            f"{esc(m.replace('gemini-', ''))} — у {d} з {days} днів (×{n})" for m, (n, d) in sorted(quota.items(), key=lambda kv: -kv[1][0])))
    elif model_rows:
        lines.append("⛽ Квоти не вичерпувались")
    lines.append("")

    working = [n for n, st, _, _ in sources if st == 'ok']
    lines.append(f"📡 <b>Джерела:</b> працюють {len(working)}")
    for name, status, error_count, last_error in sources:
        if status == 'error':
            lines.append(f"🔴 {esc(name)} — вимкнено через помилки ({error_count}): <code>{esc(_short(last_error, 120))}</code>")
        elif status == 'ok' and error_count:
            lines.append(f"🟡 {esc(name)} — помилок поспіль: {error_count}")
        elif status not in ('ok', 'error'):
            lines.append(f"⚪️ {esc(name)} — {esc(status)} (вимкнено вручну)")
    return "\n".join(lines).strip()

def send_weekly_report(on_demand=False):
    try:
        conn = get_db_connection(read_only=True)
        cursor = conn.cursor()
        report = build_weekly_report(cursor, on_demand=on_demand)
        cursor.close()
        conn.close()
    except Exception as e:
        logging.error(f"Не вдалося сформувати тижневий звіт: {e}")
        return False
    logging.info("📅 Тижневий звіт:\n" + html_to_plain(report))
    return send_admin_html(report)

def main():
    # Лише тижневий звіт (ручний запуск): без збору новин, публікацій і записів у БД
    if '--weekly-report' in sys.argv:
        if not all([TELEGRAM_BOT_TOKEN, ADMIN_CHAT_ID, DATABASE_URL]):
            logging.error("Для звіту потрібні TELEGRAM_BOT_TOKEN, ADMIN_CHAT_ID і DATABASE_URL")
            exit(1)
        exit(0 if send_weekly_report(on_demand=True) else 1)

    # Перевіряємо токени тут, коли скрипт безпосередньо запускається
    if not all([TELEGRAM_BOT_TOKEN, TELEGRAM_CHANNEL_ID, GEMINI_API_KEY, DATABASE_URL]):
        logging.error("Критична помилка: не знайдено базові токени або DATABASE_URL у файлі .env!")
        exit(1)
        
    start_time = time.time()
    if DRY_RUN:
        logging.warning("🧪 DRY_RUN: тестовий запуск — БД лише на читання, пости йдуть в адмін-чат, а не в канал")
    logging.info(f"🤖 Моделі фільтра: {', '.join(FILTER_MODELS)}")
    logging.info(f"🤖 Моделі перекладу: {', '.join(TRANSLATE_MODELS)}")
    weekly_due = weekly_report_due()  # до запису цього запуску в run_analytics
    stats = {
        "timestamp": time.strftime('%Y-%m-%d %H:%M:%S'), 
        "execution_time": 0, 
        "tokens_used": 0,
        "funnel": {"scraped_total": 0, "scraped_by_source": {}, "already_seen": 0, "rejected_by_keywords": 0, "duplicates_removed_by_ai": 0},
        "backlog": {"total_size": 0, "sources": {}}, 
        "published": {"total": 0, "ukraine_priority": 0, "with_images": 0, "text_only": 0, "sources": {}},
        "errors_count": 0, "gemini_retries": 0
    }

    # I-07: моделі, що не відповідали 2 запуски поспіль, — у кінець каскаду (пробна спроба раз на 3 год)
    try:
        apply_model_memory(stats, load_model_memory_rows())
    except Exception as e:
        logging.error(f"Помилка читання пам'яті про моделі (model_calls): {e}")
    
    try:
        scrape_feeds(stats)
        process_backlog(stats)
    except Exception as e:
        logging.error(f"Критична помилка: {e}")
        stats["errors_count"] += 1
        if ADMIN_CHAT_ID:
            requests.post(f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage", 
                          data={'chat_id': ADMIN_CHAT_ID, 'text': f"{'🧪 DRY_RUN — ' if DRY_RUN else ''}⚠️ ALARM: Скрипт впав з помилкою: {_mask_token(e)}"}, timeout=60)
    finally:
        stats["execution_time"] = round(time.time() - start_time, 1)
        stats["gemini_retries"] = MODEL_USAGE["failed_attempts"]
        
        try:
            conn = get_db_connection()
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO run_analytics (execution_time, tokens_used, scraped_total, duplicates_removed, published_total, errors_count)
                VALUES (%s, %s, %s, %s, %s, %s)
            """, (stats["execution_time"], stats["tokens_used"], stats["funnel"]["scraped_total"], stats["funnel"]["duplicates_removed_by_ai"], stats["published"]["total"], stats["errors_count"]))
            
            cursor.execute("DELETE FROM articles WHERE created_at <= NOW() - INTERVAL '30 days'")
            
            conn.commit()
            cursor.close()
            conn.close()
        except Exception as e:
            logging.error(f"Помилка збереження аналітики в БД: {e}")

        # T-22: статистика викликів моделей — окремо, щоб її збій не зачепив основну аналітику
        if MODEL_CALLS:
            try:
                conn = get_db_connection()
                cursor = conn.cursor()
                for c in MODEL_CALLS:
                    cursor.execute(
                        "INSERT INTO model_calls (task, model, outcome, http_code, latency_ms, error) VALUES (%s, %s, %s, %s, %s, %s)",
                        (c['task'], c['model'], c['outcome'], c['http_code'], c['latency_ms'], c['error'])
                    )
                cursor.execute("DELETE FROM model_calls WHERE created_at <= NOW() - INTERVAL '90 days'")
                conn.commit()
                cursor.close()
                conn.close()
            except Exception as e:
                logging.error(f"Помилка збереження статистики моделей: {e}")
            
        send_analytics_to_admin(stats)
        if weekly_due:
            send_weekly_report()

if __name__ == "__main__":
    main()