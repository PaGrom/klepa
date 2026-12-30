"""A look of the rounds in the tests (#638): the invented family of `rounds_home`, fake modules, and a run that calls
its tools as the plugin would, each call with the number of the model's step."""

import asyncio
import inspect
import json

import pytest

from helpers import HOST_KEY, host_peers, reader_of
from hub_stand import Stand
from klepa_core.buttons import button_id
from klepa_core.events import EventLog
from klepa_core.gatekeeper.outbox import Outbox
from klepa_core.host.queue import HostQueue
from klepa_core.host.reader import Reader
from klepa_core.host.round_tools import ROUND_TOOLS
from klepa_core.host.tools import ToolBox, ToolRefused, signature
from klepa_core.host.turns import TurnRegistry
from klepa_core.host.websearch import WebSearches
from klepa_core.rounds.box import Box, known_addresses, known_people
from klepa_core.rounds.clean import Clean
from klepa_core.rounds.forget import Forgotten
from klepa_core.rounds.look import Look
from klepa_core.rounds.mark import Marks
from klepa_core.rounds.mine import Mine
from klepa_core.rounds.new import New
from klepa_core.rounds.people import People
from klepa_core.rounds.pick import Picking
from klepa_core.rounds.picture import Pictures
from klepa_core.rounds.send import Sending
from klepa_core.rounds.steps import Steps
from klepa_core.rounds.when import When
from rounds_home import CHATS, NAMES, ZONE, Home
from test_reader import Alerts, Gate, Resets
from test_tools import KEY


class Looking(Home):
    def __init__(self, core_db, tmp_path):
        super().__init__(core_db, tmp_path)
        self.events, self.tmp_path = EventLog(self.conn), tmp_path
        self.people = {"Quaxley"}  # the members' last names, as Telegram gives them; None: not read yet
        self.box = ToolBox(self.conn, KEY, {chat: who for who, chat in CHATS.items()}, NAMES,
                           incoming_dir=self.cfg.incoming_dir, clock=self.clock)  # fmt: skip
        self.box.readers = {reader_of(f"personal:{who}"): f"personal:{who}" for who in CHATS}
        self.box.tools |= {tool.name: tool for tool in ROUND_TOOLS}
        self.box.knowledge, self.box.days = self.knowledge, self.days
        self.modules = Stand(self.conn, tmp_path / "demo")
        self.hub = self.modules.hub
        self.queue = HostQueue(self.conn, self.journal, self.cfg.members_by_telegram_id(), host_peers(HOST_KEY),
                               clock=self.clock)  # fmt: skip
        self.turns = TurnRegistry(self.conn, self.queue, clock=self.clock)
        self.searches = WebSearches(self.conn, self.events, zone=ZONE, month=1000, clock=self.clock)
        self.pictures = Pictures(self.own, self.days, self.week, ZONE, town="Potsdam", clock=self.clock)
        self.when = When(self.own, self.days, ZONE, self.limit, self.events, clock=self.clock)
        self.pick = Picking(self.pictures, self.when.words, self.events, clock=self.clock)
        self.marks = Marks(self.conn, self.known, self.modules.store.run_bytes, clock=self.clock,
                           addresses=lambda person: known_addresses(self.own, person))  # fmt: skip
        self.strangers = set()  # the runs that read a stranger's words
        self.launched, self.deleted, self.paused, self.up = [], [], False, True
        self.clean = Clean(
            self.conn, self.marks, self.pictures, self.queue, self.launch_clean, self.delete_clean, self.tidy,
            lambda: self.up, self.events, paused=lambda: self.paused, boot=lambda: "boot", clock=self.clock,
        )  # fmt: skip
        self.news = New(self.conn, self.hub, ZONE, clock=self.clock)
        self.look = Look(self.pick, Box(self.box, self.pictures, self.marks), self.news, self.clean, self.events,
                         searches=self.searches, searchers={"owner"}, wake=self.woken)  # fmt: skip
        self.sending = self.look.sending = Sending(
            self.conn, Outbox(self.conn, None, self.events), self.cfg.locale, CHATS, ZONE, self.cfg.quiet_hours,
            self.look.still, self.look.town, self.knowledge, self.events, clock=self.clock,
        )  # fmt: skip
        self.look.join(self.hub, self.news)
        self.outbox = self.sending.outbox
        self.of = People(self.conn, self.outbox, self.cfg.locale, CHATS, NAMES, "owner", ZONE, self.cfg.quiet_hours,
                         self.events, sees=self.look.sees, clock=self.clock)  # fmt: skip
        self.forgotten = self.box.finds = Forgotten(self.conn, self.look.still, self.events, clock=self.clock)
        self.mine = Mine(self.of, self.look, self.wrote, self.strangers.__contains__, self.forgotten.sweep)
        self.steps = Steps(self.pick, self.when, self.look)
        self.reader = Reader(self.conn, self.queue, Gate(), Resets(), self.launch, self.events, alerts=Alerts(),
                             clock=self.clock)  # fmt: skip
        self.reader.steps = self.box.steps = self.steps
        self.queue.step_text = self.steps.text
        self.turns.is_round, self.turns.is_clean = self.steps.is_step, self.steps.is_clean
        self.launches, self.calls, self.number_of, self.wakes = [], 0, 0, 0
        self.conn.execute("INSERT INTO round_pref(person_id, on_since) VALUES ('owner', 1)")

    def woken(self):
        self.wakes += 1

    async def limit(self):
        return 10.0

    def known(self, person):
        return None if self.people is None else known_people(self.own, person, {*NAMES.values(), *self.people})

    async def launch(self, message):
        self.launches.append((self.turns.job_session(message), self.queue.background_text(message)))
        return True

    # ---- the clean step's lane ---------------------------------------------------------------------------------------
    async def launch_clean(self, message, seconds):
        self.launched.append((message, self.queue.background_text(message)))
        self.register(message)
        return True

    async def delete_clean(self, key):
        self.deleted.append(key)
        return True

    async def tidy(self, is_own):
        return [], True

    # ---- a look ------------------------------------------------------------------------------------------------------
    def register(self, message, person="owner"):
        peer = reader_of(f"personal:{person}")
        self.conn.execute(
            "INSERT OR IGNORE INTO host_run(run_id, boot_id, chat_id, sender_id, prompt_built_at, host_message_id, "
            "registered_at, expires_at) VALUES (?, 'boot', ?, ?, ?, ?, ?, ?)",
            (f"job-{message}", peer, peer, self.now[0], message, self.now[0], self.now[0] + 600),
        )

    def settled(self, person="owner"):
        """The step that knows where they are has read their lines as they are now, and says what it said before."""
        places = self.pictures.places
        places._known[person] = (places._digest(places._sources(person)), places._known.get(person, ("", ()))[1])

    async def begin(self, person="owner", *, slot=None, settled=True):
        """A look of theirs that is on: its picture. Nothing is picked before it."""
        if settled:
            self.settled(person)
        self.number_of += 1
        self.conn.execute(
            "INSERT INTO round(person_id, slot, state, near_sha, queued_at) VALUES (?, ?, 'queued', 'none', ?)",
            (person, slot or str(self.number_of), self.now[0]),
        )
        for _ in range(20):
            await self.reader.step()
            if self.reader.current is not None and self.reader.current.kind == "look":
                break
            if self.reader.current is not None:  # a paper's extraction, which goes before
                self.reader.on_reply(self.reader.current.message_id, True, None)
            await asyncio.sleep(0.01)
        current = self.reader.current
        assert current.kind == "look"
        self.person, self.message, self.run = person, current.message_id, f"job-{current.message_id}"
        self.round = current.reading_id
        self.register(self.message, person)
        self.told = self.steps.told(self.message, self.run)
        return self.launches[-1][1]

    async def step(self):
        await self.reader.step()
        for _ in range(20):
            if self.reader.current is not None:
                break
            await asyncio.sleep(0.01)
            await self.reader.step()
        return self.reader.current

    async def placed(self, lines, person="owner", *, ok=True, whole=True):
        """A look of theirs is queued, and the step that knows where they are answers; what that step was shown, or None
        when it was not needed. `whole`: the rest of that look goes by too, and it finds nothing."""
        self.now[0] += 60  # after what they just wrote
        self.number_of += 1
        self.conn.execute(
            "INSERT INTO round(person_id, slot, state, queued_at) VALUES (?, ?, 'queued', ?)",
            (person, f"w{self.number_of}", self.now[0]),
        )
        current, shown = await self.step(), None
        if current.kind == "places":
            shown = self.launches[-1][1]
            self.register(current.message_id, person)
            if lines is not None:
                await self.call("places", None, run=f"job-{current.message_id}", lines=lines)
            self.reader.on_reply(current.message_id, ok, None)
            current = await self.step()
        while whole and current is not None:
            self.reader.on_reply(current.message_id, True, None)
            await self.reader.step()
            current = self.reader.current
        return shown

    async def end(self, ok=True, *, leave=True):
        """The run is over; she left nothing, unless she had said how it ends."""
        if ok and leave and self.row()["ending"] is None:
            await self.call("leave", why="nothing new")
        self.reader.on_reply(self.message, ok, None)
        await self.reader.step()

    def again(self):
        """The host builds the run's prompt once more: an attempt that was cut."""
        self.told = self.steps.told(self.message, self.run)

    async def call(self, name, step=1, /, *, run=None, **params):
        """One call of the look's run, or of another."""
        self.calls += 1
        run, call = run or self.run, f"call_{self.calls}"
        stamp = {"run_id": run, "tool_call_id": call,
                 "sig": signature(KEY, run, call, name, params, step=step)}  # fmt: skip
        found = self.box.call(name, params | {"_klepa": stamp | ({} if step is None else {"step": step})})
        return await found if inspect.isawaitable(found) else found

    async def refused(self, name, step=1, /, **params):
        with pytest.raises(ToolRefused) as refusal:
            await self.call(name, step, **params)
        return str(refusal.value)

    async def ask(self, words, step=1, *, call=None):
        """A search of the web, as the plugin asks Core for it: None when it leaves, else what the model reads."""
        self.calls += 1
        return self.steps.search(self.message, self.run, call or f"call_{self.calls}", words, step)

    async def demo(self, place="the harbour", step=1, tool="demo_look"):
        return await self.call("module", step, tool=tool, args=f'{{"place": "{place}"}}')

    # ---- what is theirs to set -------------------------------------------------------------------------------------
    def wrote(self, person, chat, row_id):
        """What they surely wrote themselves in that message."""
        row = self.conn.execute("SELECT message_id FROM host_message WHERE id = ?", (row_id,)).fetchone()
        return None if row is None else self.messages.text(chat, row[0], chat, strict=True)

    async def asks(self, does, value=None, person="owner", *, says="Please do so", run="turn", chat=None):
        """Their turn calls the one tool, after this message of theirs."""
        number = self.says(says, person)
        row = self.conn.execute("SELECT id FROM host_message WHERE message_id = ?", (number,)).fetchone()[0]
        args = {"does": does} | ({} if value is None else {"value": value})
        return (await self.mine.ask(person, chat or CHATS[person], row, f"{run}@1.0", args)).text

    def texts(self, kind):
        """What went out under keys of this kind, the newest last: the text and the labels of its buttons."""
        rows = self.conn.execute(
            "SELECT payload FROM outbound WHERE idempotency_key LIKE ? ORDER BY id", (f"{kind}:%",)
        )
        found = []
        for (payload,) in rows:
            payload = json.loads(payload)
            lines = (payload.get("reply_markup") or {}).get("inline_keyboard", [])
            found.append((payload.get("text"), [button["text"] for line in lines for button in line]))
        return found

    def arrive(self):
        """Telegram has whatever was sent."""
        self.conn.execute("UPDATE outbound SET state = 'CONFIRMED', telegram_message_id = 9000 + id "
                          "WHERE telegram_message_id IS NULL AND state = 'PENDING'")  # fmt: skip

    def press(self, label, person="owner"):
        """The newest button with that label, by this person; what Core made of it."""
        self.arrive()
        for row in self.conn.execute(
            "SELECT payload FROM outbound WHERE payload LIKE '%inline_keyboard%' ORDER BY id DESC"
        ).fetchall():
            for line in json.loads(row[0])["reply_markup"]["inline_keyboard"]:
                for button in line:
                    if button["text"] == label and "callback_data" in button:
                        its = button_id(button["callback_data"])
                        action = self.conn.execute("SELECT * FROM button_action WHERE id = ?", (its,)).fetchone()
                        if action["used_at"] is not None:
                            return False
                        find = action["action"].startswith("find:")
                        return (self.sending.buttons if find else self.of).pressed(action, person)
        raise AssertionError(f"no button {label}")

    # ---- what is written ---------------------------------------------------------------------------------------------
    def row(self):
        return self.conn.execute("SELECT * FROM round WHERE id = ?", (self.round,)).fetchone()

    @property
    def marked(self):
        return self.row()["marked_at"] is not None

    def questions(self):
        sql = "SELECT tool, words, state, why FROM round_question WHERE round_id = ? ORDER BY id"
        return [tuple(one) for one in self.conn.execute(sql, (self.round,))]


@pytest.fixture
def looking(core_db, tmp_path):
    return Looking(core_db, tmp_path)
