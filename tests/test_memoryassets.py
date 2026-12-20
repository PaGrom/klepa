"""#494 part C (spec 5.4): the local search's two pinned files, fetched and checked like Node."""

import dataclasses
import hashlib
import io
import tarfile
from pathlib import Path

import pytest

from klepa_core.host import memoryassets as ma

SERVER = b"#!/bin/sh\necho llama\n"
MODEL = b"GGUF fake model bytes"


def _archive(top: str, extra: tuple[tarfile.TarInfo, bytes] | None = None) -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as tar:
        info = tarfile.TarInfo(f"{top}/llama-server")
        info.size, info.mode = len(SERVER), 0o755
        tar.addfile(info, io.BytesIO(SERVER))
        link = tarfile.TarInfo(f"{top}/libllama.dylib")
        link.type, link.linkname = tarfile.SYMTYPE, "libllama.1.1.0.dylib"
        tar.addfile(link)
        lib = tarfile.TarInfo(f"{top}/libllama.1.1.0.dylib")
        lib.size = 3
        tar.addfile(lib, io.BytesIO(b"lib"))
        if extra is not None:
            tar.addfile(extra[0], io.BytesIO(extra[1]))
    return out.getvalue()


def _pins(archive: bytes, model: bytes = MODEL) -> ma.Pins:
    return dataclasses.replace(
        ma.PINS,
        server_url="https://example.test/llama-b1-bin-macos-arm64.tar.gz",
        server_sha256=hashlib.sha256(archive).hexdigest(),
        server_bytes=len(archive),
        server_top="llama-b1",
        model_url="https://example.test/embedding.gguf?download=true",
        model_sha256=hashlib.sha256(model).hexdigest(),
        model_bytes=len(model),
    )


def _fetcher(files: dict[str, bytes], seen: list[str]):
    def fetch(url: str, target: Path, limit: int) -> None:
        seen.append(url)
        data = files[url]
        assert len(data) <= limit
        target.write_bytes(data)

    return fetch


def test_nothing_fetched_means_not_ready(tmp_path: Path):
    assert ma.ready(tmp_path) is None


def test_ensure_fetches_checks_and_unpacks_both_then_they_are_ready(tmp_path: Path):
    archive = _archive("llama-b1")
    pins, seen = _pins(archive), []
    fetch = _fetcher({pins.server_url: archive, pins.model_url: MODEL}, seen)
    assets = ma.ensure(tmp_path, fetch=fetch, say=lambda _: None, pins=pins)
    assert assets.server.read_bytes() == SERVER
    assert assets.server.stat().st_mode & 0o100
    assert assets.model.read_bytes() == MODEL
    assert ma.ready(tmp_path, pins=pins) == assets
    ma.ensure(tmp_path, fetch=fetch, say=lambda _: None, pins=pins)
    assert len(seen) == 2  # ready: fetched once


def test_a_file_that_does_not_match_its_pin_installs_nothing(tmp_path: Path):
    archive = _archive("llama-b1")
    pins = _pins(archive)
    fetch = _fetcher({pins.server_url: archive, pins.model_url: b"tampered"}, [])
    with pytest.raises(ma.AssetError, match="SHA-256"):
        ma.ensure(tmp_path, fetch=fetch, say=lambda _: None, pins=pins)
    assert ma.ready(tmp_path, pins=pins) is None


def test_an_archive_with_a_link_out_of_its_folder_is_refused(tmp_path: Path):
    escape = tarfile.TarInfo("llama-b1/evil")
    escape.type, escape.linkname = tarfile.SYMTYPE, "/etc/passwd"
    archive = _archive("llama-b1", (escape, b""))
    pins = _pins(archive)
    fetch = _fetcher({pins.server_url: archive, pins.model_url: MODEL}, [])
    with pytest.raises(ma.AssetError):
        ma.ensure(tmp_path, fetch=fetch, say=lambda _: None, pins=pins)
    assert ma.ready(tmp_path, pins=pins) is None


def test_a_changed_model_file_is_no_longer_ready(tmp_path: Path):
    archive = _archive("llama-b1")
    pins = _pins(archive)
    fetch = _fetcher({pins.server_url: archive, pins.model_url: MODEL}, [])
    assets = ma.ensure(tmp_path, fetch=fetch, say=lambda _: None, pins=pins)
    assets.model.write_bytes(MODEL + b"!")
    assert ma.ready(tmp_path, pins=pins) is None


def test_the_pins_are_openclaws_verified_ones():
    assert ma.PINS.server_url.endswith("/b12774/llama-b12774-bin-macos-arm64.tar.gz")
    assert ma.PINS.server_sha256 == "70311c4751ed3221e63f47769327dd088d7400f76dcfb81c66ec843db165814d"
    assert ma.PINS.model_sha256 == "2188ac1deca4b77dffefd603c2776a9d76d9d74ec01841392982ebb840b09135"
    assert ma.PINS.model_bytes == 309855456
    assert "6ea3e3a309d12a4779cfda98b8c19800d2d5da71" in ma.PINS.model_url


def test_no_test_downloads_the_real_assets(tmp_path: Path):
    """The review of PR C: live stands ran `host install` with the real fetch and pulled 327 MB each. Under the test
    suite the default fetch is refused, so a stand's search is keyword-only, as without the assets; a test's own
    fake fetch still runs."""
    from klepa_core.host import runtime as rt

    for fetch in (None, rt._fetch):
        with pytest.raises(ma.AssetError, match="tests never download"):
            ma.ensure(tmp_path, fetch=fetch, say=lambda _: None)
    assert ma.ready(tmp_path) is None


def test_a_hard_link_inside_the_archives_folder_unpacks(tmp_path: Path):
    """#518: a hard link names its target by the archive's path; the top folder is cut from it like from the names."""
    hard = tarfile.TarInfo("llama-b1/libggml.dylib")
    hard.type, hard.linkname = tarfile.LNKTYPE, "llama-b1/libllama.1.1.0.dylib"
    archive = _archive("llama-b1", (hard, b""))
    pins = _pins(archive)
    fetch = _fetcher({pins.server_url: archive, pins.model_url: MODEL}, [])
    assets = ma.ensure(tmp_path, fetch=fetch, say=lambda _: None, pins=pins)
    assert (assets.server.parent / "libggml.dylib").read_bytes() == b"lib"


def test_a_hard_link_to_outside_the_archives_folder_is_refused(tmp_path: Path):
    hard = tarfile.TarInfo("llama-b1/evil")
    hard.type, hard.linkname = tarfile.LNKTYPE, "other/secret"
    archive = _archive("llama-b1", (hard, b""))
    pins = _pins(archive)
    fetch = _fetcher({pins.server_url: archive, pins.model_url: MODEL}, [])
    with pytest.raises(ma.AssetError):
        ma.ensure(tmp_path, fetch=fetch, say=lambda _: None, pins=pins)
