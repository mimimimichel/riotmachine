"""Le worker : la boucle qui tourne en continu sur le PC.

Toutes les RIOT_POLL_SECONDS secondes :
  1. il interroge fal pour les générations en cours et récupère les résultats ;
  2. il lance les étapes automatiques (rendu final, lip-sync) ;
  3. il prévient Michael sur Telegram quand des plans attendent sa validation ;
  4. quand un clip a besoin d'un agent, il dépose une demande que Michael accorde
     dans la régie (page Consommation), puis lance les passages accordés.

Il ne réfléchit pas : tout le jugement est fait par les agents Claude.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
import time
import traceback
from pathlib import Path

from . import agents, db, fal, notify, prises, production, providers
from .settings import get_settings, load_models



def poll_jobs(conn: sqlite3.Connection) -> int:
    """Fait avancer les générations en cours. Retourne le nombre terminées."""
    finished = 0
    jobs = db.rows(conn.execute(
        "SELECT * FROM jobs WHERE status IN ('queued','running') ORDER BY id"
    ).fetchall())
    for job in jobs:
        try:
            st = providers.status(job)
            if st in ("IN_QUEUE", "IN_PROGRESS"):
                if st == "IN_PROGRESS" and job["status"] != "running":
                    conn.execute("UPDATE jobs SET status='running', updated_at=? WHERE id=?", (db.now(), job["id"]))
                continue
            try:
                result = providers.result(job)
            except (fal.FalError, providers.ProviderError) as exc:
                production.on_job_failed(conn, job, str(exc))
                finished += 1
                continue
            if isinstance(result, dict) and result.get("error"):
                production.on_job_failed(conn, job, str(result.get("error")))
            else:
                production.on_job_done(conn, job, result)
            finished += 1
        except Exception as exc:  # erreur réseau passagère : on réessaie au tour suivant
            attempts = job["attempts"] + 1
            conn.execute("UPDATE jobs SET attempts=?, last_error=?, updated_at=? WHERE id=?",
                         (attempts, str(exc)[:1000], db.now(), job["id"]))
            if attempts >= 20:
                production.on_job_failed(conn, job, f"Abandon après {attempts} essais : {exc}")
                finished += 1
    return finished


def run_automatic_steps(conn: sqlite3.Connection) -> int:
    """Étapes sans jugement : image HD, brouillon vidéo validé, rendu final, lip-sync."""
    launched = 0
    for status, launcher in (("hd_todo", production.launch_image_hd),
                             ("draft_todo", production.launch_draft),
                             ("final_todo", production.launch_final),
                             ("lipsync_todo", production.launch_lipsync)):
        for r in conn.execute("SELECT id, clip_slug, num FROM shots WHERE status=? AND deleted_at IS NULL ORDER BY id", (status,)).fetchall():
            try:
                res = launcher(conn, r["id"])
                if not (isinstance(res, dict) and res.get("spend_request")):
                    launched += 1
            except production.BudgetError as exc:
                notify.send_once(conn, f"budget:{r['clip_slug']}:{status}",
                                 f"💸 {r['clip_slug']} : {exc}")
            except Exception as exc:
                step = {"hd_todo": "image_hd", "draft_todo": "draft", "final_todo": "final",
                        "lipsync_todo": "lipsync"}[status]
                db.update(conn, "shots", r["id"], {"status": "failed", "failed_step": step}, by="worker",
                          reason=str(exc)[:200])
                db.add_note(conn, r["id"], "machine", f"Échec du lancement ({status}) : {exc}"[:500])
                db.log_event(conn, r["clip_slug"], "error", f"Plan {r['num']} : {exc}")
    return launched


# --- Échecs passagers : relance sans agent (un passage /prod coûte des jetons Claude) -----------

AUTO_RETRY_MAX = 2
AUTO_RETRY_NOTE = "Relance automatique"
_TRANSIENT_RE = re.compile(
    r"time[- ]?out|timed out|délai|connection|connexion|\bconnect(?:error)?\b|réseau|network|temporar|temporaire|"
    r"unavailable|indisponible|overloaded|surcharg|rate.?limit|\bquota\b|too many requests|reset by peer|"
    r"\b(?:429|500|502|503|504)\b|\bhttp 5\d\d\b", re.IGNORECASE)
# étapes que le worker relance seul ; l'étape « image » repasse par l'agent storyboard, donc par l'agent
_AUTO_STEPS = ("image_hd", "draft", "final", "lipsync")


def is_transient_error(msg: str) -> bool:
    return bool(_TRANSIENT_RE.search(msg or ""))


def auto_retry_failed(conn: sqlite3.Connection) -> int:
    """Relance seul un plan en échec pour une erreur passagère NON facturée, au plus deux fois.
    Jamais une génération potentiellement facturée : si un job est parti chez le fournisseur
    (request_id connu), l'échec reste pour l'agent. Retourne le nombre de plans relancés."""
    n = 0
    for sh in db.rows(conn.execute("SELECT id, clip_slug, num, failed_step FROM shots WHERE status='failed' "
                                   "AND deleted_at IS NULL ORDER BY id").fetchall()):
        if sh["failed_step"] not in _AUTO_STEPS:
            continue
        done = conn.execute("SELECT COUNT(*) FROM shot_notes WHERE shot_id=? AND text LIKE ?",
                            (sh["id"], AUTO_RETRY_NOTE + "%")).fetchone()[0]
        if done >= AUTO_RETRY_MAX:
            continue
        note = conn.execute("SELECT text FROM shot_notes WHERE shot_id=? AND author='machine' AND text LIKE 'Échec%' "
                            "ORDER BY id DESC LIMIT 1", (sh["id"],)).fetchone()
        if not note or not is_transient_error(note["text"]):
            continue
        if not note["text"].startswith("Échec du lancement"):
            # échec d'une génération : facturée peut-être si le fournisseur l'a reçue
            a = conn.execute("SELECT id FROM assets WHERE shot_id=? AND status='failed' ORDER BY id DESC LIMIT 1",
                             (sh["id"],)).fetchone()
            job = conn.execute("SELECT request_id FROM jobs WHERE target_table='assets' AND target_id=? "
                               "ORDER BY id DESC LIMIT 1", (a["id"],)).fetchone() if a else None
            if not a or job is None or job["request_id"]:
                continue
        if sh["failed_step"] == "draft":
            full = conn.execute("SELECT model_key, video_prompt FROM shots WHERE id=?", (sh["id"],)).fetchone()
            if not (full["model_key"] and full["video_prompt"]):
                continue   # retry_failed renverrait le plan au prompteur : c'est un travail d'agent
        try:
            production.retry_failed(conn, sh["id"])
        except production.ProductionError:
            continue
        db.add_note(conn, sh["id"], "machine", f"{AUTO_RETRY_NOTE} {done + 1}/{AUTO_RETRY_MAX} : erreur passagère, rien n'a été facturé.")
        n += 1
    return n


def notify_reviews(conn: sqlite3.Connection) -> None:
    for c in conn.execute("SELECT slug FROM clips WHERE stage IN ('decoupage_review','production')").fetchall():
        text = production.review_digest(conn, c["slug"])
        if not text:
            continue
        # même contenu = même clé : on ne renvoie que si la liste change
        key = f"review:{c['slug']}:{hashlib.sha1(text.encode()).hexdigest()[:12]}"
        notify.send_once(conn, key, text)
    for r in conn.execute(
            "SELECT cv.character_slug, cv.version, ca.id FROM character_assets ca "
            "JOIN character_versions cv ON cv.id=ca.version_id "
            "WHERE ca.kind='canon' AND ca.parent_id IS NOT NULL AND ca.status='proposed'").fetchall():
        notify.send_once(conn, f"canon-hd:{r['id']}",
                         f"🎭 Canon HD de <b>{r['character_slug']}</b> v{r['version']} prête : compare-la au brouillon.\n"
                         + notify.regie_link(f"#/personnages/{r['character_slug']}"))
    _budget_alerts(conn)


def _budget_alerts(conn: sqlite3.Connection) -> None:
    ratio = float(load_models().get("budget", {}).get("alert_ratio", 0.8))
    for c in db.rows(conn.execute("SELECT * FROM clips WHERE budget_usd IS NOT NULL AND stage!='done'").fetchall()):
        spent = production.clip_spent(conn, c["slug"])
        if c["budget_usd"] and spent >= ratio * c["budget_usd"]:
            notify.send_once(conn, f"budget-alert:{c['slug']}:{int(c['budget_usd'])}",
                             f"💸 <b>{c['title']}</b> : {spent:.2f} $ dépensés sur {c['budget_usd']:.0f} $ de budget.")


# --- Agents Claude : demandes soumises à Michael (R-T1) ----------------------------
# Le worker ne lance plus Claude de lui-même : il dépose une demande avec ses
# raisons et son coût estimé, et ne lance que ce que Michael a accordé (ou ce que
# le mode automatique accorde sous le plafond du jour). Voir riotmachine/agents.py.

def ask_agents(conn: sqlite3.Connection) -> list[str]:
    """Dépose les demandes d'agent des clips et des personnages. Retourne les clés demandées."""
    if not get_settings().agents_enabled:
        return []
    asked = []
    for c in conn.execute("SELECT slug FROM clips WHERE stage!='done' ORDER BY updated_at").fetchall():
        need = production.needs_agent(conn, c["slug"])
        if not need["reasons"]:
            agents.withdraw(conn, c["slug"])
            continue
        if agents.request(conn, c["slug"], f"/prod {c['slug']}", need["reasons"], need["fingerprint"],
                          retry=need.get("retry_on_backoff", True)):
            asked.append(c["slug"])
    for need in production.characters_needing_agent(conn):
        key = f"personnage:{need['slug']}"
        if agents.request(conn, key, f"/casting {need['slug']}",
                          [f"{need.get('what', 'pack demandé')} v{need['version']}"], need["fingerprint"], retry=False):
            asked.append(key)
    return asked


def wake_agents(conn: sqlite3.Connection) -> list[str]:
    """Dépose les demandes puis lance celles qui sont accordées. Retourne les clés lancées."""
    auto_retry_failed(conn)   # les échecs passagers non facturés se relancent sans agent
    ask_agents(conn)
    return agents.launch_approved(conn)


# --- Analyse du morceau : locale et gratuite, lancée à l'arrivée du morceau (B2) -------------

_ANALYSING: set[str] = set()
_ANALYSE_FAILED: dict[str, float] = {}
ANALYSE_RETRY_S = 3600


def analyse_todo(conn: sqlite3.Connection) -> list[str]:
    """Clips dont le morceau est déposé mais pas encore analysé (ni fichier d'analyse, ni tempo)."""
    out = []
    for c in db.rows(conn.execute("SELECT slug, dir, song_path, bpm FROM clips WHERE stage!='done' AND bpm IS NULL "
                                  "AND song_path IS NOT NULL").fetchall()):
        song = production.absp(c["song_path"])
        done = production.absp(f"{c['dir']}/work/analyse.json")
        if song and song.is_file() and not (done and done.is_file()):
            out.append(c["slug"])
    return out


def auto_analyse(conn: sqlite3.Connection, runner=None, background: bool = True) -> list[str]:
    """Lance `analyse_song` pour chaque morceau arrivé, un à la fois, en tâche de fond (plusieurs minutes).
    Un échec n'est retenté qu'après une heure et laisse une ligne au journal du clip."""
    import threading
    from . import analyse
    runner = runner or analyse.analyse_song
    started = []
    if _ANALYSING:
        return started
    for slug in analyse_todo(conn):
        if time.time() - _ANALYSE_FAILED.get(slug, 0) < ANALYSE_RETRY_S:
            continue

        def work(slug=slug) -> None:
            db.set_actor("worker")
            c2 = db.connect()
            try:
                runner(c2, slug)
            except Exception as exc:
                _ANALYSE_FAILED[slug] = time.time()
                db.log_event(c2, slug, "error", f"Analyse du morceau impossible : {exc}"[:300])
            finally:
                _ANALYSING.discard(slug)
                c2.close()

        _ANALYSING.add(slug)
        started.append(slug)
        if background:
            threading.Thread(target=work, daemon=True).start()
        else:
            work()
        break   # une analyse à la fois : le processeur est partagé
    return started


def tick(conn: sqlite3.Connection, wake: bool = True) -> dict:
    db.set_actor("worker")
    out = {"jobs_done": poll_jobs(conn), "spend_launched": production.run_approved_spend(conn),
           "auto_launched": run_automatic_steps(conn), **prises.tick(conn)}
    notify_reviews(conn)
    agents.reap(conn)
    out["agents"] = wake_agents(conn) if wake else []
    return out


def run_forever() -> None:
    db.set_actor("worker")
    s = get_settings()
    production.BACKGROUND = True   # le worker dure : les générations gratuites tournent en arrière-plan
    print(f"Riot Machine worker — studio {s.studio_root} — fal {'SIMULATION' if s.fal_mock else 'réel'} "
          f"— tour toutes les {s.poll_seconds}s")
    with db.session() as conn:
        mark_stale_runs(conn)
        while True:
            try:
                from . import provider_keys
                provider_keys.reload()   # clés ajoutées ou changées depuis la régie
                out = tick(conn)
                auto_analyse(conn)
                if out["jobs_done"] or out["auto_launched"] or out["spend_launched"] or out["agents"] or out["takes_sent"] or out["takes_back"]:
                    print(f"[{db.now()}] {out}", flush=True)
            except Exception:
                traceback.print_exc()
            time.sleep(s.poll_seconds)


def mark_stale_runs(conn: sqlite3.Connection) -> None:
    """Au démarrage : les agents d'une session précédente ne sont plus suivis."""
    agents.mark_stale(conn)
    prises.mark_interrupted(conn)


def logs_dir() -> Path:
    return get_settings().logs_dir
