"""What the owner reads before a module is allowed (#635, #879): a card a person understands at once, and Details with
all that a module asks for and all that the model is told of it. A module that comes with Klepa speaks for itself on the
card. Of a stranger's, Core says what it can reach, and the author's words stand as a quotation."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ..locale import Locale
from .budget import module_lines
from .bundle import Bundle
from .store import described

CARD_UNITS = 4000  # Telegram takes 4096 UTF-16 units in one message
# The tools of Klepa's own modules that her locales have words for: what each does, and, of one that came with an
# update, what is new for a person (#1138).
OWN_TOOLS = {("mail", "search"), ("mail", "read"), ("mail", "file"), ("weather", "forecast")}
NEW_TOOLS = {("mail", "file")}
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

    def text(self) -> str:
        """What to know before a press. What is said as Core's own word is what Core enforces, or Klepa's own code."""
        parts = [self._head(), self._news() if self.before is not None else self._what(), self._needs()]
        if not self.own:
            parts.append([self._say("trust")])
        return "\n\n".join("\n".join(lines).strip() for lines in parts if lines)

    def details(self) -> str:
        """All a module asks for and all Klepa will be told of it. Nothing of it is ever cut."""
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
        parts = [
            [say("details", title=bundle.title, version=version, author=bundle.author, source=source)],
            way_out,
            [say("details_tools"), *tools],
            [say("details_words"), *module_lines(described(bundle, self.tools))],
        ]
        if bundle.connect is not None:
            asked = [f"\u2022 {one.said(self.locale.code)}" for one in (*bundle.connect.plain, bundle.connect.secret)]
            parts.insert(3, [say("details_connect"), *asked, say("details_secret")])
        if bundle.has_skills:
            parts.append([say("details_skills")])
        return "\n\n".join("\n".join(lines) for lines in parts)

    def now(self) -> list[str]:
        """What is new, once it is there."""
        return [] if self.before is None else self._news(done=True)

    def fits(self) -> bool:
        return fits(self.text()) and fits(self.details())

    def _head(self) -> list[str]:
        title, about = self.bundle.title, self.bundle.said(self.locale.code)
        if not self.own:
            key = "stranger" if self.old is None else "stranger_update"
            by = self._say("by", author=self.bundle.author, source=self.source)
            return [self._say(key, title=title), "", by]
        if self.old is not None:
            return [self._say("update", title=title)]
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

    def _news(self, *, done: bool = False) -> list[str]:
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
                found.append(self._say("new_tools", tools=self._say("can_connect_mail")))
        there = {(rule.name, rule.cls) for rule in old.tools}
        tools = [rule.name for rule in new.tools if (rule.name, rule.cls) not in there]
        if self.own:  # in words: a tool's name tells a person nothing (#1138)
            said = [name for name in tools if (new.id, name) in NEW_TOOLS]
            found += [self._say(f"{'now' if done else 'new'}_{new.id}_{name}") for name in said]
            tools = [name for name in tools if name not in said]
            if new.id == "mail" and _several(new) and not _several(old):
                found.append(self._say(f"{'now' if done else 'new'}_mail_several"))
        if tools:
            found.append(self._say("new_tools", tools=", ".join(tools)))
        if new.connect is not None and old.connect is None:
            found.append(self._say("first_account"))
        elif new.connect is not None and old.connect is not None and old.connect.names != new.connect.names:
            found.append(self._say("new_account"))
        words = module_lines(described(new, self.tools))
        # new tools and accounts bring words of their own; a stranger's other words are news beside any other
        if (not found and list(self.before.words) != words) or (not self.own and {*self.before.words} - {*words}):
            found.append(self._say("new_words"))
        return found or [self._say("same")]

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


def _several(bundle: Bundle) -> bool:
    return bundle.connect is not None and bundle.connect.several


def _by_server(bundle: Bundle) -> bool:
    """It goes to the mail server of whoever links their mailbox."""
    return bundle.connect is not None and bool(bundle.connect.server)


def fits(text: str) -> bool:
    return len(text.encode("utf-16-le")) // 2 <= CARD_UNITS
