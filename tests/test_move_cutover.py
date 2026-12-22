"""Stage 6: `klepa-core move`, the cut-over in resumable steps, and `--back` (move/cutover.py)."""

import json
import sqlite3
import subprocess
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest

from fakeold import change_job, command_job, cron_job, make_old
from helpers import BASE_CONFIG, MEMBER, OWNER, with_host
from klepa_core import db
from klepa_core.config import load_config
from klepa_core.instance import label
from klepa_core.move import cutover, movefile
from klepa_core.move.old import GATEWAY_LABEL, OldKlepa

TOKEN = "123:SYNTHETIC-secret"
ZONE = "Europe/Berlin"
NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)


class Launchd:
    """launchctl as the cut-over sees it: which labels are loaded, and every call."""

    def __init__(self, loaded):
        self.loaded = set(loaded)
        self.calls = []

    def __call__(self, argv):
        self.calls.append(list(argv))
        verb, name = argv[1], str(argv[-1]).rsplit("/", 1)[-1].removesuffix(".plist")
        rc = 0
        if verb == "print":
            rc = 0 if name in self.loaded else 113
        elif verb == "bootout":
            rc = 0 if name in self.loaded else 3
            self.loaded.discard(name)
        elif verb == "bootstrap":
            self.loaded.add(name)
        return subprocess.CompletedProcess(argv, rc, "", "")

    def verbs(self, name):
        return [call[1] for call in self.calls if str(call[-1]).rsplit("/", 1)[-1].removesuffix(".plist") == name]


class World:
    def __init__(self, tmp_path, make_config, short_dir, *, busy=False):
        self.tmp = tmp_path
        self.old_root = make_old(
            tmp_path / "old", jobs=[cron_job("pills", "30 10 * * *", to=OWNER, tz=ZONE, message="SECRET-pills")],
            allow=[OWNER, MEMBER], token=TOKEN, busy=busy, primary="openai/gpt-test",
        )  # fmt: skip
        allow = ("chatgpt.com:443", "auth.openai.com:443")
        text = with_host(BASE_CONFIG, short_dir / "s.sock", 2, allow=allow, model="openai/gpt-old")
        self.cfg = make_config(text=text)
        self.config_path = tmp_path / "config.toml"
        with closing(db.connect(self.cfg.core_db_path)) as conn:
            db.migrate(conn)
            db.seed(conn, self.cfg)
        movefile.write_draft(self.cfg, OldKlepa.open(self.old_root), NOW)
        self.progress = tmp_path / "setup.json"
        self.progress.write_text(json.dumps({"done": [], "answers": {"bot_username": "family_bot"}}))
        self.agents = tmp_path / "agents"
        self.agents.mkdir()
        (self.agents / f"{GATEWAY_LABEL}.plist").write_text("<plist/>")
        self.launchd = Launchd({GATEWAY_LABEL})
        self.topics_on = False
        self.topics_after = 0  # getMe polls until BotFather's switch is seen on, when setMySettings does not do it
        self.log = []
        self.botapi_rc = [0]
        self.deps = cutover.Deps(
            launchctl=self.launchd, old_root=self.old_root, agents_dir=self.agents, progress_path=self.progress,
            uid=501, get_me=self.get_me, set_my_settings=self.set_my_settings,
            import_vault=lambda cfg, root: self.log.append("import_vault"),
            login=lambda cfg: self.log.append("login"), has_model_access=lambda cfg: True,
            models=lambda cfg: [("openai/gpt-test", "GPT test"), ("openai/gpt-other", "Other")],
            account_models=lambda cfg: [("openai/gpt-test", "GPT test"), ("openai/gpt-other", "Other")],
            botapi_ready=lambda cfg: True, gateway_installed=lambda cfg: True, botapi_use=self.botapi_use,
            botapi_leave=lambda cfg: self.log.append("botapi_leave") or 0, botapi_up=lambda cfg: True,
            service_install=lambda cfg, path: self.log.append("service_install"),
            service_uninstall=lambda cfg: self.log.append("service_uninstall"),
            wait_running=lambda cfg, seconds: True, clock=lambda: NOW, sleep=self.sleep, say=print,
        )  # fmt: skip
        self.sleeps = 0
        self.slept = []
        self.on_sleep = None

    def get_me(self, root, token):
        assert token == TOKEN
        if self.topics_after and self.sleeps >= self.topics_after:
            self.topics_on = True
        return {"username": "family_bot", "has_topics_enabled": self.topics_on}

    def set_my_settings(self, root, token, settings):
        self.log.append("set_my_settings")
        if not self.topics_after:
            self.topics_on = settings["has_topics_enabled"]

    def botapi_use(self, cfg):
        self.log.append("botapi_use")
        return self.botapi_rc.pop(0) if self.botapi_rc else 0

    def sleep(self, seconds):
        self.sleeps += 1
        self.slept.append(seconds)
        if self.on_sleep is not None:
            self.on_sleep(seconds)

    def run(self):
        return cutover.run(load_config(self.config_path), self.config_path, self.deps)

    def journal(self):
        return json.loads((self.cfg.data_dir / "move-journal.json").read_text())

    def rows(self, sql):
        with closing(sqlite3.connect(self.cfg.core_db_path)) as conn:
            return conn.execute(sql).fetchall()


@pytest.fixture
def world(tmp_path, make_config, short_dir):
    return World(tmp_path, make_config, short_dir)


def test_steps_run_in_order(world):
    assert world.run() == 0
    assert world.journal()["done"] == list(cutover.STEPS)
    assert world.launchd.verbs(GATEWAY_LABEL) == ["print", "bootout", "disable", "print"]
    assert world.log == ["import_vault", "set_my_settings", "botapi_use", "service_install"]
    assert world.rows("SELECT COUNT(*) FROM reminder WHERE run_id = 'move:pills'") == [(1,)]
    assert 'model = "openai/gpt-test"' in world.config_path.read_text()


def test_preflight_refuses_a_busy_old_klepa(tmp_path, make_config, short_dir):
    busy = World(tmp_path, make_config, short_dir, busy=True)
    assert busy.run() == 1
    assert busy.sleeps == cutover.BUSY_SECONDS // cutover.BUSY_EVERY
    assert busy.launchd.verbs(GATEWAY_LABEL) == ["print"]  # never stopped
    assert busy.journal()["done"] == ["login"]  # #406: signed in already, while the old Klepa answers


def test_preflight_refuses_when_core_runs(world):
    world.launchd.loaded.add(label(world.cfg.instance, "core"))
    assert world.run() == 1
    assert "bootout" not in world.launchd.verbs(GATEWAY_LABEL)
    assert world.log == []


def test_rerun_continues_from_the_failed_step(world):
    world.botapi_rc = [1]
    assert world.run() == 1
    assert "botapi" not in world.journal()["done"]
    assert world.run() == 0
    assert world.launchd.verbs(GATEWAY_LABEL).count("bootout") == 1
    assert world.log.count("import_vault") == 1
    assert world.log.count("botapi_use") == 2
    assert world.rows("SELECT COUNT(*) FROM reminder") == [(1,)]


def test_unsettled_job_stops_before_anything_is_made(world):
    change_job(world.old_root, command_job("another", "0 6 * * *"))
    assert world.run() == 1
    assert "bootout" not in world.launchd.verbs(GATEWAY_LABEL)
    assert world.rows("SELECT COUNT(*) FROM reminder") == [(0,)]


def test_token_is_copied_0600(world):
    assert world.run() == 0
    assert world.cfg.token_file.read_text() == TOKEN
    assert world.cfg.token_file.stat().st_mode & 0o777 == 0o600


def test_the_token_is_never_printed_or_journaled(world, capsys):
    world.botapi_rc = [1]
    world.run()
    world.run()
    out = capsys.readouterr()
    places = [out.out, out.err, json.dumps(world.journal()), world.progress.read_text(),
              (world.cfg.data_dir / "move.json").read_text(), json.dumps(world.rows("SELECT * FROM event_log")),
              json.dumps(world.rows("SELECT payload FROM outbound"))]  # fmt: skip
    assert not any("SYNTHETIC" in place for place in places)


def test_topics_are_turned_on_or_waited_for(world, capsys):
    world.topics_after = 3  # setMySettings did not do it: the owner turns topics on in BotFather
    assert world.run() == 0
    assert world.sleeps == 3
    assert "BotFather" in capsys.readouterr().out


def test_topics_never_on_stops_the_move(world):
    world.topics_after = 10_000
    assert world.run() == 1
    assert "topics" not in world.journal()["done"]
    assert world.log[-1] == "set_my_settings"  # the bot never moved


def test_back_restores_the_old_agents_and_leaves_botapi(world, capsys):
    assert world.run() == 0
    old = OldKlepa.open(world.old_root)

    def the_old_klepa_answers(seconds):
        if seconds != cutover.BACK_EVERY:
            return  # the wait for the cloud to take the bot back
        with closing(sqlite3.connect(old.root / "state" / "openclaw.sqlite")) as conn:
            conn.execute("INSERT OR IGNORE INTO delivery_queue_entries(queue_name, id, status, entry_json, "
                         "enqueued_at, updated_at) VALUES ('outbound', 'answer', 'completed', '{}', 2, 2)")  # fmt: skip
            conn.commit()

    world.on_sleep = the_old_klepa_answers
    assert cutover.back(load_config(world.config_path), world.deps) == 0
    assert world.log[-2:] == ["service_uninstall", "botapi_leave"]
    assert world.launchd.verbs(GATEWAY_LABEL)[-2:] == ["enable", "bootstrap"]
    assert GATEWAY_LABEL in world.launchd.loaded
    assert "back_at" in world.journal()
    out = capsys.readouterr().out
    assert "BotFather" in out
    assert "answered" in out


def test_the_report_reaches_the_system_tab_once(world):
    assert world.run() == 0
    assert world.run() == 0  # done already: nothing again
    rows = world.rows("SELECT bot, chat_id, payload FROM outbound WHERE idempotency_key LIKE 'move_report:%'")
    assert [(bot, chat) for bot, chat, _ in rows] == [("service", OWNER)]
    text = json.loads(rows[0][2])["text"]
    assert "job pills" in text
    assert "SECRET" not in text


def test_the_report_carries_what_was_imported(world, capsys):
    """#457: only the Terminal said it, so later nobody could tell whether the import was complete."""
    from pathlib import Path

    from klepa_core import importer, vault

    lost = [vault.Problem(Path("a.pdf"), "unreadable"), vault.Problem(Path("b.pdf"), "unreadable")]
    found = importer.Report(
        originals_new=3, originals_known=40, originals_same=200, notes_new=5, notes_changed=6, notes_same=70,
        problems=lost,
    )  # fmt: skip
    world.deps.import_vault = lambda cfg, root: found
    assert world.run() == 0
    [(payload,)] = world.rows("SELECT payload FROM outbound WHERE idempotency_key LIKE 'move_report:%'")
    line = "Documents: 243, 3 of them new. Notes: 81, 11 of them new or changed. Not imported: 2."
    assert line in json.loads(payload)["text"].splitlines()
    assert "originals 3 new, 240 known; notes 5 new, 6 changed" in capsys.readouterr().out


def test_a_move_begun_by_an_older_version_reports_without_the_counts(world):
    assert world.run() == 0  # this stand's import gives no report
    [(payload,)] = world.rows("SELECT payload FROM outbound WHERE idempotency_key LIKE 'move_report:%'")
    assert "Documents: ?" in json.loads(payload)["text"]


def answers_after_the_wait(world):
    old = OldKlepa.open(world.old_root)

    def answer(seconds):
        if seconds == cutover.BACK_EVERY:
            with closing(sqlite3.connect(old.root / "state" / "openclaw.sqlite")) as conn:
                conn.execute(ANSWER)
                conn.commit()

    world.on_sleep = answer


ANSWER = (
    "INSERT OR IGNORE INTO delivery_queue_entries(queue_name, id, status, entry_json, enqueued_at, updated_at) "
    "VALUES ('outbound', 'answer', 'completed', '{}', 2, 2)"
)


def test_back_after_an_early_failure_restores_the_old_klepa_first(world):
    """Final review C3: --back right after a failure before the token step: leaving the Bot API cannot work yet."""
    world.deps.import_vault = lambda cfg, root: (_ for _ in ()).throw(OSError("disk"))

    def leave(cfg):
        raise AssertionError("the bot never moved: nothing to leave")

    world.deps.botapi_leave = leave
    world.deps.service_uninstall = lambda cfg: (_ for _ in ()).throw(RuntimeError("launchd"))
    assert world.run() == 1
    answers_after_the_wait(world)
    cutover.back(load_config(world.config_path), world.deps)
    assert world.launchd.verbs(GATEWAY_LABEL)[-2:] == ["enable", "bootstrap"]
    assert GATEWAY_LABEL in world.launchd.loaded


def test_back_whose_leave_fails_says_to_run_back_again(world, capsys):
    """Review of #570, I2: botapi leave is refused now, so the advice is --back again, which retries the leave."""
    assert world.run() == 0
    answers_after_the_wait(world)
    world.deps.botapi_leave = lambda cfg: 1
    cutover.back(load_config(world.config_path), world.deps)
    said = capsys.readouterr().out
    assert "to try again:\n" in said
    assert " move --back --config " in said
    assert "botapi leave again" not in said


def test_back_waits_for_the_cloud_before_starting_the_old_klepa(world):
    """Final review I9: Telegram gives the bot back to the cloud 10 minutes after the move onto the own server."""
    assert world.run() == 0
    answers_after_the_wait(world)
    world.launchd.calls.clear()
    cutover.back(load_config(world.config_path), world.deps)
    assert world.slept[0] == botapi_minutes() * 60  # the botapi step finished at NOW, and back runs at NOW
    assert world.launchd.verbs(GATEWAY_LABEL) == ["enable", "bootstrap"]


def botapi_minutes():
    from klepa_core import botapi

    return botapi.CLOUD_BACK_MINUTES


def test_preflight_refuses_a_move_file_of_another_old_klepa(world):
    """Final review I1: a rehearsal's move file never drives a move of the real old Klepa."""
    path = world.cfg.data_dir / "move.json"
    move = json.loads(path.read_text())
    move["old"] = "/elsewhere/.openclaw"
    path.write_text(json.dumps(move))
    assert world.run() == 1
    assert "bootout" not in world.launchd.verbs(GATEWAY_LABEL)


def test_topics_waits_for_botfather_when_set_my_settings_is_refused(world, capsys):
    """Final review I2: setMySettings refused is a known answer; the owner can still turn topics on by hand."""
    world.topics_after = 2

    def refused(root, token, settings):
        raise cutover.MoveError("Telegram's setMySettings failed: HTTPError")

    world.deps.set_my_settings = refused
    assert world.run() == 0
    assert "BotFather" in capsys.readouterr().out


def test_an_unexpected_failure_still_says_how_to_go_on(world, capsys):
    """Final review I3: any exception of a step after the stop says to run again, or --back."""
    world.deps.botapi_use = lambda cfg: (_ for _ in ()).throw(RuntimeError("half done"))
    assert world.run() == 1
    out = capsys.readouterr().out
    assert "RuntimeError" in out
    assert "--back" in out


def test_a_missing_workspace_stops_the_archive(world):
    """Final review I6: an absent folder (a drive not mounted) is not an empty archive."""
    import shutil

    world.deps.import_vault = lambda cfg, root: None
    shutil.rmtree(OldKlepa.open(world.old_root).workspace())
    assert world.run() == 1
    assert "archive" not in world.journal()["done"]


def test_a_long_report_is_sent_in_parts_of_plain_text(world):
    """Final review I7: Telegram takes 4096 characters; left-out items are plain text, not escaped JSON."""
    from klepa_core.watchdog import write_private_json

    path = world.cfg.data_dir / "move.json"
    move = json.loads(path.read_text())
    move["left_out"] = [
        {"source": "MEMORY.md", "what": f"a long note {i} " + "é" * 40, "why": "kept"} for i in range(200)
    ]
    write_private_json(path, move)
    assert world.run() == 0
    texts = [json.loads(p)["text"] for (p,) in world.rows("SELECT payload FROM outbound WHERE bot = 'service'")]
    assert len(texts) > 1
    assert all(len(text) <= 4096 for text in texts)
    assert "\\u" not in "".join(texts)
    assert "MEMORY.md: a long note 0" in texts[0]


def test_preflight_names_the_jobs_the_rules_will_map_again(world, capsys):
    """Final review I10: a hand's work on a changed job is replaced; the owner sees which before the stop."""
    change_job(world.old_root, cron_job("pills", "45 11 * * *", to=OWNER, tz=ZONE, message="SECRET-pills"))
    assert world.run() == 0
    assert "job pills" in capsys.readouterr().out.split("move: stop_old")[0]


def test_the_old_klepa_is_the_one_setup_prepared(world, tmp_path):
    """Final review I1: the CLI moves from where setup --move-from read, not always ~/.openclaw."""
    assert cutover.old_root(world.cfg, world.progress) != world.old_root  # setup's record names none here
    world.progress.write_text(json.dumps({"done": [], "answers": {"move_from": str(world.old_root)}}))
    assert cutover.old_root(world.cfg, world.progress) == world.old_root


def test_preflight_refuses_when_the_gateway_is_not_installed(world):
    """Final review C2: found before the old Klepa stops, not at the login step after it."""
    world.deps.gateway_installed = lambda cfg: False
    assert world.run() == 1
    assert "bootout" not in world.launchd.verbs(GATEWAY_LABEL)


def test_the_owner_signs_in_before_the_old_klepa_stops(world):
    """#406: the family's silent time does not include the sign-in. Two logins of one account coexist (the rehearsal:
    the old Klepa answered a day after the new install signed in)."""
    world.deps.has_model_access = lambda cfg: False
    world.deps.login = lambda cfg: world.log.append(("login", world.launchd.verbs(GATEWAY_LABEL).count("bootout")))
    assert world.run() == 0
    assert ("login", 0) in world.log
    assert cutover.STEPS.index("login") < cutover.STEPS.index("stop_old")


def test_a_failed_sign_in_leaves_the_old_klepa_running(world):
    def refused(cfg):
        raise cutover.MoveError("the device code expired")

    world.deps.has_model_access = lambda cfg: False
    world.deps.login = refused
    assert world.run() == 1
    assert "bootout" not in world.launchd.verbs(GATEWAY_LABEL)


def test_a_sign_in_lost_since_is_done_again_before_the_old_klepa_stops(world):
    """Review of #435, I1/I2: a setup rerun rewrote the config without the model, or the sign-in lapsed, between the
    sign-in and the cut-over; the move signs in again while the old Klepa still answers."""
    signed = [False]

    def login(cfg):
        signed[0] = True
        world.log.append(("login", world.launchd.verbs(GATEWAY_LABEL).count("bootout")))

    world.deps.has_model_access = lambda cfg: signed[0]
    world.deps.login = login
    world.deps.botapi_ready = lambda cfg: False  # preflight refuses after the sign-in
    assert world.run() == 1
    signed[0] = False  # days later: the sign-in lapsed, or setup rewrote the config
    world.deps.botapi_ready = lambda cfg: True
    assert world.run() == 0
    assert world.log.count(("login", 0)) == 2


def test_the_sign_in_waits_for_the_install_to_be_stopped(world):
    """Review of #435, M1: a running install is refused before anything is signed in or written."""
    world.launchd.loaded.add(label(world.cfg.instance, "core"))
    world.deps.has_model_access = lambda cfg: False
    world.deps.login = lambda cfg: world.log.append("login")
    assert world.run() == 1
    assert "login" not in world.log


def test_a_model_lost_to_a_setup_rerun_is_picked_again_without_a_new_sign_in(world):
    """Review of #435, N2: setup recomposes the config without the model; the sign-in itself is still stored."""
    world.deps.login = lambda cfg: world.log.append("login")
    world.deps.botapi_ready = lambda cfg: False
    assert world.run() == 1
    text = world.config_path.read_text()
    world.config_path.write_text(text.replace('model = "openai/gpt-test"', 'provider = "openai"'))  # as setup writes it
    assert load_config(world.config_path).host.model is None
    world.deps.botapi_ready = lambda cfg: True
    assert world.run() == 0
    assert "login" not in world.log
    assert load_config(world.config_path).host.model == "openai/gpt-test"


# ---- #436, #397 ----------------------------------------------------------------------------------------------------
def a_dead_account(world, *, comes_back):
    """OpenClaw still prints the list stored at the sign-in, `available: true`, when its refresh fails short of a
    refused sign-in (review of #445, I2): only the account's own answer counts. A new sign-in brings it back, or not."""
    signed = [False]

    def account(cfg):
        return [("openai/gpt-test", "GPT test")] if signed[0] and comes_back else []

    def login(cfg):
        signed[0] = True
        world.log.append(("login", world.launchd.verbs(GATEWAY_LABEL).count("bootout")))

    world.deps.account_models, world.deps.login = account, login


def test_a_dead_sign_in_found_by_the_preflight_is_signed_in_again_before_the_old_klepa_stops(world):
    """#436: a stored profile is not a working one: the preflight asks the account itself."""
    a_dead_account(world, comes_back=True)
    assert world.run() == 0
    assert world.log.count(("login", 0)) == 1


def test_a_sign_in_that_stays_dead_leaves_the_old_klepa_running(world, capsys):
    a_dead_account(world, comes_back=False)
    assert world.run() == 1
    assert "bootout" not in world.launchd.verbs(GATEWAY_LABEL)
    assert "sign-in" in capsys.readouterr().out


def test_the_model_the_move_picks_is_kept_in_setups_answers(world):
    """#397: setup composes the config again from its answers; the move's model must survive that."""
    assert world.run() == 0
    assert json.loads(world.progress.read_text())["answers"]["model"] == "openai/gpt-test"


def test_a_malformed_model_from_the_old_klepa_is_refused_not_written(world):
    world.deps.models = lambda cfg: [("openai/gpt test", "bad")]  # the old primary is not offered: the first is taken
    assert world.run() == 1
    assert 'model = "openai/gpt-old"' in world.config_path.read_text()


def test_an_agent_launchd_still_tears_down_is_waited_for(world):
    """#397: bootout returns before launchd is done; a moment later the agent is gone."""
    real = world.launchd.__call__
    left = [0]

    def slow(argv):
        if argv[1] == "bootout":
            left[0] = 2  # launchd still lists it twice
        if argv[1] == "print" and left[0]:
            left[0] -= 1
            return subprocess.CompletedProcess(argv, 0, "", "")
        return real(argv)

    world.deps.launchctl = slow
    assert world.run() == 0


def test_a_partial_stop_tells_the_way_back(world, capsys):
    """#397: the old Klepa may be half stopped: the --back hint is said as soon as anything was stopped."""
    real = world.launchd.__call__

    def stuck(argv):
        result = real(argv)
        if argv[1] == "bootout":
            world.launchd.loaded.add(GATEWAY_LABEL)
        return result

    world.deps.launchctl = stuck
    assert world.run() == 1
    assert "move --back" in capsys.readouterr().out


def test_back_when_nothing_was_stopped_leaves_everything_as_it_is(world, capsys):
    """#397: --back after a failure before stop_old: the old Klepa still runs; nothing to undo."""
    world.deps.botapi_ready = lambda cfg: False
    assert world.run() == 1
    world.launchd.calls.clear()
    assert cutover.back(load_config(world.config_path), world.deps) == 0
    assert [call[1] for call in world.launchd.calls] == ["print"]  # only asked whether it runs
    assert "service_uninstall" not in world.log
    assert "still runs" in capsys.readouterr().out


def test_backs_week_warning_counts_from_the_stop(world, capsys):
    """#397: moved_at is the first attempt; the old Klepa knows nothing only since it was stopped."""
    assert world.run() == 0
    journal = world.journal()
    journal["moved_at"] = (NOW - timedelta(days=30)).isoformat()
    (world.cfg.data_dir / "move-journal.json").write_text(json.dumps(journal))
    answers_after_the_wait(world)
    cutover.back(load_config(world.config_path), world.deps)
    assert "days ago" not in capsys.readouterr().out


def test_a_telegram_call_never_says_its_url(monkeypatch):
    """#397: http.client's errors may carry the URL, which holds the token."""
    import http.client

    def boom(request, timeout):
        raise http.client.InvalidURL(f"nonnumeric port: {request.full_url}")

    monkeypatch.setattr(cutover.urllib.request, "urlopen", boom)
    with pytest.raises(cutover.MoveError) as caught:
        cutover._call("https://api.telegram.org", TOKEN, "getMe", None)
    assert TOKEN not in str(caught.value)


# ---- review of #445 ------------------------------------------------------------------------------------------------
def test_an_account_that_answers_on_the_second_ask_needs_no_new_sign_in(world):
    """M1: a list OpenClaw could not read in time is no dead account: asked once more before a sign-in."""
    answers = [[]]
    world.deps.account_models = lambda cfg: answers.pop() if answers else [("openai/gpt-test", "GPT test")]
    world.deps.login = lambda cfg: world.log.append("login")
    assert world.run() == 0
    assert "login" not in world.log


def test_a_model_the_account_no_longer_offers_is_chosen_again_before_the_stop(world):
    """I3: login was done on an earlier run; the account dropped the model since. The start gate would stop the
    gateway with the family already silent."""
    world.deps.login = lambda cfg: world.log.append("login")
    world.deps.account_models = lambda cfg: [("openai/gpt-other", "Other")]
    assert world.run() == 0
    assert "login" not in world.log
    assert load_config(world.config_path).host.model == "openai/gpt-other"
    assert json.loads(world.progress.read_text())["answers"]["model"] == "openai/gpt-other"


def test_a_check_that_raises_and_a_sign_in_that_fails_leave_the_old_klepa_running(world):
    def broken(cfg):
        raise RuntimeError("openclaw's state is busy")

    def login(cfg):
        raise RuntimeError("the device code expired")

    world.deps.account_models, world.deps.login = broken, login
    assert world.run() == 1
    assert "bootout" not in world.launchd.verbs(GATEWAY_LABEL)


def test_an_old_model_of_another_openai_provider_keeps_its_model(world):
    """M10: the old Klepa's openai-codex/<id> is the account's openai/<id>."""
    config = world.old_root / "openclaw.json"
    config.write_text(config.read_text().replace('"openai/gpt-test"', '"openai-codex/gpt-other"'))
    assert world.run() == 0
    assert load_config(world.config_path).host.model == "openai/gpt-other"


def test_unreadable_setup_answers_stop_the_move_with_a_way_on(world, capsys):
    """M4: a hand-spoiled setup.json is named, not a traceback; the old Klepa still runs."""
    world.progress.write_text("{not json")
    assert world.run() == 1
    out = capsys.readouterr().out
    assert "setup's answers" in out
    assert "JSONDecodeError" not in out
    assert "bootout" not in world.launchd.verbs(GATEWAY_LABEL)


def test_back_with_no_stop_in_the_journal_still_starts_an_old_klepa_that_is_down(world, capsys):
    """I1: the journal may be gone or remade by a setup rerun: the old Klepa's own state decides."""
    world.launchd.loaded.discard(GATEWAY_LABEL)
    answers_after_the_wait(world)
    cutover.back(load_config(world.config_path), world.deps)
    assert "bootstrap" in world.launchd.verbs(GATEWAY_LABEL)
    assert "still runs" not in capsys.readouterr().out


@pytest.mark.parametrize(
    ("stopped", "warned"), [(timedelta(days=8), True), ("not a time", False), ("2026-10-01T09:00:00", False)]
)
def test_back_warns_a_week_after_the_stop_and_bears_a_spoiled_time(world, capsys, stopped, warned):
    """M11, M12: the week's warning is said; a spoiled time in the journal must not stop the way back."""
    assert world.run() == 0
    journal = world.journal()
    journal["silent_from"] = (NOW - stopped).isoformat() if isinstance(stopped, timedelta) else stopped
    if not warned:
        journal["botapi_at"] = "not a time either"
    (world.cfg.data_dir / "move-journal.json").write_text(json.dumps(journal))
    answers_after_the_wait(world)
    cutover.back(load_config(world.config_path), world.deps)
    assert ("days ago" in capsys.readouterr().out) is warned
    assert "bootstrap" in world.launchd.verbs(GATEWAY_LABEL)


# ---- #483 -----------------------------------------------------------------------------------------------------------
class SlowLaunchd(Launchd):
    """The real old gateway under load: bootout returns, and launchd drops the agent only some seconds later."""

    def __init__(self, loaded, *, drops_after):
        super().__init__(loaded)
        self.drops_after = drops_after
        self.waited = 0
        self.booted_out = False

    def __call__(self, argv):
        if argv[1] == "bootout":
            self.calls.append(list(argv))
            self.booted_out = True
            return subprocess.CompletedProcess(argv, 0, "", "")
        return super().__call__(argv)

    def tick(self, seconds):
        if self.booted_out:
            self.waited += seconds
            if self.drops_after is not None and self.waited >= self.drops_after:
                self.loaded.discard(GATEWAY_LABEL)


def slow_old_gateway(world, drops_after):
    slow = SlowLaunchd(world.launchd.loaded, drops_after=drops_after)
    world.launchd = world.deps.launchctl = slow
    world.on_sleep = slow.tick


def test_an_old_gateway_slow_to_stop_is_waited_for(world, capsys):
    """#483: the family's old gateway took longer than ten seconds to be torn down; the move waits and says so."""
    slow_old_gateway(world, drops_after=30)
    assert world.run() == 0
    assert "waiting for the old Klepa to stop" in capsys.readouterr().out


def test_an_old_gateway_that_never_stops_still_fails_with_the_advice(world, capsys):
    slow_old_gateway(world, drops_after=None)
    assert world.run() == 1
    out = capsys.readouterr().out
    assert "still loaded: stop it with launchctl bootout" in out
    assert world.launchd.waited >= 60
