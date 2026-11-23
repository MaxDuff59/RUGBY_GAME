import { useCallback, useEffect, useState } from "react";

import { adminApi } from "../adminApi.js";
import { formatDayTime } from "../adminFormat.js";
import { useApi } from "../hooks/useApi.js";
import { useConfirm } from "./ConfirmDialog.jsx";
import MatchShots from "./MatchShots.jsx";

// Backoffice, onglet Mails auto (api/daily_mails.py) : l'état du circuit (interrupteur,
// envoi, adresse du site), les derniers passages, les vraies affiches à pronostiquer (saisies
// avec les clubs du jeu, simulées à l'ajout), et l'aperçu de chaque sorte de mail rempli pour
// soi, avec un test envoyé à soi-même et le passage du jour lancé à la main.
const dayFormat = new Intl.DateTimeFormat("fr-FR", { weekday: "short", day: "numeric", month: "short" });
const formatGameDay = (iso) => dayFormat.format(new Date(`${iso}T12:00:00`));

export default function AdminDailyMails() {
  const daily = useApi(useCallback(adminApi.dailyMails, []));
  if (!daily.data && daily.loading) return <p className="status">Chargement…</p>;
  if (daily.error) return <p className="status status--error">{daily.error.message}</p>;
  return <Daily data={daily.data} reload={async () => daily.setData(await adminApi.dailyMails())} />;
}

function Daily({ data, reload }) {
  const confirm = useConfirm();
  const [kind, setKind] = useState(data.kinds[0].key);
  const [preview, setPreview] = useState(null);
  const [notice, setNotice] = useState(null);
  const [error, setError] = useState(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    let live = true;
    setPreview(null);
    adminApi
      .dailyPreview(kind)
      .then((out) => live && setPreview(out))
      .catch((err) => live && setError(err));
    return () => {
      live = false;
    };
  }, [kind, data.fixtures]);

  async function act(action, done) {
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      const out = await action();
      setNotice(done(out));
    } catch (err) {
      setError(err);
    } finally {
      setBusy(false);
    }
  }

  const runNow = () =>
    confirm.ask({
      eyebrow: "Mails auto",
      title: `Écrire à ${data.due_today} compte${data.due_today > 1 ? "s" : ""} maintenant`,
      text: `Le passage du jour part tout de suite, et celui de ${data.send_hour} h n'aura pas lieu.`,
      confirmLabel: "Envoyer",
      cautious: true,
      onConfirm: async () => {
        setError(null);
        const out = await adminApi.dailyRun();
        setNotice(out.error ? `${out.sent} envoyé${out.sent > 1 ? "s" : ""}, puis : ${out.error}` : `${out.sent} mail${out.sent > 1 ? "s" : ""} envoyé${out.sent > 1 ? "s" : ""}.`);
        await reload();
      },
    });

  const status = (
    <section className="card admin__panel">
      <div className="admin__panel-head">
        <h2 className="eyebrow">Tous les {data.cadence_days} jours, à {data.send_hour} h</h2>
      </div>
      <div className="admin__scroll">
        <ul className="admin__daily-checks">
          <Check ok={data.enabled} label="Interrupteur" off="RUGBY_DAILY_MAILS=1 manque sur le serveur : rien ne part tout seul." on="Les passages partent tout seuls." />
          <Check ok={data.configured} label="Envoi" off="RESEND_API_KEY et MAIL_FROM manquent." on={`De ${data.sender}.`} />
          <Check ok={Boolean(data.site)} label="Liens" off="RUGBY_PUBLIC_URL manque : le passage automatique attend." on={data.site} />
        </ul>
        <p className="admin__daily-line">
          <strong>{data.audience}</strong> compte{data.audience > 1 ? "s" : ""} reçoi{data.audience > 1 ? "vent" : "t"} ces mails ·{" "}
          {data.done_today ? "passage du jour fait" : `${data.due_today} à qui écrire aujourd'hui`}
        </p>
        <p className="muted admin__daily-line">
          {data.kinds.map((k) => `${k.label} : ${k.sent}`).join(" · ")}
        </p>

        <Fixtures data={data} reload={reload} />

        <div className="admin__mail-history">
          <h3 className="eyebrow">Derniers passages</h3>
          {data.runs.length === 0 && <p className="muted">Aucun passage pour l'instant.</p>}
          <ul>
            {data.runs.map((r) => (
              <li key={r.day}>
                <span>
                  {formatGameDay(r.day)} · {r.sent} mail{r.sent > 1 ? "s" : ""}
                </span>
                <span className="muted">
                  {r.error ?? (r.finished_at ? `fini ${formatDayTime(r.finished_at)}` : "en cours")}
                </span>
              </li>
            ))}
          </ul>
        </div>
      </div>
    </section>
  );

  const viewer = (
    <section className="card admin__panel">
      {confirm.dialog}
      <div className="admin__panel-head">
        <h2 className="eyebrow">Aperçu</h2>
        <div className="chips" role="group" aria-label="Sorte de mail">
          {data.kinds.map((k) => (
            <button key={k.key} type="button" className="chip chip--small" aria-pressed={kind === k.key} onClick={() => setKind(k.key)}>
              {k.label}
            </button>
          ))}
        </div>
      </div>
      <div className="admin__mail-preview">
        {preview ? (
          <>
            <p className="muted">
              <strong>{preview.subject}</strong> · rempli pour ton compte
              {preview.kind !== kind && " · rien à dire dans cette sorte pour toi : la relance"}
            </p>
            <iframe title="Aperçu du mail" srcDoc={preview.html} sandbox="" />
          </>
        ) : (
          <p className="muted">Préparation de l'aperçu…</p>
        )}
      </div>
      <div className="admin__footer">
        {error && <p className="status--error">{error.message}</p>}
        {!error && notice && <p className="muted admin__mail-notice">{notice}</p>}
        <button type="button" className="button" disabled={!data.configured || busy} onClick={() => act(() => adminApi.dailyTest(kind), (out) => `Test envoyé à ${out.to[0]}.`)}>
          M'envoyer un test
        </button>
        <button type="button" className="button button--primary" disabled={!data.configured || busy || data.done_today || !data.due_today} onClick={runNow}>
          Lancer le passage du jour
        </button>
      </div>
    </section>
  );

  return (
    <div className="admin__split admin__split--mail">
      {status}
      {viewer}
    </div>
  );
}

function Check({ ok, label, on, off }) {
  return (
    <li className={ok ? "" : "admin__daily-off"}>
      <span className="admin__daily-dot" aria-hidden="true" />
      <strong>{label}</strong>
      <span className="muted">{ok ? on : off}</span>
    </li>
  );
}

// Les vraies affiches : clubs du jeu (noms inventés), jour et compétition ; la simulation se
// fait à l'ajout, la même pour tous les destinataires. Juste après, la fiche du match simulé
// est photographiée (MatchShots) : ses captures partent dans le mail.
function Fixtures({ data, reload }) {
  const tomorrow = new Date(`${data.today}T12:00:00`);
  tomorrow.setDate(tomorrow.getDate() + 1);
  const [form, setForm] = useState({ day: tomorrow.toISOString().slice(0, 10), competition: "", home_id: "", away_id: "" });
  const [error, setError] = useState(null);
  const [busy, setBusy] = useState(false);
  // La fiche en cours de photographie (une à la fois).
  const [sheet, setSheet] = useState(null);
  // Change à chaque série de captures : les miniatures refaites ne sortent pas du cache.
  const [stamp, setStamp] = useState(0);
  const set = (field, value) => setForm((f) => ({ ...f, [field]: value }));

  async function shoot(id) {
    setError(null);
    try {
      setSheet(await adminApi.fixtureSheet(id));
    } catch (err) {
      setError(err);
    }
  }

  const ready = form.day && form.home_id && form.away_id && form.home_id !== form.away_id;

  async function add(event) {
    event.preventDefault();
    setBusy(true);
    setError(null);
    try {
      const fixture = await adminApi.addFixture({ ...form, home_id: Number(form.home_id), away_id: Number(form.away_id) });
      setForm((f) => ({ ...f, home_id: "", away_id: "" }));
      await reload();
      await shoot(fixture.id);
    } catch (err) {
      setError(err);
    } finally {
      setBusy(false);
    }
  }

  async function remove(id) {
    setError(null);
    try {
      await adminApi.deleteFixture(id);
      await reload();
    } catch (err) {
      setError(err);
    }
  }

  const select = (field, label) => (
    <label className="field admin__field">
      <span className="field__label">{label}</span>
      <select className="input" value={form[field]} onChange={(e) => set(field, e.target.value)}>
        <option value="">Choisir…</option>
        {data.clubs.map((g) => (
          <optgroup key={g.label} label={g.label}>
            {g.clubs.map(([id, name]) => (
              <option key={id} value={id}>
                {name}
              </option>
            ))}
          </optgroup>
        ))}
      </select>
    </label>
  );

  return (
    <div className="admin__mail-history">
      <h3 className="eyebrow">Vraies affiches à pronostiquer</h3>
      <p className="muted admin__daily-line">
        Annoncées dans les {data.lookahead_days} jours qui les précèdent, à chacun une fois.
      </p>
      <form className="admin__daily-form" onSubmit={add}>
        <label className="field admin__field">
          <span className="field__label">Jour</span>
          <input className="input" type="date" min={data.today} value={form.day} onChange={(e) => set("day", e.target.value)} />
        </label>
        <label className="field admin__field">
          <span className="field__label">Compétition</span>
          <input className="input" value={form.competition} maxLength={80} placeholder="Top 14 · 12e journée" onChange={(e) => set("competition", e.target.value)} />
        </label>
        {select("home_id", "Reçoit")}
        {select("away_id", "Se déplace")}
        <button type="submit" className="button" disabled={!ready || busy}>
          {busy ? "Simulation…" : "Ajouter et simuler"}
        </button>
      </form>
      {error && <p className="status--error">{error.message}</p>}
      {sheet && (
        <>
          <p className="muted admin__daily-line">Captures de {sheet.fixture.home_name} – {sheet.fixture.away_name}…</p>
          <MatchShots
            key={sheet.fixture.id}
            sheet={sheet}
            onDone={async () => {
              setSheet(null);
              setStamp((n) => n + 1);
              await reload();
            }}
            onError={(err) => {
              setSheet(null);
              setError(err);
            }}
          />
        </>
      )}
      <ul>
        {data.fixtures.map((f) => (
          <li key={f.id} className={f.day < data.today ? "admin__daily-past" : ""}>
            <span>
              {f.home_name} {f.home_score} – {f.away_score} {f.away_name}
            </span>
            <span className="muted">
              {formatGameDay(f.day)}
              {f.competition && ` · ${f.competition}`} · {f.home_win} % / {f.draw} % / {f.away_win} % ·{" "}
              <button type="button" className="login__link" disabled={Boolean(sheet)} onClick={() => shoot(f.id)}>
                {f.shots.length ? "refaire les captures" : "faire les captures"}
              </button>{" "}
              ·{" "}
              <button type="button" className="login__link" onClick={() => remove(f.id)}>
                retirer
              </button>
            </span>
            {f.shots.length > 0 && (
              <span className="admin__daily-shots">
                {f.shots.map((src) => (
                  <a key={src} href={`${src}?v=${stamp}`} target="_blank" rel="noreferrer">
                    <img src={`${src}?v=${stamp}`} alt="" />
                  </a>
                ))}
              </span>
            )}
          </li>
        ))}
        {data.fixtures.length === 0 && <li className="muted">Aucune affiche saisie.</li>}
      </ul>
    </div>
  );
}
