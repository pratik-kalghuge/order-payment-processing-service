import logging
from threading import Lock
from typing import Any
from uuid import UUID

from fastapi import FastAPI, HTTPException, Query
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from app.errors import register_error_handlers
from app.schemas import ErrorResponse

logger = logging.getLogger(__name__)


class EventMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: UUID
    event_type: str = Field(min_length=1)
    payload: dict[str, Any]
    created_at: AwareDatetime


def create_consumer_app() -> FastAPI:
    application = FastAPI(title="Mock event consumer", responses={422: {"model": ErrorResponse}})
    register_error_handlers(application)
    events, mutex = {}, Lock()
    application.state.events = events

    @application.get("/health")
    def health():
        return {"status": "ok"}

    @application.post("/events")
    def consume(event: EventMessage):
        with mutex:
            duplicate = event.id in events
            if not duplicate:
                events[event.id] = event.model_dump(mode="json")
                logger.info("Processed %s: %s", event.event_type, event.id)
        return {"status": "ok", "duplicate": duplicate}

    @application.get("/events")
    def list_events(order_id: UUID | None = None, limit: int = Query(default=100, ge=1, le=1000)):
        with mutex:
            matching = [event for event in events.values()
                if order_id is None or event["payload"].get("order_id") == str(order_id)]
            return matching[-limit:]

    @application.get("/events/{event_id}")
    def get_event(event_id: UUID):
        with mutex:
            event = events.get(event_id)
            if event is None:
                raise HTTPException(404, "Event not found")
            return event

    return application


app = create_consumer_app()
