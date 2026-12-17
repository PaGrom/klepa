"""Stage 6: the family's move from the old Klepa (OpenClaw with its own workspace and jobs) to a clean install.

Two phases. `setup --move-from` prepares a new install without taking the bot: members from the old allow-list, the
archive imported, and a private move file drafted (`movefile.py`): every old job with the reminder fixed rules make of
it (`mapping.py`), completed by hand where rules cannot decide, plus the habits and facts the old Klepa knew. Then
`klepa-core move` cuts over in resumable steps (`cutover.py`): the old Klepa stopped, the archive's last part, the move
file applied once (`apply.py`), the token, the own Bot API, the start, a report. `move --back` returns to the old Klepa.
The old Klepa is only read (`old.py`); its database is opened read-only.
"""
