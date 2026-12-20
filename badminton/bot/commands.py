"""The command menus Telegram shows in private chats, where commands are sent (requirements
§6.1). /start and /chatid are left out: Telegram offers Start itself, and /chatid is only
needed during setup."""

from __future__ import annotations

from telegram import BotCommand

BOOKING_COMMAND = "court"
OLD_BOOKING_COMMAND = "book"  # until T44; it now points members to BOOKING_COMMAND

MEMBER_COMMANDS: tuple[BotCommand, ...] = (
    BotCommand(BOOKING_COMMAND, "Record a court booking from your screenshot"),
    BotCommand("shuttle", "Record a shuttlecock purchase"),
    BotCommand("balance", "Your balance and pending shuttle hours"),
    BotCommand("upcoming", "Upcoming sessions"),
    BotCommand("name", "Set the name I show for you"),
    BotCommand("help", "What I can do"),
)

ADMIN_COMMANDS: tuple[BotCommand, ...] = (
    *MEMBER_COMMANDS,
    BotCommand("edit", "Correct a session's attendance or bookings"),
    BotCommand("shuttle_finished", "Finish the current shuttle batch and invoice it"),
    BotCommand("shuttle_edit", "Correct a shuttle batch"),
    BotCommand("settle", "Record a payment made outside the bot"),
    BotCommand("addmember", "Add a member who isn't on Telegram"),
    BotCommand("members", "List, rename or deactivate members"),
    BotCommand("invoice", "Post an invoice now, without finishing a batch"),
    BotCommand("invoice_preview", "See what /invoice would post, without posting it"),
)

ALLOWED_UPDATES: tuple[str, ...] = ("message", "callback_query")
