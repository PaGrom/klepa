"""The latest release of Klepa, as GitHub names it (the installer design, section 6)."""

from __future__ import annotations

import json

import pytest

from klepa_core import releases
from klepa_core.releases import Release


def _api(**fields: object) -> bytes:
    base = {
        "tag_name": "v0.3.0",
        "draft": False,
        "prerelease": False,
        "html_url": "https://github.com/PaGrom/klepa/releases/tag/v0.3.0",
        "body": "Upgrade from the service bot.\n\nInstall:\n```\ncurl ... | bash\n```",
    }
    base.update(fields)
    return json.dumps(base).encode()


def test_versions_compare_as_numbers():
    assert releases.newer("0.10.0", "0.9.9")
    assert releases.newer("v1.0.0", "0.99.0")
    assert not releases.newer("0.2.0", "0.2.0")
    assert not releases.newer("0.1.9", "0.2.0")
    for odd in ("v1.2", "1.2.3-rc1", "", "x.y.z"):
        with pytest.raises(ValueError, match="not a release version"):
            releases.parse_version(odd)


def test_latest_reads_tag_notes_and_page():
    seen = []

    def get(url: str) -> bytes:
        seen.append(url)
        return _api()

    assert releases.latest(get=get) == Release(
        "0.3.0", "https://github.com/PaGrom/klepa/releases/tag/v0.3.0", "Upgrade from the service bot."
    )
    assert seen == ["https://api.github.com/repos/PaGrom/klepa/releases/latest"]


def test_long_notes_are_cut_short():
    release = releases.latest(get=lambda url: _api(body="word " * 200))
    assert release is not None
    assert len(release.notes) <= releases.NOTES_CHARS
    assert release.notes.endswith("…")


@pytest.mark.parametrize("fields", [{"prerelease": True}, {"draft": True}, {"tag_name": "nightly"}, {"tag_name": 3}])
def test_a_prerelease_or_odd_tag_is_no_release(fields):
    assert releases.latest(get=lambda url: _api(**fields)) is None


def test_the_assets_of_a_version():
    assert releases.asset_url("0.3.0", "install.sh") == (
        "https://github.com/PaGrom/klepa/releases/download/v0.3.0/install.sh"
    )


def test_sums_reads_sha256sums_lines():
    a, b = "a" * 64, "b" * 64
    text = f"{a}  klepa-0.3.0.tar.gz\n{b}  install.sh\nnot a sum line\n{'c' * 10}  short\n"
    assert releases.sums(text) == {"klepa-0.3.0.tar.gz": a, "install.sh": b}
