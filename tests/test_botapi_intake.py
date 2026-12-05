"""An own Telegram Bot API server in --local mode (part b of #137, 2026-12-05): files up to 2 GB, taken from the
server's disk; without it, nothing changes."""

from helpers import BASE_CONFIG, OWNER, evidence_rows, run_until, sent_texts
from klepa_core import db
from klepa_core.locale import load_locale

EN = load_locale("en")
BIG = 25 * 1024 * 1024


def local(make_config, fake_tg, tmp_path, *, mode="local"):
    """The family bot on the fake as its own local server: the config allows it, and Core's state says it is in use."""
    port = int(fake_tg.url.rsplit(":", 1)[1])
    text = BASE_CONFIG.replace(
        'api_root = "{api_root}"', f'api_root = "{{api_root}}"\nbot_api = "local"\nbot_api_port = {port}'
    )
    cfg = make_config(api_root=fake_tg.url, text=text)  # the fake plays the cloud and the own server both
    fake_tg.local_dir = cfg.data_dir / "botapi"
    conn = db.connect(cfg.core_db_path)
    db.migrate(conn)
    db.seed(conn, cfg)
    conn.execute("INSERT INTO host_setting(key, value) VALUES ('botapi_mode', ?)", (mode,))
    conn.close()
    return cfg


async def test_local_mode_takes_a_big_file_from_the_servers_disk(fake_tg, make_config, tmp_path):
    cfg = local(make_config, fake_tg, tmp_path)
    data = b"PK archive" * 100
    fake_tg.add_document(OWNER, "photos.zip", data, mime="application/zip", file_size=BIG)
    fake_tg.files["FILE1"]["size"] = len(data)  # what the server really holds
    await run_until(cfg, lambda: len(evidence_rows(cfg)) == 1 and "📄 got it" in sent_texts(fake_tg))
    row = evidence_rows(cfg)[0]
    assert row["state"] == "stored"
    assert (cfg.incoming_dir / row["incoming_path"]).read_bytes() == data
    assert not any(path.is_file() for path in (cfg.data_dir / "botapi").rglob("*"))  # the server's copy is gone


async def test_a_big_file_is_announced_before_its_download(fake_tg, make_config, tmp_path):
    cfg = local(make_config, fake_tg, tmp_path)
    fake_tg.add_document(OWNER, "photos.zip", b"PK", mime="application/zip", file_size=BIG)
    await run_until(cfg, lambda: "📄 got it" in sent_texts(fake_tg))
    assert sent_texts(fake_tg)[0] == EN.text("big_file_downloading")


async def test_a_path_outside_the_servers_folder_is_refused(fake_tg, make_config, tmp_path):
    cfg = local(make_config, fake_tg, tmp_path)
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    fake_tg.local_dir = outside  # the server says a path Core never gave it
    fake_tg.add_document(OWNER, "x.pdf", b"%PDF")
    await run_until(cfg, lambda: EN.text("failed") in sent_texts(fake_tg), timeout=20)
    assert evidence_rows(cfg) == []


async def test_a_download_cut_by_a_dead_server_is_tried_again(fake_tg, make_config, tmp_path):
    cfg = local(make_config, fake_tg, tmp_path)
    fake_tg.add_document(OWNER, "x.pdf", b"%PDF")
    fake_tg.fail("getFile", drop=True)
    await run_until(cfg, lambda: len(evidence_rows(cfg)) == 1)
    assert fake_tg.calls.count("getFile") == 2
    assert evidence_rows(cfg)[0]["state"] == "stored"


async def test_over_two_gigabytes_is_too_large_with_its_own_text(fake_tg, make_config, tmp_path):
    cfg = local(make_config, fake_tg, tmp_path)
    fake_tg.add_document(OWNER, "huge.mkv", b"x", mime="video/x-matroska", file_size=2100 * 1024 * 1024)
    await run_until(cfg, lambda: sent_texts(fake_tg) == [EN.text("too_large_local")])
    assert evidence_rows(cfg)[0]["state"] == "too_large"
    assert "getFile" not in fake_tg.calls


async def test_cloud_mode_is_unchanged(fake_tg, make_config, tmp_path):
    """The config allows the own server, but Core is on the cloud (never switched, or fallen back)."""
    cfg = local(make_config, fake_tg, tmp_path, mode="cloud")
    fake_tg.local_dir = None
    fake_tg.add_document(OWNER, "video.mov", b"tiny", mime="video/quicktime", file_size=BIG)
    await run_until(cfg, lambda: sent_texts(fake_tg) == [EN.text("too_large")])
    assert "getFile" not in fake_tg.calls
