"""When invoices go out (FR-INV-1): when a shuttle batch is finished, and when the admin
sends /invoice. Posting one carries over the previous invoice's unpaid lines and DMs
everyone their statement. ``preview_invoice`` shows what /invoice would do without doing
it (FR-INV-8).

A finished batch's invoice waits until every session the batch covers has ended, so that
its split is final: the admin can finish a batch during a session it covers. The tick then
posts it, and retries one whose card couldn't be posted.
"""

from __future__ import annotations

import html
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession
from telegram import Bot

from badminton.config import Settings
from badminton.db.models import Invoice
from badminton.services.invoice import (
    InvoicePlan,
    card_text,
    claim_finished_batches,
    discard_invoice,
    generate_invoice,
    invoice_date,
    lock_invoices,
    plan_invoice,
    publish_invoice,
    refresh_invoice_card,
    unpaid_lines,
)
from badminton.services.shuttle import current_batch, split_as_of
from badminton.services.statements import send_statements, statements
from badminton.services.tick import TickContext

PREVIEW_HEADER = (
    "👀 <b>Preview</b>: /invoice would post this in the group now. Nothing has been saved or sent."
)


def nothing_new(previous: Invoice) -> str:
    """Why /invoice posts nothing: the invoice would only repeat ``previous``."""
    return (
        f"Nothing has changed since the {invoice_date(previous.created_at)} invoice, "
        "so there's nothing new to post."
    )


async def sessions_over(db: AsyncSession, now: datetime) -> bool:
    """Whether every session the finished batches cover has ended by ``now``. Until then
    their split isn't final: a batch can be finished during a session it covers."""
    current = await current_batch(db)
    return current is None or await split_as_of(db, current.starts_at, now) <= now


async def post_batch_invoice(
    bot: Bot, db: AsyncSession, settings: Settings, *, now: datetime
) -> Invoice | None:
    """Post the invoice for the shuttle batches finished since the last invoice
    (FR-INV-1), once every session they cover has ended. None if no finished batch awaits
    one, if such a session is still in progress, or if a run before this one claimed them."""
    await lock_invoices(db)
    batch_ids = await claim_finished_batches(db, now) if await sessions_over(db, now) else []
    if not batch_ids:
        await db.rollback()  # releases the lock
        return None
    return await _post(bot, db, settings, await plan_invoice(db, now=now), batch_ids)


async def run_invoice(
    bot: Bot, db: AsyncSession, settings: Settings, *, now: datetime
) -> Invoice | None:
    """/invoice: post an invoice now (FR-INV-1). The batches finished since the last
    invoice are on it, so they post none of their own; unless a session they cover is still
    on, as their split isn't final yet: they keep their own invoice for when it ends. None
    if it would only repeat the last invoice, because nothing has changed since."""
    await lock_invoices(db)
    batch_ids = await claim_finished_batches(db, now) if await sessions_over(db, now) else []
    plan = await plan_invoice(db, now=now)
    if plan.unchanged:
        await db.rollback()  # releases the claim and the lock
        return None
    return await _post(bot, db, settings, plan, batch_ids)


async def _post(
    bot: Bot, db: AsyncSession, settings: Settings, plan: InvoicePlan, batch_ids: list[int]
) -> Invoice:
    """Save ``plan`` along with the batches it claimed, post its card, mark the previous
    invoice's unpaid lines as carried into it and send the statements. If the card can't be
    posted, the invoice is discarded and the batches released, so the next run tries again.
    Committing the invoice releases ``lock_invoices``, before any Telegram call."""
    previous = plan.previous
    previous_id = previous.id if previous is not None else None
    invoice = await generate_invoice(db, plan)
    invoice_id = invoice.id
    await db.commit()
    try:
        await publish_invoice(bot, db, settings, invoice)
    except Exception:
        await db.rollback()
        await discard_invoice(db, invoice_id, previous_id, batch_ids)
        await db.commit()
        raise
    await db.commit()
    if previous is not None:
        await refresh_invoice_card(bot, db, previous, carried_into=invoice_date(plan.now))
    await send_statements(bot, db, invoice)
    await db.commit()
    return invoice


async def preview_invoice(db: AsyncSession, *, now: datetime) -> str:
    """What /invoice would do at ``now``, with nothing saved or sent (FR-INV-8): the card
    it would post, how many of the previous invoice's unpaid lines it would carry over, and
    who would get a statement; or why it would post nothing."""
    plan = await plan_invoice(db, now=now)
    if plan.previous is not None and plan.unchanged:
        return f"/invoice would post nothing: {nothing_new(plan.previous)}"
    views = plan.line_views()
    # Every line on a new invoice is open, so each would get a ✅ button.
    card = card_text(plan.summary, views, has_buttons=True)
    out = [PREVIEW_HEADER, "", f"<blockquote>{card}</blockquote>", ""]
    if plan.previous is not None and (carried := len(await unpaid_lines(db, plan.previous))):
        out.append(
            f"↪️ {carried} unpaid line{'s' if carried != 1 else ''} on the "
            f"{invoice_date(plan.previous.created_at)} invoice would be carried into this one."
        )
    recipients = await statements(db, now, plan.ledger, plan.previous, views)
    if recipients:
        names = ", ".join(html.escape(member.display_name) for member, _ in recipients)
        out.append(f"📬 Private statements would go to: {names}")
    else:
        out.append("📬 No one would get a private statement.")
    return "\n".join(out)


async def invoice_finished_batches(context: TickContext) -> None:
    """Tick step: post the invoice for batches finished since the last one, once the
    sessions they cover have ended (FR-INV-1): a batch finished during one of them, or one
    whose card couldn't be posted then. It doesn't wait for 10:00 SGT: like /invoice, it
    follows the admin's own action, /shuttle_finished."""
    async with context.sessionmaker() as db:
        await post_batch_invoice(context.bot, db, context.settings, now=context.now)
