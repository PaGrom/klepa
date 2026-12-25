"""Which addresses Klepa may open (#737). All of them are made up."""

import pytest

from klepa_core.links.rule import one_time, read

ONE_TIME = [
    "https://example.com/reset-password?token=9f8e7d6c5b4a39281706f5e4d3c2b1a0",
    "https://accounts.example.com/password/reset/MTIz/abc-9f8e7d6c5b",
    "https://example.com/users/password/edit?reset_password_token=xYz123AbC456dEf789Gh",
    "https://example.com/verify?email=a%40b.c&code=123456",
    "https://example.com/confirm/9f8e7d6c5b4a39281706",
    "https://example.com/account/activate/MTA/5x2-abcdef",
    "https://example.com/invite/abc123",
    "https://example.com/join/abc123",
    "https://chat.whatsapp.com/AbCdEfGhIjKlMnOpQrStUv",
    "https://t.me/+AbCdEfGhIjKlMn",
    "https://t.me/joinchat/AbCdEfGh",
    "https://t.me/some_bot?start=abc",
    "https://discord.gg/abc123",
    "https://zoom.us/j/123456789?pwd=abcdef",
    "https://us02web.zoom.us/j/123456789?pwd=abcdef",
    "https://meet.google.com/abc-defg-hij",
    "https://teams.microsoft.com/l/meetup-join/19%3ameeting_abc/0",
    "https://example.com/magic-link?t=abcdef",
    "https://example.com/auth/magic/abcdef",
    "https://example.com/unsubscribe?u=12",
    "https://example.com/email/opt-out?u=12",
    "https://example.com/sign-in?ticket=abc",
    "https://example.com/signin/abc",
    "https://example.com/pay/INV-2026-12",
    "https://checkout.stripe.com/c/pay/cs_test_a1B2c3D4e5F6g7H8i9J0k1L2",
    "https://buy.example.com/checkout/abc",
    "https://example.com/order/cancel?id=5",
    "https://example.com/l/9f8e7d6c5b4a39281706f5e4d3c2b1a0",
    "https://example.com/go?id=3f2b8c1a-1d2e-4f3a-9b8c-7d6e5f4a3b2c",
    "https://example.com/oauth/authorize?client_id=1",
    "https://example.com/download?sig=abc&expires=1",
    "https://example.com/confirmEmail?u=5",
    "https://calendly.com/invitees/abc/cancel",
    "https://example.com/rsvp/abc123",
    "https://docs.google.com/forms/d/e/1FAIpQLSc9f8e7d6c5b4a39281706f5e4d3c2b1a0/viewform",
    "https://app.example.com/otp/123456",
    "https://example.com/delete-account?key=1",
    "https://click.mail.example.com/?qs=9f8e7d6c5b4a39281706f5e4d3c2b1a09f8e",
    "https://example.com/news?action=unsubscribe&id=5",
    "https://example.com/?p=unsubscribe&uid=abc",
    "https://mail.example.com/?_task=login",
    "https://example.com/unsub/123",
    "https://example.com/recover/abc",
    "https://example.com/forgot/abc",
    "https://example.com/account/recovery",
    "https://example.com/validate?x=1",
    "https://example.com/subscription/confirmed/12",
    "https://example.com/manage-subscription/abc",
    "https://u1.ct.sendgrid.net/ls/click?upn=u001.AbCd-EfGh_IjKl-MnOpQr7St",
    "https://example.com/doc/3f2b8c1a-1d2e-4f3a-9b8c-7d6e5f4a3b2c",
    "https://telegram.me/+AbCdEfGh",
    "https://telegram.me/joinchat/AbCd",
    "https://t.me/addlist/AbCdEf",
    "https://t.me/some_bot/app?startapp=abc",
    "https://teams.live.com/meet/123",
    "https://meet.jit.si/abc",
    "https://join.skype.com/abc",
    "https://invite.viber.com/?g2=abc",
    "https://example.com/v?t=eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.abc-DEF_123",
    "https://example.com/subscriptions/remove/5512",
    "https://example.com/accept/7d3a91",
    "https://example.org/potvrda/123",
    "https://example.org/otpiska?id=5",
    "https://example.com/checkout/abc",
    "https://example.com/confirm;jsessionid=AB12",
    "https://example.com/reset:abc",
    "https://www.facebook.com/n/?permalink.php&story_fbid=pfbid02AbCdEfGhIjKlMnOp&mid=Ab3dEfGhIjKlMn0pQrStUv&medium=email",
    "https://www.facebook.com/Ab3dEfGhIjKlMn0pQrStUv12/posts/pfbid02AbCdEfGhIjKlMnOp",
    "https://example.com/posts/pfbid02AbCdEfGhIjKlMnOpQrStUvWxYz123456789",
    "https://example.com/verify,123",
    "https://example.com/x%2Fconfirm/1",
    "https://example.com/pay;v=1/5",
    "https://example.com/a?s=46&t=Ab3dEfGhIjKlMn0pQrStUv",
]
USUAL = [
    "https://x.com/anna/status/1871234567890123456?s=46&t=Ab3dEfGhIjKlMn0pQrStUv",
    "https://www.threads.net/@anna/post/DAbCdEfGhIj?xmt=AQGzAb3dEfGhIjKlMn0pQrStUv12",
    "https://www.linkedin.com/posts/anna_some-post-activity-7271234567890123456-AbCd?utm_source=share&rcm=ACoAAAb3dEfGhIjKlMn0pQrStUv12",
    "https://m.facebook.com/story.php?story_fbid=pfbid02AbCdEfGhIjKlMnOpQrStUvWxYz123456789&id=100012345678901",
    "https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=PLrAXtmErZgOeiKm4sgNOknGvNjby9efdf&index=2",
    "https://youtu.be/dQw4w9WgXcQ?si=AbCdEfGhIjKlMn12",
    "https://www.youtube.com/shorts/dQw4w9WgXcQ",
    "https://open.spotify.com/track/4uLU6hMCjMI75M1A2tKUQC?si=a1b2c3d4e5f6a7b8",
    "https://open.spotify.com/intl-de/album/4uLU6hMCjMI75M1A2tKUQC",
    "https://www.instagram.com/p/C1aBcDeFgHi/?igsh=MzRlODBiNWFlZA==",
    "https://www.instagram.com/reel/C1aBcDeFgHi/",
    "https://www.google.com/maps/place/Some+Place/@52.5,13.4,17z/data=!3m1!4b1!4m6!3m5!1s0x47a851c655f20989:0x26bbfb4e84674c63!8m2!3d52.5!4d13.4",
    "https://maps.app.goo.gl/AbCdEfGh1234567",
    "https://www.amazon.de/dp/B08N5WRWNW?ref_=cm_sw_r_cp_ud_dp_ABCDEFGHIJ1234567890",
    "https://www.amazon.de/Some-Product-Name/dp/B08N5WRWNW/ref=sr_1_3",
    "https://www.ikea.com/de/de/p/billy-buecherregal-weiss-00263850/",
    "https://www.aliexpress.com/item/1005006123456789.html",
    "https://aliexpress.ru/item/1005006123456789.html?sku_id=12000036",
    "https://www.etsy.com/listing/1234567890/handmade-wooden-toy",
    "https://www.allrecipes.com/recipe/10813/best-chocolate-chip-cookies/",
    "https://eda.ru/recepty/supy/borsch-12345",
    "https://www.pinterest.com/pin/123456789012345678/",
    "https://www.tiktok.com/@user/video/7123456789012345678",
    "https://www.eventbrite.com/e/some-concert-tickets-123456789012",
    "https://ru.wikipedia.org/wiki/%D0%91%D0%BE%D1%80%D1%89",
    "https://www.imdb.com/title/tt0111161/",
    "https://www.kinopoisk.ru/film/326/",
    "https://2gis.ru/city/firm/70000001012345678",
    "https://www.zalando.de/some-shoe-ab112a01d-q11.html",
    "https://www.booking.com/hotel/de/some-hotel.html",
    "https://apnews.com/article/some-title-here",
    "https://www.facebook.com/events/123456789012345/",
    "https://habr.com/ru/articles/812345/",
    "https://medium.com/@user/some-long-title-of-an-article-a1b2c3d4e5f6",
    "https://www.decathlon.de/p/some-tent/_/R-p-123456",
    "https://www.lego.com/en-us/product/some-set-10300",
    "https://www.booking.com/hotel/de/some-hotel.html?checkin=2026-05-01&checkout=2026-05-03",
    "https://rutube.ru/video/0123456789abcdef0123456789abcdef/",
    "https://www.facebook.com/user/posts/pfbid02AbCdEfGhIjKlMnOpQrStUvWxYz123456789",
]


@pytest.mark.parametrize("url", ONE_TIME)
def test_a_link_for_one_use_is_known(url):
    address = read(url)
    assert address is not None
    assert one_time(address)


@pytest.mark.parametrize("url", USUAL)
def test_a_usual_shared_link_is_not_taken_for_one(url):
    address = read(url)
    assert address is not None
    assert not one_time(address)


@pytest.mark.parametrize(
    "url",
    [
        "ftp://example.org/",
        "file:///etc/hosts",
        "example.org",
        "https://example.org:8443/",
        "http://example.org:443/",
        "https://example.org:x/",
        "https://u:p@example.org/",
        "https://good.example@evil.example/",
        "https://@example.org/",
        "https://192.168.1.1/",
        "https://[::1]/",
        "https://[::1/",
        "https://2130706433/",
        "https://0x7f.1/",
        "https://example.0x7f/",
        "https://\uff11\uff12\uff17.0.0.1/",
        "https://router/",
        "https://nas.local/",
        "https://NAS.LOCAL./",
        "https://nas\u3002local/",
        "https://nas%2elocal/",
        "https://foo.localhost/",
        "https://db.internal/",
        "https://a.home.arpa/",
        "https://a.onion/",
        "https://exa mple.org/",
        "https://example.org\\@evil.example/",
        "https://example.org/\r\nHost: evil",
        "https://example.org/a\u2028b",
        "https://example.org/\ud800",
        "https://exa_mple..org/",
        "https://-/",
        "https://" + "a" * 64 + ".example/",
        "https://example.org/" + "a" * 2000,
        "https:///x",
        "",
    ],
)
def test_what_is_no_address_to_open(url):
    assert read(url) is None


@pytest.mark.parametrize(
    ("url", "sent"),
    [
        ("HTTPS://WWW.Example.ORG./a%20b?utm_source=x&id=5&igsh=q#part", "https://www.example.org/a%20b?id=5"),
        ("http://example.org:80", "http://example.org/"),
        ("https://example.org/?q=a+b&q=%26&empty", "https://example.org/?q=a+b&q=%26&empty"),
        ("https://example.org/?a=1;b=2", "https://example.org/?a=1;b=2"),
        ("https://www.youtube.com/watch?v=a&list=b", "https://www.youtube.com/watch?v=a"),
        ("https://example.org/?list=b", "https://example.org/?list=b"),
        (
            "https://\u043f\u0440\u0438\u043c\u0435\u0440.example/\u0430?\u0431",
            "https://xn--e1afmkfd.example/%D0%B0?%D0%B1",
        ),
    ],
)
def test_what_is_sent(url, sent):
    address = read(url)
    assert address is not None
    assert address.url == sent


@pytest.mark.parametrize(
    "url",
    [
        "https://google.example.org/maps/place/9f8e7d6c5b4a39281706f5e4d3c2b1a0/",
        "https://www.google.evil.example/maps/place/9f8e7d6c5b4a39281706f5e4d3c2b1a0/",
        "https://airbnb.example.org/rooms/9f8e7d6c5b4a39281706f5e4d3c2b1a0",
        "https://www.google.com/maps/place/reset-password/",
    ],
)
def test_a_name_like_that_of_a_site_with_long_numbers_is_not_that_site(url):
    address = read(url)
    assert address is not None
    assert one_time(address)


def test_an_address_does_not_show_itself():
    assert "example" not in repr(read("https://example.org/a"))
