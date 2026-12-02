"""Inbound conversation processing (specification §9, §10, §18, §20, [D36]).

This is the seam the AI plugs into. Phase 9 builds the whole flow — history, states,
window enforcement, idempotency, reply delivery — around an `LLMProvider` that is
still the fake. Phase 10 swaps the provider and adds retrieval, tools and extraction;
nothing in this module's shape has to change for that.

What Phase 9 deliberately does *not* do:

- decide qualification. [D9]/[D37] put the criteria in Phase 10, and inventing them
  here is exactly what that decision forbids.
- let the model choose the conversation's state. §10 says the AI cannot invent
  transitions, so the state moves through the domain table below and nowhere else.
- call any tool. The authorized six arrive in Phase 10; a tool call from the fake is
  recorded and ignored rather than dispatched.

The ordering in `process_conversation_turn` is deliberate and each step prevents a
specific failure:

1. load the conversation and the triggering message
2. already replied under this idempotency key? — a redelivery must not reply twice
3. conversation CLOSED? — [D36] makes it terminal; nothing is sent
4. suppressed? — [D16], because the customer may have opted out since the task was
   queued
5. outside the 24-hour window? — §8 forbids the free-form reply; recorded, not sent
6. record the customer's turn, once
7. ask the model
8. send, then record the reply and move the state
"""

from __future__ import annotations

import asyncio
import re
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai import tools as ai_tools
from app.ai.agent import AgentOutcome, respond_to_customer
from app.ai.reply_guard import clean_customer_reply
from app.core.config import Settings, get_settings
from app.core.correlation import bind_log_context
from app.core.errors import ProviderError
from app.core.logging import get_logger
from app.domain.ai_config import (
    AIConfigurationError,
    ResolvedAIConfig,
    with_audience_segment_context,
    with_campaign_context,
    with_lead_capture_guidance,
    with_lead_context,
)
from app.domain.auto_reply import (
    GREETING_WINDOW,
    looks_like_auto_reply,
    looks_like_business_greeting,
)
from app.domain.auto_reply import PAUSE as AUTO_REPLY_PAUSE
from app.domain.auto_reply import REPEAT_WINDOW as AUTO_REPLY_LOOKBACK
from app.domain.button_scripts import ButtonScript, find_script
from app.domain.campaign import assert_header_media_available
from app.domain.conversation import LeadStateError, can_transition_conversation
from app.domain.conversion import (
    uses_calendar_booking,
    with_conversion_guidance,
    with_today_context,
)
from app.domain.enums import (
    ConversationStatus,
    LeadStatus,
    MessageDirection,
    MessageStatus,
)
from app.domain.product import ProductInactiveError, assert_accepts_new_activity
from app.domain.qualification import (
    FIELD_INTERESTED,
    rules_from_settings,
    status_for_interest_reply,
)
from app.domain.rag import RetrievalPolicy, RetrievalResult, retrieve
from app.domain.retry import RetryPolicy, backoff_seconds, classify, should_retry
from app.domain.slots import SlotPolicy, SlotPolicyError, resolve_slot_policy
from app.domain.whatsapp_webhook import is_within_service_window
from app.integrations.calendar import CalendarProvider
from app.integrations.llm import Message as LLMMessage
from app.integrations.llm import Role
from app.integrations.queue import TaskRequest, TaskType
from app.integrations.registry import (
    CalendarNotConfiguredError,
    WhatsAppNotConfiguredError,
    build_calendar_provider,
    build_embedding_provider,
    build_llm_provider,
    build_queue_provider,
    build_whatsapp_provider,
)
from app.integrations.whatsapp import OutboundTemplateMessage, OutboundTextMessage
from app.persistence.database import get_session_factory
from app.persistence.models import (
    AIRun,
    Campaign,
    CampaignRecipient,
    Conversation,
    Lead,
    Message,
    Product,
    Segment,
    WhatsAppSuppression,
    WhatsAppTemplate,
)
from app.persistence.models.campaign import META_STATUS_APPROVED
from app.persistence.repositories import ai_configurations as ai_config_repo
from app.persistence.repositories import conversations as conversation_repo
from app.persistence.repositories import knowledge as knowledge_repo
from app.worker.handlers.campaign_send import RetryableSendError
from app.worker.handlers.crm_sync import queue_crm_sync

logger = get_logger(__name__)

# How many prior turns are given to the model. Configuration in all but name — it is
# read from settings; this is only the fallback when unset. Kept equal to the
# setting's default.
DEFAULT_HISTORY_TURNS = 14

# How often a long turn re-fires the typing indicator. Meta dismisses it 25
# seconds after each firing, so the interval must stay under that: each refresh
# opens a new 25-second window, and the refreshes stop when the turn ends. A
# module constant rather than a setting on purpose — raising it past 25 would
# silently break the continuity it exists to provide.
TYPING_INDICATOR_REFRESH_SECONDS = 20.0


@dataclass(frozen=True, slots=True)
class TurnOutcome:
    """What happened, for logging and for the task response."""

    result: str
    conversation_id: str
    replied: bool = False

    def as_dict(self) -> dict[str, str | bool]:
        return {
            "result": self.result,
            "conversation_id": self.conversation_id,
            "replied": self.replied,
        }


def reply_idempotency_key(message_id: str) -> str:
    """One reply per inbound message, by construction.

    Derived from the triggering message rather than generated, so a retried task
    computes the same key and the unique constraint on `messages.idempotency_key`
    refuses the second write.
    """
    return f"reply-{message_id}"


async def _show_typing_indicator(
    settings: Settings, product_id: uuid.UUID, provider_message_id: str | None
) -> None:
    """Show blue ticks + "typing…" for the message about to be answered.

    Called only after every no-reply exit above has returned, so indicator on
    screen always means a reply is being generated right now. Meta dismisses it
    when the reply lands or after 25 seconds, so it can never stick. Best-effort
    throughout: a status failure must not lose the turn.
    """
    if not provider_message_id:
        return
    try:
        factory = get_session_factory()
        async with factory() as session:
            product = await session.get(Product, product_id)
        if product is None:
            return
        whatsapp = build_whatsapp_provider(settings, product=product)
        await whatsapp.mark_read_with_typing(provider_message_id)
    except Exception as exc:  # noqa: BLE001 - read receipt is not worth losing the turn over
        logger.warning("conversation_typing_indicator_failed", error=str(exc))


@asynccontextmanager
async def _typing_indicator_alive(
    settings: Settings,
    product_id: uuid.UUID,
    provider_message_id: str | None,
    *,
    interval_seconds: float = TYPING_INDICATOR_REFRESH_SECONDS,
) -> AsyncIterator[None]:
    """Keep "typing…" on screen for the duration of a long turn.

    Re-fires the indicator every interval while the block runs — model rounds,
    tool calls, calendar booking — and stops on exit for any reason: reply sent,
    failure, or exception. The last firing then expires on its own within 25
    seconds, so the indicator can never outlive the turn it belongs to.
    `interval_seconds` exists for tests; production uses the constant above.
    """
    stop = asyncio.Event()

    async def _refresh() -> None:
        try:
            while not stop.is_set():
                await asyncio.sleep(interval_seconds)
                if not stop.is_set():
                    await _show_typing_indicator(settings, product_id, provider_message_id)
        except asyncio.CancelledError:
            pass

    task = asyncio.create_task(_refresh())
    try:
        yield
    finally:
        stop.set()
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


async def process_conversation_turn(task: TaskRequest) -> dict[str, str | bool]:
    """Handle one inbound customer message end to end."""
    settings = get_settings()

    message_id = task.payload.get("message_id")
    if not message_id:
        raise ValueError("message_id missing from task payload")

    factory = get_session_factory()

    async with factory() as session:
        message = await conversation_repo.get_message(session, uuid.UUID(str(message_id)))
        if message is None:
            # Nothing to retry against.
            raise ValueError(f"Message {message_id} not found")

        if message.conversation_id is None:
            raise ValueError(f"Message {message_id} is not part of a conversation")

        conversation = await conversation_repo.get_conversation(session, message.conversation_id)
        lead = await session.get(Lead, message.lead_id) if message.lead_id else None
        if conversation is None or lead is None:
            raise ValueError(f"Conversation or lead missing for message {message_id}")

        bind_log_context(
            conversation_id=str(conversation.id),
            lead_id=str(lead.id),
        )

        idempotency_key = reply_idempotency_key(str(message.id))

        # A reply already exists for this message: a redelivery, or a worker that sent
        # and then crashed before finishing. Either way, replying again would send the
        # customer a duplicate.
        if await conversation_repo.find_reply_by_idempotency_key(session, idempotency_key):
            logger.info("conversation_turn_already_handled", message_id=str(message.id))
            return TurnOutcome("already_replied", str(conversation.id)).as_dict()

        # [D36]: a closed conversation is never reopened. A message arriving against a
        # closed thread is the webhook's problem to route into a new conversation, not
        # this handler's to resurrect.
        if conversation.status is ConversationStatus.CLOSED:
            logger.info("conversation_turn_skipped", reason="closed")
            return TurnOutcome("conversation_closed", str(conversation.id)).as_dict()

        # [D16]: consent may have been withdrawn after this task was queued. The
        # suppression table is authoritative; `lead.opted_out` alone is never enough.
        if await _is_suppressed(session, lead.phone_e164):
            logger.info("conversation_turn_skipped", reason="suppressed")
            return TurnOutcome("suppressed", str(conversation.id)).as_dict()

        # A team member replied from the dashboard and asked the assistant to stay
        # quiet. The customer's turn is still recorded, so the transcript and the
        # model's next turn have it; nothing is sent over the person.
        if is_ai_paused(conversation):
            _turn, created = await conversation_repo.record_turn_once(
                session,
                conversation=conversation,
                role=conversation_repo.ROLE_USER,
                content=message.body or MEDIA_TURN_PLACEHOLDER,
                message_id=message.id,
            )
            if created:
                await _advance_to_responded(session, lead)
            await session.commit()
            logger.info("conversation_turn_skipped", reason="ai_paused")
            return TurnOutcome("ai_paused", str(conversation.id)).as_dict()

        # The campaign reached a business whose WhatsApp answered with its greeting or
        # away message. Nobody wrote it, so nothing is sent back: answering pitches a
        # machine and can start a loop. Recorded for the transcript; the lead stays
        # where it was, because an automatic message is not a response.
        if await _is_business_greeting(session, conversation, lead.id, message):
            await conversation_repo.record_turn_once(
                session,
                conversation=conversation,
                role=conversation_repo.ROLE_USER,
                content=message.body or MEDIA_TURN_PLACEHOLDER,
                message_id=message.id,
            )
            await session.commit()
            logger.info("conversation_turn_skipped", reason="business_greeting")
            return TurnOutcome("business_greeting", str(conversation.id)).as_dict()

        # The other side is a WhatsApp Business auto-reply answering every message the
        # assistant sends. Answering it again keeps the loop going, so the assistant
        # stops, stays paused, and the team is told to take over.
        if await _is_auto_reply_loop(session, conversation.id, message):
            conversation.ai_paused_until = datetime.now(UTC) + AUTO_REPLY_PAUSE
            _turn, created = await conversation_repo.record_turn_once(
                session,
                conversation=conversation,
                role=conversation_repo.ROLE_USER,
                content=message.body or MEDIA_TURN_PLACEHOLDER,
                message_id=message.id,
            )
            if created:
                await _advance_to_responded(session, lead)
            await session.commit()
            await _queue_lead_attention_notification(
                settings,
                lead.id,
                "Automatic replies: this number keeps sending the same automatic message, "
                "so the assistant stopped answering. A person should reply.",
            )
            logger.warning("conversation_turn_skipped", reason="auto_reply_loop")
            return TurnOutcome("auto_reply_loop", str(conversation.id)).as_dict()

        # First-reply welcome: a phone number messaging this product for the first
        # time gets the product's selected template instead of the AI text reply.
        # An unset selection (the placeholder state) skips this entirely, and a
        # template is sendable outside the 24-hour window — so this sits before
        # the window gate. Any misconfiguration falls through to the normal AI
        # path: a welcome must never lose the customer's turn.
        first_reply = await _maybe_send_first_reply_template(
            session,
            conversation=conversation,
            lead=lead,
            message=message,
            settings=settings,
        )
        if first_reply is not None:
            await session.commit()
            await queue_crm_sync(settings, lead.id)
            logger.info("conversation_turn_completed", first_reply_template=True)
            return first_reply

        # §8: outside the 24-hour window Meta permits only an approved template, and
        # [D24] leaves that template's content with the client. The turn is recorded
        # so the transcript stays complete and the dashboard shows what was missed.
        if not is_within_service_window(
            conversation.last_inbound_at,
            window_hours=settings.customer_service_window_hours,
        ):
            await conversation_repo.record_turn_once(
                session,
                conversation=conversation,
                role=conversation_repo.ROLE_USER,
                content=message.body or "",
                message_id=message.id,
            )
            await session.commit()
            logger.warning("conversation_reply_blocked", reason="outside_service_window")
            return TurnOutcome("outside_service_window", str(conversation.id)).as_dict()

        # A voice note, photo or file with no caption. The model cannot read it, and
        # leaving the customer on read loses them, so they get one fixed reply asking
        # them to type — no model call, so it is instant and free.
        if not (message.body or "").strip():
            return await _reply_to_media(
                session,
                settings=settings,
                conversation=conversation,
                lead=lead,
                message=message,
                idempotency_key=idempotency_key,
            )

        _turn, created = await conversation_repo.record_turn_once(
            session,
            conversation=conversation,
            role=conversation_repo.ROLE_USER,
            content=message.body or "",
            message_id=message.id,
        )
        if created:
            # A customer who replies is no longer merely CONTACTED. Guarded rather
            # than assumed: the lead may already be further along, and §10 does not
            # allow walking a state backwards.
            await _advance_to_responded(session, lead)

        campaign = await _last_campaign(session, lead.id, conversation.product_id)
        # A button tap names the message it answers. That campaign is the one being
        # answered, even when a newer campaign has reached the lead since.
        answered = await _campaign_for_message(
            session, task.payload.get("context_message_id"), conversation.product_id
        )
        if answered is not None:
            campaign = answered
        if campaign is not None and campaign.segment_id != conversation.segment_id:
            # A newer campaign reached this lead under another segment: the reply answers
            # that campaign, so the exchange now runs under its segment (and its call to
            # action), not the one the conversation was first opened with.
            conversation.segment_id = campaign.segment_id
        history = await conversation_repo.get_history(
            session,
            conversation.id,
            limit=settings.conversation_history_turns or DEFAULT_HISTORY_TURNS,
        )
        if campaign is not None:
            # Earlier turns answered an earlier offer. Left in, they pull the reply back
            # to it: on 30 October 2026 a Pod & Studio "I'm Interested" got the doctor
            # registration steps from a 22 October exchange.
            history = [turn for turn in history if turn.created_at >= campaign.sent_at] or (
                history[-1:]
            )
        prompt = _history_messages(history)
        # The tapped button's knowledge-base script goes out word for word, with no
        # model in between to rewrite it or drop its links.
        button_script = (
            None
            if campaign is None
            else await _button_script(
                session,
                product_id=conversation.product_id,
                segment_id=conversation.segment_id,
                template_name=campaign.template_name,
                label=message.body or "",
            )
        )
        conversation_id = conversation.id
        lead_id = lead.id
        lead_phone = lead.phone_e164
        # The conversation is the authority for interaction context (§28.5), not the
        # lead: a lead may belong to several segments, and only the conversation records
        # which one this exchange is running under.
        product_id = conversation.product_id
        segment_id = conversation.segment_id
        question = message.body or ""
        trigger_wamid = message.provider_message_id
        await session.commit()

    started = datetime.now(UTC)
    provider = build_llm_provider(settings)

    # Phase 22 stopped the turn here when a conversation had no product, because
    # answering would have meant using configuration and knowledge belonging to someone
    # else. Phase 23 removed the case at the source: inbound routing resolves a product
    # or discards the message, so `conversations.product_id` is NOT NULL and the guard
    # became unreachable. The type checker is what noticed.
    try:
        ai_config = await _resolve_ai_config(settings, product_id, segment_id)
    except AIConfigurationError as exc:
        # A product without policy of its own. There is no platform policy to borrow
        # (Phase 27), and failing the turn is the honest outcome: replying would mean
        # speaking in a voice nobody configured for this product.
        logger.warning(
            "conversation_ai_not_configured",
            conversation_id=str(conversation_id),
            error=str(exc),
        )
        return TurnOutcome("ai_not_configured", str(conversation_id)).as_dict()

    # Past every exit that answers nothing, so a reply is now genuinely imminent.
    # The customer sees blue ticks + "typing…" while the model works.
    #
    # Retrieval happens before the model runs and outside the tool loop: §11 makes it
    # the evidence the reply is grounded in, not something the model chooses to
    # consult. A failure here is not fatal — the agent is told there is no evidence and
    # uses the approved fallback rather than losing the turn.
    #
    # The two run together: the indicator is a round trip to Meta and retrieval an
    # embedding plus a vector query, and neither needs the other, so waiting for one
    # before starting the other only delayed the reply.
    _shown, retrieval = await asyncio.gather(
        _show_typing_indicator(settings, product_id, trigger_wamid),
        _no_retrieval()
        if button_script is not None
        else _retrieve(
            settings,
            _retrieval_query(question, campaign),
            product_id=product_id,
            segment_id=segment_id,
            config=ai_config,
        ),
    )

    try:
        async with factory() as session:
            lead = await session.get(Lead, lead_id)
            conversation = await conversation_repo.get_conversation(session, conversation_id)
            if lead is None or conversation is None:
                raise ValueError(f"Conversation {conversation_id} disappeared mid-turn")

            # The calendar and slot policy are the conversation's product's ([D43], [D52]).
            # Resolved from the snapshotted product, never from anything the model says,
            # so a turn cannot read or book another product's diary.
            product = await session.get(Product, conversation.product_id)
            segment = await session.get(Segment, segment_id) if segment_id is not None else None
            slot_policy, calendar = resolve_booking_capability(settings, product)
            include_booking_tools = uses_calendar_booking(
                None if product is None else product.conversion_mode
            )
            if campaign is not None and not _campaign_asks_to_register(campaign):
                # A lead-capture campaign (Pod & Studio: "I'm Interested", "Request a
                # Call") converts by collecting details for a callback, as its knowledge
                # base scripts say. The segment's registration call to action and the
                # calendar would pull the reply to signing up in the app instead.
                include_booking_tools = False
                system_prompt = with_lead_capture_guidance(ai_config.system_prompt)
            else:
                system_prompt = with_conversion_guidance(
                    ai_config.system_prompt,
                    mode=None if product is None else product.conversion_mode,
                    registration_url=_registration_url(product, segment),
                    cta_label=None if segment is None else segment.cta_label,
                    cta_instruction=None if segment is None else segment.cta_instruction,
                )
            system_prompt = with_audience_segment_context(
                system_prompt,
                segment_display_name=None if segment is None else segment.display_name,
            )
            if campaign is not None:
                system_prompt = with_campaign_context(
                    system_prompt,
                    template_name=campaign.template_name,
                    body=campaign.template_body,
                )
            # The lead was loaded before the turn, so its summary rides along and
            # most turns never spend a `get_lead` round learning a name and an
            # email. The tool stays for anything beyond what is listed here.
            system_prompt = with_lead_context(
                system_prompt,
                full_name=lead.full_name,
                phone_e164=lead.phone_e164,
                email=lead.email,
                company=lead.company,
                designation=lead.designation,
                city=lead.city,
                status=lead.status.value,
                known_facts=dict(lead.qualification_data or {}),
            )
            # Today's date in the product's timezone, so relative days ("Friday",
            # "day after tomorrow") resolve to real from_date values. A date line
            # must never fail the turn, so an unusable zone falls back to UTC.
            try:
                zone = slot_policy.zone if slot_policy is not None else ZoneInfo("UTC")
            except Exception:  # noqa: BLE001 - the date line is context, not load-bearing
                zone = ZoneInfo("UTC")
            system_prompt = with_today_context(system_prompt, now=started, zone=zone)
            tool_context = ai_tools.ToolContext(
                session=session,
                lead=lead,
                conversation=conversation,
                slot_policy=slot_policy,
                calendar=calendar,
                # Qualification criteria come from the resolved configuration, so a
                # Life Herba pharmacist can be qualified on different facts from a
                # consumer while SustainX's segments all share one rule (§28.4).
                qualification_rules=rules_from_settings(
                    list(ai_config.qualification_required_fields),
                    mode=ai_config.qualification_mode,
                ),
            )

            if button_script is not None:
                outcome = AgentOutcome(
                    reply=button_script.text,
                    model=BUTTON_SCRIPT_MODEL,
                    retrieved_chunk_ids=[button_script.chunk_id],
                )
                logger.info(
                    "conversation_button_script_sent",
                    template_name=None if campaign is None else campaign.template_name,
                    chunk_id=button_script.chunk_id,
                )
            else:
                async with _typing_indicator_alive(settings, product_id, trigger_wamid):
                    outcome = await respond_to_customer(
                        provider=provider,
                        system_prompt=system_prompt,
                        history=prompt,
                        retrieval=retrieval,
                        context=tool_context,
                        fallback_message=ai_config.fallback_message,
                        max_rounds=ai_config.max_tool_rounds,
                        include_booking_tools=include_booking_tools,
                        accept_reply_with_facts=settings.ai_accept_reply_with_facts,
                    )
            # Tools write through this session, so their effects are committed with
            # the turn rather than left dangling if the send fails.
            await session.commit()
    except ProviderError as exc:
        await _record_failed_run(conversation_id, provider.model, str(exc))
        _raise_if_retryable(settings, exc)
        logger.warning("conversation_llm_failed", error=str(exc))
        return TurnOutcome("llm_failed", str(conversation_id)).as_dict()

    latency_ms = int((datetime.now(UTC) - started).total_seconds() * 1000)
    # Second gate, at the last point before delivery. The agent already strips tool
    # plumbing from its reply, so this normally changes nothing; it exists because
    # "the customer must never receive a JSON payload" is a delivery guarantee, and a
    # guarantee that depends on every future caller remembering to sanitize is not one.
    reply_text = clean_customer_reply(outcome.reply).strip()

    if reply_text != outcome.reply.strip():
        logger.warning("conversation_reply_sanitized_at_send", conversation_id=str(conversation_id))

    if not reply_text:
        # The agent substitutes the approved fallback for an empty completion, so
        # reaching here means even that was blank — a misconfiguration worth seeing.
        await _record_outcome_run(conversation_id, outcome, latency_ms=latency_ms)
        logger.warning("conversation_empty_completion")
        return TurnOutcome("empty_completion", str(conversation_id)).as_dict()

    idempotency_key = reply_idempotency_key(str(message_id))

    # The reply leaves from the number that product owns ([D40]). Built inside a session
    # because the provider reads the configuration off the row: answering a SustainX
    # customer from Academicae's number would look, to them, like a stranger replying to
    # a conversation they never started.
    async with factory() as session:
        product = await session.get(Product, product_id)
    try:
        if product is None:  # pragma: no cover - conversations.product_id is a NOT NULL FK
            raise WhatsAppNotConfiguredError(f"Product {product_id} no longer exists")
        whatsapp = build_whatsapp_provider(settings, product=product)
    except WhatsAppNotConfiguredError as exc:
        # The product lost its number after the message arrived. No other number may
        # answer in its place, so the reply is not sent and the run records why.
        await _record_failed_run(conversation_id, provider.model, str(exc))
        logger.warning(
            "conversation_reply_not_sent", reason="whatsapp_not_configured", error=str(exc)
        )
        return TurnOutcome("whatsapp_not_configured", str(conversation_id)).as_dict()

    try:
        result = await whatsapp.send_text_message(
            OutboundTextMessage(
                to_e164=lead_phone,
                body=reply_text,
                idempotency_key=idempotency_key,
            )
        )
    except ProviderError as exc:
        await _record_failed_run(conversation_id, provider.model, str(exc))
        _raise_if_retryable(settings, exc)
        logger.warning("conversation_reply_send_failed", error=str(exc))
        return TurnOutcome("send_failed", str(conversation_id)).as_dict()

    async with factory() as session:
        conversation = await conversation_repo.get_conversation(session, conversation_id)
        if conversation is None:
            raise ValueError(f"Conversation {conversation_id} disappeared mid-turn")
        lead = await session.get(Lead, conversation.lead_id)
        if lead is None:
            raise ValueError(f"Lead for conversation {conversation_id} disappeared mid-turn")

        sent_message = await conversation_repo.record_outbound_reply(
            session,
            lead=lead,
            conversation=conversation,
            body=reply_text,
            idempotency_key=idempotency_key,
            provider_message_id=result.provider_message_id,
            status=MessageStatus.SENT,
            sent_at=datetime.now(UTC),
        )
        await conversation_repo.record_turn(
            session,
            conversation=conversation,
            role=conversation_repo.ROLE_ASSISTANT,
            content=reply_text,
            message_id=sent_message.id,
            tool_calls={"executed": outcome.tool_calls} if outcome.tool_calls else None,
        )
        await conversation_repo.touch_outbound(session, conversation)

        # The AI extracted; the backend decides. `proposed_status` came from the
        # qualification rules reading the facts a tool recorded — never from the model
        # asserting a state ([D9], [D18]) — and it still goes through the §10 table.
        # A tap on "Interested" is interest even when the model only sent the
        # button script and recorded no facts, which left such leads at RESPONDED.
        if outcome.proposed_status is None:
            interest_status = status_for_interest_reply(lead.status, question)
            if interest_status is not None:
                await conversation_repo.merge_qualification_data(
                    session, lead, {FIELD_INTERESTED: True}
                )
                outcome.proposed_status = interest_status

        if outcome.proposed_status is not None and outcome.proposed_status is not lead.status:
            try:
                await conversation_repo.transition_lead(session, lead, outcome.proposed_status)
                logger.info(
                    "lead_status_advanced_by_rules",
                    new_status=outcome.proposed_status.value,
                )
            except LeadStateError as exc:
                # The rules only ever propose permitted transitions, so this means the
                # lead moved underneath us. Logged, not fatal: the reply is already
                # sent and the next turn will re-evaluate.
                logger.warning("lead_transition_rejected", error=str(exc))

        await _apply_conversation_state(session, conversation, outcome)

        session.add(
            _build_run(
                conversation_id=conversation.id,
                lead_id=lead.id,
                outcome=outcome,
                latency_ms=latency_ms,
                product_id=conversation.product_id,
            )
        )
        await session.commit()

    # After the commit, so the task cannot arrive before the booking row it names.
    # Enqueued only for a newly recorded booking, so a retried turn does not notify
    # the team twice about the same demo.
    if tool_context.notify_booking_id is not None:
        await _queue_booking_notification(settings, tool_context.notify_booking_id)

    # An offline demo request is not a booking — no event, no time — but the team
    # still has to hear about it ([D66]). Enqueued only when this turn newly
    # recorded the request, so a repeat collaborates with the fan-out's collapse
    # rather than re-announcing.
    if tool_context.notify_offline_demo:
        await _queue_offline_demo_notification(settings, lead_id)

    # A terminal booking failure is the one case the turn answers with a promise —
    # "a colleague will follow up" — so the team has to hear about it, or the
    # promise is hollow. Enqueued only when the flag survived the turn (any later
    # success clears it), with a deterministic task ID and a fan-out that
    # collapses repeats, so retries and repeat failures do not re-announce.
    if tool_context.notify_booking_failed is not None:
        await _queue_booking_failed_notification(
            settings, conversation_id, lead_id, tool_context.notify_booking_failed
        )

    # A lead that newly wants to register or asked for a person. Without this an
    # external-registration product's hottest leads reach nobody, and "the team will
    # reply here" would be a promise nobody keeps.
    if tool_context.notify_attention is not None:
        await _queue_lead_attention_notification(settings, lead_id, tool_context.notify_attention)

    # The lead has engaged, and the turn may have recorded facts or moved its status.
    # Best-effort by design: §14 forbids a CRM problem breaking the conversation, and
    # `queue_crm_sync` swallows its own failures.
    await queue_crm_sync(settings, lead_id)

    logger.info("conversation_turn_completed", latency_ms=latency_ms)
    return TurnOutcome("replied", str(conversation_id), replied=True).as_dict()


async def _queue_booking_notification(settings: Settings, booking_id: uuid.UUID) -> None:
    """Hand the confirmed booking to the notification task (§12, §13).

    A queueing failure is logged, not raised: the booking is confirmed and committed,
    and failing the turn here would re-run the whole conversation — including a second
    reply to the customer — to fix a notification.
    """
    try:
        await build_queue_provider(settings).enqueue(
            TaskRequest(
                task_type=TaskType.NOTIFY_BOOKING,
                # Deterministic, so a redelivered turn collapses into one task.
                task_id=f"notify-booking-{booking_id}",
                payload={"booking_id": str(booking_id)},
            )
        )
    except Exception as exc:  # noqa: BLE001 - a booking is not worth losing over this
        logger.warning(
            "booking_notification_enqueue_failed", booking_id=str(booking_id), error=str(exc)
        )


async def _queue_offline_demo_notification(settings: Settings, lead_id: uuid.UUID) -> None:
    """Hand a new offline demo request to the notification task ([D66]).

    Same failure contract as a booking notification: the request is recorded and
    committed, and failing the turn here would re-run the whole conversation —
    including a second reply to the customer — to fix a notification.
    """
    try:
        await build_queue_provider(settings).enqueue(
            TaskRequest(
                task_type=TaskType.NOTIFY_OFFLINE_DEMO,
                # Deterministic per lead, so a redelivered turn collapses into one
                # task; a repeat request collaborates with the fan-out's own
                # collapse rather than re-announcing.
                task_id=f"notify-offline-demo-{lead_id}",
                payload={"lead_id": str(lead_id)},
            )
        )
    except Exception as exc:  # noqa: BLE001 - a request is not worth losing over this
        logger.warning(
            "offline_demo_notification_enqueue_failed", lead_id=str(lead_id), error=str(exc)
        )


async def _queue_booking_failed_notification(
    settings: Settings, conversation_id: uuid.UUID, lead_id: uuid.UUID, reason: str
) -> None:
    """Hand a terminal booking failure to the notification task.

    Same failure contract as the other notification enqueues: best-effort, logged
    not raised — the reply already went out with the follow-up promise, and
    failing the turn here would re-run the whole conversation to fix a bell.
    """
    try:
        await build_queue_provider(settings).enqueue(
            TaskRequest(
                task_type=TaskType.NOTIFY_BOOKING_FAILED,
                # Deterministic per conversation, so a redelivered turn collapses
                # into one task; a repeat failure collaborates with the fan-out's
                # own collapse rather than re-announcing.
                task_id=f"notify-booking-failed-{conversation_id}",
                payload={"lead_id": str(lead_id), "reason": reason},
            )
        )
    except Exception as exc:  # noqa: BLE001 - a bell is not worth losing a turn over
        logger.warning(
            "booking_failed_notification_enqueue_failed",
            lead_id=str(lead_id),
            error=str(exc),
        )


async def _queue_lead_attention_notification(
    settings: Settings, lead_id: uuid.UUID, reason: str
) -> None:
    """Hand a hot lead to the notification task. Same best-effort contract as above."""
    try:
        await build_queue_provider(settings).enqueue(
            TaskRequest(
                task_type=TaskType.NOTIFY_LEAD_ATTENTION,
                # Deterministic per lead and reason, so a redelivered turn collapses.
                task_id=f"notify-lead-attention-{lead_id}-{reason.split()[0]}",
                payload={"lead_id": str(lead_id), "reason": reason},
            )
        )
    except Exception as exc:  # noqa: BLE001 - a bell is not worth losing a turn over
        logger.warning(
            "lead_attention_notification_enqueue_failed", lead_id=str(lead_id), error=str(exc)
        )


# ---------------------------------------------------------------- media and pause

# What the transcript records for a message the model cannot read, so its next turn
# knows something was sent rather than seeing an empty line.
MEDIA_TURN_PLACEHOLDER = "(sent a voice note, photo or file)"

# One media reply per burst: someone sending five photos gets one answer, not five.
MEDIA_REPLY_COOLDOWN_SECONDS = 600


def is_ai_paused(conversation: Conversation, *, now: datetime | None = None) -> bool:
    """Whether a team member has asked the assistant to stay quiet in this chat."""
    paused_until = conversation.ai_paused_until
    return paused_until is not None and paused_until > (now or datetime.now(UTC))


async def _reply_to_media(
    session: AsyncSession,
    *,
    settings: Settings,
    conversation: Conversation,
    lead: Lead,
    message: Message,
    idempotency_key: str,
) -> dict[str, str | bool]:
    """Answer a message with no text with the fixed "please type" reply.

    Sent under the turn's own reply key, so the redelivery check and the stranded
    sweep both see the message as answered.
    """
    _turn, created = await conversation_repo.record_turn_once(
        session,
        conversation=conversation,
        role=conversation_repo.ROLE_USER,
        content=MEDIA_TURN_PLACEHOLDER,
        message_id=message.id,
    )
    if created:
        await _advance_to_responded(session, lead)

    body = settings.media_reply_message
    if await _media_reply_sent_recently(session, conversation.id, body):
        await session.commit()
        logger.info("conversation_media_reply_skipped", reason="cooldown")
        return TurnOutcome("media_reply_cooldown", str(conversation.id)).as_dict()

    product = await session.get(Product, conversation.product_id)
    try:
        if product is None:  # pragma: no cover - conversations.product_id is a NOT NULL FK
            raise WhatsAppNotConfiguredError(f"Product {conversation.product_id} no longer exists")
        whatsapp = build_whatsapp_provider(settings, product=product)
        result = await whatsapp.send_text_message(
            OutboundTextMessage(to_e164=lead.phone_e164, body=body, idempotency_key=idempotency_key)
        )
    except WhatsAppNotConfiguredError as exc:
        await session.commit()
        logger.warning("conversation_media_reply_not_sent", error=str(exc))
        return TurnOutcome("whatsapp_not_configured", str(conversation.id)).as_dict()
    except ProviderError as exc:
        await session.commit()
        _raise_if_retryable(settings, exc)
        logger.warning("conversation_media_reply_send_failed", error=str(exc))
        return TurnOutcome("send_failed", str(conversation.id)).as_dict()

    sent = await conversation_repo.record_outbound_reply(
        session,
        lead=lead,
        conversation=conversation,
        body=body,
        idempotency_key=idempotency_key,
        provider_message_id=result.provider_message_id,
        status=MessageStatus.SENT,
        sent_at=datetime.now(UTC),
    )
    await conversation_repo.record_turn(
        session,
        conversation=conversation,
        role=conversation_repo.ROLE_ASSISTANT,
        content=body,
        message_id=sent.id,
    )
    await conversation_repo.touch_outbound(session, conversation)
    await session.commit()
    logger.info("conversation_media_reply_sent")
    return TurnOutcome("media_reply", str(conversation.id), replied=True).as_dict()


async def _is_auto_reply_loop(
    session: AsyncSession, conversation_id: uuid.UUID, message: Message
) -> bool:
    """Whether this inbound message is an automated reply repeating itself."""
    now = datetime.now(UTC)
    result = await session.execute(
        select(Message.created_at, Message.body).where(
            Message.conversation_id == conversation_id,
            Message.direction == MessageDirection.INBOUND,
            Message.id != message.id,
            Message.created_at >= now - AUTO_REPLY_LOOKBACK,
        )
    )
    earlier = [(row.created_at, row.body) for row in result]
    return looks_like_auto_reply(message.body or "", earlier, now=now)


async def _is_business_greeting(
    session: AsyncSession, conversation: Conversation, lead_id: uuid.UUID, message: Message
) -> bool:
    """Whether this inbound message is a business's automatic greeting or away message."""
    body = message.body or ""
    if not body.strip():
        return False
    first_reply_to_campaign = False
    campaign = await _last_campaign(session, lead_id, conversation.product_id)
    if campaign is not None and datetime.now(UTC) - campaign.sent_at <= GREETING_WINDOW:
        answered_since = (
            await session.execute(
                select(
                    exists().where(
                        Message.conversation_id == conversation.id,
                        Message.direction == MessageDirection.OUTBOUND,
                        Message.created_at >= campaign.sent_at,
                    )
                )
            )
        ).scalar()
        first_reply_to_campaign = not answered_since
    return looks_like_business_greeting(body, first_reply_to_campaign=first_reply_to_campaign)


async def _media_reply_sent_recently(
    session: AsyncSession, conversation_id: uuid.UUID, body: str
) -> bool:
    cutoff = datetime.now(UTC) - timedelta(seconds=MEDIA_REPLY_COOLDOWN_SECONDS)
    result = await session.execute(
        select(Message.id)
        .where(
            Message.conversation_id == conversation_id,
            Message.direction == MessageDirection.OUTBOUND,
            Message.created_at >= cutoff,
        )
        .where(Message.body == body)
        .limit(1)
    )
    return result.scalars().first() is not None


# ---------------------------------------------------------------- internals


def _registration_url(product: Product | None, segment: Segment | None) -> str | None:
    """The signup link this conversation is sent to: the segment's own, else the product's."""
    if segment is not None and segment.registration_url:
        return segment.registration_url
    return None if product is None else product.registration_url


@dataclass(frozen=True)
class LastCampaign:
    """The last campaign message that reached a lead."""

    template_name: str
    template_body: str | None
    segment_id: uuid.UUID
    sent_at: datetime


async def _last_campaign(
    session: AsyncSession, lead_id: uuid.UUID, product_id: uuid.UUID
) -> LastCampaign | None:
    row = (
        await session.execute(
            select(
                WhatsAppTemplate.name,
                WhatsAppTemplate.body_preview,
                Campaign.segment_id,
                CampaignRecipient.sent_at,
            )
            .join(Campaign, Campaign.template_id == WhatsAppTemplate.id)
            .join(CampaignRecipient, CampaignRecipient.campaign_id == Campaign.id)
            .where(
                CampaignRecipient.lead_id == lead_id,
                CampaignRecipient.sent_at.is_not(None),
                Campaign.product_id == product_id,
            )
            .order_by(CampaignRecipient.sent_at.desc())
            .limit(1)
        )
    ).first()
    return None if row is None else LastCampaign(row[0], row[1], row[2], row[3])


_REGISTER = re.compile(r"\bregist", re.IGNORECASE)


def _campaign_asks_to_register(campaign: LastCampaign) -> bool:
    """Whether the campaign message invites the customer to register in the app.

    The doctor-onboarding message says "Tap *Register Now* to join"; the Pod & Studio
    one only offers quick replies. Meta's buttons are not stored, so the body decides.
    """
    return bool(_REGISTER.search(campaign.template_body or ""))


# Recorded as the run's model when a button script went out with no model call.
BUTTON_SCRIPT_MODEL = "kb-button-script"


async def _campaign_for_message(
    session: AsyncSession, provider_message_id: object, product_id: uuid.UUID
) -> LastCampaign | None:
    """The campaign whose message this reply answers, from WhatsApp's reply context."""
    if not isinstance(provider_message_id, str) or not provider_message_id:
        return None
    row = (
        await session.execute(
            select(
                WhatsAppTemplate.name,
                WhatsAppTemplate.body_preview,
                Campaign.segment_id,
                CampaignRecipient.sent_at,
            )
            .join(Campaign, Campaign.template_id == WhatsAppTemplate.id)
            .join(CampaignRecipient, CampaignRecipient.campaign_id == Campaign.id)
            .where(
                CampaignRecipient.provider_message_id == provider_message_id,
                CampaignRecipient.sent_at.is_not(None),
                Campaign.product_id == product_id,
            )
            .limit(1)
        )
    ).first()
    return None if row is None else LastCampaign(row[0], row[1], row[2], row[3])


async def _button_script(
    session: AsyncSession,
    *,
    product_id: uuid.UUID,
    segment_id: uuid.UUID | None,
    template_name: str,
    label: str,
) -> ButtonScript | None:
    """The knowledge-base script for this template's button, if the reply is a tap on one.

    Best-effort: a lookup failure leaves the turn to the model rather than losing it.
    """
    if not label.strip():
        return None
    try:
        # A savepoint, so a failed lookup cannot spoil the turn's transaction.
        async with session.begin_nested():
            chunks = await knowledge_repo.button_script_chunks(
                session, product_id=product_id, segment_id=segment_id
            )
    except Exception as exc:  # noqa: BLE001 - the model path is the fallback
        logger.warning("conversation_button_script_lookup_failed", error=str(exc))
        return None
    return find_script(chunks, template_name=template_name, label=label)


async def _no_retrieval() -> RetrievalResult | None:
    return None


# Replies at most this long are taken as answers to the campaign (a button tap, "yes",
# "details") rather than questions that stand on their own.
_SHORT_REPLY_CHARS = 40


def _retrieval_query(question: str, campaign: LastCampaign | None) -> str:
    """Search the knowledge base for a short reply in the light of the campaign it answers.

    "I'm Interested" alone matches every campaign's guidance equally. KB scripts open
    with '<template> — reply to the "<Button>" button. Template <template>, button
    <Button>', so the query repeats that line with the exact template name. On
    1 December 2026 a query that led with the bare button phrase and spelled the name
    with spaces sent a "Visit Social Media" tap the 11 Nov campaign's links. The name
    with spaces stays too, for documents that write the topic in words.
    """
    if campaign is None or len(question.strip()) > _SHORT_REPLY_CHARS:
        return question
    name = campaign.template_name
    label = question.strip()
    topic = name.replace("_", " ")
    return f'{name} — reply to the "{label}" button. Template {name}, button {label}\n{topic}'


def _history_messages(history: list[Any]) -> list[LLMMessage]:
    """Turn the stored transcript into the provider's message shape.

    Only the conversation itself. The system prompt and the retrieved knowledge are
    assembled by the agent, which is where §11's rule about document text never
    overriding instructions is applied.
    """
    messages: list[LLMMessage] = []

    for turn in history:
        try:
            role = Role(turn.role)
        except ValueError:
            # An unknown role would be rejected by the provider. Treating it as a
            # system note keeps one bad row from breaking the whole conversation.
            role = Role.SYSTEM
        messages.append(LLMMessage(role=role, content=turn.content))

    return messages


async def _resolve_ai_config(
    settings: Settings, product_id: uuid.UUID, segment_id: uuid.UUID | None
) -> ResolvedAIConfig:
    """The configuration this turn runs with (§28.4).

    Its own session because it is read before the turn's write session opens, in the
    same shape as retrieval.
    """
    factory = get_session_factory()
    async with factory() as session:
        return await ai_config_repo.resolve_for(
            session,
            product_id=product_id,
            segment_id=segment_id,
            defaults=ai_config_repo.platform_defaults_from_settings(settings),
        )


async def _retrieve(
    settings: Settings,
    question: str,
    *,
    product_id: uuid.UUID | None,
    segment_id: uuid.UUID | None = None,
    config: ResolvedAIConfig | None = None,
) -> RetrievalResult | None:
    """Find knowledge relevant to what the customer asked (§11, §28.3, [D56]).

    Returns None when retrieval is off, unavailable, or **has no product to search**,
    which the agent reads the same way as "nothing relevant": it tells the model to use
    the approved fallback rather than answer unsupported. A retrieval failure must not
    lose the customer's turn — the platform can still reply from the conversation.

    **No product means no retrieval.** It never means "search whatever there is". A lead
    whose product is not yet known — the transitional rows [D41] leaves until Phase 23
    routes inbound messages — gets the approved fallback rather than another product's
    documents. Logged distinctly so a missing configuration is diagnosable rather than
    looking like a normal empty result.
    """
    if not settings.ai_retrieval_enabled or not question.strip():
        return None

    if product_id is None:
        # Not a failure and not an empty corpus: there is nothing this turn is entitled
        # to read. Phase 23 removes the case by giving every lead a product.
        logger.info("conversation_retrieval_no_product")
        return None

    try:
        embedding = build_embedding_provider(settings)
        vector = await embedding.embed_query(question)

        factory = get_session_factory()
        async with factory() as session:
            candidates = await knowledge_repo.search(
                session,
                product_id=product_id,
                segment_id=segment_id,
                query_vector=vector,
                limit=config.rag_top_k if config else settings.rag_top_k,
                # [D1]: comparing vectors from different models is meaningless, so a
                # search after a model change returns nothing rather than nonsense.
                embedding_model=embedding.model_id,
            )
            # The keyword half of hybrid retrieval: same rows, term match. Runs in
            # the same session right after dense — two indexed queries, no extra
            # round of architecture.
            keyword = await knowledge_repo.search_keyword(
                session,
                product_id=product_id,
                segment_id=segment_id,
                query_text=question,
                query_vector=vector,
                limit=config.rag_top_k if config else settings.rag_top_k,
            )

            if not candidates and not keyword:
                # Distinguishable from "nothing was similar enough": this says the
                # product has no eligible knowledge at all, which is a configuration
                # fact worth seeing in the logs.
                logger.info("conversation_retrieval_no_eligible_knowledge")
    except Exception as exc:  # noqa: BLE001 - retrieval is best-effort by design
        logger.warning("conversation_retrieval_failed", error=str(exc))
        return None

    return retrieve(
        candidates,
        keyword,
        policy=RetrievalPolicy(
            top_k=config.rag_top_k if config else settings.rag_top_k,
            min_similarity=(config.rag_min_similarity if config else settings.rag_min_similarity),
            max_context_chars=(
                config.rag_max_context_chars if config else settings.rag_max_context_chars
            ),
        ),
    )


# `_knowledge_base_id` was removed in Phase 21 ([D56]).
#
# It picked a knowledge base by name from `AI_KNOWLEDGE_BASE_NAME`, and fell back to
# `bases[0]` when exactly one existed. That fallback was the multi-product leak: the day
# a second product had a conversation before it had a knowledge base, its customers
# would have been answered from another product's documents — confidently, with
# citations, and with nothing in the logs to suggest anything was wrong.
#
# Knowledge ownership now comes from the product relationship instead, and `search`
# cannot be called without a product. There is deliberately no replacement: a lookup
# that chooses a base by name across products is exactly the ambiguity being removed.


async def _is_suppressed(session: AsyncSession, phone_e164: str) -> bool:
    result = await session.execute(
        select(WhatsAppSuppression.id).where(WhatsAppSuppression.phone_e164 == phone_e164)
    )
    return result.scalars().first() is not None


async def _advance_to_responded(session: AsyncSession, lead: Lead) -> None:
    """Record that the customer replied, if that is a step forward.

    Only ever moves NEW/CONTACTED to RESPONDED. A lead that is already QUALIFYING has
    obviously responded, and §10 permits no edge back.
    """
    if lead.status in {LeadStatus.NEW, LeadStatus.CONTACTED}:
        await conversation_repo.transition_lead(session, lead, LeadStatus.RESPONDED)


async def _maybe_send_first_reply_template(
    session: AsyncSession,
    *,
    conversation: Conversation,
    lead: Lead,
    message: Message,
    settings: Settings,
) -> dict[str, str | bool] | None:
    """Send the product's welcome template to a first-time sender, once.

    Returns the turn outcome when the welcome applied, else None to continue the
    normal AI path. "First time" means this lead has never received a
    conversation reply: broadcast rows carry no conversation, so a customer who
    only ever got a campaign still counts as unreached.

    Every exit except the send itself returns None — an unset selection (the
    placeholder state), a previous reply, a missing or misowned template, a
    revoked approval, missing header media, a lost number. A welcome must never
    lose the customer's turn; the AI path is always the fallback.
    """
    product = await session.get(Product, conversation.product_id)
    if product is None or product.first_reply_template_id is None:
        return None

    replied_before = (
        await session.execute(
            select(
                exists().where(
                    Message.lead_id == lead.id,
                    Message.direction == MessageDirection.OUTBOUND,
                    Message.conversation_id.is_not(None),
                )
            )
        )
    ).scalar()
    if replied_before:
        return None

    _turn, created = await conversation_repo.record_turn_once(
        session,
        conversation=conversation,
        role=conversation_repo.ROLE_USER,
        content=message.body or "",
        message_id=message.id,
    )
    if created:
        await _advance_to_responded(session, lead)

    template = await session.get(WhatsAppTemplate, product.first_reply_template_id)
    if (
        template is None
        or template.product_id != product.id
        or template.provider_status != META_STATUS_APPROVED
    ):
        logger.warning(
            "conversation_first_reply_skipped",
            reason="template_unusable",
            template_id=str(product.first_reply_template_id),
        )
        return None

    try:
        assert_header_media_available(
            header_type=template.header_type, media_url=template.header_media_url
        )
    except Exception as exc:  # noqa: BLE001 - media config is data, never fatal
        logger.warning(
            "conversation_first_reply_skipped", reason="template_media_missing", error=str(exc)
        )
        return None

    try:
        whatsapp = build_whatsapp_provider(settings, product=product)
    except WhatsAppNotConfiguredError as exc:
        logger.warning(
            "conversation_first_reply_skipped", reason="whatsapp_not_configured", error=str(exc)
        )
        return None

    idempotency_key = reply_idempotency_key(str(message.id))
    try:
        sent = await whatsapp.send_template_message(
            OutboundTemplateMessage(
                to_e164=lead.phone_e164,
                template_name=template.name,
                language=template.language,
                variables=_first_reply_variables(template, lead),
                idempotency_key=idempotency_key,
                header_type=template.header_type,
                header_media_url=template.header_media_url,
            )
        )
    except ProviderError as exc:
        await _record_failed_run(conversation.id, template.name, str(exc))
        _raise_if_retryable(settings, exc)
        logger.warning("conversation_first_reply_send_failed", error=str(exc))
        return TurnOutcome("send_failed", str(conversation.id)).as_dict()

    body = template.body_preview or ""
    sent_message = await conversation_repo.record_outbound_reply(
        session,
        lead=lead,
        conversation=conversation,
        body=body,
        idempotency_key=idempotency_key,
        provider_message_id=sent.provider_message_id,
        status=MessageStatus.SENT,
        sent_at=datetime.now(UTC),
        template_name=template.name,
    )
    await conversation_repo.record_turn(
        session,
        conversation=conversation,
        role=conversation_repo.ROLE_ASSISTANT,
        content=body,
        message_id=sent_message.id,
    )
    await conversation_repo.touch_outbound(session, conversation)

    if conversation.status is ConversationStatus.ACTIVE:
        await conversation_repo.transition_conversation(
            session, conversation, ConversationStatus.WAITING_FOR_USER
        )

    logger.info(
        "conversation_first_reply_sent",
        template_name=template.name,
        lead_id=str(lead.id),
    )
    return TurnOutcome("first_reply_template", str(conversation.id), replied=True).as_dict()


def _first_reply_variables(template: WhatsAppTemplate, lead: Lead | None) -> tuple[str, ...]:
    """Fill the welcome template's positional variables.

    The twin of `campaign_send._variables_for`: only the first is populated,
    with the contact's name, because that is the one convention the platform can
    rely on without knowing the template's text. Remaining variables are sent
    empty rather than guessed.
    """
    if template.variable_count <= 0:
        return ()

    name = (lead.full_name if lead else None) or "there"
    return (name, *("" for _ in range(template.variable_count - 1)))


async def _apply_conversation_state(
    session: AsyncSession, conversation: Conversation, outcome: AgentOutcome
) -> None:
    """Move the conversation according to what the turn actually did.

    A confirmed booking moves it to BOOKING — and only a confirmed one:
    `booked_event_id` is set by the tool after Calendar returned an event, never
    because the model said it booked something.
    """
    if outcome.booked_event_id and can_transition_conversation(
        conversation.status, ConversationStatus.BOOKING
    ):
        await conversation_repo.transition_conversation(
            session, conversation, ConversationStatus.BOOKING
        )
        return

    # We have spoken; it is the customer's turn. Only from ACTIVE: the table also
    # permits BOOKING → WAITING_FOR_USER, but a booking conversation is waiting on a
    # slot choice rather than on ordinary conversation, and Phase 11 owns when that
    # ends.
    if conversation.status is ConversationStatus.ACTIVE:
        await conversation_repo.transition_conversation(
            session, conversation, ConversationStatus.WAITING_FOR_USER
        )


def _run_tool_calls(outcome: AgentOutcome) -> dict[str, Any] | None:
    """The tool record for `ai_runs`.

    Only what actually ran, with its result. §21 needs to be able to explain why a
    customer was told what they were told, and a request that failed is as much a part
    of that as one that succeeded.
    """
    if not outcome.tool_calls:
        return None
    return {"executed": outcome.tool_calls}


def _build_run(
    *,
    conversation_id: uuid.UUID,
    lead_id: uuid.UUID,
    outcome: AgentOutcome,
    latency_ms: int,
    product_id: uuid.UUID | None = None,
) -> AIRun:
    from app.domain.enums import AIRunStatus

    return AIRun(
        conversation_id=conversation_id,
        lead_id=lead_id,
        # Taken from the conversation, never chosen here: a run belongs to whatever
        # product the interaction belongs to (§28.5). NULL only while the conversation
        # itself has none, which Phase 23 closes.
        product_id=product_id,
        # Recorded per run rather than assumed: [D17] leaves the model unchosen until
        # benchmarking, OpenRouter can fall back to another provider, and it may
        # therefore differ between runs.
        model=outcome.model,
        status=AIRunStatus.SUCCESS,
        prompt_tokens=outcome.prompt_tokens,
        completion_tokens=outcome.completion_tokens,
        latency_ms=latency_ms,
        tool_calls=_run_tool_calls(outcome),
        # Which chunks grounded the answer (§21). Without this, a wrong answer cannot
        # be traced back to the document that caused it. `reply_sanitized` rides along
        # because a model printing tool plumbing at a customer is a prompt or model
        # problem an operator needs to see, even though the turn itself succeeded.
        retrieved_chunk_ids=(
            {
                "chunk_ids": outcome.retrieved_chunk_ids,
                "used_fallback": outcome.used_fallback,
                "reply_sanitized": outcome.reply_sanitized,
            }
            if outcome.retrieved_chunk_ids or outcome.used_fallback or outcome.reply_sanitized
            else None
        ),
    )


async def _record_outcome_run(
    conversation_id: uuid.UUID, outcome: AgentOutcome, *, latency_ms: int
) -> None:
    """Record a run that produced nothing to send."""
    factory = get_session_factory()
    async with factory() as session:
        conversation = await session.get(Conversation, conversation_id)
        if conversation is None:
            return
        session.add(
            _build_run(
                conversation_id=conversation_id,
                lead_id=conversation.lead_id,
                outcome=outcome,
                latency_ms=latency_ms,
                product_id=conversation.product_id,
            )
        )
        await session.commit()


async def _record_failed_run(conversation_id: uuid.UUID, model: str, reason: str) -> None:
    """Record a failed run so §21 has the trail even when nothing was sent."""
    from app.domain.enums import AIRunStatus

    factory = get_session_factory()
    async with factory() as session:
        conversation = await session.get(Conversation, conversation_id)
        if conversation is None:
            # Nothing to attribute the run to. Previously this wrote a row with NULLs
            # in place of the lead and product; since Phase 23 the product is NOT NULL,
            # and inventing one to keep the trail would be the trade the wrong way
            # round — an unattributed run is worse than a missing one.
            logger.warning("ai_run_not_recorded", conversation_id=str(conversation_id))
            return

        session.add(
            AIRun(
                conversation_id=conversation_id,
                lead_id=conversation.lead_id,
                # Taken from the conversation, never chosen here (§28.5). The failure
                # path needs it as much as the success path: a run that failed still
                # belongs to the product whose customer was waiting on it.
                product_id=conversation.product_id,
                model=model,
                status=AIRunStatus.FAILED,
                error_message=reason[:1000],
            )
        )
        await session.commit()


def resolve_booking_capability(
    settings: Settings, product: Product | None
) -> tuple[SlotPolicy | None, CalendarProvider | None]:
    """The slot policy and calendar a conversation in `product` may book with ([D43]).

    `(None, None)` means the product cannot take bookings, and the booking tools will
    refuse. That is a normal state, not a failed turn: a product with no calendar can
    still answer questions, and nothing here reaches for a different calendar to avoid
    saying no.

    Three reasons, logged differently. An inactive product and a missing calendar are
    states someone chose, logged at info. A slot policy that does not resolve — an override that is invalid, or valid
    alone but not in combination — is a mistake someone needs to fix, and logged as one.
    """
    if product is None:  # pragma: no cover - conversations.product_id is a NOT NULL FK
        return None, None

    try:
        # Checked first: a deactivated product with a perfectly good calendar still must
        # not commit anyone's time (Phase 26).
        assert_accepts_new_activity(is_active=product.is_active, display_name=product.display_name)
        calendar = build_calendar_provider(settings, product=product)
        policy = resolve_slot_policy(settings, product)
    except ProductInactiveError:
        logger.info("booking_unavailable", reason="product_inactive", product_id=str(product.id))
        return None, None
    except CalendarNotConfiguredError:
        logger.info(
            "booking_unavailable", reason="calendar_not_configured", product_id=str(product.id)
        )
        return None, None
    except SlotPolicyError as exc:
        logger.warning(
            "booking_unavailable",
            reason="slot_policy_invalid",
            product_id=str(product.id),
            error=str(exc),
        )
        return None, None

    return policy, calendar


def _raise_if_retryable(settings: Settings, exc: ProviderError) -> None:
    """Re-raise as a retryable failure when another attempt could succeed.

    Attempt counting lives with the transport: Cloud Tasks knows how many times it has
    delivered this task, so the policy here only decides whether the failure class is
    worth retrying at all.
    """
    policy = RetryPolicy(
        max_attempts=settings.send_max_attempts,
        base_seconds=settings.send_backoff_base_seconds,
        max_seconds=settings.send_backoff_max_seconds,
        jitter=settings.send_backoff_jitter,
    )
    failure = classify(exc)
    if should_retry(failure=failure, attempts_made=1, policy=policy):
        raise RetryableSendError(
            str(exc),
            retry_after_seconds=backoff_seconds(attempts_made=1, policy=policy),
        ) from exc


__all__ = ["process_conversation_turn", "reply_idempotency_key"]
