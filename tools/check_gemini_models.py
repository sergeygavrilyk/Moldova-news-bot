"""Перевірка, які моделі Gemini реально відповідають для ключа GEMINI_API_KEY (T-16, R-23).

Список моделей: якщо MODELS_TO_CHECK порожній — береться з Google API (ListModels): моделі з generateContent,
у назві яких є flash, lite, gemma або gemini-4 (без image/tts/audio/live/embedding тощо), КРІМ моделей, які вже
використовує бот (BOT_MODELS): їхня статистика є в model_calls, а кожен запит з'їдає їхні 20 запитів на добу (R-24).
Інакше — заданий список (тоді перевіряються й моделі бота).
Кожній моделі — ATTEMPTS коротких запитів (переклад заголовка, ≈50 токенів) з паузою PAUSE_SECONDS між ними.
Це витрачає ATTEMPTS запитів з денної квоти кожної моделі. Нічого не публікує і не пише в БД.

Результат: таблиця в лозі і в Job Summary (вкладка Summary запуску) + анотація ::notice.
Ключ не виводиться: передається в заголовку, у тексті помилок маскується.
Запуск — лише вручну і лише після «так» власника (R-19).
"""
import json
import os
import re
import statistics
import sys
import time

import requests

KEY = os.getenv("GEMINI_API_KEY")
MODELS = [m.strip() for m in os.getenv("MODELS_TO_CHECK", "").split(",") if m.strip()]
ATTEMPTS = int(os.getenv("ATTEMPTS") or 3)
PAUSE_SECONDS = float(os.getenv("PAUSE_SECONDS") or 20)
TIMEOUT_SECONDS = 60
BASE = "https://generativelanguage.googleapis.com/v1beta"

INCLUDE = ("flash", "lite", "gemma", "gemini-4")
EXCLUDE = ("image", "tts", "audio", "live", "embed", "robotics", "computer-use", "aqa")
# Моделі бота (main.py) і колишня модель фільтра — не перевіряти за замовчуванням
BOT_MODELS = {"gemini-3.6-flash", "gemini-3.8-flash", "gemini-3-flash-preview",
              "gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "gemma-4-31b-it", "gemini-4-hydrogen"}

# Реальний заголовок Radio Moldova 28.11.2026 — видно і доступність, і чи модель перекладає заголовок
PROMPT = ("Переклади українською мовою цей заголовок новини. Відповідай лише перекладом, без пояснень: "
          "Ucraina anunță un atac la peste 1.200 de kilometri de graniță, asupra infrastructurii petroliere rusești")


def mask(text):
    return text.replace(KEY, "***") if KEY and text else (text or "")


def list_models():
    """Назви моделей з ListModels (без префікса models/), що підтримують generateContent."""
    names, token = [], None
    while True:
        params = {"pageSize": 1000}
        if token:
            params["pageToken"] = token
        r = requests.get(f"{BASE}/models", headers={"x-goog-api-key": KEY}, params=params, timeout=60)
        r.raise_for_status()
        data = r.json()
        for m in data.get("models", []):
            name = m.get("name", "").removeprefix("models/")
            low = name.lower()
            if ("generateContent" in m.get("supportedGenerationMethods", [])
                    and any(k in low for k in INCLUDE) and not any(k in low for k in EXCLUDE)
                    and name not in BOT_MODELS):
                names.append(name)
        token = data.get("nextPageToken")
        if not token:
            return sorted(set(names))


def call_once(model):
    body = {
        "contents": [{"parts": [{"text": PROMPT}]}],
        "generationConfig": {"temperature": 0, "maxOutputTokens": 512},
    }
    started = time.time()
    try:
        r = requests.post(f"{BASE}/models/{model}:generateContent", headers={"x-goog-api-key": KEY},
                          json=body, timeout=TIMEOUT_SECONDS)
    except requests.Timeout:
        return {"ok": False, "code": "timeout", "sec": round(time.time() - started, 1), "detail": "timeout"}
    except Exception as e:
        return {"ok": False, "code": "error", "sec": round(time.time() - started, 1), "detail": type(e).__name__}
    sec = round(time.time() - started, 1)
    if r.status_code == 200:
        try:
            parts = r.json()["candidates"][0]["content"].get("parts", [])
            answer = " ".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
        except Exception:
            answer = ""
        return {"ok": True, "code": 200, "sec": sec, "detail": answer[:90] or "(порожньо)"}
    text = mask(r.text)
    try:
        err = r.json().get("error", {})
        detail = f"{err.get('status', '')} {err.get('message', '')[:100]}".strip()
    except Exception:
        detail = text[:120]
    quota = re.findall(r'"quotaValue":\s*"?(\d+)', text)
    if quota:
        detail += f" | ліміт: {', '.join(sorted(set(quota)))}"
    return {"ok": False, "code": r.status_code, "sec": sec, "detail": detail}


def summarize(model, tries):
    ok = [t for t in tries if t["ok"]]
    fails = [str(t["code"]) for t in tries if not t["ok"]]
    answer = ok[-1]["detail"] if ok else (tries[-1]["detail"] if tries else "")
    return {
        "model": model,
        "ok": f"{len(ok)}/{len(tries)}",
        "fails": ", ".join(fails) or "—",
        "ok_sec": statistics.median(t["sec"] for t in ok) if ok else "—",
        "answer": answer,
    }


def main():
    if not KEY:
        print("::error::GEMINI_API_KEY не задано")
        sys.exit(1)
    models = MODELS
    if not models:
        try:
            models = list_models()
        except Exception as e:
            print(f"::error::Не вдалося отримати список моделей: {type(e).__name__} {mask(str(e))[:200]}")
            sys.exit(1)
    print(f"Моделей: {len(models)}, спроб на модель: {ATTEMPTS}, пауза: {PAUSE_SECONDS:g} с")
    print("\n".join(models))

    # Спроби по колу (модель 1, 2, … , потім знову 1, 2, …): кожна модель отримує спроби в різний час
    tries = {m: [] for m in models}
    for attempt in range(ATTEMPTS):
        for m in models:
            t = call_once(m)
            tries[m].append(t)
            print(f"[{attempt + 1}/{ATTEMPTS}] {m:<34} {'OK ' if t['ok'] else 'ERR'} {t['code']!s:<7} {t['sec']:>5}s  {t['detail']}")
        if attempt < ATTEMPTS - 1:
            time.sleep(PAUSE_SECONDS)

    rows = sorted((summarize(m, tries[m]) for m in models),
                  key=lambda r: (-int(r["ok"].split("/")[0]), r["model"]))
    table = ("| Модель | Відповіла | Помилки | Сек (медіана успішних) | Відповідь / помилка |\n|---|---|---|---|---|\n"
             + "\n".join(f"| `{r['model']}` | {r['ok']} | {r['fails']} | {r['ok_sec']} | "
                         f"{str(r['answer']).replace('|', '/').replace(chr(10), ' ')} |" for r in rows))
    print("\n" + table)
    summary = os.getenv("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write(f"## Перевірка моделей Gemini ({ATTEMPTS} спроби, пауза {PAUSE_SECONDS:g} с)\n\n{table}\n")
    compact = json.dumps([[r["model"], r["ok"], r["fails"]] for r in rows], ensure_ascii=False)
    print(f"::notice title=gemini-models::{compact}")


if __name__ == "__main__":
    main()
