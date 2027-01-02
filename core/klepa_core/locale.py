"""Language data for everything Core says itself and for private caption keywords.

The words live in locales/<code>.toml. This module only picks a file, checks that it is complete
and chooses the plural form; it holds no words of its own.
"""

from __future__ import annotations

import dataclasses
import functools
import re
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from importlib import resources
from importlib.resources.abc import Traversable
from pathlib import Path
from typing import Any

from .instance import GENERIC_COMMAND

TEXT_KEYS = (
    "start",
    "no_commands",
    "unsupported",
    "too_large",
    "too_large_local",
    "big_file_downloading",
    "album_left_shared",
    "failed",
    "hold",
    "limited",  # #1164: the account's usage limit is used up; the owner's words are the service texts
    "limited_open",
    "limited_long",
    "closed_channel",  # #557: written to while OpenClaw's channel is closed
    "turn_failed",
    "turn_failed_owner",
    "spooled",
    "message_lost",
    "answer_unsure",
    "link_secret",
    "link_ok",
    "link_refused",
    "link_failed",
    "link_mistyped",
    "link_stopped",
    "link_late",
    "link_gone",
    "link_not_taken",
    "link_delete_it",
    "link_held",
    "link_secret_deleted",
    "link_ok_mail",
    "link_ok_more",  # #1173: a further account of theirs
    "link_ok_mail_more",
    "link_there",
    "link_full",
    "link_refused_mail",
    "link_refused_mail_other",
    "link_early",
    "link_changed",
    "link_address_ask",
    "link_address_slip",
    "link_wrong_letters",
    "link_wrong_signs",
    "link_wrong_words",
    "link_wrong_gone",
    "link_wrong_capitals",
    "link_wrong_again",
    "link_refused_capital",
    "link_file_picture",
    "link_file",
    "link_file_other",
    "link_server_known",
    "link_server_guess",
    "link_server_yes",
    "link_server_no",
    "link_server_dropped",
    "link_server_near",
    "link_server_later",
    "link_server_browser",
    "link_server_no_imap",
    "link_server_home",
    "link_server_none",
    "mail_whose",
    "mail_whose_all",
    "mail_whose_mine",
    "mail_whose_told_all",
    "mail_whose_told_mine",
    "mail_whose_late",
    "mail_paper",
    "mail_from_unknown",
    "mail_unknown",
    "mail_says",
    "mail_held",
    "mail_held_ask",
    "mail_bill_yes",
    "mail_bill_stay",
    "mail_held_told_yes",
    "mail_held_told_stay",
    "mail_bill",
    "mail_bill_named",
    "mail_bill_nameless",
    "mail_bill_until",
    "mail_bill_other_account",
    "mail_bill_no_account",
    "mail_bill_ask",
    "mail_bill_all",
    "mail_bill_mine",
    "mail_bill_no",
    "mail_bill_refused",
    "mail_bill_back",
    "mail_kind_bill",
    "mail_kind_receipt",
    "mail_kind_ticket",
    "mail_kind_contract",
    "mail_kind_certificate",
    "mail_kind_other",
    "link_help_gmail",
    "link_help_yandex",
    "link_help_icloud",
    "link_help_mailru",
    "link_help_other",
    "link_steps_gmail",
    "link_steps_yandex",
    "link_steps_icloud",
    "link_steps_mailru",
    "link_steps_other",
    "conversation_reset",
    "skipped",  # #323: what waited through a long pause is not answered
    "original_failed",
    "forget_unsure",
    "day_notes_notice",
    "reactions_notice",  # #1255
    "forget_many",  # #627: more lines of a forgotten thing in the notes than go by themselves
    "forget_many_button",
    "migrated_by",
    "reminder_fire",
    "reminder_no_words",
    "plan_no_words",
    "reminder_when",
    "reminder_from",
    "reminder_late",
    "reminder_missed",
    "reminder_duplicate",
    "reminder_set",
    "reminder_ask",
    "reminder_button",
    "reminder_not_set",
    "reminder_not_set_dropped",
    "reminder_not_set_done",
    "reminder_for_you",
    "reminder_for_both",
    "reminder_cancelled_by",
    "reminder_changed_by",
    "reminder_changed_now",
    "reminder_restored_by",
    "bill_dropped_by",
    "bill_restored_by",
    "bill_taken_by",
    "reminder_done_button",
    "reminder_later_button",
    "week_head",  # stage 4b part 3: the Monday summary's template
    "week_empty",
    "week_left_head",
    "week_weekdays",
    "week_deadline",
    "week_expected",
    "week_expected_other",
    "about_day",
    "summary_every_day_until",  # bills PR 3: the month and week summaries over items
    "summary_often_until",
    "summary_more",
    "summary_awaited",
    "month_head",
    "month_head_late",
    "month_empty",
    "fact_moved",  # bills PR 2a: a deadline moved with its document
    "kept_lost",  # #1120
    "find_from",  # #638: Core's own lines of the rounds
    "find_new_sender",
    "find_link_ended",
    "rounds_on",
    "rounds_offer",
    "rounds_at_one",
    "rounds_at_two",
    "rounds_at_three",
    "rounds_about",
    "rounds_sees",
    "rounds_sees_also",
    "rounds_search",
    "rounds_net",
    "rounds_alone",
    "rounds_words",
    "rounds_ask",
    "rounds_on_button",
    "rounds_not_button",
    "rounds_begun",
    "rounds_today",
    "rounds_tomorrow",
    "rounds_later",
    "rounds_not_now",
    "rounds_taken",
    "rounds_restored",
    "rounds_wishes",
    "rounds_ask_again",
    "watch_taken",
    "watch_restored",
    "watch_go_on",
    "watch_no_need",
    "watch_goes_on",
    "watch_stopped",
    "find_do_down",
    "find_do_remind",
    "find_do_show",
    "find_useful",
    "find_not",
    "find_what",
    "find_only_this",
    "find_no_site",
    "find_no_sender",
    "find_no_sort",
    "find_no_such",
    "find_no_wish",
    "find_said_this",
    "find_said_site",
    "find_said_sender",
    "find_said_sort",
    "find_said_wish",
    "find_undo",
    "find_undone",
    "find_rather_not",
    "find_sort_changed",
    "find_sort_will_not_work",
    "find_sort_weather",
    "find_sort_deadline",
    "find_sort_runs_out",
    "find_sort_missing",
    "find_sort_awaited",
    "find_sort_bill",
    "find_sort_delivery",
    "find_sort_two_at_once",
    "find_sort_needed",
    "find_sort_nice_to_have",
    "fact_back_button",
    "family_list",
    "fact_moved_back",
    "fact_reminder_dropped",
    "fact_button_off",
    "filed_added",  # bills PR 2a: what a fresh filing did
    "filed_added_paid",  # paid before the notice went (#784)
    "filed_closed",
    "filed_period",
    "nudge_header",
    "nudge_line",
    "nudge_periods",
    "nudge_and",
    "nudge_paid_button",
    "nudge_paid_alone",
    "nudge_already",
    "filed_more",
    "filed_no_button",
    "filed_no_alone",
    "filed_dropped_by",
    "filed_already",
    "filed_kept",
    "filed_kept_quotes",
    "filed_kept_yours",
    "filed_kept_theirs",
    "filed_kept_ours",
    "days_today",
    "days_tomorrow",
    "days_day",
    "days_month",
    "days_more",
    "day_plain",
    "day_on",
    "day_today",
    "day_at",
    "day_from",
    "day_from_second",  # "from the 2nd" has a word of its own in some languages
    "day_span",
    "day_repeats",
    "day_repeats_until",
    "filed_moved",
    "filed_new_reminders",
    "filed_new_due",
    "filed_remind_you",
    "filed_remind_who",
    "filed_remind_several",
    "filed_remind_none",
    "filed_remind_not_you",
    "filed_yours_off",  # #921
    "filed_not_yours",
    "filed_moved_of",
    "filed_reminders_of",
    "filed_not_yours_of",
    "filed_reminds",
    "unfiled",  # #646: what Klepa could not finish filing
    "unfiled_named",
    "pay_yes_button",
    "pay_no_button",
    "month_names",
    "catchup_header",  # #680: the catch-up in counts (with COUNT_KEYS)
    "catchup_paid_one",
    "catchup_paid_all",
    "catchup_month",
    "catchup_waiting",
    "catchup_period",
    "catchup_alone",
    "catchup_closed",
    "catchup_added",
    "catchup_added_too",
    "catchup_ask",
    "interim_listening",
    "interim_reading",
    "interim_listened",
    "interim_read",
    "interim_unread",
    "interim_later",
    "interim_cancelled",
    "cancelled_named",
    "cancel_button",
    "cancel_which",
    "cancel_all",
    "button_expired",
    "topic_chat",
    "topic_service",
    "topic_unknown",
    "label_voice",
    "label_photo",
    "label_video",
    "label_file",
    "draft_built",
    "draft_failed",
    "draft_too_large",
    "draft_name",
    "draft_name_version",
    "draft_name_titled",
    "draft_name_titled_version",
    "workflow_done",
    "workflow_already_done",
    "workflow_unavailable",
    "workflow_forwarded",
    "workflow_remind_text",
    "workflow_step_label",
    "workflow_step_label_kept",
    "workflow_step_send",
    "workflow_step_remind",
    "workflow_step_waiting",
    "workflow_step_no_date",
    "workflow_step_pack",
    "workflow_step_not_found",
    "workflow_step_summary",
    "workflow_step_refused",
    "workflow_kind_label",
    "workflow_kind_send",
    "workflow_kind_remind",
    "workflow_kind_pack",
    "workflow_kind_summary",
    "workflow_plan_label",
    "workflow_plan_send",
    "workflow_plan_remind",
    "workflow_plan_pack",
    "workflow_plan_summary",
    "workflow_when_document",
    "workflow_when_request",
    "workflow_card",
    "workflow_yes",
    "workflow_no",
    "workflow_sent_for_approval",
    "workflow_approved",
    "workflow_rejected",
    "workflow_offer",
    "workflow_offer_button",
    "workflow_changed",
    "workflow_back_card",
    "workflow_back_button",
    "workflow_rolled_back",
    "workflow_summary",
    "workflow_summary_empty",
)
TEXT_FIELDS: dict[str, tuple[str, ...]] = {
    "limited": ("until",),
    "limited_long": ("until",),
    "forget_many": ("when", "lines"),
    "forget_many_button": ("lines",),
    "reminder_changed_by": ("who", "text", "when"),
    "reminder_changed_now": ("who", "text"),
    "filed_kept": ("name", "why"),
    "filed_kept_yours": ("when",),
    "filed_kept_theirs": ("who", "when"),
    "filed_kept_ours": ("when",),
    "days_today": ("times",),
    "days_day": ("day",),
    "days_month": ("days", "month"),
    "days_more": ("when",),
    "day_plain": (
        "day",
        "month",
    ),
    "day_on": ("day",),
    "day_at": (
        "day",
        "time",
    ),
    "day_from": ("day",),
    "day_from_second": ("day",),
    "day_span": (
        "first",
        "last",
    ),
    "day_repeats": ("when",),
    "day_repeats_until": ("when", "last"),
    "filed_moved": (
        "name",
        "when",
    ),
    "filed_new_reminders": (
        "name",
        "when",
    ),
    "filed_new_due": (
        "name",
        "when",
    ),
    "filed_remind_you": ("when",),
    "filed_remind_several": ("who", "when"),
    "filed_remind_who": (
        "who",
        "when",
    ),
    "filed_yours_off": ("who",),
    "filed_not_yours": ("name",),
    "filed_moved_of": ("sent", "name", "when"),
    "filed_reminders_of": ("sent", "name"),
    "filed_not_yours_of": ("sent", "name"),
    "filed_reminds": ("times",),
    "unfiled_named": ("files",),
    "cancelled_named": ("what",),
    "link_ok": ("title",),
    "link_refused": ("title", "help", "word"),
    "link_failed": ("title", "help", "word"),
    "link_mistyped": ("title", "help", "word"),
    "link_gone": ("title",),
    "link_ok_more": ("title", "accounts"),
    "link_ok_mail_more": ("accounts",),
    "link_there": ("address",),
    "link_full": ("most",),
    "link_refused_mail": ("server", "help", "word"),
    "link_refused_mail_other": ("server", "login", "help", "word"),
    "link_changed": ("title",),
    "link_address_ask": ("address",),
    "link_address_slip": ("wrong", "address"),
    "link_wrong_letters": ("count", "needed"),
    "link_wrong_signs": ("needed",),
    "link_wrong_again": ("word",),
    "link_file_picture": ("word",),
    "link_file": ("word",),
    "link_file_other": ("word",),
    "link_server_known": ("address", "server"),
    "link_server_guess": ("address", "server"),
    "link_server_near": ("near", "domain"),
    "link_server_none": ("address",),
    "mail_whose": ("paper", "sender"),
    "mail_whose_told_all": ("paper",),
    "mail_whose_told_mine": ("paper",),
    "mail_whose_late": ("paper",),
    "mail_paper": ("kind", "name"),
    "mail_from_unknown": ("name",),
    "mail_says": ("sender", "line"),
    "mail_held": ("paper", "sender"),
    "mail_held_told_yes": ("paper",),
    "mail_held_told_stay": ("paper",),
    "mail_bill": ("bill", "sender"),
    "mail_bill_named": ("name",),
    "mail_bill_until": ("bill", "day"),
    "mail_bill_refused": ("paper",),
    "link_steps_gmail": ("word",),
    "link_steps_yandex": ("word",),
    "link_steps_icloud": ("word",),
    "link_steps_mailru": ("word",),
    "link_steps_other": ("word",),
    "original_failed": ("name",),
    "topic_unknown": ("tab",),
    "album_left_shared": ("count",),
    "draft_built": ("n",),
    "draft_name": ("date",),
    "draft_name_version": ("date", "version"),
    "draft_name_titled": ("title", "date"),
    "draft_name_titled_version": ("title", "date", "version"),
    "fact_moved": ("text", "date"),
    "kept_lost": ("papers",),
    "find_from": ("source",),
    "find_link_ended": ("title",),
    "rounds_offer": ("owner",),
    "watch_restored": ("sites",),
    "rounds_at_one": ("one",),
    "rounds_at_two": (
        "one",
        "two",
    ),
    "rounds_at_three": ("one", "two", "three"),
    "rounds_about": ("times",),
    "rounds_sees_also": ("also",),
    "rounds_begun": ("first",),
    "rounds_today": ("time",),
    "rounds_tomorrow": ("time",),
    "rounds_later": ("moment",),
    "find_no_sort": ("what",),
    "find_said_site": ("site",),
    "find_said_sender": ("sender",),
    "find_said_sort": ("what",),
    "fact_moved_back": ("date",),
    "catchup_header": ("n",),
    "catchup_paid_one": ("month",),
    "catchup_paid_all": ("month",),
    "catchup_month": ("month",),
    "catchup_waiting": ("items",),
    "catchup_period": ("text", "period"),
    "catchup_alone": ("items",),
    "catchup_closed": ("items",),
    "catchup_added": ("items",),
    "catchup_added_too": ("items",),
    "workflow_done": ("name", "steps"),
    "workflow_already_done": ("name",),
    "workflow_unavailable": ("name",),
    "workflow_forwarded": ("sender", "name", "file"),
    "workflow_remind_text": ("file", "date"),
    "workflow_step_label": ("label",),
    "workflow_step_label_kept": ("label",),
    "workflow_step_send": ("who",),
    "workflow_step_remind": ("when",),
    "workflow_step_pack": ("item",),
    "workflow_step_not_found": ("item",),
    "workflow_step_summary": ("on",),
    "workflow_step_refused": ("step",),
    "workflow_plan_label": ("label",),
    "workflow_plan_send": ("who",),
    "workflow_plan_remind": ("who", "days"),
    "workflow_plan_pack": ("items",),
    "workflow_plan_summary": ("on",),
    "workflow_card": ("name", "version", "when", "steps"),
    "workflow_sent_for_approval": ("name", "who"),
    "workflow_approved": ("name", "version"),
    "workflow_rejected": ("name", "version"),
    "workflow_offer": ("name", "steps"),
    "workflow_changed": ("name",),
    "workflow_back_card": ("name", "version"),
    "workflow_rolled_back": ("name", "version"),
    "workflow_summary": ("name", "year", "count", "items"),
    "workflow_summary_empty": ("name", "year"),
}
SERVICE_FIELDS: dict[str, tuple[str, ...]] = {
    "status_button": (),
    "pause_button": (),
    "restore_done_button": (),  # stage 4c part 4B: the HOLD of restore
    "restore_left": (),
    "restore_none": (),
    "move_report": (  # stage 6; what was imported (#457)
        "minutes",
        "reminders",
        "skipped",
        "changed",
        "habits",
        "facts",
        "left_out",
        "documents",
        "documents_new",
        "notes",
        "notes_new",
        "not_imported",
    ),
    "restore_rollback": (),
    "restore_report": (
        "generation",
        "snapshot_at",
        "hours",
        "hidden",
        "shown",
        "unmatched",
        "not_read",
        "recreated",
        "set_aside",
        "not_sent",
        "skipped",
        "messages",
        "members",
        "rollback",
    ),
    "resume_button": (),
    "not_yet": (),
    "model_gone": ("model",),  # the owner picks the next model from the account's (2026-12-08)
    "model_gone_unlisted": ("model", "klepa", "config"),
    "model_switching": ("model",),
    "model_switch_failed": ("model", "klepa", "config"),
    "check_updates_button": (),  # #1293: the owner's own look, and what it found
    "updates_none": ("version",),
    "updates_unknown": (),
    "updates_unknown_no_daily": (),  # with schedule.release_check_at off
    "release_offer": ("version", "url"),
    "release_card": ("version", "news"),  # #1267: `news` is one of the next four
    "release_new": ("news", "url"),
    "release_nothing": ("url",),
    "release_safer": ("url",),
    "release_unsaid": ("url",),
    "release_looking": ("version",),  # said at once to who asked, when the words take longer
    "service_bot_refused": ("path", "klepa", "config"),  # #228: these four go through the family bot
    "service_bot_taken": (),
    "service_bot_unread": ("path", "klepa", "config"),
    "service_bot_same": ("path", "klepa", "config"),
    "service_bot_unbound": ("klepa", "config"),  # #903: so does this one
    "upgrade_button": (),
    "upgrade_later_button": (),
    "upgrade_starting": ("version",),
    "upgrade_later": (),
    "upgrade_not_started": ("version", "klepa", "config"),
    "upgrade_current": ("version",),
    "upgrade_running": (),
    "upgrade_done": ("version",),
    "upgrade_done_paused": ("version",),
    "upgrade_not_done": ("version", "log"),
    "upgrade_limited": ("version", "until", "klepa", "config"),
    "upgrade_rolled_back": ("version", "previous", "since", "log"),
    "upgrade_stuck": ("version", "log", "klepa", "config"),
    "button_expired": (),
    "alert_topics_unavailable": (),
    "service_mark": (),
    "all_good": (),
    "attention": (),
    "card_months": (),
    "card_moment": ("day", "month", "time"),
    "card_checked": ("at",),
    "card_last_message": ("at",),
    "card_copy": ("at",),
    "card_disk": ("gb",),
    "card_pending": ("count",),
    "card_forgets": ("count",),
    "card_restore": ("generation", "seq", "hash"),
    "card_more": ("count",),
    "card_restart": ("klepa", "config"),
    "trouble_documents": (),
    "trouble_documents_full": (),
    "trouble_documents_denied": ("interpreter",),
    "trouble_documents_timeout": (),
    "trouble_copies": ("count",),
    "trouble_unknown": ("count",),
    "trouble_undelivered": ("count",),
    "trouble_unread": ("count",),
    "trouble_snapshot_broken": (),
    "trouble_snapshot_old": (),
    "trouble_host_starting": (),
    "trouble_host_hold": (),
    "trouble_host_paused": (),
    "trouble_host_stopped": (),
    "trouble_telegram_slow": (),
    "trouble_watchdog": ("at", "klepa", "config"),
    "trouble_inbox": ("count",),
    "trouble_stuck": ("count",),
    "trouble_disk": ("gb", "need"),
    "trouble_sleep": (),
    "trouble_full_path_failed": ("step",),
    "trouble_full_path_stale": ("at",),
    "trouble_full_path_waited": ("runs",),
    "trouble_blocked": ("people",),
    "attention_head": (),
    "attention_unread": ("name", "when"),
    "attention_unread_private": ("person", "when"),
    "attention_unnamed": (),
    "attention_undelivered": ("person", "when"),
    "attention_somebody": (),
    "attention_more": ("count",),
    "attention_unread_hint": (),
    "attention_repeat": (),
    "attention_set_aside_button": (),
    "attention_set_aside_done": ("count",),
    "full_path_step_save": (),
    "full_path_step_read": (),
    "full_path_step_find": (),
    "full_path_step_delete": (),
    "alert_documents_unavailable": (),
    "alert_documents_full": (),
    "alert_documents_timeout": ("interpreter",),
    "alert_permission_denied": ("interpreter",),
    "alert_channel_dead": ("error",),
    "alert_snapshot_failed": (),
    "alert_notes_not_saved": ("count",),
    "alert_privacy_mirror_failed": (),
    "alert_full_path_failed": ("step",),
    "alert_member_blocked": ("person",),
    "alert_restarted": (),
    "alert_silence": ("count",),
    "alert_notes_gone": ("people",),
    "alert_repair_done": ("reason",),
    "alert_repair_gave_up": ("reason", "attempts"),
    "alert_voice_no_transcript": ("days", "until"),  # #392
    "watchdog_down": (),
    "watchdog_hung_restarted": (),
    "watchdog_looping": (),
    "watchdog_back": (),
    "alert_album_private_after_copy": ("count",),
    "alert_host_failed": ("reason",),
    "alert_host_request_refused": ("reason",),
    "alert_host_conversation_begun_anew": ("reason",),
    "alert_channel_lost_paused": ("klepa", "config"),
    "alert_host_turn_failed": ("reason", "klepa", "config"),
    "alert_host_turn_refused": ("reason",),
    "alert_names_unread": ("klepa", "config"),
    "alert_service_peek_full": ("klepa", "config"),
    "alert_spool_held": ("folder",),
    "alert_host_update_unread": ("shape",),
    "alert_tools_missing": ("tools", "klepa", "config"),
    "alert_tabs_unbound": (),
    "alert_reactions_unseen": (),
    "alert_host_model_auth": ("klepa", "config"),
    "alert_host_model_unavailable": ("reason",),
    "alert_host_model_limited": ("until",),
    "alert_host_model_limited_open": (),
    "alert_host_silent": (),
    "alert_host_slow": (),
    "alert_host_exited": (),
    "alert_host_crashing": (),
    "alert_host_crashes_over": (),
    "alert_host_crashes_go_on": (),
    "alert_egress_failed": (),
    "alert_processing_unavailable": ("missing",),
    "alert_memory_search_degraded": ("command", "config"),
    "alert_web_search_no_key": ("command", "config"),
    "alert_notes_search_off": ("klepa", "config"),
    "module_card_needed_by": ("modules",),
    "module_card_needs": ("modules",),
    "module_needs_changed": ("title",),
    "module_too": ("modules",),
    "module_needed": ("title", "modules"),
    "module_unneeded": ("modules", "klepa", "config"),
    "alert_module_missing": ("modules", "klepa", "config"),
    "alert_module_changed": ("modules", "klepa", "config"),
    "alert_module_data_emptied": ("modules",),
    "module_card_ask": ("title",),
    "module_card_update": ("title",),
    "module_card_stranger": ("title",),
    "module_card_stranger_update": ("title",),
    "module_card_by": ("author", "source"),
    "module_card_author_says": ("text",),
    "module_card_can": (),
    "module_card_can_connect": ("hosts",),
    "module_card_can_account": (),
    "module_card_can_connect_mail": (),
    "module_card_new_server": (),
    "module_card_links_stay": (),
    "module_card_details_server": (),
    "module_card_details_unchecked": (),
    "module_card_can_questions": (),
    "module_card_cannot": (),
    "module_card_cannot_offline": (),
    "module_card_trust": (),
    "module_card_provider": ("provider",),
    "module_card_new_hosts": ("hosts",),
    "module_card_new_tools": ("tools",),
    "module_card_first_account": (),
    "module_card_new_account": (),
    "module_card_new_words": (),
    "module_card_details": ("title", "version", "author", "source"),
    "module_card_details_own": (),
    "module_card_details_source": ("source",),
    "module_card_details_hosts": ("hosts",),
    "module_card_details_no_hosts": (),
    "module_card_details_tenants": (),
    "module_card_details_tools": (),
    "module_card_details_connect": (),
    "module_card_details_secret": (),
    "module_card_details_skills": (),
    "module_card_details_words": (),
    "module_me_button": (),
    "module_all_button": (),
    "module_update_button": (),
    "module_no_button": (),
    "module_more_button": (),
    "module_installed_me": ("title",),
    "module_installed_all": ("title", "people"),
    "module_next_me": ("next",),
    "module_next_all": ("next",),
    "module_next_account": ("title",),
    "module_declined": (),
    "module_kept": (),
    "module_tool_read": (),
    "module_tool_query": (),
    "module_tool_mail_search": (),
    "module_tool_mail_read": (),
    "module_tool_mail_file": (),
    "module_tool_weather_forecast": (),
    "module_card_over": ("limit",),
    "module_over_line": ("person", "over"),
    "module_updated": ("title", "version"),
    "module_card_changes": (),
    "module_card_changes_stranger": (),
    "module_card_changes_none": (),
    "module_card_changes_gaps": (),
    "module_card_changes_older": ("old",),
    "module_card_changes_more": ("count",),
    "module_card_quoted": ("text",),
    "module_card_mark_skipped": (),
    "module_card_mark_installed": (),
    "module_card_seen": (),
    "module_card_seen_stranger": (),
    "module_card_seen_nothing": (),
    "module_card_new_several": (),
    "module_card_there": ("version",),
    "module_skip_button": (),
    "module_about_button": (),
    "module_bring_button": ("version",),
    "module_log_button": (),
    "module_log_newer_button": (),
    "module_log_older_button": (),
    "module_log": ("title", "version"),
    "module_log_stranger": (),
    "module_skipped": ("title", "version", "old"),
    "module_way_back": ("version",),
    "module_not_updated": ("title", "old"),
    "module_list_button": (),
    "module_list": (),
    "module_list_none": (),
    "module_list_on": ("people",),
    "module_list_off": (),
    "module_list_can_add": (),
    "module_list_add_button": ("title",),
    "module_list_more_button": ("title",),
    "module_lost": ("title",),
    "module_card_details_stranger": (),
    "module_does_mail": (),
    "module_does_mail_files": (),
    "module_does_weather": (),
    "module_does_links": (),
    "module_does_rounds": (),
    "module_changed": (),
    "module_gone": (),
    "module_same": ("title", "version"),
    "module_unusable": ("klepa", "config"),
    "module_too_long": ("title",),
    "module_full": ("title",),
    "module_on": ("title", "person"),
    "module_off": ("title", "person"),
    "module_links_title": (),
    "module_links_button": (),
    "module_links_card": ("people",),
    "module_links_provider": ("provider",),
    "module_own_has": ("person",),
    "module_own_has_not": ("person",),
    "module_own_on_button": ("person",),
    "module_own_off_button": ("person",),
    "module_links_on": ("person",),
    "module_links_off": ("person",),
    "module_web_search_title": (),
    "module_does_web_search": (),
    "module_own_soon": ("person",),
    "web_search_card": ("month",),
    "web_search_connect_button": (),
    "web_search_new_key_button": (),
    "web_search_steps": ("klepa", "config", "word"),
    "web_search_key_taken": (),
    "web_search_key_taken_left": (),
    "web_search_key_works": (),
    "web_search_key_new_works": (),
    "web_search_key_unknown": ("word",),
    "web_search_key_refused": ("word",),
    "web_search_key_failed": ("word",),
    "web_search_key_among": (),
    "web_search_key_among_left": (),
    "web_search_key_wait": ("word",),
    "web_search_key_unasked": (),
    "web_search_key_unasked_left": (),
    "web_search_key_own_chat": (),
    "web_search_key_own_chat_left": (),
    "web_search_stopped": (),
    "web_search_key_kept": (),
    "web_search_on_soon": ("person",),
    "web_search_on_now": ("people",),
    "web_search_on": ("person",),
    "web_search_off": ("person",),
    "web_search_unchanged": (),
    "module_rounds_title": (),
    "module_rounds_button": (),
    "module_rounds_card": ("people",),
    "module_rounds_provider": ("provider",),
    "module_rounds_offered": ("person",),
    "module_rounds_offers": ("person", "time"),  # #1296: it waits for the end of the quiet hours
    "module_rounds_offer_button": ("person",),
    "module_rounds_back_button": ("person",),
    "module_rounds_on": ("person",),
    "module_rounds_asks": ("person",),
    "module_rounds_asks_later": ("person", "time"),
    "module_rounds_off": ("person",),
    "module_rounds_taken_back": ("person",),
    "module_removed": ("title",),
    "module_unknown": (),
    "module_failed": (),
    "alert_reading_stuck": (),
    "alert_reader_reset_failed": ("klepa", "config"),
    "alert_talk_reset_failed": ("klepa", "config"),
    "alert_notes_still_off": ("klepa", "config"),
    "alert_jobs_not_starting": ("klepa", "config"),
    "alert_botapi_down": (),
    "alert_notice_set_aside": (),
}
# Background reading's progress (2026-12-01): each text and the fields it must name; units after a number ("21
# pages") and after "of N" ("of 21 pages"), whose form some languages choose by N differently.
PROGRESS_FIELDS: dict[str, tuple[str, ...]] = {
    "reading": ("done", "total", "of_units"),
    "read": ("total", "units"),
    "partly": ("done", "total", "of_units", "failed"),
    "stopped": ("done", "total", "of_units"),
}
PROGRESS_UNITS = ("pages", "pages_of", "photos", "photos_of")
_PROGRESS_ALL = ("done", "total", "failed", "units", "of_units")
# #680: what is said with a number, whole, in each form the number takes: the fields each form must name
COUNT_FIELDS: dict[str, tuple[str, ...]] = {
    "bills": ("n",),
    "paid": ("n", "month"),
    "dates": ("n",),
    "birthdays": ("n",),
    "accounts": ("n",),
    "mailboxes": ("n",),
    "changes": ("n",),
    "looks": ("n", "person"),
}
_CODE = re.compile(r"^[a-z]{2,3}$")


def _one_other(n: int) -> str:
    return "one" if n == 1 else "other"


def _one_few(rest: str) -> Callable[[int], str]:
    def rule(n: int) -> str:
        if n % 10 == 1 and n % 100 != 11:
            return "one"
        if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
            return "few"
        return rest

    return rule


# CLDR plural categories for whole numbers: rule id -> (categories, rule).
# #1039, #1153: what a number of few digits is the number of, one kind each: so two languages' words for it are one
NUMBERED = ("room", "floor", "gate", "seat", "platform", "carriage", "row", "door", "flat", "house", "locker")
OWN_WORDS = (
    *NUMBERED,
    "number",
    "or",
    "by",
    "limit",
    "me",
    "you",
    "links",
    "not",
    "ends",
    "of_month",
    "asks",
    "secret",
    "knows",
    "others",
    "i",
    "it",
    "gift",
    "surprise",
    "gives",
    "a",
    "feast",
    "no_gift",
    "to",
    "from",
    "kin",
    "whom",
    "his",
    "hides",
    "around",
    "places",
    "comes",
    "stands",
    "may_be_gift",
    "after_gift",
    "was",
    "were",
    "before_name",
)  # #1034: the lists of a locale's own_words
PLURAL_RULES: dict[str, tuple[tuple[str, ...], Callable[[int], str]]] = {
    "one-other": (("one", "other"), _one_other),
    "one-few-many": (("one", "few", "many"), _one_few("many")),
    "one-few-other": (("one", "few", "other"), _one_few("other")),
}


class LocaleError(Exception):
    """A locale is unknown or its file is incomplete."""


def plural_category(rule: str, n: int) -> str:
    return PLURAL_RULES[rule][1](n)


# what the words of a request for somebody with no name are told by (`called.asks`)
ASKS = ("at_once", "alone", "every", "again", "them", "self", "past", "noun", "refusing", "until", "forget", "can",
        "polite", "tell", "also", "about", "without", "noting")  # fmt: skip
_DAY_JOINS = ("today", "tomorrow", "to", "and", "after_tomorrow", "of_month")  # of `day_parts` (#1209)


@dataclass(frozen=True)
class Locale:
    code: str
    plural: str
    texts: Mapping[str, str]
    service: Mapping[str, str]
    shared_folder: str
    private_keywords: tuple[str, ...]
    cancel_words: tuple[str, ...] = ()  # a message of only one of these cancels the reading of a file (spec 6.1)
    progress_texts: Mapping[str, str] = dataclasses.field(default_factory=dict)
    progress_units: Mapping[str, Mapping[str, str]] = dataclasses.field(default_factory=dict)
    command: str = GENERIC_COMMAND  # this install's `klepa` command, quoted (#242); load_config fills it in
    config_path: str = "<config>"  # its config, quoted
    months: Mapping[int, tuple[str, ...]] = dataclasses.field(default_factory=dict)  # #429: words that back a date
    common: tuple[str, ...] = ()  # #653: words that name no thing
    little: tuple[str, ...] = ()  # #1009: and small ones two texts may share and tell nothing of the same
    plan_words: tuple[str, ...] = ()  # #1256: what a kind of event is called
    own_words: Mapping[str, tuple[str, ...]] = dataclasses.field(default_factory=dict)  # #1034: see OWN_WORDS
    day_parts: tuple[str, ...] = ()  # #781: how a text names a time of the day
    repeats: tuple[str, ...] = ()  # #1046: how a paper says that a day comes back
    secrets: tuple[str, ...] = ()  # #1031: words a message about a secret has: password, code
    at: tuple[str, ...] = ()  # #1031: the words before an hour
    locks: tuple[str, ...] = ()  # #1031: a figure beside one of these is a code
    figures: tuple[str, ...] = ()  # #1031: the figures as words
    saying: tuple[str, ...] = ()  # #1031: words of a wish to forget that name nothing
    units: tuple[str, ...] = ()  # #1031: what a sum or a measure is counted in
    money: tuple[str, ...] = ()  # #638: a sum alone
    streets: tuple[str, ...] = ()  # #638: what a street is called; "-gasse": the end of a word
    day_glue: tuple[str, ...] = ()  # #943: small words that stand before a day or an hour
    weekdays: tuple[tuple[str, ...], ...] = ()  # and more forms of each weekday from Monday, the short ones too
    today: tuple[str, ...] = ()  # #1209: a day by where it stands
    tomorrow: tuple[str, ...] = ()
    to: tuple[str, ...] = ()  # #1209: what joins the ends of a span of days
    also: tuple[str, ...] = ()  # #1209: what joins two days
    after_tomorrow: tuple[str, ...] = ()
    of_month: tuple[str, ...] = ()  # #1209: the word after a day's number that makes it a day of the month
    pointing: tuple[str, ...] = ()  # #728: words that point at something
    birth: tuple[str, ...] = ()  # #680: how the words of a birthday begin
    short_names: tuple[str, ...] = ()  # #786: names that are one person's, each group in one line
    name_endings: Mapping[str, tuple[str, ...]] = dataclasses.field(default_factory=dict)  # by how the name ends
    doubtful: tuple[str, ...] = ()  # #786: a name's forms that are everyday words too
    everyone: tuple[str, ...] = ()  # #786: phrases that ask for the whole family
    asking: tuple[str, ...] = ()  # #786: how the words that ask for a reminder begin
    for_all: tuple[str, ...] = ()  # #802: phrases that say a fact is for everyone
    anyones: tuple[str, ...] = ()  # #937: phrases that end a thing for whoever it is
    for_family: tuple[str, ...] = ()  # #1169: phrases that say a thing is the family's
    both: tuple[str, ...] = ()  # and those of a button that says it
    ours: tuple[str, ...] = ()  # the words that call a list the family's
    lists: tuple[str, ...] = ()  # the words for a list
    list_words: tuple[str, ...] = ()  # the other words of a title that tell no more than "a list"
    nots: tuple[str, ...] = ()  # the words of a "no"
    forgetting: tuple[str, ...] = ()  # and those after which it is none: "do not forget"
    asks: Mapping[str, tuple[str, ...]] = dataclasses.field(default_factory=dict)  # #832: by `ASKS`
    counts: Mapping[str, Mapping[str, str]] = dataclasses.field(default_factory=dict)  # #680

    def text(self, key: str) -> str:
        return self.texts[key]

    def service_text(self, key: str, **fields: object) -> str:
        return self.service[key].format(**({"klepa": self.command, "config": self.config_path} | fields))

    def moment(self, local: datetime) -> str:
        """A date and time in words, never "today": it may be read days later."""
        month = self.service_text("card_months").split(", ")[local.month - 1]
        return self.service_text("card_moment", day=local.day, month=month, time=local.strftime("%H:%M"))

    def count(self, key: str, n: int, **fields: object) -> str:
        """A thing counted, in the form its number takes."""
        return self.counts[key][plural_category(self.plural, n)].format(n=n, **fields)

    def run(self, words: str) -> str:
        """A command of this install, whole and ready to paste (#466)."""
        return f"{self.command} {words} --config {self.config_path}"

    def progress(self, key: str, *, total: int, done: int = 0, failed: int = 0, photos: bool = False) -> str:
        """A background reading's mark: its pages or photos counted, in the form `total` takes."""
        category = plural_category(self.plural, total)
        kind = "photos" if photos else "pages"
        return self.progress_texts[key].format(
            done=done,
            total=total,
            failed=failed,
            units=self.progress_units[kind][category],
            of_units=self.progress_units[kind + "_of"][category],
        )


def _packaged() -> Traversable:
    return resources.files(__package__).joinpath("locales")


def available_locales() -> list[str]:
    return sorted(item.name.removesuffix(".toml") for item in _packaged().iterdir() if item.name.endswith(".toml"))


def private_keywords_of_all(own: Locale) -> tuple[str, ...]:
    """The words that make a caption private, in every language Core knows: the install's own first. A family speaks
    more than one language (the owner, 2026-12-07), and "just for me" must work in a Russian Klepa too."""
    words = list(own.private_keywords)
    for code in available_locales():
        if code != own.code:
            words += [word for word in load_locale(code).private_keywords if word not in words]
    return tuple(words)


@functools.cache
def month_words() -> dict[str, int]:
    """#429: every locale's month words, each to its month's number: a family writes dates in more than one language
    (as `private_keywords_of_all`). A word two locales give two months would back neither, so none does."""
    words: dict[str, int] = {}
    clashes: set[str] = set()
    for code in available_locales():
        for number, names in load_locale(code).months.items():
            for name in names:
                if words.setdefault(name, number) != number:
                    clashes.add(name)
    return {word: number for word, number in words.items() if word not in clashes}


@functools.cache
def common_words() -> frozenset[str]:
    """#653: every locale's words that name no thing (as `month_words`: a family speaks more than one language)."""
    return frozenset(word for code in available_locales() for word in load_locale(code).common)


@functools.cache
def little_words() -> frozenset[str]:
    """#1009: every locale's small words two texts may share and still tell nothing of the same."""
    return frozenset(word for code in available_locales() for word in load_locale(code).little)


@functools.cache
def plan_words() -> frozenset[str]:
    """#1256: every locale's nouns for a kind of event, which Klepa puts into the title of a plan by herself."""
    return frozenset(word for code in available_locales() for word in load_locale(code).plan_words)


@functools.cache
def own_words(key: str) -> frozenset[str]:
    """#1034: every locale's words of one kind (`OWN_WORDS`), by which a fact may differ from what the person said."""
    return frozenset(word for code in available_locales() for word in load_locale(code).own_words.get(key, ()))


@functools.cache
def private_words() -> tuple[str, ...]:
    """#1034: what says in any language that something is for its speaker alone, or a secret."""
    keywords = {word for code in available_locales() for word in load_locale(code).private_keywords}
    return tuple(sorted(keywords | own_words("secret")))


@functools.cache
def repeat_words() -> frozenset[str]:
    """#1046: every locale's words for a day that comes back, a phrase as one."""
    return frozenset(words for code in available_locales() for words in load_locale(code).repeats)


@functools.cache
def secret_words() -> frozenset[str]:
    """#1031: every locale's words a message about a password or a code has, a phrase as one."""
    return frozenset(word for code in available_locales() for word in load_locale(code).secrets)


@functools.cache
def lock_words() -> frozenset[str]:
    """#1031: every locale's words of what a code opens, a phrase as one."""
    return frozenset(word for code in available_locales() for word in load_locale(code).locks)


@functools.cache
def figure_words() -> frozenset[str]:
    """#1031: every locale's words of the figures from nought to nine."""
    return frozenset(word for code in available_locales() for word in load_locale(code).figures)


@functools.cache
def saying_words() -> frozenset[str]:
    """#1031: every locale's words of telling, noting and forgetting: a wish has them whatever it is about."""
    return frozenset(word for code in available_locales() for word in load_locale(code).saying)


@functools.cache
def at_words() -> frozenset[str]:
    """#1031: every locale's words that stand before an hour."""
    return frozenset(word for code in available_locales() for word in load_locale(code).at)


@functools.cache
def unit_words() -> frozenset[str]:
    """#1031: every locale's names and signs of what a number counts."""
    return frozenset(word for code in available_locales() for word in load_locale(code).units)


@functools.cache
def money_words() -> frozenset[str]:
    """#638: every locale's names of what a sum is counted in."""
    return frozenset(word for code in available_locales() for word in load_locale(code).money)


@functools.cache
def street_words() -> frozenset[str]:
    """#638: every locale's words for a street; one with "-" before it is the end of a word."""
    return frozenset(word for code in available_locales() for word in load_locale(code).streets)


@functools.cache
def day_parts() -> frozenset[str]:
    """#781: every locale's words for a time of the day, a phrase as one."""
    return frozenset(words for code in available_locales() for words in load_locale(code).day_parts)


@functools.cache
def day_glue() -> frozenset[str]:
    """#943: every locale's small words before a day or an hour ("on", "at")."""
    return frozenset(word for code in available_locales() for word in load_locale(code).day_glue)


@functools.cache
def weekday_words() -> frozenset[str]:
    """#943: every locale's weekdays, in their forms and short."""
    return frozenset(weekday_numbers())


@functools.cache
def weekday_numbers() -> dict[str, int]:
    """#1209: each form of a weekday in every locale to its day, 0 for Monday (as `month_words`)."""
    words: dict[str, int] = {}
    for locale in (load_locale(code) for code in available_locales()):
        named = [day.strip().lower() for day in locale.texts["week_weekdays"].split(",")]
        forms = [[name] for name in named] if not locale.weekdays else [
            [name, *more] for name, more in zip(named, locale.weekdays, strict=True)
        ]  # fmt: skip
        words.update((word, number) for number, those in enumerate(forms) for word in those)
    return words


@functools.cache
def day_joins() -> dict[str, frozenset[str]]:
    """#1209: every locale's words for "today", "tomorrow" and the day after it, what joins days: "to" a span, "and" two
    of them, and what makes a number a day of the month."""
    locales = [load_locale(code) for code in available_locales()]
    return {
        "today": frozenset(word for locale in locales for word in locale.today),
        "tomorrow": frozenset(word for locale in locales for word in locale.tomorrow),
        "to": frozenset(word for locale in locales for word in locale.to),
        "and": frozenset(word for locale in locales for word in locale.also),
        "after_tomorrow": frozenset(word for locale in locales for word in locale.after_tomorrow),
        "of_month": frozenset(word for locale in locales for word in locale.of_month),
    }


@functools.cache
def pointing_words() -> frozenset[str]:
    """#728: every locale's words that point at something (as `month_words`)."""
    return frozenset(word for code in available_locales() for word in load_locale(code).pointing)


@functools.cache
def birth_words() -> frozenset[str]:
    """#680: every locale's beginnings of words that call a day a birthday (as `month_words`)."""
    return frozenset(word for code in available_locales() for word in load_locale(code).birth)


def load_locale(code: str, directory: Path | None = None) -> Locale:
    if not isinstance(code, str) or not _CODE.match(code):
        raise LocaleError(f"bad locale code: {code!r}")
    return _of_the_package(code) if directory is None else _loaded(code, directory)


@functools.cache
def _of_the_package(code: str) -> Locale:
    """Read once: every list of words above is made of all of them (#1260)."""
    return _loaded(code, None)


def _loaded(code: str, directory: Path | None) -> Locale:
    source = (directory if directory is not None else _packaged()).joinpath(f"{code}.toml")
    if not source.is_file():
        raise LocaleError(f"unknown locale: {code}")
    try:
        raw = tomllib.loads(source.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise LocaleError(f"locale {code}: {exc}") from None
    return _checked(code, raw)


def _checked(code: str, raw: dict[str, Any]) -> Locale:
    def fail(problem: str) -> LocaleError:
        return LocaleError(f"locale {code}: {problem}")

    def is_text(value: object, template: bool = False) -> bool:
        return isinstance(value, str) and bool(value.strip()) and (not template or "{n}" in value)

    rule = raw.get("plural")
    if rule not in PLURAL_RULES:
        raise fail(f"plural must be one of {sorted(PLURAL_RULES)}")
    texts = raw.get("texts") or {}
    missing = [key for key in TEXT_KEYS if not is_text(texts.get(key))]
    if missing:
        raise fail(f"missing texts {missing}")
    for key, fields in TEXT_FIELDS.items():
        for field in fields:
            if "{" + field + "}" not in texts[key]:
                raise fail(f"texts.{key} needs {{{field}}}")
        try:
            texts[key].format(**dict.fromkeys(fields, "x"))
        except (KeyError, IndexError, ValueError):
            raise fail(f"texts.{key} has an unknown placeholder") from None
    spaces = raw.get("spaces") or {}
    if not is_text(spaces.get("shared_folder")):
        raise fail("missing spaces.shared_folder")
    keywords = spaces.get("private_keywords")
    if not isinstance(keywords, list) or not keywords or not all(is_text(k) for k in keywords):
        raise fail("spaces.private_keywords must be a non-empty list of words")
    cancel = raw.get("cancel") or {}
    words = cancel.get("words")
    if not isinstance(words, list) or not words or not all(is_text(w) for w in words):
        raise fail("cancel.words must be a non-empty list of words")
    months = raw.get("months") or {}  # a locale without them backs yearless dates by numbers only
    if months and sorted(months) != sorted(str(n) for n in range(1, 13)):
        raise fail('months must name each of the twelve months, as "1" to "12"')
    for number, names in months.items():
        if not isinstance(names, list) or not names or not all(is_text(n) and n == n.lower() for n in names):
            raise fail(f"months.{number} must be a non-empty list of lower-case words")
        if any("." in name or not name.isalpha() for name in names):
            raise fail(f"months.{number}: a month word is letters only, without its dot")
    pointing = (raw.get("pointing") or {}).get("words") or []  # a locale without them leaves it to the others'
    if not isinstance(pointing, list) or not all(is_text(word) for word in pointing):
        raise fail("pointing.words must be a list of words")
    common = (raw.get("common") or {}).get("words") or []  # a locale without them leaves it to the others'
    if not isinstance(common, list) or not all(is_text(word) and word == word.lower() for word in common):
        raise fail("common.words must be a list of lower-case words")
    little = (raw.get("common") or {}).get("little") or []
    if not isinstance(little, list) or not all(is_text(word) and word == word.lower() for word in little):
        raise fail("common.little must be a list of lower-case words")
    of_plans = (raw.get("common") or {}).get("plan_words") or []
    if not isinstance(of_plans, list) or not all(is_text(word) and word == word.lower() for word in of_plans):
        raise fail("common.plan_words must be a list of lower-case words")
    own = raw.get("own_words") or {}
    if not isinstance(own, dict) or not own.keys() <= set(OWN_WORDS):
        raise fail(f"own_words has lists named {', '.join(OWN_WORDS)}")
    for key, words_of in own.items():
        if not isinstance(words_of, list) or not all(is_text(word) and word == word.lower() for word in words_of):
            raise fail(f"own_words.{key} must be a list of lower-case words")
    repeats = (raw.get("common") or {}).get("repeats") or []
    if not isinstance(repeats, list) or not all(is_text(word) and word == word.lower() for word in repeats):
        raise fail("common.repeats must be a list of lower-case words")
    secrets, units, at, locks, figures, saying, money, streets = (
        (raw.get("common") or {}).get(key) or []
        for key in ("secrets", "units", "at", "locks", "figures", "saying", "money", "streets")
    )
    for key, some in (
        ("secrets", secrets),
        ("units", units),
        ("at", at),
        ("locks", locks),
        ("figures", figures),
        ("saying", saying),
        ("money", money),
        ("streets", streets),
    ):
        if not isinstance(some, list) or not all(is_text(word) and word == word.lower() for word in some):
            raise fail(f"common.{key} must be a list of lower-case words")
    day_parts = (raw.get("day_parts") or {}).get("words") or []  # as common
    if not isinstance(day_parts, list) or not all(is_text(word) and word == word.lower() for word in day_parts):
        raise fail("day_parts.words must be a list of lower-case words")
    day_glue = (raw.get("day_parts") or {}).get("before") or []
    if not isinstance(day_glue, list) or not all(is_text(word) and word == word.lower() for word in day_glue):
        raise fail("day_parts.before must be a list of lower-case words")
    weekdays = (raw.get("day_parts") or {}).get("weekdays") or []
    if (
        not isinstance(weekdays, list)
        or len(weekdays) not in (0, 7)
        or not all(
            isinstance(forms, list) and all(is_text(word) and word == word.lower() for word in forms)
            for forms in weekdays
        )
    ):
        raise fail("day_parts.weekdays must be seven lists of lower-case words, from Monday")
    joining = {key: (raw.get("day_parts") or {}).get(key) or [] for key in _DAY_JOINS}
    for key, some in joining.items():  # #1209
        if not isinstance(some, list) or not all(is_text(word) and word == word.lower() for word in some):
            raise fail(f"day_parts.{key} must be a list of lower-case words")
    progress = raw.get("progress") or {}
    for key, fields in PROGRESS_FIELDS.items():
        template = progress.get(key)
        if not isinstance(template, str) or not is_text(template):
            raise fail(f"missing progress.{key}")
        for name in fields:
            if "{" + name + "}" not in template:
                raise fail(f"progress.{key} needs {{{name}}}")
        try:
            template.format(**dict.fromkeys(_PROGRESS_ALL, "x"))
        except (KeyError, IndexError, ValueError):
            raise fail(f"progress.{key} has an unknown placeholder") from None
    for unit in PROGRESS_UNITS:
        forms = progress.get(unit)
        if not isinstance(forms, dict):
            raise fail(f"missing progress.{unit}")
        for category in PLURAL_RULES[rule][0]:
            if not is_text(forms.get(category)):
                raise fail(f"progress.{unit} needs {category}")
    birth = (raw.get("birthday") or {}).get("words") or []  # as common: a locale without them leaves it to the others'
    if not isinstance(birth, list) or not all(is_text(word) and word == word.lower() for word in birth):
        raise fail("birthday.words must be a list of lower-case words")
    names = raw.get("names") or {}  # as common: a locale without them leaves it to the others'
    for key in (
        "short", "doubtful", "everyone", "asking", "for_all", "anyones", "for_family", "both", "ours", "lists",
        "list_words", "nots", "forgetting",
    ):  # fmt: skip
        lines = names.get(key) or []
        if not isinstance(lines, list) or not all(is_text(line) for line in lines):
            raise fail(f"names.{key} must be a list of texts")
    asks = raw.get("asks") or {}  # as common
    if not isinstance(asks, dict) or not asks.keys() <= set(ASKS):
        raise fail(f"asks may have {', '.join(ASKS)}")
    for key, lines in asks.items():
        if not isinstance(lines, list) or not all(is_text(line) for line in lines):
            raise fail(f"asks.{key} must be a list of texts")
    endings = names.get("endings") or {}
    if not isinstance(endings, dict) or not all(is_text(k) and is_text(v) for k, v in endings.items()):
        raise fail("names.endings must give what a name ends in its endings, in one text")
    counts = raw.get("counts") or {}
    for key, fields in COUNT_FIELDS.items():
        forms = counts.get(key)
        if not isinstance(forms, dict):
            raise fail(f"missing counts.{key}")
        for category in PLURAL_RULES[rule][0]:
            form = forms.get(category)
            if not isinstance(form, str) or not all("{" + name + "}" in form for name in fields):
                raise fail(f"counts.{key} needs {category} with {fields}")
            try:
                form.format(**dict.fromkeys(fields, "x"))
            except (KeyError, IndexError, ValueError):
                raise fail(f"counts.{key} has an unknown placeholder") from None
    service = raw.get("service") or {}
    for key, fields in SERVICE_FIELDS.items():
        template = service.get(key)
        if not isinstance(template, str) or not is_text(template):
            raise fail(f"missing service.{key}")
        for field in fields:
            if "{" + field + "}" not in template:
                raise fail(f"service.{key} needs {{{field}}}")
        try:
            template.format(**dict.fromkeys(fields, "x"))
        except (KeyError, IndexError, ValueError):
            raise fail(f"service.{key} has an unknown placeholder") from None
    return Locale(
        code=code,
        plural=rule,
        texts={key: texts[key] for key in TEXT_KEYS},
        service={key: service[key] for key in SERVICE_FIELDS},
        shared_folder=spaces["shared_folder"],
        private_keywords=tuple(keywords),
        cancel_words=tuple(word.casefold() for word in words),
        pointing=tuple(word.casefold() for word in pointing),
        progress_texts={key: progress[key] for key in PROGRESS_FIELDS},
        progress_units={unit: {c: progress[unit][c] for c in PLURAL_RULES[rule][0]} for unit in PROGRESS_UNITS},
        months={int(number): tuple(names) for number, names in months.items()},
        common=tuple(common),
        little=tuple(little),
        plan_words=tuple(of_plans),
        repeats=tuple(repeats),
        secrets=tuple(secrets),
        units=tuple(units),
        money=tuple(money),
        streets=tuple(streets),
        at=tuple(at),
        locks=tuple(locks),
        figures=tuple(figures),
        saying=tuple(saying),
        own_words={key: tuple(words_of) for key, words_of in own.items()},
        day_parts=tuple(day_parts),
        day_glue=tuple(day_glue),
        weekdays=tuple(tuple(forms) for forms in weekdays),
        today=tuple(joining["today"]),
        tomorrow=tuple(joining["tomorrow"]),
        to=tuple(joining["to"]),
        also=tuple(joining["and"]),
        after_tomorrow=tuple(joining["after_tomorrow"]),
        of_month=tuple(joining["of_month"]),
        birth=tuple(birth),
        short_names=tuple(names.get("short") or []),
        name_endings={letter: tuple(those.split()) for letter, those in endings.items()},
        doubtful=tuple(word for line in names.get("doubtful") or [] for word in line.split()),
        everyone=tuple(names.get("everyone") or []),
        asking=tuple(names.get("asking") or []),
        for_all=tuple(names.get("for_all") or []),
        anyones=tuple(names.get("anyones") or []),
        for_family=tuple(names.get("for_family") or []),
        both=tuple(names.get("both") or []),
        ours=tuple(names.get("ours") or []),
        lists=tuple(names.get("lists") or []),
        list_words=tuple(names.get("list_words") or []),
        nots=tuple(names.get("nots") or []),
        forgetting=tuple(names.get("forgetting") or []),
        asks={key: tuple(asks.get(key) or []) for key in ASKS},
        counts={key: {c: counts[key][c] for c in PLURAL_RULES[rule][0]} for key in COUNT_FIELDS},
    )
