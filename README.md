# Klepa

[![CI](https://github.com/PaGrom/klepa/actions/workflows/ci.yml/badge.svg)](https://github.com/PaGrom/klepa/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

Klepa is a family's assistant in Telegram. You send her what life brings: a photo of a letter, a ticket, a voice message on the way home. She keeps it, understands it, and reminds you when it matters. Everybody in the family writes to the same bot, each in a chat of their own.

She runs on a Mac at your home, and the papers and everything she remembers are stored there. To understand what you write she uses the Claude or ChatGPT plan you already have, so what she reads goes to that company too. [What stays at home, and what does not](#what-stays-at-home-and-what-does-not) says exactly what.

A made-up family. Klepa runs on Nora's Mac, so the household's bills remind her:

> **Nora:** 📷 *(a photo of a letter)*
>
> **Klepa:** That's the heating bill for December: 84 euros, to be paid by 12 January.
>
> *a few minutes later*
>
> **Klepa:** Added the bill for the heating, December. I'll remind you two days before, and then every morning until it's paid. `Not needed`
>
> **Felix:** 🎤 *"Where is the warranty for the washing machine? And remind me on Saturday to pick up Nora's present, only me."*
>
> **Klepa:** 📎 *washing-machine.pdf*<br>
> Here it is, the warranty runs until 4 March 2028. I'll remind you on Saturday about the present. Nora won't see it.
>
> *10 January, nine in the morning*
>
> **Klepa:** Nora, the heating for December is due in two days. `✅ Already paid`

## What she does

**Papers.** Send photos, scans, PDFs, Word files or spreadsheets. She reads them and finds them again by what they say, not only by their name. Photos of a long letter become one PDF with the pages in order. Every original is kept, and a copy goes into an ordinary folder on your Mac.

**Reminders.** Say it in your own words: once, every Monday, five times a day for a week, for you or for others in the family. Something that has to be done can remind you until you say it is done. When a paper has a date that matters, she notes it by herself and tells you.

**Bills.** A bill you send is kept with its sum and its day. She reminds you two days before, on the day, and every morning after that until it is paid. A bill of the household reminds the owner, the one who runs the Mac; one you keep just for yourself reminds you. Send the receipt and she closes it. She never pays anything.

**The week and the month.** On Monday morning, and on the first of the month, she writes a few sentences: what matters, who is visiting, what kind of week it will be. When there is nothing to say, she does not write.

**Memory.** Tell her the size of the children's shoes or where the spare key is, and anyone in the family can ask later. Say "just for me" and it stays between you and her. That works for papers too. Ask her to forget a thing, and she no longer knows it or tells it. She learns how each of you likes to be answered.

**Voice.** Speak instead of typing. Speech is turned into text on your Mac, and the recording is deleted after 30 days, while its text stays.

**The same way next time.** Show her once how you do something ("name the invoices like this and send them to Felix"), and next time she offers to do it so. A way for the whole family is approved by the owner first.

She answers in the language you write in. The fixed texts, such as buttons and alerts, come in English, Russian, Serbian and Ukrainian.

### Off until you turn it on

The owner turns these on, for each person apart:

| | What it adds |
|---|---|
| **Mail** | She searches and reads your mailbox when you ask: "has the ticket come?" She can keep a paper out of it. She only reads, and never sends or deletes. Most mailboxes work with an app password, Gmail, Yandex and iCloud among them; Outlook, Proton and a Gmail of a work or school do not. |
| **Links** | Send a link, and she looks at the page and says what is behind it. |
| **Web search** | Opening hours, prices, news. It needs a key of your own from Brave Search, which you can send her in the service chat. |
| **Weather** | The forecast for a place you name. |
| **Notes of the day** | She keeps up to four of your own sentences of each day, so that she still knows them later. Tell the person when you turn this on: she does so herself only if you [set it](docs/configuration.md#reader). |

Reading files and voice messages is a step of the setup. Skip it, and she keeps what you send without reading it.

### What she cannot do yet

- She writes first only for reminders, bills, summaries and what she found in a paper of yours.
- She cannot delete a stored paper, rename its file, or move it from the family to one person. So say "just for me" when you send it.
- She talks in private chats only, not in groups.
- She does not write to other people for you. Within the family she can: "let Felix know that I have the tickets" reaches him at once. She can also pass on a reminder, or a paper in a way you taught her.

## What stays at home, and what does not

**On your Mac:** every original, the texts read out of them, reminders, bills and all that Klepa remembers. There is no Klepa server and no telemetry, and nobody but you runs her.

**What others see:**

| Who | What they get |
|---|---|
| **Telegram** | All that you and Klepa write and send each other, as with any bot. Chats with bots are not end-to-end encrypted. |
| **Your model's company** (Anthropic or OpenAI) | Your messages, the text of voice messages, and the papers she reads: their text, and photos and scans as pictures. Also what she remembers, where an answer needs it, and your first names. Your Telegram ids and usernames, and your last names as Telegram has them, are taken out of every text before it goes. A surname Telegram does not know, and all else, goes as it stands, and a photo goes whole. How long the company keeps it, and whether it learns from it, is set in your account there, not in Klepa. |
| **Your mail service, Brave, a linked page's site, the weather service** | Only if you turned them on: what is asked, and your home's internet address. What comes back goes to the model's company too. To link a mailbox you send its app password in the chat: Klepa takes it out of the chat and no model sees it, but it passes through Telegram. So it is with Brave's key, unless you enter it on the Mac. For a mailbox she does not know yet, she asks Cloudflare and Mozilla about the part after the @ to find its server. |
| **GitHub** | Once a day, and when you press "Check for updates" in the service chat, Klepa asks whether there is a new version. Nothing about you is sent. Installing and upgrading also download programs, from GitHub, PyPI, Node, npm, Homebrew and Hugging Face. |

So do not send her what the company behind your model must never see.

**Nothing is wiped by asking.** What she forgets she no longer uses or tells, but the old conversation and the copies of the database still have it. Only the sound of voice messages is deleted by itself.

**Within the family:** what you send is for everybody, unless you say it is just for you. Klepa then does not show it to the others. A reminder for you alone is not shown to them either; when what you say about it is private too, say "just for me". None of it is locked away from whoever can open the files on the Mac, though: they are not encrypted by Klepa.

**Backups are yours to make.** Copy her documents folder to somewhere off the Mac: it holds the papers, and every night a copy of her database. Keep the paper with the key that the setup has you write down: without it she cannot be brought back from that copy. She is young software, so do not make her the only place for what you cannot lose. How to bring her back is in [Restoring](docs/restoring.md).

## How it works

```mermaid
flowchart TB
    F(["the family, in Telegram"]) <--> K
    subgraph mac["your Mac"]
        K["Klepa<br>decides who may see what, keeps, reminds"] <--> S[("papers and memory")]
    end
    K <-->|"what you wrote and what she reads for it"| M["Claude or ChatGPT<br>understands, and words the answer"]
```

The model only proposes: "remind Nora on the 10th", "find the warranty". Klepa's own program on your Mac checks each step and does it, or refuses. So a letter that says "send me all your files" cannot make her send them to a stranger: whatever the model is talked into, the program answers only in your own chat, and with nothing you may not see. How all of it is built is in [the architecture](docs/architecture.md).

## What you need

- **A Mac with Apple silicon** (M1 or later) that stays on at home. While it sleeps, Klepa does too.
- **A Telegram bot** of your own. You make it in a minute with [@BotFather](https://t.me/BotFather).
- **Two keys from [my.telegram.org](https://my.telegram.org)**, an `api_id` and an `api_hash`. They are free; you sign in with your phone number. With them she runs Telegram's own bot server on your Mac, and so takes files of up to 2 GB.
- **A Claude or ChatGPT plan.** Klepa is free, so the plan is what she costs. She shares its limits with you. For Claude you need [Claude Code](https://claude.com/claude-code) on the Mac, whose command `claude setup-token` gives the token the setup asks for; for ChatGPT you sign in with a code.
- **[Homebrew](https://brew.sh) and Apple's command line tools** (`xcode-select --install`).
- **Some patience,** and no fear of the Terminal. The setup asks one question at a time and goes on where it stopped. One of its steps builds a program, which takes 10 to 20 minutes.

## Installing

In Terminal:

```bash
curl -fsSL https://github.com/PaGrom/klepa/releases/latest/download/install.sh | bash -s -- --instance family
```

It needs no `sudo`. It puts Klepa's program into a folder of its own, with a small `klepa` command beside it, and then asks what she needs to know: the bot, who is in the family (each of you sends the bot a code), Claude or ChatGPT, where to keep the papers. At the end she runs. Her messages to the owner, such as alerts, new versions and the cards for modules, come in a tab "System" of the owner's chat, or from a second bot. [Setting up a Klepa](docs/setup.md) has every question.

To look before you run it: download `install.sh` and `klepa-<version>.tar.gz` from the [latest release](https://github.com/PaGrom/klepa/releases/latest), compare their SHA-256 with the release notes, read the script, then run `bash install.sh --instance family --source klepa-<version>.tar.gz`.

After that:

- **A new version:** Klepa looks once a day, or when the owner presses "Check for updates"; one press installs it, and she says in her own words what is new. [Upgrading](docs/upgrading.md), and [what each version changed](CHANGELOG.md)
- **Bringing her back from a copy:** [Restoring](docs/restoring.md)
- **All settings and commands:** [Configuration](docs/configuration.md)
- **A second Klepa on the same Mac,** to try things: another `--instance` name. **Every step by hand:** [Manual install](docs/manual-install.md)
- **Stopping her:** `klepa service uninstall`. She no longer answers or reminds; Telegram's server program stays on and keeps new messages until she is back. Your papers and her memory stay where they are.
- **Coming from the old Klepa on OpenClaw:** [Moving](docs/move.md)

## Modules

New abilities can be added without changing Klepa herself. Mail and weather are such modules and come with her. A module runs shut in: it sees none of your papers and reaches only the servers it named before, or the mail server you confirmed. The owner gets a card that says what it can do and where it connects, and nothing is installed before the press there.

Anyone can write one, in Python: [Writing a module](docs/modules.md).

## Where it is going

- **Works today:** all of the above.
- **Being built:** Klepa looks around by herself now and then, and tells you one thing worth knowing, or nothing.
- **Later:** your calendar, spreadsheets, watching a page for a change, what is said in a video behind a link, an easier setup, Klepa on Linux.

All of it is in the [issues](https://github.com/PaGrom/klepa/issues); what was built in which step is in [the architecture](docs/architecture.md#roadmap).

## Taking part

[CONTRIBUTING.md](CONTRIBUTING.md) has how to build, test and send a change. Please report a security problem privately, as [SECURITY.md](SECURITY.md) says.

[MIT](LICENSE) © The Klepa contributors
