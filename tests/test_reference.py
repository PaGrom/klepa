import dataclasses
from pathlib import Path

import pytest

from helpers import BASE_CONFIG, channel_host
from klepa_core.host import reference as ref
from klepa_core.host.memoryassets import MemoryAssets
from klepa_core.host.supervisor import CHANNEL_HOOKS, REQUIRED_HOOKS, check_heartbeat

LAYOUT = ref.HostLayout(runtime_dir=Path("/runtime"), host_dir=Path("/data/host"))
SETTINGS = ref.HostSettings(
    gateway_port=19300,
    proxy_port=19202,
    socket_path=Path("/data/run/adapter.sock"),
    adapter_key_path=Path("/data/keys/adapter.key"),
    model="anthropic/claude-sonnet-5",
    provider="anthropic",
    time_zone="UTC",
    bot_api_port=8081,
    channel_token_path=Path("/data/keys/channel-bot.token"),
    member_ids=(111111, 222222),
    spool_dir=Path("/data/spool"),
    botapi_dir=Path("/data/botapi"),
)


def test_the_table_carries_the_installation_values():
    table = ref.table(SETTINGS, LAYOUT)
    assert table["gateway.port"] == 19300
    assert table["proxy.proxyUrl"] == "http://127.0.0.1:19202"
    assert table["agents.defaults.model.primary"] == "anthropic/claude-sonnet-5"
    assert table["agents.defaults.models"] == {"anthropic/claude-sonnet-5": {"agentRuntime": {"id": "openclaw"}}}
    assert table["agents.defaults.modelPolicy.allow"] == ["anthropic/claude-sonnet-5"]
    assert table["agents.defaults.workspace"] == "/data/host/workspace"
    assert table["plugins.load.paths"] == ["/runtime/adapter"]
    assert table["logging.file"] == "/data/host/logs/gateway.log"
    assert table["gateway.auth.token"] == {"source": "file", "provider": "klepa-gateway-token", "id": "value"}
    assert table["secrets.providers.klepa-gateway-token"]["path"] == "/data/host/gateway.token"


def test_the_adapter_reports_every_value_but_the_unreported():
    table = ref.table(SETTINGS, LAYOUT)
    config = table["plugins.entries.klepa-adapter.config"]
    assert config["socket"] == "/data/run/adapter.sock"
    assert config["keyFile"] == "/data/keys/adapter.key"
    assert config["policy"] == sorted(ref.policy(table))
    assert not ref.UNREPORTED & set(config["policy"])


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("gateway.bind", "loopback"),
        ("gateway.reload.mode", "off"),
        ("gateway.terminal.enabled", False),
        ("gateway.nodes.pairing.autoApproveLocal", False),
        ("discovery.mdns.mode", "off"),
        ("plugins.entries.klepa-adapter.hooks.allowConversationAccess", True),
        ("plugins.slots.memory", "memory-core"),
        ("tools.profile", "minimal"),
        ("tools.toolSearch", False),  # OpenClaw 2026.10 hides tools behind search/describe/dispatch unless told not to
        ("tools.codeMode", False),  # and turns a JavaScript surface on by itself for some models
        ("channels.telegram.dmHistoryLimit", 3),
        ("agents.defaults.imageMaxDimensionPx", 1568),
        (
            "tools.alsoAllow",
            [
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
        ),
        (
            "gateway.tools.deny",
            [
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
                "web_search",
            ],
        ),
        ("tools.sessions.visibility", "self"),
        ("commands.allowFrom", {"*": []}),
        ("commands.restart", False),
        ("channels.telegram.dmPolicy", "allowlist"),
        ("channels.telegram.groupPolicy", "disabled"),
        ("channels.telegram.linkPreview", False),
        # OpenClaw names a new DM topic from its first message through an isolated completion, which no plugin hook
        # sees: the masks would not apply (design review of #494)
        ("channels.telegram.autoTopicLabel", False),
        # the utility route (Activity recaps, progress narration, notification summaries) makes isolated completions
        # with transcript excerpts, past every hook: off (spike round 3, V4)
        ("agents.defaults.utilityModel", ""),
        (
            "channels.telegram.replyToMode",
            "all",
        ),  # the owner's live run of 2026-12-01: an answer replies to its message; "all": a queued one's too (1b-7a)
        ("channels.telegram.configWrites", False),
        ("proxy.loopbackMode", "gateway-only"),
        ("messages.queue.mode", "followup"),
        ("session.dmScope", "per-channel-peer"),
        ("agents.defaults.sandbox.mode", "off"),
        ("update.checkOnStart", False),
        ("update.auto.enabled", False),
        ("cron.enabled", False),
        # OpenClaw's own persona and first-run ritual stay out of the prompt (review of plan 2a), and so do the
        # features plan 1c-2 left to stage 2: internal hooks, among them session-memory, and ACP.
        ("agents.defaults.skipBootstrap", True),
        ("agents.defaults.contextInjection", "never"),
        ("hooks.internal.enabled", False),
        ("acp.enabled", False),
        # #517: OpenClaw's cold-storage worker drops OPENCLAW_SUPERVISOR_MODE and fails every pass under Core's
        # ownership; transcripts stay in the agents' stores
        ("session.maintenance.coldStorage.enabled", False),
    ],
)
def test_the_spec_values_are_in_the_table(key, value):
    """Spec 7.1, item 2: the values the engine's safety rests on."""
    assert ref.table(SETTINGS, LAYOUT)[key] == value


def test_render_nests_the_dotted_keys():
    config = ref.render(ref.table(SETTINGS, LAYOUT))
    assert config["gateway"]["reload"]["mode"] == "off"
    assert config["agents"]["defaults"]["models"]["anthropic/claude-sonnet-5"] == {"agentRuntime": {"id": "openclaw"}}
    assert config["plugins"]["entries"]["klepa-adapter"]["hooks"] == {
        "allowConversationAccess": True,
        "allowModelRequest": True,  # the model-request guard (#485)
        "allowPromptModification": True,
    }
    assert config["tools"]["deny"] == ["session_status", "gateway", "message", "presence"]
    assert config["commands"]["allowFrom"] == {"*": []}


def test_a_table_where_one_key_hides_another_is_refused():
    with pytest.raises(ValueError, match="hides"):
        ref.check_table({"tools": {}, "tools.profile": "minimal"})
    with pytest.raises(ValueError, match="empty part"):
        ref.check_table({"tools..profile": "minimal"})


def test_expectations_come_from_the_table():
    table = ref.table(SETTINGS, LAYOUT)
    expect = ref.expectations(table, "a" * 64, "2026.12.20")
    assert expect.hooks > REQUIRED_HOOKS | CHANNEL_HOOKS
    assert expect.plugin_sha256 == "a" * 64
    assert (expect.model, expect.runtime, expect.version) == ("anthropic/claude-sonnet-5", "openclaw", "2026.12.20")
    beat = {
        "registrations": sorted(expect.hooks),
        "plugin_sha256": "a" * 64,
        "policy": ref.policy(table),
        "model": "anthropic/claude-sonnet-5",
        "runtime": "openclaw",
        "version": "2026.12.20",
    }
    assert check_heartbeat(beat, expect) == []
    assert check_heartbeat(beat | {"policy": ref.policy(table) | {"tools.profile": "full"}}, expect) == [
        "policy:tools.profile"
    ]
    assert check_heartbeat(beat | {"runtime": "claude-cli"}, expect) == ["runtime"]
    assert check_heartbeat(beat | {"version": "2026.10.1"}, expect) == ["version"]  # an OpenClaw upgraded by hand


def test_settings_follow_the_config(make_config, short_dir):
    text = (
        "\n[host]\n"
        f'socket = "{short_dir / "run" / "adapter.sock"}"\ngateway_port = 19400\nmodel = "anthropic/claude-opus-5-5"\n'
    )
    cfg = make_config(text=channel_host(BASE_CONFIG + text))
    settings = ref.settings_of(cfg)
    assert settings.member_ids == (111111, 222222)
    assert (settings.gateway_port, settings.model) == (19400, "anthropic/claude-opus-5-5")
    assert ref.layout_of(cfg).host_dir == cfg.data_dir / "host"
    assert ref.layout_of(cfg).home == cfg.data_dir / "host" / "home"


def test_a_table_without_a_model_names_none():
    """Before the person picks a model the gateway is installed and signed in, and lists the account's models: its
    table names the provider and no model (the owner, 2026-12-08)."""
    table = ref.table(dataclasses.replace(SETTINGS, model=None, provider="openai"), LAYOUT)
    assert not [key for key in table if key.startswith(("agents.defaults.model", "agents.defaults.models"))]
    assert "openai" in table["plugins.allow"]


def test_openclaw_notes_reactions_only_where_the_config_wants_them(make_config, short_dir):
    """#1255: all of them, for "own" would drop those on what Core sent; and the adapter reports the value."""
    key = "channels.telegram.reactionNotifications"
    assert ref.table(SETTINGS, LAYOUT)[key] == "off"
    table = ref.table(dataclasses.replace(SETTINGS, reactions=True), LAYOUT)
    assert table[key] == "all"
    assert ref.policy(table)[key] == "all"
    assert not [name for name in table if name.endswith("requireTopic")]
    text = channel_host(BASE_CONFIG + f'\n[host]\nprovider = "anthropic"\nsocket = "{short_dir}/run/a.sock"\n')
    assert ref.settings_of(make_config(text=text)).reactions is False
    assert ref.settings_of(make_config(text=text + "reactions = true\n")).reactions is True


def test_settings_of_a_config_without_a_model(make_config, short_dir):
    text = f'\n[host]\nsocket = "{short_dir / "run" / "adapter.sock"}"\nprovider = "anthropic"\n'
    settings = ref.settings_of(make_config(text=channel_host(BASE_CONFIG + text)))
    assert (settings.model, settings.provider) == (None, "anthropic")


def test_cores_tools_come_through_the_adapters_mcp_server():
    from klepa_core.host.instruction import TOOLS

    settings = dataclasses.replace(SETTINGS, socket_path=Path("/run/adapter.sock"))
    layout = ref.HostLayout(runtime_dir=Path("/rt"), host_dir=Path("/h"))
    table = ref.table(settings, layout)
    assert table["mcp.servers.klepa"] == {
        "command": "/rt/node-v24.24.0/bin/node",
        "args": ["/rt/adapter/mcp.ts"],
        "env": {"KLEPA_SOCKET": "/run/adapter.sock"},
    }
    from klepa_core.host.instruction import (
        DAY_TOOLS,
        EXTRACTOR_TOOLS,
        FILING_TOOLS,
        FORGET_TOOLS,
        LINK_TOOLS,
        MODULE,
        NEWS_TOOLS,
        NUDGE_TOOLS,
        READER_TOOLS,
        REMINDER_TOOLS,
        WEEK_TOOLS,
    )

    assert sorted(table["tools.alsoAllow"]) == sorted(
        {
            *(*TOOLS, *READER_TOOLS, *WEEK_TOOLS, *EXTRACTOR_TOOLS, *REMINDER_TOOLS),
            *(*FILING_TOOLS, *NUDGE_TOOLS, *FORGET_TOOLS, *DAY_TOOLS, *LINK_TOOLS, *NEWS_TOOLS, MODULE),
        }
    )  # exact names (spec 4.3)
    # never through /tools/invoke, web search too: such a call has no turn (#63)
    assert table["gateway.tools.deny"] == [*table["tools.alsoAllow"], "web_search"]
    assert "mcp.servers.klepa" in ref.policy(table)  # every heartbeat proves the gateway runs this server


@pytest.mark.parametrize(
    ("zone", "when", "expected"),
    [
        ("Europe/Berlin", "2026-01-15T12:00:00+00:00", "+01:00"),  # winter
        ("Europe/Berlin", "2026-07-15T12:00:00+00:00", "+02:00"),  # summer
        ("America/New_York", "2026-01-15T12:00:00+00:00", "-05:00"),
        ("UTC", "2026-01-15T12:00:00+00:00", "UTC"),
        ("Asia/Kolkata", "2026-01-15T12:00:00+00:00", "+05:30"),  # Node shows it as GMT+5:30
        ("America/St_Johns", "2026-01-15T12:00:00+00:00", "-03:30"),
    ],
)
def test_the_gateway_gets_the_familys_offset_never_its_place(zone, when, expected):
    """OpenClaw 2026.10 puts the time zone's name into every turn (its Temporal Context): an Area/City name says where
    the family lives (the canary test). The gateway gets a zone of the same offset without a place."""
    from datetime import datetime

    assert ref.placeless_zone(zone, datetime.fromisoformat(when)) == expected


def test_the_table_carries_the_placeless_zone():
    table = ref.table(dataclasses.replace(SETTINGS, time_zone="+01:00"), LAYOUT)
    assert table["agents.defaults.userTimezone"] == "+01:00"
    assert "agents.defaults.userTimezone" in ref.policy(table)

    # what channel mode's table makes of them: test_channel_table_points_openclaw_at_the_local_bot_api


def test_the_gateway_allows_and_hides_every_one_of_cores_tools():
    """The live run of stage 4b part 2: a tool Core added but the gateway's allow list left out never reaches Core."""
    from klepa_core.host.tools import TOOLS

    names = sorted(f"klepa__{tool.name}" for tool in TOOLS)
    found = ref.table(SETTINGS, LAYOUT)
    assert found["tools.alsoAllow"] == names
    assert found["gateway.tools.deny"] == [*names, "web_search"]


OPENAI = dataclasses.replace(SETTINGS, model="openai/gpt-5.6-terra", provider="openai")


def test_openai_table_allows_the_openai_plugin():
    table = ref.table(OPENAI, LAYOUT)
    assert "openai" in table["plugins.allow"]
    assert "anthropic" not in table["plugins.allow"]
    assert "anthropic" in ref.table(SETTINGS, LAYOUT)["plugins.allow"]


def test_a_dotted_model_id_stays_one_key():
    table = ref.table(OPENAI, LAYOUT)
    ref.check_table(table)
    rendered = ref.render(table)
    assert rendered["agents"]["defaults"]["models"] == {"openai/gpt-5.6-terra": {"agentRuntime": {"id": "openclaw"}}}
    assert rendered["agents"]["defaults"]["model"]["primary"] == "openai/gpt-5.6-terra"


def test_no_provider_searches_the_web_by_itself():
    """#617: a hosted search runs at the provider, where no hook of ours sees it. The gate checks the pin."""
    table = ref.table(SETTINGS, LAYOUT)
    assert table["tools.web.search.enabled"] is False
    assert "tools.web.search.enabled" in table["plugins.entries.klepa-adapter.config"]["policy"]
    assert table["tools.web.search.openaiCodex.enabled"] is False  # with search on too
    assert "tools.web.search.openaiCodex.enabled" in ref.policy(table)
    assert "tools.web.search.provider" not in table
    assert "brave" not in table["plugins.allow"]
    assert not [key for key in table if "brave" in key]


def test_search_is_on_for_the_member_named_alone():
    """#63: one provider, pinned, so no model's own hosted search takes over; its key by reference, never reported."""
    from klepa_core.host.runtime import Runtime

    settings = dataclasses.replace(AGENTS, search_agents=("m2",), brave_key_path=Path("/data/keys/brave.key"))
    table = ref.table(settings, LAYOUT)
    ref.check_table(table)
    assert table["tools.web.search.enabled"] is True
    assert table["tools.web.search.provider"] == "brave"
    assert table["tools.web.search.maxResults"] == 5
    assert table["tools.web.search.cacheTtlMinutes"] == 0
    assert table["tools.web.search.openaiCodex.enabled"] is False
    assert table["plugins.entries.brave.enabled"] is True
    assert table["plugins.entries.brave.config.webSearch.mode"] == "web"
    key = "plugins.entries.brave.config.webSearch.apiKey"
    assert table[key] == {"source": "file", "provider": "klepa-brave-key", "id": "value"}
    assert table["secrets.providers.klepa-brave-key"] == {
        "source": "file",
        "path": "/data/keys/brave.key",
        "mode": "singleValue",
    }
    assert "brave" in table["plugins.allow"]
    assert table["plugins.load.paths"] == ["/runtime/adapter", str(Runtime(LAYOUT.runtime_dir).brave_dir)]
    agents = table["agents.entries"]
    assert "web_search" in agents["m2"]["tools"]["alsoAllow"]
    assert "web_search" not in agents["m1"]["tools"]["alsoAllow"] + agents["main"]["tools"]["alsoAllow"]
    assert "web_search" not in table["tools.alsoAllow"]
    reported = ref.policy(table)
    assert "tools.web.search.provider" in reported
    assert not {key, "secrets.providers.klepa-brave-key"} & set(reported)
    assert not {key, "secrets.providers.klepa-brave-key"} & set(table["plugins.entries.klepa-adapter.config"]["policy"])


def test_the_searchers_agents_come_from_the_config(make_config, short_dir):
    section = f'\n[host]\nsocket = "{short_dir / "run" / "adapter.sock"}"\nmodel = "anthropic/claude-x-1"\n'
    text = channel_host(BASE_CONFIG + section) + '\n[web_search]\npeople = ["member"]\n'
    cfg = make_config(text=text)
    cfg.keys_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    assert ref.settings_of(cfg, indexes={"owner": 1, "member": 2}).search_agents == ()  # no key yet
    cfg.brave_key_path.write_text("not-a-key")
    cfg = make_config(text=text)
    settings = ref.settings_of(cfg, indexes={"owner": 1, "member": 2})
    assert (settings.search_agents, settings.brave_key_path) == (("m2",), cfg.brave_key_path)
    assert ref.settings_of(cfg, indexes={"owner": 1}).search_agents == ()  # not numbered yet: no agent


def test_anthropic_render_is_unchanged():
    """The whole openclaw.json, against the one the code before #442 PR 3b wrote for the same install."""
    import json

    expected = json.loads((Path(__file__).parent / "reference_anthropic.json").read_text())
    assert json.loads(json.dumps(ref.render(ref.table(SETTINGS, LAYOUT)))) == expected


def test_model_profile_per_provider():
    assert ref.model_profile("anthropic") == "anthropic:klepa"
    assert ref.model_profile("openai") == "openai:klepa"


def test_provider_of_a_table():
    assert ref.provider_of(ref.table(OPENAI, LAYOUT)) == "openai"
    assert ref.provider_of(ref.table(SETTINGS, LAYOUT)) == "anthropic"


def test_channel_table_points_openclaw_at_the_local_bot_api():
    table = ref.table(SETTINGS, LAYOUT)
    assert table["channels.telegram.apiRoot"] == "http://127.0.0.1:8081"
    assert table["channels.telegram.tokenFile"] == "/data/keys/channel-bot.token"
    assert table["channels.telegram.allowFrom"] == ["111111", "222222"]  # the members' Telegram ids, no peers
    assert table["channels.telegram.dms"] == {}
    assert table["channels.telegram.mediaMaxMb"] == 2000
    # the local Bot API's getFile gives an absolute path: OpenClaw reads only under these roots, and else tells the
    # person in English that the download failed (#341)
    assert table["channels.telegram.trustedLocalFileRoots"] == ["/data/botapi"]
    # presses reach the plugin only with buttons on: off, OpenClaw answers a press and drops it (1b-3)
    assert table["channels.telegram.capabilities.inlineButtons"] == "dm"
    assert table["tools.message.crossContext.allowWithinProvider"] is False
    assert table["tools.message.crossContext.allowAcrossProviders"] is False
    assert all(table[f"tools.media.{kind}.enabled"] is False for kind in ("audio", "image", "video"))


def test_the_adapter_gets_its_spool_folder_and_every_hook_is_expected():
    from klepa_core.host.supervisor import CHANNEL_HOOKS, REQUIRED_HOOKS

    table = ref.table(SETTINGS, LAYOUT)
    assert "mode" not in table["plugins.entries.klepa-adapter.config"]  # one transport since #442
    assert table["plugins.entries.klepa-adapter.config"]["spoolDir"] == "/data/spool"
    # and OpenClaw took the press handler: without it a klepa: press would be a message (review of 1b-3, I1)
    assert ref.expectations(table, "a" * 64, "1").hooks == REQUIRED_HOOKS | CHANNEL_HOOKS | {
        "interactive:klepa",
        "transforms:files",
        "render:telegram",  # 1b-7a: OpenClaw's own renderer checks every reply's defused text
    }
    persist = {"before_message_write", "tool_result_persist"}  # #494 part C: what OpenClaw stores is masked
    assert {"message_received", "llm_input", "agent_end", "message_sent", *persist} == CHANNEL_HOOKS


def test_channel_settings_follow_the_config(make_config, short_dir):
    text = f'\n[host]\nsocket = "{short_dir / "run" / "adapter.sock"}"\nprovider = "anthropic"\nmode = "channel"\n'
    local = BASE_CONFIG.replace("[telegram]\n", '[telegram]\nbot_api = "local"\n', 1)
    cfg = make_config(text=local + text)
    settings = ref.settings_of(cfg)
    assert settings.channel_token_path == cfg.channel_token_path
    assert settings.bot_api_port == cfg.bot_api_port
    assert settings.member_ids == tuple(member.telegram_id for member in cfg.members)
    assert settings.botapi_dir == cfg.botapi_dir


def test_openclaw_saves_a_members_files_in_its_state_folder():
    """1b-5's live capture: `<host_dir>/state/media/inbound/<stem>---<uuid><ext>`, where Core takes them from."""
    assert LAYOUT.inbound_media == LAYOUT.host_dir / "state" / "media" / "inbound"


AGENTS = dataclasses.replace(SETTINGS, member_agents=((111111, "m1"), (222222, "m2")))


def test_each_member_gets_an_agent_and_a_binding():
    """#494: one OpenClaw agent per member, so memory and learned skills never mix; bound by Telegram id."""
    table = ref.table(AGENTS, LAYOUT)
    assert table["agents.ownership"] == "explicit"
    assert table["agents.entries"]["m1"]["workspace"] == "/data/host/workspace-m1"
    assert table["agents.entries"]["m2"]["workspace"] == "/data/host/workspace-m2"
    assert table["bindings"][:2] == [
        {
            "agentId": "m1",
            "match": {"channel": "telegram", "accountId": "*", "peer": {"kind": "direct", "id": "111111"}},
        },
        {
            "agentId": "m2",
            "match": {"channel": "telegram", "accountId": "*", "peer": {"kind": "direct", "id": "222222"}},
        },
    ]


def test_unbound_traffic_falls_to_main():
    """main stays Core's agent: jobs, readers and probes; anything no member's binding takes goes there."""
    table = ref.table(AGENTS, LAYOUT)
    assert table["bindings"][-1] == {"agentId": "main", "match": {"channel": "telegram", "accountId": "*"}}
    assert table["agents.defaults.systemAgent"] == {"agentId": "main"}
    assert table["agents.entries"]["main"]["workspace"] == "/data/host/workspace"


def test_members_inherit_mains_sign_in():
    assert ref.table(AGENTS, LAYOUT)["agents.defaults.authInheritance"] == {"agentId": "main"}


def test_agents_cannot_talk_to_each_other():
    assert ref.table(SETTINGS, LAYOUT)["tools.agentToAgent.enabled"] is False


def test_the_policy_names_the_agent_keys():
    policy = ref.table(AGENTS, LAYOUT)["plugins.entries.klepa-adapter.config"]["policy"]
    assert {"bindings", "agents.entries", "agents.ownership", "agents.defaults.systemAgent"} <= set(policy)


def test_agent_workspaces():
    assert ref.agent_workspace(LAYOUT, "main") == LAYOUT.workspace
    assert ref.agent_workspace(LAYOUT, "m3") == Path("/data/host/workspace-m3")


def test_channel_settings_take_the_stored_indexes(make_config, short_dir):
    text = f'\n[host]\nsocket = "{short_dir / "run" / "adapter.sock"}"\nprovider = "anthropic"\nmode = "channel"\n'
    local = BASE_CONFIG.replace("[telegram]\n", '[telegram]\nbot_api = "local"\n', 1)
    cfg = make_config(text=local + text)
    first, second = cfg.members
    settings = ref.settings_of(cfg, indexes={first.person_id: 7, second.person_id: 3})
    assert settings.member_agents == ((first.telegram_id, "m7"), (second.telegram_id, "m3"))
    # a member with no index yet (Core has not run since they joined) has no agent: their messages wait for Core
    assert ref.settings_of(cfg, indexes={first.person_id: 7}).member_agents == ((first.telegram_id, "m7"),)
    assert ref.settings_of(cfg).member_agents == ()


# #494 part C (spec 5.4): memory-core on the members' agents; its search local, or keyword-only, never remote
ASSETS = MemoryAssets(server=Path("/runtime/memory/llama-b12774/llama-server"), model=Path("/runtime/memory/e.gguf"))
LOCAL = dataclasses.replace(AGENTS, memory_assets=ASSETS)


def test_members_get_memory_core_and_core_alone_writes_the_notes():
    """#1031: neither OpenClaw's own run before a compaction nor its preload of the notes, which passes Core's gates."""
    table = ref.table(AGENTS, LAYOUT)
    assert table["plugins.slots.memory"] == "memory-core"
    assert table["plugins.entries.memory-core.config.dreaming.enabled"] is False
    assert table["agents.defaults.compaction.memoryFlush.enabled"] is False
    assert table["agents.defaults.startupContext.enabled"] is False


def test_mains_search_is_off_and_a_members_tools_add_the_memory_ones_to_cores():
    table = ref.table(AGENTS, LAYOUT)
    assert table["agents.entries"]["main"]["memory"] == {"search": {"enabled": False}}
    also = table["agents.entries"]["m1"]["tools"]["alsoAllow"]
    # the search, the answer in the step of a change (#789); the Workshop with PR D; no tool of a file (#1031)
    extra = {"memory_search", "memory_get", "answer_now"}
    assert {name for name in also if not name.startswith("klepa__")} == extra


def test_each_agent_is_shown_only_the_tools_its_turns_call():
    """#621: OpenClaw shows an agent all its tools in every turn, and each costs its description."""
    from klepa_core.host.instruction import BACKGROUND_TOOLS, MODULE, REMINDER_TOOLS, TOOLS

    def shown(agent):
        return {name for name in agents[agent]["tools"]["alsoAllow"] if name.startswith("klepa__")}

    agents = ref.table(AGENTS, LAYOUT)["agents.entries"]
    assert shown("m1") == shown("m2") == {*TOOLS, *REMINDER_TOOLS, MODULE}
    assert shown("main") == BACKGROUND_TOOLS
    assert MODULE not in shown("main")  # #635: every member's agent is shown it always, so no module restarts anything
    assert shown("m1") | shown("main") == set(ref.FIXED["tools.alsoAllow"])  # each tool has an agent that calls it


def test_with_no_members_agent_main_keeps_every_tool():
    """People's turns run on main then."""
    assert "tools" not in ref.table(SETTINGS, LAYOUT)["agents.entries"]["main"]


def test_with_its_assets_the_search_is_local_on_a_loopback_llama_server():
    table = ref.table(LOCAL, LAYOUT)
    assert table["memory.search.provider"] == "local"
    assert table["memory.search.local.modelPath"] == "/runtime/memory/e.gguf"
    port = LOCAL.gateway_port + 5
    provider = table["models.providers.llama-cpp"]
    assert provider["baseUrl"] == f"http://127.0.0.1:{port}/v1"
    assert provider["models"] == []  # OpenClaw needs the list (config validate); no chat model, embeddings only
    service = provider["localService"]
    assert service["command"] == "/runtime/memory/llama-b12774/llama-server"
    assert service["args"][:4] == ["--host", "127.0.0.1", "--port", str(port)]
    assert "/runtime/memory/e.gguf" in service["args"]
    assert "--embeddings" in service["args"]
    assert service["healthUrl"] == f"http://127.0.0.1:{port}/health"
    assert "llama-cpp" in table["plugins.allow"]


def test_without_its_assets_the_search_is_keyword_only_and_nothing_remote():
    table = ref.table(AGENTS, LAYOUT)
    assert table["memory.search.provider"] == "none"  # unset, OpenClaw would embed notes with OpenAI
    assert "models.providers.llama-cpp" not in table
    assert "llama-cpp" not in table["plugins.allow"]


def test_the_policy_names_the_memory_keys():
    policy = set(ref.table(LOCAL, LAYOUT)["plugins.entries.klepa-adapter.config"]["policy"])
    assert {"memory.search.provider", "memory.search.local.modelPath", "models.providers.llama-cpp"} <= policy
