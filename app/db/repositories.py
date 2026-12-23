from uuid import UUID, uuid4

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.db.models import AgentJob, InboundEvent


def store_inbound_event(
    session: Session, provider_event_id: str, payload: dict[str, object]
) -> tuple[UUID, UUID, str]:
    proposed_event_id = uuid4()
    inserted_id = session.execute(
        insert(InboundEvent)
        .values(
            id=proposed_event_id,
            provider="telegram",
            provider_event_id=provider_event_id,
            payload=payload,
        )
        .on_conflict_do_nothing(constraint="uq_inbound_events_provider_provider_event_id")
        .returning(InboundEvent.id)
    ).scalar_one_or_none()

    if inserted_id is not None:
        event_id = inserted_id
        job = AgentJob(inbound_event_id=event_id)
        session.add(job)
        session.flush()
    else:
        event = session.scalar(
            select(InboundEvent).where(
                InboundEvent.provider == "telegram",
                InboundEvent.provider_event_id == provider_event_id,
            )
        )
        if event is None:
            raise RuntimeError("Conflicting inbound event could not be loaded")
        event_id = event.id
        event.delivery_attempts += 1
        job = session.scalar(select(AgentJob).where(AgentJob.inbound_event_id == event_id))
        if job is None:
            job = AgentJob(inbound_event_id=event_id)
            session.add(job)
            session.flush()

    return event_id, job.id, job.status


def mark_job_queued(session: Session, job_id: UUID) -> None:
    session.execute(
        update(AgentJob)
        .where(AgentJob.id == job_id, AgentJob.status == "pending")
        .values(status="queued")
    )