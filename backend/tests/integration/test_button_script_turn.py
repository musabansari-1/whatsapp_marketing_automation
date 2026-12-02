"""A quick-reply tap gets its campaign's knowledge-base script word for word.

2 December 2026: a "Visit Social Media" tap on wellness_centers_new_2nd_dec got a
registration pitch, although the KB script held both links. The script now goes out
as written, with no model call, and the campaign is the one whose message the button
belongs to (WhatsApp's reply context), not merely the latest one.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.enums import (
    CampaignStatus,
    ConversationStatus,
    DocumentStatus,
    LeadStatus,
    MessageDirection,
    MessageStatus,
    RecipientStatus,
    TemplateCategory,
)
from app.integrations.llm import FakeLLMProvider
from app.integrations.queue import TaskRequest, TaskType
from app.integrations.whatsapp import FakeWhatsAppProvider
from app.persistence.models import (
    AIRun,
    Audience,
    Campaign,
    CampaignRecipient,
    Conversation,
    ConversationMessage,
    KnowledgeBase,
    KnowledgeChunk,
    KnowledgeDocument,
    Lead,
    Message,
    WhatsAppTemplate,
)
from app.worker.handlers.conversation import BUTTON_SCRIPT_MODEL, process_conversation_turn
from tests.integration.helpers import ensure_product_id, get_test_database_url, run_db

pytestmark = pytest.mark.integration

PHONE = "+919876500077"
WELLNESS = "wellness_centers_new_2nd_dec"
NEWER = "doctor_followup_3rd_dec"
SOCIAL_SCRIPT = (
    "See how LifeHerba helps wellness centres.\n🎥 Watch and share\nLinkedIn\n"
    "https://www.linkedin.com/feed/update/urn:li:activity:1\nInstagram\n"
    "https://www.instagram.com/reel/DgbyCYePVxG/\nLifeHerba. Natural Healing, Better Living."
)
# As the upload stored it: underscores gone, the previous chunk's tail in front.
WELLNESS_CHUNK = (
    "Natural Healing, Better Living. 🌱 wellnesscentersnew2nddec — reply to the "
    '"Visit Social Media" button. Template wellnesscentersnew2nddec, button Visit Social '
    f"Media, send exactly this message:\n{SOCIAL_SCRIPT}"
)
NEWER_CHUNK = (
    f'{NEWER} — reply to the "Visit Social Media" button. Template {NEWER}, send exactly '
    "this message:\nDoctor links\nhttps://www.instagram.com/reel/DOCTOR/"
)


@pytest.fixture
def env(
    engine: Any, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[FakeLLMProvider, FakeWhatsAppProvider]]:
    from app.core.config import reset_settings_cache
    from app.persistence import database

    monkeypatch.setenv("DATABASE_URL", get_test_database_url())
    reset_settings_cache()
    database._engine = None  # noqa: SLF001
    database._session_factory = None  # noqa: SLF001

    llm = FakeLLMProvider(default_text="A registration pitch from the model.")
    whatsapp = FakeWhatsAppProvider()
    monkeypatch.setattr("app.worker.handlers.conversation.build_llm_provider", lambda _s: llm)
    monkeypatch.setattr(
        "app.worker.handlers.conversation.build_whatsapp_provider", lambda _s, **_: whatsapp
    )

    async def clear(session: AsyncSession) -> None:
        await session.execute(delete(AIRun))
        await session.execute(delete(ConversationMessage))
        await session.execute(delete(Message))
        await session.execute(delete(Conversation))
        await session.execute(delete(CampaignRecipient))
        await session.execute(delete(Campaign))
        await session.execute(delete(Audience))
        await session.execute(
            delete(WhatsAppTemplate).where(WhatsAppTemplate.name.in_([WELLNESS, NEWER]))
        )
        await session.execute(delete(KnowledgeBase).where(KnowledgeBase.name == "button scripts"))
        await session.execute(delete(Lead))

    run_db(clear)
    yield llm, whatsapp
    run_db(clear)


def seed(*, tap: str, newer_campaign: bool = False) -> tuple[str, str]:
    """A lead the wellness campaign reached, the KB, and the tap. Returns the message
    id and the wellness campaign message's wamid."""

    async def create(session: AsyncSession) -> tuple[str, str]:
        product_id = await ensure_product_id(session)
        now = datetime.now(UTC)
        lead = Lead(
            phone_e164=PHONE, full_name="Asha", status=LeadStatus.CONTACTED, product_id=product_id
        )
        session.add(lead)
        await session.flush()

        async def campaign(name: str, sent_at: datetime) -> str:
            template = WhatsAppTemplate(
                name=name,
                language="en",
                provider_template_id=f"tpl-{uuid.uuid4()}",
                product_id=product_id,
                provider_status="APPROVED",
                category=TemplateCategory.MARKETING,
                variable_count=0,
                body_preview="Tap Register Now to get started.",
            )
            audience = Audience(name=f"{name} audience", product_id=product_id)
            session.add_all([template, audience])
            await session.flush()
            row = Campaign(
                name=name,
                audience_id=audience.id,
                product_id=product_id,
                template_id=template.id,
                status=CampaignStatus.COMPLETED,
            )
            session.add(row)
            await session.flush()
            wamid = f"wamid-{uuid.uuid4()}"
            session.add(
                CampaignRecipient(
                    campaign_id=row.id,
                    lead_id=lead.id,
                    phone_e164=PHONE,
                    status=RecipientStatus.DELIVERED,
                    provider_message_id=wamid,
                    sent_at=sent_at,
                )
            )
            return wamid

        wellness_wamid = await campaign(WELLNESS, now - timedelta(hours=2))
        if newer_campaign:
            await campaign(NEWER, now - timedelta(hours=1))

        base = KnowledgeBase(product_id=product_id, name="button scripts")
        session.add(base)
        await session.flush()
        for index, content in enumerate([NEWER_CHUNK, WELLNESS_CHUNK]):
            document = KnowledgeDocument(
                knowledge_base_id=base.id,
                title=f"kb {index}",
                status=DocumentStatus.READY,
                chunk_count=1,
            )
            session.add(document)
            await session.flush()
            session.add(KnowledgeChunk(document_id=document.id, chunk_index=0, content=content))

        conversation = Conversation(
            lead_id=lead.id,
            status=ConversationStatus.ACTIVE,
            last_inbound_at=now,
            product_id=product_id,
        )
        session.add(conversation)
        await session.flush()
        message = Message(
            lead_id=lead.id,
            conversation_id=conversation.id,
            product_id=product_id,
            direction=MessageDirection.INBOUND,
            status=MessageStatus.DELIVERED,
            provider_message_id=f"wamid-{uuid.uuid4()}",
            phone_e164=PHONE,
            body=tap,
            delivered_at=now,
        )
        session.add(message)
        await session.flush()
        return str(message.id), wellness_wamid

    return run_db(create)


def run_turn(message_id: str, context_message_id: str | None = None) -> dict[str, Any]:
    from app.persistence import database

    payload = {"message_id": message_id}
    if context_message_id:
        payload["context_message_id"] = context_message_id

    async def run() -> dict[str, Any]:
        database._engine = None  # noqa: SLF001
        database._session_factory = None  # noqa: SLF001
        try:
            return dict(
                await process_conversation_turn(
                    TaskRequest(
                        task_type=TaskType.PROCESS_CONVERSATION_TURN,
                        task_id=f"turn-{message_id}",
                        payload=payload,
                    )
                )
            )
        finally:
            await database.dispose_engine()

    return asyncio.run(run())


def run_models() -> list[str]:
    async def fetch(session: AsyncSession) -> list[str]:
        from sqlalchemy import select

        return list((await session.execute(select(AIRun.model))).scalars().all())

    return run_db(fetch)


def test_a_tap_gets_its_script_word_for_word_without_the_model(
    env: tuple[FakeLLMProvider, FakeWhatsAppProvider],
) -> None:
    llm, whatsapp = env
    message_id, _ = seed(tap="Visit Social Media")

    result = run_turn(message_id)

    assert result["replied"] is True
    assert [sent.body for sent in whatsapp.sent_texts] == [SOCIAL_SCRIPT]
    assert llm.call_count == 0
    assert run_models() == [BUTTON_SCRIPT_MODEL]


def test_the_tapped_message_names_the_campaign_even_after_a_newer_one(
    env: tuple[FakeLLMProvider, FakeWhatsAppProvider],
) -> None:
    _llm, whatsapp = env
    message_id, wellness_wamid = seed(tap="Visit Social Media", newer_campaign=True)

    run_turn(message_id, context_message_id=wellness_wamid)

    assert [sent.body for sent in whatsapp.sent_texts] == [SOCIAL_SCRIPT]


def test_without_context_the_latest_campaign_is_answered(
    env: tuple[FakeLLMProvider, FakeWhatsAppProvider],
) -> None:
    _llm, whatsapp = env
    message_id, _ = seed(tap="Visit Social Media", newer_campaign=True)

    run_turn(message_id)

    assert [sent.body for sent in whatsapp.sent_texts] == [
        "Doctor links\nhttps://www.instagram.com/reel/DOCTOR/"
    ]


def test_a_question_still_goes_to_the_model(
    env: tuple[FakeLLMProvider, FakeWhatsAppProvider],
) -> None:
    llm, whatsapp = env
    message_id, _ = seed(tap="What does it cost to list my centre?")

    run_turn(message_id)

    assert llm.call_count == 1
    assert [sent.body for sent in whatsapp.sent_texts] == ["A registration pitch from the model."]


def test_a_business_auto_reply_gets_no_answer(
    env: tuple[FakeLLMProvider, FakeWhatsAppProvider],
) -> None:
    llm, whatsapp = env
    message_id, _ = seed(
        tap="Thank you for contacting Mishra Ayurvedic! Please let us know how we can help you."
    )

    result = run_turn(message_id)

    assert result["result"] == "business_greeting"
    assert whatsapp.sent_texts == []
    assert llm.call_count == 0


def test_a_welcome_long_after_the_campaign_is_answered(
    env: tuple[FakeLLMProvider, FakeWhatsAppProvider],
) -> None:
    """The campaign went out two hours ago, so "Welcome to…" may well be a person."""
    llm, whatsapp = env
    message_id, _ = seed(tap="Welcome to our clinic, please tell me more about the app")

    run_turn(message_id)

    assert llm.call_count == 1
    assert len(whatsapp.sent_texts) == 1
