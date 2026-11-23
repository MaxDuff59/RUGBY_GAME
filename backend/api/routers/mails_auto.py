"""Backoffice des mails automatiques (api/daily_mails.py) : leur état, les vraies affiches
à pronostiquer et les captures d'écran de leur simulation, l'aperçu et le test de chaque
sorte de mail, et le passage du jour lancé à la main.

Les captures sont faites par le navigateur du backoffice (la vraie fiche de match du jeu,
photographiée) puis envoyées ici ; `public` les sert aux messageries, sans connexion, sous
une clé tirée au hasard pour chaque affiche.
"""

import base64
import binascii
import datetime
import secrets

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select

import accounts
import mailer
from api import daily_mails as daily
from api.routers import mailing
from api.routers.admin import AdminDep

router = APIRouter(prefix="/backoffice/mails-auto", tags=["backoffice"])
public = APIRouter(prefix="/mail", tags=["mail"])

# Une capture : au plus ce poids (PNG décodé), et au plus une par sorte.
MAX_SHOT_BYTES = 3 * 1024 * 1024
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


class FixtureOut(BaseModel):
    id: int
    day: datetime.date
    competition: str
    home_name: str
    away_name: str
    home_score: int
    away_score: int
    home_win: int
    draw: int
    away_win: int
    shots: list[str]  # adresses des captures, sous l'interface (/api/...)


class RunOut(BaseModel):
    day: datetime.date
    started_at: datetime.datetime
    finished_at: datetime.datetime | None
    sent: int
    error: str | None


class ClubGroupOut(BaseModel):
    label: str
    clubs: list[tuple[int, str]]


class KindOut(BaseModel):
    key: str
    label: str
    sent: int  # envoyés en tout


class DailyOut(BaseModel):
    enabled: bool  # RUGBY_DAILY_MAILS=1
    configured: bool  # Resend
    site: str | None  # RUGBY_PUBLIC_URL
    sender: str | None
    send_hour: int
    cadence_days: int
    lookahead_days: int
    today: datetime.date
    audience: int  # comptes qui reçoivent ce circuit
    due_today: int  # dont c'est le tour aujourd'hui
    done_today: bool
    kinds: list[KindOut]
    runs: list[RunOut]
    fixtures: list[FixtureOut]  # à venir, puis les dernières passées
    clubs: list[ClubGroupOut]


def _fixture_out(row: daily.FixtureRow) -> FixtureOut:
    return FixtureOut(
        id=row.id,
        day=row.day,
        competition=row.competition,
        home_name=row.home_name,
        away_name=row.away_name,
        home_score=row.home_score,
        away_score=row.away_score,
        home_win=row.home_win,
        draw=row.draw,
        away_win=max(0, 100 - row.home_win - row.draw),
        shots=[daily.shot_path(row, i) for i in range(len(row.shots or []))],
    )


@router.get("", response_model=DailyOut)
def overview(_: AdminDep) -> DailyOut:
    day = daily.today()
    with daily._session() as session:
        audience = daily._audience(session)
        history = daily._history(session)
        counts = dict(
            session.execute(
                select(accounts.MailRow.segment, func.count())
                .where(accounts.MailRow.segment.startswith(daily.SEGMENT_PREFIX))
                .group_by(accounts.MailRow.segment)
            ).all()
        )
        runs = session.scalars(
            select(daily.MailRunRow).order_by(daily.MailRunRow.day.desc()).limit(10)
        ).all()
        fixtures = session.scalars(
            select(daily.FixtureRow)
            .where(daily.FixtureRow.day >= day - datetime.timedelta(days=14))
            .order_by(daily.FixtureRow.day.desc(), daily.FixtureRow.id.desc())
        ).all()
        done = session.get(daily.MailRunRow, day) is not None
    return DailyOut(
        enabled=daily.enabled(),
        configured=mailer.configured(),
        site=daily.site(),
        sender=mailer.sender(),
        send_hour=daily.SEND_HOUR,
        cadence_days=daily.CADENCE_DAYS,
        lookahead_days=daily.LOOKAHEAD_DAYS,
        today=day,
        audience=len(audience),
        due_today=sum(daily.due(row, history.get(row.id, {}), day) for row in audience),
        done_today=done,
        kinds=[
            KindOut(key=k, label=daily.LABELS[k], sent=counts.get(daily.SEGMENT_PREFIX + k, 0))
            for k in daily.KINDS
        ],
        runs=[
            RunOut(
                day=r.day,
                started_at=r.started_at,
                finished_at=r.finished_at,
                sent=r.sent,
                error=r.error,
            )
            for r in runs
        ],
        fixtures=[_fixture_out(f) for f in fixtures],
        clubs=[ClubGroupOut(label=label, clubs=clubs) for label, clubs in daily.club_choices()],
    )


class FixtureIn(BaseModel):
    day: datetime.date
    competition: str = Field(default="", max_length=80)
    home_id: int
    away_id: int


@router.post("/affiches", response_model=FixtureOut, status_code=201)
def add_fixture(body: FixtureIn, _: AdminDep) -> FixtureOut:
    """Ajoute une vraie affiche, simulée tout de suite (quelques secondes)."""
    if body.day < daily.today():
        raise HTTPException(status_code=400, detail="Ce match est déjà passé")
    try:
        sim = daily.simulate(body.home_id, body.away_id, body.day)
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error
    with daily._session() as session:
        row = daily.FixtureRow(
            day=body.day,
            competition=body.competition.strip(),
            home_name=sim.home_name,
            away_name=sim.away_name,
            home_score=sim.home_score,
            away_score=sim.away_score,
            home_win=sim.home_win,
            draw=sim.draw,
            report=sim.report,
            shots=[],
            created_at=daily._now(),
        )
        session.add(row)
        session.commit()
        return _fixture_out(row)


@router.delete("/affiches/{fixture_id}", status_code=204)
def delete_fixture(fixture_id: int, _: AdminDep) -> None:
    with daily._session() as session:
        row = session.get(daily.FixtureRow, fixture_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Affiche introuvable")
        session.execute(
            delete(daily.FixtureImageRow).where(daily.FixtureImageRow.fixture_id == fixture_id)
        )
        session.delete(row)
        session.commit()


class SheetOut(BaseModel):
    """De quoi dessiner la fiche du match simulé, comme dans le jeu."""

    fixture: FixtureOut
    report: dict  # format de GET /matches/{id}


@router.get("/affiches/{fixture_id}/fiche", response_model=SheetOut)
def sheet(fixture_id: int, _: AdminDep) -> SheetOut:
    with daily._session() as session:
        row = session.get(daily.FixtureRow, fixture_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Affiche introuvable")
        if not row.report:
            raise HTTPException(status_code=409, detail="Cette affiche n'a pas de fiche")
        return SheetOut(fixture=_fixture_out(row), report=row.report)


class ShotIn(BaseModel):
    kind: str = Field(max_length=20)
    png: str = Field(max_length=5 * 1024 * 1024)  # base64


class ShotsIn(BaseModel):
    shots: list[ShotIn] = Field(max_length=len(daily.SHOTS))


@router.put("/affiches/{fixture_id}/captures", response_model=FixtureOut)
def save_shots(fixture_id: int, body: ShotsIn, _: AdminDep) -> FixtureOut:
    """Remplace les captures de l'affiche (PNG en base64, dans l'ordre du mail)."""
    images = []
    for shot in body.shots:
        if shot.kind not in daily.SHOTS or shot.kind in [kind for kind, _ in images]:
            raise HTTPException(status_code=400, detail=f"Capture « {shot.kind} » inattendue")
        try:
            data = base64.b64decode(shot.png, validate=True)
        except (binascii.Error, ValueError) as error:
            raise HTTPException(status_code=400, detail="Capture illisible") from error
        if not data.startswith(PNG_SIGNATURE) or len(data) > MAX_SHOT_BYTES:
            raise HTTPException(status_code=400, detail="Capture refusée (PNG de 3 Mo au plus)")
        images.append((shot.kind, data))
    with daily._session() as session:
        row = session.get(daily.FixtureRow, fixture_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Affiche introuvable")
        session.execute(
            delete(daily.FixtureImageRow).where(daily.FixtureImageRow.fixture_id == fixture_id)
        )
        for position, (kind, data) in enumerate(images):
            session.add(
                daily.FixtureImageRow(
                    fixture_id=fixture_id, position=position, kind=kind, data=data
                )
            )
        row.shots = [kind for kind, _ in images]
        # Nouvelle adresse : une messagerie ou un navigateur qui gardait l'ancienne image
        # en cache montre bien la nouvelle.
        row.image_key = secrets.token_hex(16)
        session.commit()
        return _fixture_out(row)


@public.get("/affiches/{key}/{position}.png", include_in_schema=False)
def shot(key: str, position: int) -> Response:
    """Une capture, pour les messageries (pas de connexion : la clé de l'affiche suffit)."""
    with daily._session() as session:
        data = session.scalar(
            select(daily.FixtureImageRow.data)
            .join(daily.FixtureRow, daily.FixtureRow.id == daily.FixtureImageRow.fixture_id)
            .where(daily.FixtureRow.image_key == key, daily.FixtureImageRow.position == position)
        )
    if data is None:
        raise HTTPException(status_code=404, detail="Capture introuvable")
    return Response(
        data, media_type="image/png", headers={"Cache-Control": "public, max-age=86400"}
    )


class KindIn(BaseModel):
    kind: str = Field(max_length=20)


class PreviewOut(BaseModel):
    kind: str  # celle qui a pu être faite (une relance, faute d'affiche ou de carrière)
    subject: str
    html: str


def _own_message(kind: str, admin: accounts.User) -> tuple[daily.Message, accounts.UserRow]:
    """Le mail de cette sorte rempli pour l'administrateur lui-même (sa carrière, les
    affiches à venir), comme s'il ne l'avait jamais reçu."""
    if kind not in daily.KINDS:
        raise HTTPException(status_code=404, detail="Sorte de mail inconnue")
    with daily._session() as session:
        row = session.get(accounts.UserRow, admin.id)
        mailing._ensure_token(row)
        session.commit()
        fixtures = daily.upcoming(session, daily.today())
    return daily.compose(row, {}, fixtures, kind=kind), row


@router.post("/apercu", response_model=PreviewOut)
def preview(body: KindIn, request: Request, admin: AdminDep) -> PreviewOut:
    message, row = _own_message(body.kind, admin)
    mail = daily.to_mail(message, row, daily.site() or mailing._site(request))
    return PreviewOut(kind=message.kind, subject=mail.subject, html=mail.html)


@router.post("/test", response_model=mailing.SentOut)
def send_test(body: KindIn, request: Request, admin: AdminDep) -> mailing.SentOut:
    message, row = _own_message(body.kind, admin)
    try:
        mailer.send([daily.to_mail(message, row, daily.site() or mailing._site(request))])
    except mailer.MailError as error:
        raise HTTPException(status_code=502, detail=str(error)) from error
    return mailing.SentOut(sent=1, to=[row.email])


@router.post("/lancer", response_model=RunOut)
def run_now(request: Request, _: AdminDep) -> RunOut:
    """Le passage du jour, tout de suite (une fois par jour : celui de 18 h n'aura pas
    lieu)."""
    if not mailer.configured():
        raise HTTPException(status_code=400, detail="L'envoi de mails n'est pas configuré")
    day = daily.today()
    if not daily.claim(day):
        raise HTTPException(status_code=409, detail="Le passage du jour a déjà eu lieu")
    row = daily.run_today(day, daily.site() or mailing._site(request))
    return RunOut(
        day=row.day,
        started_at=row.started_at,
        finished_at=row.finished_at,
        sent=row.sent,
        error=row.error,
    )
