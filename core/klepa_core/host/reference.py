"""The host's reference configuration (spec 7.1): every OpenClaw setting the engine relies on, with its exact value.

Core writes the gateway's openclaw.json from this table and nothing else, and OpenClaw cannot change the file
(OPENCLAW_CONFIG_READONLY). Every heartbeat carries the values of the policy keys as the running gateway holds them,
and Core compares them with the table (spec 4.6). A setting missing from the table keeps OpenClaw's default; the
defaults the engine relies on are all written down here.

Keys are dotted paths; no part of a path contains a dot, which `check_table` makes sure of.
"""

from __future__ import annotations

import itertools
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .. import instance, rounds
from ..config import Config
from . import memoryassets, standins
from .agents import MAIN, ROUNDS_AGENT
from .instruction import ANSWER_NOW, BACKGROUND_TOOLS, MODULE, REMINDER_TOOLS, TOOLS
from .memoryassets import MemoryAssets
from .supervisor import (
    CHANNEL_HOOKS,
    PRESS_REGISTRATION,
    RENDER_REGISTRATION,
    REQUIRED_HOOKS,
    STRIP_REGISTRATION,
    Expectations,
)
from .websearch import MAX_RESULTS, WEB_SEARCH

PLUGIN_ID = "klepa-adapter"
MODEL_PROFILE = "anthropic:klepa"  # the gateway's auth profile for the model: `host login` stores the token there


def model_profile(provider: str) -> str:
    """The gateway's auth profile for the model's provider: `host login` stores Claude's token, or ChatGPT's sign-in,
    there (installer design, section 2)."""
    return f"{provider}:klepa"


RUNTIME_ID = "openclaw"  # OpenClaw's built-in runtime; never claude-cli, which leaves the proxy (spec 7.1)
GATEWAY_TOKEN_PROVIDER = "klepa-gateway-token"
BRAVE_KEY_PROVIDER = "klepa-brave-key"
BRAVE_PLUGIN = "brave"

FIXED: dict[str, Any] = {
    # The gateway: loopback only, no browser surfaces, no live reload, nothing paired silently.
    "gateway.mode": "local",
    "gateway.bind": "loopback",
    "gateway.auth.mode": "token",
    "gateway.reload.mode": "off",
    "gateway.terminal.enabled": False,
    "gateway.controlUi.enabled": False,
    "gateway.nodes.pairing.autoApproveLocal": False,
    "gateway.tailscale.mode": "off",
    "gateway.http.endpoints.chatCompletions.enabled": False,
    "gateway.http.endpoints.responses.enabled": False,
    "discovery.mdns.mode": "off",
    "plugins.entries.memory-core.config.dreaming.enabled": False,
    f"plugins.entries.{PLUGIN_ID}.enabled": True,
    f"plugins.entries.{PLUGIN_ID}.hooks.allowConversationAccess": True,
    # #485: the model-request guard (the file strip and the masks) is a before_model_request hook since OpenClaw
    # 2026.12, off unless allowed; it also needs prompt modification, allowed by default and pinned here
    f"plugins.entries.{PLUGIN_ID}.hooks.allowModelRequest": True,
    f"plugins.entries.{PLUGIN_ID}.hooks.allowPromptModification": True,
    # Tools: Core's own only, by exact name (spike report, point 25), through the adapter's MCP server.
    "tools.profile": "minimal",
    # The model sees each tool by name: OpenClaw 2026.10 would hide them behind tool_search, tool_describe and
    # dispatch_action, or behind a JavaScript surface it turns on by itself for some models.
    "tools.toolSearch": False,
    "tools.codeMode": False,
    "tools.alsoAllow": [
        "klepa__ask_payment",
        "klepa__cut_pdf",
        "klepa__done",
        "klepa__drop",
        "klepa__drop_note_lines",
        "klepa__forget",
        "klepa__get",
        "klepa__judge_lines",
        "klepa__label_record",
        "klepa__learn_habit",
        "klepa__link_text",
        "klepa__make_pdf",
        "klepa__matter",
        "klepa__matters",
        "klepa__module",
        "klepa__name_sentences",
        "klepa__offer_answers",
        "klepa__offer_workflow",
        "klepa__plan",
        "klepa__recall",
        "klepa__remember",
        "klepa__save_text",
        "klepa__say_filed",
        "klepa__say_reminder",
        "klepa__search",
        "klepa__send_original",
        "klepa__view_draft",
        "klepa__view_page",
        "klepa__week",
        "klepa__week_summary",
        "klepa__workflows",
        "klepa__write_news",
        "klepa__write_nudge",
        "klepa__write_week",
    ],
    # never through /tools/invoke
    "gateway.tools.deny": [
        "klepa__ask_payment",
        "klepa__cut_pdf",
        "klepa__done",
        "klepa__drop",
        "klepa__drop_note_lines",
        "klepa__forget",
        "klepa__get",
        "klepa__judge_lines",
        "klepa__label_record",
        "klepa__learn_habit",
        "klepa__link_text",
        "klepa__make_pdf",
        "klepa__matter",
        "klepa__matters",
        "klepa__module",
        "klepa__name_sentences",
        "klepa__offer_answers",
        "klepa__offer_workflow",
        "klepa__plan",
        "klepa__recall",
        "klepa__remember",
        "klepa__save_text",
        "klepa__say_filed",
        "klepa__say_reminder",
        "klepa__search",
        "klepa__send_original",
        "klepa__view_draft",
        "klepa__view_page",
        "klepa__week",
        "klepa__week_summary",
        "klepa__workflows",
        "klepa__write_news",
        "klepa__write_nudge",
        "klepa__write_week",
        WEB_SEARCH,
    ],
    # OpenClaw 2026.12's minimal profile holds session_status and gateway, and a channel turn adds message and
    # presence. gateway updates, restarts and cleans up OpenClaw itself, and Core owns the pinned version, its restarts
    # and the rollback copies; message sends and acts in chats past Core, which decides who is sent what; presence
    # tells which paired device is in use, and Klepa pairs none. How to adopt them is #494.
    "tools.deny": ["session_status", "gateway", "message", "presence"],
    "tools.sessions.visibility": "self",
    "tools.agentToAgent.enabled": False,  # #494: a member's agent never reaches another's sessions
    "tools.fs.workspaceOnly": True,
    "tools.web.search.openaiCodex.enabled": False,  # #617: ChatGPT's hosted search, whatever _web_search turns on
    "tools.media.image.enabled": False,
    "tools.media.audio.enabled": False,
    "tools.media.video.enabled": False,
    # Commands: nobody has any. An empty allowFrom object would mean "not set" (spec 12).
    "commands.allowFrom": {"*": []},
    "commands.ownerAllowFrom": [],
    "commands.native": False,
    "commands.nativeSkills": False,
    "commands.restart": False,
    "commands.bash": False,
    "commands.config": False,
    # Telegram, through the gatekeeper only.
    "channels.telegram.enabled": True,
    "channels.telegram.dmPolicy": "allowlist",
    # Stage 2c-2: what a request carries of a chat's history. OpenClaw keeps up to ceil(1.5 * 3) earlier turns and the
    # current one: at 10 pictures and 3 MB a turn, a request stays under the API's 100 images and 32 MB (R4-C2).
    "channels.telegram.dmHistoryLimit": 3,
    # the largest side of a picture the model is shown: Core's large view; OpenClaw's own default would cut it to 1200
    "agents.defaults.imageMaxDimensionPx": 1568,
    "channels.telegram.groupPolicy": "disabled",
    "channels.telegram.streaming.mode": "off",
    "channels.telegram.linkPreview": False,
    # how a reply's Markdown becomes Telegram's HTML, OpenClaw's defaults: the plugin's last check of a reply renders it
    # the same way (#360)
    "channels.telegram.richMessages": False,
    "channels.telegram.markdown.tables": "code",
    # on by default: OpenClaw would name a new DM topic from its first message through an isolated completion, which
    # bypasses before_model_request (its documented scope), so a member's text would reach the provider unmasked.
    # Core names its own tabs (topics.py).
    "channels.telegram.autoTopicLabel": False,
    # the owner's live run of 2026-12-01: an answer is a reply to the person's message (OpenClaw's default is "off");
    # "all" (1b-7a, F2): "first" quotes only a turn's first answer, so a message queued behind a running turn got none;
    # every part names its target, which Core sets (channel mode: the plugin, from turn_start) and checks (spec 4.2).
    "channels.telegram.replyToMode": "all",
    "channels.telegram.configWrites": False,
    "channels.telegram.reactionNotifications": "off",
    "channels.telegram.ackReaction": "",
    "channels.telegram.textChunkLimit": 3000,
    "channels.telegram.errorPolicy": "silent",
    "channels.telegram.actions.reactions": False,
    "channels.telegram.actions.poll": False,
    "channels.telegram.actions.deleteMessage": False,
    "channels.telegram.actions.editMessage": False,
    "channels.telegram.actions.sticker": False,
    "channels.telegram.actions.createForumTopic": False,
    "channels.telegram.actions.editForumTopic": False,
    # The network: everything through Core's egress proxy.
    "proxy.enabled": True,
    "proxy.loopbackMode": "gateway-only",
    # Messages and sessions.
    "messages.queue.mode": "followup",
    "messages.visibleReplies": "automatic",
    "messages.ackReactionScope": "off",
    "messages.statusReactions.enabled": False,
    # a failed reply without the provider's own words (on by default since 2026.12.18): the plugin names the failure's
    # kind by OpenClaw's fixed sentence, and a provider's text in it could name another one
    "messages.providerErrorDetails.direct": False,
    "messages.providerErrorDetails.group": False,
    "messages.providerErrorDetails.history": False,
    "session.dmScope": "per-channel-peer",
    "session.reset.mode": "daily",
    "session.reset.atHour": 4,
    # #517: OpenClaw 2026.12.16's cold-storage worker built its env without OPENCLAW_SUPERVISOR_MODE, so under Core's
    # ownership every pass failed. 2026.12.20 mended the worker but not the archive's own env
    # (session-accessor.sqlite-archive-session.ts), so it stays off, and transcripts in the agents' stores (#534). Do
    # not set session.maintenance.resetArchiveRetention: it re-arms the same job.
    "session.maintenance.coldStorage.enabled": False,
    # Off: sandbox, skills, scheduled jobs, statistics and updates. Since OpenClaw 2026.12 (#485) heartbeat turns are no
    # setting but a disabled automation job (automations are off with cron.enabled), and background learning is the
    # skill-workshop plugin's, which plugins.allow leaves unloaded.
    "agents.defaults.sandbox.mode": "off",
    "agents.defaults.skills": [],
    # OpenClaw's persona files and first-run ritual: never written, never in the prompt. Core's instruction is the
    # model's only one (spec 10).
    "agents.defaults.skipBootstrap": True,
    # no utility route: OpenClaw would derive the provider's small model and send it rolling Activity recaps (transcript
    # excerpts), progress narration (the request, unmasked by its own docs) and notification summaries, all as isolated
    # completions. before_model_request never saw them (live on 2026.10.33 and 2026.12.16; spike round 3, V4) and has
    # masked them since 2026.12.20, but nobody asked for these requests.
    "agents.defaults.utilityModel": "",
    "agents.defaults.contextInjection": "never",
    # nor its preload of the dated notes after a typed /new or /reset: it would pass Core's gates of the notes (#1031)
    "agents.defaults.startupContext.enabled": False,
    # Internal hooks (session-memory among them) and ACP: off, whatever OpenClaw's defaults become.
    "hooks.internal.enabled": False,
    "acp.enabled": False,
    "cron.enabled": False,
    "telemetry.enabled": False,
    "models.catalogRefresh.enabled": False,
    "update.checkOnStart": False,
    "update.auto.enabled": False,
    # The host's media stay local and short-lived.
    "attachments.ttlHours": 24,
    "logging.level": "info",
    "logging.consoleLevel": "error",  # launchd keeps the console in files that nobody rotates
    "logging.maxFileBytes": 20_000_000,  # the log keeps metadata only; five archives of this size at most
}

# Not in heartbeats: the gateway resolves the token reference into the secret itself, and it keeps the plugin's own
# config out of the configuration it shows plugins. The adapter's config proves itself: its heartbeat reaches the
# socket, signed with the key.
UNREPORTED = frozenset(
    {
        "gateway.auth.token",
        f"secrets.providers.{GATEWAY_TOKEN_PROVIDER}",
        f"plugins.entries.{PLUGIN_ID}.config",
        f"plugins.entries.{BRAVE_PLUGIN}.config.webSearch.apiKey",
        f"secrets.providers.{BRAVE_KEY_PROVIDER}",
    }
)


@dataclass(frozen=True)
class HostLayout:
    """Where one installation keeps its gateway: the runtime in Klepa's program folder, the rest in the data folder."""

    runtime_dir: Path  # Node, OpenClaw and the adapter
    host_dir: Path  # the gateway's config, state, workspace and logs; personal data, like the rest of data_dir
    label: str = instance.label(None, "gateway")  # its launchd agent: one per Klepa on this Mac (instance.py)

    @property
    def adapter_dir(self) -> Path:
        return self.runtime_dir / "adapter"

    @property
    def config_path(self) -> Path:
        return self.host_dir / "openclaw.json"

    @property
    def home(self) -> Path:
        """The gateway's own HOME: OpenClaw's caches go here, and it finds nothing of the owner's (~/.claude,
        ~/.openclaw) by default paths."""
        return self.host_dir / "home"

    @property
    def state_dir(self) -> Path:
        return self.host_dir / "state"

    @property
    def inbound_media(self) -> Path:
        """Where OpenClaw saves the files it read from Telegram, `<stem>---<uuid><ext>` (1b-5 live capture)."""
        return self.state_dir / "media" / "inbound"

    @property
    def workspace(self) -> Path:
        return self.host_dir / "workspace"

    @property
    def logs_dir(self) -> Path:
        return self.host_dir / "logs"

    @property
    def gateway_log(self) -> Path:
        return self.logs_dir / "gateway.log"

    @property
    def gateway_token(self) -> Path:
        return self.host_dir / "gateway.token"

    @property
    def login_mark(self) -> Path:
        """Left by host login when it stopped the gateway to store a token: Core starts it again without an alert."""
        return self.host_dir / "login.pending"


@dataclass(frozen=True)
class HostSettings:
    """What differs between installations."""

    gateway_port: int
    proxy_port: int
    socket_path: Path
    adapter_key_path: Path
    model: str | None  # none before the person picks one: the gateway is installed and lists the account's models
    provider: str  # the model's provider plugin (tests' scripted model runs under "anthropic", needing no plugin)
    time_zone: str  # the family's offset without its place: placeless_zone()
    # OpenClaw polls the family bot through the local Bot API with the real token, from a file only Core writes; it
    # admits the members by their Telegram ids
    bot_api_port: int
    channel_token_path: Path
    member_ids: tuple[int, ...]
    spool_dir: Path  # the messages Core did not take, one file each, written by the adapter
    botapi_dir: Path  # the local Bot API server's files, which OpenClaw reads itself
    # #494: (Telegram id, agent id) of each member with a stored stand-in index (host/standins.py)
    member_agents: tuple[tuple[int, str], ...] = ()
    # #494 part C: llama-server and the embedding model, when both check out (host/memoryassets.py)
    memory_assets: MemoryAssets | None = None
    # #63: the agents of the members who may search the web, and the provider's key; none: search is off
    search_agents: tuple[str, ...] = ()
    brave_key_path: Path | None = None
    rounds: bool = False  # #638: Klepa looks around by herself, on an agent of its own
    reactions: bool = False  # #1255: OpenClaw notes what a member's reaction was put on


def placeless_zone(zone: str, now: datetime | None = None) -> str:
    """The family's current offset as a time zone that names no place: OpenClaw 2026.10 sends the zone's name with
    every turn, and "Area/City" says where the family lives (the canary test). "+01:00", "-03:30", or "UTC"; Node
    shows them as "GMT+1", "GMT-3:30". The offset is the one at Core's start: Core starts again when it changes
    (app.watch_zone)."""
    offset = (now or datetime.now(UTC)).astimezone(ZoneInfo(zone)).utcoffset() or timedelta(0)
    minutes = int(offset.total_seconds()) // 60
    if minutes == 0:
        return "UTC"
    sign = "+" if minutes > 0 else "-"
    hours, rest = divmod(abs(minutes), 60)
    return f"{sign}{hours:02d}:{rest:02d}"


def layout_of(cfg: Config) -> HostLayout:
    assert cfg.host is not None
    return HostLayout(
        runtime_dir=cfg.host.runtime_dir, host_dir=cfg.host_dir, label=instance.label(cfg.instance, "gateway")
    )


def agent_workspace(layout: HostLayout, agent: str) -> Path:
    """An agent's workspace: main keeps the one it always had; a member's sits beside it (#494)."""
    return layout.workspace if agent == "main" else layout.workspace.parent / f"workspace-{agent}"


def settings_of(cfg: Config, *, indexes: Mapping[str, int] | None = None) -> HostSettings:
    """The installation's values. `indexes`: each member's stored stand-in index (person id -> k), for their agent; a
    member without one has no agent yet, and their messages wait for Core, which stores it at its start."""
    assert cfg.host is not None
    indexes = indexes or {}
    return HostSettings(
        gateway_port=cfg.host.gateway_port,
        proxy_port=cfg.host.proxy_port,
        socket_path=cfg.host.socket_path,
        adapter_key_path=cfg.adapter_key_path,
        model=cfg.host.model,
        provider=cfg.host.provider,
        time_zone=placeless_zone(cfg.timezone),
        bot_api_port=cfg.bot_api_port,
        channel_token_path=cfg.channel_token_path,
        member_ids=tuple(member.telegram_id for member in cfg.members),
        spool_dir=cfg.spool_dir,
        botapi_dir=cfg.botapi_dir,
        member_agents=tuple(
            (member.telegram_id, standins.agent_id(indexes[member.person_id]))
            for member in cfg.members
            if member.person_id in indexes
        ),
        memory_assets=memoryassets.ready(cfg.host.runtime_dir),
        search_agents=tuple(standins.agent_id(indexes[person]) for person in cfg.searchers if person in indexes),
        brave_key_path=cfg.brave_key_path,
        rounds=True,
        reactions=cfg.host.reactions,
    )


def reader_spaces(cfg: Config) -> tuple[str, ...]:
    """The spaces whose photos and scans a reader reads (stage 2c-2): the shared one, then each member's own."""
    return ("shared", *(f"personal:{member.person_id}" for member in cfg.members))


# #494 part C: what a member's agent may call besides Core's tools; the adapter narrows it per run (instruction.py)
# the search, and the answer in the step of a change (#789). No file tool: Core alone writes the notes (#1031)
MEMBER_TOOLS = ("memory_search", "memory_get", ANSWER_NOW)
LLAMA_PLUGIN = "llama-cpp"


def shown_tools(agent: str) -> list[str]:
    """Core's tools an agent is shown (#621). OpenClaw shows an agent all its tools in every turn, whatever the turn may
    call, so each has only what its turns use: a member's, a person's turn and a reminder's words; main's, the
    background jobs. A member's has the modules' one tool always (#635), so that a first module restarts nothing."""
    turns = BACKGROUND_TOOLS if agent == MAIN else (*TOOLS, *REMINDER_TOOLS, MODULE)
    return [name for name in FIXED["tools.alsoAllow"] if name in turns]


def _add_rounds(values: dict[str, Any], layout: HostLayout, *, search: bool) -> None:
    """#638: the agent of the rounds, shown their tools and none of the other background work's (in the trial those were
    four fifths of the first request); its sign-in is main's, as a member's is. Nobody else is shown the tools that are
    the rounds' alone: each agent has a list of its own. What a run may call of its list, Core says for each run; and
    `search`, that somebody has the web search, shows it here too, which is then asked for by its person."""
    names = [f"klepa__{name}" for name in rounds.TOOLS]
    box = [*(f"klepa__{name}" for name in rounds.BOX), *([WEB_SEARCH] if search else [])]
    values["agents.entries"][ROUNDS_AGENT] = {
        "workspace": str(agent_workspace(layout, ROUNDS_AGENT)),
        "memory": {"search": {"enabled": False}},
        "tools": {"alsoAllow": [*names, *box]},
    }
    # where the members have no agents yet, main has no list of its own: it keeps what the common one held
    values["agents.entries"][MAIN].setdefault("tools", {"alsoAllow": [*FIXED["tools.alsoAllow"]]})
    for key in ("tools.alsoAllow", "gateway.tools.deny"):
        values[key] = [*FIXED[key], *names]


def _memory(settings: HostSettings) -> dict[str, Any]:
    """#494 part C (spec 5.4): memory-core on the members' agents. Its search is local on a loopback llama-server
    when the pinned assets check out, else keyword-only: never unset, which would send notes to OpenAI's
    embeddings."""
    values: dict[str, Any] = {
        "plugins.slots.memory": "memory-core",
        # #1031: Core writes the notes (daynotes.py). OpenClaw's own run before a compaction never came in real use, as
        # a talk begins anew each night, and it read the whole talk, a compaction's summary of a letter too (#932)
        "agents.defaults.compaction.memoryFlush.enabled": False,
        "memory.search.provider": "none",
    }
    assets = settings.memory_assets
    if assets is None:
        return values
    port = settings.gateway_port + memoryassets.PORT_OFFSET
    context = "2048"  # OpenClaw's own embedding context and batch (its managed preset)
    values |= {
        "memory.search.provider": "local",
        "memory.search.local.modelPath": str(assets.model),
        f"models.providers.{LLAMA_PLUGIN}": {
            "baseUrl": f"http://127.0.0.1:{port}/v1",
            "api": "openai-completions",
            "models": [],  # no chat model: it serves the memory search's embeddings only
            "localService": {
                "command": str(assets.server),
                "args": [
                    "--host", "127.0.0.1", "--port", str(port), "--model", str(assets.model), "--embeddings",
                    "--ctx-size", context, "--batch-size", context, "--ubatch-size", context, "--parallel", "1",
                ],
                "healthUrl": f"http://127.0.0.1:{port}/health",
            },
        },
    }  # fmt: skip
    return values


def _web_search(settings: HostSettings) -> dict[str, Any]:
    """OpenClaw's own web search (#63), for the members it is on for. One provider, pinned: with none set, a model's
    provider would run its own hosted search, past every hook of ours (#617). The gate checks it either way."""
    if not settings.search_agents:
        return {"tools.web.search.enabled": False}
    return {
        "tools.web.search.enabled": True,
        "tools.web.search.provider": BRAVE_PLUGIN,
        "tools.web.search.maxResults": MAX_RESULTS,
        "tools.web.search.cacheTtlMinutes": 0,  # what was found is not kept, in memory either
        f"plugins.entries.{BRAVE_PLUGIN}.enabled": True,
        f"plugins.entries.{BRAVE_PLUGIN}.config.webSearch.mode": "web",
        f"plugins.entries.{BRAVE_PLUGIN}.config.webSearch.apiKey": {
            "source": "file",
            "provider": BRAVE_KEY_PROVIDER,
            "id": "value",
        },
        f"secrets.providers.{BRAVE_KEY_PROVIDER}": {
            "source": "file",
            "path": str(settings.brave_key_path),
            "mode": "singleValue",
        },
    }


def table(settings: HostSettings, layout: HostLayout) -> dict[str, Any]:
    """The whole reference table of one installation."""
    model = settings.model
    values: dict[str, Any] = {
        "gateway.port": settings.gateway_port,
        "gateway.auth.token": {"source": "file", "provider": GATEWAY_TOKEN_PROVIDER, "id": "value"},
        f"secrets.providers.{GATEWAY_TOKEN_PROVIDER}": {
            "source": "file",
            "path": str(layout.gateway_token),
            "mode": "singleValue",
        },
        "proxy.proxyUrl": f"http://127.0.0.1:{settings.proxy_port}",
        "agents.defaults.workspace": str(layout.workspace),
        "agents.defaults.userTimezone": settings.time_zone,
        # Plugins: Telegram, the model's provider and the adapter. OpenClaw adds memory-core to the list on its own
        # (spike report, point 24), so the table says so; the memory slot "none" keeps it from loading.
        "plugins.allow": ["telegram", settings.provider, PLUGIN_ID, "memory-core"],
        "plugins.load.paths": [str(layout.adapter_dir)],
        "mcp.servers.klepa": {
            "command": str(_node(layout)),
            "args": [str(layout.adapter_dir / "mcp.ts")],
            "env": {"KLEPA_SOCKET": str(settings.socket_path)},
        },
        "logging.file": str(layout.gateway_log),
    }
    values |= {
        "channels.telegram.apiRoot": f"http://127.0.0.1:{settings.bot_api_port}",  # the local Bot API server
        "channels.telegram.tokenFile": str(settings.channel_token_path),
        "channels.telegram.allowFrom": [str(member) for member in settings.member_ids],
        "channels.telegram.dms": {},
        # a file over the limit makes OpenClaw tell the person in English, past every hook (spike round 3 #19)
        "channels.telegram.mediaMaxMb": 2000,
        # the local Bot API's getFile gives an absolute path, which OpenClaw reads only under these roots: else it
        # tells the person in English that the download failed (#341)
        "channels.telegram.trustedLocalFileRoots": [str(settings.botapi_dir)],
        # presses of Core's buttons reach the plugin only with buttons on: off, OpenClaw answers a press and drops
        # it (1b-3 live capture). A reply's own buttons are dropped in reply_payload_sending: only Core's
        # outbox sends buttons.
        "channels.telegram.capabilities.inlineButtons": "dm",
        # a person's turn writes to its own chat only (spike round 4 #24)
        "tools.message.crossContext.allowWithinProvider": False,
        "tools.message.crossContext.allowAcrossProviders": False,
        # #494: one agent per member, so what OpenClaw remembers and learns never mixes people; main stays Core's
        # (jobs, readers, probes) and the sign-in's owner, and takes what no member's binding takes
        "agents.ownership": "explicit",
        "agents.defaults.systemAgent": {"agentId": "main"},
        "agents.defaults.authInheritance": {"agentId": "main"},
        "agents.entries": {
            "main": {
                "workspace": str(layout.workspace),
                "memory": {"search": {"enabled": False}},
                # with no member's agent yet, people's turns run on main: it keeps all of Core's
                **({"tools": {"alsoAllow": shown_tools(MAIN)}} if settings.member_agents else {}),
            },
            **{
                agent: {
                    "workspace": str(agent_workspace(layout, agent)),
                    "tools": {
                        "alsoAllow": [
                            *shown_tools(agent),
                            *MEMBER_TOOLS,
                            *([WEB_SEARCH] if agent in settings.search_agents else []),
                        ]
                    },
                }
                for _, agent in settings.member_agents
            },
        },
        "bindings": [
            *(
                {
                    "agentId": agent,
                    "match": {
                        "channel": "telegram",
                        "accountId": "*",
                        "peer": {"kind": "direct", "id": str(member)},
                    },
                }
                for member, agent in settings.member_agents
            ),
            {"agentId": "main", "match": {"channel": "telegram", "accountId": "*"}},
        ],
    }
    values |= _memory(settings)
    values |= _web_search(settings)
    if settings.reactions:  # "own" knows OpenClaw's sends alone, not Core's reminders and finds; no "requireTopic"
        values["channels.telegram.reactionNotifications"] = "all"  # beside it: it would drop those of the chat itself
    if settings.rounds:
        _add_rounds(values, layout, search=bool(settings.search_agents))
    if settings.search_agents:
        values["plugins.allow"] = [*values["plugins.allow"], BRAVE_PLUGIN]
        values["plugins.load.paths"] = [*values["plugins.load.paths"], str(_brave_dir(layout))]
    if settings.memory_assets is not None:
        values["plugins.allow"] = [*values["plugins.allow"], LLAMA_PLUGIN]
    if model is not None:
        values |= {
            "agents.defaults.model.primary": model,
            "agents.defaults.modelPolicy.allow": [model],  # one model, and nothing a session could switch to
            # one value, not a dotted key: an OpenAI model id holds dots, which would split the key
            "agents.defaults.models": {model: {"agentRuntime": {"id": RUNTIME_ID}}},
        }
    values[f"plugins.entries.{PLUGIN_ID}.config"] = {
        "socket": str(settings.socket_path),
        "keyFile": str(settings.adapter_key_path),
        "policy": sorted(key for key in (FIXED | values) if key not in UNREPORTED),
        "spoolDir": str(settings.spool_dir),
    }
    result = FIXED | values
    check_table(result)
    return result


def _node(layout: HostLayout) -> Path:
    from .runtime import Runtime  # runtime imports this module

    return Runtime(layout.runtime_dir).node


def _brave_dir(layout: HostLayout) -> Path:
    from .runtime import Runtime  # runtime imports this module

    return Runtime(layout.runtime_dir).brave_dir


def provider_of(reference: Mapping[str, Any]) -> str:
    """The model's provider in a table, as HostSettings.provider names it."""
    return "openai" if str(reference["agents.defaults.model.primary"]).startswith("openai/") else "anthropic"


def policy(reference: Mapping[str, Any]) -> dict[str, Any]:
    """The values every heartbeat must report, by key."""
    return {key: value for key, value in reference.items() if key not in UNREPORTED}


def expectations(reference: Mapping[str, Any], adapter_sha256: str, version: str) -> Expectations:
    """What Core checks in every heartbeat of a gateway it runs itself (spec 4.6, 7.1): the adapter it shipped, the
    table, the model, the runtime, and the OpenClaw release the adapter was proven with (spec 14.1)."""
    return Expectations(
        hooks=REQUIRED_HOOKS | CHANNEL_HOOKS | {PRESS_REGISTRATION, STRIP_REGISTRATION, RENDER_REGISTRATION},
        plugin_sha256=adapter_sha256,
        policy=policy(reference),
        model=str(reference["agents.defaults.model.primary"]),
        runtime=RUNTIME_ID,
        version=version,
    )


def check_table(reference: Mapping[str, Any]) -> None:
    """No key may be a prefix of another, and no part of a key may be empty."""
    keys = sorted(reference)
    for key in keys:
        if any(part == "" for part in key.split(".")):
            raise ValueError(f"empty part in reference key {key!r}")
    for shorter, longer in itertools.pairwise(keys):
        if longer.startswith(shorter + "."):
            raise ValueError(f"reference key {shorter!r} hides {longer!r}")


def render(reference: Mapping[str, Any]) -> dict[str, Any]:
    """The nested openclaw.json from the dotted table."""
    config: dict[str, Any] = {}
    for key, value in sorted(reference.items()):
        node = config
        *parents, leaf = key.split(".")
        for part in parents:
            node = node.setdefault(part, {})
        node[leaf] = value
    return config
