"""Data steps of schema migrations, frozen as they were (#262): an install that upgrades late gets what everyone got.
They import nothing of Klepa's own, so no change elsewhere changes what they do; `db.migrate` alone runs them."""
