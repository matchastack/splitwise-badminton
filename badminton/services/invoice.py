"""Invoices (FR-INV-1 to FR-INV-3, FR-INV-6 to FR-INV-8).

An invoice is generated when a shuttle batch is finished, or with /invoice. Its
settle-up lines come from all-time balances by fewest transfers; each member's closing
balance is stored so the next statement can show corrections as adjustments. When a new
invoice is generated, the previous one's unpaid lines are marked as carried into it.
Invoices are named by the day they were made, e.g. "Sun 20 Dec".

``plan_invoice`` works out what generating would save without writing anything, so
``/invoice_preview`` shows exactly what ``/invoice`` would post.
"""

from __future__ import annotations

import contextlib
import html
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import delete, exists, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import BadRequest

from badminton.config import Settings
from badminton.db.models import (
    Invoice,
    InvoiceBalance,
    InvoiceLine,
    Member,
    ShuttleBatch,
    Transfer,
)
from badminton.domain.ledger import Ledger
from badminton.domain.money import fmt_sgd
from badminton.domain.settle import Payment, simplify_debts
from badminton.domain.statement import group_totals
from badminton.domain.timeutil import fmt_date, fmt_hours, sgt_date
from badminton.services.members import mention_html
from badminton.services.notify import announce
from badminton.services.repo import load_ledger

OPEN = "open"
PAID = "paid"
CARRIED = "carried"

# The key of the advisory lock that runs making an invoice take turns on (see
# ``lock_invoices``). It's arbitrary: nothing else in the app takes advisory locks.
INVOICE_LOCK = 58_000_001


async def lock_invoices(db: AsyncSession) -> None:
    """Wait for any other run that is making an invoice, or changing which finished batches
    await one, then hold this until the transaction ends. Runs go one at a time, so each
    sees the invoice the run before made as the previous one, and two runs can't both make
    an invoice from the same previous one. The lock is transaction-scoped, which works with
    Neon's pooled connections."""
    await db.execute(select(func.pg_advisory_xact_lock(INVOICE_LOCK)))


async def previous_invoice(db: AsyncSession, before: Invoice | None = None) -> Invoice | None:
    query = select(Invoice).order_by(Invoice.created_at.desc(), Invoice.id.desc())
    if before is not None:
        query = query.where(Invoice.id != before.id, Invoice.created_at <= before.created_at)
    return await db.scalar(query.limit(1))


def invoice_date(moment: datetime) -> str:
    """The name of the invoice made at ``moment``: the day, e.g. ``Sun 20 Dec``."""
    return fmt_date(sgt_date(moment))


async def reported_balances(db: AsyncSession, invoice: Invoice) -> dict[int, int]:
    """Each member's closing balance as ``invoice`` reported it (FR-INV-7)."""
    rows = await db.scalars(select(InvoiceBalance).where(InvoiceBalance.invoice_id == invoice.id))
    return {row.member_id: row.balance_cents for row in rows}


@dataclass(frozen=True)
class InvoicePlan:
    """What generating the invoice at ``now`` would save, worked out without saving
    anything."""

    now: datetime
    previous: Invoice | None  # the invoice whose unpaid lines this one would carry
    reported: dict[int, int]  # the closing balances ``previous`` reported
    ledger: Ledger
    members: dict[int, Member]
    summary: str  # the card header
    payments: tuple[Payment, ...]  # the settle-up lines

    @property
    def unchanged(self) -> bool:
        """Whether this invoice would only repeat the previous one: nothing has happened
        since it, and nothing it covered was corrected, so every balance is as it reported."""
        if self.previous is None:
            return False
        if any(entry.at > self.previous.created_at for entry in self.ledger.entries):
            return False
        members = self.ledger.balances.keys() | self.reported.keys()
        return all(self.ledger.balance(m) == self.reported.get(m, 0) for m in members)

    def line_views(self) -> list[LineView]:
        """The settle-up lines as the new card would show them: all open. The lines are
        never added to the database session."""
        return [
            LineView(
                InvoiceLine(
                    from_member_id=payment.from_id,
                    to_member_id=payment.to_id,
                    amount_cents=payment.amount_cents,
                ),
                self.members[payment.from_id],
                self.members[payment.to_id],
                OPEN,
            )
            for payment in self.payments
        ]


async def plan_invoice(db: AsyncSession, *, now: datetime) -> InvoicePlan:
    """The invoice as ``generate_invoice`` would create it at ``now``."""
    previous = await previous_invoice(db)
    ledger = await load_ledger(db, now)
    members = {m.id: m for m in await db.scalars(select(Member))}
    return InvoicePlan(
        now=now,
        previous=previous,
        reported=await reported_balances(db, previous) if previous is not None else {},
        ledger=ledger,
        members=members,
        summary=_summary(now, ledger, previous, members),
        payments=tuple(simplify_debts(ledger.balances)),
    )


async def generate_invoice(db: AsyncSession, plan: InvoicePlan) -> Invoice:
    """Save ``plan`` as the latest invoice, and carry the previous one's unpaid lines into
    it. The caller holds ``lock_invoices`` from before it made the plan until it commits,
    so the plan's previous invoice is still the latest."""
    invoice = Invoice(summary=plan.summary, created_at=plan.now)
    db.add(invoice)
    await db.flush()

    for payment in plan.payments:
        db.add(
            InvoiceLine(
                invoice_id=invoice.id,
                from_member_id=payment.from_id,
                to_member_id=payment.to_id,
                amount_cents=payment.amount_cents,
            )
        )
    for member_id, cents in plan.ledger.balances.items():
        db.add(InvoiceBalance(invoice_id=invoice.id, member_id=member_id, balance_cents=cents))

    if plan.previous is not None:
        for line in await unpaid_lines(db, plan.previous):
            line.carried_at = plan.now
    await db.flush()
    return invoice


async def claim_finished_batches(db: AsyncSession, now: datetime) -> list[int]:
    """Mark the shuttle batches finished by ``now`` that no invoice has claimed yet as
    invoiced, and return their IDs. A batch is finished once a later-starting one is in
    use. The rows stay locked until the caller commits, so a concurrent run claims none
    of them."""
    later = aliased(ShuttleBatch)
    finished = exists().where(later.starts_at > ShuttleBatch.starts_at, later.opened_at <= now)
    claimed = await db.scalars(
        update(ShuttleBatch)
        .where(ShuttleBatch.invoiced_at.is_(None), ShuttleBatch.opened_at <= now, finished)
        .values(invoiced_at=now)
        .returning(ShuttleBatch.id)
        .execution_options(synchronize_session=False)
    )
    return sorted(claimed)


async def discard_invoice(
    db: AsyncSession, invoice_id: int, previous_id: int | None, batch_ids: list[int]
) -> None:
    """Undo ``generate_invoice`` after its card couldn't be posted, so it can be posted
    again: the previous invoice's lines are no longer carried, and the batches it claimed
    await an invoice again."""
    if previous_id is not None:
        await db.execute(
            update(InvoiceLine).where(InvoiceLine.invoice_id == previous_id).values(carried_at=None)
        )
    if batch_ids:
        await db.execute(
            update(ShuttleBatch).where(ShuttleBatch.id.in_(batch_ids)).values(invoiced_at=None)
        )
    await db.execute(delete(InvoiceLine).where(InvoiceLine.invoice_id == invoice_id))
    await db.execute(delete(InvoiceBalance).where(InvoiceBalance.invoice_id == invoice_id))
    await db.execute(delete(Invoice).where(Invoice.id == invoice_id))


def _summary(
    now: datetime, ledger: Ledger, previous: Invoice | None, members: dict[int, Member]
) -> str:
    totals = group_totals(ledger, since=previous.created_at if previous else None)
    count = len(totals.session_ids)
    sessions = f"{count} session{'s' if count != 1 else ''}"
    if previous is not None:
        sessions += f" since {invoice_date(previous.created_at)}"
    lines = [
        f"🧾 <b>Invoice · {invoice_date(now)}</b>",
        f"🏸 {sessions} · court {fmt_sgd(totals.court_cents)}",
    ]
    for batch in totals.batches_closed:
        payer = html.escape(members[batch.payer_id].display_name)
        lines.append(
            f"🏸 Shuttle batch #{batch.batch_id} finished: {fmt_sgd(batch.amount_cents)} "
            f"over {fmt_hours(batch.minutes)}, bought by {payer}"
        )
    return "\n".join(lines)


async def unpaid_lines(db: AsyncSession, invoice: Invoice) -> list[InvoiceLine]:
    paid = select(Transfer.invoice_line_id).where(Transfer.invoice_line_id.is_not(None))
    lines = await db.scalars(
        select(InvoiceLine)
        .where(
            InvoiceLine.invoice_id == invoice.id,
            InvoiceLine.carried_at.is_(None),
            InvoiceLine.id.not_in(paid),
        )
        .order_by(InvoiceLine.id)
    )
    return list(lines)


@dataclass(frozen=True)
class LineView:
    line: InvoiceLine
    payer: Member
    payee: Member
    state: str


async def line_views(db: AsyncSession, invoice: Invoice) -> list[LineView]:
    members = {m.id: m for m in await db.scalars(select(Member))}
    paid_ids = set(
        await db.scalars(
            select(Transfer.invoice_line_id)
            .join(InvoiceLine, InvoiceLine.id == Transfer.invoice_line_id)
            .where(InvoiceLine.invoice_id == invoice.id)
        )
    )
    lines = await db.scalars(
        select(InvoiceLine).where(InvoiceLine.invoice_id == invoice.id).order_by(InvoiceLine.id)
    )
    views = []
    for line in lines:
        if line.id in paid_ids:
            state = PAID
        elif line.carried_at is not None:
            state = CARRIED
        else:
            state = OPEN
        views.append(
            LineView(line, members[line.from_member_id], members[line.to_member_id], state)
        )
    return views


def render_invoice(
    invoice: Invoice,
    views: list[LineView],
    carried_into: str | None = None,
    *,
    interactive: bool = True,
) -> tuple[str, InlineKeyboardMarkup | None]:
    """The group card: the frozen summary plus each settle-up line's current state.

    On the latest invoice each line not carried over has a button to mark it paid,
    or to undo that (FR-INV-4). Replaced invoices have no buttons.
    """
    buttons = []
    if interactive:
        for view in views:
            names = f"{view.payer.display_name} → {view.payee.display_name}"
            if view.state == OPEN:
                label = f"✅ {names} {fmt_sgd(view.line.amount_cents)} paid"
            elif view.state == PAID:
                label = f"↩️ Undo {names}"
            else:
                continue
            buttons.append([InlineKeyboardButton(label, callback_data=f"inv:{view.line.id}")])
    text = card_text(invoice.summary, views, carried_into, has_buttons=bool(buttons))
    return text, InlineKeyboardMarkup(buttons) if buttons else None


def card_text(
    summary: str, views: list[LineView], carried_into: str | None = None, *, has_buttons: bool
) -> str:
    """The card's text. ``has_buttons`` adds the hint to tap them."""
    lines = [summary, ""]
    if not views:
        lines.append("Everyone is square 🎉")
        return "\n".join(lines)
    lines.append("<b>Settle up</b>")
    for view in views:
        transfer = (
            f"{mention_html(view.payer)} → {mention_html(view.payee)} "
            f"{fmt_sgd(view.line.amount_cents)}"
        )
        if view.state == PAID:
            lines.append(f"✅ <s>{transfer}</s>")
        elif view.state == CARRIED:
            where = f" into the {html.escape(carried_into)} invoice" if carried_into else ""
            lines.append(f"↪️ {transfer} (carried{where})")
        else:
            lines.append(f"• {transfer}")
    if has_buttons:
        lines += ["", "Tap ✅ once you've paid."]
    return "\n".join(lines)


async def publish_invoice(bot: Bot, db: AsyncSession, settings: Settings, invoice: Invoice) -> None:
    """Post the invoice card to the group and remember where it is."""
    text, markup = render_invoice(invoice, await line_views(db, invoice))
    message = await announce(bot, settings, text, reply_markup=markup)
    if message is not None:
        invoice.card_chat_id = message.chat_id
        invoice.card_message_id = message.message_id
        await db.flush()


async def refresh_invoice_card(
    bot: Bot, db: AsyncSession, invoice: Invoice, carried_into: str | None = None
) -> None:
    if invoice.card_message_id is None:
        return
    latest = await previous_invoice(db)
    interactive = latest is not None and latest.id == invoice.id
    views = await line_views(db, invoice)
    text, markup = render_invoice(invoice, views, carried_into, interactive=interactive)
    with contextlib.suppress(BadRequest):  # unchanged or deleted
        await bot.edit_message_text(
            text,
            chat_id=invoice.card_chat_id,
            message_id=invoice.card_message_id,
            reply_markup=markup,
        )


async def toggle_paid(db: AsyncSession, line: InvoiceLine, recorded_by_member_id: int) -> bool:
    """Record the line's transfer, or remove it if already recorded. Returns True if
    the line is now paid."""
    existing = await db.scalar(select(Transfer).where(Transfer.invoice_line_id == line.id))
    if existing is not None:
        await db.delete(existing)
        await db.flush()
        return False
    db.add(
        Transfer(
            from_member_id=line.from_member_id,
            to_member_id=line.to_member_id,
            amount_cents=line.amount_cents,
            invoice_line_id=line.id,
            recorded_by_member_id=recorded_by_member_id,
        )
    )
    await db.flush()
    return True


async def open_lines_for(db: AsyncSession, member_id: int) -> list[LineView]:
    """Unpaid lines on the latest invoice that involve ``member_id``."""
    latest = await previous_invoice(db)
    if latest is None:
        return []
    return [
        view
        for view in await line_views(db, latest)
        if view.state == OPEN and member_id in (view.payer.id, view.payee.id)
    ]
