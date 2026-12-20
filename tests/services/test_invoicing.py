"""Invoices follow finished shuttle batches (FR-INV-1); /invoice posts one at any time."""

import asyncio
from datetime import date, datetime, timedelta

import pytest
from sqlalchemy import select
from telegram.error import NetworkError

from badminton.bot.admin import NOT_ADMIN
from badminton.bot.handlers import invoice as invoice_handlers
from badminton.bot.handlers.invoice import POSTED
from badminton.db.models import Attendance, Booking, Invoice, Session, ShuttleBatch
from badminton.domain.timeutil import at_sgt
from badminton.services.invoice import claim_finished_batches, lock_invoices
from badminton.services.invoicing import invoice_finished_batches
from badminton.services.shuttle import reopen
from badminton.services.tick import TickContext
from tests.conftest import TEST_SETTINGS, BotHarness
from tests.fake_telegram import ADMIN_ID, GROUP_ID, text_update, user
from tests.services.test_invoice import DEC_1, NOV_1, invoice_at, pay, seed
from tests.services.test_statements import dms, enable_dms

ALICE = user(ADMIN_ID, "alice", "alice_handle")
BOB = user(222, "bob")

OCT_1 = at_sgt(date(2026, 10, 1), 0)
OCT_20 = date(2026, 10, 20)  # a Tuesday
FINISHED = at_sgt(OCT_20, 21)  # when the admin finishes the first batch


async def tick(bot: BotHarness, when: datetime) -> None:
    await invoice_finished_batches(
        TickContext(bot.application.bot, TEST_SETTINGS, bot.sessionmaker, when)
    )


def at(monkeypatch: pytest.MonkeyPatch, now: datetime) -> None:
    """Set the clock /invoice reads."""
    monkeypatch.setattr(invoice_handlers, "utc_now", lambda: now)


async def add_batch(bot: BotHarness, payer_id: int, cents: int, starts_at: datetime) -> int:
    """A batch put in use at ``starts_at``, which finished the one in use before it."""
    async with bot.sessionmaker() as db:
        batch = ShuttleBatch(
            payer_member_id=payer_id, amount_cents=cents, starts_at=starts_at, opened_at=starts_at
        )
        db.add(batch)
        await db.commit()
        return batch.id


async def finished_batch(bot: BotHarness, ids: dict[str, int]) -> tuple[int, int]:
    """carol's $30 batch, in use from 1 Oct, and bob's, which took over at FINISHED."""
    return (
        await add_batch(bot, ids["carol"], 3000, OCT_1),
        await add_batch(bot, ids["bob"], 2000, FINISHED),
    )


async def play(bot: BotHarness, start: datetime, payer_id: int, players: list[int]) -> None:
    """A $15 session of 2 hours from ``start``."""
    async with bot.sessionmaker() as db:
        session = Session(starts_at=start, ends_at=start + timedelta(hours=2))
        db.add(session)
        await db.flush()
        db.add(
            Booking(
                session_id=session.id,
                payer_member_id=payer_id,
                submitted_by_member_id=payer_id,
                starts_at=start,
                minutes=120,
                amount_cents=1500,
            )
        )
        db.add_all(Attendance(session_id=session.id, member_id=m, status="in") for m in players)
        await db.commit()


async def invoices(bot: BotHarness) -> list[Invoice]:
    async with bot.sessionmaker() as db:
        return list(await db.scalars(select(Invoice).order_by(Invoice.id)))


async def invoiced_at(bot: BotHarness) -> dict[int, datetime | None]:
    async with bot.sessionmaker() as db:
        return {b.id: b.invoiced_at for b in await db.scalars(select(ShuttleBatch))}


def cards(bot: BotHarness) -> list[str]:
    return [text for text in bot.telegram.sent_texts(GROUP_ID) if text.startswith("🧾")]


async def test_a_finished_batch_is_invoiced_once(bot: BotHarness) -> None:
    ids = await seed(bot)
    first, second = await finished_batch(bot, ids)
    await enable_dms(bot, 222)
    posted = FINISHED + timedelta(minutes=15)

    await tick(bot, posted)
    await tick(bot, posted + timedelta(minutes=15))

    # carol's $30 over 10h is $3/h: alice played 2h, bob and carol 4h each.
    assert cards(bot) == [
        "🧾 <b>Invoice · Tue 20 Oct</b>\n"
        "🏸 2 sessions · court $30.00\n"
        f"🏸 Shuttle batch #{first} finished: $30.00 over 10h, bought by carol\n"
        "\n"
        "<b>Settle up</b>\n"
        '• <a href="tg://user?id=222">bob</a> → @alice_handle $19.00\n'
        '• <a href="tg://user?id=222">bob</a> → carol $5.50\n'
        "\n"
        "Tap ✅ once you've paid."
    ]
    assert await invoiced_at(bot) == {first: posted, second: None}
    assert dms(bot)[222] == (
        "🧾 <b>Your statement · Tue 20 Oct</b>\n"
        "\n"
        "Opening balance: +$0.00\n"
        "🏸 Sun 4 Oct (2h): court −$5.00\n"
        "🏸 Sun 11 Oct (2h): court −$7.50\n"
        f"🏸 Shuttle batch #{first} (4h): −$12.00\n"
        "<b>Closing balance</b>: you owe $24.50.\n"
        "\n"
        "👉 Pay @alice_handle $19.00, then tap ✅ on the group card.\n"
        "👉 Pay carol $5.50, then tap ✅ on the group card."
    )


async def test_a_batch_finished_during_a_session_it_covers_waits_for_it_to_end(
    bot: BotHarness,
) -> None:
    ids = await seed(bot)
    await play(bot, at_sgt(OCT_20, 20), ids["alice"], [ids["bob"], ids["carol"]])
    first, _ = await finished_batch(bot, ids)  # at 21:00, while that session is on

    await tick(bot, at_sgt(OCT_20, 21, 30))
    assert await invoices(bot) == []

    await tick(bot, at_sgt(OCT_20, 22, 15))
    (card,) = cards(bot)
    assert card.splitlines()[:3] == [
        "🧾 <b>Invoice · Tue 20 Oct</b>",
        "🏸 3 sessions · court $45.00",
        f"🏸 Shuttle batch #{first} finished: $30.00 over 14h, bought by carol",
    ]


async def test_the_next_run_posts_an_invoice_whose_card_failed(bot: BotHarness) -> None:
    ids = await seed(bot)
    first, _ = await finished_batch(bot, ids)
    bot.telegram.fail("sendMessage", 502, "Bad Gateway", chat_id=GROUP_ID)

    with pytest.raises(NetworkError):
        await tick(bot, FINISHED + timedelta(minutes=15))
    assert await invoices(bot) == []
    assert (await invoiced_at(bot))[first] is None

    retry = FINISHED + timedelta(minutes=30)
    await tick(bot, retry)
    assert len(await invoices(bot)) == 1
    assert (await invoiced_at(bot))[first] == retry


async def test_nothing_is_invoiced_until_a_batch_is_finished(bot: BotHarness) -> None:
    """The 1st of the month is no longer an invoice day."""
    ids = await seed(bot)
    await add_batch(bot, ids["carol"], 3000, OCT_1)

    await tick(bot, NOV_1)

    assert await invoices(bot) == []
    assert bot.telegram.calls == []


async def test_two_runs_cannot_both_claim_a_finished_batch(bot: BotHarness) -> None:
    ids = await seed(bot)
    first, _ = await finished_batch(bot, ids)

    async with bot.sessionmaker() as one, bot.sessionmaker() as two:
        assert await claim_finished_batches(one, FINISHED) == [first]
        other = asyncio.create_task(claim_finished_batches(two, FINISHED))
        await asyncio.sleep(0.3)
        assert not other.done()  # it waits for the first claim
        await one.commit()
        assert await other == []


async def test_invoice_runs_at_once_make_one_invoice(bot: BotHarness) -> None:
    """A repeated /invoice: the runs take turns, so the second sees the first's invoice and
    has nothing new to post."""
    ids = await seed(bot)
    await invoice_at(bot, NOV_1)
    await pay(bot, ids["carol"], ids["alice"], 500, NOV_1 + timedelta(days=1))

    async with bot.sessionmaker() as other:
        await lock_invoices(other)  # another run, part-way through
        runs = [asyncio.create_task(invoice_at(bot, DEC_1)) for _ in range(2)]
        await asyncio.sleep(0.3)
        assert not any(run.done() for run in runs)  # they wait their turn
        await other.rollback()
    made = [invoice for invoice in await asyncio.gather(*runs) if invoice is not None]

    assert len(made) == 1
    assert len(await invoices(bot)) == 2
    assert len(cards(bot)) == 2


async def test_invoice_command_leaves_a_batch_whose_session_is_on_its_own_invoice(
    bot: BotHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """/invoice while a finished batch's session is still on doesn't claim the batch, whose
    split isn't final: its own invoice still follows once the session ends."""
    ids = await seed(bot)
    await play(bot, at_sgt(OCT_20, 20), ids["alice"], [ids["bob"], ids["carol"]])
    first, _ = await finished_batch(bot, ids)
    at(monkeypatch, at_sgt(OCT_20, 21, 30))

    await bot.send(text_update("/invoice", sender=ALICE, chat_id=ADMIN_ID))
    assert len(await invoices(bot)) == 1
    assert (await invoiced_at(bot))[first] is None

    await tick(bot, at_sgt(OCT_20, 22, 15))

    assert len(await invoices(bot)) == 2
    assert (await invoiced_at(bot))[first] == at_sgt(OCT_20, 22, 15)
    assert cards(bot)[-1].splitlines()[1] == "🏸 1 session since Tue 20 Oct · court $15.00"


async def test_undoing_a_finish_while_an_invoice_claims_it_clears_the_claim(
    bot: BotHarness,
) -> None:
    """The undo waits for the invoice run, then sees and clears its claim: the batch is in
    use again, and finishing it again will invoice it again."""
    ids = await seed(bot)
    first, second = await finished_batch(bot, ids)

    async with bot.sessionmaker() as run, bot.sessionmaker() as undo:
        await lock_invoices(run)
        assert await claim_finished_batches(run, FINISHED) == [first]
        undoing = asyncio.create_task(reopen(undo, await undo.get(ShuttleBatch, second)))
        await asyncio.sleep(0.3)
        assert not undoing.done()  # it waits for the invoice run
        await run.commit()
        reopened = await undoing
        await undo.commit()

    assert (reopened.previous.id, reopened.was_invoiced) == (first, True)
    assert await invoiced_at(bot) == {first: None, second: None}


async def test_invoice_command_posts_nothing_if_nothing_has_changed(
    bot: BotHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = await seed(bot)
    at(monkeypatch, NOV_1)
    await bot.send(text_update("/invoice", sender=ALICE, chat_id=ADMIN_ID))
    at(monkeypatch, NOV_1 + timedelta(days=3))
    await bot.send(text_update("/invoice", sender=ALICE, chat_id=ADMIN_ID))

    assert bot.telegram.sent_texts(ADMIN_ID) == [
        POSTED,
        "Nothing has changed since the Sun 1 Nov invoice, so there's nothing new to post.",
    ]
    assert len(cards(bot)) == 1

    await pay(bot, ids["carol"], ids["alice"], 1250, NOV_1 + timedelta(days=4))
    at(monkeypatch, NOV_1 + timedelta(days=5))
    await bot.send(text_update("/invoice", sender=ALICE, chat_id=ADMIN_ID))

    assert bot.telegram.sent_texts(ADMIN_ID)[-1] == POSTED
    assert len(cards(bot)) == 2


async def test_invoice_command_in_a_dm_confirms(bot: BotHarness) -> None:
    await bot.send(text_update("/invoice", sender=ALICE, chat_id=ADMIN_ID))

    reply = bot.telegram.last("sendMessage").params
    assert (reply["chat_id"], reply["text"]) == (ADMIN_ID, POSTED)


async def test_invoice_command_is_admin_only(bot: BotHarness) -> None:
    await bot.send(text_update("/invoice", sender=BOB, chat_id=BOB["id"]))

    assert bot.telegram.sent_texts() == [NOT_ADMIN]
    assert await invoices(bot) == []
