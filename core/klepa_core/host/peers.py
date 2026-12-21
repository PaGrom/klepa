"""The reader peer of each space (stage 2c-2): the sender and chat of its background units.

A Telegram-shaped id no member has, one per space, derived from the adapter's key: it lies in [2**51, 2**52), inside the
52 bits Telegram ids use and far above real ones, and is the same on every start. It never leaves Core: OpenClaw runs a
unit on a session of the unit's own (host/jobs.py), and Core knows by the peer whose space the unit is in.
"""

from __future__ import annotations

import hashlib
import hmac
from collections.abc import Iterable


def reader_peer(key: bytes, space_id: str) -> int:
    digest = hmac.new(key, b"klepa reader peer\x00" + space_id.encode(), hashlib.sha256).digest()
    return 2**51 + int.from_bytes(digest[:8], "big") % 2**51


class Peers:
    def __init__(self, key: bytes, spaces: Iterable[str] = ()) -> None:
        names = list(spaces)
        self._readers = {reader_peer(key, space): space for space in names}
        if len(self._readers) != len(set(names)):  # one peer for two spaces would read one's records as the other's
            raise ValueError("two spaces' reader peers clash: make a new adapter key")

    def reader_space(self, peer: int | None) -> str | None:
        """The space whose units a reader peer sends; None for any other id."""
        return None if peer is None else self._readers.get(peer)

    def reader_peers(self) -> dict[int, str]:
        return dict(self._readers)
