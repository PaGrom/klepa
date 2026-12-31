import re
from pathlib import Path

import pytest

from helpers import BASE_CONFIG
from klepa_core.config import ConfigError, load_config, read_token

LOCAL = BASE_CONFIG.replace("[telegram]\n", '[telegram]\nbot_api = "local"\n', 1)  # channel mode needs it
CHANNEL = '\n[host]\nmode = "channel"\n'  # #442: the only mode; a [host] without it is refused


def test_loads_members_and_defaults(make_config):
    cfg = make_config()
    assert [m.person_id for m in cfg.members] == ["owner", "member"]
    assert cfg.default_space == "shared"
    assert cfg.shared_folder == "Shared"
    assert cfg.locale.code == "en"
    # the install's own words first, then every other language's (a family speaks more than one)
    assert cfg.private_keywords[: len(cfg.locale.private_keywords)] == cfg.locale.private_keywords
    assert len(cfg.private_keywords) > len(cfg.locale.private_keywords)
    assert cfg.max_file_bytes == 20 * 1024 * 1024
    assert cfg.members_by_telegram_id()[111111].role == "owner"
    assert cfg.journal_path == cfg.data_dir / "inbound-journal" / "inbound.db"
    assert cfg.signing_key_path == cfg.data_dir / "keys" / "snapshot-signing.key"


def test_rejects_data_dir_in_cloud_storage(make_config, install):
    bad = BASE_CONFIG.replace("{data_dir}", str(install["tmp"] / "Library" / "CloudStorage" / "x"))
    with pytest.raises(ConfigError, match="iCloud or CloudStorage"):
        make_config(text=bad)


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        (lambda t: t.replace("telegram_id = 222222", "telegram_id = 111111"), "unique"),
        (lambda t: t.replace('role = "member"', 'role = "owner"'), "exactly one"),
        (lambda t: t.replace('role = "member"', 'role = "admin"'), "role"),
        (lambda t: t.replace('person_id = "member"', 'person_id = "Bad Id"'), "person_id"),
    ],
)
def test_rejects_bad_members(make_config, mutation, message):
    with pytest.raises(ConfigError, match=message):
        make_config(text=mutation(BASE_CONFIG))


@pytest.mark.parametrize("line", ['locale = "xx"', 'locale = "../en"', ""])
def test_locale_is_required_and_known(make_config, line):
    with pytest.raises(ConfigError, match="locale"):
        make_config(text=BASE_CONFIG.replace('locale = "en"', line))


@pytest.mark.parametrize("line", ['timezone = "Mars/Olympus_Mons"', ""])
def test_timezone_is_required_and_known(make_config, line):
    with pytest.raises(ConfigError, match="timezone"):
        make_config(text=BASE_CONFIG.replace('timezone = "Europe/Berlin"', line))


@pytest.mark.parametrize(
    "api_root",
    ["http://example.com", "http://localhost.evil.example", "http://127.0.0.1.evil.example", "ftp://127.0.0.1"],
)
def test_rejects_plain_http_api_root(make_config, api_root):
    with pytest.raises(ConfigError, match="https"):
        make_config(api_root=api_root)


@pytest.mark.parametrize(
    "api_root", ["https://api.telegram.org", "http://127.0.0.1:8081", "http://localhost:8081", "http://[::1]:8081"]
)
def test_accepts_https_and_loopback_http(make_config, api_root):
    assert make_config(api_root=api_root).api_root == api_root


def test_read_token_requires_0600_and_never_echoes_it(make_config, install):
    cfg = make_config()
    assert read_token(cfg) == "123:TEST-TOKEN"
    install["token_file"].chmod(0o644)
    with pytest.raises(ConfigError) as info:
        read_token(cfg)
    assert "TEST-TOKEN" not in str(info.value)


def test_rejects_data_dir_behind_a_symlink_into_cloud_storage(make_config, install):
    target = install["tmp"] / "Library" / "CloudStorage" / "SomeDrive"
    target.mkdir(parents=True)
    link = install["tmp"] / "innocent-looking"
    link.symlink_to(target)
    bad = BASE_CONFIG.replace("{data_dir}", str(link / "data"))
    with pytest.raises(ConfigError, match="iCloud or CloudStorage"):
        make_config(text=bad)


@pytest.mark.parametrize(
    ("folder", "named"),
    [("Desktop", "Desktop"), ("Documents", "Documents"), ("desktop", "Desktop")],
)
def test_rejects_data_dir_in_folders_icloud_may_sync(make_config, install, monkeypatch, folder, named):
    home = install["tmp"] / "home"
    (home / folder).mkdir(parents=True)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: home))
    bad = BASE_CONFIG.replace("{data_dir}", str(home / folder / "KlepaData"))
    with pytest.raises(ConfigError, match=f"~/{named}"):
        make_config(text=bad)


def test_accepts_data_dir_elsewhere_in_home(make_config, install, monkeypatch):
    home = install["tmp"] / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", staticmethod(lambda: home))
    good = BASE_CONFIG.replace("{data_dir}", str(home / "KlepaData"))
    assert make_config(text=good).data_dir == home / "KlepaData"


def test_album_quiet_period_defaults_to_a_minute(make_config):
    assert make_config().album_quiet_seconds == 0.3
    text = BASE_CONFIG.replace("album_quiet_seconds = 0.3\n", "")
    assert make_config(text=text).album_quiet_seconds == 60.0
    with pytest.raises(ConfigError, match="album_quiet_seconds"):
        make_config(text=BASE_CONFIG.replace("album_quiet_seconds = 0.3", "album_quiet_seconds = -1"))


def test_schedule_defaults_and_validation(make_config):
    from datetime import time

    assert (make_config().snapshot_at, make_config().daily_line_at) == (None, None)  # BASE_CONFIG turns them off
    text = BASE_CONFIG.replace('snapshot_at = "off"\ndaily_line_at = "off"\n', "")
    cfg = make_config(text=text)
    assert (cfg.snapshot_at, cfg.daily_line_at) == (time(3, 30), time(9, 0))
    with pytest.raises(ConfigError, match=r"schedule\.snapshot_at"):
        make_config(text=BASE_CONFIG.replace('snapshot_at = "off"', 'snapshot_at = "3am"'))


def test_service_bot_is_optional_and_checked(make_config, install):
    from helpers import with_service_bot
    from klepa_core.config import read_service_token

    cfg = make_config()
    assert cfg.service_token_file is None
    with pytest.raises(ConfigError, match="not configured"):
        read_service_token(cfg)
    text = with_service_bot(BASE_CONFIG, install["service_token_file"], "https://api.telegram.org")
    cfg = make_config(text=text)
    assert read_service_token(cfg) == "456:SERVICE-TOKEN"
    same = with_service_bot(BASE_CONFIG, install["token_file"], "https://api.telegram.org")
    with pytest.raises(ConfigError, match="must differ"):
        make_config(text=same)
    plain = with_service_bot(BASE_CONFIG, install["service_token_file"], "http://example.com")
    with pytest.raises(ConfigError, match=r"service_bot\.api_root"):
        make_config(text=plain)


def test_the_service_bot_must_be_another_bot(make_config, install):
    from helpers import with_service_bot
    from klepa_core.config import read_service_token

    # A new token of the family bot (same bot id, 123): two pollers on one bot would lose family updates.
    install["service_token_file"].write_text("123:ANOTHER-SECRET-OF-THE-FAMILY-BOT")
    cfg = make_config(text=with_service_bot(BASE_CONFIG, install["service_token_file"], "https://api.telegram.org"))
    with pytest.raises(ConfigError, match="family bot") as info:
        read_service_token(cfg)
    assert "SECRET" not in str(info.value)


def test_in_family_service_bot_config(make_config, install):
    from helpers import in_family
    from klepa_core.config import read_service_token, read_token

    cfg = make_config(text=in_family(BASE_CONFIG))
    assert cfg.service_in_family
    assert cfg.service_token_file == cfg.token_file
    assert cfg.service_api_root == cfg.api_root
    assert read_service_token(cfg) == read_token(cfg)
    assert not make_config().service_in_family


def test_in_family_and_a_token_file_is_refused(make_config, install):
    from helpers import with_service_bot

    text = (
        with_service_bot(BASE_CONFIG, install["service_token_file"], "https://api.telegram.org") + "in_family = true\n"
    )
    with pytest.raises(ConfigError, match="in_family"):
        make_config(text=text)


def test_the_host_section_is_optional(make_config):
    assert make_config().host is None


def test_host_section_defaults(make_config, short_dir):
    data_dir = short_dir / "data"  # the default socket lives in the data directory; tmp_path is too long for it
    text = (
        LOCAL.replace("{data_dir}", str(data_dir))
        + CHANNEL
        + ('provider = "anthropic"\negress_allow = ["API.Anthropic.com.:443"]\n')
    )
    cfg = make_config(text=text)
    assert cfg.host is not None
    assert cfg.host.proxy_port == 19202
    assert cfg.host.egress_allow == (("api.anthropic.com", 443),)
    assert cfg.host.socket_path == data_dir / "run" / "adapter.sock"
    assert cfg.adapter_key_path == data_dir / "keys" / "adapter.key"
    assert cfg.host.gateway_port == 19300
    assert (cfg.host.provider, cfg.host.model) == ("anthropic", None)  # no model of ours: the person picks one
    assert cfg.host.runtime_dir == Path.home() / "Library" / "Application Support" / "Klepa" / "openclaw"
    assert cfg.host_dir == data_dir / "host"


def test_the_gateway_settings_can_be_set(make_config):
    section = (
        'socket = "/tmp/klepa-no-such-dir/adapter.sock"\ngateway_port = 19400\n'
        'model = "anthropic/claude-opus-5-5"\nruntime_dir = "/opt/klepa-runtime"\n'
    )
    cfg = make_config(text=LOCAL + CHANNEL + section)
    assert cfg.host is not None
    assert (cfg.host.gateway_port, cfg.host.model) == (19400, "anthropic/claude-opus-5-5")
    assert cfg.host.runtime_dir == Path("/opt/klepa-runtime")


@pytest.mark.parametrize(
    ("section", "message"),
    [
        ('egress_allow = ["*.anthropic.com:443"]', "exact"),
        ('egress_allow = ["api.anthropic.com"]', "exact"),
        ('egress_allow = ["localhost:443"]', "exact"),
        ('egress_allow = ["1.2.3.4:443"]', "not an address"),
        ('egress_allow = ["[::1]:443"]', "not an address"),
        ('egress_allow = "api.anthropic.com:443"', "list"),
        ('socket = "relative.sock"', "absolute"),
        ('socket = "/tmp/' + "x" * 120 + '.sock"', "longer than"),
        ('gateway = "systemd"', "launchd"),
        ("gateway_port = 19202", "differ"),
        ("gateway_port = 70000", "port"),
        ('model = "openai/gpt-5"', "chatgpt.com"),  # the ChatGPT route needs its hosts in egress_allow
        ('model = "claude-cli/claude-sonnet-5"', "Anthropic"),
        ('model = "anthropic/claude-3.5-sonnet"', "Anthropic"),
        ("", "host.provider"),  # neither a provider nor a model
        ('provider = "mistral"', "host.provider"),
        ('provider = "openai"\nmodel = "anthropic/claude-x"', "different providers"),
        ('provider = "openai"', "chatgpt.com"),
        ('runtime_dir = "relative/dir"', "absolute"),
    ],
)
def test_bad_host_sections_are_refused(make_config, section, message):
    socket = "" if section.startswith("socket") else 'socket = "/tmp/klepa-test.sock"\n'
    named = "" if "provider" in section or "model" in section or not section else 'provider = "anthropic"\n'
    with pytest.raises(ConfigError, match=message):
        make_config(text=BASE_CONFIG + f"\n[host]\n{socket}{named}{section}\n")


def test_the_engine_names_no_model() -> None:
    """Which models exist is the account's to say, through OpenClaw: a name of ours would outlive the model
    (the owner, 2026-12-08)."""
    import klepa_core

    named = re.compile(r"\b(?:anthropic|openai)/[a-z0-9]")
    root = Path(klepa_core.__file__).parent
    found = [
        str(path.relative_to(root))
        for path in root.rglob("*")
        if path.suffix in (".py", ".toml", ".ts")
        if named.search(path.read_text())
    ]
    assert found == []


def test_the_socket_needs_a_private_directory(make_config, short_dir):
    open_dir = short_dir / "open"
    open_dir.mkdir()
    open_dir.chmod(0o777)
    with pytest.raises(ConfigError, match="0700"):
        make_config(
            text=BASE_CONFIG + f'\n[host]\nmodel = "anthropic/claude-test"\nsocket = "{open_dir / "adapter.sock"}"\n'
        )


def test_a_port_in_other_digits_is_refused(make_config):
    with pytest.raises(ConfigError, match="exact"):
        make_config(
            text=BASE_CONFIG + '\n[host]\nmodel = "anthropic/claude-test"\n'
            'socket = "/tmp/klepa-test.sock"\negress_allow = ["x.example:4²"]\n'
        )


def test_processing_is_off_without_its_section(make_config):
    assert make_config().processing is None


def test_processing_takes_its_programs(make_config, tmp_path):
    section = f'\n[processing]\nwhisper_model = "{tmp_path / "model.bin"}"\n'
    processing = make_config(text=BASE_CONFIG + section).processing
    assert processing is not None
    assert processing.whisper == Path("/opt/homebrew/bin/whisper-cli")
    assert processing.ffprobe == Path("/opt/homebrew/bin/ffprobe")
    assert processing.textutil == Path("/usr/bin/textutil")  # macOS's
    assert processing.whisper_model == tmp_path / "model.bin"


def test_poppler_cut_tools_sit_beside_pdftotext(make_config, tmp_path):
    """#126: pages are cut out of a PDF by poppler's pdfseparate and pdfunite, wherever its pdftotext is."""
    section = f'\n[processing]\npdftotext = "{tmp_path / "poppler" / "pdftotext"}"\n'
    processing = make_config(text=BASE_CONFIG + section).processing
    assert processing is not None
    assert processing.pdfseparate == tmp_path / "poppler" / "pdfseparate"
    assert processing.pdfunite == tmp_path / "poppler" / "pdfunite"
    assert processing.pdfinfo == tmp_path / "poppler" / "pdfinfo"


def test_the_keys_of_the_ocr_that_is_gone_are_ignored(make_config):
    """#191, #480: a config written before stage 2c-2 still loads after an upgrade, whatever these keys say."""
    keys = (
        'whisper = "/x/whisper"\nocr_languages = "rus;touch x"\ntesseract = "relative"\nocrmypdf = 7\ntessdata = ""\n'
    )
    processing = make_config(text=BASE_CONFIG + "\n[processing]\n" + keys).processing
    assert processing is not None
    assert processing.whisper == Path("/x/whisper")
    assert processing.gone == ("ocr_languages", "ocrmypdf", "tessdata", "tesseract")


def test_a_config_without_the_ocr_keys_has_nothing_gone(make_config):
    assert make_config(text=BASE_CONFIG + "\n[processing]\n").processing.gone == ()


@pytest.mark.parametrize(
    ("line", "message"),
    [
        ('whisper = "relative/whisper-cli"', "absolute"),
        ("textutil = 7", "textutil"),
    ],
)
def test_processing_values_are_checked(make_config, line, message):
    with pytest.raises(ConfigError, match=message):
        make_config(text=BASE_CONFIG + "\n[processing]\n" + line + "\n")


def test_reminders_config_defaults_and_values(make_config):
    """Stage 4a: quiet hours 23:00 to 08:00 and reminders for each other, unless the config says otherwise."""
    from datetime import time

    cfg = make_config()
    assert (cfg.quiet_hours, cfg.reminders_for_others) == ((time(23), time(8)), True)
    cfg = make_config(text=BASE_CONFIG + '\n[reminders]\nquiet_hours = "22:30-07:00"\nfor_others = false\n')
    assert (cfg.quiet_hours, cfg.reminders_for_others) == ((time(22, 30), time(7)), False)
    with pytest.raises(ConfigError, match=r"reminders\.quiet_hours"):
        make_config(text=BASE_CONFIG + '\n[reminders]\nquiet_hours = "late"\n')


@pytest.mark.parametrize(
    ("line", "error"),
    [('bot_api = "nearby"', "bot_api must be"), ("bot_api_port = 80", "bot_api_port must be"),
     ('bot_api_port = "8081"', "bot_api_port must be")],
)  # fmt: skip
def test_the_own_bot_api_settings_are_checked(make_config, line, error):
    from helpers import BASE_CONFIG

    with pytest.raises(ConfigError, match=error):
        make_config(text=BASE_CONFIG.replace('api_root = "{api_root}"', f'api_root = "{{api_root}}"\n{line}'))


def test_the_own_bot_api_is_off_by_default(make_config):
    cfg = make_config()
    assert (cfg.bot_api, cfg.bot_api_port) == ("cloud", 8081)


@pytest.mark.parametrize(
    "mutation",
    [
        lambda t: t.replace('name = "Member"', 'name = "_test"'),
        lambda t: t.replace('name = "Member"', 'name = "_TEST"'),
        lambda t: t + '\n[spaces]\nshared_folder = "_test"\n',
    ],
)
def test_no_folder_may_be_the_test_spaces(make_config, mutation):
    """#163 minor: the daily full path's space has the folder `_test`; a person's or the shared folder may not."""
    with pytest.raises(ConfigError, match="_test"):
        make_config(text=mutation(BASE_CONFIG))


def test_instance_defaults_to_none(make_config):
    assert make_config().instance is None


def _named(text: str) -> str:
    return 'instance = "family"\n' + text


def test_named_instance_moves_program_defaults(make_config, short_dir):
    from klepa_core.instance import PROGRAMS_HOME

    text = (
        _named(LOCAL)
        + CHANNEL
        + f'model = "anthropic/claude-test"\nsocket = "{short_dir / "a.sock"}"\n\n[processing]\n'
    )
    cfg = make_config(text=text)
    assert cfg.instance == "family"
    assert cfg.host is not None
    assert cfg.host.runtime_dir == PROGRAMS_HOME / "family" / "openclaw"


def test_explicit_runtime_dir_wins_over_instance(make_config, tmp_path, short_dir):
    text = (
        _named(LOCAL) + CHANNEL + f'model = "anthropic/claude-test"\n'
        f'socket = "{short_dir / "a.sock"}"\nruntime_dir = "{tmp_path / "rt"}"\n'
    )
    cfg = make_config(text=text)
    assert cfg.host is not None
    assert cfg.host.runtime_dir == tmp_path / "rt"


@pytest.mark.parametrize("name", ['"Family"', '"openclaw"', "3"])
def test_bad_instance_is_a_config_error(make_config, name):
    with pytest.raises(ConfigError, match="instance"):
        make_config(text=f"instance = {name}\n" + BASE_CONFIG)


def _host_section(short_dir, model: str, allow: str) -> str:
    return CHANNEL + f'socket = "{short_dir / "a.sock"}"\nmodel = "{model}"\negress_allow = [{allow}]\n'


def test_openai_model_with_dots_is_accepted(make_config, short_dir):
    allow = '"chatgpt.com:443", "auth.openai.com:443"'
    cfg = make_config(text=LOCAL + _host_section(short_dir, "openai/gpt-5.6-terra", allow))
    assert cfg.host is not None
    assert cfg.host.model == "openai/gpt-5.6-terra"
    assert cfg.host.provider == "openai"


def test_openai_model_needs_its_hosts(make_config, short_dir):
    with pytest.raises(ConfigError, match=r"auth\.openai\.com"):
        make_config(text=LOCAL + _host_section(short_dir, "openai/gpt-5.6-terra", '"chatgpt.com:443"'))


def test_other_providers_are_refused(make_config, short_dir):
    with pytest.raises(ConfigError, match=r"host\.model"):
        make_config(text=LOCAL + _host_section(short_dir, "mistral/large", '"api.mistral.ai:443"'))


def test_anthropic_model_keeps_refusing_dots(make_config, short_dir):
    with pytest.raises(ConfigError, match=r"host\.model"):
        make_config(text=LOCAL + _host_section(short_dir, "anthropic/claude-5.1", '"api.anthropic.com:443"'))


def test_anthropic_is_the_default_provider(make_config, short_dir):
    cfg = make_config(text=LOCAL + _host_section(short_dir, "anthropic/claude-sonnet-5", '"api.anthropic.com:443"'))
    assert cfg.host is not None
    assert cfg.host.provider == "anthropic"


def _hosted(make_config, short_dir, model='model = "openai/gpt-x-1"\n'):
    section = (
        CHANNEL + f'socket = "{short_dir / "run" / "adapter.sock"}"\nprovider = "openai"\n{model}'
        'egress_allow = ["chatgpt.com:443", "auth.openai.com:443"]\n'
    )
    return make_config(text=LOCAL + section)


def test_a_config_knows_its_file(make_config):
    cfg = make_config()
    assert cfg.source is not None
    assert cfg.source.name == "config.toml"


def test_the_owners_pick_replaces_the_model_and_keeps_the_rest(make_config, short_dir):
    from klepa_core.config import load_config, set_model

    cfg = _hosted(make_config, short_dir)
    before = cfg.source.read_text()
    cfg.source.chmod(0o600)
    set_model(cfg.source, "openai/gpt-x-2")
    after = cfg.source.read_text()
    assert after == before.replace('"openai/gpt-x-1"', '"openai/gpt-x-2"')
    assert load_config(cfg.source).host.model == "openai/gpt-x-2"
    assert cfg.source.stat().st_mode & 0o777 == 0o600


def test_a_pick_goes_into_a_host_without_a_model(make_config, short_dir):
    from klepa_core.config import load_config, set_model

    cfg = _hosted(make_config, short_dir, model="")
    set_model(cfg.source, "openai/gpt-x-2")
    assert load_config(cfg.source).host.model == "openai/gpt-x-2"


@pytest.mark.parametrize("model", ["anthropic/claude-x", "openai/GPT X", 'openai/x"\nprovider = "anthropic'])
def test_a_pick_the_config_would_refuse_changes_nothing(make_config, short_dir, model):
    from klepa_core.config import set_model

    cfg = _hosted(make_config, short_dir)
    before = cfg.source.read_text()
    with pytest.raises(ConfigError):
        set_model(cfg.source, model)
    assert cfg.source.read_text() == before


def test_release_check_at_defaults_and_parses(make_config):
    """Once a day Core asks GitHub for the latest release (the installer design, section 6); "off" turns it off."""
    from datetime import time

    assert make_config().release_check_at is None  # the tests' config has it off
    cfg = make_config(text=BASE_CONFIG.replace('release_check_at = "off"\n', ""))
    assert cfg.release_check_at == time(10, 30)
    with pytest.raises(ConfigError, match=r"schedule\.release_check_at"):
        make_config(text=BASE_CONFIG.replace('release_check_at = "off"', 'release_check_at = "soon"'))


HOST = '\n[host]\nsocket = "/tmp/klepa-no-such-dir/adapter.sock"\nprovider = "anthropic"\n'


def test_a_host_without_a_mode_is_refused_with_what_to_set(make_config):
    """#442: an old v2 config has no mode; defaulting it would change what it means."""
    with pytest.raises(ConfigError, match=r'set host\.mode = "channel"'):
        make_config(text=LOCAL + HOST)


def test_the_v2_mode_is_refused_with_what_to_set(make_config):
    with pytest.raises(ConfigError, match=r'set host\.mode = "channel"'):
        make_config(text=LOCAL + HOST + 'mode = "fake_api"\n')


def test_the_v2_refusal_names_the_last_version_that_moves_it_and_the_by_hand_way(make_config):
    """Review of #570, I1: the upgrade past it rolls back, so the way out runs under the last version that loads it."""
    with pytest.raises(ConfigError) as refused:
        make_config(text=LOCAL + HOST)
    assert "under 0.3.65" in str(refused.value)
    assert "docs/configuration.md" in str(refused.value)


def test_a_gateway_core_does_not_run_is_refused(make_config):
    with pytest.raises(ConfigError, match=r'host\.gateway = "external" is no longer supported'):
        make_config(text=LOCAL + HOST + 'mode = "channel"\ngateway = "external"\n')


def test_the_installs_old_keys_still_load(make_config):
    """#442: the test install sets channel_preview and the family's config has api_port; both load unchanged."""
    cfg = make_config(text=LOCAL + HOST + 'mode = "channel"\nchannel_preview = true\napi_port = 19211\n')
    assert cfg.host is not None


def test_channel_mode_needs_no_preview_flag(make_config):  # 1b-6: channel mode is the way, no preview
    cfg = make_config(text=LOCAL + HOST + 'mode = "channel"\n')
    assert cfg.host is not None


def test_an_old_config_with_the_preview_flag_still_parses(make_config):
    cfg = make_config(text=LOCAL + HOST + 'mode = "channel"\nchannel_preview = true\n')
    assert cfg.host is not None
    assert cfg.host is not None


def test_channel_mode_takes_one_bot(make_config):  # 1b-3: the System tab's updates come through the plugin
    from helpers import in_family

    cfg = make_config(text=in_family(LOCAL) + HOST + 'mode = "channel"\nchannel_preview = true\n')
    assert cfg.service_in_family
    assert cfg.host is not None


@pytest.mark.parametrize(
    ("line", "message"),
    [
        ('mode = "webhook"', r"host\.mode"),
        ('channel_preview = "yes"', "true or false"),
        ('mode = "channel"\nreactions = "yes"', r"host\.reactions"),
    ],
)
def test_bad_mode_settings_are_refused(make_config, line, message):
    with pytest.raises(ConfigError, match=message):
        make_config(text=LOCAL + HOST + ("" if line.startswith("mode") else 'mode = "channel"\n') + line + "\n")


def test_the_channel_token_sits_with_the_other_keys(make_config):
    cfg = make_config(text=LOCAL + HOST + 'mode = "channel"\n')
    assert cfg.channel_token_path == cfg.keys_dir / "channel-bot.token"
    assert cfg.channel_token_path != cfg.token_file


def test_channel_mode_needs_the_own_bot_api_server(make_config):
    with pytest.raises(ConfigError, match="bot_api"):
        make_config(
            text=BASE_CONFIG.replace("[telegram]\n", '[telegram]\nbot_api = "cloud"\n', 1)
            + HOST
            + 'mode = "channel"\nchannel_preview = true\n'
        )


def test_the_archive_pace_defaults_to_a_dozen_turns_an_hour(make_config):
    """#419: the old Klepa's archive must not use up the model account the family talks through."""
    assert make_config().archive_per_hour == 12
    text = BASE_CONFIG + "\n[reader]\narchive_per_hour = 30\n"
    assert make_config(text=text).archive_per_hour == 30
    with pytest.raises(ConfigError, match="archive_per_hour"):
        make_config(text=BASE_CONFIG + "\n[reader]\narchive_per_hour = 0\n")


def test_retention_voice_days_defaults_to_30_and_refuses_0(make_config):
    """#392: a voice note's audio is removed after this many days; its record and transcript stay."""
    assert make_config().retention.voice_days == 30
    assert make_config(text=BASE_CONFIG + "\n[retention]\nvoice_days = 7\n").retention.voice_days == 7
    for bad in ("0", "true", "1.5"):
        with pytest.raises(ConfigError, match="voice_days"):
            make_config(text=BASE_CONFIG + f"\n[retention]\nvoice_days = {bad}\n")


def test_the_example_config_loads(short_dir):
    """#442: config/example.toml is what a person copies; it must be a config Klepa accepts."""
    root = Path(__file__).parent.parent / "config" / "example.toml"
    text = root.read_text().replace("/Users/you/KlepaData", str(short_dir / "data"))
    path = short_dir / "config.toml"
    path.write_text(text.replace("/Users/you/KlepaDocuments", str(short_dir / "docs")))
    cfg = load_config(path)
    assert cfg.host is not None
    assert cfg.bot_api == "local"


SEARCH_HOST = (  # #63
    CHANNEL + 'provider = "anthropic"\negress_allow = ["api.anthropic.com:443"]\nsocket = "/nonexistent/adapter.sock"\n'
)


def searching(make_config, people, *, key="not-a-key"):
    """#63: a config that names `people` for web search, with the key file as given (None: no file)."""
    keys = make_config().keys_dir
    keys.mkdir(mode=0o700, parents=True, exist_ok=True)
    if key is not None:
        (keys / "brave.key").write_text(key)
        (keys / "brave.key").chmod(0o600)
    host = SEARCH_HOST
    return make_config(text=f"{LOCAL}{host}\n[web_search]\npeople = {people}\n")


def test_nobody_searches_the_web_unless_named(make_config):
    cfg = make_config(text=LOCAL + SEARCH_HOST)
    assert (cfg.web_search, cfg.searchers) == ((), ())
    assert cfg.gateway_egress == cfg.host.egress_allow == (("api.anthropic.com", 443),)


def test_the_people_named_search_the_web_once_there_is_a_key(make_config):
    cfg = searching(make_config, '["member"]')
    assert cfg.web_search == cfg.searchers == ("member",)
    assert cfg.brave_key_path == cfg.keys_dir / "brave.key"
    assert cfg.host.egress_allow == (("api.anthropic.com", 443),)
    assert cfg.gateway_egress == (("api.anthropic.com", 443), ("api.search.brave.com", 443))
    cfg.brave_key_path.unlink()  # one reading, at the start: what Core built on it stays consistent
    assert cfg.searchers == ("member",)


@pytest.mark.parametrize("key", [None, "", " \n"])
def test_without_a_key_nobody_searches_and_core_still_starts(make_config, key):
    cfg = searching(make_config, '["member"]', key=key)
    assert (cfg.web_search, cfg.searchers) == (("member",), ())
    assert cfg.gateway_egress == cfg.host.egress_allow


def test_the_town_a_look_around_may_name(make_config):
    assert make_config(text=LOCAL).rounds_town is None
    assert make_config(text=f"{LOCAL}\n[rounds]\n").rounds_town is None
    assert make_config(text=f'{LOCAL}\n[rounds]\ntown = " Potsdam "\n').rounds_town == "Potsdam"


@pytest.mark.parametrize("town", ['""', '" "', "7", '["Potsdam"]', f'"{"x" * 41}"', '"Pots\\ndam"'])
def test_a_wrong_town_is_refused(make_config, town):
    with pytest.raises(ConfigError, match=r"rounds\.town"):
        make_config(text=f"{LOCAL}\n[rounds]\ntown = {town}\n")


def test_the_households_month_of_searches(make_config):
    assert make_config(text=LOCAL).web_search_month == 1000
    assert make_config(text=f"{LOCAL}\n[web_search]\nmonth = 300\n").web_search_month == 300


@pytest.mark.parametrize("month", ["0", "-1", "true", '"many"', "1.5"])
def test_a_wrong_month_of_searches_is_refused(make_config, month):
    with pytest.raises(ConfigError, match=r"web_search\.month"):
        make_config(text=f"{LOCAL}\n[web_search]\nmonth = {month}\n")


@pytest.mark.parametrize("people", ['["stranger"]', '["member", "member"]', '"member"', "[1]"])
def test_a_wrong_list_of_searchers_is_refused(make_config, people):
    with pytest.raises(ConfigError, match=r"web_search\.people"):
        searching(make_config, people)


def test_day_notes_names_members_only(make_config):
    assert make_config().day_notes == ()
    assert make_config(text=BASE_CONFIG + '\n[reader]\nday_notes = ["owner"]\n').day_notes == ("owner",)
    for wrong, why in (('["uncle"]', "nobody is called uncle"), ('"owner"', "must be a list")):
        with pytest.raises(ConfigError, match=f"reader.day_notes.*{why}"):
            make_config(text=BASE_CONFIG + f"\n[reader]\nday_notes = {wrong}\n")


def test_the_notice_of_the_day_notes_is_off_unless_the_config_says_so(make_config):
    assert make_config().day_notes_notice is False
    assert make_config(text=BASE_CONFIG + "\n[reader]\nday_notes_notice = true\n").day_notes_notice is True
    with pytest.raises(ConfigError, match="day_notes_notice must be true or false"):
        make_config(text=BASE_CONFIG + '\n[reader]\nday_notes_notice = "yes"\n')
