"""The tick's steps, in the order of FR-OPS-2. Feature tasks add theirs here."""

from __future__ import annotations

from badminton.services.attendance import post_missing_cards
from badminton.services.drafts import cleanup_expired_drafts
from badminton.services.finalize import finalize_ended_sessions
from badminton.services.invoicing import invoice_finished_batches
from badminton.services.reminders import send_due_reminders
from badminton.services.tick import TickStep


def default_steps() -> list[tuple[str, TickStep]]:
    return [
        ("attendance_cards", post_missing_cards),
        ("attendance_reminders", send_due_reminders),
        ("finalize_sessions", finalize_ended_sessions),
        ("batch_invoice", invoice_finished_batches),
        ("cleanup_drafts", cleanup_expired_drafts),
    ]
