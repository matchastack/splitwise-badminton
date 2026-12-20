"""/invoice and /invoice_preview, and the [✅ … paid] buttons on the invoice card
(FR-INV-1, FR-INV-4, FR-INV-8)."""

from __future__ import annotations

from telegram import Update
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes

from badminton.bot.admin import admin_only
from badminton.bot.context import db_session, settings_of
from badminton.bot.membership import private_only
from badminton.db.models import Invoice, InvoiceLine, Member
from badminton.domain.timeutil import utc_now
from badminton.services import audit
from badminton.services.invoice import previous_invoice, refresh_invoice_card, toggle_paid
from badminton.services.invoicing import nothing_new, preview_invoice, run_invoice
from badminton.services.members import upsert_from_telegram

REPLACED = "This invoice has been replaced by a newer one."
POSTED = "🧾 Posted the invoice in the group."


async def on_paid(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    line_id = int(query.data.split(":")[1])
    async with db_session(context) as db:
        line = await db.get(InvoiceLine, line_id)
        latest = await previous_invoice(db)
        if line is None or latest is None or line.invoice_id != latest.id or line.carried_at:
            await query.answer(REPLACED, show_alert=True)
            return
        payer = await db.get(Member, line.from_member_id)
        payee = await db.get(Member, line.to_member_id)
        user_id = update.effective_user.id
        allowed = {payer.telegram_user_id, payee.telegram_user_id} - {None}
        if user_id not in allowed and not settings_of(context).is_admin(user_id):
            await query.answer(
                f"Only {payer.display_name}, {payee.display_name} or the admin can mark this.",
                show_alert=True,
            )
            return
        actor = await upsert_from_telegram(db, update.effective_user)
        paid = await toggle_paid(db, line, actor.id)
        audit.record(
            db,
            actor_member_id=actor.id,
            action="invoice.paid" if paid else "invoice.unpaid",
            invoice_line_id=line.id,
            amount_cents=line.amount_cents,
        )
        await db.commit()
        invoice = await db.get(Invoice, line.invoice_id)
        await query.answer("Marked as paid ✅" if paid else "Marked as unpaid")
        await refresh_invoice_card(context.bot, db, invoice)


@private_only
@admin_only
async def invoice_now(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/invoice: post an invoice now, without waiting for a shuttle batch to be finished
    (FR-INV-1). Nothing is posted if nothing has changed since the last invoice."""
    async with db_session(context) as db:
        invoice = await run_invoice(context.bot, db, settings_of(context), now=utc_now())
        reply = POSTED if invoice is not None else nothing_new(await previous_invoice(db))
    await update.effective_message.reply_text(reply)


@private_only
@admin_only
async def invoice_preview(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/invoice_preview: what /invoice would post now, with nothing saved or sent
    (FR-INV-8)."""
    async with db_session(context) as db:
        preview = await preview_invoice(db, now=utc_now())
    await update.effective_message.reply_text(preview)


def register(application: Application) -> None:
    application.add_handler(CommandHandler("invoice", invoice_now))
    application.add_handler(CommandHandler("invoice_preview", invoice_preview))
    application.add_handler(CallbackQueryHandler(on_paid, pattern=r"^inv:\d+$"))
