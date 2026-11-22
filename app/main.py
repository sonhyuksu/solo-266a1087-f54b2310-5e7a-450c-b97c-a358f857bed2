"""FastAPI application for bearing exposure statistics."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Body, FastAPI, Path, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import (
    AliasChoices,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from . import service
from .db import get_db_path, init_db, reader
from .service import InvalidRequest


# --------------------------------------------------------------------------
# Request / response schemas
# --------------------------------------------------------------------------


def _coerce_date(value: object) -> object:
    """Accept ``YYYY-MM-DD`` as well as ISO timestamps and ``date`` objects."""

    if isinstance(value, str):
        text = value.strip()
        if len(text) > 10 and ("T" in text or " " in text):
            return text[:10]
    return value


IsoDate = Annotated[date, BeforeValidator(_coerce_date)]

SerialField = Annotated[
    str,
    Field(
        min_length=1,
        max_length=200,
        validation_alias=AliasChoices(
            "serial_number", "serialNumber", "serial", "bearing_serial", "sn"
        ),
        serialization_alias="serial_number",
    ),
]
BatchField = Annotated[
    str,
    Field(
        min_length=1,
        max_length=200,
        validation_alias=AliasChoices("batch", "batch_no", "batch_number", "batch_id"),
        serialization_alias="batch",
    ),
]
OptionalBatchField = Annotated[
    str | None,
    Field(
        default=None,
        min_length=1,
        max_length=200,
        validation_alias=AliasChoices("batch", "batch_no", "batch_number", "batch_id"),
        serialization_alias="batch",
    ),
]
InstallDateField = Annotated[
    IsoDate,
    Field(
        validation_alias=AliasChoices(
            "first_install_date",
            "first_installed_on",
            "install_date",
            "installed_on",
        ),
        serialization_alias="first_install_date",
    ),
]
FailureDateField = Annotated[
    IsoDate | None,
    Field(
        validation_alias=AliasChoices(
            "first_failure_date", "first_failed_on", "failure_date", "failed_on"
        ),
        serialization_alias="first_failure_date",
    ),
]
RecordIdAliases = AliasChoices(
    "record_id", "recordId", "record_no", "record_number"
)
StartDateField = Annotated[
    IsoDate,
    Field(
        validation_alias=AliasChoices(
            "start_date", "start", "started_on", "from_date", "date_from"
        ),
        serialization_alias="start_date",
    ),
]
EndDateField = Annotated[
    IsoDate,
    Field(
        validation_alias=AliasChoices(
            "end_date", "end", "ended_on", "to_date", "date_to"
        ),
        serialization_alias="end_date",
    ),
]
OptionalEndDateField = Annotated[
    IsoDate | None,
    Field(
        default=None,
        validation_alias=AliasChoices(
            "end_date", "end", "ended_on", "to_date", "date_to"
        ),
        serialization_alias="end_date",
    ),
]


class BearingCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    serial_number: SerialField
    batch: BatchField
    first_install_date: InstallDateField
    first_failure_date: FailureDateField = None

    @field_validator("serial_number", "batch")
    @classmethod
    def _strip(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be blank")
        return value


class FailureUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    first_failure_date: FailureDateField = None


class IntervalUpsert(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    record_id: Annotated[
        str | None,
        Field(
            default=None,
            min_length=1,
            max_length=200,
            validation_alias=RecordIdAliases,
            serialization_alias="record_id",
        ),
    ] = None
    start_date: StartDateField
    end_date: EndDateField

    @field_validator("record_id")
    @classmethod
    def _strip(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not value:
            raise ValueError("must not be blank")
        return value

    @model_validator(mode="after")
    def _ordered(self) -> "IntervalUpsert":
        if self.end_date < self.start_date:
            raise ValueError("end_date must not precede start_date")
        return self


class IntervalOut(BaseModel):
    record_id: str
    start_date: date
    end_date: date


class BearingOut(BaseModel):
    serial_number: str
    batch: str
    first_install_date: date
    first_failure_date: date | None
    intervals: list[IntervalOut]


class ExposureResponse(BaseModel):
    batch: str
    age_start: int
    age_end: int
    at_risk_bearing_days: int
    failure_count: int


# --------------------------------------------------------------------------
# Gauge re-measurement schemas
# --------------------------------------------------------------------------

TicketNoField = Annotated[
    str,
    Field(
        min_length=1,
        max_length=200,
        validation_alias=AliasChoices(
            "ticket_no",
            "ticket",
            "ticket_number",
            "ticket_id",
            "ticketNo",
            "order_no",
            "order_number",
            "sheet_no",
            "voucher_no",
            "work_order_no",
            "remeasure_no",
            "measurement_no",
        ),
        serialization_alias="ticket_no",
    ),
]
OptionalTicketNoField = Annotated[
    str | None,
    Field(
        default=None,
        min_length=1,
        max_length=200,
        validation_alias=AliasChoices(
            "ticket_no",
            "ticket",
            "ticket_number",
            "ticket_id",
            "ticketNo",
            "order_no",
            "order_number",
            "sheet_no",
            "voucher_no",
            "work_order_no",
            "remeasure_no",
            "measurement_no",
        ),
        serialization_alias="ticket_no",
    ),
]
MeasuredOnField = Annotated[
    IsoDate,
    Field(
        validation_alias=AliasChoices(
            "measured_on",
            "measure_date",
            "measurement_date",
            "measured_date",
            "measured_at",
            "measure_time",
            "test_date",
            "date",
        ),
        serialization_alias="measured_on",
    ),
]
FirstGaugeField = Annotated[
    str,
    Field(
        min_length=1,
        max_length=200,
        validation_alias=AliasChoices(
            "first_gauge",
            "first_gauge_no",
            "gauge_a",
            "gauge_1",
            "gauge1",
            "before_gauge",
            "gauge_before",
            "first_instrument",
            "instrument_a",
            "before_instrument",
        ),
        serialization_alias="first_gauge",
    ),
]
SecondGaugeField = Annotated[
    str,
    Field(
        min_length=1,
        max_length=200,
        validation_alias=AliasChoices(
            "second_gauge",
            "second_gauge_no",
            "gauge_b",
            "gauge_2",
            "gauge2",
            "after_gauge",
            "gauge_after",
            "second_instrument",
            "instrument_b",
            "after_instrument",
        ),
        serialization_alias="second_gauge",
    ),
]
ReadingDiffField = Annotated[
    int,
    Field(
        validation_alias=AliasChoices(
            "reading_diff",
            "reading_difference",
            "read_diff",
            "reading_delta",
            "diff",
            "difference",
            "delta",
        ),
        serialization_alias="reading_diff",
    ),
]
ToleranceField = Annotated[
    int,
    Field(
        ge=0,
        validation_alias=AliasChoices(
            "tolerance",
            "allowance",
            "allowed_error",
            "permitted_deviation",
            "tolerance_um",
        ),
        serialization_alias="tolerance",
    ),
]
MaxAbsDeviationField = Annotated[
    int,
    Field(
        ge=0,
        validation_alias=AliasChoices(
            "max_abs_deviation",
            "max_deviation",
            "max_absolute_deviation",
            "max_allowed_deviation",
            "allowed_deviation",
            "abs_deviation_limit",
            "deviation_limit",
            "max_abs_diff",
            "abs_limit",
            "limit",
        ),
        serialization_alias="max_abs_deviation",
    ),
]


def _strip_non_blank(value: str, name: str) -> str:
    text = value.strip()
    if not text:
        raise ValueError(f"{name} must not be blank")
    return text


class MeasurementUpsert(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    ticket_no: TicketNoField
    serial_number: SerialField
    measured_on: MeasuredOnField
    first_gauge: FirstGaugeField
    second_gauge: SecondGaugeField
    reading_diff: ReadingDiffField
    tolerance: ToleranceField

    @field_validator("ticket_no")
    @classmethod
    def _ticket_no(cls, value: str) -> str:
        return _strip_non_blank(value, "ticket_no")

    @field_validator("serial_number")
    @classmethod
    def _serial(cls, value: str) -> str:
        return _strip_non_blank(value, "serial_number")

    @field_validator("first_gauge", "second_gauge")
    @classmethod
    def _gauges(cls, value: str) -> str:
        return _strip_non_blank(value, "gauge")

    @model_validator(mode="after")
    def _different_gauges(self) -> "MeasurementUpsert":
        if self.first_gauge == self.second_gauge:
            raise ValueError("the two gauges must be different")
        return self


class MeasurementUpsertByTicket(BaseModel):
    """Body for ``PUT /gauge-measurements/{ticket_no}``: the number is implied."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    ticket_no: OptionalTicketNoField = None
    serial_number: SerialField
    measured_on: MeasuredOnField
    first_gauge: FirstGaugeField
    second_gauge: SecondGaugeField
    reading_diff: ReadingDiffField
    tolerance: ToleranceField

    @field_validator("ticket_no")
    @classmethod
    def _ticket_no(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _strip_non_blank(value, "ticket_no")

    @field_validator("serial_number")
    @classmethod
    def _serial(cls, value: str) -> str:
        return _strip_non_blank(value, "serial_number")

    @field_validator("first_gauge", "second_gauge")
    @classmethod
    def _gauges(cls, value: str) -> str:
        return _strip_non_blank(value, "gauge")

    @model_validator(mode="after")
    def _different_gauges(self) -> "MeasurementUpsertByTicket":
        if self.first_gauge == self.second_gauge:
            raise ValueError("the two gauges must be different")
        return self


class MeasurementUpsertBySerial(BaseModel):
    """Body for ``POST /bearings/{serial}/gauge-measurements``."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    ticket_no: TicketNoField
    serial_number: Annotated[
        str | None,
        Field(
            default=None,
            min_length=1,
            max_length=200,
            validation_alias=AliasChoices(
                "serial_number", "serialNumber", "serial", "bearing_serial", "sn"
            ),
            serialization_alias="serial_number",
        ),
    ] = None
    measured_on: MeasuredOnField
    first_gauge: FirstGaugeField
    second_gauge: SecondGaugeField
    reading_diff: ReadingDiffField
    tolerance: ToleranceField

    @field_validator("ticket_no")
    @classmethod
    def _ticket_no(cls, value: str) -> str:
        return _strip_non_blank(value, "ticket_no")

    @field_validator("serial_number")
    @classmethod
    def _serial(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _strip_non_blank(value, "serial_number")

    @field_validator("first_gauge", "second_gauge")
    @classmethod
    def _gauges(cls, value: str) -> str:
        return _strip_non_blank(value, "gauge")

    @model_validator(mode="after")
    def _different_gauges(self) -> "MeasurementUpsertBySerial":
        if self.first_gauge == self.second_gauge:
            raise ValueError("the two gauges must be different")
        return self


class MeasurementOut(BaseModel):
    ticket_no: str
    serial_number: str
    measured_on: date
    first_gauge: str
    second_gauge: str
    reading_diff: int
    tolerance: int


class GaugeCheckCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    batch: BatchField
    start_date: StartDateField
    end_date: OptionalEndDateField = None
    first_gauge: FirstGaugeField
    second_gauge: SecondGaugeField
    max_abs_deviation: MaxAbsDeviationField

    @field_validator("batch")
    @classmethod
    def _batch(cls, value: str) -> str:
        return _strip_non_blank(value, "batch")

    @field_validator("first_gauge", "second_gauge")
    @classmethod
    def _gauges(cls, value: str) -> str:
        return _strip_non_blank(value, "gauge")

    @property
    def effective_end_date(self) -> date:
        return self.end_date if self.end_date is not None else self.start_date

    @model_validator(mode="after")
    def _ordered(self) -> "GaugeCheckCreate":
        if self.end_date is not None and self.end_date < self.start_date:
            raise ValueError("end_date must not precede start_date")
        if self.first_gauge == self.second_gauge:
            raise ValueError("the two gauges must be different")
        return self


class GaugeCheckCreateForBatch(BaseModel):
    """Same body for the batch-in-path form; ``batch`` is implied there."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    batch: OptionalBatchField = None
    start_date: StartDateField
    end_date: OptionalEndDateField = None
    first_gauge: FirstGaugeField
    second_gauge: SecondGaugeField
    max_abs_deviation: MaxAbsDeviationField

    @field_validator("batch")
    @classmethod
    def _batch(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _strip_non_blank(value, "batch")

    @field_validator("first_gauge", "second_gauge")
    @classmethod
    def _gauges(cls, value: str) -> str:
        return _strip_non_blank(value, "gauge")

    @property
    def effective_end_date(self) -> date:
        return self.end_date if self.end_date is not None else self.start_date

    @model_validator(mode="after")
    def _ordered(self) -> "GaugeCheckCreateForBatch":
        if self.end_date is not None and self.end_date < self.start_date:
            raise ValueError("end_date must not precede start_date")
        if self.first_gauge == self.second_gauge:
            raise ValueError("the two gauges must be different")
        return self


class GaugeTicketOut(BaseModel):
    ticket_no: str
    serial_number: str
    measured_on: date
    first_gauge: str
    second_gauge: str
    reading_diff: int
    tolerance: int


class ConflictConstraintOut(BaseModel):
    from_gauge: str
    to_gauge: str
    ticket_no: str
    weight: int


class ConflictOut(BaseModel):
    gauges: list[str]
    tickets: list[str]
    constraints: list[ConflictConstraintOut]
    total_weight: int


class GaugeCheckOut(BaseModel):
    check_id: str
    batch: str
    start_date: date
    end_date: date
    first_gauge: str
    second_gauge: str
    max_abs_deviation: int
    status: str
    evidence_sufficient: bool
    message: str
    mergeable: bool | None
    can_merge: bool | None
    lower_bound: int | None
    upper_bound: int | None
    min_diff: int | None
    max_diff: int | None
    gauges: list[str]
    tickets: list[GaugeTicketOut]
    conflict: ConflictOut | None


# --------------------------------------------------------------------------
# App wiring
# --------------------------------------------------------------------------


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db(get_db_path())
    yield


app = FastAPI(
    title="Bearing Early-Failure Exposure Service",
    version="1.0.0",
    description=(
        "Ledger of bearing batches, first installation/failure dates, and "
        "operation intervals.  Exposes saved per-batch at-risk bearing-day and "
        "failure counts for closed age ranges (age 0 = first installation day)."
    ),
    lifespan=lifespan,
)


def db_path() -> str:
    return get_db_path()


def _bearing_out(record: service.BearingRecord) -> BearingOut:
    return BearingOut(
        serial_number=record.serial_number,
        batch=record.batch,
        first_install_date=record.first_install_date,
        first_failure_date=record.first_failure_date,
        intervals=[
            IntervalOut(record_id=rid, start_date=start, end_date=end)
            for rid, start, end in record.intervals
        ],
    )


def _error(status_code: int, detail: str) -> JSONResponse:
    return JSONResponse(status_code=status_code, content={"detail": detail})


@app.exception_handler(service.ServiceError)
async def _service_error_handler(request: Request, exc: service.ServiceError) -> JSONResponse:
    return _error(exc.status_code, exc.detail)


@app.exception_handler(RequestValidationError)
async def _validation_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    errors = exc.errors()
    if errors:
        first = errors[0]
        location = ".".join(str(part) for part in first.get("loc", ())[1:])
        message = first.get("msg", "invalid request")
        detail = f"{location}: {message}" if location else message
    else:
        detail = "invalid request"
    return _error(422, detail)


@app.get("/health", tags=["ops"])
def health() -> dict[str, str]:
    return {"status": "ok"}


router = APIRouter()


@router.get("/batches", tags=["query"])
def batches() -> dict[str, list[str]]:
    with reader(db_path()) as conn:
        return {"batches": list(service.list_batches(conn))}


@router.post("/bearings", tags=["ledger"])
def create_bearing(payload: BearingCreate) -> JSONResponse:
    record, created = service.register_bearing(
        db_path(),
        payload.serial_number,
        payload.batch,
        payload.first_install_date,
        payload.first_failure_date,
    )
    body = _bearing_out(record).model_dump(mode="json")
    body["created"] = created
    return JSONResponse(status_code=201 if created else 200, content=body)


@router.get("/bearings", response_model=list[BearingOut], tags=["ledger"])
def read_bearings() -> list[BearingOut]:
    with reader(db_path()) as conn:
        return [_bearing_out(record) for record in service.list_bearings(conn)]


@router.get("/bearings/{serial_number}", response_model=BearingOut, tags=["ledger"])
def read_bearing(serial_number: Annotated[str, Path(min_length=1)]) -> BearingOut:
    with reader(db_path()) as conn:
        return _bearing_out(service.get_bearing(conn, serial_number))


@router.put(
    "/bearings/{serial_number}/failure",
    response_model=BearingOut,
    tags=["ledger"],
)
@router.post(
    "/bearings/{serial_number}/failure",
    response_model=BearingOut,
    tags=["ledger"],
    include_in_schema=False,
)
def report_failure(
    serial_number: Annotated[str, Path(min_length=1)],
    payload: FailureUpdate = Body(...),
) -> BearingOut:
    record = service.set_first_failure_date(
        db_path(), serial_number, payload.first_failure_date
    )
    return _bearing_out(record)


@router.put(
    "/bearings/{serial_number}/intervals/{record_id}",
    response_model=BearingOut,
    tags=["ledger"],
)
def put_interval(
    serial_number: Annotated[str, Path(min_length=1)],
    record_id: Annotated[str, Path(min_length=1)],
    payload: IntervalUpsert = Body(...),
) -> BearingOut:
    if payload.record_id is not None and payload.record_id != record_id:
        raise InvalidRequest("record_id in the path and body must match")
    record, _ = service.put_operation_interval(
        db_path(),
        serial_number,
        record_id,
        payload.start_date,
        payload.end_date,
    )
    return _bearing_out(record)


@router.post("/bearings/{serial_number}/intervals", tags=["ledger"])
def post_interval(
    serial_number: Annotated[str, Path(min_length=1)],
    payload: IntervalUpsert = Body(...),
) -> JSONResponse:
    if payload.record_id is None:
        raise InvalidRequest("record_id is required")
    record, created = service.put_operation_interval(
        db_path(),
        serial_number,
        payload.record_id,
        payload.start_date,
        payload.end_date,
    )
    return JSONResponse(
        status_code=201 if created else 200,
        content=_bearing_out(record).model_dump(mode="json"),
    )


@router.delete(
    "/bearings/{serial_number}/intervals/{record_id}",
    response_model=BearingOut,
    tags=["ledger"],
)
def delete_interval(
    serial_number: Annotated[str, Path(min_length=1)],
    record_id: Annotated[str, Path(min_length=1)],
) -> BearingOut:
    record = service.delete_operation_interval(db_path(), serial_number, record_id)
    return _bearing_out(record)


def _exposure(batch: str, age_start: int, age_end: int) -> ExposureResponse:
    if age_end < age_start:
        raise InvalidRequest("age_end must be greater than or equal to age_start")
    with reader(db_path()) as conn:
        bearing_days, failures = service.query_batch_stats(conn, batch, age_start, age_end)
    return ExposureResponse(
        batch=batch,
        age_start=age_start,
        age_end=age_end,
        at_risk_bearing_days=bearing_days,
        failure_count=failures,
    )


@router.get("/exposure", response_model=ExposureResponse, tags=["query"])
def exposure(
    batch: Annotated[
        str,
        Query(
            min_length=1,
            validation_alias=AliasChoices("batch", "batch_no", "batch_number", "batch_id"),
        ),
    ],
    age_start: Annotated[
        int,
        Query(
            ge=0,
            validation_alias=AliasChoices(
                "age_start", "start_age", "day_from", "from_day", "min_age"
            ),
        ),
    ] = 0,
    age_end: Annotated[
        int | None,
        Query(
            ge=0,
            validation_alias=AliasChoices(
                "age_end", "end_age", "day_to", "to_day", "max_age"
            ),
        ),
    ] = None,
) -> ExposureResponse:
    if age_end is None:
        age_end = age_start
    return _exposure(batch, age_start, age_end)


@router.get(
    "/batches/{batch}/exposure",
    response_model=ExposureResponse,
    tags=["query"],
)
def batch_exposure(
    batch: Annotated[str, Path(min_length=1)],
    age_start: Annotated[
        int,
        Query(
            ge=0,
            validation_alias=AliasChoices(
                "age_start", "start_age", "day_from", "from_day", "min_age"
            ),
        ),
    ] = 0,
    age_end: Annotated[
        int | None,
        Query(
            ge=0,
            validation_alias=AliasChoices(
                "age_end", "end_age", "day_to", "to_day", "max_age"
            ),
        ),
    ] = None,
) -> ExposureResponse:
    if age_end is None:
        age_end = age_start
    return _exposure(batch, age_start, age_end)


@router.get(
    "/batches/{batch}/exposure/points",
    tags=["query"],
    include_in_schema=False,
)
def batch_exposure_points(
    batch: Annotated[str, Path(min_length=1)],
    age_start: Annotated[int, Query(ge=0)] = 0,
    age_end: Annotated[int | None, Query(ge=0)] = None,
) -> dict[str, object]:
    """Optional per-age view backed by the saved segments.

    The range in this response is expanded from stored segments only; no
    bearing's operation interval is re-expanded and nothing is persisted.
    """

    if age_end is None:
        age_end = age_start
    if age_end < age_start:
        raise InvalidRequest("age_end must be greater than or equal to age_start")
    with reader(db_path()) as conn:
        rows = service.query_batch_series(conn, batch, age_start, age_end)
    return {
        "batch": batch,
        "age_start": age_start,
        "age_end": age_end,
        "points": [
            {
                "age": age,
                "at_risk_bearing_days": bearing_days,
                "failure_count": failures,
            }
            for age, bearing_days, failures in rows
        ],
    }


# --------------------------------------------------------------------------
# Gauge re-measurement endpoints
# --------------------------------------------------------------------------


def _measurement_out(record: service.MeasurementRecord) -> MeasurementOut:
    return MeasurementOut(
        ticket_no=record.ticket_no,
        serial_number=record.serial_number,
        measured_on=record.measured_on,
        first_gauge=record.first_gauge,
        second_gauge=record.second_gauge,
        reading_diff=record.reading_diff,
        tolerance=record.tolerance,
    )


@router.put(
    "/gauge-measurements/{ticket_no}",
    response_model=MeasurementOut,
    tags=["gauge"],
)
@router.post(
    "/gauge-measurements/{ticket_no}",
    response_model=MeasurementOut,
    tags=["gauge"],
    include_in_schema=False,
)
def put_measurement(
    ticket_no: Annotated[str, Path(min_length=1)],
    payload: MeasurementUpsertByTicket = Body(...),
) -> MeasurementOut:
    ticket_no = ticket_no.strip()
    if not ticket_no:
        raise InvalidRequest("ticket_no must not be empty")
    if payload.ticket_no is not None and payload.ticket_no != ticket_no:
        raise InvalidRequest("ticket_no in the path and body must match")
    record, _ = service.put_measurement(
        db_path(),
        ticket_no,
        payload.serial_number,
        payload.measured_on,
        payload.first_gauge,
        payload.second_gauge,
        payload.reading_diff,
        payload.tolerance,
    )
    return _measurement_out(record)


@router.post("/gauge-measurements", tags=["gauge"])
def post_measurement(payload: MeasurementUpsert = Body(...)) -> JSONResponse:
    record, created = service.put_measurement(
        db_path(),
        payload.ticket_no,
        payload.serial_number,
        payload.measured_on,
        payload.first_gauge,
        payload.second_gauge,
        payload.reading_diff,
        payload.tolerance,
    )
    return JSONResponse(
        status_code=201 if created else 200,
        content=_measurement_out(record).model_dump(mode="json"),
    )


@router.get(
    "/gauge-measurements",
    response_model=list[MeasurementOut],
    tags=["gauge"],
)
def read_measurements(
    serial_number: Annotated[
        str | None,
        Query(
            min_length=1,
            validation_alias=AliasChoices(
                "serial_number", "serial", "bearing_serial", "sn"
            ),
        ),
    ] = None,
) -> list[MeasurementOut]:
    with reader(db_path()) as conn:
        return [
            _measurement_out(record)
            for record in service.list_measurements(conn, serial_number)
        ]


@router.get(
    "/gauge-measurements/{ticket_no}",
    response_model=MeasurementOut,
    tags=["gauge"],
)
def read_measurement(ticket_no: Annotated[str, Path(min_length=1)]) -> MeasurementOut:
    with reader(db_path()) as conn:
        return _measurement_out(service.get_measurement(conn, ticket_no))


@router.delete("/gauge-measurements/{ticket_no}", status_code=204, tags=["gauge"])
def delete_measurement(ticket_no: Annotated[str, Path(min_length=1)]) -> Response:
    service.delete_measurement(db_path(), ticket_no)
    return Response(status_code=204)


def _check_out(result: service.GaugeCheckResult) -> GaugeCheckOut:
    payload = service.gauge_check_payload(result)
    return GaugeCheckOut.model_validate(payload)


@router.post(
    "/gauge-checks",
    response_model=GaugeCheckOut,
    status_code=201,
    tags=["gauge"],
)
def create_gauge_check(payload: GaugeCheckCreate = Body(...)) -> GaugeCheckOut:
    result = service.run_gauge_check(
        db_path(),
        payload.batch,
        payload.start_date,
        payload.effective_end_date,
        payload.first_gauge,
        payload.second_gauge,
        payload.max_abs_deviation,
    )
    return _check_out(result)


@router.post(
    "/batches/{batch}/gauge-checks",
    response_model=GaugeCheckOut,
    status_code=201,
    tags=["gauge"],
)
def create_batch_gauge_check(
    batch: Annotated[str, Path(min_length=1)],
    payload: GaugeCheckCreateForBatch = Body(...),
) -> GaugeCheckOut:
    if payload.batch is not None and payload.batch != batch:
        raise InvalidRequest("batch in the path and body must match")
    result = service.run_gauge_check(
        db_path(),
        batch,
        payload.start_date,
        payload.effective_end_date,
        payload.first_gauge,
        payload.second_gauge,
        payload.max_abs_deviation,
    )
    return _check_out(result)


@router.post(
    "/bearings/{serial_number}/gauge-measurements",
    response_model=MeasurementOut,
    status_code=201,
    tags=["gauge"],
)
def create_bearing_measurement(
    serial_number: Annotated[str, Path(min_length=1)],
    payload: MeasurementUpsertBySerial = Body(...),
) -> MeasurementOut:
    serial_number = serial_number.strip()
    if not serial_number:
        raise InvalidRequest("serial_number must not be empty")
    if payload.serial_number is not None and payload.serial_number != serial_number:
        raise InvalidRequest("serial_number in the path and body must match")
    record, _ = service.put_measurement(
        db_path(),
        payload.ticket_no,
        serial_number,
        payload.measured_on,
        payload.first_gauge,
        payload.second_gauge,
        payload.reading_diff,
        payload.tolerance,
    )
    return _measurement_out(record)


@router.get(
    "/bearings/{serial_number}/gauge-measurements",
    response_model=list[MeasurementOut],
    tags=["gauge"],
)
def read_bearing_measurements(
    serial_number: Annotated[str, Path(min_length=1)],
) -> list[MeasurementOut]:
    with reader(db_path()) as conn:
        service.get_bearing(conn, serial_number)
        return [
            _measurement_out(record)
            for record in service.list_measurements(conn, serial_number)
        ]


# Conventional aliases for clients that name the resource after the gauges.
@router.post(
    "/gauges/comparisons",
    response_model=GaugeCheckOut,
    status_code=201,
    include_in_schema=False,
)
def create_gauge_comparison(payload: GaugeCheckCreate = Body(...)) -> GaugeCheckOut:
    return create_gauge_check(payload)


@router.post(
    "/gauge-comparisons",
    response_model=GaugeCheckOut,
    status_code=201,
    include_in_schema=False,
)
def create_gauge_comparison_alias(payload: GaugeCheckCreate = Body(...)) -> GaugeCheckOut:
    return create_gauge_check(payload)


@router.get(
    "/gauge-checks/{check_id}",
    response_model=GaugeCheckOut,
    tags=["gauge"],
)
def read_gauge_check(check_id: Annotated[str, Path(min_length=1)]) -> GaugeCheckOut:
    with reader(db_path()) as conn:
        return _check_out(service.get_gauge_check(conn, check_id))


@router.get(
    "/gauges/comparisons/{check_id}",
    response_model=GaugeCheckOut,
    include_in_schema=False,
)
def read_gauge_comparison(check_id: Annotated[str, Path(min_length=1)]) -> GaugeCheckOut:
    return read_gauge_check(check_id)


@router.get(
    "/gauge-comparisons/{check_id}",
    response_model=GaugeCheckOut,
    include_in_schema=False,
)
def read_gauge_comparison_alias(
    check_id: Annotated[str, Path(min_length=1)],
) -> GaugeCheckOut:
    return read_gauge_check(check_id)


# Mount the same behaviour under the two conventional API prefixes as well, so
# clients may use /bearings, /api/bearings, or /api/v1/bearings.
app.include_router(router)
app.include_router(router, prefix="/api", include_in_schema=False)
app.include_router(router, prefix="/api/v1", include_in_schema=False)