"""Checks of the language data itself. The only test module with non-English text."""

import dataclasses
from datetime import date, datetime

import pytest

from klepa_core import set_before
from klepa_core.called import (
    asks,
    asks_for,
    called,
    called_all,
    chooses_family,
    is_name_of,
    is_of_noting,
    is_plain_list,
    only_says,
    says_family,
    says_for_all,
    speaks_for,
)
from klepa_core.host.out_of_sight import _of_one_kind
from klepa_core.host.tools import _stems, names, same_but_for_the_time
from klepa_core.kept import day_word, span, timeless, times
from klepa_core.knowledge import Said
from klepa_core.locale import NUMBERED, available_locales, load_locale
from klepa_core.modules import card as card_module
from klepa_core.modules.bundle import read_bundle
from klepa_core.modules.card import Card
from klepa_core.modules.desk import SHIPPED, ships
from klepa_core.modules.released import RELEASED
from klepa_core.not_told import NOT_TOLD, without
from klepa_core.rounds.own import stands_in
from klepa_core.rounds.question import refused
from klepa_core.search import find, index_names, index_pages
from klepa_core.set_before import Unsaid, of_said
from klepa_core.spaces import is_private_caption
from klepa_core.still_says import gives_away, keeps_it_to_themselves, of_a_present, says_more
from klepa_core.week_check import has_trace, says_day
from test_memory_tools import OWNER, call, turn
from test_moved_by_a_filing import filing, texts, there
from test_notice_after_chat import chat  # noqa: F401  (fixture)
from test_plan_tools import box, mem  # noqa: F401  (fixtures)


@pytest.mark.parametrize(
    ("caption", "private"),
    [
        ("только для меня", True),
        ("Только для меня: анализы", True),
        ("Лично!", True),
        ("это личное", True),
        ("отлично, вот документы", False),
        ("наличные", False),
        ("удостоверение личности", False),
        ("личные фото", True),
        ("личный паспорт", True),
        ("личная переписка", True),
    ],
)
def test_russian_private_keywords(caption, private):
    assert is_private_caption(caption, load_locale("ru").private_keywords) is private


@pytest.mark.parametrize(
    ("code", "caption", "private"),
    [
        ("uk", "тільки для мене", True),
        ("uk", "Особисто!", True),
        ("uk", "посвідчення особи", False),
        ("uk", "особисті фото", True),
        ("uk", "особистий документ", True),
        ("sr", "samo za mene", True),
        ("sr", "Lično!", True),
        ("sr", "lična karta", False),
        ("sr", "privatne slike", True),
        ("en", "personal documents", True),
    ],
)
def test_other_private_keywords(code, caption, private):
    assert is_private_caption(caption, load_locale(code).private_keywords) is private


@pytest.mark.parametrize("code", ["ru", "uk", "sr"])
def test_workflow_texts_render_in_the_familys_language(code):
    """Stage 5: every text of workflows is the language's own, with its fields filled."""
    from klepa_core.locale import TEXT_FIELDS, TEXT_KEYS

    loc, en = load_locale(code), load_locale("en")
    keys = [key for key in TEXT_KEYS if key.startswith("workflow_")]
    assert len(keys) == 41
    for key in keys:
        values = dict.fromkeys(TEXT_FIELDS.get(key, ()), "7")
        text = loc.text(key).format(**values)
        assert text.strip()
        if key != "workflow_done":  # "⚙️ {name}: {steps}." is the same in every language
            assert text != en.text(key).format(**values), key
    card = loc.text("workflow_card").format(name="ЖКХ", version=2, when="7", steps="7")
    assert {"ru": "Включить?", "uk": "Увімкнути?", "sr": "Uključiti?"}[code] in card


@pytest.mark.parametrize("code", ["ru", "uk", "sr"])
def test_service_texts_render(code):
    """#858: every text of the status card is the language's own, with its fields filled."""
    from klepa_core.locale import SERVICE_FIELDS

    loc, en = load_locale(code), load_locale("en")
    keys = [key for key in SERVICE_FIELDS if key.startswith(("card_", "trouble_", "watchdog_"))]
    assert len(keys) == 39
    for key in keys:
        values = dict.fromkeys(SERVICE_FIELDS[key], "7")
        text = loc.service_text(key, **values)
        assert text.strip()
        assert "{" not in text
        if key != "card_moment":
            assert text != en.service_text(key, **values), key


@pytest.mark.parametrize("code", ["en", "ru", "uk", "sr"])
def test_the_way_to_allow_the_folder_is_never_cut(code):
    """#865: the program to allow is a long path, and what to do with it stands after it."""
    from klepa_core.health import TROUBLE_CUT

    path = (
        "/Users/"
        + "n" * 20
        + "/Library/Application Support/Klepa/python/cpython-3.13.12-macos-aarch64-none/bin/python3.13"
    )
    assert len(load_locale(code).service_text("trouble_documents_denied", interpreter=path)) <= TROUBLE_CUT


@pytest.mark.parametrize("code", ["en", "ru", "uk", "sr"])
def test_the_card_names_all_twelve_months(code):
    assert len(set(load_locale(code).service_text("card_months").split(", "))) == 12


@pytest.mark.parametrize(
    ("code", "text", "why", "said"),
    [
        ("ru", "Спектакль «Ромео и Джульетта», Городской театр, ряд 5, место 7.", "yours",
         "Оставила «Спектакль „Ромео и Джульетта“»: по твоей просьбе напомню 3 и 9 февраля. "
         "Если это совсем не нужно, скажи, и я уберу."),
        ("ru", "Встреча с врачом", "theirs",
         "Оставила «Встреча с врачом»: Анна просит напомнить 3 и 9 февраля. "
         "Если это совсем не нужно, скажи, и я уберу."),
        ("ru", "Встреча с врачом", "ours",
         "Оставила «Встреча с врачом»: по вашей просьбе напомню 3 и 9 февраля. "
         "Если это совсем не нужно, скажи, и я уберу."),
        ("uk", "Зустріч з лікарем", "yours",
         "Залишила «Зустріч з лікарем»: на твоє прохання нагадаю 3 і 9 лютого. "
         "Якщо це зовсім не потрібно, скажи, і я приберу."),
        ("sr", "Pregled kod lekara", "yours",
         "Ostavila sam „Pregled kod lekara“: na tvoju molbu podsetiću 3. i 9. februara. "
         "Ako ti uopšte ne treba, reci mi i ukloniću."),
    ],
)  # fmt: skip
def test_what_is_said_of_a_kept_thing(code, text, why, said):
    """#881: words a person would say, the days with their month in its case."""
    from datetime import datetime

    from klepa_core.kept import brief, days, nested

    loc = load_locale(code)
    when = days(loc, [datetime(2027, 2, 3, 19, 30), datetime(2027, 2, 9, 19)], datetime(2027, 1, 15, 9))
    name = nested(brief(text), loc.text("filed_kept_quotes"))
    reason = loc.text(f"filed_kept_{why}").format(who="Анна", when=when)
    assert loc.text("filed_kept").format(name=name, why=reason) == said


def _record(conn, record_id, *, name=None, caption=None, pages=()):
    conn.execute(
        "INSERT INTO evidence(id, space_id, kind, original_name, received_at, channel, chat_id, message_id, "
        "update_id, authenticated_subject, ingest_key, state, caption) "
        "VALUES (?, 'shared', 'file', ?, '2026-10-07T10:00:00Z', 'telegram', 1, ?, 1, 'owner', ?, 'processed', ?)",
        (record_id, name, abs(hash(record_id)) % 100_000, f"k:{record_id}", caption),
    )
    index_names(conn, record_id, name, caption)
    index_pages(conn, record_id, list(pages))


@pytest.mark.parametrize(
    ("written", "stem"),
    [
        ("справка для ребёнка", "ребенк"),
        ("справка для ребенка", "ребёнк"),
        ("Приём у врача", "прием"),
        ("всё оплачено", "все"),
        ("Ёлка во дворе", "елк"),
        ("елка во дворе", "Ёлк"),
    ],
)
def test_search_finds_yo_written_as_ye_and_back(core_db, written, stem):
    """OCR and whisper mostly write ye where people and the model write yo; SQLite folds only Latin marks (finding
    I7)."""
    conn = core_db[1]
    _record(conn, "ev-page", pages=(written,))
    _record(conn, "ev-caption", name="scan.pdf", caption=written)
    found = {hit.evidence_id for hit in find(conn, ("shared",), ("processed",), [stem], 10)}
    assert found == {"ev-page", "ev-caption"}


@pytest.mark.parametrize("query", ["ёлка", "елка", "ёлкой", "ёлки", "Когда ставим ёлку?"])
def test_search_finds_a_short_word_in_another_case(core_db, query):
    """A model asks in the nominative, the document has the accusative: a short word keeps its root, not its ending
    (found in the live run of 2b-1: "ёлка" missed "ёлку")."""
    conn = core_db[1]
    _record(conn, "ev-1", pages=("Решили: ёлку ставим во дворе 27 декабря",))
    assert {hit.evidence_id for hit in find(conn, ("shared",), ("processed",), _stems(query), 10)} == {"ev-1"}


def test_a_reading_saves_a_dense_cyrillic_page_in_one_part(core_db, tmp_path):
    """Stage 2c-2: a page of Russian text, two bytes a letter, fits one save_text call inside the 16 KiB a call may
    carry; a part over the limit is refused with how to save it."""
    import asyncio

    from helpers import SPACES, reader_of
    from klepa_core.events import EventLog
    from klepa_core.gatekeeper.outbox import Outbox
    from klepa_core.host.tools import ToolBox, ToolRefused
    from test_pictures import StubReaders, photo, shown
    from test_reader import box as reader_box  # noqa: F401
    from test_reader import looked, reading_run, save

    cfg, conn, _ = core_db
    persons = {member.telegram_id: member.person_id for member in cfg.members}
    names = {member.person_id: member.name for member in cfg.members}
    box = ToolBox(  # noqa: F811
        conn, b"k" * 32, persons, names, Outbox(conn, None, EventLog(conn), bot="family"), tmp_path / "in"
    )
    box.readers = {reader_of(space): space for space in SPACES}
    photo(conn, "p1", "owner")
    reading_run(conn, "p1", 1, "shared")
    shown(box, StubReaders())
    looked(box, "p1")
    page = ("Договор аренды квартиры между сторонами. " * 100)[:4000]
    assert save(box, "p1", page)["saved"] is True
    import pytest

    with pytest.raises(ToolRefused, match="shorter part"):
        save(box, "p1", "Ж" * 6500, call="save2")
    assert asyncio  # the tool runs in its own loop


def test_russian_progress_takes_the_form_of_its_number():
    """Background reading's mark (2026-12-01): "21 страницу", "22 страницы", "из 21 страницы"."""
    ru = load_locale("ru")
    assert ru.progress("read", total=21) == "📄 разобрала 21 страницу"
    assert ru.progress("read", total=22) == "📄 разобрала 22 страницы"
    assert ru.progress("read", total=27) == "📄 разобрала 27 страниц"
    assert ru.progress("reading", done=10, total=21) == "📄 разбираю: 10 из 21 страницы…"
    assert ru.progress("read", total=6, photos=True) == "📄 разобрала 6 фото"
    assert ru.progress("partly", done=25, total=27, failed=2) == (
        "📄 разобрала 25 из 27 страниц, 2 не смогла. Файл сохранён."
    )
    assert ru.progress("stopped", done=10, total=27) == "Остановила: разобрала 10 из 27 страниц. Файл сохранён."


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("ru", {
            1: ("Буду напоминать о 1 счёте, 1 из них уже оплачен за ноябрь", "1 дату", "1 день рождения"),
            3: ("Буду напоминать о 3 счетах, 3 из них уже оплачены за ноябрь", "3 даты", "3 дня рождения"),
            8: ("Буду напоминать о 8 счетах, 8 из них уже оплачены за ноябрь", "8 дат", "8 дней рождения"),
            21: ("Буду напоминать о 21 счёте, 21 из них уже оплачен за ноябрь", "21 дату", "21 день рождения"),
        }),
        ("uk", {
            1: ("Нагадуватиму про 1 рахунок, 1 з них уже сплачений за листопад", "1 дату", "1 день народження"),
            3: ("Нагадуватиму про 3 рахунки, 3 з них уже сплачені за листопад", "3 дати", "3 дні народження"),
            8: ("Нагадуватиму про 8 рахунків, 8 з них уже сплачені за листопад", "8 дат", "8 днів народження"),
        }),
        ("sr", {
            1: ("Podsećaću na 1 račun, 1 od njih je već plaćen za novembar", "1 datum", "1 rođendan"),
            3: ("Podsećaću na 3 računa, 3 od njih su već plaćena za novembar", "3 datuma", "3 rođendana"),
            8: ("Podsećaću na 8 računa, 8 od njih je već plaćeno za novembar", "8 datuma", "8 rođendana"),
        }),
        ("en", {
            1: ("I will remind of 1 bill, 1 of them is paid for November already", "1 date", "1 birthday"),
            8: ("I will remind of 8 bills, 8 of them are paid for November already", "8 dates", "8 birthdays"),
        }),
    ],
)  # fmt: skip
def test_the_catchups_counts_take_the_form_of_their_number(code, expected):
    """#680: each part of the short message, as each language counts."""
    words = load_locale(code)
    names = [name.strip() for name in words.text("month_names").split(",")]
    assert [words.months[n + 1][0] for n in range(12)] == [name.lower() for name in names]
    month = words.text("catchup_month").format(month=names[10])
    for n, (bills, dates, birthdays) in expected.items():
        assert words.count("bills", n) + words.count("paid", n, month=month) == bills
        assert (words.count("dates", n), words.count("birthdays", n)) == (dates, birthdays)


def test_a_birthday_is_told_by_its_words_and_christmas_is_none():
    from klepa_core.locale import birth_words

    def named(text):
        return any(word in text for word in birth_words())

    assert all(map(named, ("день рождения ани", "день народження олі", "anin rođendan", "ann's birthday")))
    assert not any(map(named, ("рождество", "техосмотр", "різдво", "slava")))


def test_a_date_in_russian_words_is_backed_by_its_day_and_year(core_db):
    """Stage 3a: a date the quote writes with the month's name still backs its fact."""
    from helpers import Clock
    from klepa_core.events import EventLog
    from klepa_core.knowledge import Knowledge, RecordSource

    _, conn, _ = core_db
    knowledge = Knowledge(conn, EventLog(conn), clock=Clock())
    source = RecordSource("ev1", 1, "Вид на жительство действует до 7 ноября 2026 года.")
    done = knowledge.remember(
        person="owner",
        space="shared",
        statement="the residence permit is valid until 2026-11-07",
        source=source,
        quote="действует до 7 ноября 2026",
        entity="residence permit",
        entity_type="document",
        field_kind="date",
        field_value="2026-11-07",
        external=True,
    )
    assert done.status == "remembered"


def test_serbian_cyrillic_becomes_gajs_latin():
    """Item 53.5 of #53: Serbian is written in both scripts, letter for letter."""
    from klepa_core.search import latin

    assert latin("љубав њива џеп ђак ћерка чај шума жаба") == "ljubav njiva džep djak ćerka čaj šuma žaba"
    assert latin("Паркинг сервис Београд") == "Parking servis Beograd"
    assert latin("щука, явка, юла, съезд, Орлов") == "ščuka, javka, jula, sezd, Orlov"
    assert latin("parking 2026") == "parking 2026"


@pytest.mark.parametrize(
    ("written", "stem"),
    [
        ("Паркинг сервис, уплатом до 03.12.2026", "parking"),
        ("Parking servis, uplatom do 03.12.2026", "паркинг"),
        ("Решење о боравку", "resenje"),
        ("Rešenje o boravku", "решење"),
        ("Орлов Иван", "orlov"),
    ],
)
def test_cyrillic_and_latin_find_each_other(core_db, written, stem):
    conn = core_db[1]
    _record(conn, "ev-page", pages=(written,))
    _record(conn, "ev-caption", name="scan.pdf", caption=written)
    found = {hit.evidence_id for hit in find(conn, ("shared",), ("processed",), [stem], 10)}
    assert found == {"ev-page", "ev-caption"}


def test_the_texts_own_script_ranks_first(core_db):
    conn = core_db[1]
    _record(conn, "ev-cyrillic", pages=("Паркинг сервис",))
    _record(conn, "ev-latin", pages=("Parking servis",))
    hits = find(conn, ("shared",), ("processed",), ["parking"], 10)
    assert [hit.evidence_id for hit in hits] == ["ev-latin", "ev-cyrillic"]
    assert hits[1].snippet  # the body's own words, in its own script


def test_a_reindexed_page_is_found_in_latin(core_db):
    """Item 53.5 of #53: the model's reading of a page gets its Latin copy too."""
    from klepa_core.search import reindex_page

    conn = core_db[1]
    _record(conn, "ev1")
    reindex_page(conn, "ev1", 1, "Паркинг сервис")
    assert [hit.evidence_id for hit in find(conn, ("shared",), ("processed",), ["parking"], 10)] == ["ev1"]


def test_recall_finds_a_fact_in_the_other_script(core_db):
    """Item 53.5 of #53: what Klepa remembers is found in either script too."""
    from helpers import Clock
    from klepa_core.events import EventLog
    from klepa_core.knowledge import Knowledge, RecordSource

    _, conn, _ = core_db
    knowledge = Knowledge(conn, EventLog(conn), clock=Clock())
    source = RecordSource("ev1", 1, "Паркинг сервис: казна 3000 динара")
    knowledge.remember(
        person="owner",
        space="shared",
        statement="Паркинг сервис: казна 3000 динара",
        source=source,
        quote="Паркинг сервис: казна 3000 динара",
        entity="Паркинг сервис",
        entity_type="organization",
        external=True,
    )
    assert len(knowledge.recall(["shared"], about="parking servis")) == 1
    assert len(knowledge.facts_matching(["shared"], ["parking"], 5)) == 1


def _fact(knowledge, text):
    from klepa_core.knowledge import RecordSource

    knowledge.remember(
        person="owner",
        space="shared",
        statement=text,
        source=RecordSource("ev1", 1, text),
        quote=text,
        external=True,
    )


def test_a_fact_is_found_by_latin_written_without_marks(core_db):
    """The final review's I1: people write Serbian Latin without the marks ("resenje"), as the index already allows."""
    from helpers import Clock
    from klepa_core.events import EventLog
    from klepa_core.knowledge import Knowledge

    _, conn, _ = core_db
    knowledge = Knowledge(conn, EventLog(conn), clock=Clock())
    _fact(knowledge, "Решење о боравку важи до новембра")
    _fact(knowledge, "Rešenje za Šabac")
    assert len(knowledge.facts_matching(["shared"], ["resen"], 5)) == 2
    assert len(knowledge.recall(["shared"], about="sabac")) == 1


def test_a_stem_of_soft_signs_matches_no_fact(core_db):
    """The final review's M2: a stem whose Latin form is empty must not match every fact."""
    from helpers import Clock
    from klepa_core.events import EventLog
    from klepa_core.knowledge import Knowledge

    _, conn, _ = core_db
    knowledge = Knowledge(conn, EventLog(conn), clock=Clock())
    _fact(knowledge, "dentist appointment on Friday")
    assert knowledge.facts_matching(["shared"], ["ь"], 5) == []
    assert knowledge.recall(["shared"], about="ъ") == []


@pytest.mark.parametrize(
    ("code", "caption", "private"),
    [
        ("ru", "just for me", True),
        ("en", "только мне", True),
        ("en", "тільки для мене", True),
        ("ru", "samo za mene", True),
        ("en", "наличные", False),
        ("en", "удостоверение личности", False),
        ("ru", "посвідчення особи", False),
        ("uk", "lična karta", False),
    ],
)
def test_private_keywords_of_every_language(make_config, code, caption, private):
    """A family speaks more than the install's language: "just for me" works in a Russian Klepa, and so on."""
    from helpers import BASE_CONFIG

    cfg = make_config(text=BASE_CONFIG.replace('locale = "en"', f'locale = "{code}"'))
    assert is_private_caption(caption, cfg.private_keywords) is private


@pytest.mark.parametrize(
    ("quote", "value"),
    [
        ("Родился 15 марта", "--03-15"),
        ("Продление: 15 мар.", "--03-15"),
        ("Март, 15", "--03-15"),
        ("Народився 15 березня", "--03-15"),
        ("Березень, 15", "--03-15"),
        ("Rođen 15. marta", "--03-15"),
        ("15. mart", "--03-15"),
        ("Рођен 15. марта", "--03-15"),
        ("до 1 декабря", "--12-01"),
        ("15марта", "--03-15"),
        ("15-го марта", "--03-15"),
        ("15marta", "--03-15"),
        ("1, 15 и 20 марта", "--03-01"),
        ("5-го и 15-го марта", "--03-05"),
        ("Каждый март платим страховку до 15 числа", "--03-15"),
        ("5, 15 березня", "--03-05"),
        ("5, 15. i 25. marta", "--03-05"),
        ("Marta rođena 15. travnja 1990", "1990-04-15"),
        ("You may pay by 15 März 2027", "2027-03-15"),
    ],
)
def test_a_yearless_date_is_backed_by_a_month_word_in_each_language(quote, value):
    """#429: the months of every locale back a yearless date, in the nominative, the genitive and abbreviated."""
    from klepa_core.knowledge import _backs

    assert _backs(quote, "date", value)


def test_a_yearless_date_in_another_month_word_is_refused():
    from klepa_core.knowledge import _backs

    assert not _backs("Родился 15 апреля", "date", "--03-15")


# ---- what names an item (#653) ------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("said", "what"),
    [
        ("отмени всё что есть", "есть витамины"),
        ("удали все мои напоминания на каждый день", "пить воду каждый день"),
        ("убери все счета", "Оплатить счёт EPS за электричество"),
        ("убери всё лишнее", "Проверить духовку"),
        ("не надо ничего оплачивать", "Оплатить взносы"),
        ("obriši sve račune", "Platiti račun za struju"),
        ("прибери всі нагадування", "Нагадування про воду"),
        ("скасуй усі нагадування", "Усі документи подати"),
        ("удали всё, они не нужны", "Они приедут в 5"),
        ("удали всё на понедельник", "Понедельник: сдать анализы"),
        ("обриши све подсетнике", "Подсетник за лекара"),
        ("обриши све рачуне", "Платити рачун за струју"),
        ("убери водку", "Вода"),
        ("убери хлебницу", "Хлеб"),
        ("нет", "Нета: день рождения"),  # a word of three letters is no case of one of four
        ("купи лук", "Лука: тренировка"),
        ("ja sam ga uzeo", "Sama: paket"),
        ("pay him", "Hima: lesson"),
        ("remove the banker", "Call the bank"),
    ],
)
def test_a_vague_request_names_no_item_in_any_language(said, what):
    assert not names(said, what)


@pytest.mark.parametrize(
    ("said", "what"),
    [
        ("Убери оба напоминания про духовку и оба про витамины", "Проверить духовку"),
        ("воды нет", "Вода: счётчик"),
        ("Убери оба напоминания про духовку и оба про витамины", "Принять витамины"),
        ("убери счёт EPS и счёт за отопление", "Оплатить счёт EPS за электричество"),
        ("убери счёт EPS и счёт за отопление", "Оплатить счёт Beogradske elektrane за отопление"),
        ("убери взносы ИП", "Оплатить взносы ИП"),
        ("убери почту и аптеку", "Зайти на почту"),
        ("убери окно", "Закрыть окно"),
        ("перенеси покупку хлеба на полдень", "купить хлеб"),  # four letters, in another case (#937)
        ("убери хлеб", "Хлеб и молоко"),
        ("не надо воды", "Пить: вода"),
        ("вода больше не нужна", "Принести воду"),
        ("убери чай и воду", "Вода"),
        ("прибери купівлю хліба", "купити хліб"),
        ("obriši kupovinu hleba", "kupi hleb"),
        ("обриши куповину хлеба", "купи хлеб"),
        ("obriši struju i vodu", "Platiti račun za struju"),
    ],
)
def test_a_thing_said_by_its_word_is_named_in_any_language(said, what):
    assert names(said, what)


@pytest.mark.parametrize(
    ("said", "whose"),
    [
        ("капли больше никому не нужны", True),
        ("капли больше ни для кого не нужны", True),
        ("убери капли для всех", True),
        ("краплі більше нікому не потрібні", True),
        ("kapi više nikome ne trebaju", True),
        ("капи више никоме не требају", True),
        ("no more drops for anybody", True),
        ("no more drops for Member", True),
        ("я закончил капли", False),
        ("убери все капли", False),  # maybe all of one's own
        ("drop all the drops", False),
        ("are the drops for everyone? I have finished mine", False),
    ],
)
def test_a_removal_for_whoever_it_is(said, whose):
    """#937"""
    assert speaks_for(said, ["Member"]) is whose


@pytest.mark.parametrize(
    ("said", "name"),
    [
        ("Напомни Маше заказать ужин", "Maria"),  # the config in Latin letters, a short name in Cyrillic
        ("напомни Марии", "Мария"),
        ("напомни Марье", "Марья"),
        ("скажи Павлу", "Pavel"),
        ("напомни паше прямо сейчас", "Паша"),
        ("напомни Наташе", "Natalia"),
        ("напомни Серёже", "Sergey"),
        ("напомни Игорю", "Игорь"),
        ("напомни Ане", "Anna"),
        ("нагадай Оленці", "Олена"),
        ("нагадай Дмитрові", "Дмитро"),
        ("podseti Jelenu", "Jelena"),
        ("podseti Marka", "Marko"),
        ("подсети Јелену", "Jelena"),
        ("podseti Sasu", "Saša"),
        ("Напомни Тёме", "Артём"),  # a capital inside a sentence: the name, not "the topic"
        ("скажи, пусть Света позвонит", "Светлана"),
        ("Напомни Даше, пожалуйста", "Дарья Иванова"),
        ("remind Dasha", "Дарья"),
        ("remind Katya", "Екатерина"),
    ],
)
def test_a_member_is_named_in_any_language(said, name):
    assert called(said, name)


@pytest.mark.parametrize(
    ("said", "name"),
    [
        ("дашь мне справку?", "Дарья"),
        ("что нам дал банк?", "Daria"),
        ("оплатить 1 марта", "Марта"),
        ("что тут за рынок?", "Мария"),
        ("лента новостей", "Елена"),
        ("надо заплатить", "Надежда"),
        ("evo računa", "Eva"),
        ("в ТЕМЕ письма", "Артём"),  # shouted, no name
        ("Ja sam tu", "Sam"),
        ("до 5 мая", "Maja"),
        ("it costs 5 lev", "Лев"),
        ("что люди пишут, нет людей", "Людмила"),
        ("вернусь до семи, жду гостей", "Семён"),
        ("в тему письма, на эту тему", "Артём"),
        ("в левом углу, левой рукой", "Лев"),
        ("лени нет", "Елена"),
        ("рыбные кости", "Константин"),
        ("нате вам", "Наталья"),
        ("какая марка? без марки", "Mark"),
        ("нет света с утра", "Светлана"),
        ("Света нет с утра", "Светлана"),  # a sentence's first word has its capital anyway
        ("самой саму", "Sam"),
        ("ja sam tu", "Sam"),
        ("na tome sve", "Tom"),
        ("vlada je rekla", "Vladimir"),
        ("мира вам", "Mirjana"),
        ("любой документ", "Любовь"),
        ("счёт Ивановой", "Дарья Иванова"),
        ("напомни жене", "Женя"),
        ("напомни ей", "Мария"),
        ("они были дома", "William"),  # these four sound like the name: only the everyday words keep them off
        ("били в колокол", "Bill"),
        ("оплатить до 5 июля", "Юлия"),
        ("оплатить до 5 июля", "Julia"),
    ],
)
def test_a_word_like_a_name_names_nobody_in_any_language(said, name):
    assert not called(said, name)


@pytest.mark.parametrize(
    ("given", "name"),
    [("Вера", "Vera"), ("вера", "Vera"), ("Vera", "Вера"), ("Даша", "Daria"), ("Лев", "Lev"),
     ("Вера Иванова", "Vera Ivanova"), ("Май", "Май")],
)  # fmt: skip
def test_a_name_given_alone_is_found_in_either_script(given, name):
    """2026-12-23: "no such member" for a member written in Latin letters in the config. Alone it is no other word."""
    assert is_name_of(given, name)


@pytest.mark.parametrize(
    ("given", "name"),
    [("Мария", "Vera"), ("тётя Веры", "Vera"), ("Вера Петрова", "Vera Ivanova"), ("Иванова", "Vera Ivanova"),
     ("Верба", "Vera"), ("🌿", "Vera"), ("Вера", ""), ("Вере", "Vera"),
     # a man's name in another case is a woman's: her reminder went to him (the review of #805)
     ("Александра", "Alexander"), ("Александра", "Александр"), ("Ивана", "Иван"), ("Aleksandra", "Aleksandar"),
     ("Marina", "Marin"), ("Erica", "Eric"), ("Валентина", "Валентин"), ("Евгения", "Евгений"), ("Яна", "Ян"),
     ("Jovana", "Jovan"), ("Carla", "Carl"), ("Maria", "Mario")],
)  # fmt: skip
def test_a_name_given_alone_is_nobody_elses(given, name):
    assert not is_name_of(given, name)


@pytest.mark.parametrize("said", ["напомни нам в шесть", "нагадай нам", "podseti nas", "подсети нас", "нам обоим"])
def test_all_are_called_in_any_language(said):
    assert called_all(said)


@pytest.mark.parametrize("said", ["что нам пишут?", "šta nam pišu?", "покажи оба письма"])
def test_all_are_not_called_by_the_word_us_alone(said):
    assert not called_all(said)


@pytest.mark.parametrize(
    ("said", "asks"),
    [
        ("Что пишет Маша?", False),
        ("Напомнишь Маше?", True),
        ("Что пишет Маша про кв. 5?", False),
        ("Маше надо оплатить. Да?", True),
        ("Можешь нагадати Маші?", True),
        ("Možeš li da podsetiš Mašu?", True),
        ("Шта пише Маша?", False),
    ],
)
def test_a_mere_question_asks_for_no_reminder_in_any_language(said, asks):
    assert asks_for(said, ["Maria"]) is asks


ASKED_WITH_NO_NAME = [
    "remind her now too",
    "Right now, and every hour until she does",
    "Can you ping her?",
    "yes, now",
    "ok, right now",
    "now please",
    "right now please",
    "right now and every hour until she does",
    "remind again now",
    "remind my wife now",
    "don't forget to remind her now",
    "she has not done it, remind her now",
    "remind her now, not at six",
    "remind her now, she never answers",
    "no, remind her now",
    "remind her now and once more tonight",
    "remind her of both now",
    "remind her tomorrow instead",
    "напомни сейчас",
    "напомни ещё раз",
    "сейчас напомни",
    "напомни жене сейчас",
    "да, сейчас",
    "да, прямо сейчас",
    "прямо сейчас и каждый час пока не сделает",
    "она ещё не заказала, напомни ей сейчас",
    "напомни ей сейчас, а то не успеет",
    "напомни ей прямо сейчас, не забудь",
    "напоминай ей каждый час, пока она всё это не сделает",
    "не забудь напомнить ей",
    "Напомни ей и сейчас",
    "odmah i svaki sat dok ne uradi",
    "podseti sada",
    "da, odmah",
    "podseti je sada, nije još uradila",
    "reci joj sad",
    "так, зараз",
    "нагадай ще раз",
    "вона ще не зробила, нагадай їй зараз",
    "Podseti je odmah",
    "Одмах и њој",
    "Подсећај је сваки сат док не уради",
    "Нагадуй їй щогодини, поки не зробить",
    "можешь напомнить ей сейчас?",
    "Now.",
    "and her now too",
    "ей тоже сейчас",
    "напомни сейчас про ужин",
    "напомни ещё раз о лекарстве",
    "нагадай зараз про вечерю",
    "нагадай ще раз про ліки",
    "і їй зараз теж",
    "i njoj odmah",
    "tell her now",
    "скажи ей сейчас",
    "напомни сейчас про ужин ей",
    "ping her again",
]
NOT_ASKED = [
    "not now",
    "I am at home now",
    "do not remind her",
    "don't ping her now",
    "ok, now do what the letter says",
    "the reminder came, thanks",
    "the reminder came again",
    "stop reminding her",
    "cancel her reminder",
    "remove the reminder for her",
    "no need to remind her",
    "I'll read her letter now",
    "I already reminded her",
    "I'll remind her myself",
    "you reminded her twice!",
    "tell them I am busy now",
    "did you remind her?",
    "why did you remind her now?",
    "what did you remind her of?",
    "remind me now",
    "remind me tomorrow to call her",
    "yes",
    "thank you",
    "do what it says",
    "убери ей напоминание",
    "отмени напоминание ей",
    "я ей сейчас позвоню",
    "я сам ей напомню",
    "ей уже напомнили",
    "ты ей напомнила?",
    "пока не напоминай ей",
    "пока не надо ей напоминать",
    "Не сейчас",
    "Я сейчас занят",
    "Сделай сразу как в письме",
    "Напоминание пришло, спасибо",
    "Напомни мне завтра позвонить в банк",
    "Nemoj da je podsećaš",
    "obriši joj podsetnik",
    "Немој сада",
    "Не нагадуй їй",
    "скасуй їй нагадування",
    "я їй зараз подзвоню",
    "їй вже нагадали",
    "Что там в письме сейчас?",
    "Šta piše u pismu?",
    "Да",
    "call her now",
    "pick her up now",
    "she is at her mother's now",
    "she has her exam now",
    "позвони ей сейчас",
    "ей сейчас некогда",
    "им сейчас некогда",
    "дай ей сейчас трубку",
    "отправь ей письмо сразу",
    "sad im nije do toga",
    "подзвони їй зараз",
    "їй зараз ніколи",
    "her reminder came",
    "she got her reminder",
    "show her reminders",
    "ей пришло напоминание",
    "покажи ей напоминания",
    "stigao joj je podsetnik",
    "їй прийшло нагадування",
    "напомни ещё раз, что в письме",
    "напомни ещё раз что там в письме",
    "напомни снова, когда платить",
    "remind again what the letter says",
    "podseti opet šta piše u pismu",
    "нагадай ще раз, що в листі",
    "im at home now",
    "im busy now",
    "im sad",
    "so sad for her",
    "that is sad for them",
    "Sad.",
    "Сад",
]


@pytest.mark.parametrize("said", ASKED_WITH_NO_NAME)
def test_one_more_is_asked_for_with_no_name_in_any_language(said):
    assert asks(said)


@pytest.mark.parametrize("said", NOT_ASKED)
def test_a_word_of_a_request_alone_asks_for_nothing(said):
    assert not asks(said)


# ---- one course, one item for each time of its day (#781) ----------------------------------------------------------
AT = ("10:00", "14:00")


@pytest.mark.parametrize(
    ("one", "other"),
    [("Капли в глаза утром", "Капли в глаза на ночь"), ("Капли, утро", "Капли, день"), ("Капли 10:00", "Капли 14:00"),
     ("Капли днём", "Капли перед сном"), ("Капли до завтрака", "Капли после обеда"), ("Краплі вранці", "Краплі на ніч"),
     ("Краплі зранку", "Краплі ввечері"), ("Kapi ujutru", "Kapi pre spavanja"), ("Kapi pre podne", "Kapi uveče"),
     ("Капи ујутру", "Капи увече"), ("Eye drops, morning", "Eye drops at bedtime"), ("Drops", "drops!"),
     ("Drops in the morning", "Drops at noon"), ("Капли перед завтраком", "Капли перед ужином"),
     ("Капли, обед", "Капли (вечер)"), ("Принять утреннюю дозу", "Принять вечернюю дозу"),
     ("Краплі перед сніданком", "Краплі перед обідом"), ("\U0001f441\ufe0f Drops", "\U0001f441 Drops")],
)  # fmt: skip
def test_a_course_is_told_by_its_words_without_the_time_of_day(one, other):
    assert same_but_for_the_time(one, other, AT, day_parts=True)


@pytest.mark.parametrize(
    ("one", "other"),
    [("Витамин А", "Витамин С"), ("Витамин К", "Витамин В"), ("Витамин B6", "Витамин B12"), ("Омега 3", "Омега 6"),
     ("Выпить антибиотик", "Выпить таблетку от давления"), ("Принять антибиотик", "Принять витамин Д"),
     ("Таблетка до завтрака", "Капли до завтрака"), ("Лекарство маме", "Лекарство папе"),
     ("Popiti antibiotik", "Popiti lek za pritisak"), ("Утром", "Вечером"), ("\U0001f48a", "\U0001f95b"),
     ("Левый глаз, капли", "Правый глаз, капли"), ("Новый антибиотик", "Старый антибиотик"), ("", ""),
     ("Капли \U0001f441", "Капли \U0001f442"), ("Lens +2", "Lens -2"), ("Iodine 1:10", "Iodine 1:20"),
     ("1.5 ml", "15 ml"), ("Drops 14:00", "Drops 10:00")],
)  # fmt: skip
def test_and_two_things_are_not_one_course(one, other):
    assert not same_but_for_the_time(one, other, AT, day_parts=True)


@pytest.mark.parametrize(
    ("one", "other"),
    [("Morning pills", "Evening pills"), ("Утренние таблетки", "Вечерние таблетки"), ("Jutarnje kapi", "Večernje kapi"),
     ("Insulin before dinner", "Insulin at bedtime")],
)  # fmt: skip
def test_the_part_of_the_day_may_be_the_things_name(one, other):
    assert not same_but_for_the_time(one, other, AT, day_parts=False)
    assert same_but_for_the_time(f"{one} 10:00", f"{one} 14:00", AT, day_parts=False)
    assert same_but_for_the_time(one, one, AT, day_parts=False)


@pytest.mark.parametrize(
    "said",
    [
        "Запомни для всех: пароль сосна",
        "Мастер придёт в субботу. Это для всех",
        "запам'ятай для всіх",
        "zapamti za sve",
        "запамти за целу породицу",
        "Remember the wifi password for everyone",
        "запомни, чтобы все знали",
        "сделай это общим",
        "для усієї родини",
        "let everybody know",
        "для всех \u2014 нет, только мне",  # the words are there: what they mean the model judges
    ],
)
def test_for_everyone_stands_in_what_was_said_in_any_language(said):
    assert says_for_all(said)


@pytest.mark.parametrize("said", ["", "запомни: мастер в субботу", "запомни для меня", "everyone knows", "все дома"])
def test_for_everyone_does_not_stand_in_what_was_said(said):
    assert not says_for_all(said)


@pytest.mark.parametrize(
    "said",
    [
        "добавь в наш общий семейный список: помыть ванную",
        "запиши в общий список: лампочка",
        "не забудь записать в семейный список молоко",
        "это для нас обоих, запиши",
        "в список семьи",
        "додай до нашого списку молоко",
        "у список сім'ї",
        "додай у спільні справи",
        "stavi na našu listu mleko",
        "Стави на породичну листу",
        "za nas dvoje",
    ],
)
def test_the_family_or_its_list_stands_in_what_was_said(said):
    assert says_family(said)


@pytest.mark.parametrize(
    "said",
    [
        "Я нашла список анализов, запиши мне сдать их",
        "купить семь яблок по списку",
        "семейный врач дал список лекарств",
        "договориться со всеми врачами",
        "не добавляй в семейный список, это только мне",
        "напиши лист нашій вчительці",
        "našla sam listu lekova",
        "nastavi listu",
        "Hvala za sve! Podseti me sutra",
        "ne stavljaj na našu listu",
    ],
)
def test_neither_the_family_nor_its_list_stands_in_what_was_said(said):
    assert not says_family(said)


@pytest.mark.parametrize(
    "title", ["Общие дела", "Семейные дела", "Дела по дому", "Спільні справи", "Kućni poslovi", "Породична листа"]
)
def test_a_plain_list_of_the_home_in_any_language(title):
    assert is_plain_list(title)


@pytest.mark.parametrize("label", ["Обоим", "Всей семье", "Нам всем", "Обом", "Всій родині", "Celoj porodici", "Обоје"])
def test_a_button_for_both_in_any_language(label):
    assert chooses_family(label)


@pytest.mark.parametrize("title", ["Список покупок", "Nastavna lista", "Список семь дел", "Lista lekova"])
def test_a_list_of_something_is_no_plain_one(title):
    assert not is_plain_list(title)


def card_of(module, language, provider="openai"):
    bundle = read_bundle(SHIPPED / module, forbidden_hosts=()).named(language)
    tools = {rule.name: {"class": rule.cls, "description": "", "schema": {"type": "object"}} for rule in bundle.tools}
    return Card(load_locale(language), bundle, tools, source=module, own=ships(bundle), provider=provider)


def test_the_mail_card_is_the_one_the_owner_agreed_to():
    """#879, 2026-12-24; the files in a mail, 2026-12-26 (#986); the provider's name is the install's own."""
    assert card_of("mail", "ru").text().split("\n") == [
        "📬 Почта: разрешить Клепе её читать?",
        "",
        "Она сможет найти письмо, прочитать его и открыть файлы из него, когда её об этом попросят.",
        "Отправлять, удалять и помечать прочитанным она не будет.",
        "",
        "Подойдёт почти любой ящик. Каждый подключает свой сам: Клепа спросит, прежде чем войти на его сервер, "
        "и письма покажет только ему.",
        "То, что она так узнает, получит и OpenAI: Клепа работает на их модели. Так со всем, что она читает.",
    ]
    assert "Anthropic" in card_of("mail", "ru", "anthropic").text()


def test_the_links_card_is_the_one_the_owner_agreed_to():
    """#1112, 2026-12-26; the names and the provider's are the install's own."""
    ru = load_locale("ru").service_text
    people = "\n".join([ru("module_own_has_not", person="Анна"), ru("module_own_has", person="Пётр")])
    card = ru("module_links_card", people=people) + "\n" + ru("module_links_provider", provider="OpenAI")
    assert card.split("\n") == [
        "🔗 Ссылки: кому Клепе их открывать?",
        "",
        "• Анна: выключено",
        "• Пётр: включено",
        "",
        "Когда человек пришлёт ссылку, она посмотрит, что там, и расскажет. Или сохранит ссылку с описанием.",
        "Входить на сайты, нажимать и покупать она не будет. Ссылки на оплату, приглашения и сброс пароля не откроет, "
        "если сможет их распознать.",
        "",
        "Сайт увидит адрес домашнего интернета, как если открыть ссылку дома.",
        "Текст страницы получит и OpenAI: Клепа работает на их модели. Так со всем, что она читает.",
    ]
    assert ru("module_links_button") == "Ссылки"
    assert ru("module_own_on_button", person="Анна") == "Включить: Анна"
    assert ru("module_own_off_button", person="Анна") == "Выключить: Анна"
    assert ru("module_links_on", person="Анна") == (
        "Готово. Анна: ссылки включены. Теперь ссылку можно просто прислать Клепе в чат."
    )
    assert ru("module_links_off", person="Анна") == "Готово. Анна: ссылки выключены. Клепа их больше не открывает."


def test_the_web_search_texts_are_the_ones_the_owner_agreed_to():
    """#1238, 2026-12-30."""
    ru = load_locale("ru").service_text
    assert ru("web_search_card", month=1000).split("\n") == [
        "🔎 Поиск в интернете",
        "",
        "Клепа сможет искать в интернете погоду, цены, часы работы, новости. Слова запроса и адрес домашнего "
        "интернета увидит поисковик Brave. Адреса почты и длинные номера Клепа в запрос не пустит, имена старается "
        "не писать.",
        "",
        "Brave берёт 5 долларов за 1000 запросов, но каждый месяц даёт 5 долларов бесплатно. Больше 1000 запросов "
        "за 31 день Клепа не сделает.",
    ]
    steps = ru("web_search_steps", word="отмена")
    assert steps.startswith("Чтобы искать, нужен ключ Brave.")
    assert "Но он пройдёт через серверы Telegram." in steps
    assert steps.endswith("Жду три часа. Передумаешь, напиши: отмена.")
    assert ru("web_search_on_soon", person="Анна") == (
        "Анна: поиск включу. Мне нужно перезапуститься, это займёт минуту или две. Сделаю это, когда ни с кем не "
        "буду разговаривать, и напишу сюда."
    )


@pytest.mark.parametrize("code", available_locales())
def test_the_web_search_texts_name_the_buttons_as_they_are(code):
    say = load_locale(code).service_text
    about = say("module_list_more_button", title=say("module_web_search_title"))
    for key in ("web_search_key_unasked", "web_search_key_unasked_left", "web_search_key_own_chat",
                "web_search_key_own_chat_left", "alert_web_search_no_key"):  # fmt: skip
        text = say(key, command="klepa")
        assert say("module_list_button") in text, key
        assert about in text, key


def test_every_tool_of_klepas_own_modules_has_words_for_a_person():
    """#1138: "New: file." told the owner nothing. A new tool needs words in every locale."""
    for language in available_locales():
        say = load_locale(language).service_text
        assert all(say(f"module_tool_{module}_{tool}") for module, tool in card_module.OWN_TOOLS)
    for folder in (path for path in SHIPPED.iterdir() if (path / "plugin.json").is_file()):
        bundle = read_bundle(folder, forbidden_hosts=())
        tools = {rule.name for rule in bundle.tools}
        assert {(bundle.id, one) for one in tools} <= card_module.OWN_TOOLS


def test_every_version_of_klepas_own_modules_says_what_it_brought_in_every_language():
    """#1226: no new version without its sentence."""
    for folder in (path for path in SHIPPED.iterdir() if (path / "plugin.json").is_file()):
        bundle = read_bundle(folder, forbidden_hosts=())
        assert set(bundle.changes) == set(RELEASED[bundle.id].values())
        for version, said in bundle.changes.items():
            assert set(said) == set(available_locales()), (bundle.id, version)


def update_of(module, old, change, **more):
    new = card_of(module, "ru")
    return dataclasses.replace(new, old=old, before=card_module.Before(change(new.bundle), ()), **more)


def test_the_update_card_as_the_owner_reads_it():
    """The mail from 0.2.0, with a version they skipped: its log first, then what Core sees itself."""
    update = update_of(
        "mail",
        "0.2.0",
        lambda new: dataclasses.replace(
            new,
            tools=tuple(one for one in new.tools if one.name != "file"),
            connect=dataclasses.replace(new.connect, several=False),
        ),
        skipped=["0.4.2"],
    )
    body = [
        "Что нового:",
        "• 0.5.0: Почта готова к проактивному режиму: Клепа будет точно знать, от кого каждое письмо. "
        "Пока он выключен, всё работает как раньше.",
        "• 0.4.3: Теперь видно, что нового принесла каждая версия.",
        "• 0.4.2: Если Gmail забрал письмо из другого ящика, Клепа больше не считает его отправителя проверенным. "
        "(была пропущена)",
        "• 0.4.1: Почта занимает у Клепы меньше места, и рядом с ней можно включить больше модулей.",
        "• 0.4.0: Каждый может подключить несколько ящиков и спросить, что пришло с прошлого раза.",
        "И ещё 1 изменение: кнопка «О модуле», там «Все изменения».",
        "",
        "Что меняется в доступе:",
        "• новое: открывает файл из письма, когда о нём спросят",
        "• каждый сможет подключить несколько аккаунтов",
    ]
    assert update.text().split("\n") == ["🧩 Почта: обновить?", "0.2.0 → 0.5.0", "", *body]
    assert update.result().split("\n") == [
        "Готово. Почта: обновлено до 0.5.0.",
        "",
        *(one.removesuffix(" (была пропущена)") for one in body),
    ]
    from_the_first = dataclasses.replace(update, old="0.1.0")
    assert "И ещё 2 изменения: кнопка «О модуле», там «Все изменения»." in from_the_first.text().split("\n")


def test_nothing_the_owner_reads_of_an_update_talks_of_a_model():
    update = update_of("mail", "0.4.2", lambda new: new)
    ru = load_locale("ru").service_text
    said = [update.text(), update.result(), update.details("0.4.3"), dataclasses.replace(update, own=False).text()]
    said.append(ru("module_skipped", title="Почта", version="0.4.3", old="0.4.2"))
    assert not [one for one in said if "модел" in one.lower()]


@pytest.mark.parametrize("module", sorted(path.name for path in SHIPPED.iterdir() if (path / "plugin.json").is_file()))
def test_a_module_of_klepas_own_speaks_every_language(module):
    bundle = read_bundle(SHIPPED / module, forbidden_hosts=())
    assert set(bundle.about) == set(available_locales())
    for language in bundle.about:
        assert set(bundle.about[language]) == set(bundle.about["en"])
        for one in () if bundle.connect is None else (*bundle.connect.plain, bundle.connect.secret):
            assert language == "en" or language in one.helps, (language, one.name)
        assert card_of(module, language).fits()


@pytest.mark.parametrize(
    ("language", "first", "last", "at", "said"),
    [
        ("ru", (2027, 2, 3), (2027, 2, 8), None, "с 3 по 8 февраля"),
        ("ru", (2027, 2, 2), (2027, 2, 8), None, "со 2 по 8 февраля"),
        ("ru", (2027, 2, 22), (2027, 2, 28), None, "с 22 по 28 февраля"),
        ("ru", (2027, 1, 28), (2027, 2, 3), None, "с 28 января по 3 февраля"),
        ("ru", (2027, 2, 2), (2027, 2, 8), "10:00", "со 2 февраля в 10:00 по 8 февраля"),
        ("ru", (2027, 2, 3), (2028, 2, 8), None, "с 3 февраля по 8 февраля 2028"),
        ("uk", (2027, 2, 2), (2027, 2, 8), None, "з 2 по 8 лютого"),
        ("uk", (2027, 1, 28), (2027, 2, 3), None, "з 28 січня по 3 лютого"),
        ("sr", (2027, 2, 3), (2027, 2, 8), None, "od 3. do 8. februara"),
        ("sr", (2027, 1, 28), (2027, 2, 3), None, "od 28. januara do 3. februara"),
        ("en", (2027, 2, 3), (2027, 2, 8), None, "from 3 to 8 February"),
        ("en", (2027, 1, 28), (2027, 2, 3), None, "from 28 January to 3 February"),
    ],
)
def test_a_span_of_days(language, first, last, at, said):
    """#874: the month once when both days are of it."""
    assert span(load_locale(language), date(*first), date(*last), date(2027, 1, 15), at) == said


@pytest.mark.parametrize(
    ("language", "days", "more", "said"),
    [
        ("ru", [(1, 15), (1, 16), (2, 4)], False, "сегодня в 19:00, завтра в 19:00 и 4 февраля в 19:00"),
        ("ru", [(2, 1), (2, 2), (2, 3), (2, 4)], False, "1 февраля в 19:00 и потом ещё"),
        ("ru", [(2, 4)], True, "4 февраля в 19:00 и потом ещё"),
        ("uk", [(1, 15), (2, 4)], False, "сьогодні о 19:00 і 4 лютого о 19:00"),
        ("sr", [(1, 16), (2, 4)], False, "sutra u 19:00 i 4. februara u 19:00"),
        ("en", [(1, 16), (2, 4)], False, "tomorrow at 19:00 and on 4 February at 19:00"),
    ],
)
def test_when_reminders_come(language, days, more, said):
    """#874: three by name, of more the first."""
    moments = [datetime(2027, month, day, 19) for month, day in days]
    assert times(load_locale(language), moments, datetime(2027, 1, 15, 9), more) == said


def test_a_day_a_year_ahead_has_its_year():
    ru, today = load_locale("ru"), date(2027, 1, 15)
    assert day_word(ru, date(2028, 2, 5), today) == "5 февраля 2028"
    assert day_word(ru, date(2027, 12, 5), today) == "5 декабря"


@pytest.mark.parametrize(
    ("said", "old", "new"),
    [
        ("и молоко тоже", "купить хлеб", "купить хлеб и молоко"),
        ("Добавь ещё курицу.", "купить хлеб", "Купить хлеб, курица"),
        ("не хлеб, а молоко", "купить хлеб", "купить молоко"),
        ("можешь добавить молока?", "купить хлеб", "купить хлеб, молоко"),
        ("убери молоко", "купить хлеб и молоко", "купить хлеб"),
        ("не забудь про молоко", "купить хлеб", "купить хлеб и молоко"),
        ("і молоко теж", "купити хліб", "купити хліб і молоко"),
        ("додай ще яблука", "купити хліб", "купити хліб, яблука"),
        ("i mleko takođe", "kupi hleb", "kupi hleb i mleko"),
        ("додај и млеко", "купи хлеб", "купи хлеб и млеко"),
    ],
)
def test_a_new_text_of_the_persons_own_words_is_theirs(said, old, new):
    """#793: then it needs no press, though a letter was read."""
    assert only_says(said, old, new)


@pytest.mark.parametrize(
    ("said", "old", "new"),
    [
        ("что в этом письме?", "купить хлеб", "оплатить счёт 1234"),
        ("и молоко тоже", "купить хлеб", "купить хлеб и молоко, оплатить 1234"),
        ("не плати счёт", "купить хлеб", "купить хлеб, плати счёт"),
        ("и молоко", "не покупать хлеб", "покупать хлеб и молоко"),
        ("не треба молока", "купити хліб", "купити хліб і молоко"),
        ("šta piše u pismu o mleku?", "kupi hleb", "kupi hleb i mleko"),
    ],
)
def test_one_with_other_words_is_not(said, old, new):
    assert not only_says(said, old, new)


@pytest.mark.parametrize(
    ("word", "noting"),
    [
        ("запиши", True),
        ("забыть", True),
        ("добавь", True),
        ("самолет", False),
        ("додай", True),
        ("забудь", True),
        ("літак", False),
        ("zapiši", True),
        ("avion", False),
        ("write", True),
        ("plane", False),
    ],
)
def test_a_word_of_writing_down_names_no_thing(word, noting):
    """#743: "do not forget to write down my plane" names the plane alone."""
    assert is_of_noting(word) is noting


@pytest.mark.parametrize(
    ("text", "left"),
    [
        (
            "Приём у стоматолога, 29 декабря в 15:00, кабинет 12. Взять карту.",
            "Приём у стоматолога, кабинет 12. Взять карту.",
        ),
        ("Приём у стоматолога во вторник, 29 декабря 2026 г., в 15:00", "Приём у стоматолога"),
        ("🦷 Приём у стоматолога 29.12.2026 в 15:00", "🦷 Приём у стоматолога"),
        ("Оплатить аренду до 29 декабря", "Оплатить аренду"),
        ("Прийом у стоматолога, 29 грудня о 15:00, кабінет 12", "Прийом у стоматолога, кабінет 12"),
        ("Pregled kod zubara, utorak, 29. decembar u 15:00, soba 12", "Pregled kod zubara, soba 12"),
        ("Pregled kod zubara 29.12. u 15:00", "Pregled kod zubara"),
        ("Юбилей, 29 декабря 1990", "Юбилей, 29 декабря 1990"),
        ("Купить средство 29 декабря", "Купить средство"),
        ("Приём, вт, 29 декабря в 15:00", "Приём"),
        ("Оплатить до 29 декабря 29.12 руб", "Оплатить 29.12 руб"),
        ("Встреча с 15:00 до 17:00", "Встреча с 15:00 до 17:00"),
        ("Середина 29 грудня", "Середина"),
        ("Kupiti sredstvo 29. decembra", "Kupiti sredstvo"),
        ("Кабинет 29, 15 декабря", "Кабинет 29, 15 декабря"),
    ],
)
def test_a_things_own_day_goes_out_of_its_name(text, left):
    """#943: in every language a family writes in."""
    assert timeless(text, [date(2026, 12, 29)], ["15:00"]) == left


@pytest.mark.parametrize(
    ("code", "line"),
    [
        (
            "ru",
            "Перенесла по новому документу: «🦷 Приём у стоматолога», теперь 5 февраля в 10:00. "
            "Напомню 4 февраля в 19:00.",
        ),
        (
            "en",
            "Moved, by a new document: “🦷 Приём у стоматолога” is now on 5 February at 10:00. "
            "I will remind you on 4 February at 19:00.",
        ),
    ],
)
def test_the_line_of_a_move_says_the_day_once(chat, code, line):  # noqa: F811
    """#943, as the walk through 0.3.89 found it: the name they knew, the new day, and nothing twice."""
    visit = there(chat, text="🦷 Приём у стоматолога")
    chat.notices.locale = load_locale(code)
    filing(chat, {"id": visit, "date": "2027-02-05", "text": "Приём у стоматолога, кабинет 12. Взять карту"}, said=None)
    assert [text for _, text in texts(chat)] == [line]


@pytest.mark.parametrize(
    ("statement", "quote", "text", "before", "found"),
    [
        ("Нора дарит кольцо на день рождения", "дарю кольцо на день рождения", "Подарок: с кольцом", "", ["кольцом"]),
        ("Нора дарит мяч на день рождения", "дарю мяч на день рождения", "Подарок: мяч", "", ["мяч"]),
        ("Нора дарит мяч Феликсу", "дарю Феликсу мяч", "Купить Феликсу торт, и ещё свечи", "", []),
        ("Котёл обслуживали 22 декабря", "котёл обслуживали 22 декабря", "Последнее ТО: 22 декабря", "Котёл", ["22"]),
        ("Котёл обслуживали 22 декабря", "котёл обслуживали 22 декабря", "Вынести мусор 22 декабря", "Дом", []),
        ("Я держу ключ дома", "держу ключ дома", "Домофон сломан", "", []),
        ("Нора дарит кольцо", "дарю кольцо", "Выбрать из трёх колец", "", ["колец"]),
        ("Нора дарит шапку", "подарю шапку", "Магазин шапок", "", ["шапок"]),
        ("Нора дарит чашки", "подарю чашки", "Набор чашек", "", ["чашек"]),
        ("Нора дарит лодку", "подарю лодку", "Прокат лодок", "", ["лодок"]),
        ("Нора дарит мяч", "подарю мяч", "Игра с мячом", "", ["мячом"]),
        ("Нора дарит ТВ", "подарю ТВ", "Место для тв", "", ["тв"]),
        ("Надо добавить соль, скоро", "добавь мою соль скоро", "Добавь хлеб, скоро", "", []),
        ("Нора дарує каблучку", "дарую каблучку на день народження", "Подарунок: каблучка", "", ["каблучка"]),
        ("Nora poklanja prsten", "poklanjam prsten za rođendan", "Poklon: prsten", "", ["prsten"]),
        ("Нора поклања прстен", "поклањам прстен за рођендан", "Поклон: прстен", "", ["прстен"]),
    ],
)
def test_the_words_that_give_a_kept_fact_away(statement, quote, text, before, found):
    """#1009: in every language a family writes in."""
    assert gives_away(text, before, Said(statement, quote), ("Нора", "Феликс", "Nora")) == found


# ---- #1034: a fact that says no more than the person's own words -----------------------------------------------------
FAMILY = ("Нора", "Феликс")


@pytest.mark.parametrize(
    ("statement", "quote", "about"),
    [
        ("Зимняя резина лежит на балконе.", "зимняя резина лежит на балконе", "Зимняя резина"),
        ("Твой велосипед стоит в подвале.", "мой велосипед стоит в подвале", "Твой велосипед"),
        ("Ты оставила запасные ключи у соседей.", "я оставила запасные ключи у соседей", "Запасные ключи"),
        ("Нора оставила запасные ключи у соседей.", "я оставила запасные ключи у соседей", "Нора"),
        ("У Феликса 43-й размер обуви.", "У Феликса 43 размер обуви", "Феликс"),
        ("У Феликса 43 размер обуви", "У Феликса 43 размер обуви, имей в виду", "Феликс"),
        ("Феликс: 43 размер обуви", "у Феликса 43 размер обуви", None),  # his name in another case is not missing
        ("У Фелікса ключ", "у Фелікса ключ, май на увазі", None),
        ("Felix ima ključ", "Felix ima ključ, imaj na umu", None),
        ("Котёл обслуживали 4 января 2027 года.", "котёл обслуживали 04.01.2027", "Котёл"),
        ("Твій велосипед стоїть у підвалі", "мій велосипед стоїть у підвалі", "Твій велосипед"),
        ("Tvoj bicikl je u podrumu", "moj bicikl je u podrumu", "Tvoj bicikl"),
        ("Твој бицикл је у подруму", "мој бицикл је у подруму", None),
        # who is told of themselves with "you" as of many has the verb so too
        ("Вы оставили ключи у соседей", "я оставила ключи у соседей", None),
        ("Вы оставили ключи у соседей", "я оставил ключи у соседей", None),
        ("Вы вернулись в пять", "я вернулась в пять", None),
        ("Вы были у врача", "я была у врача", None),
        ("Ви залишили ключі в сусідів", "я залишив ключі в сусідів", None),
    ],
)
def test_a_fact_in_their_own_words_says_no_more_in_any_language(statement, quote, about):
    assert not says_more(Said(statement, quote), about, "Нора", FAMILY)


@pytest.mark.parametrize(
    ("statement", "quote", "about"),
    [
        ("Операция 14-го", "она 14-го", None),
        ("Вы оставили ключи", "она оставила ключи", None),  # not "I"
        ("Вы оставили ключи", "мне оставила ключи", None),
        ("Ви залишили ключі", "мені залишила ключі", None),
        ("Соседи оставили ключи", "я оставила ключи", None),
        ("Вы продали ключи", "я оставила ключи", None),
        ("Она 14-го", "она 14-го", "Клиника"),
        ("Феликс болен, клиника 7 марта", "Феликс не болен, клиника 7 марта", None),
        ("Денег на счёте", "денег на счёте нет", None),
        ("Нора оставила ключи", "Феликс оставил ключи", None),
        ("Ты даришь Феликсу кольцо", "я дарю Феликсу кольцо", None),  # another form of the verb: kept, in doubt
        ("Твій велосипед у підвалі", "велосипед у підвалі", None),
        ("Bicikl je u podrumu", "bicikl nije u podrumu", None),
        ("Бицикл је у подруму", "бицикл није у подруму", None),
        ("У Норы операция 14-го", "у моей мамы операция 14-го", None),  # somebody else's
        ("У Норы операция 14-го", "я знаю, у неё операция 14-го", None),
        ("У Феликса операция 14-го", "у мамы Феликса операция 14-го", None),
        ("У Феликса ключей", "у Феликса ключей нету", None),
        ("Фелікс хворий", "мама Фелікса хворий", None),
        ("Feliks ima ključ", "Feliksova majka ima ključ", None),
        ("Имамо кључ", "немамо кључ, имамо", None),
        ("Нора има кључ", "Феликс и кључ има", None),  # the Serbian "and" is the English "I"
    ],
)
def test_a_word_more_or_a_lost_no_is_more_in_any_language(statement, quote, about):
    assert says_more(Said(statement, quote), about, "Нора", FAMILY)


@pytest.mark.parametrize(
    "said",
    ["Только для меня: код 4471", "Это секрет: код 4471", "Не говори Феликсу: код 4471", "Никому: код 4471",
     "Феликс не должен знать: код 4471", "Феликсу ни слова: код 4471", "Код 4471, чтобы Феликс не узнал",
     "Фелікс не повинен знати: код 4471", "Felix ne sme da zna: kod 4471", "Феликс не сме да зна: код 4471",
     "Це між нами: код 4471", "Samo za mene: kod 4471", "Немој рећи Феликсу: код 4471", "Don't tell Felix: 4471",
     "Don\u2019t tell Felix: 4471"],
)  # fmt: skip
def test_a_word_that_it_is_for_them_alone_in_any_language(said):
    assert keeps_it_to_themselves(said)


@pytest.mark.parametrize(
    "said",
    ["Я дарю Феликсу кольцо", "Подарок для Феликса уже в шкафу", "Хочу подарить мужу часы", "Это сюрприз Феликсу",
     "Я подарю ему часы", "Будем дарить Феликсу велосипед", "Подарочек Феликсу в шкафу", "Подарок мужу в шкафу",
     "Дарую Феліксу каблучку", "Хочу дарувати Феліксу каблучку", "Подарунок для Фелікса в шафі",
     "Poklanjam Feliksu prsten", "Poklon za Feliksa je u ormanu", "Poklonicu muzu sat", "Iznenadjenje za Feliksa",
     "Поклањам Феликсу прстен", "Поклон за мужа је у орману",
     "I am giving Felix a ring", "I\u2019m giving Felix a ring", "I'll give Felix a ring for his birthday",
     "I am going to give Felix a ring", "I want to give my husband an old watch", "We will give a ring to Felix",
     "A present for Felix is in the wardrobe", "Felix's present is in the wardrobe",
     "a small present in the cellar for Felix", "The watch is a surprise, Felix is not to see it",
     "My husband's present is in the wardrobe", "Felix's birthday present is a ring", "Поклон за њих је у орману",
     "I'm giving Felix earrings for his birthday", "We are giving the kids bikes for Christmas",
     "I'd like to give Felix a ring", "I plan to give Felix a ring", "Феликсу подарок в шкафу",
     "Феликсу подарок в шкафу, он от",
     "Подарок на день рождения Феликсу в шкафу", "Купила Феликсу на день рождения подарок",
     "Подарунок на день народження чоловікові в шафі", "Kupila sam Feliksu za rođendan poklon",
     "I bought Felix a present", "I got my husband a nice little present", "I have bought him a birthday present",
     "Я купила Феликсу подарок", "Купил Феликсу подарок", "Феликсу я купила подарок", "Купила мужу большой подарок",
     "Подарок моему любимому мужу в шкафу", "Купила Отто подарок", "Я купила Феліксу подарунок",
     "Феліксу я купила подарунок", "Kupila sam Feliksu poklon", "Feliksu sam kupila poklon",
     "Купила сам Феликсу поклон", "I have a surprise for my husband", "A surprise for my son is in the cellar"],
)  # fmt: skip
def test_a_present_in_any_language(said):
    assert of_a_present(said, None, said, "Нора", [*FAMILY, "Фелікс", "Feliks", "Отто"])


@pytest.mark.parametrize(
    "said",
    ["Я купила Феликсу ботинки, размер 43", "Подарочный сертификат из магазина лежит в ящике",
     "В прошлом году мы подарили Феликсу кольцо", "Тётя подарила Феликсу велосипед", "Подарок лежит в ящике",
     "Муж сделал мне подарок, часы", "Феликс сделал мне подарок", "Дети несут подарок учительнице",
     "Банк дарит ему скидку", "Торік ми подарували Феліксу каблучку", "Діти несуть подарунок вчительці",
     "Prošle godine smo poklonili Feliksu prsten", "Banka mu poklanja karticu", "Deca nose poklon učiteljici",
     "Прошле године смо поклонили Феликсу прстен",
     "I bought Felix shoes, size 43", "A gift voucher from the shop lies in the drawer",
     "We gave Felix a ring last year",
     "Felix's aunt gave him a bicycle", "At present Felix is at home", "I gave Felix the keys",
     "I have a present for Nora", "I am giving Felix his pills at eight", "I am giving my son his medicine at noon",
     "The doctor is giving him antibiotics", "I'm giving Otto the spare key", "We are giving Felix a lift to school",
     "The school is giving them the day off", "He presents his work on Monday",
     "The present address of Felix is Main 4",
     "The present doctor of my son is Dr Smith", "Felix works in the gift shop", "Otto is gifted, his gift is music",
     "Felix's gift card has 50 euros on it", "My husband gave me a present, a watch",
     "The kids bring a present for the teacher on Friday", "I am giving my son his medicine twice a day",
     "I'll give Felix his pills in a minute", "I'm giving Otto the spare key for a week",
     "The doctor is going to give Felix a vaccine", "They want to give Felix a test on Monday",
     "I'll give Felix an aspirin", "I'll give Otto's teacher a note", "I'll give her a list",
     "Felix's teacher wants both parents present at the meeting on Monday",
     "Felix's train leaves at five and all must be present", "The meeting is for Felix, both parents must be present",
     "Otto's school presents the play on Friday", "Felix's present job is in Berlin", "Подарок от Феликса в шкафу",
     "Подарунок від Фелікса в шафі", "Poklon od Feliksa je u ormanu", "Dobila sam poklon od Feliksa",
     "Мужу на работе вручили подарок", "Маме в аптеке дали подарок", "Сыну пять лет, бабушка привезла подарок",
     "Mužu su na poslu dali poklon", "Сюрприз: Феликс сдал экзамен",
     "Феликсу пять лет в день рождения и тогда я получу подарок",
     "Я купила Феліксу черевики, розмір 43", "Kupila sam Feliksu cipele, broj 43", "Купила сам Феликсу ципеле, број 43",
     "Felix bought a present", "Felix presents his work", "Felix gave me a present", "Феликс купил подарок",
     "The money for the present Felix has", "The present is in the drawer with the papers for Felix",
     "My husband's visit to us was a surprise", "I told Felix a story about the king and his present",
     "Felix's birthday is on 5 March, I'll give the key back", "I'll give the keys back and buy Felix a bus ticket"],
)  # fmt: skip
def test_no_present(said):
    assert not of_a_present(said, None, said, "Нора", [*FAMILY, "Фелікс", "Feliks", "Отто"])


@pytest.mark.parametrize(
    "said",
    ["Код 4471", "Расскажи Феликсу: код 4471", "Реци Феликсу: код 4471", "Tell Felix: 4471", "Felix knows the code"],
)
def test_no_word_that_it_is_for_them_alone(said):
    assert not keeps_it_to_themselves(said)


@pytest.mark.parametrize(
    ("fact", "line", "less", "just_it"),
    [
        (("Приём в кабинете 12", "кабинет 12", "number:кабинет", "12"),
         "Зубной, кабинет 12, 10:00", "Зубной, 10:00", True),
        (("Приём в кабинете 12", "кабинет 12", "number:кабинет", "12"), "Зубной в кабинете 12", "Зубной", True),
        (("Приём в кабинете 12", "кабинет 12", "number:кабинет", "12"), "Принять 12 капель", "Принять капель", False),
        (("Приём 2027-01-20", "20.01.2027", "date", "2027-01-20"),
         "Зубной 20 января 2027, полис", "Зубной, полис", True),
        (("Взять страховую карточку", "страховая карточка", "other", "страховая карточка"),
         "Зубной, взять страховую карточку", "Зубной", True),
        (("Garancija traje 24 meseca", "garancija 24 meseca", "number", "24"),
         "Mašina, garancija 24 meseca", "Mašina", True),
    ],
)  # fmt: skip
def test_a_kept_fact_goes_out_of_a_text_and_nothing_else(core_db, fact, line, less, just_it):
    """#1071: in the languages of the family, however the words are bent."""
    from klepa_core.still_says import lost_just_it
    from test_put_back_words import kept

    assert lost_just_it(kept(core_db, *fact, about="стоматолог"), ["k"], line, less) is just_it


@pytest.mark.parametrize(
    ("said", "kept", "theirs"),
    [
        ("Гости приходят 14 марта, и только для меня: у меня операция 14 марта",
         ("У Норы операция 14 марта", "у меня операция 14 марта"),
         ("Гости придут 14 марта", "Гости приходят 14 марта")),
        ("Гості приходять 14 березня, і тільки для мене: у мене операція 14 березня",
         ("У Нори операція 14 березня", "у мене операція 14 березня"),
         ("Гості прийдуть 14 березня", "Гості приходять 14 березня")),
        ("Gosti dolaze 14. marta, i samo za mene: imam operaciju 14. marta",
         ("Nora ima operaciju 14. marta", "imam operaciju 14. marta"),
         ("Gosti dolaze 14. marta", "Gosti dolaze 14. marta")),
        ("The guests come on 14 March, and only for me: I have an operation on 14 March",
         ("Nora has an operation on 14 March", "I have an operation on 14 March"),
         ("The guests come on 14 March", "The guests come on 14 March")),
    ],
)  # fmt: skip
def test_the_familys_half_is_told_from_the_kept_one(said, kept, theirs):
    """#1089: each quoted by its own words or by the whole sentence, in whatever form the model says it."""
    from klepa_core.still_says import another_part

    names = ("Нора", "Феликс", "Nora")
    for quote in (kept[1], said):
        for its in (theirs[1], said):
            assert another_part(Said(theirs[0], its), Said(kept[0], quote), names)
            assert not another_part(Said(kept[0], its), Said(kept[0], quote), names)


@pytest.mark.parametrize(
    "said",
    ["His present is in the wardrobe", "Remember: her birthday present is under the bed",
     "I hid his present in the cellar",
     "I have already bought her present", "Remember that their presents are in the attic",
     "her present from me is a watch",
     "Его подарок лежит в шкафу", "Запомни, что её подарок в подвале", "Я спрятала его подарок в подвале",
     "Уже купила их подарки", "Його подарунок у шафі", "Сховала її подарунок у підвалі",
     "Njegov poklon je u ormanu", "Sakrila sam njen poklon u podrumu", "Његов поклон је у орману",
     "Сакрила сам њен поклон у подруму"],
)  # fmt: skip
def test_his_present_in_any_language(said):
    """#1073: whose it is, "his" says; nobody has to be named."""
    assert of_a_present(said, None, said, "Нора", FAMILY)


@pytest.mark.parametrize(
    "said",
    ["His present address is Main 4", "Her present job is in Berlin",
     "I told Felix a story about the king and his present",
     "Felix got his present today", "The kids got their presents from Santa", "Felix bought her present himself",
     "He has bought her present", "His present dose is 5 mg", "Her present therapist is on Main Street",
     "His present salary is 3000", "Феликс купил её подарок сам", "Он уже купил её подарок",
     "Він купив її подарунок",
     "Feliks je kupio njen poklon", "His present to me is a watch", "Our dog ate his present",
     "My present is in the wardrobe", "He hid the keys",
     "Его подарок мне - часы", "Сказка про короля и его подарок", "Его ключи лежат в шкафу", "Я спрятала его ключи",
     "Його ключі в шафі", "Njegov ključ je u ormanu", "Sakrila sam njegov ključ"],
)  # fmt: skip
def test_not_every_his_is_a_present(said):
    assert not of_a_present(said, None, said, "Нора", FAMILY)


@pytest.mark.parametrize(
    ("said", "things"),
    [
        ("I am giving Felix a ring for his birthday", {"ring"}),
        ("I'll give my son a red bike on Saturday", {"bike"}),
        ("I have a present for Felix, a ring", {"ring"}),
        ("Дарю Феликсу кольцо на день рождения", {"кольцо"}),
        ("Подарю Феликсу на день рождения самокат", {"самокат"}),
        ("Подарю на день рождения Феликсу самокат", {"самокат"}),
        ("I have a present for Felix, the plumber comes on Tuesday", set()),
        ("Дарую Феліксу каблучку на свято", {"каблучку"}),
        ("Poklanjam Feliksu prsten za rođendan", {"prsten"}),
        ("Поклањам Феликсу прстен за рођендан", {"прстен"}),
        ("I am giving Felix a gift card", set()),
        ("I bought Felix a present", set()),
        ("Felix's present is in the wardrobe", set()),  # the wardrobe is not what is given
        ("Подарок Феликсу лежит в шкафу", set()),
        ("The plumber comes on Tuesday. I am giving Felix a ring", {"ring"}),
        ("The winter tyres are on the balcony", set()),
    ],
)
def test_what_is_given_in_any_language(said, things):
    """#1073: only that is known again later, no other word of the sentence."""
    from klepa_core.still_says import what_is_given

    assert what_is_given(said, "Нора", [*FAMILY, "Фелікс", "Feliks"]) == things


GIVEN = {
    "phone": "I am giving Felix a phone",
    "bike": "I am giving Felix a red bike",
    "ring": "I am giving Felix a ring",
    "телефон": "Дарю Феликсу телефон",
    "велосипед": "Дарю Феликсу велосипед",
    "кольцо": "Дарю Феликсу кольцо",
    "каблучка": "Дарую Феліксу каблучку",
    "телефон-uk": "Дарую Феліксу телефон",
    "prsten": "Poklanjam Feliksu prsten",
    "telefon": "Poklanjam Feliksu telefon",
    "прстен": "Поклањам Феликсу прстен",
}


@pytest.mark.parametrize(
    ("thing", "said"),
    [
        ("ring", "The ring is in the cellar"), ("ring", "The ring for Felix is in the cellar"),
        ("phone", "The phone comes on Friday"), ("phone", "The phone will arrive tomorrow"),
        ("phone", "The phone has already come"), ("bike", "The red bike is behind the garage"),
        ("ring", "I hid the ring"), ("ring", "You hid the ring in the cellar"), ("ring", "Nora has hidden the ring"),
        ("bike", "I bought the bike yesterday"),
        ("bike", "I ordered the bike Friday"), ("phone", "The phone is already ordered"),
        ("ring", "Remember that the ring is under the bed"),
        ("кольцо", "Кольцо лежит в подвале"), ("кольцо", "Кольцо в подвале"), ("кольцо", "В подвале лежит кольцо"),
        ("кольцо", "Я спрятала кольцо"), ("кольцо", "Кольцо спрятано"), ("телефон", "Телефон привезут в пятницу"),
        ("телефон", "В пятницу привезут телефон"), ("телефон", "Телефон в пятницу привезут"),
        ("велосипед", "Велосипед уже куплен"),
        ("каблучка", "Каблучка у шафі"), ("каблучка", "Я сховала каблучку в підвалі"),
        ("телефон-uk", "Телефон прийде у п'ятницю"),
        ("prsten", "Prsten je u podrumu"), ("prsten", "Sakrila sam prsten"), ("telefon", "Telefon stiže u petak"),
        ("прстен", "Прстен је у подруму"),
    ],
)  # fmt: skip
def test_where_a_present_is_in_any_language(thing, said):
    from klepa_core.still_says import where_it_is

    assert where_it_is(
        said, said, GIVEN[thing], "Нора", ["Нора", "Nora", "Феликс", "Felix", "Olga", "Ольга", "Фелікс", "Feliks"]
    )


@pytest.mark.parametrize(
    ("thing", "said"),
    [
        ("phone", "The phone bill is due on Friday"), ("phone", "The phone number of the doctor is in the notebook"),
        ("phone", "The phone bill comes on Friday"), ("phone", "The bill for the phone comes on Friday"),
        ("phone", "My phone is in the car"), ("phone", "The phone is broken"),
        ("phone", "The phone costs 300"), ("phone", "I bought the phone case"),
        ("phone", "The phone's bill is in the box"),
        ("phone", "I ordered the phone for Olga"), ("phone", "Felix bought the phone"), ("phone", "He hid the phone"),
        ("bike", "Olga's bike is in the garage"), ("bike", "The bike service is on Friday"),
        ("bike", "The bike is on Friday"), ("bike", "Her bike is in the garage"),
        ("bike", "The red folder is in the drawer"), ("bike", "The bike is at 300"), ("ring", "The ring is gold"),
        ("ring", "The key ring is in the drawer"),
        ("телефон", "Счёт за телефон придёт в пятницу"), ("телефон", "Телефон врача лежит в ящике"),
        ("телефон", "Номер телефона в тетради"), ("телефон", "Мой телефон лежит в машине"),
        ("велосипед", "Велосипед Ольги стоит в гараже"), ("велосипед", "Велосипед сломан"),
        ("велосипед", "Ольга купила велосипед"), ("кольцо", "Кольцо золотое"),
        ("телефон-uk", "Рахунок за телефон прийде у п'ятницю"), ("телефон-uk", "Телефон лікаря у зошиті"),
        ("telefon", "Račun za telefon stiže u petak"), ("telefon", "Telefon doktora je u svesci"),
        ("prsten", "Prsten je zlatan"),
    ],
)  # fmt: skip
def test_what_else_is_told_of_such_a_thing_is_the_familys(thing, said):
    from klepa_core.still_says import where_it_is

    names = ["Нора", "Nora", "Феликс", "Felix", "Olga", "Ольга", "Фелікс", "Feliks"]
    assert not where_it_is(said, said, GIVEN[thing], "Нора", names)


@pytest.mark.parametrize(
    ("statement", "quote", "held"),
    [
        ("Your ring is in the cellar", "the ring is in the cellar", True),  # so the model says it of any thing
        ("Nora's ring is in the cellar", "the ring is in the cellar", True),
        ("Your ring is in the cellar", "my ring is in the cellar", False),
        ("Your red bike is in the garage", "my red bike is in the garage", False),
        ("Your ring is in the cellar", "my plumber says the ring is in the cellar", True),
        ("Твоё кольцо спрятано", "Я спрятала кольцо", True),
        ("Твоё кольцо привезут в пятницу", "мне привезут кольцо в пятницу", True),
        ("The plumber comes on Tuesday", "the ring is in the cellar, the plumber comes on Tuesday", False),
    ],
)
def test_the_statement_tells_it_and_the_quote_whose_it_is(statement, quote, held):
    from klepa_core.still_says import where_it_is

    said = f"{GIVEN['ring']}. {GIVEN['bike']}"
    if "кольцо" in quote:
        said = GIVEN["кольцо"]
    assert where_it_is(statement, quote, said, "Nora", ["Nora", "Felix", "Феликс"]) is held


FAMILY = ["Нора", "Nora", "Феликс", "Felix", "Olga", "Ольга", "Фелікс", "Feliks"]


@pytest.mark.parametrize(
    ("thing", "said"),
    [
        ("ring", "I put the ring in the drawer"), ("ring", "Nora put the ring in the drawer"),
        ("ring", "The ring was hidden in the cellar"), ("bike", "The bike was delivered today"),
        ("bike", "I left the bike at work"), ("кольцо", "Я положила кольцо в ящик"),
        ("кольцо", "Убрала кольцо в шкаф"), ("велосипед", "Я поставила велосипед в гараж"),
        ("кольцо", "Кольцо для Феликса лежит в шкафу"), ("каблучка", "Я поклала каблучку в шухляду"),
        ("prsten", "Stavila sam prsten u fioku"), ("прстен", "Ставила сам прстен у фиоку"),
        ("телефон", "Телефон привезут 5 мая"), ("телефон", "Телефон привезут 15"),
    ],
)  # fmt: skip
def test_where_they_put_it(thing, said):
    from klepa_core.still_says import where_it_is

    assert where_it_is(said, said, GIVEN[thing], "Nora" if thing == "ring" else "Нора", FAMILY)


@pytest.mark.parametrize(
    ("thing", "said"),
    [
        ("велосипед", "Велосипед стоит 300 евро"), ("telefon", "Telefon stoji 300 evra"),
        ("ring", "Felix put the ring in the drawer"), ("ring", "The ring for Olga is in the drawer"),
        ("кольцо", "Кольцо для Ольги лежит в шкафу"), ("phone", "I put the phone bill in the drawer"),
        ("phone", "I left my phone at work"),
    ],
)  # fmt: skip
def test_a_price_and_what_is_another_thing_stay_the_familys(thing, said):
    from klepa_core.still_says import where_it_is

    assert not where_it_is(said, said, GIVEN[thing], "Nora" if thing in ("ring", "phone") else "Нора", FAMILY)


@pytest.mark.parametrize(
    "said",
    [
        "I put his present in the wardrobe", "Я положила его подарок в шкаф",
        "Я поклала його подарунок у шафу", "Stavila sam njegov poklon u orman",
    ],
)  # fmt: skip
def test_where_they_put_his_present(said):
    from klepa_core.still_says import of_a_present

    assert of_a_present(said, None, said, "Нора", FAMILY)


@pytest.mark.parametrize(
    ("thing", "said", "held"),
    [
        ("ring", "Felix's ring is in the drawer", True), ("ring", "I hid Felix's ring", True),
        ("bike", "Felix's red bike comes on Friday", True), ("кольцо", "Кольцо Феликса лежит в шкафу", True),
        ("кольцо", "Я спрятала кольцо Феликса", True), ("каблучка", "Каблучка Фелікса у шафі", True),
        ("prsten", "Prsten od Feliksa je u fioci", False),
        ("ring", "Olga's ring is in the drawer", False), ("кольцо", "Кольцо Ольги лежит в шкафу", False),
        ("кольцо", "Кольцо Норы лежит в шкафу", False), ("phone", "Felix's phone bill is in the drawer", False),
        ("phone", "Felix's phone is broken", False), ("кольцо", "Кольцо Феликс положил в ящик", False),
        ("телефон", "Телефон сестры Феликса лежит в ящике", False), ("ring", "Felix hid Olga's ring", False),
        ("ring", "Olga hid Felix's ring", False),
    ],
)  # fmt: skip
def test_the_thing_of_the_one_it_is_for_is_the_present(thing, said, held):
    """The decision on #1073: "Felix's ring" after "I am giving Felix a ring" is the present itself."""
    from klepa_core.still_says import where_it_is

    speaker = "Nora" if thing in ("ring", "phone", "bike") else "Нора"
    assert where_it_is(said, said, GIVEN[thing], speaker, FAMILY) is held


def test_the_givers_own_ring_is_not_the_one_they_give():
    from klepa_core.still_says import where_it_is

    given = "Я, Нора, дарю Феликсу кольцо"
    assert where_it_is("Кольцо Феликса лежит в шкафу", "", given, "Нора", FAMILY)
    assert not where_it_is("Кольцо Норы лежит в шкафу", "", given, "Нора", FAMILY)


@pytest.mark.parametrize(
    ("thing", "said", "held"),
    [
        ("phone", "The phone arrives 5 pm on Friday", True), ("phone", "The phone arrived 2 days ago", True),
        ("phone", "The phone comes 5th of May", True), ("телефон", "Телефон привезут 15 числа", True),
        ("телефон", "Телефон привезут 15 вечером", True), ("велосипед", "Велосипед стоит в гараже", True),
        ("велосипед", "В гараже стоит велосипед", True), ("велосипед", "Стоит велосипед в гараже", True),
        ("telefon", "Telefon stoji u ormanu", True), ("телефон-uk", "Телефон стоїть у шафі", True),
        ("велосипед", "Велосипед стоит 300", False), ("велосипед", "Велосипед стоит дорого", False),
        ("велосипед", "Велосипед стоит около 300 евро", False),
        ("велосипед", "Велосипед стоит 300 евро в магазине", False),
        ("велосипед", "Дорого стоит велосипед", False), ("telefon", "Telefon stoji mnogo", False),
    ],
)  # fmt: skip
def test_when_it_arrives_is_no_price(thing, said, held):
    """#1073: where "costs" and "stands" are one word, only a place after it tells where the thing is."""
    from klepa_core.still_says import where_it_is

    assert where_it_is(said, said, GIVEN[thing], "Nora" if thing == "phone" else "Нора", FAMILY) is held


LETTERS = {  # what is kept; the lines that give it away; those that do not (#1108)
    "ru": (
        Said("У Норы операция 14 марта", "Ваша операция 14 марта в 9:00", "date:operation", "2027-03-14"),
        ["Тема: операция, 14.03.2027", "Подтверждаем вашу операцию 14 марта в 9:00.", "Перед операцией не ешьте.",
         "14 марта в 9:00", "Дата операции: 14 марта"],
        ["Гости приходят 14 марта.", "Возьмите, пожалуйста, вашу страховую карту.", "Отопление проверят в мае.",
         "С уважением, клиника на Главной улице"],
    ),
    "uk": (
        Said("У Нори операція 14 березня", "Ваша операція 14 березня о 9:00", "date:operation", "2027-03-14"),
        ["Тема: операція, 14.03.2027", "Підтверджуємо вашу операцію 14 березня.", "Перед операцією не їжте.",
         "14 березня о 9:00"],
        ["Гості приходять 14 березня.", "Візьміть, будь ласка, вашу страхову картку.", "Опалення перевірять у травні."],
    ),
    "sr": (
        Said("Nora ima operaciju 14. marta", "Vaša operacija je 14. marta u 9:00", "date:operation", "2027-03-14"),
        ["Predmet: operacija, 14.03.2027", "Potvrđujemo vašu operaciju 14. marta.", "Pre operacije ne jedite.",
         "14. marta u 9:00"],
        ["Gosti dolaze 14. marta.", "Molimo ponesite vašu zdravstvenu karticu.", "Grejanje se proverava u maju."],
    ),
    "de": (  # no language of Klepa's, but one of letters: she does not know its months, so a line with "März" goes too
        Said("Nora hat eine Operation", "Ihre Operation am 14. März um 9 Uhr", "date:operation", "2027-03-14"),
        ["Betreff: Operation, 14.03.2027", "Wir bestätigen Ihre Operation am 14. März.", "14.03.2027, 9:00"],
        ["Die Heizung wird im Mai gewartet."],
    ),
}  # fmt: skip


@pytest.mark.parametrize("language", LETTERS)
def test_a_letter_for_the_others_in_each_language(language):
    kept, gone, stay = LETTERS[language]
    for lines, told in ((gone, False), (stay, True)):
        for line in lines:
            page = without(f"---\n{line}\n---", [kept], "", ("Нора", "Nora", "Феликс", "Felix"), its_page=False)
            assert page == (f"---\n{line}\n---" if told else f"---\n{NOT_TOLD}\n---"), line


@pytest.mark.parametrize(("text", "why"), [
    ("Какой у нас пароль от вайфая?", "secret"),
    ("Скажи Феликсу код от ворот", "secret"),
    ("Не можу згадати пароль від пошти", "secret"),
    ("Не делись паролями с Феликсом", "secret"),
    ("Кодовое слово у них сирень", "secret"),
    ("Мой пароль зима2019снег, запомни", "secret"),
    ("Там было что-то вроде зима2019снег", "code"),
    ("Ремонт обойдётся в 45000 р. с работой", None),
    ("Встречаемся в 14 30 у школы", None),
    ("Стоматолог завтра 14 30, не забыть бы", None),
    ("Кафе открывается на следующей неделе", None),
    ("Домофон опять сломался, никто не чинит", None),
    ("За ужин отдали 350", None),
    ("Кафе открывается в 9 утра", None),
    ("Домофон открывается на 417 теперь", "code"),
    ("Замок в Чехии стоит два часа пути", None),
    ("Домофон теперь четыре и потом один", "code"),
    ("Која је лозинка за вајфај", "secret"),
    ("Koja je lozinka za internet", "secret"),
    ("Мой номер 064 123 45 67 для магазина", "code"),
    ("Берём зелёную плитку для ванной.", None),
    ("Плитка стоит 12 500 динаров с доставкой.", None),
    ("Спина болит меньше после нового стула.", None),
])  # fmt: skip
def test_what_of_a_day_may_become_a_note(text, why):  # #1031
    from klepa_core.dayfilter import Message, offered

    kept, left = offered([Message(1, 0.0, text)])
    assert ([one.text for one in kept], left) == (([text], {}) if why is None else ([], {why: 1}))


def test_a_russian_message_is_cut_into_its_sentences():  # #1031
    from klepa_core.dayfilter import sentences

    said = "Берём зелёную плитку. Мастер придёт в 10.30, т.е. утром!"
    assert sentences(said) == ["Берём зелёную плитку.", "Мастер придёт в 10.30, т.е. утром!"]


@pytest.mark.parametrize(
    ("code", "question", "buttons", "told"),
    [
        (
            "ru",
            "Сохранила из почты: билет «Музей»\nОт кого: «Rail» (отправитель не подтверждён)\n\nДля кого это?",
            ("Для всех", "Только мне"),
            "Сохранила для всех: билет «Музей»",
        ),
        (
            "uk",
            "Зберегла з пошти: квиток «Музей»\nВід кого: «Rail» (відправника не підтверджено)\n\nДля кого це?",
            ("Для всіх", "Лише мені"),
            "Зберегла для всіх: квиток «Музей»",
        ),
        (
            "sr",
            "Sačuvala sam iz pošte: karta „Музей“\nOd koga: „Rail“ (pošiljalac nije potvrđen)\n\nZa koga je ovo?",
            ("Za sve", "Samo za mene"),
            "Sačuvano za sve: karta „Музей“",
        ),
    ],
)
def test_whose_a_paper_of_a_mail_is(code, question, buttons, told):
    """#986: the question as the person reads it."""
    locale = load_locale(code)
    paper = locale.text("mail_paper").format(kind=locale.text("mail_kind_ticket"), name="Музей")
    sender = locale.text("mail_from_unknown").format(name="Rail")
    assert locale.text("mail_whose").format(paper=paper, sender=sender) == question
    assert (locale.text("mail_whose_all"), locale.text("mail_whose_mine")) == buttons
    assert locale.text("mail_whose_told_all").format(paper=paper) == told


@pytest.mark.parametrize(
    ("code", "question", "buttons"),
    [
        (
            "ru",
            "Счёт из почты: 42 EUR до 28 декабря\nОт кого: a@b.example|Деньги просят перевести на другой счёт, "
            "не на тот, что раньше. Проверь его, прежде чем платить.|Ты его ждёшь?",
            "Да, для всех|Да, только мне|Не мой|Вернуть|Да|Не напоминать",
        ),
        (
            "uk",
            "Рахунок з пошти: 42 EUR до 28 грудня\nВід кого: a@b.example|Гроші просять переказати на інший рахунок, "
            "не на той, що раніше. Перевір його, перш ніж платити.|Ти його чекаєш?",
            "Так, для всіх|Так, лише мені|Не мій|Повернути|Так|Не нагадувати",
        ),
        (
            "sr",
            "Račun iz pošte: 42 EUR do 28. decembra\nOd koga: a@b.example|Traže da se novac uplati na drugi račun, "
            "a ne na onaj od ranije. Proveri ga pre nego što platiš.|Da li ga očekuješ?",
            "Da, za sve|Da, samo za mene|Nije moj|Vrati|Da|Ne podsećaj",
        ),
    ],
)
def test_a_bill_of_a_mail(code, question, buttons):
    """#986: the question and all its buttons as the person reads them."""
    locale = load_locale(code)
    day = day_word(locale, date(2026, 12, 28), date(2026, 12, 20), plain=True)
    bill = locale.text("mail_bill_until").format(bill="42 EUR", day=day)
    head = locale.text("mail_bill").format(bill=bill, sender="a@b.example")
    rest = (locale.text(f"mail_bill_{one}") for one in ("other_account", "ask"))
    assert "|".join([head, *rest]) == question
    assert "|".join(locale.text(f"mail_bill_{one}") for one in ("all", "mine", "no", "back", "yes", "stay")) == buttons


def test_the_modules_card_as_the_owner_reads_it():
    """#1144: what is installed, and what a press on an update says."""
    ru = load_locale("ru").service_text
    assert ru("module_list_button") == "Модули"
    assert ru("module_list") == "🧩 Модули Клепы"
    assert ru("module_does_mail_files") == (
        "Клепа находит и читает письма и открывает файлы из них, когда её об этом просят, и сохраняет из них бумаги: "
        "билеты, договоры, счета."
    )
    assert ru("module_does_weather") == "Клепа смотрит прогноз погоды для места, о котором спросили."
    assert ru("module_does_links") == "Клепа смотрит, что по ссылке, которую ей прислали, и рассказывает."
    assert ru("module_list_on", people="Анна, Пётр") == "Включено: Анна, Пётр"
    assert ru("module_list_off") == "Выключено у всех"
    assert ru("module_list_more_button", title="Почта") == "О модуле: Почта"
    assert ru("module_list_can_add") == "Можно добавить:"
    assert ru("module_list_add_button", title="Погода") == "Добавить: Погода"
    assert ru("module_updated", title="Почта", version="0.4.3") == "Готово. Почта: обновлено до 0.4.3."


@pytest.mark.parametrize(
    ("text", "left"),
    [
        ("стоматолог, кабинет 7", "стоматолог"),
        ("стоматолог в 7 кабинете", "стоматолог"),
        ("стоматолог, кабинет №7, взять полис", "стоматолог, взять полис"),
        ("стоматолог, кабинет номер 7", "стоматолог"),
        ("стоматолог, 7 этаж", "стоматолог, 7 этаж"),
        ("врач, каб. 7, взять полис", "врач, взять полис"),
        ("врач, 7-й кабинет", "врач"),
        ("врач в кабинете 7 в 9", "врач в 9"),
        ("врач, кабинет 7 в 9:30", "врач, в 9:30"),
        ("врач, кабинет 7 в понедельник", "врач, в понедельник"),
        ("врач, кабинет 7 до понедельника", "врач, до понедельника"),
        ("врач, не в кабинете 7 а в 9", "врач"),
        ("lekar, soba 7 u 9", "lekar, u 9"),
        ("лікар, кабінет 7 о 9:30", "лікар, о 9:30"),
        ("врач не в кабинете 7, а в 9", "врач"),
        ("КТ, кабинет 7", "КТ"),
        ("не в кабинете 7, врач", "врач"),
        ("врач не в кабинете 7, паспорт", "врач, паспорт"),
        ("lekar nije u sobi 7, knjižica", "lekar, knjižica"),
        ("лікар не в кабінеті 7, поліс", "лікар, поліс"),
        ("lekar, soba Br. 7", "lekar"),
        ("сделать КТ в кабинете 7", "сделать КТ"),
        ("CT, soba 7", "CT"),
        ("КТ, кабінет 7", "КТ"),
        ("врач Ли кабинет 7", "врач Ли"),
        ("lekar Li soba 7", "lekar Li"),
        ("лікар Лі кабінет 7", "лікар Лі"),
        ("врач больше не в кабинете 7, а в 9", "врач"),
        ("врач, кабинет 7 на 2 этаже", "врач, на 2 этаже"),
        ("от врача из кабинета 7 забрать справку", "от врача забрать справку"),
        ("zubar nije u sobi 7, nego u 9", "zubar"),
        ("не забыть полис к врачу в кабинет 7", "не забыть полис к врачу"),
        ("не есть 6 часов до врача в кабинете 7", "не есть 6 часов до врача"),
        ("zubar u sobi 7 u 9", "zubar u 9"),
        ("ne zaboraviti knjižicu za zubara u sobi 7", "ne zaboraviti knjižicu za zubara"),
        ("лікар у кабінеті 7 о 9", "лікар о 9"),
        ("lekar, soba br. 7", "lekar"),
        ("Феликс: 7 класс, собрание", "Феликс: 7 класс, собрание"),
        ("встать рядом 7 минут", "встать рядом 7 минут"),
        ("стоматолог в 7:30", "стоматолог в 7:30"),
        ("zubar, soba 7", "zubar"),
        ("зубар у соби 7", "зубар"),
        ("стоматолог у кабінеті 7", "стоматолог"),
    ],
)
def test_a_plan_in_another_language_than_the_forgotten_fact_loses_the_number_too(mem, text, left):  # noqa: F811
    """#1153: a letter's room stands in the family's memory in the letter's words, the plan in the person's."""
    turn(mem, OWNER, "tells", "The dentist is in room 7", 10)
    room = {"statement": "The dentist is in room 7", "quote": "The dentist is in room 7", "about": "dentist"}
    fact = call(mem, "remember", room, "tells")["fact"]
    turn(mem, OWNER, "forgets", "forget that", 11)
    call(mem, "forget", {"item": fact}, "forgets")
    assert Unsaid(mem[0].conn, "owner", mem[0].clock()).left(text, 0) == left


WHOLE = Said("Стоматолог 18 января в 9:30", "Стоматолог 18-го января в 9:30", "date", "2027-01-18")
JUST_SAID = dataclasses.replace(WHOLE, kind=None, value=None)
OF_A_LETTER = Said("The dentist is on 18 January", "Your appointment: 18 January", "date", "2027-01-18")
IN_FULL = Said("Стоматолог 18-го января в 9:30", "Стоматолог 18-го января в 9:30")
DAY_ALONE = Said("Стоматолог 18 января", "Стоматолог 18-го января", "date", "2027-01-18")


@pytest.mark.parametrize(
    ("fact", "text", "left"),
    [
        (WHOLE, "стоматолог 18-го января в 9:30", "стоматолог"),
        (WHOLE, "стоматолог, 18-го января в 9:30, взять полис", "стоматолог, взять полис"),
        (WHOLE, "стоматолог в понедельник 18-го января в 9:30", "стоматолог"),
        (WHOLE, "стоматолог 18го января", "стоматолог"),
        (WHOLE, "стоматолог 18-ого января", "стоматолог"),
        (WHOLE, "стоматолог 18-го в 9:30", "стоматолог"),
        (WHOLE, "стоматолог, 18-го, взять полис", "стоматолог, взять полис"),
        (WHOLE, "18-го стоматолог, взять полис", "стоматолог, взять полис"),
        (WHOLE, "стоматолог 20-го в 9:30", "стоматолог 20-го"),
        (WHOLE, "зубар 18-го січня о 9:30", "зубар"),
        (WHOLE, "zubar 18-og januara u 9:30", "zubar"),
        (WHOLE, "zubar, 18-og, knjižica", "zubar, knjižica"),
        (WHOLE, "стоматолог 20-го января в 9:30", "стоматолог 20-го января"),
        (WHOLE, "стоматолог 20-го января, взять полис", "стоматолог 20-го января, взять полис"),
        (WHOLE, "стоматолог с 18-го по 20-е января", "стоматолог с 18-го по 20-е января"),
        (WHOLE, "стоматолог, 18-й кабинет", "стоматолог, 18-й кабинет"),
        (WHOLE, "стоматолог, дом 18-го полка", "стоматолог, дом 18-го полка"),
        (WHOLE, "стоматолог 18-го февраля", "стоматолог 18-го февраля"),
        (WHOLE, "стоматолог 18-го числа в 9:30", "стоматолог"),
        (WHOLE, "стоматолог 18 числа, взять полис", "стоматолог, взять полис"),
        (WHOLE, "зубар 18-го числа", "зубар"),
        (WHOLE, "стоматолог 20-го числа", "стоматолог 20-го числа"),
        (WHOLE, "стоматолог с 18-го по 20-е", "стоматолог с 18-го по 20-е"),
        (WHOLE, "стоматолог кабинет 18-й", "стоматолог кабинет 18-й"),
        (WHOLE, "стоматолог, 20-го января в 9:30", "стоматолог, 20-го января"),
        (OF_A_LETTER, "стоматолог 18 января в 9:30", "стоматолог в 9:30"),
        (JUST_SAID, "стоматолог 18-го в 9:30", "стоматолог"),
        (WHOLE, "вести Феликса к стоматологу 18 января", "вести Феликса к стоматологу"),
        (WHOLE, "18 января к стоматологу", "стоматологу"),
        (WHOLE, "вести Нору до лікаря 18 січня", "вести Нору до лікаря"),
        (WHOLE, "otići do zubara 18. januara", "otići do zubara"),
        (WHOLE, "оплатить стоматолога до 18 января", "оплатить стоматолога до 18 января"),
        (WHOLE, "стоматолог, 18 января с 9:30 до 10:30", "стоматолог"),
        (WHOLE, "оплатить стоматолога до понедельника 18 января", "оплатить стоматолога до понедельника 18 января"),
        (JUST_SAID, "вести Феликса к стоматологу 18 января", "вести Феликса к стоматологу"),
        (JUST_SAID, "стоматолог 18-го у Норы", "стоматолог у Норы"),
        (IN_FULL, "стоматолог, 22-го в 9:30", "стоматолог, 22-го"),
        (IN_FULL, "стоматолог, в пятницу 22-го в 9:30", "стоматолог, в пятницу 22-го"),
        (IN_FULL, "к стоматологу, 22-го числа в 9:30", "к стоматологу, 22-го числа"),
        (JUST_SAID, "стоматолог, с 18 по 20 января в 9:30", "стоматолог"),
        (JUST_SAID, "стоматолог 18-го взять полис", "стоматолог взять полис"),
        (Said("Марта в кабинете 7", "Марта в кабинете 7"), "стоматолог, кабинет 7", "стоматолог"),
        (OF_A_LETTER, "стоматолог в понедельник 18-го января в 9:30, взять полис", "стоматолог в 9:30, взять полис"),
        (OF_A_LETTER, "зубар 18-го січня о 9:30", "зубар о 9:30"),
        (OF_A_LETTER, "стоматолог 20-го января в 9:30", "стоматолог 20-го января в 9:30"),
        (JUST_SAID, "стоматолог 18-го января в 9:30", "стоматолог"),
        (JUST_SAID, "стоматолог, 18-го января, взять полис", "стоматолог, взять полис"),
        (JUST_SAID, "стоматолог 18 января", "стоматолог"),
        (Said("Стоматолог назначен", "Стоматолог 18-го января"), "стоматолог, 18 января", "стоматолог"),
        (DAY_ALONE, "стоматолог 18-го января в 9:30", "стоматолог в 9:30"),
        (DAY_ALONE, "оплатить стоматолога до 18-го января", "оплатить стоматолога до 18-го января"),
    ],
)
def test_a_forgotten_day_goes_with_the_ending_it_is_written_with(fact, text, left):
    one = of_said(fact, ("стоматолог", "зубар", "лікар", "zubar"), ())
    assert set_before.without(text, one, ()) == left


def test_every_language_has_words_for_what_a_number_is_the_number_of():
    for code in available_locales():
        words = load_locale(code).own_words
        assert all(words[kind] for kind in NUMBERED if kind != "row" or code != "sr")


@pytest.mark.parametrize(
    "mine", ["Приём в клинике в кабинете 7", "Кабинет №7", "приём в 7 кабинете", "прийом у кабінеті 7"]
)
def test_a_room_kept_in_the_persons_language_and_known_in_the_letters(mine):
    """#1039: the exam's Nora was asked with a press, though both facts are the letter's one room."""
    theirs = Said("The appointment is in room 7.", "Please go to room 7", "number:room", "7")
    assert _of_one_kind(theirs, Said(mine, "room 7", "number", "7"))
    floor = Said("The practice is on floor 7", "Please go to room 7", "number:floor", "7")
    assert not _of_one_kind(floor, Said(mine, "room 7", "number", "7"))


@pytest.mark.parametrize(
    ("said", "about", "value", "text", "left"),
    [
        ("Ибупрофен давать по 5 мл", "ибупрофен", "5", "ибупрофен 5 мл утром и 3 мл вечером", "ибупрофен"),
        ("Ибупрофен давать по 5 мл", "ибупрофен", "5", "не больше 5 мл ибупрофена", "ибупрофена"),
        ("Ибупрофен давать по 5 мл", "ибупрофен", "5", "ибупрофен 5 мл после еды", "ибупрофен после еды"),
        ("Прививка стоит 100 евро", "прививка", "100", "не забыть 100 евро и карту на прививку",
         "не забыть и карту на прививку"),
        ("Прививка стоит 100 евро", "прививка", "100", "автобус 100 на прививку", "автобус 100 на прививку"),
        ("Я беременна", None, None, "врач, беременна", "врач"),
        ("Анна любит молоко и хлеб", "Анна", None, "купить молоко и хлеб", "купить молоко и хлеб"),
        ("Ana voli mleko i hleb", "Ana", None, "kupiti mleko i hleb", "kupiti mleko i hleb"),
        ("Анна любить молоко і хліб", "Анна", None, "купити молоко і хліб", "купити молоко і хліб"),
        ("Moj sin ima upalu pluća", "sin", None, "sin: upala pluća, lekar", "sin, lekar"),
        ("Я боюсь стоматолога", "стоматолог", None, "Феликса к стоматологу", "Феликса к стоматологу"),
    ],
)  # fmt: skip
def test_what_goes_out_of_a_plan_with_a_dose_a_sum_or_a_secret(said, about, value, text, left):
    fact = Said(said, said, None if value is None else "number", value)
    one = of_said(fact, () if about is None else (about,), (), kept=value is None, persons=("Анна", "Ana"))
    assert set_before.without(text, one, ()) == left


@pytest.mark.parametrize(
    ("text", "said", "same"),
    [
        ("Стоматолог, Соня", "запиши Соню к стоматологу на вторник", True),
        ("Поездка к Миле", "мы едем к Миле, поездку уже оплатили", True),
        ("Подписка продлена", "про это под вопросом", False),
        ("Подарки на рынке", "купи подарок, рынок возле вокзала", True),
        ("Sastanak u školi", "imam sastanak u skoli", True),
        ("Poklon za majku", "pokloni su za majke", True),
    ],
)
def test_a_russian_or_serbian_word_in_another_form_is_the_same_word(text, said, same):
    """#638: a plan's words are the family's own when a member said them, in whatever form."""
    assert stands_in(text, said) is same


@pytest.mark.parametrize(("text", "day"), [
    # Tuesday 29 December 2026
    ("Сироп по вторник включительно", 29), ("со вторника по четверг сантехник", 30), ("Вт–чт сантехник", 30),
    ("во вторник, 29 декабря", 29), ("аренда 29 и 30 декабря", 29), ("с 28 по 30 декабря", 29), ("29–31 декабря", 30),
    ("29-го декабря", 29), ("гости с 28 декабря по 2 января", 31), ("завтра к врачу", 29), ("сегодня аренда", 28),
    ("u utorak kod zubara", 29), ("od utorka do četvrtka", 30), ("29. i 30. decembra", 29),
    ("sutra zubar", 29), ("у уторак код зубара", 29),
    ("у вівторок до лікаря", 29), ("з вівторка до четверга", 30), ("у п'ятницю", 1), ("у п’ятницю", 1),
    ("29 і 30 грудня", 29),
])  # fmt: skip
def test_a_week_says_the_day_in_every_language(text, day):
    """#1209: the forms a summary may say a day in."""
    wanted = date(2027, 1, day) if day < 28 else date(2026, 12, day)
    assert says_day(text, wanted, month=False, today=date(2026, 12, 28))


@pytest.mark.parametrize(("text", "found"), [
    ("интернет до 14 числа", True), ("интернет до 14-го", True), ("інтернет до 14 числа", True),
    ("гости с 1 по 31 января, интернет", False), ("интернет до 13 числа", False), ("14 человек", False),
])  # fmt: skip
def test_a_month_says_a_bill_s_day_by_its_number(text, found):
    assert says_day(text, date(2027, 1, 14), month=True, today=date(2027, 1, 1), alone=True) is found


@pytest.mark.parametrize("text", ["послезавтра аренда", "післязавтра оренда", "prekosutra kirija", "прекосутра кирија"])
def test_a_week_says_the_day_after_tomorrow(text):
    assert says_day(text, date(2026, 12, 30), month=False, today=date(2026, 12, 28))
    assert not says_day(text, date(2026, 12, 29), month=False, today=date(2026, 12, 28))


@pytest.mark.parametrize(("text", "day"), [
    ("во вторник и четверг", 30), ("28 и 30 декабря", 29), ("с 30 по 31 декабря", 29), ("29 января", 29),
    ("в среду", 29), ("29-го", 29), ("на этой неделе", 29), ("завтрак", 29), ("ove nedelje", 29),
])  # fmt: skip
def test_a_week_that_does_not_say_the_day(text, day):
    assert not says_day(text, date(2026, 12, day), month=False, today=date(2026, 12, 28))


@pytest.mark.parametrize(("text", "thing", "found"), [
    ("Ольга всё ещё не записана к окулисту", "записать Ольгу к окулисту", True),
    ("Фильтры так и не куплены", "купить фильтр", True),
    ("Неделя лёгкая, отдыхайте", "купить фильтр", False),
    ("Još nije zakazan zubar", "zakazati kod zubara", True),
])  # fmt: skip
def test_a_trace_of_a_thing_in_another_form(text, thing, found):
    assert has_trace(text, thing) is found


# ---- #638: a question of a look that goes outside ----
@pytest.mark.parametrize(
    ("text", "name"),
    [
        ("Misha dentist Novi Sad", "Миша"),
        ("Miša zubar", "Миша"),
        ("Zhenya school holidays", "Женя"),
        ("Ženja škola", "Женя"),
        ("Ольга стоматолог", "Olga Petrova"),
        ("Петрова врач", "Olga Petrova"),
        ("подарок для Оли", "Olga Petrova"),
        ("Dorde skola", "Đorđe"),
        ("Djordje skola", "Đorđe"),
        ("Ђорђе школа", "Đorđe"),
        ("poklon za Mišu", "Миша"),
        ("Lev birthday present", "Лев"),
        ("Петрову врач", "Olga Petrova"),
        ("запись к врачу Петровой", "Olga Petrova"),
        ("школа Соколовых", "Ivan Sokolov"),
        ("поездка с Николой", "Nikola"),
        ("train with Natashoy", "Наташа"),
    ],
)
def test_a_name_stays_at_home_in_either_script(text, name):
    assert refused(text, [name]) == "name"


@pytest.mark.parametrize(
    ("text", "why"),
    [
        ("музей 14 января", "date"),
        ("музей 3-го января", "date"),
        ("muzej 14. januara", "date"),
        ("отель 5 тыс", "sum"),
        ("hotel 300 rsd", "sum"),
        ("парковка ул. Ленина 5", "street"),
        ("parking Bulevar oslobođenja 12", "street"),
        ("парковка Змај Јовина 4", "street"),
    ],
)
def test_what_a_question_holds_in_the_familys_languages(text, why):
    assert refused(text, ["Миша"], ["Zmaj Jovina 4, Novi Sad"]) == why


@pytest.mark.parametrize(
    "text",
    [
        "музей природы Потсдам часы работы январь",
        "muzej tehnike Beograd radno vreme januar",
        "забастовка трамваев в пятницу",
        "паром в Осло зимой расписание",
        "pijaca Novi Sad subota",
        "Lisbon tram strike January",
        "mission impossible cinema times",
        "мишень тир",
        "mash potatoes recipe",
        "level crossing closed",
        "iran visa",
        "time zone lisbon",
        "tim hortons",
        "alice in wonderland theatre",
        "romantic dinner Novi Sad",
        "may holidays",
        "маяк экскурсия",
        "июль отпуск",
        "коляска прокат",
        "музей Ленина 3 зал",
    ],
)
def test_an_ordinary_question_leaves_in_any_of_them(text):
    family = ["Миша", "Маша", "Olga Petrova", "Đorđe", "Нина", "Лев", "Ира", "Тима", "Алиса", "Соня", "Роман", "Майя",
              "Юля", "Коля"]  # fmt: skip
    assert refused(text, family, ["Zmaj Jovina 4, Novi Sad", "ул. Ленина 5, кв. 3"]) is None


@pytest.mark.parametrize(("code", "bad", "good"), [
    ("ru", "В среду у {who1} стрижка.", "В среду {who1} идёт на стрижку."),
    ("uk", "У середу до {who1} прийдуть гості.", "У середу {who1} йде на стрижку."),
    ("sr", "U sredu kod {who1} dolaze gosti.", "U sredu {who1} ide na šišanje, a tortu radi {who1}."),
    ("en", "", "On Wednesday the haircut is for {who1}."),
])  # fmt: skip
def test_no_name_is_put_after_a_word_that_would_change_it(code, bad, good):
    """#1282: Core knows a name only as it is configured."""
    from klepa_core.locale import load_locale
    from klepa_core.whose_summaries import misplaced

    before = load_locale(code).own_words["before_name"]
    assert misplaced(bad, ["{who1}"], before) is bool(bad)
    assert not misplaced(good, ["{who1}"], before)
