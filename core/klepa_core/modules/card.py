"""What the owner reads before a module is allowed (#635, #879): a card a person understands at once, and Details with
all that a module asks for and all that the model is told of it. A module that comes with Klepa speaks for itself on the
card. Of a stranger's, Core says what it can reach, and the author's words stand as a quotation. An update says first
what is new (#1226): the bundle's own log, and apart from it, always, what Core itself sees."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ..locale import Locale
from . import news
from .budget import module_lines
from .bundle import Bundle
from .store import described

CARD_UNITS = 4000  # Telegram takes 4096 UTF-16 units in one message
CARD_CHANGES = 5  # versions on the card of an update; the rest is in the log
LOG_PAGE = 10  # versions on a page of it: so many of the longest sentences always fit
# The tools of Klepa's own modules that her locales have words for: what each does (#1138).
OWN_TOOLS = {("mail", "search"), ("mail", "read"), ("mail", "file"), ("weather", "forecast")}
OWN_MODULES = {"mail", "weather"}  # of which she says in one line what they do (#1144)
PROVIDERS = {"anthropic": "Anthropic", "openai": "OpenAI"}


@dataclass(frozen=True)
class Before:
    """What is installed now, when its files are still those the owner allowed."""

    bundle: Bundle
    words: Sequence[str]  # what the model is told of it


@dataclass(frozen=True)
class Card:
    locale: Locale
    bundle: Bundle
    tools: Mapping[str, Any]  # as the module lists them (`pinned`)
    source: str  # the name of the folder it came from; "" when nobody knows any more
    own: bool  # it comes with Klepa, by its files
    provider: str | None  # whose model reads what it brings
    old: str | None = None  # the version that is installed
    before: Before | None = None
    others: Collection[Bundle] = ()  # that come with it
    skipped: Collection[str] = ()  # versions the owner passed over since

    def text(self, more: str = "") -> str:
        """What to know before a press, with what Core adds at the end (`more`). What is said as Core's own word is what
        Core enforces, or Klepa's own code."""
        trust = [] if self.own else [self._say("trust")]
        if self.old is None:
            return _joined(self._head(), self._what(), self._needs(), trust, [more])
        seen = self._seen() if self.before is not None else self._what()
        return self._with_changes(self._head(), [seen, self._needs(), trust, [more]])

    def result(self, more: str = "") -> str:
        """What the card of an update becomes once it is done."""
        done = self.locale.service_text("module_updated", title=self.bundle.title, version=self.bundle.version)
        return self._with_changes([done], [self._seen() if self.before is not None else [], [more]])

    def details(self, newer: str = "") -> str:
        """All a module asks for and all Klepa will be told of it. Nothing of that is ever cut: only the line of what it
        does goes when there is no room. `newer`: the version that could be had."""
        full = self._details(newer, does=True)
        return full if fits(full) else self._details(newer, does=False)

    def _details(self, newer: str, *, does: bool) -> str:
        bundle, say = self.bundle, self._say
        version = bundle.version if self.old is None else f"{self.old} \u2192 {bundle.version}"
        source = say("details_source", source=self.source) if self.source else say("details_stranger")
        source = say("details_own") if self.own else source
        hosts = ", ".join(f"{host}:{port}" for host, port in bundle.hosts)
        by_server = _by_server(bundle)
        way_out = [say("details_server" if by_server else "details_no_hosts")]
        if hosts:
            way_out = [say("details_hosts", hosts=hosts)]
        if by_server and not self.own:
            way_out.append(say("details_unchecked"))
        if (hosts or by_server) and not self.own:
            way_out.append(say("details_tenants"))
        tools = [f"\u2022 {self._tool(rule.name, rule.cls)}" for rule in bundle.tools]
        asked = []
        if bundle.connect is not None:
            fields = [f"\u2022 {one.said(self.locale.code)}" for one in (*bundle.connect.plain, bundle.connect.secret)]
            asked = [say("details_connect"), *fields, say("details_secret")]
        return _joined(
            [say("details", title=bundle.title, version=version, author=bundle.author, source=source)],
            [say("there", version=newer)] if newer else [],
            [self._does()] if does else [],
            way_out,
            [say("details_tools"), *tools],
            asked,
            [say("details_skills")] if bundle.has_skills else [],
            [say("details_words"), *module_lines(described(bundle, self.tools))],
        )

    def fits(self) -> bool:
        return fits(self.text()) and fits(self.details())

    def _head(self) -> list[str]:
        title, about = self.bundle.title, self.bundle.said(self.locale.code)
        if not self.own:
            key = "stranger" if self.old is None else "stranger_update"
            by = self._say("by", author=self.bundle.author, source=self.source)
            return [self._say(key, title=title), *([] if self.old is None else [self._versions()]), "", by]
        if self.old is not None:
            return [self._say("update", title=title), self._versions()]
        return [about["ask"] if about else self._say("ask", title=title)]

    def _what(self) -> list[str]:
        about = self.bundle.said(self.locale.code)
        provider = None if self.provider is None else PROVIDERS.get(self.provider, self.provider)
        read_by = [] if provider is None else [self._say("provider", provider=provider)]
        if self.own and about:
            accounts = [about["accounts"]] if "accounts" in about else []
            return [about["does"], about["does_not"], "", *accounts, *read_by]
        hosts = ", ".join(host for host, _ in self.bundle.hosts)
        can = [
            *([self._say("can_connect", hosts=hosts)] if hosts else []),
            *([self._say("can_connect_mail")] if _by_server(self.bundle) else []),
            *([self._say("can_account")] if self.bundle.connect is not None else []),
            self._say("can_questions"),
        ]
        return [
            *([self._say("author_says", text=about["does"]), ""] if about else []),
            self._say("can"),
            *(f"\u2022 {line}" for line in can),
            "",
            self._say("cannot" if hosts or _by_server(self.bundle) else "cannot_offline"),
            *(["", *read_by] if read_by else []),
        ]

    def _versions(self) -> str:
        return f"{self.old} \u2192 {self.bundle.version}"

    def _does(self) -> str:
        if self.own:
            return own_does(self.locale, self.bundle.id, {rule.name for rule in self.bundle.tools})
        about = self.bundle.said(self.locale.code)
        return self._say("author_says", text=about["does"]) if about else ""

    def _with_changes(self, head: list[str], rest: list[list[str]]) -> str:
        """As many changes as there is room for; what Core says itself is never left out for them."""
        text = ""
        for room in range(CARD_CHANGES, -1, -1):
            text = _joined(head, self._changes(room), *rest)
            if fits(text):
                break
        return text

    def _changes(self, room: int) -> list[str]:
        """What the log says of the versions between the installed one and this, the newest first."""
        assert self.old is not None
        if not news.newer(self.bundle.version, self.old):
            return [self._say("changes_older", old=self.old)]
        if not self.bundle.changes:
            return [] if self.own else [self._say("changes_none")]
        versions = news.between(self.bundle, self.old)
        lines = [self._say("changes" if self.own else "changes_stranger")] if room else []
        lines += log_lines(self.locale, self.bundle, versions[:room], own=self.own, skipped=self.skipped)
        if left := len(versions) - room:
            lines += [self._say("changes_more", count=self.locale.count("changes", left))] if left > 0 else []
        if news.gaps(self.bundle, self.old, self.skipped):
            lines.append(self._say("changes_gaps"))
        return lines

    def _seen(self) -> list[str]:
        """What Core itself sees of the update, always against what is installed. Of a stranger's module it says so too
        when there is nothing: no sentence of the author's can then stand for it."""
        assert self.before is not None
        old, new = self.before.bundle, self.bundle
        found = []
        if hosts := [host for host, port in new.hosts if (host, port) not in old.hosts]:
            found.append(self._say("new_hosts", hosts=", ".join(hosts)))
        if _by_server(new) and not _by_server(old):
            if self.own:
                found.append(self._say("new_server"))
                found += [self._say("links_stay")] if old.connect is not None else []
            else:  # what it does there is its author's word: Core knows only where it goes
                found.append(self._say("can_connect_mail"))
        there = {(rule.name, rule.cls) for rule in old.tools}
        for rule in new.tools:
            if (rule.name, rule.cls) not in there:
                found.append(self._say("new_tools", tools=self._tool(rule.name, rule.cls)))
        if new.connect is not None and old.connect is None:
            found.append(self._say("first_account"))
        elif new.connect is not None and old.connect is not None and old.connect.names != new.connect.names:
            found.append(self._say("new_account"))
        if _several(new) and not _several(old):
            found.append(self._say("new_several"))
        words = module_lines(described(new, self.tools))
        # a new tool or account brings words of its own; that others went is said beside it
        if not self.own and ({*self.before.words} - {*words} or (not found and list(self.before.words) != words)):
            found.append(self._say("new_words"))
        if self.own and not found:
            return []
        lines = [f"\u2022 {line}" for line in found or [self._say("seen_nothing")]]
        return [self._say("seen" if self.own else "seen_stranger"), *lines]

    def _tool(self, name: str, cls: str) -> str:
        if self.own and (self.bundle.id, name) in OWN_TOOLS:
            return self.locale.service_text(f"module_tool_{self.bundle.id}_{name}")
        return f"{name}: {self.locale.service_text(f'module_tool_{cls}')}"

    def _needs(self) -> list[str]:
        lines = []
        if askers := [other.title for other in self.others if self.bundle.id in other.needs]:
            lines.append(self._say("needed_by", modules=", ".join(askers)))
        if self.bundle.needs:
            wanted = ", ".join(f"{one} {versions}" for one, versions in self.bundle.needs.items())
            lines.append(self._say("needs", modules=wanted))
        return lines

    def _say(self, key: str, **fields: Any) -> str:
        return self.locale.service_text(f"module_card_{key}", **fields)


def _joined(*parts: Sequence[str]) -> str:
    found = ["\n".join(lines).strip() for lines in parts]
    return "\n\n".join(text for text in found if text)


def own_does(locale: Locale, module_id: str, tools: Collection[str]) -> str:
    """What one of Klepa's own modules does, in one line of hers."""
    files = "_files" if module_id == "mail" and "file" in tools else ""
    return locale.service_text(f"module_does_{module_id}{files}") if module_id in OWN_MODULES else ""


def log_lines(
    locale: Locale,
    bundle: Bundle,
    versions: Sequence[str],
    *,
    own: bool,
    skipped: Collection[str] = (),
    installed: str | None = None,
) -> list[str]:
    """A line for each version; a stranger's sentence stands in quotation marks, which it cannot leave (bundle.py)."""
    lines = []
    for version in versions:
        said = bundle.change(version, locale.code)
        said = said if own else locale.service_text("module_card_quoted", text=said)
        mark = "installed" if version == installed else "skipped" if version in skipped else ""
        lines.append(
            f"\u2022 {version}: {said}" + (f" {locale.service_text(f'module_card_mark_{mark}')}" if mark else "")
        )
    return lines


def log_page(
    locale: Locale, bundle: Bundle, page: int, *, own: bool, skipped: Collection[str], installed: str
) -> tuple[str, int, int]:
    """A page of the whole log, which page it is and how many there are; one that is no more gives the last."""
    versions = news.log(bundle)
    pages = (len(versions) + LOG_PAGE - 1) // LOG_PAGE
    page = min(max(page, 1), pages)
    lines = log_lines(
        locale, bundle, versions[(page - 1) * LOG_PAGE : page * LOG_PAGE], own=own, skipped=skipped, installed=installed
    )
    head = locale.service_text("module_log", title=bundle.title, version=bundle.version)
    says = [] if own else [locale.service_text("module_log_stranger")]
    return _joined([head], [*says, *lines]), page, pages


def _several(bundle: Bundle) -> bool:
    return bundle.connect is not None and bundle.connect.several


def _by_server(bundle: Bundle) -> bool:
    """It goes to the mail server of whoever links their mailbox."""
    return bundle.connect is not None and bool(bundle.connect.server)


def fits(text: str) -> bool:
    return len(text.encode("utf-16-le")) // 2 <= CARD_UNITS
