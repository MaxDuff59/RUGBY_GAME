"""Mails automatiques : l'heure de Paris, qui les reçoit et quand (un jour sur deux), la
sorte de mail choisie (pronostic, carrière, relance), les affiches et le backoffice."""

import datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update

import accounts
import mailer
from api import auth
from api import daily_mails as daily
from api.main import app
from api.routers.admin import ADMIN_EMAIL

SITE = "https://jeu.example.com"
DAY = datetime.date(2026, 11, 23)


def sign_up(email: str) -> TestClient:
    client = TestClient(app)
    created = client.post(
        "/auth/register", json={"email": email, "password": "ballon-ovale", "mail_consent": True}
    )
    assert created.status_code == 201, created.text
    return client


def backdate(days: int = 3) -> None:
    """Les comptes ont été créés il y a quelques jours (pas le soir même)."""
    with daily._session() as session:
        session.execute(
            update(accounts.UserRow).values(
                created_at=datetime.datetime(2026, 11, 23) - datetime.timedelta(days=days)
            )
        )
        session.commit()


@pytest.fixture
def outbox(monkeypatch) -> list[mailer.Mail]:
    sent: list[mailer.Mail] = []
    monkeypatch.setenv("RESEND_API_KEY", "re_test")
    monkeypatch.setenv("MAIL_FROM", "Rugby Manager <contact@exemple.fr>")
    monkeypatch.setattr(mailer, "send", lambda mails: sent.extend(mails))
    return sent


@pytest.fixture
def users(world) -> None:
    auth._attempts.clear()


def at(day: datetime.date, monkeypatch) -> None:
    """Le passage tourne ce jour-là, à 18 h 30 (Paris, heure d'hiver)."""
    moment = datetime.datetime.combine(day, datetime.time(17, 30))
    monkeypatch.setattr(daily, "_now", lambda: moment)


def test_paris_time_follows_summer_time():
    assert daily.paris(datetime.datetime(2026, 1, 10, 17)).hour == 18
    assert daily.paris(datetime.datetime(2026, 7, 10, 16)).hour == 18
    # Changements d'heure 2026 : 29 mars et 25 octobre, à 1 h UTC.
    assert daily.paris(datetime.datetime(2026, 3, 29, 0, 59)).hour == 1
    assert daily.paris(datetime.datetime(2026, 3, 29, 1, 0)).hour == 3
    assert daily.paris(datetime.datetime(2026, 10, 25, 0, 59)).hour == 2
    assert daily.paris(datetime.datetime(2026, 10, 25, 1, 0)).hour == 2
    assert daily.say_day(datetime.date(2026, 11, 1)) == "dimanche 1er novembre"


def test_every_other_day_to_accounts_that_accept(users, outbox, monkeypatch):
    sign_up("neuf@exemple.fr")
    parti = sign_up("parti@exemple.fr")
    TestClient(app).post("/auth/guest")
    sign_up("essai@example.com")  # domaine d'essai : jamais écrit (Resend refuserait le paquet)
    backdate()
    sign_up("ce-soir@exemple.fr")  # inscrit le jour même : pas encore
    with daily._session() as session:
        session.execute(
            update(accounts.UserRow)
            .where(accounts.UserRow.email == "ce-soir@exemple.fr")
            .values(created_at=datetime.datetime.combine(DAY, datetime.time(16, 0)))
        )
        session.execute(
            update(accounts.UserRow)
            .where(accounts.UserRow.email == "parti@exemple.fr")
            .values(mail_opt_out_at=datetime.datetime(2026, 11, 1))
        )
        session.commit()
    del parti

    at(DAY, monkeypatch)
    assert daily.run(DAY, SITE) == (1, None)
    assert [m.to for m in outbox] == ["neuf@exemple.fr"]
    mail = outbox[0]
    # Jamais joué : la relance qui l'invite à choisir son club, et le lien de désinscription.
    assert "première saison" in mail.text
    assert f"{SITE}/parties" in mail.text
    assert mail.headers["List-Unsubscribe"].startswith(f"<{SITE}/api/mail/desinscription?u=")

    # Pas le lendemain ; le surlendemain, de nouveau (le compte du soir aussi).
    for offset, expected in ((0, 0), (1, 1), (2, 1)):
        day = DAY + datetime.timedelta(days=offset)
        at(day, monkeypatch)
        outbox.clear()
        sent, _ = daily.run(day, SITE)
        assert sent == expected, day
        if offset == 1:
            assert [m.to for m in outbox] == ["ce-soir@exemple.fr"]
        if offset == 2:
            assert [m.to for m in outbox] == ["neuf@exemple.fr"]


def test_pronostic_then_career_then_relance(users, outbox, monkeypatch):
    client = sign_up("manager@exemple.fr")
    assert client.post("/saves/1/new").status_code == 201
    club = next(c for c in client.get("/clubs").json() if c["name"] == "Capitouls de Toulouse")
    assert client.post("/career", json={"manager_name": "Max", "club_id": club["id"]}).is_success
    backdate()

    with daily._session() as session:
        session.add(
            daily.FixtureRow(
                day=DAY + datetime.timedelta(days=2),
                competition="Top 14 · 10e journée",
                home_name="Capitouls de Toulouse",
                away_name="Roses de Paris",
                home_score=27,
                away_score=19,
                home_win=61,
                draw=3,
                created_at=datetime.datetime(2026, 11, 22),
            )
        )
        session.commit()

    kinds = []
    for offset in (0, 2, 4, 6):
        day = DAY + datetime.timedelta(days=offset)
        at(day, monkeypatch)
        outbox.clear()
        assert daily.run(day, SITE) == (1, None)
        kinds.append(outbox[0])
    pronostic, career, relance, career_again = kinds

    assert pronostic.subject == "Capitouls de Toulouse – Roses de Paris : notre pronostic"
    assert "Mercredi 25 novembre · Top 14 · 10e journée" in pronostic.text
    assert "Capitouls de Toulouse 27 – 19 Roses de Paris" in pronostic.text
    assert "Capitouls de Toulouse 61 %, nul 3 %, Roses de Paris 36 %" in pronostic.text
    assert f"{SITE}/match-libre" in pronostic.text

    # L'affiche déjà annoncée ne revient pas : la carrière, puis la relance, en rotation.
    assert career.subject == "Capitouls de Toulouse t'attend"
    assert "Prochain match :" in career.text and "Top 14" in career.text
    assert "Ton club" in relance.text or "journée" in relance.text
    assert career_again.subject == career.subject


def test_run_happens_once_a_day(users, outbox, monkeypatch):
    sign_up("neuf@exemple.fr")
    backdate()
    monkeypatch.setenv("RUGBY_PUBLIC_URL", SITE + "/")
    monkeypatch.setattr(daily, "_now", lambda: datetime.datetime(2026, 11, 23, 16, 30))
    daily.tick()  # 17 h 30 à Paris : trop tôt
    assert outbox == []
    monkeypatch.setattr(daily, "_now", lambda: datetime.datetime(2026, 11, 23, 17, 5))
    daily.tick()
    daily.tick()
    assert [m.to for m in outbox] == ["neuf@exemple.fr"]
    with daily._session() as session:
        run = session.get(daily.MailRunRow, DAY)
        assert run.sent == 1 and run.error is None and run.finished_at is not None


def test_scheduler_needs_the_switch(monkeypatch):
    started = []
    monkeypatch.setattr(daily.threading, "Thread", lambda **kw: started.append(kw))
    monkeypatch.delenv("RUGBY_DAILY_MAILS", raising=False)
    daily.start()
    assert started == []


def test_backoffice(users, outbox, monkeypatch):
    player = sign_up("joueur@exemple.fr")
    assert player.get("/backoffice/mails-auto").status_code == 403
    admin = sign_up(ADMIN_EMAIL)
    monkeypatch.setattr(daily, "SIMULATIONS", 4)

    data = admin.get("/backoffice/mails-auto").json()
    assert data["enabled"] is False and data["audience"] == 2
    clubs = {name: club_id for g in data["clubs"] for club_id, name in g["clubs"]}
    assert "Capitouls de Toulouse" in clubs and "France" not in clubs

    day = (daily.today() + datetime.timedelta(days=1)).isoformat()
    added = admin.post(
        "/backoffice/mails-auto/affiches",
        json={
            "day": day,
            "competition": "Top 14",
            "home_id": clubs["Capitouls de Toulouse"],
            "away_id": clubs["Roses de Paris"],
        },
    )
    assert added.status_code == 201, added.text
    fixture = added.json()
    assert fixture["home_name"] == "Capitouls de Toulouse"
    assert fixture["home_win"] + fixture["draw"] + fixture["away_win"] == 100
    # Le score montré donne le vainqueur le plus probable.
    likely = max(
        ("home", fixture["home_win"]),
        ("draw", fixture["draw"]),
        ("away", fixture["away_win"]),
        key=lambda pair: pair[1],
    )[0]
    h, a = fixture["home_score"], fixture["away_score"]
    assert likely == ("home" if h > a else "away" if a > h else "draw")
    same = {"day": day, "home_id": clubs["Roses de Paris"], "away_id": clubs["Roses de Paris"]}
    assert admin.post("/backoffice/mails-auto/affiches", json=same).status_code == 400

    preview = admin.post("/backoffice/mails-auto/apercu", json={"kind": "pronostic"}).json()
    assert preview["kind"] == "pronostic" and "Roses de Paris" in preview["html"]
    # Sans carrière, l'aperçu « carrière » se rabat sur la relance.
    assert (
        admin.post("/backoffice/mails-auto/apercu", json={"kind": "carriere"}).json()["kind"]
        == "relance"
    )
    assert admin.post("/backoffice/mails-auto/test", json={"kind": "relance"}).json()["to"] == [
        ADMIN_EMAIL
    ]

    backdate()
    ran = admin.post("/backoffice/mails-auto/lancer").json()
    assert ran["sent"] == 2
    assert admin.post("/backoffice/mails-auto/lancer").status_code == 409
    assert admin.delete(f"/backoffice/mails-auto/affiches/{fixture['id']}").status_code == 204


def test_screenshots_of_the_simulation_go_into_the_mail(users, outbox, monkeypatch):
    import base64

    admin = sign_up(ADMIN_EMAIL)
    monkeypatch.setattr(daily, "SIMULATIONS", 4)
    data = admin.get("/backoffice/mails-auto").json()
    clubs = {name: club_id for g in data["clubs"] for club_id, name in g["clubs"]}
    day = (daily.today() + datetime.timedelta(days=2)).isoformat()
    fixture = admin.post(
        "/backoffice/mails-auto/affiches",
        json={
            "day": day,
            "home_id": clubs["Capitouls de Toulouse"],
            "away_id": clubs["Roses de Paris"],
        },
    ).json()
    assert fixture["shots"] == []

    # La fiche du match montré, au format de la fiche du jeu.
    sheet = admin.get(f"/backoffice/mails-auto/affiches/{fixture['id']}/fiche").json()
    report = sheet["report"]
    assert report["home_score"] == fixture["home_score"]
    assert report["players"] and report["events"] and report["momentum"]
    assert {p["club_id"] for p in report["players"]} == {
        clubs["Capitouls de Toulouse"],
        clubs["Roses de Paris"],
    }

    png = b"\x89PNG\r\n\x1a\n" + b"0" * 64
    shots = [{"kind": k, "png": base64.b64encode(png).decode()} for k in ("score", "joueurs")]
    url = f"/backoffice/mails-auto/affiches/{fixture['id']}/captures"
    bad = [{"kind": "score", "png": base64.b64encode(b"GIF89a").decode()}]
    assert admin.put(url, json={"shots": bad}).status_code == 400
    saved = admin.put(url, json={"shots": shots}).json()
    assert len(saved["shots"]) == 2
    # Refaites, les captures changent d'adresse (les caches ne montrent pas les anciennes).
    first = saved["shots"][0]
    saved = admin.put(url, json={"shots": shots}).json()
    assert saved["shots"][0] != first
    assert TestClient(app).get(first.removeprefix("/api")).status_code == 404

    # Servie sans connexion, sous la clé de l'affiche (le préfixe /api est celui du site).
    image = TestClient(app).get(saved["shots"][1].removeprefix("/api"))
    assert image.status_code == 200 and image.content == png
    assert image.headers["content-type"] == "image/png"
    assert TestClient(app).get("/mail/affiches/autre-cle/0.png").status_code == 404

    preview = admin.post("/backoffice/mails-auto/apercu", json={"kind": "pronostic"}).json()
    assert preview["html"].count("<img ") == 2
    assert 'alt="Notes des joueurs · Capitouls de Toulouse – Roses de Paris"' in preview["html"]
