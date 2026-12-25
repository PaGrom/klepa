"""#494 part C (spec 5.4): what a member's memory search runs on, in Klepa's program folder beside Node. llama.cpp's
llama-server, which OpenClaw starts on loopback, and the EmbeddingGemma 2 model it embeds notes with; both pinned to
the release and the checksum OpenClaw 2026.12.20 itself verifies, fetched like Node: downloaded only when missing,
checked against SHA-256 before use, unpacked with no file or link outside its folder.

Without them (not fetched, or a file changed since) a member's search is keyword-only, and Core says so once
(`memory_search_degraded`); nothing of a note ever goes to a remote embedding service."""

from __future__ import annotations

import hashlib
import json
import shutil
import tarfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

LLAMA_RELEASE = "b12774"
EMBEDDING_REVISION = "6ea3e3a309d12a4779cfda98b8c19800d2d5da71"
PORT_OFFSET = 5  # llama-server's loopback port: the gateway's + 5 (OpenClaw itself takes +1, +2 and +11 to +110)

Fetch = Callable[[str, Path, int], None]


class AssetError(Exception):
    """A memory asset could not be fetched or does not check out. The message says which and why."""


@dataclass(frozen=True)
class Pins:
    server_url: str
    server_sha256: str
    server_bytes: int
    server_top: str  # the archive's one top folder
    model_url: str
    model_sha256: str
    model_bytes: int


PINS = Pins(
    server_url=f"https://github.com/ggml-org/llama.cpp/releases/download/{LLAMA_RELEASE}/"
    f"llama-{LLAMA_RELEASE}-bin-macos-arm64.tar.gz",
    server_sha256="70311c4751ed3221e63f47769327dd088d7400f76dcfb81c66ec843db165814d",
    server_bytes=16889601,
    server_top=f"llama-{LLAMA_RELEASE}",
    model_url=f"https://huggingface.co/ggml-org/embeddinggemma-2-GGUF/resolve/{EMBEDDING_REVISION}/"
    "embeddinggemma-2-Q8_0.gguf?download=true",
    model_sha256="2188ac1deca4b77dffefd603c2776a9d76d9d74ec01841392982ebb840b09135",
    model_bytes=309855456,
)


@dataclass(frozen=True)
class MemoryAssets:
    server: Path
    model: Path


def _paths(root: Path, pins: Pins) -> tuple[MemoryAssets, Path]:
    folder = root / "memory"
    assets = MemoryAssets(
        server=folder / pins.server_top / "llama-server", model=folder / Path(urlparse(pins.model_url).path).name
    )
    return assets, folder / "assets.json"


def _identity(path: Path) -> list[int]:
    stat = path.stat()
    return [stat.st_size, stat.st_mtime_ns]


def ready(root: Path, *, pins: Pins = PINS) -> MemoryAssets | None:
    """The assets, if both were checked against these pins and neither changed since; else None. Cheap: the
    checksums were taken at install, and a file's size and time tell a change."""
    assets, stamp = _paths(root, pins)
    try:
        seen = json.loads(stamp.read_text())
        same = seen == {
            "server_sha256": pins.server_sha256,
            "model_sha256": pins.model_sha256,
            "server": _identity(assets.server),
            "model": _identity(assets.model),
        }
    except (OSError, ValueError):
        return None
    return assets if same else None


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def _download(url: str, target: Path, sha256: str, size: int, fetch: Fetch, say: Callable[[str], None]) -> None:
    if target.exists() and _sha256(target) == sha256:
        return
    say(f"Downloading {target.name} (about {max(1, size // 1_000_000)} MB), checked against SHA-256 {sha256[:16]}…")
    partial = target.with_name(target.name + ".partial")
    partial.unlink(missing_ok=True)
    fetch(url, partial, size)
    if _sha256(partial) != sha256:
        partial.unlink()
        raise AssetError(f"{target.name} does not match its pinned SHA-256; nothing was installed")
    partial.replace(target)


def _unpack(archive: Path, top: str, target: Path) -> None:
    """The archive's one top folder into `target`: no absolute paths, no links out of the folder."""
    with tarfile.open(archive) as tar:
        members = []
        for member in tar.getmembers():
            parts = Path(member.name).parts
            if parts[:1] != (top,):
                raise AssetError(f"{archive.name} holds a file outside {top}/")
            member.name = str(Path(*parts[1:])) if len(parts) > 1 else "."
            if member.islnk():  # #518: a hard link names its target by the archive's path, top folder included
                linked = Path(member.linkname).parts
                if linked[:1] != (top,) or len(linked) < 2:
                    raise AssetError(f"{archive.name} links to a file outside {top}/")
                member.linkname = str(Path(*linked[1:]))
            members.append(member)
        tar.extractall(target, members=members, filter="data")


def ensure(
    root: Path, *, fetch: Fetch | None = None, say: Callable[[str], None] = print, pins: Pins = PINS
) -> MemoryAssets:
    """Both assets, fetched and checked if they are not ready. Raises AssetError; the gateway then searches by
    keyword only."""
    if (assets := ready(root, pins=pins)) is not None:
        return assets
    if fetch is None:
        from .runtime import _fetch  # runtime imports reference, which imports this module

        fetch = _fetch
    assets, stamp = _paths(root, pins)
    folder, downloads = stamp.parent, root / "downloads"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    downloads.mkdir(mode=0o700, parents=True, exist_ok=True)
    stamp.unlink(missing_ok=True)
    archive = downloads / Path(urlparse(pins.server_url).path).name
    _download(pins.server_url, archive, pins.server_sha256, pins.server_bytes, fetch, say)
    _download(pins.model_url, assets.model, pins.model_sha256, pins.model_bytes, fetch, say)
    unpacked = folder / (pins.server_top + ".partial")
    shutil.rmtree(unpacked, ignore_errors=True)
    unpacked.mkdir()
    try:
        _unpack(archive, pins.server_top, unpacked)
    except (tarfile.TarError, OSError) as exc:
        shutil.rmtree(unpacked, ignore_errors=True)
        raise AssetError(f"the llama.cpp archive cannot be unpacked safely: {exc}") from None
    except AssetError:
        shutil.rmtree(unpacked, ignore_errors=True)
        raise
    shutil.rmtree(assets.server.parent, ignore_errors=True)
    unpacked.replace(assets.server.parent)
    if not assets.server.is_file():
        raise AssetError(f"the llama.cpp archive holds no {assets.server.name}")
    stamp.write_text(
        json.dumps(
            {
                "server_sha256": pins.server_sha256,
                "model_sha256": pins.model_sha256,
                "server": _identity(assets.server),
                "model": _identity(assets.model),
            }
        )
    )
    return assets
