"""#494 part C (spec 5.3): what a member's turn sees of their own memory, after Core's instruction."""

from pathlib import Path

from klepa_core.host.memorypart import BUDGET, HINT, HINT_OFF, memory_part


def test_with_nothing_stored_the_turn_gets_only_the_hint(tmp_path: Path):
    assert memory_part(tmp_path) == f"# This member's memory\n{HINT}"


def test_the_notes_then_the_skills_newest_first(tmp_path: Path):
    (tmp_path / "MEMORY.md").write_text("member1 prefers short answers.\n")
    part = memory_part(tmp_path, [("tax-letters", "How member1 files tax letters"), ("old-one", "An older skill")])
    assert part.index(HINT) < part.index("member1 prefers") < part.index("- tax-letters:") < part.index("- old-one:")


def test_while_the_notes_are_off_nothing_of_them_is_shown_or_offered(tmp_path: Path):
    """#627: after a restore, until what was to be forgotten is out of them."""
    (tmp_path / "MEMORY.md").write_text("member1 prefers short answers.\n")
    part = memory_part(tmp_path, [("tax-letters", "How member1 files tax letters")], notes_off=True)
    assert HINT_OFF in part
    assert "- tax-letters:" in part
    assert "prefers" not in part
    assert "memory_search" not in part
    assert "klepa__recall" in part
    assert "pre-compaction memory flush" in part  # OpenClaw runs its flush under this prompt


def test_the_part_keeps_to_its_budget_on_a_line_boundary(tmp_path: Path):
    (tmp_path / "MEMORY.md").write_text("".join(f"note {n:04d} of member1\n" for n in range(500)))
    part = memory_part(tmp_path, [("a-skill", "kept only if it fits")])
    assert len(part) <= BUDGET
    assert part.splitlines()[-1].startswith("note ")  # whole lines only
    assert HINT in part


def test_a_memory_file_that_is_a_link_is_not_read(tmp_path: Path):
    outside = tmp_path / "outside.md"
    outside.write_text("SECRET")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "MEMORY.md").symlink_to(outside)
    assert "SECRET" not in memory_part(workspace)


def test_the_budget_is_the_specs():
    assert BUDGET == 2000


def test_the_hint_says_what_openclaws_flush_is():
    """Live (G8): a flush runs under the session's prompt, this part included, with its task as a message."""
    assert "flush" in HINT
    assert "memory/" in HINT
    assert "nothing" in HINT.lower()


def test_the_hint_asks_to_look_in_memory_before_a_practical_answer(tmp_path):
    """#525: asked how to get into a locked garage, Klepa answered without a look at memory, though the person had told
    it where the spare key was. The member's part asks for Klepa's memory and the notes before such an answer."""
    part = memory_part(tmp_path)
    assert "klepa__recall" in part
    assert "before" in part.lower()
    assert "memory_search" in part
