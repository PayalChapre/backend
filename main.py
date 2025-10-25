from typing import Optional, List
from enum import Enum
from datetime import datetime, timedelta, time
from zoneinfo import ZoneInfo
from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel, validator
from sqlmodel import Field, Session, SQLModel, create_engine, select, col

DB_FILE = "sqlite:///times.db"
engine = create_engine(DB_FILE, echo=False)

app = FastAPI(title="General Time Management API")


class Recurrence(str, Enum):
    none = "none"
    daily = "daily"
    weekly = "weekly"
    monthly = "monthly"


class EventBase(BaseModel):
    title: str
    description: Optional[str] = None
    start: datetime
    end: datetime
    timezone: Optional[str] = "UTC"
    recurrence: Recurrence = Recurrence.none
    recurrence_count: int = 0  # number of repeats, 0 means infinite/untimed for recurring events

    @validator("end")
    def end_after_start(cls, v, values):
        start = values.get("start")
        if start and v <= start:
            raise ValueError("end must be after start")
        return v

    @validator("timezone")
    def validate_tz(cls, v):
        try:
            ZoneInfo(v)
        except Exception:
            raise ValueError("invalid timezone")
        return v


class EventCreate(EventBase):
    pass


class EventUpdate(BaseModel):
    title: Optional[str]
    description: Optional[str]
    start: Optional[datetime]
    end: Optional[datetime]
    timezone: Optional[str]
    recurrence: Optional[Recurrence]
    recurrence_count: Optional[int]

    @validator("timezone")
    def validate_tz(cls, v):
        if v is None:
            return v
        try:
            ZoneInfo(v)
        except Exception:
            raise ValueError("invalid timezone")
        return v


class Event(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    title: str
    description: Optional[str] = None
    start: datetime
    end: datetime
    timezone: str = "UTC"
    recurrence: Recurrence = Recurrence.none
    recurrence_count: int = 0

    def duration(self) -> timedelta:
        return self.end - self.start

    def start_in_tz(self) -> datetime:
        return self.start.astimezone(ZoneInfo(self.timezone))

    def end_in_tz(self) -> datetime:
        return self.end.astimezone(ZoneInfo(self.timezone))


def create_db_and_tables():
    SQLModel.metadata.create_all(engine)


@app.on_event("startup")
def on_startup():
    create_db_and_tables()


# Helper - expand recurring events into occurrences within a time window
def expand_event_occurrences(ev: Event, window_start: datetime, window_end: datetime) -> List[Event]:
    occurrences = []
    # normalize to event tz when computing repetition intervals
    tz = ZoneInfo(ev.timezone)
    start = ev.start.astimezone(tz)
    end = ev.end.astimezone(tz)
    if ev.recurrence == Recurrence.none:
        if not (end < window_start or start > window_end):
            occurrences.append(ev)
        return occurrences

    # choose delta for recurrence
    delta = None
    if ev.recurrence == Recurrence.daily:
        delta = timedelta(days=1)
    elif ev.recurrence == Recurrence.weekly:
        delta = timedelta(weeks=1)
    elif ev.recurrence == Recurrence.monthly:
        # monthly is tricky; we add months by incrementing month number
        delta = "monthly"

    # iterate
    count = 0
    cur_start = start
    cur_end = end
    MAX_OCC = 1000  # safety cap
    while True:
        if ev.recurrence_count > 0 and count >= ev.recurrence_count:
            break
        if cur_end < window_start:
            # skip ahead
            pass
        elif cur_start > window_end:
            break
        # create occurrence event clone with adjusted tz-aware datetimes standardized to UTC for storage/return
        occ = Event(
            id=ev.id,
            title=ev.title,
            description=ev.description,
            start=cur_start.astimezone(ZoneInfo("UTC")),
            end=cur_end.astimezone(ZoneInfo("UTC")),
            timezone=ev.timezone,
            recurrence=ev.recurrence,
            recurrence_count=ev.recurrence_count,
        )
        if not (occ.end < window_start or occ.start > window_end):
            occurrences.append(occ)

        # step to next occurrence
        if delta == "monthly":
            # add one month to cur_start and cur_end conservatively
            def add_month(dt):
                year = dt.year + (dt.month // 12)
                month = dt.month + 1
                if month > 12:
                    month -= 12
                    year += 1
                day = min(dt.day, 28)  # avoid month-end problems (simple approach)
                return dt.replace(year=year, month=month, day=day)
            cur_start = add_month(cur_start)
            cur_end = add_month(cur_end)
        else:
            cur_start = cur_start + delta
            cur_end = cur_end + delta

        count += 1
        if count > MAX_OCC:
            break

    return occurrences


@app.post("/events", response_model=Event, status_code=201)
def create_event(event_in: EventCreate):
    # store times as tz-aware UTC
    tz = ZoneInfo(event_in.timezone)
    start_utc = event_in.start.astimezone(ZoneInfo("UTC"))
    end_utc = event_in.end.astimezone(ZoneInfo("UTC"))

    ev = Event(
        title=event_in.title,
        description=event_in.description,
        start=start_utc,
        end=end_utc,
        timezone=event_in.timezone,
        recurrence=event_in.recurrence,
        recurrence_count=event_in.recurrence_count,
    )
    with Session(engine) as session:
        session.add(ev)
        session.commit()
        session.refresh(ev)
    return ev


@app.get("/events", response_model=List[Event])
def list_events(
    window_start: Optional[datetime] = Query(None, description="Filter occurrences starting from (inclusive)"),
    window_end: Optional[datetime] = Query(None, description="Filter occurrences up to (inclusive)"),
):
    # If no window given return all base events (not expanded recurrences)
    with Session(engine) as session:
        q = select(Event)
        events = session.exec(q).all()

    if window_start is None or window_end is None:
        return events

    # expand occurrences for recurring events to return occurrences only within window
    all_occurrences: List[Event] = []
    for ev in events:
        occs = expand_event_occurrences(ev, window_start, window_end)
        all_occurrences.extend(occs)
    # sort by start
    all_occurrences.sort(key=lambda e: e.start)
    return all_occurrences


@app.get("/events/{event_id}", response_model=Event)
def get_event(event_id: int):
    with Session(engine) as session:
        ev = session.get(Event, event_id)
        if not ev:
            raise HTTPException(status_code=404, detail="Event not found")
        return ev


@app.put("/events/{event_id}", response_model=Event)
def update_event(event_id: int, event_in: EventUpdate):
    with Session(engine) as session:
        ev = session.get(Event, event_id)
        if not ev:
            raise HTTPException(status_code=404, detail="Event not found")
        update_data = event_in.dict(exclude_unset=True)
        if "start" in update_data:
            update_data["start"] = update_data["start"].astimezone(ZoneInfo("UTC"))
        if "end" in update_data:
            update_data["end"] = update_data["end"].astimezone(ZoneInfo("UTC"))
        for k, v in update_data.items():
            setattr(ev, k, v)
        # validate end > start
        if ev.end <= ev.start:
            raise HTTPException(status_code=400, detail="end must be after start")
        session.add(ev)
        session.commit()
        session.refresh(ev)
    return ev


@app.delete("/events/{event_id}", status_code=204)
def delete_event(event_id: int):
    with Session(engine) as session:
        ev = session.get(Event, event_id)
        if not ev:
            raise HTTPException(status_code=404, detail="Event not found")
        session.delete(ev)
        session.commit()
    return None


@app.get("/events/{event_id}/duration")
def event_duration(event_id: int):
    with Session(engine) as session:
        ev = session.get(Event, event_id)
        if not ev:
            raise HTTPException(status_code=404, detail="Event not found")
    dur = ev.duration()
    return {
        "event_id": ev.id,
        "duration_seconds": int(dur.total_seconds()),
        "duration_hh_mm_ss": str(dur),
    }


@app.get("/free_slots")
def find_free_slots(
    window_start: datetime = Query(...),
    window_end: datetime = Query(...),
    min_slot_minutes: int = Query(30, ge=1),
):
    """
    Return free time slots between window_start and window_end where no events exist.
    This expands recurring events within the window.
    """
    if window_end <= window_start:
        raise HTTPException(status_code=400, detail="window_end must be after window_start")

    with Session(engine) as session:
        q = select(Event)
        events = session.exec(q).all()

    # expand all occurrences
    occs: List[Event] = []
    for ev in events:
        occs.extend(expand_event_occurrences(ev, window_start, window_end))
    # normalize and sort occurrences by start in window tz (use UTC for simplicity)
    occs_sorted = sorted(occs, key=lambda e: e.start)

    free_slots = []
    cursor = window_start
    for ev in occs_sorted:
        if ev.start > cursor:
            gap = ev.start - cursor
            if gap >= timedelta(minutes=min_slot_minutes):
                free_slots.append({"start": cursor.isoformat(), "end": ev.start.isoformat(), "length_minutes": int(gap.total_seconds() // 60)})
        cursor = max(cursor, ev.end)
    # last gap
    if cursor < window_end:
        gap = window_end - cursor
        if gap >= timedelta(minutes=min_slot_minutes):
            free_slots.append({"start": cursor.isoformat(), "end": window_end.isoformat(), "length_minutes": int(gap.total_seconds() // 60)})

    return {"free_slots": free_slots}


@app.get("/summary")
def summary(window_start: Optional[datetime] = None, window_end: Optional[datetime] = None):
    """
    Simple usage summary: total scheduled seconds and total number of events (occurrences)
    If window not supplied it returns counts for all base events (not expanded).
    """
    with Session(engine) as session:
        all_events = session.exec(select(Event)).all()

    if window_start is None or window_end is None:
        return {"total_events": len(all_events)}

    occs = []
    for ev in all_events:
        occs.extend(expand_event_occurrences(ev, window_start, window_end))
    total_seconds = sum([(o.end - o.start).total_seconds() for o in occs])
    return {"occurrences": len(occs), "total_scheduled_seconds": int(total_seconds)}

# Run: uvicorn main:app --reload
