import { toPng } from "html-to-image";
import { useEffect, useRef } from "react";

import { adminApi } from "../adminApi.js";
import { formatLongDate } from "../format.js";
import { BestPlayer, MatchDuel, MatchEvents, MatchMomentum, PlayerTable, TeamName } from "./MatchReport.jsx";

// Les captures d'écran d'une vraie affiche simulée, pour son mail de pronostic
// (api/daily_mails.py) : la fiche de match du jeu, avec ses vrais composants, dessinée hors
// de l'écran en quatre vues (score et statistiques, momentum, faits de jeu, notes des joueurs),
// photographiée puis envoyée à l'API. `sheet` : la réponse de /affiches/{id}/fiche.
export const SHOT_KINDS = ["score", "momentum", "faits", "joueurs"];
// Largeur d'une vue (px CSS) ; photographiée en double pour les écrans denses.
const WIDTHS = { score: 640, momentum: 640, faits: 640, joueurs: 900 };

export default function MatchShots({ sheet, onDone, onError }) {
  const refs = useRef({});
  const { fixture, report } = sheet;
  const summary = {
    home: { id: report.home_club_id, name: fixture.home_name },
    away: { id: report.away_club_id, name: fixture.away_name },
  };

  useEffect(() => {
    let live = true;
    (async () => {
      try {
        await document.fonts.ready;
        // Deux images d'avance : blasons chargés, mise en page finie.
        await new Promise((resolve) => setTimeout(resolve, 400));
        const shots = [];
        for (const kind of SHOT_KINDS) {
          const node = refs.current[kind];
          if (!node || !live) continue;
          const url = await toPng(node, { pixelRatio: 2, backgroundColor: getComputedStyle(node).backgroundColor });
          shots.push({ kind, png: url.slice(url.indexOf(",") + 1) });
        }
        if (!live) return;
        onDone(await adminApi.saveShots(fixture.id, shots));
      } catch (err) {
        if (live) onError(err);
      }
    })();
    return () => {
      live = false;
    };
    // Une seule série de captures par fiche.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [fixture.id]);

  const head = (score) => (
    <>
      <p className="eyebrow match-shot__eyebrow">
        Simulation Rugby Manager{fixture.competition && ` · ${fixture.competition}`} · {formatLongDate(fixture.day)}
      </p>
      {score ? (
        <div className="match-report__score">
          <TeamName club={summary.home} />
          <span className="match-report__points num">
            {report.home_score} – {report.away_score}
          </span>
          <TeamName club={summary.away} away />
        </div>
      ) : (
        <p className="match-shot__line">
          {fixture.home_name} <span className="num">{report.home_score} – {report.away_score}</span> {fixture.away_name}
        </p>
      )}
    </>
  );
  const view = (kind, children) => (
    <div ref={(node) => (refs.current[kind] = node)} className="match-shot" style={{ width: WIDTHS[kind] }}>
      {children}
    </div>
  );

  return (
    <div className="match-shots" aria-hidden="true">
      {view(
        "score",
        <>
          {head(true)}
          <MatchDuel data={report} summary={summary} />
          <BestPlayer data={report} summary={summary} />
        </>,
      )}
      {view(
        "momentum",
        <>
          {head(false)}
          <MatchMomentum data={report} summary={summary} />
        </>,
      )}
      {view(
        "faits",
        <>
          {head(false)}
          <p className="eyebrow match-shot__eyebrow">Faits de jeu</p>
          <MatchEvents data={report} summary={summary} />
        </>,
      )}
      {view(
        "joueurs",
        <>
          {head(false)}
          {/* Les deux équipes côte à côte, le tableau du jeu réduit à la note (styles admin.css). */}
          <div className="match-shot__teams">
            {[summary.home, summary.away].map((club) => (
              <div key={club.id} className="match-shot__team">
                <p className="eyebrow match-shot__eyebrow">Notes · {club.name}</p>
                <PlayerTable players={report.players.filter((p) => p.club_id === club.id)} />
              </div>
            ))}
          </div>
        </>,
      )}
    </div>
  );
}
