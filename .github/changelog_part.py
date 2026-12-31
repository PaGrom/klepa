"""Print what CHANGELOG.md says of one version, for the release notes. Without a part of its own there is no release."""

import re
import sys
from pathlib import Path


def part(changelog: str, version: str) -> str:
    """The text under the version's own heading, without the heading and without the links at the end of the file."""
    for section in re.split(r"^## ", changelog, flags=re.MULTILINE)[1:]:
        heading, _, text = section.partition("\n")
        if heading.startswith(f"[{version}] - "):
            text = re.sub(r"^\[[^\]]+\]: .*$", "", text, flags=re.MULTILINE).strip()
            if re.search(r"^- \S", text, flags=re.MULTILINE):
                return text
            break
    raise ValueError(f"CHANGELOG.md does not say what is new in {version}")


if __name__ == "__main__":
    try:
        print(part(Path("CHANGELOG.md").read_text(encoding="utf-8"), sys.argv[1]))
    except ValueError as e:
        sys.exit(str(e))
