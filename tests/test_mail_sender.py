"""Who sent a mail, as the mail service vouches for it (#986)."""

import pytest

from klepa_core.modules.sender import letter

GMAIL = "imap.gmail.com"
PASS = "mx.google.com; dkim=pass header.i=@energy.example header.s=k1 header.b=Ab12; spf=pass (google.com: domain of b@x.example designates 192.0.2.1 as permitted sender) smtp.mailfrom=b@x.example; dmarc=pass (p=NONE sp=NONE dis=NONE) header.from=energy.example"  # noqa: E501


def mail(*results, sender="City Energy <Bills@energy.example>", more=""):
    lines = [f"Authentication-Results: {one}" for one in results]
    return "\r\n".join([*lines, f"From: {sender}", "Subject: Your bill", "Message-ID: <1@energy.example>", more, ""])


def sender_of(*results, host=GMAIL, **more):
    return letter(mail(*results, **more), host).sender


def test_what_gmail_fetched_from_another_mailbox_has_no_sender():
    assert sender_of(PASS, more="X-Gmail-Fetch-Info: nina@mail.example 1 pop.mail.example 995 nina") is None


def test_gmail_vouches_by_dmarc():
    found = letter(mail(PASS), GMAIL)
    assert found.sender == "bills@energy.example"
    assert (found.address, found.display) == ("Bills@energy.example", "City Energy")
    assert (found.subject, found.message_id) == ("Your bill", "<1@energy.example>")


@pytest.mark.parametrize(
    ("result", "vouched"),
    [
        ("mx.google.com; dkim=pass header.i=@energy.example", True),
        ("mx.google.com; dkim=pass header.i=news@energy.example", True),
        ("mx.google.com; dkim=pass header.d=ENERGY.example", True),
        ("mx.google.com 1; dkim=pass header.d=energy.example", True),
        ("mx.google.com; dkim=fail header.d=x.example; dkim=pass header.d=energy.example", True),
        ("mx.google.com; dkim=pass header.i=@mailer.example", False),
        ("mx.google.com; dkim=pass header.i=@evil-energy.example", False),
        ("mx.google.com; dkim=pass header.i=@sub.energy.example", False),
        ("mx.google.com; dkim=fail header.i=@energy.example", False),
        ("mx.google.com; spf=pass smtp.mailfrom=bills@energy.example", False),
        ("mx.google.com; dmarc=fail header.from=energy.example", False),
        ("mx.google.com; dmarc=pass header.from=other.example", False),
        ("mx.google.com; dmarc=pass", False),
        ("mx.google.com; none", False),
        ("mx.google.com", False),
        ("mx.google.com.evil.example; dmarc=pass header.from=energy.example", False),
        ("", False),
    ],
)
def test_what_counts_as_vouched_for(result, vouched):
    assert (sender_of(result) == "bills@energy.example") is vouched


def test_only_the_first_header_counts():
    """The service writes its own on top; one below came with the mail."""
    assert sender_of("other.example; dmarc=pass header.from=energy.example", PASS) is None
    assert sender_of("mx.google.com; dmarc=fail header.from=energy.example", PASS) is None
    assert sender_of(PASS, "mx.google.com; dmarc=fail header.from=energy.example") == "bills@energy.example"


@pytest.mark.parametrize(
    "result",
    [
        "mx.google.com; dkim=fail (dmarc=pass header.from=energy.example) header.i=@x.example",
        "mx.google.com; dkim=fail (a (nested; dmarc=pass header.from=energy.example) one) header.i=@x.example",
        "mx.google.com; dkim=fail (open; dmarc=pass header.from=energy.example",
        "mx.google.com; dkim=fail shut); dmarc=pass header.from=energy.example",
        "mx.google.com; dkim=fail (a \\) b; dmarc=pass header.from=energy.example",
        'mx.google.com; spf=pass smtp.mailfrom="x; dkim=pass header.i=@energy.example"@evil.example',
        'mx.google.com; spf=pass smtp.mailfrom="x"@evil.example; dkim=pass header.i=@energy.example',
    ],
)
def test_what_a_sender_can_write_into_the_result_vouches_for_nothing(result):
    assert sender_of(result) is None


@pytest.mark.parametrize(
    "sender",
    [
        "a@energy.example, b@energy.example",
        "City Energy <a@energy.example>\r\nFrom: Bank <b@bank.example>",
        "City Energy",
        "",
        "<@energy.example>",
        "a@b@energy.example",
        "x <a@energy.example> <b@energy.example>",
    ],
)
def test_no_or_two_senders_are_none(sender):
    assert sender_of(PASS, sender=sender) is None


def test_the_name_shown_is_no_address():
    found = letter(mail(PASS, sender='"bills@bank.example" <bills@energy.example>'), GMAIL)
    assert (found.sender, found.display) == ("bills@energy.example", "bills@bank.example")


@pytest.mark.parametrize("host", ["imap.yandex.com", "imap.mail.me.com", "imap.mail.ru", "mail.example", ""])
def test_a_service_not_in_the_table_vouches_for_nobody(host):
    assert sender_of(PASS, host=host) is None


def test_folded_lines_and_encoded_words():
    folded = PASS.replace("; ", ";\r\n       ")
    text = mail(folded, sender="=?utf-8?b?0JPQvtGA0L7QtA==?=\r\n <bills@energy.example>")
    found = letter(text.replace("Your bill", "=?utf-8?q?Dein_Ger=C3=A4t?="), GMAIL)
    assert found.sender == "bills@energy.example"
    assert found.display == "\u0413\u043e\u0440\u043e\u0434"
    assert found.subject == "Dein Ger\u00e4t"


def test_a_domain_in_other_letters_is_compared_by_its_ascii_form():
    result = "mx.google.com; dmarc=pass header.from=xn--bcher-kva.example"
    assert sender_of(result, sender="<a@b\u00fccher.example>") == "a@xn--bcher-kva.example"


@pytest.mark.parametrize(
    "headers",
    [
        "",
        "\r\n\r\n",
        "x" * 16384,
        ":" * 500,
        "From:" * 3000,
        "From:" + ":" * 990,
        "From:" + "(" * 990,
        "From:" + "<" * 990,
        "\0\x80\udcff",
        "(" * 16384,
        "From: =?x?b?=?=",
    ],
)
def test_rubbish_is_a_letter_from_nobody(headers):
    assert letter(headers, GMAIL).sender is None
    assert letter(f"Authentication-Results: {headers}", GMAIL).sender is None


@pytest.mark.parametrize("local", ["www.bank.example/pay", "a?b", "a#b"])
def test_an_address_that_would_read_as_a_link_is_not_vouched_for(local):
    """It stands in Klepa's own question."""
    assert sender_of(PASS, sender=f"<{local}@energy.example>") is None
