import calendar
import os
from datetime import datetime, timezone
from pathlib import Path

import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError

schema = sa.MetaData()
predictions = sa.Table(
    "predictions",
    schema,
    sa.Column("prediction_id", sa.String(36), primary_key=True),
    sa.Column("predicted_at", sa.Float, nullable=False, index=True),
    sa.Column("version", sa.String(128), nullable=False, index=True),
    sa.Column("variant", sa.String(1), nullable=False),
    sa.Column("probability", sa.Float, nullable=False),
    sa.Column("threshold", sa.Float, nullable=False),
    sa.Column("features", sa.JSON, nullable=False),
)
releases = sa.Table(
    "prediction_releases",
    schema,
    sa.Column(
        "prediction_id",
        sa.String(36),
        sa.ForeignKey("predictions.prediction_id"),
        primary_key=True,
    ),
    sa.Column("release", sa.String(64), nullable=False, index=True),
)
outcomes = sa.Table(
    "outcomes",
    schema,
    sa.Column(
        "prediction_id",
        sa.String(36),
        sa.ForeignKey("predictions.prediction_id"),
        primary_key=True,
    ),
    sa.Column("observed_at", sa.Float, nullable=False),
    sa.Column("outcome", sa.Integer, nullable=False),
)


def next_month(timestamp):
    dt = datetime.fromtimestamp(timestamp, timezone.utc)
    month = dt.month % 12 + 1
    year = dt.year + int(month == 1)
    return dt.replace(
        year=year, month=month, day=min(dt.day, calendar.monthrange(year, month)[1])
    ).timestamp()


def engine(url=None):
    database = url or os.getenv("DATABASE_URL", "sqlite:///.local/events.db")
    parsed = sa.engine.make_url(database)
    if parsed.drivername.startswith("sqlite") and parsed.database not in (
        None,
        ":memory:",
    ):
        Path(parsed.database).parent.mkdir(parents=True, exist_ok=True)
    return sa.create_engine(database, pool_pre_ping=True)


class Events:
    def __init__(self, url=None):
        self.engine = engine(url)
        with self.engine.begin() as conn:
            if self.engine.dialect.name == "postgresql":
                conn.execute(sa.text("SELECT pg_advisory_xact_lock(381711)"))
            schema.create_all(conn)

    def record(self, event_id, now, payload, reply, variant, release=None):
        with self.engine.begin() as conn:
            conn.execute(
                predictions.insert().values(
                    prediction_id=event_id,
                    predicted_at=now,
                    version=reply["model_version"],
                    variant=variant,
                    probability=reply["default_probability"],
                    threshold=reply["threshold"],
                    features=payload,
                )
            )

            if release:
                conn.execute(
                    releases.insert().values(prediction_id=event_id, release=release)
                )

    def versions(self, start, end):
        query = (
            sa.select(releases.c.release)
            .join_from(
                releases,
                predictions,
                releases.c.prediction_id == predictions.c.prediction_id,
            )
            .where(
                predictions.c.predicted_at >= start, predictions.c.predicted_at < end
            )
            .distinct()
        )
        with self.engine.connect() as conn:
            return list(conn.execute(query).scalars())

    def label(self, event_id, observed_at, value):
        if value not in (0, 1):
            raise ValueError("Исход должен быть 0 или 1")
        with self.engine.begin() as conn:
            stamp = conn.execute(
                sa.select(predictions.c.predicted_at).where(
                    predictions.c.prediction_id == event_id
                )
            ).scalar_one()
            if observed_at < next_month(stamp):
                raise ValueError("Горизонт наблюдения ещё не истёк")
            try:
                with conn.begin_nested():
                    conn.execute(
                        outcomes.insert().values(
                            prediction_id=event_id,
                            observed_at=observed_at,
                            outcome=int(value),
                        )
                    )
            except IntegrityError:
                old = (
                    conn.execute(
                        sa.select(outcomes).where(outcomes.c.prediction_id == event_id)
                    )
                    .mappings()
                    .one()
                )
                if (old["outcome"], old["observed_at"]) != (value, observed_at):
                    raise ValueError("Противоречащая метка") from None

    def window(self, version, start, end, as_of, release=None):
        query = (
            sa.select(predictions, outcomes.c.outcome, outcomes.c.observed_at)
            .select_from(
                predictions.outerjoin(
                    outcomes,
                    sa.and_(
                        predictions.c.prediction_id == outcomes.c.prediction_id,
                        outcomes.c.observed_at <= as_of,
                    ),
                )
            )
            .where(
                predictions.c.version == version,
                predictions.c.predicted_at >= start,
                predictions.c.predicted_at < end,
                predictions.c.predicted_at <= as_of,
            )
        )
        if release:
            query = query.where(
                predictions.c.prediction_id.in_(
                    sa.select(releases.c.prediction_id).where(
                        releases.c.release == release
                    )
                )
            )
        with self.engine.connect() as conn:
            return [dict(r) for r in conn.execute(query).mappings()]
