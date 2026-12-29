# Writing a module

A module gives Klepa an ability she does not have: another service to ask, an account to read. It is a folder with a small MCP server in it. Klepa runs it in a sandbox of its own for each person who has it, and Core stands between it and the model. How that works inside is in [architecture](architecture.md#modules); this page is for who writes one.

The modules that come with Klepa are complete examples: [`weather`](../core/klepa_core/modules/shipped/weather) asks a public service, [`mail`](../core/klepa_core/modules/shipped/mail) reads a person's own account. Copy one and change it.

```mermaid
flowchart LR
    W[write the folder] --> CH["klepa module check ./my-module<br>starts it once with no network,<br>prints the owner's card"]
    CH -->|refused: the reason names the field| W
    CH --> IN["klepa module install ./my-module"]
    IN --> CARD["a card in the owner's service chat:<br>what it can do and reach, in plain words"]
    CARD -->|Details| ALL["hosts, tools, every word<br>the model is told; the card stays"]
    ALL --> CARD
    CARD -->|Only me, The whole family| ON[installed, for everyone or for the owner]
    CARD -->|No| GONE[nothing is kept]
    ON --> PP["klepa module on / off ID --person WHO"]
    ON --> UP["a new version: install again"]
    UP --> UC["a card that says first what is new"]
    UC -->|Update| ON
    UC -->|Skip this version| LATER["the old one runs on;<br>«About the module» has the way back"]
    LATER --> UC
```

## The files

```
my-module/
  plugin.json                               an Agent Plugins bundle: a JSON object with a name
  mcp.json                                  the one MCP server
  server.py                                 the server, and whatever else it needs
  io.github.pagrom.klepa/klepa-module.toml  what Klepa must know
```

At most 200 files and 5 MiB, plain files and folders only: a link is refused. `.git`, `.DS_Store` and `__pycache__` are passed over. A module can bring Python packages by having their files in its folder; nothing is installed for it.

**`mcp.json`** names one server, over stdin and stdout:

```json
{
  "$schema": "https://agent-plugins.org/schemas/1.0.0/mcp.schema.json",
  "mcpServers": {
    "my-module": {
      "type": "stdio",
      "command": "python3",
      "args": ["${PLUGIN_ROOT}/server.py"]
    }
  }
}
```

- `command` is always `python3`, and it is Core's own Python (3.13), started with `-I -B`: isolated from the user's packages, writing no bytecode.
- `args`, `env` and `cwd` may hold `${PLUGIN_ROOT}`, the module's folder, read only, and `${PLUGIN_DATA}`, the person's own folder for it. `cwd` is inside one of the two. The names in `env` are in capitals, and none begins with `DYLD_`.

**The server** answers `initialize`, `tools/list` and `tools/call`, one JSON-RPC message a line, in UTF-8, at most 1 MiB a line. Only text parts of a result are used. Klepa makes one call at a time, and offers no sampling, prompts, resources or roots: a request of the server's is declined. What it writes on stderr goes nowhere.

## The manifest

```toml
id = "weather"
version = "0.1.1"
klepa = ">=1.1,<2"
kind = "ability"
scope = "personal"
title = "Weather"
author = "Klepa"
hint = "weather: when you tell a forecast, end with: Weather data by Open-Meteo.com"

[network]
hosts = ["api.open-meteo.com:443", "geocoding-api.open-meteo.com:443"]

[[tool]]
name = "forecast"
class = "query"
```

| Field | What it is |
|---|---|
| `id` | 2 to 16 small Latin letters and digits, a letter first. The model sees a tool as `<id>_<tool>` |
| `version` | three numbers, `1.2.3` |
| `klepa` | the versions of this interface the module works with. This one is 1.4; 1.0 had no `[about]`, 1.1 no `several`, `item` and `news`, 1.2 no `told_with`, 1.3 no `[changes]` |
| `kind`, `scope` | `ability` and `personal`; other values are for later |
| `title`, `author` | for the owner's card, one line each, 60 and 80 characters |
| `[about.en]` | what a person reads of it, see [the card](#the-card) |
| `hint` | one line of at most 300 characters that Klepa is told with the tools: what to know when using them |
| `[network] hosts` | the public names and ports it may reach, and no other. Left out: no network at all. Klepa's own hosts (Telegram, the model, search) are refused |
| `[[tool]]` | 1 to 20 tools, by the names the server lists. One the server lists and the manifest does not is never shown |
| `class` | `read`: it reads the person's own account. `query`: what is asked goes to a third party |
| `item` | of a tool: the argument that takes an id from `items`; see [several accounts](#several-accounts) |
| `news` | of one tool: `true` when it says [what is new](#what-is-new) |
| `told_with` | of a tool: another tool, with whose answers Klepa is told of this one; see [the prompt is small](#the-prompt-is-small) |
| `[connect]` | what it needs of the person's account; see [below](#an-account-of-the-persons) |
| `[needs]` | other modules it works with; see [below](#a-module-that-needs-another) |
| `[changes]` | what each version brought; see [what is new in a version](#what-is-new-in-a-version) |

A key this page does not name is refused, so a misspelt one is found at once.

### The prompt is small

All that a person's modules say of themselves stands in each of their messages to the model, and there is little room: when it is used up, the owner cannot turn another module on. So say little, and what is only of use after another tool has answered, say then:

```toml
[[tool]]
name = "file"
class = "read"
told_with = "read"
```

Klepa then hears of `file` with each answer of `read`, above your text and as Core's words, and of nothing before that. Hint at it in your `hint`, or she tells a person that it cannot be done. The tool it names must be one that is in the prompt itself, and all such tools of a module take at most 1,200 characters. The owner's card shows them like the others.

### The two classes

A `query` tool's arguments leave the Mac for somebody else's server, so Core holds them to the rules of a [web search](architecture.md#web-search): no family member's stand-in, last name or username, no e-mail address, no number of 7 digits or more, and at most 200 characters in all fields together. The arguments are kept for 30 days, as a search's words are.

A `read` tool's arguments are not looked at that way and not kept. Say `read` only for the person's own account: the owner's card says which it is.

### The card

The owner decides by a card that a person understands at once. Everything technical is behind its button "Details", which decides nothing: the card stays.

```toml
[about.en]
title = "Weather"
ask = "🌦 Weather: may Klepa look up the forecast?"
does = "She can tell what the weather will be in a place you name."
does_not = "The forecast service is told the place, and no names."
next = "“What will the weather be tomorrow in Paris?”"
```

One table for each language, `en` among them; all five texts, one line each, at most 200 characters (the title 60). A module that links an account may add `accounts`: which ones will do. The table may be left out.

Whose words the owner sees depends on whose module it is, and Core tells that by the files, not by a name:

| | A module that comes with Klepa | Any other |
|---|---|---|
| The question | its `ask` | "A stranger's module", with the author's name and the folder |
| What it does | `does`, `does_not`, `accounts` | `does`, quoted as the author's |
| What it can reach | in Details | on the card, from the manifest, in Core's words |
| After the press | its `next` | Core's own next step |

So `does_not` is never shown of your module: Core cannot check it.

### What is new in a version

An update has a card of its own, and what the owner wants to know first is what they get. Say it in one sentence for each version, for a person and not for a programmer:

```toml
klepa = ">=1.4,<2"

[changes."0.2.0"]
en = "It tells the wind too."
ru = "…"

[changes."0.1.0"]
en = "It tells the weather of a place."
```

- `en` must be there, other languages may. Keep the sentences of the old versions: the card shows every version between the installed one and the new one, and marks those that were skipped.
- When there is a table, the version of the module itself must be in it, and none above it. At most 100 versions.
- A sentence is one line of at most 200 characters (an emoji counts as two or more), with plain single spaces and no double quotation marks, also not made of two single ones. It has nothing that Telegram makes tappable: no link, address or name with a dot (`example.org`), no `@name`, `#tag` or `/command`, no number of seven digits or more, so no date as `2026-12-28` either.
- Without a table the card says that the author did not say what changed. When versions are missing it says that there are gaps.

What the owner sees:

```mermaid
flowchart TD
    C["the card: 0.1.0 → 0.3.0<br>What is new, as the author puts it: at most 5 versions<br>What changes in what it may do: Core's own lines"]
    C -->|Update| U["the same message: updated to 0.3.0, what is new"]
    C -->|Skip this version| S["the same message: 0.3.0 is skipped, 0.1.0 stays"]
    C -->|About the module| A
    U -->|About the module| A["what it does, its hosts and tools,<br>every word Klepa is told of it"]
    S -->|About the module| A
    A -->|"Update to 0.3.0, when it was passed over"| C
    A -->|All changes| L["the whole log, 10 versions a page"]
```

Your sentences stand in quotation marks. Core says apart from them, always, what it sees itself against the installed version: other hosts, other tools, another account, other words for the model, or "nothing new". Those lines are never cut; when there is little room, sentences of yours go to the log. A version that was skipped is not offered again by itself. "About the module" brings its card back, and the next version is compared with what is installed, not with what was skipped.

### Descriptions and schemas

All of a person's modules share the room Klepa's instruction has, so each tool is told to the model as one line:

```
weather_forecast(place: text, days?: number): Weather by day. place: a town, …
```

- The tool's `description` is the only text the model reads of it, so say there what the fields mean: at most 160 characters go through.
- `inputSchema` is one object of at most 10 named fields. A field is a `string` (it may have an `enum` of up to 20 short choices), an `integer`, a `boolean`, or an `array` of one of these. `required` works; objects inside, `oneOf`, patterns and limits do not.
- Core checks every call against the schema. What the schema cannot say (days from 1 to 7) the server checks itself, and answers with `isError` and a sentence the model can act on.

The owner approves these words with the files. When the server later lists other ones, Core does not run it, and tells the owner.

### An account of the person's

```toml
[connect]
method = "secret"
check = "check"

[[connect.fields]]
name = "address"
kind = "text"
pattern = "[a-z0-9.]{1,64}@[a-z0-9.-]{4,40}"
ends = ["@example.org"]
help = "the person's address at Example"

[[connect.fields]]
name = "app_password"
kind = "secret"
pattern = "[A-Za-z]{4}[ -]?[A-Za-z]{4}[ -]?[A-Za-z]{4}[ -]?[A-Za-z]{4}"
help = { en = "an app password, 16 letters. Example: example.org/apppasswords", ru = "…" }
```

Klepa then offers `<id>_link` and `<id>_unlink` with your tools, and your tools only once the account is linked. The model asks for the `text` fields; the one `secret` the person sends as a message of its own, which Core takes, deletes and keeps ([how](architecture.md#linking-an-account)).

| Field | What it is |
|---|---|
| `check` | a tool of your server that is no `[[tool]]`. Core calls it with no arguments when something was linked |
| `pattern` | what the whole value looks like: ASCII, with no group, anchor, `+`, `*` or open repeat. A message that fits is the secret, so make it as narrow as it is. But a phone makes the first letter a capital, and people put spaces and hyphens where the service has none: let them pass, and bring the value to its plain form in your server |
| `ends` | of a `text`: it must end in one of these, 1 to 30, in any case |
| `help` | what to send and where to get it, at most 200 characters: a text, or one for each language with `en` among them. The person reads it |

What becomes of a message in that chat while the secret is waited for:

```mermaid
flowchart TD
    M[a message of the person's] --> F{a picture or a file?}
    F -->|yes| FN["Klepa does not open it: no model, no copy, no fact.<br>She says that the password is needed as text"]
    F -->|"no, or a voice note"| C{a cancel word?}
    C -->|yes| STOP[the wait is over]
    C -->|no| S{the secret?}
    S -->|yes| TRY["out of the chat, kept, tried by your check"]
    TRY -->|works| OK[linked]
    TRY -->|refused| WAIT
    S -->|"nearly: a letter short, a digit, words around it"| WRONG["out of the chat, not used.<br>Klepa says that it does not fit, and for a mailbox what was wrong,<br>never repeating it"]
    WRONG --> WAIT[the wait goes on]
    FN --> WAIT
    S -->|"no: a question, any other words"| MODEL["to the model, which knows where the linking stands:<br>that Klepa waits, how many were refused and why, the next step"]
    MODEL --> WAIT
```

A secret that fits your `pattern` is taken from under a picture too, as its caption; so are the 16 letters of a mailbox, but no other password of one. Its formatting (bold, code) is no part of it. The model is told of all this in its instruction, next to your module's lines, until the account is linked or the linking is a day old.

Your server gets the values in its environment, `KLEPA_` and the field's name in capitals (`KLEPA_ADDRESS`, `KLEPA_APP_PASSWORD`). It is also started without them, to list its tools: read them at the call. Core hands them over the process's stdin and puts them into `os.environ` before your file runs, so no other program sees them in the list of processes. For that, `args` in `mcp.json` must begin with your server's file, not with an option of Python's; a bundle with one is refused. Do not start another program with them in its arguments. When the service does not accept them, answer with `isError` and

```json
"structuredContent": {"link": "refused"}
```

and Core deletes what it kept and tells the person. Say that only of a refused sign-in: a service that does not answer is an ordinary error. When the person unlinks, Klepa reminds them to delete the secret at the service too, with the words of its `help`.

**What may stay of a secret, on this Mac only.** Klepa deletes the message and keeps the secret in one file, for your server. Copies of the words can outlast that for a while, in files only the owner of the Mac can read:

- in the queue file of the family's own Telegram server (`botapi/tqueue.binlog`), until enough later messages came, or until that server starts again, as it does in each update of Klepa;
- in the unused parts of OpenClaw's database until they are written over, and so in the copy of OpenClaw's state that an update takes when it brings a new OpenClaw (the last two copies are kept).

So a secret that was wrong, or is not used any more, is best deleted at the service: then what is left opens nothing. [More on both](architecture.md#linking-an-account).

#### Several accounts

With `several = true` in `[connect]` a person may link up to five. Your server need not know: each account has a process of its own, with its own `KLEPA_...` and `${PLUGIN_DATA}`, and Core asks them all at once and puts their answers under one another.

```toml
[[tool]]
name = "read"
class = "read"
item = "id"
```

- `item` names the argument of a tool that takes an id you gave in `items`. It must be a string. Core adds the account's number to each id that begins a line of your text, and takes it off before your server gets it back.
- The `${PLUGIN_DATA}` of a further account lives only as long as its link.
- Every other tool gets an argument `account` from Core when there are several, which your server never sees. So no argument of yours may be called that.

#### What is new

One tool may have `news = true`. It takes a boolean argument `new`, and with it answers with what came since the person was last told. Core keeps up to where that was, and gives it with each call in `_meta`:

```json
{"klepa": {"after": "77.340", "asked_at": "2026-12-27T08:10:00+00:00", "room": 2400}}
```

`after` is an id of yours and `asked_at` when the person was told; both are missing the first time: then give the last 24 hours. `room` is how many characters of your text will pass, so that you leave out whole things and are not cut. Only a module with `several = true` gets any of this. Answer in `structuredContent` with

```json
{"items": ["77.352", "77.351"], "new": 7, "newest": "77.352", "newsletters": 2}
```

`new` is how many there are, shown or not. `newest` is the last one this very look found, or `after` when it found none: from there the next look counts. `newsletters` may be left out. Core writes the line "New since Saturday 19:40: 7." itself.

If the tool also takes `from` (an address) and `count`, Core can ask it for itself whether an address has written before: a message Klepa begins about a letter then says that it is from a new one. Nothing else is done with that answer. Without them she does not say it.

#### A mailbox, at whatever server it is

```toml
[connect]
method = "secret"
server = "imap"
check = "check"

[[connect.fields]]
name = "address"
kind = "text"
pattern = "[a-zA-Z0-9._+-]{1,64}@[a-zA-Z0-9.-]{4,100}"
help = "the address of the person's mailbox"

[[connect.fields]]
name = "app_password"
kind = "secret"
help = "a password for mail"
```

With `server = "imap"` Core finds the mail server of the `address`, asks the person whether to sign in there, and tells them how to get a password ([how](architecture.md#the-server-of-a-mailbox)). So your module needs no list of services.

- It goes with **no `[network] hosts`**: the module reaches the one server the person said yes to, on port 993, and nothing else. Another person's process reaches another.
- It has one `text` field, `address`. The `secret` has no `pattern`, as each service has passwords of its own form.
- App passwords of 16 letters (Gmail, Yandex, iCloud) come to your server in the service's plain form: lower case, with no spaces, and at iCloud with its hyphens. The person may send them in any case, with any spaces or hyphens. A password of any other service comes as it was typed.
- Your server also gets `KLEPA_SERVER` (`imap.example.org:993`, the key in `KLEPA_FORWARD` too) and `KLEPA_LOGIN`, the name to sign in by, which is not always the address. No field may be called `server` or `login`.
- TLS from the first byte. Check the certificate for the server's name, as Core did before it asked: Core cannot see whether you do, and the owner's card says so.
- In `check` say `refused` for any `NO` to the sign-in. Elsewhere only when the server surely means the password, as `[AUTHENTICATIONFAILED]`: it deletes the link.

**What can still reach the model.** Where a service does not say what its passwords look like, Core takes any single word of 8 to 64 visible ASCII characters (from 6 with a letter and a digit) that comes after the person's Yes. It cannot know as a password one with spaces or letters outside ASCII, one that starts with `/`, one longer than 64, one within a sentence, or one without a digit that comes before the Yes or after the half hour. Such a message goes to Klepa as any other; the person can delete it and make another password.

### A module that needs another

```toml
[needs]
mail = ">=0.1,<1"
```

At most 5, each with the first version that will do and, after `,<`, the first that will not.

- **Installing** brings what is missing: from the modules that come with Klepa, else from a folder of that name beside yours. The owner gets a card for each and one set of buttons for all of them; either all are installed or none.
- **For a person** it is the same: turning yours on turns on what it needs. A needed module cannot be turned off or removed while yours is there.
- **What it does not give:** your module cannot call the other, and gets none of its data, secrets or hosts. Klepa uses both and puts together what they return.

Modules that need each other, a module nobody has, and versions that cannot be met together are refused, with their names.

## What the sandbox allows

| | |
|---|---|
| Read | its own folder, `${PLUGIN_DATA}`, Python and macOS's libraries. Nothing of the family's, of Klepa's or of anyone's home |
| Write | `${PLUGIN_DATA}` only (`HOME` and `TMPDIR` are in it); no extended attributes |
| Network | the hosts of the manifest (or the mail server the person said yes to), through Core's proxy: `HTTPS_PROXY` and `HTTP_PROXY` are set, and `urllib` uses them by itself. A connection past the proxy is refused; so is a listed name that leads to a private address |
| Other protocols | `KLEPA_FORWARD` is a JSON object from each of these hosts whose port is not 443 to a port of 127.0.0.1 that leads there and nowhere else: `{"imap.example.org:993": 51234}`. At most 4 connections at once to each. Do TLS yourself, with the host's real name |
| Programs | none: it cannot start another process |

Two things it can still learn: that a path exists, with its size and times, and the numbers of the processes that run, but nothing about them.

## Limits

| | |
|---|---|
| Start | 5 seconds, `tools/list` included |
| One call | 20 seconds, the start and the wait for the person's other calls included; then the process is ended |
| One result | 12,000 characters reach the model; the rest is cut, and the model is told so |
| One answer of Klepa's | 45,000 bytes of outside text, all modules and searches together |
| Idle | after 5 minutes the process is ended; keep what must last in `${PLUGIN_DATA}` |
| Memory | 512 MB, then it is ended |
| `${PLUGIN_DATA}` | 100 MB and 10,000 files, then it is **emptied** and the owner told. One file at most 100 MB, 256 open at once |

A result goes to the model once, in the turn that asked. It is stored nowhere, so in the next message the model calls again: give each result all it takes to be understood, and let long ones be asked for in parts. To let the person say "the second one" later, give `structuredContent` a list `items` of up to 20 names of the form `77.9` (digits, a dot, digits): these stay in the session.

For Core alone a result may also name each thing it returned and the address that thing is from:

```json
{"things": [{"id": "77.9", "from": "office@example.org"}, {"id": "77.8"}]}
```

`id` has the form of `items`; `from` may be left out, and counts only as an address of 254 characters at most. The model never sees this list. Core keeps the id, the address and the time for 30 days, and only of a person for whom Klepa [looks around by herself](architecture.md#the-rounds): so she knows what was read already, and how far her last look came. Leave out what your text does not show; what Core had to cut counts as not shown.

In such a look Klepa calls your `read` and `query` tools herself, with no person's message behind it, so say in the manifest what each really is: a `query` tool's arguments go to somebody outside. She may then ask you only with the words Core let through, and in one look at most ten times.

## Checking it

```bash
klepa module check ./my-module --config PATH
```

starts the module once with no network, prints the card the owner would get with its Details and the log of changes, and leaves nothing behind. When something is wrong it names the field.

The sandbox opens the folder of Core's own Python, which is uv's standalone build in every install. In a source checkout on Homebrew's Python a module may not start: that one keeps its libraries elsewhere.

## Before you give it to others

- Whoever installs it trusts you: the hosts it lists get what it sends, and one address may serve many accounts. Ask for the fewest hosts.
- What it returns goes to the model's provider, as all that Klepa reads.
- Look at the terms of the service you ask, and name it in the answer when they want that, as the weather module does.

## A module that comes with Klepa

This is for who changes one in `core/klepa_core/modules/shipped/`. The modules that are installed already are copies, so after an upgrade of Klepa Core offers the owner the new version by itself, with the update card ([how](architecture.md#modules)).

1. Raise `version` in the manifest, and in the server when it tells its version too.
2. Say in `[changes]` what the version brings, in every language Klepa has. A test fails for a version or a language without its sentence.
3. Add the new hash of the files, with the version, to `core/klepa_core/modules/released.py`. A test fails until it is there.
4. Leave the hashes of released versions in that file: by them Core knows an installed module as Klepa's own.
