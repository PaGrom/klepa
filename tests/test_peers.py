from helpers import MEMBER
from klepa_core.host.peers import Peers, reader_peer

KEY = b"k" * 32
SPACES = ("shared", "personal:owner", "personal:member")


def test_each_space_has_a_reader_peer_of_its_own():
    """Stage 2c-2: background units come from a reader peer per space, so Core knows whose space a unit is in."""
    peers = Peers(KEY, SPACES)
    readers = {reader_peer(KEY, space) for space in SPACES}
    assert len(readers) == 3
    assert all(2**51 <= peer < 2**52 for peer in readers)  # Telegram-shaped, and far above any real id
    assert [peers.reader_space(reader_peer(KEY, space)) for space in SPACES] == list(SPACES)
    assert peers.reader_space(MEMBER) is None
    assert peers.reader_space(None) is None
    assert set(peers.reader_peers()) == readers


def test_a_reader_peer_is_the_same_on_every_start_and_differs_by_install():
    assert reader_peer(KEY, "shared") == reader_peer(KEY, "shared")
    assert reader_peer(KEY, "shared") != reader_peer(b"j" * 32, "shared")
