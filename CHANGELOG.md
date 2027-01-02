# Changelog

What a family notices in each version of Klepa. Work inside, on tests and on docs, is left out; it stands in the pull requests.

The form is that of [Keep a Changelog](https://keepachangelog.com/en/1.1.0/). To upgrade, see [Upgrading](docs/upgrading.md). Modules, such as the mail, have versions and news of their own.

## [0.3.124] - 2027-01-02

### Changed
- With "Writing first" Klepa now looks three times a day, at 11:00, 15:00 and 18:00, whether there is something you need to know. Times you set yourself stay as they are. She still writes at most two such messages a day. <!-- needs: rounds -->

## [0.3.123] - 2027-01-02

### Fixed
- When a trip is about to begin and no forecast for its days is found, Klepa looks for it once more before she decides whether to write to you. <!-- needs: rounds -->

### Security
- A receipt you sent in only for yourself stays yours: Klepa asks nobody else whether it pays a family bill.

## [0.3.122] - 2027-01-02

### Added
- Ask Klepa what is new in her, at any time: she tells what has changed lately and matters to you, and more when you ask.

### Changed
- The card of a new version says what is new in it before you press "Upgrade". <!-- needs: owner -->

## [0.3.121] - 2027-01-02

### Changed
- Ask about a link, and Klepa finds the answer on more pages: she reads further down a long page, sees a price that a shop writes only for programs, and says why a page did not open. <!-- needs: links -->

## [0.3.120] - 2027-01-02

### Fixed
- The news after an upgrade calls buttons and modules by the names you see in the chat, and speaks to you informally in languages that make the difference. <!-- needs: owner -->

## [0.3.119] - 2027-01-02

### Fixed
- When you offer "Writing first" to somebody at night, Klepa says at what hour she will ask them, and the card shows it until then. <!-- needs: owner -->

## [0.3.118] - 2027-01-01

### Added
- A button "Check for updates" in the service chat: Klepa looks for a new version at once, and offers again one you had put off. <!-- needs: owner -->

## [0.3.117] - 2027-01-01

### Fixed
- When something could not be changed or sent, Klepa says so, and not that it is done.
- Yesterday's buttons under a daily reminder end when today's message comes.
- A reminder that was to come once does not come again when you take its "done" back. The thing stays open in your lists.
- Klepa no longer offers to remind you of something that she has just set a reminder for.

## [0.3.116] - 2027-01-01

### Fixed
- In a summary the usual bills that have not come yet are told together in one sentence, and no longer one by one as ones to pay.

## [0.3.115] - 2027-01-01

### Changed
- In a summary Klepa says when something is another member's to do, and leaves their small errands out.

### Fixed
- A habit that you put off for a while is no longer told in the summaries as a new one.

## [0.3.114] - 2027-01-01

### Added
- While Klepa is set to see reactions, still off by default: a reaction under something she wrote first does what its buttons do. After three bad ones of a kind she asks once whether to change something, and learns only from your answer. <!-- needs: reactions, rounds -->

### Fixed
- After a restart Klepa is back a little sooner.
- With writing first on, a look that could not start is no longer counted as one of the day's looks. <!-- needs: rounds -->

## [0.3.113] - 2026-12-31

### Added
- Klepa can see the reactions under her messages. Off by default while it is tried out. <!-- needs: owner or reactions -->

### Fixed
- A message that came just when Klepa was too busy to begin on it is saved and answered, once.
- What you write while Klepa is brought back from a backup is answered.
- With writing first on, an outing with no town named counts as being where you live, so Klepa can warn of a storm on that day. <!-- needs: rounds -->

## [0.3.112] - 2026-12-31

### Fixed
- With writing first on, Klepa no longer stands still for some seconds before she looks around, and a look that could not start is tried again. <!-- needs: rounds -->

## [0.3.111] - 2026-12-31

### Added
- Web search is set up in the service chat: the key, and who may search. <!-- needs: owner -->
- After an upgrade Klepa says in her own words what is new. <!-- needs: owner -->
- A family bill can be left out of one member's summaries. It stays the family's, and that member gets it back by asking.

### Changed
- With writing first on, Klepa can ask the web and the weather about more of your plans. <!-- needs: rounds -->

### Fixed
- A guest's ticket is no longer taken for your own trip.
- While a mailbox is linked, Klepa knows that it was she who asked for the password. <!-- needs: mail -->

## [0.3.110] - 2026-12-30

### Added
- Writing first: twice a day Klepa looks whether there is something you need to know, and writes only when there is. It is off until you turn it on, and each member decides alone. <!-- needs: owner or rounds -->
- A reminder can come just once, and Klepa says how often one comes.

## [0.3.109] - 2026-12-29

### Changed
- The summaries of the week and the month are told in words: what matters, and what kind of time it is.
- The card of a module's update says first what is new. <!-- needs: owner -->

### Fixed
- "Only for me" is understood at once, also when the family's note is in another language.

## [0.3.108] - 2026-12-28

### Added
- Papers and bills that come by mail can be kept, a bill only when you press the button. <!-- needs: mail -->
- "What is on this week?" also names the days of what repeats.

### Fixed
- Money that goes by itself is no longer shown as something to pay.
- A ticket without a time of arrival is filed by its departure.

## [0.3.107] - 2026-12-28

### Changed
- On the day a new rent or price begins, it takes the place of the old one.

### Fixed
- A reminder no longer says what was forgotten, or kept from the others, after it was set.

## [0.3.106] - 2026-12-28

### Added
- One person can link several mailboxes. <!-- needs: mail -->
- When the model's limit is used up, Klepa stays on, and answers what you wrote meanwhile once it is back.

### Changed
- What Klepa reads from a paper is written in the family's language, and a renewed paper replaces the old values.

### Fixed
- What you ask to put on the family's list is seen by the whole family.

## [0.3.105] - 2026-12-27

### Changed
- The engine under Klepa, OpenClaw, is renewed. Nothing changes in the chat.

## [0.3.104] - 2026-12-27

### Added
- A card of the modules in the service chat: what is there, and what can be added. <!-- needs: owner -->

### Changed
- The household has one budget of web searches: 1000 in any 31 days. <!-- needs: web-search -->

### Fixed
- A corrected private date replaces the old one.
- What was forgotten or is kept from the others is not repeated from Klepa's own messages.

## [0.3.103] - 2026-12-27

### Changed
- The card of a module's update says in plain words what is new. <!-- needs: owner -->

### Fixed
- A restore from a backup keeps to what was forgotten or hidden after that backup was made. For older entries of this kind Klepa takes a new backup by herself at the first start of this version: restore from that one or a newer one. <!-- needs: owner -->
- What you keep to yourself from a family letter is not told to the others out of the letter either.

## [0.3.102] - 2026-12-26

### Added
- Klepa opens a file of a mail when you ask about it. <!-- needs: mail -->
- Links are given to a member from the service chat, with buttons. <!-- needs: owner -->

## [0.3.101] - 2026-12-26

### Fixed
- What you keep to yourself stays yours when it is remembered again, twice, or from a family paper.
- A next payment that no paper names is told as an expectation, not as a fact.

## [0.3.100] - 2026-12-26

### Changed
- When a paper or a mail moves a day, Klepa names the old day and the new one.

### Fixed
- While Klepa asks whether to keep something from the others, it is already kept from them.
- A present for a member stays with its giver.
- A voice message in which you ask to keep something is yours alone.

## [0.3.99] - 2026-12-26

### Added
- Links: Klepa looks at the page you send and says what is on it. Off until it is given to a member. <!-- needs: owner or links -->

### Fixed
- A forgotten fact does not come back when its paper is read again.
- "Put it back" gives a reminder its words back at once.

## [0.3.98] - 2026-12-26

### Changed
- Photos of different papers are made into one PDF only when you ask.

### Fixed
- What Klepa keeps for you alone does not stand in the family's things, and is out of the others' sight at once.
- An old paper read again makes no second copy of a thing you moved or dropped.
- Nobody else is told of a bill that came in already paid.

## [0.3.96] - 2026-12-25

### Changed
- When Telegram is slow, the owner's card says so, and a reminder is tried again until it goes, once.
- When a paper filed by itself moves a thing, Klepa tells you.

### Fixed
- An old paper changes nothing that you have said since.

## [0.3.95] - 2026-12-25

### Fixed
- An answer whose tab was deleted meanwhile goes to today's tab.

### Security
- Word and OpenDocument files are read from a clean copy of their text alone.

## [0.3.94] - 2026-12-25

### Changed
- A mailbox is linked in smaller steps, one message each. <!-- needs: mail -->
- Whoever sent a paper hears when it could not be filed.

### Fixed
- Two bills of one day are told apart.
- Reminders keep their distance when a visit moves to another hour.

### Security
- The programs that read your files are closed off further.

## [0.3.93] - 2026-12-25

### Changed
- A thing with several hours a day is ticked off by the hour, and one of the hours can be moved alone.
- A "done" after midnight counts for the evening before.

### Fixed
- A removal does not take another member's thing without a question.
- A deadline's new date reaches everyone it reminds.

## [0.3.92] - 2026-12-25

### Fixed
- "Paid" said twice closes no other month.
- "Just for me", said while a file is being copied to the shared folder, takes that copy back.

## [0.3.91] - 2026-12-25

### Fixed
- Everything that you name in one message is removed, however many things there are.

## [0.3.90] - 2026-12-25

### Changed
- Klepa knows a thing by your own word for it, when there is no doubt.
- A paper that is sent again says that its bill is paid.

### Security
- The words of a document cannot change another member's reminder without a press.

## [0.3.89] - 2026-12-25

### Fixed
- Messages are answered in their order, and an answer that did not go out is tried again.
- A date and its weekday are checked against each other before something changes.
- Somebody taken off a reminder no longer sees its thing.

## [0.3.88] - 2026-12-25

### Changed
- When a document moves a thing you already have, those it concerns hear of it once.
- Every alert that says "press Resume" brings the button. <!-- needs: owner -->

### Security
- A password sent to link a mailbox is not left in a file on your Mac. <!-- needs: mail -->

## [0.3.87] - 2026-12-25

### Changed
- Faster answers to plain orders.
- When Klepa crashes again and again, or an update fails, the owner and those who wrote hear of it.
- Updates of Klepa's own modules are offered by themselves. <!-- needs: owner -->

## [0.3.86] - 2026-12-24

### Fixed
- Linking a mailbox from a phone: the password is read as it was pasted, and a refusal says what is wrong. <!-- needs: mail -->

## [0.3.85] - 2026-12-24

### Added
- Almost any mailbox with an app password can be linked. Klepa finds its server and asks before she signs in. <!-- needs: mail -->

### Changed
- The card that asks to allow a module says in plain words what Klepa will be able to do. <!-- needs: owner -->

## [0.3.84] - 2026-12-24

### Added
- The mail, as a module: each person links their own mailbox in the chat, and Klepa finds and reads letters there. Off until the owner adds it. <!-- needs: owner or mail -->

### Fixed
- "Now, and once more at 20:00" is one thing.
- What you have already dealt with is not told again.

## [0.3.83] - 2026-12-24

### Changed
- The owner's daily status is one pinned card. A new message comes only when something needs them. <!-- needs: owner -->
- A receipt closes the bill it pays.
- "Remind her now too" needs no press.

## [0.3.82] - 2026-12-23

### Added
- "Forget this": Klepa stops using what you name. Your conversations stay.
- "Remind them now" sends one message at once and leaves the later reminder alone.

### Changed
- When two people are reminded of one thing, each is reminded until somebody marks it done.

### Fixed
- "Cancel" right after a voice message stops it.

## [0.3.81] - 2026-12-23

### Changed
- "I have finished it" ends a whole course, with its reminders.
- When Klepa comes back by herself after more than a day away, she does not answer old messages either, and says so once.

### Fixed
- An extra bill takes no month from the regular ones.

## [0.3.80] - 2026-12-23

### Changed
- A reminder that you ask for another member is set at once, with no press.

## [0.3.79] - 2026-12-23

### Added
- Modules, with the weather as the first one. Off until the owner turns it on. <!-- needs: owner or weather -->

### Changed
- After a pause of more than a day old messages are not answered, and their senders are told once.

### Fixed
- Quick answers stand under the answer they belong to.
- After a change of the model Klepa can do everything from the first message.

## [0.3.78] - 2026-12-23

### Fixed
- A list of gift ideas is private to the one who sends it.
- What you write with a document leads how it is filed, and a comment sent before its photos waits for them.
- A paid bill is said to be paid.

## [0.3.77] - 2026-12-23

### Changed
- Klepa's tab and the chat are one conversation.

### Fixed
- A question soon after a document is answered from that document.
- Whoever set a reminder hears when it is changed.
- A reminder says when the thing itself is.

## [0.3.76] - 2026-12-22

### Changed
- Klepa says what she could not file.

### Fixed
- Two faults that could leave a message without an answer.

## [0.3.71] to [0.3.75] - 2026-12-22

### Added
- Web search, for the people the owner names. <!-- needs: owner or web-search -->

### Changed
- What you name is removed at once.

## [0.3.66] to [0.3.70] - 2026-12-21

### Added
- Bills: documents are filed as bills, and Klepa reminds each morning until one is paid.
- What repeats can be set by weekday and changed in place, and the 31st works in shorter months.

### Changed
- The summaries of the week and the month are made from your things, and the month's replaces the summary of deadlines.
- Every install talks to Telegram in the new way.

### Fixed
- The end of a repeating thing stops its reminders.

## [0.3.57] to [0.3.65] - 2026-12-20

### Added
- Each member's own memory, searched by sense on your Mac.

### Changed
- Klepa looks in her memory before a practical answer.
- One yes sets every night time that was asked about.
- A new install talks to Telegram in a new way: messages cut off by a restart are answered, Klepa says truthfully when she cannot answer for the moment, and says that a big file is on its way.

## [0.3.53] to [0.3.56] - 2026-12-19

### Added
- The list of all reminders that Klepa has set.

## [0.3.43] to [0.3.52] - 2026-12-18

### Added
- A summary of the month's deadlines.
- A reminder of a repeating thing can come ahead of its day.

### Changed
- Reminders come in Klepa's own words, written as they go out.
- The sound of a voice message is removed after 30 days. Its text stays.

## [0.3.37] to [0.3.42] - 2026-12-17

### Added
- Moving from an earlier Klepa to a new install. <!-- needs: owner -->
- Klepa tells the owner of files she could not read and messages that did not arrive. <!-- needs: owner -->

## [0.3.21] to [0.3.36] - 2026-12-15 and 2026-12-16

### Added
- A preview of a new way of talking to Telegram, off by default. <!-- needs: owner -->

## [0.3.15] to [0.3.20] - 2026-12-14

### Added
- Things and their reminders belong together: what is done is ticked off, and an appointment reminds once.

### Changed
- The week's summary tells the events, not the reminders about them.

## [0.3.7] to [0.3.14] - 2026-12-13

### Added
- Tabs in the family bot's chats.
- One bot can do for both the family and the service messages. <!-- needs: owner -->

### Fixed
- A press of a button no longer waits behind downloads.

## [0.3.5] and [0.3.6] - 2026-12-12

### Fixed
- Reminders for "today" come today, also in the minutes before the quiet hours.

## [0.3.2] to [0.3.4] - 2026-12-11

### Added
- A reminder comes again as you choose: each hour or each day, a number of times or until it is done.

### Fixed
- A text sent with a file goes with it.

## [0.3.0] and [0.3.1] - 2026-12-09

### Added
- The service bot offers a new version, and one press installs it. <!-- needs: owner -->

### Changed
- A comment and the messages forwarded with it are one request.

## [0.2.0] - 2026-12-09

### Added
- Klepa is installed with one command and set up step by step, and you choose the model. <!-- needs: owner -->
- She learns a family's own routines from examples.

[0.3.124]: https://github.com/PaGrom/klepa/releases/tag/v0.3.124
[0.3.123]: https://github.com/PaGrom/klepa/releases/tag/v0.3.123
[0.3.122]: https://github.com/PaGrom/klepa/releases/tag/v0.3.122
[0.3.121]: https://github.com/PaGrom/klepa/releases/tag/v0.3.121
[0.3.120]: https://github.com/PaGrom/klepa/releases/tag/v0.3.120
[0.3.119]: https://github.com/PaGrom/klepa/releases/tag/v0.3.119
[0.3.118]: https://github.com/PaGrom/klepa/releases/tag/v0.3.118
[0.3.117]: https://github.com/PaGrom/klepa/releases/tag/v0.3.117
[0.3.116]: https://github.com/PaGrom/klepa/releases/tag/v0.3.116
[0.3.115]: https://github.com/PaGrom/klepa/releases/tag/v0.3.115
[0.3.114]: https://github.com/PaGrom/klepa/releases/tag/v0.3.114
[0.3.113]: https://github.com/PaGrom/klepa/releases/tag/v0.3.113
[0.3.112]: https://github.com/PaGrom/klepa/releases/tag/v0.3.112
[0.3.111]: https://github.com/PaGrom/klepa/releases/tag/v0.3.111
[0.3.110]: https://github.com/PaGrom/klepa/releases/tag/v0.3.110
[0.3.109]: https://github.com/PaGrom/klepa/releases/tag/v0.3.109
[0.3.108]: https://github.com/PaGrom/klepa/releases/tag/v0.3.108
[0.3.107]: https://github.com/PaGrom/klepa/releases/tag/v0.3.107
[0.3.106]: https://github.com/PaGrom/klepa/releases/tag/v0.3.106
[0.3.105]: https://github.com/PaGrom/klepa/releases/tag/v0.3.105
[0.3.104]: https://github.com/PaGrom/klepa/releases/tag/v0.3.104
[0.3.103]: https://github.com/PaGrom/klepa/releases/tag/v0.3.103
[0.3.102]: https://github.com/PaGrom/klepa/releases/tag/v0.3.102
[0.3.101]: https://github.com/PaGrom/klepa/releases/tag/v0.3.101
[0.3.100]: https://github.com/PaGrom/klepa/releases/tag/v0.3.100
[0.3.99]: https://github.com/PaGrom/klepa/releases/tag/v0.3.99
[0.3.98]: https://github.com/PaGrom/klepa/releases/tag/v0.3.98
[0.3.96]: https://github.com/PaGrom/klepa/releases/tag/v0.3.96
[0.3.95]: https://github.com/PaGrom/klepa/releases/tag/v0.3.95
[0.3.94]: https://github.com/PaGrom/klepa/releases/tag/v0.3.94
[0.3.93]: https://github.com/PaGrom/klepa/releases/tag/v0.3.93
[0.3.92]: https://github.com/PaGrom/klepa/releases/tag/v0.3.92
[0.3.91]: https://github.com/PaGrom/klepa/releases/tag/v0.3.91
[0.3.90]: https://github.com/PaGrom/klepa/releases/tag/v0.3.90
[0.3.89]: https://github.com/PaGrom/klepa/releases/tag/v0.3.89
[0.3.88]: https://github.com/PaGrom/klepa/releases/tag/v0.3.88
[0.3.87]: https://github.com/PaGrom/klepa/releases/tag/v0.3.87
[0.3.86]: https://github.com/PaGrom/klepa/releases/tag/v0.3.86
[0.3.85]: https://github.com/PaGrom/klepa/releases/tag/v0.3.85
[0.3.84]: https://github.com/PaGrom/klepa/releases/tag/v0.3.84
[0.3.83]: https://github.com/PaGrom/klepa/releases/tag/v0.3.83
[0.3.82]: https://github.com/PaGrom/klepa/releases/tag/v0.3.82
[0.3.81]: https://github.com/PaGrom/klepa/releases/tag/v0.3.81
[0.3.80]: https://github.com/PaGrom/klepa/releases/tag/v0.3.80
[0.3.79]: https://github.com/PaGrom/klepa/releases/tag/v0.3.79
[0.3.78]: https://github.com/PaGrom/klepa/releases/tag/v0.3.78
[0.3.77]: https://github.com/PaGrom/klepa/releases/tag/v0.3.77
[0.3.76]: https://github.com/PaGrom/klepa/releases/tag/v0.3.76
[0.3.71]: https://github.com/PaGrom/klepa/releases/tag/v0.3.71
[0.3.75]: https://github.com/PaGrom/klepa/releases/tag/v0.3.75
[0.3.66]: https://github.com/PaGrom/klepa/releases/tag/v0.3.66
[0.3.70]: https://github.com/PaGrom/klepa/releases/tag/v0.3.70
[0.3.57]: https://github.com/PaGrom/klepa/releases/tag/v0.3.57
[0.3.65]: https://github.com/PaGrom/klepa/releases/tag/v0.3.65
[0.3.53]: https://github.com/PaGrom/klepa/releases/tag/v0.3.53
[0.3.56]: https://github.com/PaGrom/klepa/releases/tag/v0.3.56
[0.3.43]: https://github.com/PaGrom/klepa/releases/tag/v0.3.43
[0.3.52]: https://github.com/PaGrom/klepa/releases/tag/v0.3.52
[0.3.37]: https://github.com/PaGrom/klepa/releases/tag/v0.3.37
[0.3.42]: https://github.com/PaGrom/klepa/releases/tag/v0.3.42
[0.3.36]: https://github.com/PaGrom/klepa/releases/tag/v0.3.36
[0.3.21]: https://github.com/PaGrom/klepa/releases/tag/v0.3.21
[0.3.15]: https://github.com/PaGrom/klepa/releases/tag/v0.3.15
[0.3.20]: https://github.com/PaGrom/klepa/releases/tag/v0.3.20
[0.3.7]: https://github.com/PaGrom/klepa/releases/tag/v0.3.7
[0.3.14]: https://github.com/PaGrom/klepa/releases/tag/v0.3.14
[0.3.5]: https://github.com/PaGrom/klepa/releases/tag/v0.3.5
[0.3.6]: https://github.com/PaGrom/klepa/releases/tag/v0.3.6
[0.3.2]: https://github.com/PaGrom/klepa/releases/tag/v0.3.2
[0.3.4]: https://github.com/PaGrom/klepa/releases/tag/v0.3.4
[0.3.0]: https://github.com/PaGrom/klepa/releases/tag/v0.3.0
[0.3.1]: https://github.com/PaGrom/klepa/releases/tag/v0.3.1
[0.2.0]: https://github.com/PaGrom/klepa/releases/tag/v0.2.0
