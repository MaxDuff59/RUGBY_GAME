"""Mails automatiques, tous les deux jours, à chaque compte qui les accepte.

Chaque jour à `SEND_HOUR` heures (Paris), un passage écrit aux comptes dont le dernier mail
de ce circuit date d'au moins `CADENCE_DAYS` jours : les envois se répartissent d'eux-mêmes
un jour sur deux. Ne reçoivent rien les invités et les désinscrits (le lien de chaque mail).

Trois sortes de mail, en rotation : pour chaque compte, celle qu'il a reçue le moins
récemment parmi celles qui ont quelque chose à dire (`PRIORITY` départage) :
- `pronostic` : les vraies affiches des prochains jours (`FixtureRow`, saisies au
  backoffice avec les clubs du jeu, aux noms inventés), simulées par le moteur ;
- `carriere` : où en est sa carrière de manager (classement, dernier et prochain match,
  ce qui attend une décision) ;
- `relance` : un mot qui dépend de sa situation (jamais joué, absent depuis des jours).

Le passage tourne dans l'API (un fil lancé au démarrage, `start`), seulement avec
`RUGBY_DAILY_MAILS=1` : une API de développement branchée sur la clé de la prod n'écrit à
personne. Chaque jour de passage est noté (`MailRunRow`, clé unique) : un redémarrage ne
renvoie rien, et un compte manqué un jour reste dû le lendemain. Les liens des mails
pointent vers `RUGBY_PUBLIC_URL`, l'adresse de l'interface.
"""

import datetime
import html
import logging
import os
import random
import secrets
import threading
from dataclasses import dataclass, field

from sqlalchemy import (
    JSON,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    LargeBinary,
    String,
    func,
    select,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, Session, mapped_column

import accounts
import database
import mailer
from api import friendly
from api.deps import load_clubs
from api.ledger import current_season, game_date
from api.plans import PAYWALL, PRICE_LABEL
from api.routers import mailing
from api.routers.inbox import _items as inbox_items
from api.routers.matches import _players as match_players
from api.routers.seasons import _season_league_codes, _standings
from api.schemas import MatchOut
from data.leagues import league_config
from engine.match_engine import simulate_match
from models.orm import CareerRow, ClubRow

log = logging.getLogger(__name__)

CADENCE_DAYS = 2
SEND_HOUR = 18
# Les affiches annoncées : celles des prochains jours, aujourd'hui compris.
LOOKAHEAD_DAYS = 4
# Simulations d'une affiche, pour les chances de chaque équipe.
SIMULATIONS = 200
# Absent depuis ce nombre de jours : la relance le lui dit.
AWAY_DAYS = 3
# Le fil regarde l'heure à ce rythme (secondes).
TICK_SECONDS = 300

KINDS = ("pronostic", "carriere", "relance")
# À égalité (jamais reçue), dans cet ordre.
PRIORITY = {kind: index for index, kind in enumerate(KINDS)}
LABELS = {
    "pronostic": "Pronostic des vraies affiches",
    "carriere": "Nouvelles de sa carrière",
    "relance": "Relance",
}
# Les mails de ce circuit, parmi les relances (`accounts.MailRow.segment`).
SEGMENT_PREFIX = "auto-"
WEEKDAYS = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"]
MONTHS = [
    "janvier", "février", "mars", "avril", "mai", "juin",
    "juillet", "août", "septembre", "octobre", "novembre", "décembre",
]  # fmt: skip


class FixtureRow(accounts.AccountsBase):
    """Une vraie affiche à venir, saisie au backoffice avec les clubs du jeu (leurs noms
    inventés : jamais de vrai nom ici), et sa simulation faite à la saisie, la même pour
    tous les destinataires."""

    __tablename__ = "real_fixtures"

    id: Mapped[int] = mapped_column(primary_key=True)
    day: Mapped[datetime.date] = mapped_column(Date, index=True)
    # Ce qui s'affiche au-dessus du match : « Top 14 · 12e journée ».
    competition: Mapped[str] = mapped_column(String(80), default="")
    home_name: Mapped[str] = mapped_column(String(100))
    away_name: Mapped[str] = mapped_column(String(100))
    home_score: Mapped[int] = mapped_column(Integer)
    away_score: Mapped[int] = mapped_column(Integer)
    # Sur `SIMULATIONS` matchs, en pour cent.
    home_win: Mapped[int] = mapped_column(Integer)
    draw: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime.datetime] = mapped_column(DateTime)
    # La fiche du match simulé (le format de GET /matches/{id}), d'où le backoffice tire
    # ses captures d'écran ; les captures envoyées (leurs sortes, dans l'ordre), et la clé
    # de leur adresse publique (les messageries les chargent sans être connectées).
    report: Mapped[dict] = mapped_column(JSON, default=dict)
    shots: Mapped[list] = mapped_column(JSON, default=list)
    image_key: Mapped[str] = mapped_column(String(32), default=lambda: secrets.token_hex(16))


class FixtureImageRow(accounts.AccountsBase):
    """Une capture d'écran de la fiche d'une affiche simulée (PNG), montrée dans le mail."""

    __tablename__ = "real_fixture_images"

    fixture_id: Mapped[int] = mapped_column(
        ForeignKey("real_fixtures.id", ondelete="CASCADE"), primary_key=True
    )
    position: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(String(20))
    data: Mapped[bytes] = mapped_column(LargeBinary)


# Les captures qu'on sait faire, dans l'ordre du mail, et leur texte de remplacement.
SHOTS = {
    "score": "Score et statistiques",
    "momentum": "Momentum du match",
    "faits": "Faits de jeu",
    "joueurs": "Notes des joueurs",
}


class MailRunRow(accounts.AccountsBase):
    """Un passage quotidien : le jour (Paris) le rend unique."""

    __tablename__ = "mail_runs"

    day: Mapped[datetime.date] = mapped_column(Date, primary_key=True)
    started_at: Mapped[datetime.datetime] = mapped_column(DateTime)
    finished_at: Mapped[datetime.datetime | None] = mapped_column(DateTime)
    sent: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(String(500))


# --- Heure de Paris -----------------------------------------------------------------------
# Sans base des fuseaux sur le serveur (pas de tzdata) : la règle européenne, heure d'été du
# dernier dimanche de mars au dernier dimanche d'octobre, à 1 h UTC.


def _last_sunday(year: int, month: int) -> datetime.date:
    last = datetime.date(year + month // 12, month % 12 + 1, 1) - datetime.timedelta(days=1)
    return last - datetime.timedelta(days=(last.weekday() + 1) % 7)


def paris(utc: datetime.datetime) -> datetime.datetime:
    """L'heure de Paris d'un instant UTC (naïf)."""
    start = datetime.datetime.combine(_last_sunday(utc.year, 3), datetime.time(1))
    end = datetime.datetime.combine(_last_sunday(utc.year, 10), datetime.time(1))
    return utc + datetime.timedelta(hours=2 if start <= utc < end else 1)


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC).replace(tzinfo=None)


def today() -> datetime.date:
    return paris(_now()).date()


def say_day(day: datetime.date, year: bool = False) -> str:
    text = (
        f"{WEEKDAYS[day.weekday()]} {day.day}{'er' if day.day == 1 else ''} {MONTHS[day.month - 1]}"
    )
    return f"{text} {day.year}" if year else text


def _session() -> Session:
    return Session(accounts.engine(), expire_on_commit=False)


# --- Affiches -----------------------------------------------------------------------------


def club_choices() -> list[tuple[str, list[tuple[int, str]]]]:
    """Les clubs du monde de référence, par championnat, pour saisir une affiche."""
    with friendly.reference() as session:
        return [
            (group.name, group.teams)
            for group in friendly.groups(session)
            if group.code not in ("nations", "legends", "club_legends")
        ]


@dataclass(frozen=True)
class Simulation:
    home_name: str
    away_name: str
    home_score: int
    away_score: int
    home_win: int  # en %, sur `SIMULATIONS` matchs
    draw: int
    report: dict  # la fiche du match montré (format de GET /matches/{id})


def simulate(home_id: int, away_id: int, day: datetime.date) -> Simulation:
    """L'affiche simulée entre clubs du monde de référence : les chances de chacun sur
    `SIMULATIONS` matchs, et un match montré (score et fiche) dont l'issue est la plus
    probable, pour que le score annoncé dise la même chose que les chances. Le hasard est
    fixé par l'affiche : la même saisie donne le même match."""
    if home_id == away_id:
        raise ValueError("Choisis deux clubs différents")
    with friendly.reference() as session:
        clubs = load_clubs(session, [home_id, away_id])
        if home_id not in clubs or away_id not in clubs:
            raise ValueError("Club inconnu")
        home, away = clubs[home_id], clubs[away_id]
        seed = f"{home_id}-{away_id}-{day.isoformat()}"
        outcomes = []  # 1 : le club qui reçoit gagne, 0 : nul, -1 : l'autre
        for run in range(SIMULATIONS):
            match = simulate_match(home, away, rng=random.Random(f"{seed}-{run}"), day=day)
            outcomes.append(
                (match.home_score > match.away_score) - (match.home_score < match.away_score)
            )
        likely = max((1, 0, -1), key=outcomes.count)
        shown_run = outcomes.index(likely)
        shown = simulate_match(home, away, rng=random.Random(f"{seed}-{shown_run}"), day=day)
        shown.date = day
        report = MatchOut.from_match(shown, match_players(session, shown)).model_dump(mode="json")
    return Simulation(
        home.name,
        away.name,
        shown.home_score,
        shown.away_score,
        round(100 * outcomes.count(1) / SIMULATIONS),
        round(100 * outcomes.count(0) / SIMULATIONS),
        report,
    )


def shot_path(fixture: FixtureRow, position: int) -> str:
    """L'adresse publique d'une capture, sous l'API (`/api` devant, côté interface)."""
    return f"/api/mail/affiches/{fixture.image_key}/{position}.png"


def upcoming(session: Session, day: datetime.date) -> list[FixtureRow]:
    return list(
        session.scalars(
            select(FixtureRow)
            .where(
                FixtureRow.day >= day,
                FixtureRow.day < day + datetime.timedelta(days=LOOKAHEAD_DAYS),
            )
            .order_by(FixtureRow.day, FixtureRow.id)
        )
    )


# --- Carrière -----------------------------------------------------------------------------


@dataclass
class CareerNews:
    club: str
    league: str
    game_day: datetime.date
    rank: int | None = None
    clubs: int = 0
    last: str | None = None  # « victoire 27-19 contre X »
    next: str | None = None  # « samedi 14 mars, contre X, à domicile »
    todo: list[str] = field(default_factory=list)


def _slots(user: accounts.UserRow) -> list[int]:
    slots = [s for s in range(1, database.SLOT_COUNT + 1) if database.slot_exists(user.id, s)]
    if user.active_slot in slots:
        slots.remove(user.active_slot)
        slots.insert(0, user.active_slot)
    return slots


def last_played(user: accounts.UserRow) -> datetime.datetime | None:
    """Dernière sauvegarde d'une de ses parties : la dernière fois qu'il a joué."""
    dates = []
    for slot in _slots(user):
        try:
            dates.append(database.saved_at(user.id, slot))
        except Exception:  # noqa: BLE001 — une partie illisible n'arrête pas le passage
            log.warning("Date de la partie %s/%s illisible", user.id, slot)
    return max(dates, default=None)


def career_news(user: accounts.UserRow) -> CareerNews | None:
    """Où en est sa carrière de manager (la partie chargée d'abord), None sans carrière."""
    for slot in _slots(user):
        try:
            with database.open_slot(user.id, slot) as session:
                news = _news(session)
        except Exception:  # noqa: BLE001 — une partie illisible n'arrête pas le passage
            log.warning("Partie %s/%s illisible pour le mail", user.id, slot, exc_info=True)
            continue
        if news is not None:
            return news
    return None


def _result(match, club_id: int, names: dict[int, str]) -> str:
    home = match.home_club_id == club_id
    mine, theirs = (
        (match.home_score, match.away_score) if home else (match.away_score, match.home_score)
    )
    word = "victoire" if mine > theirs else "défaite" if mine < theirs else "match nul"
    other = names.get(match.away_club_id if home else match.home_club_id, "?")
    return f"{word} {mine}-{theirs} contre {other}"


def _news(session: Session) -> CareerNews | None:
    career = session.scalars(select(CareerRow)).first()
    season = current_season(session)
    if career is None or season is None:
        return None
    club = session.get(ClubRow, career.club_id)
    names = dict(session.execute(select(ClubRow.id, ClubRow.name)).all())
    news = CareerNews(
        club=club.name, league=league_config(club.league).name, game_day=game_date(session)
    )
    if club.league in _season_league_codes(season):
        table = _standings(season, club.league).table()
        ranks = [row.club_id for row in table]
        if club.id in ranks and any(row.played for row in table):
            news.rank, news.clubs = ranks.index(club.id) + 1, len(ranks)
    mine = [
        m
        for m in [*season.matches, *season.cup_matches]
        if club.id in (m.home_club_id, m.away_club_id)
    ]
    played = [m for m in mine if m.is_played]
    if played:
        news.last = _result(max(played, key=lambda m: (m.date, m.id)), club.id, names)
    ahead = [m for m in mine if not m.is_played]
    if ahead:
        match = min(ahead, key=lambda m: (m.date, m.id))
        home = match.home_club_id == club.id
        other = names.get(match.away_club_id if home else match.home_club_id, "?")
        where = "à domicile" if home else "à l'extérieur"
        news.next = f"{say_day(match.date)}, contre {other}, {where}"
    news.todo = [item.title for item in inbox_items(session, club)][:4]
    return news


# --- Messages -----------------------------------------------------------------------------


@dataclass(frozen=True)
class Message:
    kind: str
    subject: str
    body: str  # paragraphes séparés par une ligne vide
    cta: str
    path: str  # où mène le bouton, dans l'interface
    # Pour un mail illustré : le contenu, morceau par morceau, texte (`("text", texte)`),
    # HTML déjà prêt (`("html", html)`, la carte d'une affiche) ou image (`("image",
    # adresse sous le site, légende)`) ; sans lui, `body` seul.
    parts: tuple = ()


def _ordinal(rank: int) -> str:
    return "1er" if rank == 1 else f"{rank}e"


def pronostic_message(fixtures: list[FixtureRow]) -> Message:
    intro = (
        "Bonjour,\n\nLes vraies affiches des prochains jours, jouées d'avance par le moteur "
        "de Rugby Manager :"
    )
    outro = (
        "Pas d'accord avec la machine ? Rejoue l'affiche en match libre et mène l'équipe de "
        "ton choix.\n\nÀ bientôt sur le terrain,\nRugby Manager"
    )
    blocks = []
    parts: list[tuple] = [("text", intro)]
    for f in fixtures:
        away_win = max(0, 100 - f.home_win - f.draw)
        head = f"{say_day(f.day).capitalize()}" + (f" · {f.competition}" if f.competition else "")
        block = (
            f"{head}\n{f.home_name} {f.home_score} – {f.away_score} {f.away_name}\n"
            f"Sur {SIMULATIONS} simulations : {f.home_name} {f.home_win} %, nul {f.draw} %, "
            f"{f.away_name} {away_win} %."
        )
        blocks.append(block)
        parts.append(("html", match_card_html(f, head, away_win)))
        for position, kind in enumerate(f.shots or []):
            caption = f"{SHOTS.get(kind, 'Capture')} · {f.home_name} – {f.away_name}"
            parts.append(("image", shot_path(f, position), caption))
    parts.append(("text", outro))
    first = fixtures[0]
    subject = (
        f"{first.home_name} – {first.away_name} : notre pronostic"
        if len(fixtures) == 1
        else f"{len(fixtures)} affiches à venir : nos pronostics"
    )
    body = "\n\n".join([intro, *blocks, outro])
    return Message(
        "pronostic", subject, body, "Jouer l'affiche", "/match-libre", parts=tuple(parts)
    )


def career_message(news: CareerNews) -> Message:
    lines = []
    if news.rank:
        lines.append(f"{news.club} est {_ordinal(news.rank)} sur {news.clubs} en {news.league}.")
    else:
        lines.append(f"{news.club} t'attend en {news.league}.")
    if news.last:
        lines.append(f"Dernier match : {news.last}.")
    if news.next:
        lines.append(f"Prochain match : {news.next}.")
    paragraphs = ["Bonjour,", "\n".join(lines)]
    if news.todo:
        paragraphs.append("Sur ton bureau :\n" + "\n".join(f"· {title}" for title in news.todo))
    paragraphs.append(
        "Le vestiaire attend tes consignes.\n\nÀ bientôt sur le terrain,\nRugby Manager"
    )
    if news.rank:
        subject = f"{news.club}, {_ordinal(news.rank)} : la suite t'attend"
    else:
        subject = f"{news.club} t'attend"
    return Message("carriere", subject, "\n\n".join(paragraphs), "Reprendre ma partie", "/parties")


def relance_message(user: accounts.UserRow, last: datetime.datetime | None) -> Message:
    played = user.seasons_played or 0
    left = max(0, accounts.FREE_SEASONS - played)
    premium = accounts._user(user).premium
    if last is None:
        return Message(
            "relance",
            "Ton club est prêt sur Rugby Manager",
            "Bonjour,\n\nTon compte est créé, mais ta première saison n'a pas encore "
            "commencé.\n\nChoisis ton club, compose ton XV et lance le premier match : "
            "il ne faut que quelques minutes.\n\nÀ bientôt sur le terrain,\nRugby Manager",
            "Choisir mon club",
            "/parties",
        )
    days = (_now() - last).days
    opening = (
        f"Ton club t'attend depuis {days} jours sur Rugby Manager."
        if days >= AWAY_DAYS
        else "Une nouvelle journée t'attend sur Rugby Manager."
    )
    middle = "Ton staff a préparé la semaine : à toi de choisir le XV et la tactique."
    if PAYWALL and not premium and left == 0:
        middle = (
            "Tu as joué tes saisons gratuites. Avec le jeu complet, tu reprends ta partie là "
            f"où tu l'as laissée, sans limite de saisons, pour {PRICE_LABEL}."
        )
    return Message(
        "relance",
        "Ton club t'attend" if days >= AWAY_DAYS else "La prochaine journée t'attend",
        f"Bonjour,\n\n{opening}\n\n{middle}\n\nÀ bientôt sur le terrain,\nRugby Manager",
        "Reprendre ma partie",
        "/parties",
    )


def _image_html(url: str, caption: str) -> str:
    return (
        f'<img src="{html.escape(url)}" alt="{html.escape(caption)}" width="496" '
        f'style="display:block;width:100%;max-width:496px;height:auto;margin:0 0 16px;'
        f'border:2px solid {mailing.INK}">'
    )


def _team_row(name: str, score: int, ahead: bool) -> str:
    """Une ligne du tableau d'affichage : le club, son score (en jaune s'il gagne)."""
    m = mailing
    back = m.YELLOW if ahead else m.BG
    return (
        f'<tr><td style="padding:10px 0 10px 16px;font-family:{m.DISPLAY};font-size:22px;'
        f'font-weight:800;line-height:1.1;text-transform:uppercase;color:{m.INK}">'
        f'{html.escape(name)}</td><td width="64" align="center" bgcolor="{back}" '
        f'style="width:64px;background:{back};border-left:2px solid {m.INK};font-family:'
        f'{m.DISPLAY};font-size:30px;font-weight:800;line-height:1;color:{m.INK}">{score}</td></tr>'
    )


def match_card_html(f: FixtureRow, head: str, away_win: int) -> str:
    """La carte d'une affiche : le score simulé en tableau d'affichage, puis les chances de
    chaque issue en barre (domicile en jaune, nul en gris, extérieur en noir)."""
    m = mailing
    chances = [(f.home_win, m.YELLOW), (f.draw, m.LINE), (away_win, m.INK)]
    bar = "".join(
        f'<td width="{share}%" bgcolor="{color}" style="width:{share}%;background:{color};'
        'height:10px;font-size:0;line-height:0">&nbsp;</td>'
        for share, color in chances
        if share > 0
    )
    legend = " · ".join(
        f'<span style="color:{m.INK};font-weight:600">{html.escape(label)} {share}&nbsp;%</span>'
        for label, share in [(f.home_name, f.home_win), ("nul", f.draw), (f.away_name, away_win)]
    )
    return (
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        f'style="margin:0 0 20px;border:2px solid {m.INK};background:#ffffff">'
        f'<tr><td colspan="2" bgcolor="{m.INK}" style="background:{m.INK};padding:8px 16px;'
        f"font-family:{m.TEXT};font-size:11px;font-weight:600;letter-spacing:2px;"
        f'text-transform:uppercase;color:{m.BG}">{html.escape(head)}</td></tr>'
        f"{_team_row(f.home_name, f.home_score, f.home_score > f.away_score)}"
        f'<tr><td colspan="2" style="border-top:2px solid {m.INK};font-size:0;line-height:0">'
        "&nbsp;</td></tr>"
        f"{_team_row(f.away_name, f.away_score, f.away_score > f.home_score)}"
        f'<tr><td colspan="2" style="border-top:2px solid {m.INK};padding:14px 16px 16px;'
        f'font-family:{m.TEXT};font-size:13px;line-height:1.5;color:{m.MUTED}">'
        f'<div style="margin:0 0 8px">Sur {SIMULATIONS} simulations du moteur :</div>'
        '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
        f'style="border:1px solid {m.INK}"><tr>{bar}</tr></table>'
        f'<div style="margin-top:8px">{legend}</div></td></tr></table>'
    )


def content_html(message: Message, site: str) -> str:
    if not message.parts:
        return mailing.paragraphs_html(message.body)
    return "".join(
        mailing.paragraphs_html(part[1])
        if part[0] == "text"
        else part[1]
        if part[0] == "html"
        else _image_html(f"{site}{part[1]}", part[2])
        for part in message.parts
    )


def to_mail(message: Message, recipient: accounts.UserRow, site: str) -> mailer.Mail:
    unsubscribe = mailing._unsubscribe_url(site, recipient)
    cta_url = f"{site}{message.path}"
    text = (
        f"{message.body}\n\n{message.cta} : {cta_url}"
        f"\n\n--\nNe plus recevoir ces mails : {unsubscribe}"
    )
    return mailer.Mail(
        to=recipient.email,
        subject=message.subject,
        html=mailing.frame_html(
            content_html(message, site), message.cta, cta_url, unsubscribe, title=message.subject
        ),
        text=text,
        headers={
            "List-Unsubscribe": f"<{unsubscribe}>",
            "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
        },
    )


# --- Destinataires ------------------------------------------------------------------------


def _audience(session: Session) -> list[accounts.UserRow]:
    """Les comptes qui reçoivent ce circuit : ni invités, ni désinscrits, ni adresses d'essai
    (example.com… : Resend refuserait tout le paquet)."""
    rows = session.scalars(
        select(accounts.UserRow)
        .where(
            ~accounts.UserRow.guest,
            accounts.UserRow.mail_opt_out_at.is_(None),
            ~accounts.UserRow.email.endswith(f"@{accounts.GUEST_DOMAIN}"),
        )
        .order_by(accounts.UserRow.id)
    )
    return [row for row in rows if mailer.deliverable(row.email)]


def _history(session: Session) -> dict[int, dict[str, datetime.datetime]]:
    """Pour chaque compte, le dernier envoi de chaque sorte de mail de ce circuit."""
    rows = session.execute(
        select(
            accounts.MailRow.user_id, accounts.MailRow.segment, func.max(accounts.MailRow.sent_at)
        )
        .where(accounts.MailRow.segment.startswith(SEGMENT_PREFIX))
        .group_by(accounts.MailRow.user_id, accounts.MailRow.segment)
    )
    out: dict[int, dict[str, datetime.datetime]] = {}
    for user_id, segment, at in rows:
        out.setdefault(user_id, {})[segment.removeprefix(SEGMENT_PREFIX)] = at
    return out


def due(user: accounts.UserRow, sent: dict[str, datetime.datetime], day: datetime.date) -> bool:
    """Son tour : pas de mail de ce circuit depuis `CADENCE_DAYS` jours (à Paris), et un
    compte d'au moins un jour (pas le soir même de l'inscription)."""
    if paris(user.created_at).date() >= day:
        return False
    last = max(sent.values(), default=None)
    return last is None or paris(last).date() <= day - datetime.timedelta(days=CADENCE_DAYS)


def compose(
    user: accounts.UserRow,
    sent: dict[str, datetime.datetime],
    fixtures: list[FixtureRow],
    kind: str | None = None,
) -> Message:
    """Le mail du jour pour ce compte : celle qu'il a reçue le moins récemment parmi les
    sortes qui ont de quoi dire ; ou la sorte demandée (l'aperçu du backoffice), une
    relance si elle n'a rien à dire."""
    fresh = [f for f in fixtures if "pronostic" not in sent or f.created_at > sent["pronostic"]]
    news = career_news(user) if kind in (None, "carriere") else None
    choices = {"relance": None}
    if fresh:
        choices["pronostic"] = None
    if news is not None:
        choices["carriere"] = None
    if kind is None:
        kind = min(choices, key=lambda k: (sent.get(k, datetime.datetime.min), PRIORITY[k]))
    elif kind not in choices:
        kind = "relance"
    if kind == "pronostic":
        return pronostic_message(fresh)
    if kind == "carriere":
        return career_message(news)
    return relance_message(user, last_played(user))


def site() -> str | None:
    value = os.environ.get("RUGBY_PUBLIC_URL")
    return value.rstrip("/") if value else None


# --- Passage ------------------------------------------------------------------------------


def run(day: datetime.date, site_url: str) -> tuple[int, str | None]:
    """Écrit aux comptes dont c'est le tour. Renvoie le nombre de mails partis, et
    l'erreur qui a arrêté l'envoi (les paquets d'avant sont partis et notés)."""
    with _session() as session:
        history = _history(session)
        fixtures = upcoming(session, day)
        todo = [row for row in _audience(session) if due(row, history.get(row.id, {}), day)]
        for row in todo:
            mailing._ensure_token(row)
        session.commit()
        sent = 0
        batch = f"auto-{day.isoformat()}"
        for start in range(0, len(todo), mailer.BATCH_SIZE):
            chunk = todo[start : start + mailer.BATCH_SIZE]
            messages = [(row, compose(row, history.get(row.id, {}), fixtures)) for row in chunk]
            try:
                mailer.send([to_mail(message, row, site_url) for row, message in messages])
            except mailer.MailError as error:
                return sent, str(error)
            now = _now()
            for row, message in messages:
                session.add(
                    accounts.MailRow(
                        user_id=row.id,
                        batch=batch,
                        segment=SEGMENT_PREFIX + message.kind,
                        subject=message.subject[:200],
                        sent_at=now,
                    )
                )
            session.commit()
            sent += len(chunk)
    return sent, None


def claim(day: datetime.date) -> bool:
    """Réserve le passage du jour (False : il a déjà eu lieu, ou tourne ailleurs)."""
    with _session() as session:
        session.add(MailRunRow(day=day, started_at=_now(), sent=0))
        try:
            session.commit()
        except IntegrityError:
            return False
    return True


def run_today(day: datetime.date, site_url: str) -> MailRunRow:
    """Le passage du jour, réservé avant (`claim`), et son bilan noté."""
    try:
        sent, error = run(day, site_url)
    except Exception as failure:  # noqa: BLE001 — noté, et le fil continue
        log.exception("Passage des mails du %s", day)
        sent, error = 0, f"Erreur : {failure}"
    with _session() as session:
        row = session.get(MailRunRow, day)
        row.finished_at, row.sent, row.error = _now(), sent, error and error[:500]
        session.commit()
    log.info("Mails du %s : %s envoyés%s", day, sent, f" ({error})" if error else "")
    return row


def enabled() -> bool:
    return os.environ.get("RUGBY_DAILY_MAILS") == "1"


def tick() -> None:
    """Lance le passage du jour s'il est l'heure et qu'il n'a pas eu lieu."""
    now = paris(_now())
    url = site()
    if now.hour < SEND_HOUR or not mailer.configured() or url is None:
        return
    if claim(now.date()):
        run_today(now.date(), url)


def _loop(stop: threading.Event) -> None:
    while not stop.wait(TICK_SECONDS):
        try:
            tick()
        except Exception:  # noqa: BLE001 — une base injoignable ne tue pas le fil
            log.exception("Mails automatiques")


_stop = threading.Event()


def start() -> None:
    """Lance le fil des mails automatiques (seulement avec `RUGBY_DAILY_MAILS=1`)."""
    if not enabled():
        return
    if not site():
        log.warning("Mails automatiques : RUGBY_PUBLIC_URL manque, aucun mail ne partira")
    threading.Thread(target=_loop, args=(_stop,), name="mails-auto", daemon=True).start()
