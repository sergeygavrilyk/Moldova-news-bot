# Чорний список російських ЗМІ

> Погоджено власником 26.12.2026, 18:48 (R-29). Код — `blacklist.py`. Це редакторська політика: список, назви й правило змінювати лише за дослівним «так» власника (AI_RULES §2, §2.1 п. 1).

## Правило

1. Новина блокується, якщо видання зі списку вказане **як джерело**: у тексті є посилання на його сайт або назва (чи адреса сайту) стоїть поруч зі словом цитування.
   - російською: сообщает, передает, пишет, со ссылкой на, по данным, цитирует, рассказали, заявили (кому)
   - румунською: transmite, scrie, relatează, potrivit, citat de, cu referire la
   - англійською: reports, according to, citing, told
2. Проста згадка новину не блокує («Молдова заблокувала сайт Sputnik», «ЄС запровадив санкції проти директора RT»).
3. Неоднозначні назви (⚠️) рахуються лише **в лапках** разом зі словом цитування або за адресою сайту.
4. Перевіряє код, а не Gemini. Промпт фільтра не змінюється.
5. Заблокована новина зберігається в `articles` зі статусом `rejected` і причиною «Чорний список», без вектора: та сама подія з дозволеного джерела не стає «дублем» заблокованої.

## Де перевіряється

| Джерело | Коли | Що читається |
|---|---|---|
| Усі | під час збору (`scrape_feeds`) | заголовок, опис і `content:encoded`, якщо є (Point MD, Moldovalive — повний текст) |
| Newsmaker, Radio Moldova | перед публікацією (`pick_batch`) | сторінка статті, лише блок із текстом цієї статті (`PAGE_CHECK_SOURCES`) |

Сторінка не відкрилась або верстка інша → новина виходить, у звіті рядок «⚠️ Чорний список: сторінку статті не вдалося перевірити». Замість заблокованої новини береться наступна схвалена.

## Список

**1. Заборона мовлення ЄС (Регламент 833/2014, додаток XV).** RT ⚠️ (Russia Today — без лапок), Sputnik (Спутник ⚠️), РИА Новости, РИА ФАН, Известия ⚠️ (Izvestia — без лапок), Российская газета, Лента.ру, Первый канал ⚠️, Россия 1 ⚠️, Россия 24 ⚠️, РТР-Планета, НТВ (NTV ⚠️), РЕН ТВ, ТВ Центр, Царьград, Спас ⚠️, Красная звезда ⚠️ / Звезда ⚠️, EADaily, Фонд стратегической культуры, Fondsk, NewsFront, RuBaltic, SouthFront, Катехон, New Eastern Outlook, Oriental Review, Voice of Europe.

**2. Інші санкції ЄС.** Readovka, Euromore, African Initiative, ИнфоРос, медиагруппа «Патриот», «Россия сегодня» ⚠️, ТВ-Новости.

**3. Сайт заблокувала СІБ Молдови (2023–2024).** ТАСС, Интерфакс, Комсомольская правда, Аргументы и факты, Московский комсомолец, Правда.ру, Regnum, Парламентская газета, Независимая газета, ВГТРК, Вести, Смотрим, Маяк ⚠️, МИР ⚠️, Пятый канал ⚠️, Москва 24, 360 ⚠️, ПолитНавигатор, РИА Новости Крым, Крымская газета, Крым 24.

**4. Інші російські ЗМІ.** РБК, Коммерсантъ, Ведомости, Газета.Ru, Взгляд ⚠️, Life ⚠️, URA.RU, Украина.ру, Mash ⚠️, Baza ⚠️, SHOT ⚠️, Рыбарь.

**5. Незалежні ЗМІ у вигнанні** (власник, 26.12.2026: «Також блокуй»). Meduza, The Moscow Times, Новая газета Европа, Дождь ⚠️, The Insider, Медиазона, Важные истории.

Сайти кожного видання — у `blacklist.py` (`OUTLETS`).

## Не блокуються

- Українські: РБК-Україна (rbc.ua), Інтерфакс-Україна (interfax.com.ua), Українська правда.
- Молдовські: «Молдавские ведомости» (vedomosti.md), NTV Moldova.
- Радіо Свобода, Настоящее Время, Radio Europa Liberă Moldova: це американський мовник RFE/RL, а не російські ЗМІ.

## Джерела переліку

- Рада ЄС: https://www.consilium.europa.eu/en/policies/sanctions-against-russia/ (дата сторінки 23.07.2026)
- Єврокомісія: https://commission.europa.eu/topics/eu-solidarity-ukraine/eu-sanctions-against-russia-following-invasion-ukraine/sanctions-against-individuals-companies-and-organisations_en
- Readovka, 14.12.2026: https://www.consilium.europa.eu/en/press/press-releases/2026/12/14/russian-hybrid-threats-eu-lists-eight-individuals-and-three-entities-over-information-manipulation-and-interference-fimi/
- Хронологія санкцій ЄС: https://www.consilium.europa.eu/en/policies/sanctions-against-russia/timeline-sanctions-against-russia/
- СІБ, 30.10.2023: https://www.zdg.md/stiri/lista-celor-31-de-site-uri-care-altereaza-spatiul-informational-directorul-sis-a-cerut-blocarea-accesului-utilizatorilor-din-r-moldova/
- СІБ, 24.10.2023: https://www.orange.md/ro/noutate/site-uri-care-publica-informatii-false-in-contextul-starii-de-urgenta-au-fost-blocate--24-10-2023
- СІБ, вересень 2024: https://newsmaker.md/rus/novosti/v-moldove-zablokiruyut-esche-sem-saytov-po-trebovaniyu-sib

Повний текст додатка XV в EUR-Lex прочитати не вдалося, групу 1 зведено зі сторінок Ради ЄС і Єврокомісії. Адреси сайтів, яких немає в списках СІБ, вказано за загальновідомими даними.
