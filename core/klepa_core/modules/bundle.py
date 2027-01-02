"""A module's folder (#635): an Agent Plugins bundle (`plugin.json`, `mcp.json`) and Klepa's own manifest beside them.
Everything is checked here before the owner is asked; what Core runs later is a copy with the same hash."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import string
import tomllib
import unicodedata
from collections.abc import Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from ..processing.sandbox import MODULE_ENV
from .builtin import BUILTINS, MODULES_CARD, NEWS
from .schema import NAME, SchemaRefused, check_schema, one_line, plain

MODULE_API = (1, 4)
# 1.1: [about], and server of [connect]. 1.2: several of [connect], item and news of [[tool]].
# 1.3: told_with of [[tool]]. 1.4: [changes]
MAX_TOLD = 1200  # characters of all that is told with one answer, which OpenClaw writes to a file from 16,000 on
MAX_FILES = 200
MAX_ENTRIES = 1000  # files and folders
MAX_BYTES = 5 * 1024 * 1024
MAX_TOOLS = 20
MAX_NEEDS = 5
MANIFEST = "io.github.pagrom.klepa/klepa-module.toml"
MCP_SCHEMA = "https://agent-plugins.org/schemas/1.0.0/mcp.schema.json"
LEFT_OUT = {".git", ".DS_Store", "__pycache__"}  # a cloned folder installs; none of it is hashed, copied or run

ID = re.compile(r"[a-z][a-z0-9]{1,15}")
VERSION = re.compile(r"\d{1,6}\.\d{1,6}\.\d{1,6}", re.ASCII)
API_RANGE = re.compile(r">=(\d{1,6})\.(\d{1,6})(?:,<(\d{1,6})(?:\.(\d{1,6}))?)?", re.ASCII)
NEED_RANGE = re.compile(r">=(\d{1,6}(?:\.\d{1,6}){0,2})(?:,<(\d{1,6}(?:\.\d{1,6}){0,2}))?", re.ASCII)
ENDLESS = (10**6, 0, 0)  # above every version
# a name of the public DNS: its last label starts with a letter, so no address and no bare name passes
HOST = re.compile(r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?")

KEYS = {
    "id",
    "version",
    "klepa",
    "kind",
    "scope",
    "title",
    "author",
    "hint",
    "network",
    "connect",
    "tool",
    "needs",
    "about",
    "changes",
}
ABOUT = ("title", "ask", "does", "does_not", "next")  # and "accounts", for a module that links
OWN_FIELDS = {"forward", "server", "login"}  # KLEPA_FORWARD and the like are Core's
ANY_WORD = "[!-~]{8,64}"  # a password of a service that does not say what its passwords look like
OWN_TOOLS = {"link", "unlink"}  # Core's, for a module with [connect]
MAX_PLAIN = 3
MAX_HOSTS = 20
MAX_LANGUAGES = 20
MAX_CHANGES = 100  # versions in the log
CHANGE_UNITS = 200  # UTF-16, as Telegram counts
# What Telegram would make tappable, what ends a quotation, and what looks like nothing: the owner reads a stranger's
# sentence beside Core's own (#1226).
_NOT_IN_A_CHANGE = re.compile(
    r"://|(?<!\w)[@#/]\w|\w\.[^\W\d_]{2,}|\d(?:[ ()-]*\d){6,}|  "
    "|['`\u00b4\u2018\u2019\u201a\u201b]{2}"
    '|["\u201c\u201d\u201e\u201f\u00ab\u00bb\u2800\u3164\u115f\u1160\uffa0]'
)
LANGUAGE = re.compile(r"[a-z]{2}")
PATTERN_CHARS = 120
PATTERN_WAYS = 20_000  # in how many ways a pattern may be tried on one text
_ESCAPE = r"\\[sdw!-/:-@\[-`{-~]"
_PIECE = re.compile(
    rf"(?:\[\^?(?:{_ESCAPE}|[^\]\\\[])+\]|{_ESCAPE}|[^()\[\]{{}}*+?^$\\])(\?|\{{(\d{{1,3}})(?:,(\d{{1,3}}))?\}})?"
)
MAX_ENDS = 30
LATER = ("feed", "wake", "prompt", "limits")  # the spec has them, this Core does not


class BundleRefused(SchemaRefused):
    pass


@dataclass(frozen=True)
class ToolRule:
    name: str
    cls: str  # "read": the person's own account; "query": what is asked goes to a third party
    item: str = ""  # the argument that is the id of a thing it named before: that one's account is asked
    news: bool = False  # with `new: true` it tells what came since the person last asked
    told_with: str = ""  # the tool with whose answers the model is told of this one, instead of in every prompt


@dataclass(frozen=True)
class Field:
    """One thing a person gives to link their account. A secret is one line of ASCII, on which Python and the plugin's
    JavaScript read a pattern alike."""

    name: str
    kind: str  # "text": the model passes it; "secret": Core takes it from the person's next message
    pattern: str
    help: str
    helps: Mapping[str, str] = field(default_factory=dict)  # by language, where Core itself says it to a person
    ends: Sequence[str] = ()  # of a text: it must end in one of these

    def __post_init__(self) -> None:
        object.__setattr__(self, "ends", tuple(self.ends))  # JSON gives a list

    def said(self, language: str) -> str:
        return self.helps.get(language, self.help)

    def taken(self, text: str) -> str | None:
        """The value a text holds, if the whole of it is one."""
        value = spaced(text).strip() if self.kind == "secret" else text.strip()
        sound = value.isascii() and value.isprintable() if self.kind == "secret" else plain(value)
        if self.ends and not value.lower().endswith(tuple(self.ends)):
            return None
        return value if sound and re.fullmatch(self.pattern, value) else None

    def among(self, text: str, *, anywhere: bool) -> bool:
        """Whether a secret stands in a text that is more than that: with words that are not Latin around it, after
        "password:", in a line of its own. `anywhere`: among any words, which four short English ones may be too."""
        text = spaced(text)
        latin = _FOREIGN.sub(" ", text)
        for lines in (
            latin,
            re.sub(r"\S+", lambda word: word[0] if word[0].isascii() else " ", text),
        ):  # "\u0161ifra" is no word less its first letter
            for line in lines.splitlines():
                for part in (line, *(line.partition(mark)[2] for mark in (":", "=", " - ", "?"))):
                    if self.taken(part) is not None or self.taken(part.strip(" \t" + string.punctuation)) is not None:
                        return True
        found = anywhere and "?" not in text and re.search(rf"(?<![A-Za-z0-9])(?:{self.pattern})(?![A-Za-z0-9])", latin)
        return bool(found)


_FOREIGN = re.compile(r"[^\x00-\x7f]+")


def spaced(text: str) -> str:
    """With plain spaces and hyphens for all others, without what cannot be seen, and with a new line for a control
    character: a person copies them with a secret, and a phone writes dashes of its own."""
    found = []
    for char in text:
        kind = unicodedata.category(char)
        if kind != "Cf":
            found.append({"Zs": " ", "Pd": "-", "Cc": "\n" if char != "\t" else char}.get(kind, char))
    return "".join(found)


@dataclass(frozen=True)
class Connect:
    check: str  # a tool of the server that Core alone calls: does what was given work?
    plain: tuple[Field, ...]
    secret: Field
    server: str = ""  # imap: Core finds the mail server of the address, and the person confirms it (#880)
    several: bool = False  # one person may link more than one account (#1173)

    @property
    def names(self) -> tuple[str, ...]:
        return (*(field.name for field in self.plain), self.secret.name)


@dataclass(frozen=True)
class Bundle:
    root: Path
    id: str
    version: str
    title: str
    author: str
    hint: str
    hosts: tuple[tuple[str, int], ...]
    tools: tuple[ToolRule, ...]
    command: str
    args: tuple[str, ...]
    env: Mapping[str, str]
    cwd: str
    has_skills: bool
    sha256: str
    needs: Mapping[str, str] = field(default_factory=dict)  # ids of other modules, and the versions that will do
    connect: Connect | None = None
    about: Mapping[str, Mapping[str, str]] = field(default_factory=dict)  # by language: what a person reads of it
    changes: Mapping[str, Mapping[str, str]] = field(default_factory=dict)  # by version and language: what it brought

    def said(self, language: str) -> Mapping[str, str]:
        """Its own words for a person, in their language if it has them; empty when it has none."""
        return self.about.get(language) or self.about.get("en", {})

    def change(self, version: str, language: str) -> str:
        said = self.changes[version]
        return said.get(language) or said["en"]

    def named(self, language: str) -> Bundle:
        """By the title a person of this language reads."""
        return replace(self, title=self.said(language).get("title", self.title))


def read_bundle(root: Path, *, forbidden_hosts: Collection[str]) -> Bundle:
    files = dict(_files(root))
    plugin = _json(files, "plugin.json")
    if not isinstance(plugin, dict) or not isinstance(plugin.get("name"), str) or not plugin["name"].strip():
        raise BundleRefused("plugin.json must hold a name")
    server = _server(_json(files, "mcp.json"))
    manifest = _manifest(files)
    tools = _tools(manifest.get("tool"))
    hosts = _hosts(manifest.get("network", {}), {host.lower().removesuffix(".") for host in forbidden_hosts})
    connect = _connect(manifest.get("connect", {}), {tool.name for tool in tools})
    if connect is not None and connect.server and hosts:
        raise BundleRefused("connect: a module with a server has no hosts of its own")
    module_id = _matching(manifest, "id", ID)
    if module_id in BUILTINS or module_id in (MODULES_CARD.id, NEWS.id):
        raise BundleRefused(f"id: {module_id} is a name of Klepa's own")
    version = _matching(manifest, "version", VERSION)
    return Bundle(
        root=root,
        id=module_id,
        version=version,
        title=_text(manifest, "title", 60),
        author=_text(manifest, "author", 80),
        hint=_text(manifest, "hint", 300),
        hosts=hosts,
        tools=tools,
        command=server["command"],
        args=tuple(server["args"]),
        env=server.get("env", {}),
        cwd=server.get("cwd", "${PLUGIN_ROOT}"),
        has_skills=any(name.startswith("skills/") for name in files),
        sha256=_digest(files),
        needs=_needs(manifest.get("needs", {})),
        connect=connect,
        about=_about(manifest.get("about", {})),
        changes=_changes(manifest.get("changes", {}), version),
    )


def digest(root: Path) -> str:
    """Of the files' names and contents, and of nothing else."""
    return _digest(dict(_files(root)))


def copy_bundle(bundle: Bundle, target: Path) -> None:
    """Exactly what the hash counts, into a new folder only Core's user can read."""
    target.mkdir(mode=0o700)
    for name, path in _files(bundle.root):
        copy = target / name
        for folder in reversed(copy.relative_to(target).parents[:-1]):
            (target / folder).mkdir(mode=0o700, exist_ok=True)
        with open(os.open(copy, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as out:
            out.write(_read(path))
    if digest(target) != bundle.sha256:
        raise BundleRefused("the folder changed while it was read; try again")


def pinned(bundle: Bundle, listed: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """The tools the manifest names, as the server describes them. What else the server lists is never shown."""
    found: dict[str, Mapping[str, Any]] = {}
    for tool in listed:
        if not isinstance(tool, Mapping) or not isinstance(tool.get("name"), str):
            raise BundleRefused("the server lists a tool with no name")
        if tool["name"] in found:
            raise BundleRefused("the server lists two tools of one name")
        found[tool["name"]] = tool
    result = {}
    for rule in bundle.tools:
        if rule.name not in found:
            raise BundleRefused(f"tool {rule.name}: the server does not list it")
        description = found[rule.name].get("description", "")
        if not isinstance(description, str):
            raise BundleRefused(f"tool {rule.name}: its description must be a text")
        schema = found[rule.name].get("inputSchema")
        try:
            check_schema(rule.name, schema)
        except SchemaRefused as refused:
            raise BundleRefused(f"tool {refused}") from refused
        assert isinstance(schema, dict)
        fields = schema.get("properties", {})
        if rule.item and fields.get(rule.item, {}).get("type") != "string":
            raise BundleRefused(f"tool {rule.name}: item {rule.item} is no argument of kind string")
        if rule.news and fields.get("new", {}).get("type") != "boolean":
            raise BundleRefused(f"tool {rule.name}: with news it takes new, a boolean")
        if bundle.connect is not None and bundle.connect.several and "account" in fields:
            raise BundleRefused(f"tool {rule.name}: account is an argument of Klepa's own")
        known: dict[str, Any] = {"class": rule.cls, "description": description, "schema": schema}
        # only when they are there: what an owner approved before stays the same
        known |= {"item": rule.item} if rule.item else {}
        known |= {"told_with": rule.told_with} if rule.told_with else {}
        result[rule.name] = known | ({"news": True} if rule.news else {})
    late = [
        one_line(f"{bundle.id}_{name}", tool["schema"], tool["description"])
        for name, tool in result.items()
        if "told_with" in tool
    ]
    if sum(map(len, late)) > MAX_TOLD:
        raise BundleRefused(f"tool: the tools with told_with take more than {MAX_TOLD} characters")
    if bundle.connect is not None and bundle.connect.check not in found:
        raise BundleRefused(f"connect: check {bundle.connect.check}: the server does not list it")
    return result


# --- the files ---


def _files(root: Path) -> list[tuple[str, Path]]:
    """Every file that counts, by its path in the bundle, in the order of those paths."""
    found: list[tuple[str, Path]] = []
    size = entries = 0
    try:
        for name, path, info in _walk(root, ""):
            entries += 1
            if entries > MAX_ENTRIES:
                raise BundleRefused(f"it has more than {MAX_ENTRIES} files and folders")
            if stat.S_ISDIR(info.st_mode):
                continue
            found.append((name, path))
            size += info.st_size
            if len(found) > MAX_FILES:
                raise BundleRefused(f"it has more than {MAX_FILES} files")
            if size > MAX_BYTES:
                raise BundleRefused(f"it is over {MAX_BYTES // 1024 // 1024} MiB")
    except OSError as error:
        raise BundleRefused(f"the folder cannot be read: {error.strerror}") from error
    return sorted(found, key=lambda item: os.fsencode(item[0]))


def _walk(folder: Path, prefix: str) -> Iterator[tuple[str, Path, os.stat_result]]:
    for entry in os.scandir(folder):
        if entry.name in LEFT_OUT:
            continue
        name = prefix + entry.name
        info = entry.stat(follow_symlinks=False)
        if stat.S_ISDIR(info.st_mode):
            yield name, Path(entry.path), info
            yield from _walk(Path(entry.path), name + "/")
        elif stat.S_ISREG(info.st_mode):
            yield name, Path(entry.path), info
        else:
            raise BundleRefused(f"{name} is a link or no plain file")


def _read(path: Path) -> bytes:
    try:
        with open(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as file:
            return file.read(MAX_BYTES + 1)
    except OSError as error:
        raise BundleRefused(f"{path.name} cannot be read: {error.strerror}") from error


def _digest(files: Mapping[str, Path]) -> str:
    whole = hashlib.sha256()
    for name, path in files.items():
        encoded = os.fsencode(name)
        whole.update(len(encoded).to_bytes(8) + encoded + hashlib.sha256(_read(path)).digest())
    return whole.hexdigest()


# --- plugin.json and mcp.json ---


def _json(files: Mapping[str, Path], name: str) -> Any:
    if name not in files:
        raise BundleRefused(f"{name} is missing")
    try:
        return json.loads(_read(files[name]))
    except (ValueError, RecursionError) as error:
        raise BundleRefused(f"{name} is no JSON") from error


def _server(mcp: Any) -> dict[str, Any]:
    if not isinstance(mcp, dict) or set(mcp) != {"$schema", "mcpServers"} or mcp["$schema"] != MCP_SCHEMA:
        raise BundleRefused(f"mcp.json must hold mcpServers and the $schema {MCP_SCHEMA}")
    servers = mcp["mcpServers"]
    if not isinstance(servers, dict) or len(servers) != 1:
        raise BundleRefused("mcp.json must name one server")
    (server,) = servers.values()
    if not isinstance(server, dict) or server.get("type") != "stdio":
        raise BundleRefused("mcp.json: the server's type must be stdio")
    if unknown := sorted(set(server) - {"type", "command", "args", "env", "cwd"}):
        raise BundleRefused(f"mcp.json: unknown keys: {', '.join(unknown)}")
    if server.get("command") != "python3":
        raise BundleRefused("mcp.json: command must be python3")
    args = server.get("args")
    if not isinstance(args, list) or not args or not all(isinstance(arg, str) and "\0" not in arg for arg in args):
        raise BundleRefused("mcp.json: args must be a list of texts and name the server's file")
    if args[0].startswith("-"):  # for one that links an account Core runs the file itself (process.py)
        raise BundleRefused("mcp.json: args must begin with the server's file, not with an option of Python's")
    env = server.get("env", {})
    if not isinstance(env, dict) or not all(
        MODULE_ENV.fullmatch(name) and isinstance(value, str) and "\0" not in value for name, value in env.items()
    ):
        raise BundleRefused("mcp.json: env must be texts by names in capitals, none beginning with DYLD_")
    first, *rest = str(server.get("cwd", "${PLUGIN_ROOT}")).split("/")
    if first not in ("${PLUGIN_ROOT}", "${PLUGIN_DATA}") or any(
        part in ("", ".", "..") or "$" in part for part in rest
    ):
        raise BundleRefused("mcp.json: cwd must be inside ${PLUGIN_ROOT} or ${PLUGIN_DATA}")
    return server


# --- the manifest ---


def _manifest(files: Mapping[str, Path]) -> dict[str, Any]:
    if MANIFEST not in files:
        raise BundleRefused(f"{MANIFEST} is missing")
    try:
        manifest = tomllib.loads(_read(files[MANIFEST]).decode())
    except (ValueError, RecursionError) as error:
        raise BundleRefused(f"{MANIFEST} is no TOML: {error}") from error
    _check_api(manifest.get("klepa"))  # first: a newer module may hold anything else
    for key, mine in (("kind", "ability"), ("scope", "personal")):
        value = manifest.get(key, mine)
        if value in ("behaviour", "shared"):
            raise BundleRefused(f"{key} {value} needs a newer Klepa")
        if value != mine:
            raise BundleRefused(f"{key} must be {mine}")
    for key in LATER:
        if key in manifest:
            raise BundleRefused(f"{key} needs a newer Klepa")
    if unknown := sorted(set(manifest) - KEYS):
        raise BundleRefused(f"unknown keys: {', '.join(unknown)}")
    return manifest


def _check_api(wanted: object) -> None:
    match = API_RANGE.fullmatch(wanted) if isinstance(wanted, str) else None
    if match is None:
        raise BundleRefused('klepa must be a range as ">=1.0,<2"')
    low = (int(match[1]), int(match[2]))
    high = (int(match[3]), int(match[4] or 0)) if match[3] else None
    if low > MODULE_API:
        raise BundleRefused(f"klepa {wanted}: the module needs a newer Klepa")
    if high is not None and high <= MODULE_API:
        raise BundleRefused(f"klepa {wanted}: the module is for an older Klepa")


def _about(value: object) -> dict[str, dict[str, str]]:
    if not isinstance(value, dict) or len(value) > MAX_LANGUAGES or not all(LANGUAGE.fullmatch(one) for one in value):
        raise BundleRefused(f"about must be a table by language, of at most {MAX_LANGUAGES}")
    if value and "en" not in value:
        raise BundleRefused("about: en must be among the languages")
    found = {}
    for language, texts in value.items():
        table = _table(texts, f"about: {language}", {*ABOUT, "accounts"}, later={})
        try:
            found[language] = {
                key: _text(table, key, 60 if key == "title" else 200)
                for key in (*ABOUT, "accounts")
                if key != "accounts" or key in table
            }
        except BundleRefused as refused:
            raise BundleRefused(f"about: {language}: {refused}") from refused
    return found


def _changes(value: object, own: str) -> dict[str, dict[str, str]]:
    if not isinstance(value, dict) or len(value) > MAX_CHANGES:
        raise BundleRefused(f"changes must be a table by version, of at most {MAX_CHANGES}")
    found: dict[str, dict[str, str]] = {}
    for version, texts in value.items():
        if not VERSION.fullmatch(version) or version != ".".join(str(part) for part in version_key(version)):
            raise BundleRefused(f"changes: {version} is no version as 1.2.3")
        if version_key(version) > version_key(own):
            raise BundleRefused(f"changes: {version} is above the module's own version, {own}")
        if not isinstance(texts, dict) or "en" not in texts or not all(LANGUAGE.fullmatch(one) for one in texts):
            raise BundleRefused(f"changes: {version} must be a table of texts by language with en among them")
        if len(texts) > MAX_LANGUAGES:
            raise BundleRefused(f"changes: {version} has more than {MAX_LANGUAGES} languages")
        for language, text in texts.items():
            sound = isinstance(text, str) and text.strip() and plain(text) and not _NOT_IN_A_CHANGE.search(text)
            if not sound or len(text.encode("utf-16-le")) // 2 > CHANGE_UNITS or _odd_space(text):
                raise BundleRefused(
                    f"changes: {version}: {language} must be one line of at most {CHANGE_UNITS} characters, with no "
                    "link, address, @name, #tag, /command or number of 7 digits or more (a date as 2026-12-28 is one), "
                    "no double quotation mark, and plain single "
                    "spaces"
                )
        found[version] = dict(texts)
    if found and own not in found:
        raise BundleRefused(f"changes: the module's own version, {own}, must be among them")
    return found


def _odd_space(text: str) -> bool:
    return any(char.isspace() and char != " " for char in text)


def _needs(value: object) -> dict[str, str]:
    if not isinstance(value, dict) or len(value) > MAX_NEEDS:
        raise BundleRefused(f"needs must be a table of at most {MAX_NEEDS} modules")
    for one, wanted in value.items():
        if not ID.fullmatch(one):
            raise BundleRefused("needs: a key must be a module's id")
        try:
            read_range(wanted)
        except ValueError:
            raise BundleRefused(f'needs: {one} must be a range as ">=0.1,<1"') from None
    return value


def read_range(wanted: object) -> tuple[tuple[int, ...], tuple[int, ...]]:
    """The first version that will do, and the first one after it that will not. ValueError when it does not read, or
    when no version is in it."""
    match = NEED_RANGE.fullmatch(wanted) if isinstance(wanted, str) else None
    if match is None:
        raise ValueError("no range")
    low, high = version_key(match[1]), version_key(match[2]) if match[2] else ENDLESS
    if low >= high:
        raise ValueError("an empty range")
    return low, high


def meets(version: str, wanted: str) -> bool:
    low, high = read_range(wanted)
    return low <= version_key(version) < high


def version_key(text: str) -> tuple[int, ...]:
    parts = [int(part) for part in text.split(".")]
    return tuple(parts + [0] * (3 - len(parts)))


def _connect(value: object, tools: Collection[str]) -> Connect | None:
    if isinstance(value, dict) and value.get("method", "none") == "none":
        _table(value, "connect", {"method"}, later={})
        return None
    table = _table(value, "connect", {"method", "check", "fields", "server", "several"}, later={"method": "secret"})
    server = table.get("server", "")
    if "server" in table and server != "imap":
        raise BundleRefused(f"connect: server {server!r} needs a newer Klepa")
    several = table.get("several", False)
    if not isinstance(several, bool):
        raise BundleRefused("connect: several must be true or false")
    check, fields = table.get("check"), table.get("fields")
    if not isinstance(check, str) or not NAME.fullmatch(check) or check in tools:
        raise BundleRefused("connect: check must name a tool of the server that is no [[tool]]")
    if not isinstance(fields, list):
        raise BundleRefused("connect: fields must be a list")
    found = [_connect_field(one, by_server=bool(server)) for one in fields]
    secrets = [one for one in found if one.kind == "secret"]
    others = tuple(one for one in found if one.kind == "text")
    if len(secrets) != 1:
        raise BundleRefused("connect: fields must hold one secret")
    if len(others) > MAX_PLAIN:
        raise BundleRefused(f"connect: fields may hold at most {MAX_PLAIN} of kind text")
    if len({one.name for one in found}) != len(found):
        raise BundleRefused("connect: a field is named twice")
    if server and [one.name for one in others] != ["address"]:
        raise BundleRefused("connect: with a server the one field of kind text is address")
    return Connect(check, others, secrets[0], server, several)


def _connect_field(value: object, *, by_server: bool) -> Field:
    table = _table(value, "connect: a field", {"name", "kind", "pattern", "help", "ends"}, later={})
    name, kind, pattern = table.get("name"), table.get("kind"), table.get("pattern")
    if not isinstance(name, str) or not NAME.fullmatch(name) or name in OWN_FIELDS:
        own = ", ".join(sorted(OWN_FIELDS))
        raise BundleRefused(f"connect: a field's name must match {NAME.pattern} and be none of {own}")
    if kind not in ("text", "secret"):
        raise BundleRefused(f"connect: {name}: kind must be text or secret")
    if by_server and kind == "secret":
        if pattern is not None:
            raise BundleRefused(f"connect: {name}: with a server it has no pattern: Klepa knows it by the server")
        pattern = ANY_WORD
    if not isinstance(pattern, str) or not _sound(pattern):
        raise BundleRefused(
            f"connect: {name}: pattern must be at most {PATTERN_CHARS} characters of ASCII, with no group, anchor, "
            "+, * or open repeat, must not match an empty text, and must not have too many ways to match"
        )
    ends = table.get("ends")
    if ends is not None and (
        kind == "secret"
        or not isinstance(ends, list)
        or not 0 < len(ends) <= MAX_ENDS
        or not all(isinstance(one, str) and one and one.isascii() and one.isprintable() for one in ends)
    ):
        raise BundleRefused(f"connect: {name}: ends must be 1 to {MAX_ENDS} texts of ASCII, and only of kind text")
    helps = table.get("help")
    if not isinstance(helps, dict):
        helps = {"en": helps}
    try:
        if "en" not in helps or len(helps) > MAX_LANGUAGES or not all(LANGUAGE.fullmatch(one) for one in helps):
            raise BundleRefused("it must be a text, or a table of texts by language with en among them")
        said = {language: _text(helps, language, 200) for language in helps}
        return Field(name, kind, pattern, said.pop("en"), said, tuple(one.lower() for one in ends or ()))
    except BundleRefused as refused:
        raise BundleRefused(f"connect: {name}: help: {refused}") from refused


def _sound(pattern: str) -> bool:
    """Python and JavaScript read it alike, and no text can hold either up."""
    if not 0 < len(pattern) <= PATTERN_CHARS or not pattern.isascii() or not pattern.isprintable():
        return False
    at, ways = 0, 1
    while at < len(pattern):
        piece = _PIECE.match(pattern, at)
        if piece is None:
            return False
        if piece[1] == "?":
            ways *= 2
        elif piece[3]:
            ways *= max(int(piece[3]) - int(piece[2]), 0) + 1
        at = piece.end()
    try:
        return ways <= PATTERN_WAYS and re.fullmatch(pattern, "") is None
    except re.error:
        return False


def _table(value: object, name: str, keys: Collection[str], later: Mapping[str, str]) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise BundleRefused(f"{name} must be a table")
    for key, mine in later.items():
        if value.get(key, mine) != mine:
            raise BundleRefused(f"{name}: {key} {value[key]!r} needs a newer Klepa")
    if unknown := sorted(set(value) - set(keys)):
        raise BundleRefused(f"{name}: unknown keys: {', '.join(unknown)}")
    return value


def _text(manifest: Mapping[str, Any], key: str, most: int) -> str:
    value = manifest.get(key)
    if not isinstance(value, str) or not value.strip() or len(value) > most or not plain(value):
        raise BundleRefused(f"{key} must be one line of at most {most} characters")
    return value


def _matching(manifest: Mapping[str, Any], key: str, pattern: re.Pattern[str]) -> str:
    value = manifest.get(key)
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise BundleRefused(f"{key} must match {pattern.pattern}")
    return value


def _hosts(network: object, forbidden: Collection[str]) -> tuple[tuple[str, int], ...]:
    hosts = _table(network, "network", {"hosts"}, later={}).get("hosts", [])
    if not isinstance(hosts, list) or len(hosts) > MAX_HOSTS:
        raise BundleRefused(f"network: hosts must be a list of at most {MAX_HOSTS}")
    found = []
    for entry in hosts:
        host, _, port = str(entry).lower().rpartition(":")
        if not HOST.fullmatch(host) or not re.fullmatch(r"[0-9]{1,5}", port) or not 0 < int(port) < 65536:
            raise BundleRefused(f"network: hosts must be public names with a port, as api.example.org:443, not {entry}")
        if host in forbidden:
            raise BundleRefused(f"network: hosts may not hold {host}, which is Klepa's own")
        found.append((host, int(port)))
    return tuple(dict.fromkeys(found))


def _tools(tools: object) -> tuple[ToolRule, ...]:
    if not isinstance(tools, list) or not 0 < len(tools) <= MAX_TOOLS:
        raise BundleRefused(f"tool: a module has 1 to {MAX_TOOLS} tools")
    found: dict[str, ToolRule] = {}
    for tool in tools:
        if not isinstance(tool, dict) or not isinstance(tool.get("name"), str) or not NAME.fullmatch(tool["name"]):
            raise BundleRefused(f"tool: a name must match {NAME.pattern}")
        name, cls = tool["name"], tool.get("class")
        if name in OWN_TOOLS:
            raise BundleRefused(f"tool: {name} is a name of Klepa's own")
        if cls in ("inner", "outward"):
            raise BundleRefused(f"tool {name}: class {cls} needs a newer Klepa")
        if cls not in ("read", "query"):
            raise BundleRefused(f"tool {name}: class must be read or query")
        _table(tool, f"tool {name}", {"name", "class", "item", "news", "told_with"}, later={})
        if name in found:
            raise BundleRefused(f"tool {name} is named twice")
        item, news = tool.get("item", ""), tool.get("news", False)
        if not isinstance(item, str) or ("item" in tool and not NAME.fullmatch(item)):
            raise BundleRefused(f"tool {name}: item must name one of its arguments")
        if not isinstance(news, bool):
            raise BundleRefused(f"tool {name}: news must be true or false")
        told_with = tool.get("told_with", "")
        if not isinstance(told_with, str) or ("told_with" in tool and not NAME.fullmatch(told_with)):
            raise BundleRefused(f"tool {name}: told_with must name another tool")
        found[name] = ToolRule(name, cls, item, news, told_with)
    for rule in found.values():
        if rule.told_with and (rule.told_with not in found or found[rule.told_with].told_with):
            raise BundleRefused(f"tool {rule.name}: told_with must name another tool, one that is in the prompt")
    if sum(rule.news for rule in found.values()) > 1:
        raise BundleRefused("tool: a module has no two tools with news")
    return tuple(found.values())
