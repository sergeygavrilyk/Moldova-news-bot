"""T-38 / R-29: чорний список російських ЗМІ.

Новина блокується, коли видання зі списку вказане ЯК ДЖЕРЕЛО: назва (або адреса сайту) стоїть поруч зі словом
цитування («сообщает РБК», «со ссылкой на ТАСС», «transmite TASS») або в тексті є посилання на його сайт.
Проста згадка («Молдова заблокувала сайт Sputnik») новину не блокує.

Список і правило — РЕДАКТОРСЬКА ПОЛІТИКА, погоджена власником 26.12.2026 (docs/BLACKLIST.md). Змінювати лише з ним.
Без мережі, БД і Gemini: лише текст.
"""
import html as html_lib
import re
import unicodedata
from html.parser import HTMLParser
from urllib.parse import urlparse

BLACKLIST_REASON = "Чорний список"  # articles.rejection_reason

# Newsmaker і Radio Moldova дають у RSS лише уривок -> перед публікацією перевіряємо сторінку статті.
# Значення — ознака блоку з текстом САМЕ ЦІЄЇ статті (на сторінці Newsmaker нижче підвантажено й інші статті):
# (тег або None, частина атрибута class або None).
PAGE_CHECK_SOURCES = {
    "Newsmaker": (None, "theme-post-content"),
    "Radio Moldova": ("article", None),
}

# (назва для звіту, написання, написання неоднозначних назв ⚠️ — у лапках або з обмеженнями нижче, сайти). Регістр у назвах важливий.
# Написання — фрагменти регулярних виразів після normalize(): без діакритики, «й» -> «и», «ё» -> «е».
OUTLETS = [
    # --- 1. Заборона мовлення ЄС (Регламент 833/2014, додаток XV) ---
    ("RT", r"Russia Today", r"RT", ["rt.com"]),
    ("Sputnik", r"Sputnik(?![ -]V\b)", r"Спутник(?:а|у|е|ом)?", ["sputniknews.com", "sputniknews.ru", "sputnik.md", "radiosputnik.ru"]),
    ("РИА Новости Крым", r"РИА \"?Новости\"? Крым", None, ["crimea.ria.ru"]),
    ("РИА Новости", r"РИА \"?Новости|RIA Novosti", None, ["ria.ru"]),
    ("РИА ФАН", r"РИА \"?ФАН|Федеральн\w+ агентств\w+ новостей", None, ["riafan.ru"]),
    ("Известия", r"Izvesti(?:y)?a", r"Извести(?:я|и|ям|ями|ях)", ["iz.ru"]),
    ("Российская газета", r"Российск\w+ газет\w+|Ross?i[iy]?skaya Gazeta", None, ["rg.ru"]),
    ("Лента.ру", r"Лент\w\.ру|Lenta\.ru", None, ["lenta.ru"]),
    ("Первый канал", r"Pervii Canal|Pervyi Kanal", r"Перв\w+ канал\w*", ["1tv.ru"]),
    ("Россия 1", r"Rossiya 1", r"Росси\w[ -]1", []),
    ("Россия 24", r"Rossiya 24", r"Росси\w[ -]24", []),
    ("РТР-Планета", r"РТР[ -]Планет\w+|RTR[ -]Planeta", None, ["rtr-planeta.com"]),
    ("НТВ", r"НТВ", r"NTV", ["ntv.ru"]),
    ("РЕН ТВ", r"РЕН[ -]ТВ|REN[ -]TV", None, ["ren.tv"]),
    ("ТВ Центр", r"ТВ[ -]Центр\w*|ТВЦ", None, ["tvc.ru"]),
    ("Царьград", r"Царьград\w*|Tsargrad", None, ["tsargrad.tv"]),
    ("Спас", None, r"Спас", ["spastv.ru"]),
    ("Красная звезда / Звезда", None, r"(?:Красн\w+ [Зз]везд(?:а|ы|е|у|ои)|Звезд(?:а|ы|е|у|ои))", ["redstar.ru", "tvzvezda.ru", "radiozvezda.ru"]),
    ("EADaily", r"EADaily|Eur[Aa]sia Daily", None, ["eadaily.com"]),
    ("Фонд стратегической культуры", r"Фонд\w* стратегическ\w+ культур\w+|Strategic Culture Foundation", None, ["strategic-culture.su"]),
    ("Fondsk", r"Fondsk", None, ["fondsk.ru"]),
    ("NewsFront", r"News ?Front", None, ["news-front.su", "news-front.info"]),
    ("RuBaltic", r"RuBaltic|Рубалтик\w*", None, ["rubaltic.ru"]),
    ("SouthFront", r"SouthFront", None, ["southfront.press"]),
    ("Катехон", r"Katehon|Катехон\w*", None, ["katehon.com"]),
    ("New Eastern Outlook", r"New Eastern Outlook", None, ["journal-neo.su"]),
    ("Oriental Review", r"Oriental Review", None, ["orientalreview.su"]),
    ("Voice of Europe", r"Voice of Europe", None, ["voiceofeurope.com"]),
    # --- 2. Інші санкції ЄС ---
    ("Readovka", r"Readovka", None, ["readovka.news"]),
    ("Euromore", r"Euromore", None, []),
    ("African Initiative", r"African Initiative|Африканск\w+ инициатив\w+", None, []),
    ("ИнфоРос", r"ИнфоРос\w*|Info[Rr]os", None, []),
    ("Медиагруппа «Патриот»", r"[Мм]едиагрупп\w+ \"?Патриот", None, []),
    ("Россия сегодня", r"Rossiya Segodnya", r"Росси\w [Сс]егодня", []),
    ("ТВ-Новости", r"ТВ-Новости|TV-Novosti", None, []),
    # --- 3. Сайт заблокувала СІБ Молдови (2023–2024) ---
    ("ТАСС", r"ТАСС|TASS", None, ["tass.ru", "tass.com"]),
    # Інтерфакс-Україна (interfax.com.ua) — українське агентство, не блокується
    ("Интерфакс", r"Интерфакс\w*\b(?![ -]*\"?[ -]*Укр)|Interfax\b(?![ -]*Ukr)", None, ["interfax.ru"]),
    ("Комсомольская правда", r"Комсомольск\w+ правд\w+|Komsomolskaya Pravda", None, ["kp.ru", "kp.md"]),
    ("Аргументы и факты", r"Аргумент\w+ и факт\w+|АиФ|Argument[yi] i Fakt[yi]", None, ["aif.ru", "aif.md"]),
    ("Московский комсомолец", r"Московск\w+ комсомол\w+|МК|Moskovsk\w+ Komsomolets", None, ["mk.ru"]),
    ("Правда.ру", r"Правд\w\.ру|Pravda\.ru", None, ["pravda.ru"]),
    ("Regnum", r"Regnum|REGNUM|Регнум", None, ["regnum.ru"]),
    ("Парламентская газета", r"Парламентск\w+ газет\w+", None, ["pnp.ru"]),
    ("Независимая газета", r"Независим\w+ газет\w+|Nezavisimaya Gazeta", None, ["ng.ru"]),
    ("ВГТРК", r"ВГТРК|VGTRK", None, ["vgtrk.ru", "vgtrk.com"]),
    ("Вести", r"Вести\b(?!\.ua| Укр)", None, ["vesti.ru", "radiovesti.ru"]),
    ("Смотрим", r"Смотрим", None, ["smotrim.ru"]),
    ("Маяк", None, r"Маяк(?:а|у|е|ом)?", ["radiomayak.ru"]),
    ("МИР", r"(?:МИР|Мир|MIR) ?24", r"(?:МИР|Мир)", ["mir24.tv", "mirtv.ru"]),
    ("Пятый канал", None, r"Пят\w+ канал\w*", ["5-tv.ru"]),
    ("Москва 24", r"Москв\w 24", None, ["m24.ru"]),
    ("360", None, r"360", ["360tv.ru"]),
    ("ПолитНавигатор", r"Полит[Нн]авигатор\w*|Polit[Nn]avigator", None, ["politnavigator.net", "politnavigator.news"]),
    ("Крымская газета", r"Крымск\w+ газет\w+", None, ["gazetacrimea.ru"]),
    ("Крым 24", r"Крым 24", None, ["crimea24tv.ru"]),
    # --- 4. Інші російські ЗМІ ---
    # РБК-Україна (rbc.ua) — українське видання, не блокується
    ("РБК", r"РБК\b(?![ -]*\"?[ -]*Укр)|RB[CK]\b(?![ -]*Ukr)", None, ["rbc.ru"]),
    ("Коммерсантъ", r"Коммерсант\w*|Kommersant", None, ["kommersant.ru"]),
    # «Молдавские ведомости» (vedomosti.md) — молдовське видання, у список не входить
    ("Ведомости", r"(?<!Молдавские )(?<!Молдавских )Ведомост\w+|Vedomosti\b(?!\.md)", None, ["vedomosti.ru"]),
    ("Газета.Ru", r"Газет\w\.(?:[Rr]u|ру)|Gazeta\.ru", None, ["gazeta.ru"]),
    ("Взгляд", None, r"Взгляд(?:а|у|е|ом)?", ["vz.ru"]),
    ("Life", None, r"(?:Life|LIFE)", ["life.ru"]),
    ("URA.RU", r"U[Rr][Aa]\.(?:RU|[Rr]u)", None, ["ura.news"]),
    ("Украина.ру", r"Украин\w\.ру|Ukraina\.ru", None, ["ukraina.ru"]),
    ("Mash", None, r"(?:Mash|MASH)", []),
    ("Baza", None, r"(?:Baza|BAZA)", []),
    ("SHOT", None, r"(?:SHOT|Shot)", []),
    ("Рыбарь", r"Рыбар[ьяюе]|Rybar", None, []),
    # --- 5. Незалежні ЗМІ у вигнанні (рішення власника 26.12.2026: «Також блокуй») ---
    ("Meduza", r"Meduza|Медуз\w+", None, ["meduza.io"]),
    ("The Moscow Times", r"(?:The )?Moscow Times", None, ["themoscowtimes.com"]),
    ("Новая газета Европа", r"Нов\w+ газет\w+\"?\.? Европ\w+|Novaya Gazeta Europe", None, ["novayagazeta.eu"]),
    ("Дождь", None, r"Дожд(?:ь|я|ю|е|ем)", ["tvrain.tv", "tvrain.ru"]),
    ("The Insider", r"The Insider", None, ["theins.ru", "theins.press"]),
    ("Медиазона", r"Медиазон\w+|Mediazona", None, ["zona.media"]),
    ("Важные истории", r"Важн\w+ истори\w+", None, ["istories.media"]),
]

_QUOTES = dict.fromkeys(map(ord, "«»“”„‟‹›″"), '"')
_DASHES = dict.fromkeys(map(ord, "‐‑‒–—−"), "-")
_INVISIBLE = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff\u00ad"))


def normalize(text):
    """Один вигляд для тексту й написань: без діакритики (ș -> s, й -> и), лапки -> ", тире -> -, пробіли -> один."""
    text = unicodedata.normalize("NFD", text or "")
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = text.translate({**_QUOTES, **_DASHES, **_INVISIBLE})
    return re.sub(r"\s+", " ", text)


# Слова цитування, після яких іде назва видання (усі форми слів із docs/BLACKLIST.md)
_CITE_BEFORE = normalize("|".join([
    r"в интервью", r"по информации", r"conform", r"declarat pentru",  # додано 26.12.2026, 19:02 (R-29)
    r"сообща\w+", r"сообщил\w*", r"сообщен\w*", r"переда[ею]т", r"передал\w*", r"пиш[еу]т", r"писал\w*", r"написал\w*",
    r"цитиру\w+", r"рассказа\w+", r"рассказыва\w+", r"заяви\w+", r"заявля\w+", r"по данным",
    r"transmit\w*", r"transmis\w*", r"scri[ue]\w*", r"scris", r"relat(?:eaza|at|ata|eza)", r"potrivit", r"citat[aei]? de", r"cu referire la",
    r"report(?:s|ed)?(?: by)?", r"according to", r"citing", r"cited by", r"told",
]))
# Слова цитування одразу після назви видання («ТАСС сообщает», «TASS transmite»)
_CITE_AFTER = normalize("|".join([
    r"сообща[ею]т", r"сообщил\w*", r"переда[ею]т", r"передал\w*", r"пиш[еу]т", r"писал\w*", r"написал\w*", r"цитиру[ею]т",
    r"рассказал\w*", r"заявил\w*",
    r"(?:a )?transmi(?:te|s)", r"(?:a )?scri(?:e|s)", r"relateaza", r"a relatat", r"report(?:s|ed)",
]))
# Слова, що можуть стояти між словом цитування й назвою («передает агентство ТАСС», «сообщили в РБК»)
_DESCRIPTOR = normalize("|".join([
    r"в", r"из", r"российск\w+", r"государственн\w+", r"независим\w+", r"информационн\w+", r"новостн\w+", r"делов\w+",
    r"(?:информ|инфо)?агентств\w*", r"издани\w+", r"интернет-издани\w+", r"газет\w+", r"телеканал\w*", r"канал\w*",
    r"(?:телеграм|telegram)-?\s?канал\w*", r"портал\w*", r"сайт\w*", r"журнал\w*", r"радио\w*", r"сми", r"интервью", r"эфире", r"комментарии",
    r"корреспондент\w*", r"источник\w*",
    r"agenti[aei]\w*", r"de", r"presa", r"stiri", r"rus[ae]\w*", r"publicati\w+", r"ziar\w+", r"post\w+", r"canal\w+", r"portal\w+", r"site-ul\w*",
    r"televiziun\w+", r"catre", r"pentru", r"in",
    r"the", r"russian?", r"russia's", r"state(?:-run|-owned)?", r"news", r"agency", r"newspaper", r"outlet", r"channel", r"broadcaster",
    r"independent", r"media", r"website",
]))
_WORD = r"[\w.\-]+"
_GAP = rf"(?:\s+\"?(?i:{_DESCRIPTOR})(?=[\s\"]))*"                    # лише описові слова
_AND = rf"(?:\s+\"?{_WORD}(?:\s{_WORD})?\"?\s+(?i:и|si|and)(?=\s))?"   # «сообщают Reuters и ТАСС»
_BEFORE = rf"(?<!\w)(?i:{_CITE_BEFORE}){_AND}{_GAP}\s+\"?"
_BEFORE_LINK = rf"(?<!\w)(?i:{normalize('со ссылкой на')})(?:\s+\"?{_WORD}\"?){{0,3}}?\s+\"?"  # «со ссылкой на источник в ТАСС»
_AFTER = rf"\"?\s+(?i:{_CITE_AFTER})(?!\w)"
_SITE_PREFIX = r"(?:https?://)?(?:[\w\-]+\.)*"


# ⚠️ без лапок (R-29, 26.12.2026 19:02). Після слова цитування — усі ⚠️, крім:
_ONLY_QUOTED = {"НТВ"}                       # латинське NTV — ще й турецький і молдовський канали («НТВ» кирилицею ловиться завжди)
_ONLY_WITH_KIND = {"360"}                    # число: лише «телеканал 360»
# Перед словом цитування («Звезда сообщила», «Дождь передает») звичайне слово двозначне: лише «телеканал Дождь сообщает»
_COMMON_WORDS = {"Sputnik", "Спас", "Красная звезда / Звезда", "Маяк", "МИР", "360", "Взгляд", "Life", "Baza", "Дождь"}
_KIND = normalize(r"(?:телеканал\w*|канал\w*|(?:телеграм|telegram)-?\s?канал\w*|радио\w*|газет\w+|издани\w+|портал\w*|агентств\w*|телекомпани\w+"
                  r"|canalul\w*|postul\w*|publicatia|ziarul|channel|outlet|newspaper)")
# «Директор ТАСС заявил», «бывший сотрудник RT рассказал» — це про людину, а не посилання на видання (правило 2)
_PERSON = normalize(r"(?:\w*директор\w*|главред\w*|\w*редактор\w*|журналист\w*|сотрудни\w+|основател\w+|глав[аыуе]|ведущ\w+|\w*секретар\w+"
                    r"|director\w*|editor\w*|redactor\w*|jurnalist\w*|journalist\w*|angajat\w*|employee\w*|fondator\w*|founder\w*)")
_PERSON_BEFORE = re.compile(rf"(?<!\w)(?i:{_PERSON}){_GAP}\s+\"?$")


def _compile(label, free, quoted, domains):
    names = []
    if free:
        names.append(rf"(?:{normalize(free)})(?!\w)")
    if domains:
        names.append(_SITE_PREFIX + "(?i:" + "|".join(re.escape(d) for d in domains) + r")(?![\w\-])(?!\.\w)")
    patterns = []
    if names:
        name = "(?:" + "|".join(names) + ")"
        patterns += [rf"(?:{_BEFORE}|{_BEFORE_LINK}){name}", rf"(?<![\w.\-]){name}{_AFTER}"]
    if quoted:
        in_quotes = rf"\"(?:{normalize(quoted)})\""
        before = _BEFORE.removesuffix(r'\"?')
        before_link = _BEFORE_LINK.removesuffix(r'\"?')
        patterns += [rf"(?:{before}|{before_link}){in_quotes}", rf"{in_quotes}\s+(?i:{_CITE_AFTER})(?!\w)"]
        if label not in _ONLY_QUOTED:
            bare = rf"(?:{normalize(quoted)})(?![\w.\-]*\w)"
            if label == "Baza":
                bare += r"(?! de\b| mil)"  # румунське «baza de date», «baza militară»
            kind = rf"(?i:{_KIND})\s+"
            patterns.append(rf"(?:{before}|{before_link}){kind if label in _ONLY_WITH_KIND else ''}{bare}")
            patterns.append(rf"(?<!\w){kind if label in _COMMON_WORDS else ''}{bare}\s+(?i:{_CITE_AFTER})(?!\w)")
    return [re.compile(p) for p in patterns]


def _is_cited(patterns, text):
    """Чи є в тексті посилання на видання; «директор ТАСС заявил» пропускаємо і шукаємо далі."""
    return any(not _PERSON_BEFORE.search(text[max(0, m.start() - 120):m.start()]) for p in patterns for m in p.finditer(text))


_COMPILED = [(label, _compile(label, free, quoted, domains)) for label, free, quoted, domains in OUTLETS]
_SITES = [(d, label) for label, _, _, domains in OUTLETS for d in domains]
_HREF_RE = re.compile(r"<a\b[^>]*?\bhref\s*=\s*[\"']([^\"']+)[\"']", re.I)
_BLOCK_TAG_RE = re.compile(r"</?(?:p|div|li|ul|ol|br|h\d|blockquote|figure|figcaption|tr|td|table|section)\b[^>]*>", re.I)


def strip_tags(raw):
    """HTML -> текст. Межа абзацу стає крапкою, щоб слово цитування не «склеїлось» з назвою з іншого абзацу."""
    text = _BLOCK_TAG_RE.sub(" . ", raw or "")
    return html_lib.unescape(re.sub(r"<[^>]+>", "", text))


def _linked_outlet(raw_html):
    for href in _HREF_RE.findall(raw_html or ""):
        try:
            host = (urlparse(html_lib.unescape(href).strip()).hostname or "").lower()
        except ValueError:
            continue
        for domain, label in _SITES:
            if host == domain or host.endswith("." + domain):
                return label
    return None


def cited_outlet(*parts):
    """Назва видання з чорного списку, на яке новина посилається як на джерело, або None. parts — текст чи HTML."""
    for part in parts:
        if not part:
            continue
        label = _linked_outlet(part)
        if label:
            return label
        text = normalize(strip_tags(part))
        for label, patterns in _COMPILED:
            if _is_cited(patterns, text):
                return label
    return None


def entry_full_text(entry):
    """Повний текст новини з RSS (content:encoded), якщо стрічка його дає (Point MD, Moldovalive)."""
    return " ".join(c.get("value") or "" for c in (entry.get("content") or []))


_VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}


class _FirstBlock(HTMLParser):
    """Збирає HTML першого елемента з потрібним тегом / класом."""
    def __init__(self, tag, css):
        super().__init__(convert_charrefs=False)
        self.want_tag, self.want_css = tag, css
        self.block_tag, self.depth, self.done, self.out = None, 0, False, []

    def handle_starttag(self, tag, attrs):
        if self.done:
            return
        if self.block_tag is None:
            css = dict(attrs).get("class") or ""
            if tag not in _VOID_TAGS and (not self.want_tag or tag == self.want_tag) and (not self.want_css or self.want_css in css):
                self.block_tag, self.depth = tag, 1
            return
        if tag == self.block_tag:
            self.depth += 1
        self.out.append(self.get_starttag_text() or "")

    def handle_startendtag(self, tag, attrs):
        if self.block_tag and not self.done:
            self.out.append(self.get_starttag_text() or "")

    def handle_endtag(self, tag):
        if self.block_tag is None or self.done:
            return
        if tag == self.block_tag:
            self.depth -= 1
            if self.depth == 0:
                self.done = True
                return
        self.out.append(f"</{tag}>")

    def handle_data(self, data):
        if self.block_tag and not self.done:
            self.out.append(data)

    def handle_entityref(self, name):
        self.handle_data(f"&{name};")

    def handle_charref(self, name):
        self.handle_data(f"&#{name};")


def article_html(source, page_html):
    """HTML тексту статті зі сторінки джерела з PAGE_CHECK_SOURCES; None — блок не знайдено (сайт змінив верстку)."""
    parser = _FirstBlock(*PAGE_CHECK_SOURCES[source])
    parser.feed(re.sub(r"<(script|style)\b.*?</\1>", "", page_html or "", flags=re.I | re.S))
    block = "".join(parser.out)
    return block if strip_tags(block).strip(" .\n\t") else None
