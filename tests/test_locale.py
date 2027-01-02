import pytest

from klepa_core.locale import (
    OWN_WORDS,
    LocaleError,
    available_locales,
    load_locale,
    plural_category,
    pointing_words,
)

COMPLETE = """
plural = "one-other"

[texts]
start = "b"
no_commands = "c"
unsupported = "d"
too_large = "e"
too_large_local = "too_large_local text"
big_file_downloading = "big_file_downloading text"
failed = "f"
hold = "g"
limited = "{until}"
limited_open = "g"
limited_long = "{until}"
closed_channel = "closed_channel"
turn_failed = "t"
turn_failed_owner = "t"
spooled = "t"
message_lost = "lost"
answer_unsure = "unsure"
link_secret = "link_secret "
link_ok = "link_ok {title}"
link_refused = "link_refused {title} {help} {word}"
link_failed = "link_failed {title} {help} {word}"
link_mistyped = "link_mistyped {title} {help} {word}"
link_stopped = "link_stopped "
link_late = "link_late "
link_gone = "link_gone {title}"
link_not_taken = "link_not_taken "
link_delete_it = "link_delete_it "
link_held = "link_held"
link_secret_deleted = "link_secret_deleted"
link_ok_mail = "link_ok_mail"
link_ok_more = "link_ok_more {title} {accounts}"
link_ok_mail_more = "link_ok_mail_more {accounts}"
link_there = "link_there {address}"
link_full = "link_full {most}"
link_refused_mail = "link_refused_mail {server} {help} {word}"
link_refused_mail_other = "link_refused_mail_other {server} {login} {help} {word}"
link_early = "link_early"
link_changed = "link_changed {title}"
link_address_ask = "link_address_ask {address}"
link_address_slip = "link_address_slip {wrong} {address}"
link_wrong_letters = "link_wrong_letters {count} {needed}"
link_wrong_signs = "link_wrong_signs {needed}"
link_wrong_words = "link_wrong_words"
link_wrong_gone = "link_wrong_gone"
link_wrong_capitals = "link_wrong_capitals"
link_wrong_again = "link_wrong_again {word}"
link_refused_capital = "link_refused_capital"
link_file_picture = "link_file_picture {word}"
link_file = "link_file {word}"
link_file_other = "link_file_other {word}"
link_server_known = "link_server_known {address} {server}"
link_server_guess = "link_server_guess {address} {server}"
link_server_yes = "link_server_yes"
link_server_no = "link_server_no"
link_server_dropped = "link_server_dropped"
link_server_near = "link_server_near {near} {domain}"
link_server_later = "link_server_later"
link_server_browser = "link_server_browser"
link_server_no_imap = "link_server_no_imap"
link_server_home = "link_server_home"
link_server_none = "link_server_none {address}"
mail_whose = "Kept from the mail: {paper} From: {sender} Who is it for?"
mail_whose_all = "For all"
mail_whose_mine = "Only me"
mail_whose_told_all = "Kept for all: {paper}"
mail_whose_told_mine = "Kept for you alone: {paper}"
mail_whose_late = "You did not answer, so it is yours alone: {paper}"
mail_paper = "{kind} '{name}'"
mail_from_unknown = "'{name}' (the sender is not confirmed)"
mail_says = "From the mail, {sender}: {line}"
mail_unknown = "the sender is not confirmed"
mail_bill = "Bill from the mail: {bill} From: {sender}"
mail_bill_named = "\\u201c{name}\\u201d"
mail_bill_nameless = "no name"
mail_bill_until = "{bill} by {day}"
mail_bill_other_account = "The account to pay to is not the one from before. Check it before you pay."
mail_bill_no_account = "The paper does not say which account to pay to, and before it did. Check where you pay."
mail_bill_ask = "Are you expecting it?"
mail_bill_all = "Yes, for all"
mail_bill_mine = "Yes, only me"
mail_bill_no = "Not mine"
mail_bill_refused = "Not kept: {paper}"
mail_bill_back = "Bring it back"
mail_held = "A paper from the mail has something in it to pay or to do by a day: {paper} From: {sender}"
mail_held_ask = "Shall I remind you of it?"
mail_bill_yes = "Yes"
mail_bill_stay = "Do not remind"
mail_held_told_yes = "I will remind you: {paper}"
mail_held_told_stay = "I will not remind you of what is to be paid: {paper}"
mail_kind_bill = "bill"
mail_kind_receipt = "receipt"
mail_kind_ticket = "ticket"
mail_kind_contract = "contract"
mail_kind_certificate = "certificate"
mail_kind_other = "paper"
link_help_gmail = "link_help_gmail"
link_help_yandex = "link_help_yandex"
link_help_icloud = "link_help_icloud"
link_help_mailru = "link_help_mailru"
link_help_other = "link_help_other"
link_steps_gmail = "link_steps_gmail {word}"
link_steps_yandex = "link_steps_yandex {word}"
link_steps_icloud = "link_steps_icloud {word}"
link_steps_mailru = "link_steps_mailru {word}"
link_steps_other = "link_steps_other {word}"
conversation_reset = "reset"
skipped = "skipped"
original_failed = "not sent: {name}"
day_notes_notice = "{n}"
reactions_notice = "reactions seen"
forget_unsure = "not sure"
forget_many = "{when} {lines}"
forget_many_button = "{lines}"
album_left_shared = "album_left_shared {count}"
interim_listening = "interim_listening text"
interim_reading = "interim_reading text"
interim_listened = "interim_listened text"
interim_read = "interim_read text"
interim_unread = "interim_unread text"
interim_later = "interim_later text"
interim_cancelled = "interim_cancelled text"
cancelled_named = "cancelled_named {what}"
migrated_by = "migrated_by {name}"
reminder_fire = "reminder_fire {text} {name} {late} {count} {when} {who}"
reminder_no_words = "reminder_no_words"
plan_no_words = "plan_no_words"
reminder_when = "when {when}"
reminder_from = "reminder_from {text} {name} {late} {count} {when} {who}"
reminder_late = "reminder_late {text} {name} {late} {count} {when} {who}"
reminder_missed = "reminder_missed {text} {name} {late} {count} {when} {who}"
reminder_duplicate = "reminder_duplicate {text} {name} {late} {count} {when} {who}"
reminder_set = "reminder_set {text} {name} {late} {count} {when} {who}"
reminder_ask = "reminder_ask {text} {name} {late} {count} {when} {who}"
reminder_not_set = "reminder_not_set"
reminder_not_set_dropped = "reminder_not_set_dropped"
reminder_not_set_done = "reminder_not_set_done"
reminder_button = "reminder_button {text} {name} {late} {count} {when} {who}"
reminder_for_you = "reminder_for_you {text} {name} {late} {count} {when} {who}"
reminder_for_both = "reminder_for_both {text} {name} {late} {count} {when} {who}"
reminder_cancelled_by = "{who} {text}"
reminder_changed_by = "{who} {text} {when}"
reminder_changed_now = "{who} {text}"
reminder_restored_by = "{who} {text}"
bill_dropped_by = "{who} {text}"
bill_restored_by = "{who} {text}"
bill_taken_by = "{who} {text}"
reminder_done_button = "done"
reminder_later_button = "later"
week_head = "week_head"
week_empty = "week_empty"
week_left_head = "week_left_head"
week_weekdays = "1, 2, 3, 4, 5, 6, 7"
week_deadline = "{text}"
week_expected = "{text}"
week_expected_other = "{text}"
about_day = "{day}"
summary_every_day_until = "daily {end} {text}"
summary_often_until = "o {end} {text}"
summary_more = "more {n}"
summary_awaited = "to come: {bills}"
month_head = "month_head"
month_head_late = "ml"
month_empty = "month_empty"
fact_moved = "{text} {date}"
kept_lost = "{papers}"
find_from = "{source}"
find_new_sender = "new"
find_link_ended = "{title}"
rounds_on = "rounds_on"
rounds_offer = "{owner}"
rounds_at_one = "{one}"
rounds_at_two = "{one} {two}"
rounds_at_three = "{one} {two} {three}"
rounds_about = "{times}"
rounds_sees = "rounds_sees"
rounds_sees_also = "{also}"
rounds_search = "rounds_search"
rounds_net = "rounds_net"
rounds_alone = "rounds_alone"
rounds_words = "rounds_words"
rounds_ask = "rounds_ask"
rounds_on_button = "rounds_on_button"
rounds_not_button = "rounds_not_button"
rounds_begun = "{first}"
rounds_today = "{time}"
rounds_tomorrow = "{time}"
rounds_later = "{moment}"
rounds_not_now = "rounds_not_now"
rounds_taken = "rounds_taken"
rounds_restored = "rounds_restored"
rounds_wishes = "rounds_wishes"
rounds_ask_again = "rounds_ask_again"
watch_taken = "watch_taken"
watch_restored = "watch_restored {sites}"
watch_go_on = "watch_go_on"
watch_no_need = "watch_no_need"
watch_goes_on = "watch_goes_on"
watch_stopped = "watch_stopped"
find_do_down = "find_do_down"
find_do_remind = "find_do_remind"
find_do_show = "find_do_show"
find_useful = "find_useful"
find_not = "find_not"
find_what = "find_what"
find_only_this = "find_only_this"
find_no_site = "find_no_site"
find_no_sender = "find_no_sender"
find_no_sort = "{what}"
find_no_such = "find_no_such"
find_no_wish = "find_no_wish"
find_said_this = "find_said_this"
find_said_site = "{site}"
find_said_sender = "{sender}"
find_said_sort = "{what}"
find_said_wish = "find_said_wish"
find_undo = "find_undo"
find_undone = "find_undone"
find_rather_not = "find_rather_not"
find_sort_changed = "find_sort_changed"
find_sort_will_not_work = "find_sort_will_not_work"
find_sort_weather = "find_sort_weather"
find_sort_deadline = "find_sort_deadline"
find_sort_runs_out = "find_sort_runs_out"
find_sort_missing = "find_sort_missing"
find_sort_awaited = "find_sort_awaited"
find_sort_bill = "find_sort_bill"
find_sort_delivery = "find_sort_delivery"
find_sort_two_at_once = "find_sort_two_at_once"
find_sort_needed = "find_sort_needed"
find_sort_nice_to_have = "find_sort_nice_to_have"
fact_back_button = "back"
family_list = "Family list"
fact_moved_back = "{date}"
fact_reminder_dropped = "dropped"
fact_button_off = "off"
filed_added = "{text}"
filed_added_paid = "{text}"
filed_closed = "{text}"
filed_period = "{text} {period}"
nudge_header = "h"
nudge_line = "{text}"
nudge_periods = "{text} {periods}"
nudge_and = "+"
nudge_paid_button = "{text}"
nudge_paid_alone = "paid"
nudge_already = "a"
filed_more = "{n}"
filed_no_button = "{text}"
filed_no_alone = "no"
filed_dropped_by = "{name}"
filed_already = "already"
filed_kept = "{name} {why}"
filed_kept_quotes = "()"
filed_kept_yours = "yours {when}"
filed_kept_theirs = "{who} {when}"
filed_kept_ours = "ours {when}"
days_today = "{times}"
days_tomorrow = "tomorrow"
days_day = "{day}"
days_month = "{days} {month}"
days_more = "{when} more"
day_plain = "{day} {month}"
day_on = "{day}"
day_today = "day_today"
day_at = "{day} {time}"
day_from = "{day}"
day_from_second = "{day}"
day_span = "{first} {last}"
day_repeats = "{when}"
day_repeats_until = "{when} {last}"
filed_moved = "{name} {when}"
filed_new_reminders = "{name} {when}"
filed_new_due = "{name} {when}"
filed_remind_you = "{when}"
filed_remind_who = "{who} {when}"
filed_remind_several = "{who} {when}"
filed_remind_none = "filed_remind_none"
filed_remind_not_you = "not you"
filed_yours_off = "off {who}"
filed_not_yours = "{name}"
filed_moved_of = "{sent} {name} {when}"
filed_reminders_of = "{sent} {name}"
filed_not_yours_of = "{sent} {name}"
filed_reminds = "{times}"
unfiled = "unfiled"
unfiled_named = "unfiled {files}"
pay_yes_button = "yes"
pay_no_button = "no"
month_names = "1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12"
catchup_header = "{n}"
catchup_paid_one = "{month}"
catchup_paid_all = "{month}"
catchup_month = "{month}"
catchup_waiting = "{items}"
catchup_period = "{text} {period}"
catchup_alone = "{items}"
catchup_closed = "{items}"
catchup_added = "{items}"
catchup_added_too = "{items}"
catchup_ask = "ask"
cancel_button = "cancel_button text"
cancel_which = "cancel_which text"
cancel_all = "cancel_all text"
button_expired = "button_expired text"
topic_chat = "topic_chat text"
topic_service = "topic_service text"
topic_unknown = "topic_unknown {tab}"
label_voice = "label_voice text"
label_photo = "label_photo text"
label_video = "label_video text"
label_file = "label_file text"
draft_built = "built: {n}"
draft_failed = "draft_failed text"
draft_too_large = "draft_too_large text"
draft_name = "Document {date}"
draft_name_version = "Document {date}, version {version}"
draft_name_titled = "{title} {date}"
draft_name_titled_version = "{title} {date}, version {version}"
workflow_summary = "{name} {year} {count} {items}"
workflow_summary_empty = "{name} {year}"
workflow_plan_label = "{label}"
workflow_plan_send = "{who}"
workflow_plan_remind = "{who} {days}"
workflow_plan_pack = "{items}"
workflow_plan_summary = "{on}"
workflow_when_document = "workflow_when_document"
workflow_when_request = "workflow_when_request"
workflow_card = "{name} {version} {when} {steps}"
workflow_yes = "workflow_yes"
workflow_no = "workflow_no"
workflow_sent_for_approval = "{name} {who}"
workflow_approved = "{name} {version}"
workflow_rejected = "{name} {version}"
workflow_offer = "{name} {steps}"
workflow_offer_button = "workflow_offer_button"
workflow_changed = "{name}"
workflow_back_card = "{name} {version}"
workflow_back_button = "workflow_back_button"
workflow_rolled_back = "{name} {version}"
workflow_done = "{name} {steps}"
workflow_already_done = "{name}"
workflow_unavailable = "{name}"
workflow_forwarded = "{sender} {name} {file}"
workflow_remind_text = "{file} {date}"
workflow_step_label = "{label}"
workflow_step_label_kept = "{label}"
workflow_step_send = "{who}"
workflow_step_remind = "{when}"
workflow_step_waiting = "workflow_step_waiting"
workflow_step_no_date = "workflow_step_no_date"
workflow_step_pack = "{item}"
workflow_step_not_found = "{item}"
workflow_step_summary = "{on}"
workflow_step_refused = "{step}"
workflow_kind_label = "workflow_kind_label"
workflow_kind_send = "workflow_kind_send"
workflow_kind_remind = "workflow_kind_remind"
workflow_kind_pack = "workflow_kind_pack"
workflow_kind_summary = "workflow_kind_summary"

[cancel]
words = ["Cancel", "stop"]

[counts]
bills = { one = "{n} bill", other = "{n} bills" }
paid = { one = "{n} {month}", other = "{n} {month}" }
dates = { one = "{n}", other = "{n}" }
birthdays = { one = "{n}", other = "{n}" }
accounts = { one = "{n} account", other = "{n} accounts" }
mailboxes = { one = "{n} mailbox", other = "{n} mailboxes" }
changes = { one = "{n} change", other = "{n} changes" }
looks = { one = "{person} {n} look", other = "{person} {n} looks" }

[progress]
reading = "reading {done} of {total} {of_units}"
read = "read {total} {units}"
partly = "read {done} of {total} {of_units}, {failed} not"
stopped = "stopped at {done} of {total} {of_units}"
pages = { one = "page", other = "pages" }
pages_of = { one = "page", other = "pages" }
photos = { one = "photo", other = "photos" }
photos_of = { one = "photo", other = "photos" }

[spaces]
shared_folder = "Shared"
private_keywords = ["just for me"]

[service]
status_button = "Status"
pause_button = "Pause"
restore_done_button = "leave"
restore_left = "left"
restore_none = "none"
move_report = "{minutes} {reminders} {skipped} {changed} {habits} {facts} {left_out} \
{documents} {documents_new} {notes} {notes_new} {not_imported}"
restore_rollback = " rollback"
restore_report = "{generation}{snapshot_at}{hours}{hidden}{shown}{unmatched}{not_read}{recreated}{set_aside}\
{not_sent}{skipped}{messages}{members}{rollback}"
resume_button = "Resume"
not_yet = "later"
model_gone = "gone {model}"
model_gone_unlisted = "unlisted {model} {klepa} {config}"
model_switching = "to {model}"
model_switch_failed = "kept {model} {klepa} {config}"
check_updates_button = "check"
updates_none = "none {version}"
updates_unknown = "unknown"
updates_unknown_no_daily = "unknown"
release_offer = "out {version} {url}"
release_card = "card {version} {news}"
release_new = "new {news} {url}"
release_nothing = "nothing {url}"
release_safer = "safer {url}"
release_unsaid = "there {url}"
release_looking = "looking {version}"
service_bot_refused = "refused {path} {klepa} {config}"
service_bot_taken = "taken"
service_bot_unread = "unread {path} {klepa} {config}"
service_bot_same = "same {path} {klepa} {config}"
service_bot_unbound = "unbound {klepa} {config}"
upgrade_button = "up"
upgrade_later_button = "later"
upgrade_starting = "starting {version}"
upgrade_later = "later"
upgrade_not_started = "not started {version} {klepa} {config}"
upgrade_current = "current {version}"
upgrade_running = "running"
upgrade_done = "done {version}"
upgrade_done_paused = "done, paused {version}"
upgrade_not_done = "not done {version} {log}"
upgrade_limited = "limited {version} {until} {klepa} {config}"
upgrade_rolled_back = "back {version} {previous} {since} {log}"
upgrade_stuck = "stuck {version} {log} {klepa} {config}"
button_expired = "expired"
all_good = "good"
attention = "attention"
card_months = "months"
card_moment = "moment {day} {month} {time}"
card_checked = "checked {at}"
card_last_message = "last_message {at}"
card_copy = "copy {at}"
card_disk = "disk {gb}"
card_pending = "pending {count}"
card_forgets = "forgets {count}"
card_restore = "restore {generation} {seq} {hash}"
card_more = "more {count}"
card_restart = "restart {klepa} {config}"
trouble_documents = "documents"
trouble_documents_full = "full"
trouble_documents_denied = "denied {interpreter}"
trouble_documents_timeout = "timeout"
trouble_copies = "copies {count}"
trouble_unknown = "unknown {count}"
trouble_undelivered = "undelivered {count}"
trouble_unread = "unread {count}"
trouble_snapshot_broken = "snapshot_broken"
trouble_snapshot_old = "snapshot_old"
trouble_host_starting = "host_starting"
trouble_host_hold = "host_hold"
trouble_host_paused = "host_paused"
trouble_telegram_slow = "telegram_slow"
trouble_host_stopped = "host_stopped"
trouble_watchdog = "watchdog {at} {klepa} {config}"
trouble_inbox = "inbox {count}"
trouble_stuck = "stuck {count}"
trouble_disk = "disk {gb} {need}"
trouble_sleep = "sleep"
trouble_full_path_failed = "full_path_failed {step}"
trouble_full_path_stale = "full_path_stale {at}"
trouble_full_path_waited = "full_path_waited {runs}"
trouble_blocked = "blocked {people}"
attention_head = "head"
attention_unread = "{name} {when}"
attention_unread_private = "{person} {when}"
attention_unnamed = "unnamed"
attention_undelivered = "{person} {when}"
attention_somebody = "somebody"
attention_more = "{count}"
attention_unread_hint = "hint"
attention_repeat = "repeat"
attention_set_aside_button = "aside"
attention_set_aside_done = "aside {count}"
full_path_step_save = "save"
full_path_step_read = "read"
full_path_step_find = "find"
full_path_step_delete = "delete"
alert_documents_unavailable = "docs"
alert_documents_full = "full"
alert_silence = "silence {count}"
alert_notes_gone = "notes gone {people}"
alert_repair_done = "repaired {reason}"
alert_repair_gave_up = "gave up {reason} {attempts}"
alert_voice_no_transcript = "kept {days} {until}"
watchdog_down = "down"
watchdog_hung_restarted = "hung"
watchdog_looping = "looping"
watchdog_back = "back"
alert_documents_timeout = "timeout {interpreter}"
alert_permission_denied = "denied {interpreter}"
alert_channel_dead = "dead {error}"
alert_snapshot_failed = "snapshot"
alert_notes_not_saved = "notes {count}"
alert_privacy_mirror_failed = "privacy"
alert_full_path_failed = "full path {step}"
alert_member_blocked = "blocked {person}"
alert_restarted = "restarted"
alert_album_private_after_copy = "album {count}"
alert_host_failed = "host {reason}"
alert_host_silent = "silent"
alert_host_slow = "slow"
alert_host_exited = "exited"
alert_host_crashing = "crashing"
alert_host_crashes_over = "crashes over"
alert_host_crashes_go_on = "crashes go on"
alert_host_request_refused = "request {reason}"
alert_host_conversation_begun_anew = "anew {reason}"
alert_channel_lost_paused = "lost {klepa} {config}"
alert_host_turn_failed = "turn {reason} {klepa} {config}"
alert_host_turn_refused = "refused {reason}"
alert_names_unread = "names {klepa} {config}"
alert_service_peek_full = "full {klepa} {config}"
alert_spool_held = "held in {folder}"
alert_host_update_unread = "unread {shape}"
alert_tools_missing = "missing {tools} {klepa} {config}"
alert_tabs_unbound = "tabs"
alert_reactions_unseen = "reactions"
alert_host_model_auth = "token {klepa} {config}"
alert_host_model_unavailable = "model {reason}"
alert_host_model_limited = "until {until}"
alert_host_model_limited_open = "used up"
alert_egress_failed = "egress"
alert_processing_unavailable = "unread {missing}"
alert_memory_search_degraded = "keywords {command} {config}"
alert_web_search_no_key = "no key {command} {config}"
alert_notes_search_off = "off {klepa} {config}"
alert_module_missing = "gone {modules} {klepa} {config}"
alert_module_changed = "changed {modules} {klepa} {config}"
alert_module_data_emptied = "emptied {modules}"
module_card_ask = "card ask {title}"
module_card_update = "card update {title}"
module_card_stranger = "card stranger {title}"
module_card_stranger_update = "card stranger update {title}"
module_card_by = "card by {author} {source}"
module_card_author_says = "card author says {text}"
module_card_can = "card can"
module_card_can_connect = "card can connect {hosts}"
module_card_can_account = "card can account"
module_card_can_connect_mail = "module_card_can_connect_mail"
module_card_new_server = "module_card_new_server"
module_card_links_stay = "module_card_links_stay"
module_card_details_server = "module_card_details_server"
module_card_details_unchecked = "module_card_details_unchecked"
module_card_can_questions = "card can questions"
module_card_cannot = "card cannot"
module_card_cannot_offline = "card cannot offline"
module_card_trust = "card trust"
module_card_provider = "card provider {provider}"
module_card_new_hosts = "card new hosts {hosts}"
module_card_new_tools = "card new tools {tools}"
module_card_first_account = "module_card_first_account"
module_card_new_account = "card new account"
module_card_new_words = "card new words"
module_card_details = "card details {title} {version} {author} {source}"
module_card_details_own = "card details own"
module_card_details_source = "card details source {source}"
module_card_details_hosts = "card details hosts {hosts}"
module_card_details_no_hosts = "card details no hosts"
module_card_details_tenants = "card details tenants"
module_card_details_tools = "card details tools"
module_card_details_connect = "card details connect"
module_card_details_secret = "card details secret"
module_card_details_skills = "card details skills"
module_card_details_words = "card details words"
module_me_button = "me button"
module_all_button = "all button"
module_update_button = "update button"
module_no_button = "no button"
module_more_button = "more button"
module_installed_me = "installed me {title}"
module_installed_all = "installed all {title} {people}"
module_next_me = "next me {next}"
module_next_all = "next all {next}"
module_next_account = "next account {title}"
module_declined = "declined"
module_kept = "kept"
module_tool_read = "tool read"
module_tool_query = "tool query"
module_tool_mail_search = "mail search"
module_tool_mail_read = "mail read"
module_tool_mail_file = "mail file"
module_tool_weather_forecast = "weather forecast"
module_card_over = "card over {limit}"
module_over_line = "over line {person} {over}"
module_updated = "Done. {title} is updated to {version}."
module_card_changes = "module_card_changes"
module_card_changes_stranger = "module_card_changes_stranger"
module_card_changes_none = "module_card_changes_none"
module_card_changes_gaps = "module_card_changes_gaps"
module_card_changes_older = "module_card_changes_older {old}"
module_card_changes_more = "module_card_changes_more {count}"
module_card_quoted = "module_card_quoted {text}"
module_card_mark_skipped = "module_card_mark_skipped"
module_card_mark_installed = "module_card_mark_installed"
module_card_seen = "module_card_seen"
module_card_seen_stranger = "module_card_seen_stranger"
module_card_seen_nothing = "module_card_seen_nothing"
module_card_new_several = "module_card_new_several"
module_card_there = "module_card_there {version}"
module_skip_button = "Skip this version"
module_about_button = "About the module"
module_bring_button = "Update to {version}"
module_log_button = "All changes"
module_log_newer_button = "Newer"
module_log_older_button = "Older"
module_log = "module_log {title} {version}"
module_log_stranger = "module_log_stranger"
module_skipped = "module_skipped {title} {version} {old}"
module_way_back = "module_way_back {version}"
module_not_updated = "module_not_updated {title} {old}"
module_list_button = "Modules"
module_list = "🧩 Klepa's modules"
module_list_none = "There are no modules yet."
module_list_on = "On for: {people}"
module_list_off = "Off for everyone"
module_list_can_add = "Can be added:"
module_list_add_button = "Add: {title}"
module_list_more_button = "About: {title}"
module_lost = "The files of {title} are gone or changed, so Klepa does not use it. Install it anew."
module_card_details_stranger = "It is a stranger's module."
module_does_mail = "Klepa finds and reads mails when she is asked to."
module_does_mail_files = "Klepa finds and reads mails and opens the files in them when she is asked to."
module_does_weather = "Klepa looks up the weather forecast for the place you ask about."
module_does_rounds = "rounds"
module_does_links = "Klepa looks at a link somebody sends her, and tells what is there."
module_changed = "changed"
module_gone = "gone"
module_same = "same {title} {version}"
module_unusable = "unusable {klepa} {config}"
module_too_long = "too long {title}"
module_card_needed_by = "needed by {modules}"
module_card_needs = "needs {modules}"
module_needs_changed = "needs changed {title}"
module_too = "too {modules}"
module_needed = "needed {title} {modules}"
module_unneeded = "unneeded {modules} {klepa} {config}"
module_full = "full {title}"
module_on = "on {title} {person}"
module_off = "off {title} {person}"
module_links_title = "links title"
module_links_button = "links"
module_links_card = "links card {people}"
module_links_provider = "links to {provider}"
module_own_has = "has {person}"
module_own_has_not = "has not {person}"
module_own_on_button = "on {person}"
module_own_off_button = "off {person}"
module_links_on = "links on {person}"
module_links_off = "links off {person}"
module_web_search_title = "module web search title"
module_does_web_search = "module does web search"
module_own_soon = "module own soon {person}"
web_search_card = "web search card {month}"
web_search_connect_button = "web search connect button"
web_search_new_key_button = "web search new key button"
web_search_steps = "web search steps {klepa} {config} {word}"
web_search_key_taken = "web search key taken"
web_search_key_taken_left = "web search key taken left"
web_search_key_works = "web search key works"
web_search_key_new_works = "web search key new works"
web_search_key_unknown = "web search key unknown {word}"
web_search_key_refused = "web search key refused {word}"
web_search_key_failed = "web search key failed {word}"
web_search_key_among = "web search key among"
web_search_key_among_left = "web search key among left"
web_search_key_wait = "web search key wait {word}"
web_search_key_unasked = "web search key unasked"
web_search_key_unasked_left = "web search key unasked left"
web_search_key_own_chat = "web search key own chat"
web_search_key_own_chat_left = "web search key own chat left"
web_search_stopped = "web search stopped"
web_search_key_kept = "web search key kept"
web_search_on_soon = "web search on soon {person}"
web_search_on_now = "web search on now {people}"
web_search_on = "web search on {person}"
web_search_off = "web search off {person}"
web_search_unchanged = "web search unchanged"
module_rounds_title = "module_rounds_title"
module_rounds_button = "module_rounds_button"
module_rounds_card = "{people}"
module_rounds_provider = "{provider}"
module_rounds_offered = "{person}"
module_rounds_offers = "{person} {time}"
module_rounds_offer_button = "{person}"
module_rounds_back_button = "{person}"
module_rounds_on = "{person}"
module_rounds_asks = "{person}"
module_rounds_asks_later = "{person} {time}"
module_rounds_off = "{person}"
module_rounds_taken_back = "{person}"
module_removed = "removed {title}"
module_unknown = "unknown"
module_failed = "failed"
alert_reading_stuck = "stuck"
alert_reader_reset_failed = "no reset {klepa} {config}"
alert_talk_reset_failed = "no new talk {klepa} {config}"
alert_notes_still_off = "notes off {klepa} {config}"
alert_jobs_not_starting = "no jobs {klepa} {config}"
alert_botapi_down = "d"
alert_notice_set_aside = "aside"
alert_topics_unavailable = "topics off"
service_mark = "mark "
"""


def test_shipped_locales():
    assert {"en", "ru", "sr", "uk"} <= set(available_locales())


@pytest.mark.parametrize(
    ("rule", "n", "category"),
    [
        ("one-other", 1, "one"),
        ("one-other", 2, "other"),
        ("one-other", 21, "other"),
        ("one-few-many", 1, "one"),
        ("one-few-many", 3, "few"),
        ("one-few-many", 5, "many"),
        ("one-few-many", 11, "many"),
        ("one-few-many", 12, "many"),
        ("one-few-many", 21, "one"),
        ("one-few-many", 22, "few"),
        ("one-few-many", 111, "many"),
        ("one-few-other", 1, "one"),
        ("one-few-other", 4, "few"),
        ("one-few-other", 5, "other"),
        ("one-few-other", 14, "other"),
        ("one-few-other", 21, "one"),
    ],
)
def test_plural_categories(rule, n, category):
    assert plural_category(rule, n) == category


def test_english_texts():
    en = load_locale("en")
    assert "again" in en.text("message_lost")
    assert en.shared_folder == "Shared"
    assert "just for me" in en.private_keywords


@pytest.mark.parametrize("code", ["../en", "EN", "", "e n", "en/../ru", None])
def test_bad_locale_codes_are_refused(code):
    with pytest.raises(LocaleError):
        load_locale(code)


def test_unknown_locale_is_refused():
    with pytest.raises(LocaleError, match="unknown locale"):
        load_locale("xx")


def test_a_packaged_locale_is_read_once(monkeypatch, tmp_path):
    """#1260: thirty lists of words are each made of every locale."""
    first = load_locale("en")
    monkeypatch.setattr("klepa_core.locale.tomllib.loads", lambda text: pytest.fail("read again"))
    assert load_locale("en") is first


def test_complete_locale_from_a_directory_loads(tmp_path):
    (tmp_path / "xx.toml").write_text(COMPLETE, encoding="utf-8")
    assert load_locale("xx", directory=tmp_path).shared_folder
    assert load_locale("xx", directory=tmp_path).cancel_words == ("cancel", "stop")  # compared case-blind


@pytest.mark.parametrize("code", available_locales())
def test_each_language_names_words_that_point_at_something(code):
    """#728: single words, compared case-blind, and every language's count for everybody."""
    words = load_locale(code).pointing
    assert words
    assert all(word == word.casefold() and word.isalpha() for word in words)
    assert set(words) <= pointing_words()


def test_the_words_a_fact_may_differ_by_are_checked(tmp_path):
    """#1034: a list that is misspelt would be one that is empty, and Core more cautious than it says."""
    for lists in ('mine = ["my"]', 'me = "my"', 'me = ["My"]', "me = [1]"):
        (tmp_path / "xx.toml").write_text(f"{COMPLETE}\n[own_words]\n{lists}\n", encoding="utf-8")
        with pytest.raises(LocaleError, match="own_words"):
            load_locale("xx", directory=tmp_path)
    (tmp_path / "xx.toml").write_text(f'{COMPLETE}\n[own_words]\nme = ["my"]\n', encoding="utf-8")
    assert load_locale("xx", directory=tmp_path).own_words == {"me": ("my",)}
    for code in available_locales():
        assert set(load_locale(code).own_words) == set(OWN_WORDS)


def test_a_locale_without_cancel_words_is_refused(tmp_path):
    (tmp_path / "xx.toml").write_text(COMPLETE.replace('words = ["Cancel", "stop"]', "words = []"), encoding="utf-8")
    with pytest.raises(LocaleError, match=r"cancel\.words"):
        load_locale("xx", directory=tmp_path)


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        (lambda t: t.replace('failed = "f"\n', ""), "failed"),
        (lambda t: t.replace('hold = "g"\n', ""), "hold"),
        (lambda t: t.replace('plural = "one-other"', 'plural = "one-few-many"'), "few"),
        (lambda t: t.replace('private_keywords = ["just for me"]', "private_keywords = []"), "private_keywords"),
        (lambda t: t.replace('plural = "one-other"', 'plural = "dual"'), "plural"),
        (lambda t: t.replace('original_failed = "not sent: {name}"', 'original_failed = "not sent"'), "needs {name}"),
        (
            lambda t: t.replace('original_failed = "not sent: {name}"', 'original_failed = "{name} {file}"'),
            "placeholder",
        ),
    ],
)
def test_incomplete_locale_is_refused(tmp_path, mutation, message):
    (tmp_path / "xx.toml").write_text(mutation(COMPLETE), encoding="utf-8")
    with pytest.raises(LocaleError, match=message):
        load_locale("xx", directory=tmp_path)


def test_english_service_texts():
    en = load_locale("en")
    assert en.service_text("status_button") == "Status"
    assert en.service_text("card_restore", generation=3, seq=2, hash="0f0f0f0f") == (
        "To restore on another Mac:\nsnapshot 3, journal 2 0f0f0f0f"
    )
    denied = en.service_text("alert_permission_denied", interpreter="/Applications/X")
    assert "/Applications/X" in denied


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        (lambda t: t.replace('status_button = "Status"\n', ""), "service.status_button"),
        (lambda t: t.replace('pause_button = "Pause"\n', ""), "service.pause_button"),
        (lambda t: t.replace('trouble_sleep = "sleep"\n', ""), "service.trouble_sleep"),
        (lambda t: t.replace("{generation} {seq} {hash}", "{generation} {hash}"), "needs {seq}"),
        (lambda t: t.replace("{people}", ""), "needs {people}"),
        (lambda t: t.replace("{need}", ""), "needs {need}"),
        (lambda t: t.replace('watchdog_back = "back"\n', ""), "service.watchdog_back"),
        (lambda t: t.replace('alert_host_failed = "host {reason}"', 'alert_host_failed = "host"'), "needs {reason}"),
        (
            lambda t: t.replace(
                'alert_host_model_unavailable = "model {reason}"', 'alert_host_model_unavailable = "m"'
            ),
            "needs {reason}",
        ),
        (lambda t: t.replace('"denied {interpreter}"', '"denied"'), "needs {interpreter}"),
        (lambda t: t.replace('trouble_sleep = "sleep"', 'trouble_sleep = "{surprise}"'), "unknown placeholder"),
    ],
)
def test_incomplete_service_texts_are_refused(tmp_path, mutation, message):
    (tmp_path / "xx.toml").write_text(mutation(COMPLETE), encoding="utf-8")
    with pytest.raises(LocaleError, match=message):
        load_locale("xx", directory=tmp_path)


def test_progress_texts_choose_the_plural_form_of_the_total():
    en = load_locale("en")
    assert en.progress("read", total=1) == "📄 read 1 page"
    assert en.progress("reading", done=3, total=27) == "📄 reading: 3 of 27 pages…"
    assert en.progress("read", total=6, photos=True) == "📄 read 6 photos"


def test_every_locale_has_every_progress_text_and_form():
    for code in available_locales():
        locale = load_locale(code)
        for key in ("reading", "read", "partly", "stopped"):
            for total in (1, 2, 5, 21):
                for photos in (False, True):
                    text = locale.progress(key, total=total, done=1, failed=1, photos=photos)
                    assert str(total) in text
                    assert "{" not in text


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        (lambda t: t.replace('pages_of = { one = "page", other = "pages" }\n', ""), r"progress\.pages_of"),
        (lambda t: t.replace('photos = { one = "photo", other = "photos" }', 'photos = { one = "photo" }'), "photos"),
        (lambda t: t.replace('read = "read {total} {units}"', 'read = "read {units}"'), r"progress\.read"),
        (lambda t: t.replace('stopped = "stopped at {done} of {total} {of_units}"\n', ""), r"progress\.stopped"),
    ],
)
def test_a_locale_missing_a_progress_text_or_form_is_refused(tmp_path, mutation, message):
    (tmp_path / "xx.toml").write_text(mutation(COMPLETE), encoding="utf-8")
    with pytest.raises(LocaleError, match=message):
        load_locale("xx", directory=tmp_path)


def test_serbian_counts_take_the_paucal_after_od():
    """Review: "od 3 strane", "od 3 fotografije" (the final review's minor, re-graded: text people read)."""
    sr = load_locale("sr")
    assert sr.progress("reading", done=1, total=3).endswith("od 3 strane…")
    assert sr.progress("reading", done=1, total=3, photos=True).endswith("od 3 fotografije…")
    assert sr.progress("reading", done=1, total=7).endswith("od 7 strana…")


@pytest.mark.parametrize("code", ["en", "ru", "uk", "sr"])
def test_the_model_auth_alert_fits_both_providers(code):
    from klepa_core.locale import load_locale

    text = load_locale(code).service_text("alert_host_model_auth")
    assert "setup-token" in text
    assert "ChatGPT" in text
    assert "host login --config" in text


@pytest.mark.parametrize(
    ("months", "message"),
    [
        ('[months]\n"1" = ["january"]\n', "twelve months"),
        (
            "[months]\n" + "".join(f'"{n}" = ["{"x" * n}"]\n' for n in range(1, 12)) + '"12" = ["dec."]\n',
            "without its dot",
        ),
        ("[months]\n" + "".join(f'"{n}" = ["{"x" * n}"]\n' for n in range(1, 12)) + '"12" = ["Dec"]\n', "lower-case"),
    ],
)
def test_a_locales_months_must_be_twelve_lists_of_plain_words(tmp_path, months, message):
    """#429: the words that back a yearless date; a broken list fails the locale, not a date later."""
    (tmp_path / "xx.toml").write_text(COMPLETE + "\n" + months, encoding="utf-8")
    with pytest.raises(LocaleError, match=message):
        load_locale("xx", directory=tmp_path)


@pytest.mark.parametrize("code", available_locales())
def test_every_locale_has_words_of_secrets_and_of_units(code):  # #1031
    assert len(load_locale(code).secrets) >= 4
    assert len(load_locale(code).units) >= 4
