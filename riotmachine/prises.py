"""Les prises : accord, départ chez le fournisseur, suivi, refus non facturés (R-H8, R-H9, R-T5).

Cycle d'une prise :
    queued      accordée par Michael, pas encore envoyée
    submitting  envoi en cours (si le worker s'arrête ici, la prise passe « check » au redémarrage :
                elle n'est jamais renvoyée d'office, D22)
    running     chez le fournisseur
    done        vidéo reçue, à dérusher
    blocked     refusée (référence refusée, vidéo filtrée deux fois…) : le message dit quoi faire
    failed      erreur facturée ou inattendue
    check       à vérifier par Michael (envoi interrompu)
"""

from __future__ import annotations

import base64
import json
import mimetypes
import re
import sqlite3
from pathlib import Path
from typing import Any

from . import catalogue as cat
from . import db, notify, production, providers, routing, tournage
from .settings import load_models

RUNNING_MAX_S = 1800      # une prise « running » sans réponse après 30 min passe « check »
MAX_FREE_RETRIES = 2      # relances automatiques d'un refus non facturé (PRODUCTION-PLANS-v3 §10)


class ShootError(Exception):
    pass


def _data_uri(rel: str) -> str:
    p = production.absp(rel)
    if not p or not p.is_file():
        raise ShootError(f"Image introuvable : {rel}")
    mime = mimetypes.guess_type(p.name)[0] or "image/png"
    return f"data:{mime};base64,{base64.b64encode(p.read_bytes()).decode()}"


def shoot(conn: sqlite3.Connection, seq_id: int, accepted_usd: float, take_ns: list[int] | None = None,
          by: str = "michael") -> dict:
    """Michael accorde la dépense affichée : un lot, une prise par groupe de plans. Rien ne part au-delà
    du montant accordé (R-H8). Un double clic ne crée pas deux fois les mêmes prises (R-T5)."""
    view = tournage.sequence_view(conn, seq_id)
    plan = view["plan"]
    if not plan or not plan["takes"]:
        if any(x.get("state") == "en_tournage" for x in view["shots"]):
            raise ShootError("Ces plans sont déjà en cours de tournage : attends leur retour.")
        if view.get("zones"):
            raise ShootError(view["zones"][0]["text"])
        raise ShootError("Aucune prise à tourner dans cette séquence.")
    if plan["blocking"]:
        raise ShootError("Des points bloquants restent à régler (en rouge sur la page de la séquence).")
    takes = [t for t in plan["takes"] if not take_ns or t["n"] in take_ns]
    total = round(sum(t["est_usd"] for t in takes), 2)
    if total > float(accepted_usd) + 0.005:
        raise ShootError(f"Le coût a changé : {total:.2f} $ au lieu de {accepted_usd:.2f} $. Recharge la page et relis.")
    seq = view["sequence"]
    o = cat.offer(plan["offer"])
    with db.tx(conn):
        busy = []
        for t in takes:
            key = _content_key(seq_id, plan, t)
            if conn.execute("SELECT 1 FROM takes WHERE idem_key LIKE ? AND status IN ('queued','submitting','running')",
                            (key + "%",)).fetchone():
                busy.append(t["n"])
        if busy:
            raise ShootError("Ces prises sont déjà en cours de tournage : " + ", ".join(chr(64 + n) for n in busy) + ".")
        cur = conn.execute("INSERT INTO shoot_lots (clip_slug, sequence_id, total_usd, status, decided_by, created_at) "
                           "VALUES (?,?,?,?,?,?)", (seq["clip_slug"], seq_id, total, "approved", by, db.now()))
        lot = cur.lastrowid
        created = []
        reserves = cat.reserves(conn)
        for t in takes:
            key = _content_key(seq_id, plan, t)
            n_same = conn.execute("SELECT COUNT(*) FROM takes WHERE idem_key LIKE ?", (key + "%",)).fetchone()[0]
            funding, _ = cat.funding_for(o, t["est_usd"], reserves)
            refs = [r["path"] for r in (t.get("refs") or [])]
            cur = conn.execute(
                "INSERT INTO takes (clip_slug, sequence_id, lot_id, offer_key, mode, form, duration_s, resolution, prompt, "
                "refs, est_usd, funding, status, idem_key, provider, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (seq["clip_slug"], seq_id, lot, o["key"], t["mode"], t["form"], t["duration_s"], t["resolution"],
                 json.dumps({"text": t["prompt"]["text"], "negative": t["prompt"]["negative"]}, ensure_ascii=False),
                 json.dumps(refs), t["est_usd"], funding, "queued", f"{key}-{n_same + 1}", o["provider"], db.now(), db.now()))
            tid = cur.lastrowid
            for i, w in enumerate(t["shots"]):
                conn.execute("INSERT INTO take_shots (take_id, shot_id, ord, t_in, t_out) VALUES (?,?,?,?,?)",
                             (tid, w["shot_id"], i, w["t_in"], w["t_out"]))
            created.append(tid)
        db.log_event(conn, seq["clip_slug"], "shoot",
                     f"Séquence {seq['num']} « {seq['name']} » : {len(created)} prise(s) accordée(s), {total:.2f} $ ({o['label']})")
    return {"lot": lot, "takes": len(created), "take_ids": created, "total_usd": total}


def _content_key(seq_id: int, plan: dict, t: dict) -> str:
    return tournage.idem_key(seq_id, plan["offer"], t["mode"], t["resolution"], t["duration_s"],
                             [(w["shot_id"], w["t_in"], w["t_out"]) for w in t["shots"]],
                             t["prompt"]["text"], [r["path"] for r in (t.get("refs") or [])])


# --- worker -----------------------------------------------------------------------------

def _model_cfg(offer_key: str) -> dict:
    return {**load_models()["models"][offer_key], "key": offer_key}


def submit_queued(conn: sqlite3.Connection) -> int:
    n = 0
    for t in db.rows(conn.execute("SELECT * FROM takes WHERE status='queued' ORDER BY id").fetchall()):
        conn.execute("UPDATE takes SET status='submitting', attempts=attempts+1, updated_at=? WHERE id=? AND status='queued'",
                     (db.now(), t["id"]))
        p = json.loads(t["prompt"])
        refs = json.loads(t["refs"] or "[]")
        payload: dict[str, Any] = {"prompt": p["text"], "negative_prompt": p.get("negative"),
                                   "duration": int(t["duration_s"]), "resolution": t["resolution"],
                                   "aspect_ratio": _aspect(conn, t["clip_slug"])}
        try:
            if t["mode"] == "references":
                payload["references"] = [_data_uri(r) for r in refs]
            sub = providers.submit(_model_cfg(t["offer_key"]), payload, kind="video",
                                   label=f"prise {t['id']}", seconds=t["duration_s"])
        except (providers.ProviderError, ShootError) as exc:
            _refused_or_failed(conn, t, str(exc), at_input=True)
            continue
        conn.execute("UPDATE takes SET status='running', provider=?, request_id=?, status_url=?, response_url=?, "
                     "updated_at=? WHERE id=?", (sub["provider"], sub.get("request_id"), sub.get("status_url"),
                                                 sub.get("response_url"), db.now(), t["id"]))
        n += 1
    return n


def _aspect(conn: sqlite3.Connection, slug: str) -> str:
    r = conn.execute("SELECT aspect_ratio FROM clips WHERE slug=?", (slug,)).fetchone()
    return r["aspect_ratio"] if r else "16:9"


# Motifs précis d'un refus de modération (Vertex : Responsible AI, codes de support, filtre de sécurité).
# Mots entiers seulement : « constraint » ou « train » ne sont pas des refus.
_REFUSAL_RE = re.compile(
    r"modération|usage guidelines|\bfiltered\b|\bsupport codes?\b|\b(?:15236754|58061214|17301594|29310472|42876398|"
    r"64151117|89371032|49114662|72817394|90789179|35561574|35561575|63429089|43188360|78610348|"
    r"61493863|56562880|32635315)\b|responsible\s+ai|\brai\b|\bsafety\b",
    re.IGNORECASE)


def _is_refusal(msg: str) -> bool:
    return bool(_REFUSAL_RE.search(msg or ""))


MAX_REF_FALLBACKS = 3     # replis de référence par prise (anti-boucle, R-H7)


def _fallbacks_done(conn: sqlite3.Connection, take_id: int) -> int:
    return conn.execute("SELECT COUNT(*) FROM changes WHERE table_name='takes' AND row_id=? AND field='repli_reference'",
                        (str(take_id),)).fetchone()[0]


def _input_refusal(conn: sqlite3.Connection, t: dict, o: dict, refs: list[str], msg: str) -> None:
    """R-H7 : le fournisseur refuse une image de référence à l'entrée, sans rien facturer. La référence suspecte (la moins
    prioritaire parmi celles qu'il n'a jamais acceptées) est marquée refusée pour lui, et la même prise, déjà accordée,
    repart avec la référence suivante par priorité. Aucune nouvelle dépense : c'est la même prise, au même montant.
    Une image d'inspiration ne part jamais. Plus aucune référence utilisable, ou trop de replis : la prise est bloquée."""
    provider = t.get("provider") or o["provider"]
    sent = [r for r in refs if "/inspiration/" not in r]
    untested = [r for r in sent if tournage.ref_status(conn, r, provider) not in ("accepted",)]
    suspect = (untested or sent or [None])[-1]
    if suspect is not None:
        tournage.set_ref_status(conn, suspect, provider, "refused_in", f"refusée à l'entrée, prise {t['id']}")
    left = [r for r in sent if r != suspect]
    nxt: str | None = None
    if suspect is not None and _fallbacks_done(conn, t["id"]) < MAX_REF_FALLBACKS and t.get("sequence_id"):
        try:
            seq = tournage.seq_row(conn, t["sequence_id"])
            ids = {r[0] for r in conn.execute("SELECT shot_id FROM take_shots WHERE take_id=?", (t["id"],))}
            shots = [x for x in tournage.seq_shots(conn, t["sequence_id"]) if x["id"] in ids]
            cands = tournage.ref_candidates(conn, seq, shots, provider)
        except Exception:      # noqa: BLE001 - sans candidates, on retombe sur les références restantes
            cands = []
        nxt = next((c["path"] for c in cands if c["path"] not in sent and "/inspiration/" not in c["path"]
                    and c["status"] not in ("refused_in", "refused_out")), None)
    new_refs = left + ([nxt] if nxt else [])
    if suspect is not None and new_refs and _fallbacks_done(conn, t["id"]) < MAX_REF_FALLBACKS:
        with db.tx(conn):
            conn.execute("INSERT INTO changes (table_name, row_id, field, old, new, author, reason, created_at) "
                         "VALUES ('takes', ?, 'repli_reference', ?, ?, ?, ?, ?)",
                         (str(t["id"]), suspect, nxt, db.actor(), "référence refusée à l'entrée", db.now()))
            conn.execute("UPDATE takes SET status='queued', refs=?, error=NULL, request_id=NULL, status_url=NULL, "
                         "response_url=NULL, cost_usd=0, updated_at=? WHERE id=?",
                         (json.dumps(new_refs), db.now(), t["id"]))
        db.log_event(conn, t["clip_slug"], "shoot",
                     f"Prise {t['id']} : {o['provider_label']} refuse une image de référence, la prise repart sans elle "
                     "(rien n'est facturé, même montant accordé).")
        return
    if suspect is None:
        why = f"{o['provider_label']} refuse l'image envoyée avec cette prise. Rien n'est facturé. Remplace-la dans le plan de tournage, puis relance."
    elif _fallbacks_done(conn, t["id"]) >= MAX_REF_FALLBACKS:
        why = (f"{o['provider_label']} a refusé les images de référence {MAX_REF_FALLBACKS + 1} fois de suite. Rien n'est "
               "facturé. Dans le plan de tournage, remplace les références ou tourne ce plan sans elles, puis relance.")
    else:
        why = (f"{o['provider_label']} refuse les images de référence de cette prise et il n'en reste aucune d'utilisable. "
               "Rien n'est facturé. Ajoute ou remplace une référence dans le plan de tournage, puis relance.")
    conn.execute("UPDATE takes SET status='blocked', cost_usd=0, error=?, updated_at=? WHERE id=?", (why, db.now(), t["id"]))
    _notify(conn, t, "refusée à l'entrée, plus aucune référence utilisable, rien n'est facturé")


def _refused_or_failed(conn: sqlite3.Connection, t: dict, msg: str, at_input: bool = False) -> None:
    o = cat.offer(t["offer_key"])
    refusal = _is_refusal(msg)
    if refusal and not o["refusals_billed"]:
        refs = json.loads(t["refs"] or "[]")
        if at_input or "input image" in msg.lower():
            _input_refusal(conn, t, o, refs, msg)
            return
        if t["retries"] < MAX_FREE_RETRIES:
            # vidéo filtrée en sortie, non facturée : relance automatique, au plus deux fois
            conn.execute("UPDATE takes SET status='queued', retries=retries+1, request_id=NULL, status_url=NULL, "
                         "response_url=NULL, error=?, updated_at=? WHERE id=?", (msg[:500], db.now(), t["id"]))
            return
        conn.execute("UPDATE takes SET status='blocked', cost_usd=0, error=?, updated_at=? WHERE id=?",
                     (f"Vidéo filtrée par {o['provider_label']} trois fois de suite, sans frais. Change une référence "
                      "ou le texte de l'action, puis relance.", db.now(), t["id"]))
        _notify(conn, t, "filtrée trois fois, sans frais : à revoir")
        return
    conn.execute("UPDATE takes SET status='failed', error=?, updated_at=? WHERE id=?", (msg[:1000], db.now(), t["id"]))
    _notify(conn, t, f"en échec : {msg[:160]}")


def _notify(conn: sqlite3.Connection, t: dict, what: str) -> None:
    notify.send_once(conn, f"take:{t['id']}:{t['status']}:{t['retries']}",
                     f"🎬 Prise {t['id']} ({t['clip_slug']}) {what}.\n"
                     + notify.regie_link(f"#/clip/{t['clip_slug']}/tournage/d/{t['sequence_id']}"))


def poll_running(conn: sqlite3.Connection) -> int:
    """Suit les prises chez le fournisseur. Sans prise en cours, aucune requête sortante (R-T2)."""
    done = 0
    for t in db.rows(conn.execute("SELECT * FROM takes WHERE status='running' ORDER BY id").fetchall()):
        if db.age_seconds(t["updated_at"]) > RUNNING_MAX_S:
            msg = (f"Pas de réponse du fournisseur depuis {RUNNING_MAX_S // 60} minutes. La prise est peut-être partie "
                   "et facturée : l'état est vérifié gratuitement avant tout nouvel envoi.")
            conn.execute("UPDATE takes SET status='check', error=?, updated_at=? WHERE id=?", (msg, db.now(), t["id"]))
            _notify(conn, {**t, "status": "check"}, "sans réponse du fournisseur depuis 30 minutes : à vérifier")
            continue
        job = {"provider": t["provider"], "request_id": t["request_id"], "status_url": t["status_url"],
               "response_url": t["response_url"]}
        try:
            st = providers.status(job)
            if st in ("IN_QUEUE", "IN_PROGRESS"):
                continue
            try:
                res = providers.result(job)
            except providers.ProviderError as exc:
                _refused_or_failed(conn, t, str(exc))
                done += 1
                continue
            url = routing.extract_output(res, _model_cfg(t["offer_key"]).get("output", "video.url"))
            dest = production.studio() / "clips" / t["clip_slug"] / "prises" / f"prise-{t['id']:04d}.mp4"
            providers.download(url, dest, t["provider"])
            conn.execute("UPDATE takes SET status='done', path=?, cost_usd=est_usd, error=NULL, updated_at=? WHERE id=?",
                         (production.rel(dest), db.now(), t["id"]))
            _after_done(conn, t)
            _place_cuts(conn, t["id"])
            done += 1
        except Exception as exc:   # réseau : on réessaie au tour suivant
            # updated_at reste celui du départ : il mesure le délai sans réponse
            conn.execute("UPDATE takes SET error=? WHERE id=?", (f"suivi : {exc}"[:500], t["id"]))
    return done


def _place_cuts(conn: sqlite3.Connection, take_id: int) -> None:
    """R-H14 : les fenêtres d'une prise multi-plans se placent sur ses coupes réelles, sans rien demander à Michael
    quand l'écart reste dans la tolérance. Un échec de mesure ne bloque jamais l'arrivée de la prise."""
    from . import derush
    try:
        derush.place_windows(conn, take_id)
    except Exception as exc:
        conn.execute("UPDATE takes SET error=? WHERE id=?", (f"coupes non mesurées : {exc}"[:300], take_id))


def _after_done(conn: sqlite3.Connection, t: dict) -> None:
    """Références acceptées ; notification groupée quand toutes les prises du lot sont rentrées (R-D5)."""
    for r in json.loads(t["refs"] or "[]"):
        tournage.set_ref_status(conn, r, t["provider"], "accepted", f"prise {t['id']}")
    left = conn.execute("SELECT COUNT(*) FROM takes WHERE lot_id=? AND status IN ('queued','submitting','running')",
                        (t["lot_id"],)).fetchone()[0]
    if not left:
        n = conn.execute("SELECT COUNT(*) FROM takes WHERE lot_id=? AND status='done'", (t["lot_id"],)).fetchone()[0]
        conn.execute("UPDATE shoot_lots SET status='done' WHERE id=?", (t["lot_id"],))
        notify.send_once(conn, f"lot-done:{t['lot_id']}",
                         f"🎬 {n} prise(s) prête(s) à dérusher ({t['clip_slug']}).\n"
                         + notify.regie_link(f"#/clip/{t['clip_slug']}/tournage/d/{t['sequence_id']}"))


def mark_interrupted(conn: sqlite3.Connection) -> None:
    """Au démarrage du worker : un envoi interrompu n'est jamais renvoyé d'office (R-T5, D22)."""
    conn.execute("UPDATE takes SET status='check', error=?, updated_at=? WHERE status='submitting'",
                 ("Envoi interrompu (redémarrage) : la prise est peut-être partie. Vérifie avant de relancer.", db.now()))


def _usd(x: float) -> str:
    return f"{x:.2f}".replace(".", ",") + " $"


def relaunch(conn: sqlite3.Connection, take_id: int, accepted_usd: float | None = None) -> dict:
    """Michael relance une prise bloquée, à vérifier ou en échec.

    - « blocked » : refus non facturé, la relance ne coûte rien.
    - « check » : d'abord une vérification gratuite de l'état chez le fournisseur ; si la prise existe là-bas,
      son suivi reprend sans nouvel envoi. Sinon c'est un nouvel envoi qui peut coûter.
    - « failed », ou « check » sans trace chez le fournisseur : exige accepted_usd >= coût estimé
      (même contrat que shoot), sinon ShootError avec le montant à accorder.
    """
    t = db.row(conn.execute("SELECT * FROM takes WHERE id=?", (take_id,)).fetchone())
    if not t or t["status"] not in ("blocked", "check", "failed"):
        raise ShootError("Cette prise n'est pas à relancer.")
    if t["status"] == "check" and (t.get("request_id") or t.get("status_url")):
        job = {"provider": t["provider"], "request_id": t["request_id"], "status_url": t["status_url"],
               "response_url": t["response_url"]}
        try:
            providers.status(job)
        except Exception:
            pass   # état inconnu : nouvel envoi, avec accord
        else:
            conn.execute("UPDATE takes SET status='running', error=NULL, updated_at=? WHERE id=?", (db.now(), take_id))
            return {"ok": True, "verified": True, "resumed": True,
                    "message": "La prise existe chez le fournisseur : son suivi reprend, rien n'est renvoyé."}
    if t["status"] in ("check", "failed"):
        est = round(float(t["est_usd"] or 0), 2)
        if accepted_usd is None or est > float(accepted_usd) + 0.005:
            raise ShootError(f"Cette relance peut être facturée : accorde {_usd(est)} pour la lancer (prise {take_id}).")
    conn.execute("UPDATE takes SET status='queued', retries=0, error=NULL, updated_at=? WHERE id=?", (db.now(), take_id))
    return {"ok": True, "verified": False, "resumed": False, "est_usd": float(t["est_usd"] or 0)}


def tick(conn: sqlite3.Connection) -> dict:
    return {"takes_sent": submit_queued(conn), "takes_back": poll_running(conn)}


def spent(conn: sqlite3.Connection, slug: str | None = None) -> dict:
    q = "SELECT COALESCE(SUM(cost_usd),0), COALESCE(SUM(CASE WHEN status IN ('queued','submitting','running') THEN est_usd END),0) FROM takes"
    r = conn.execute(q + (" WHERE clip_slug=?" if slug else ""), ((slug,) if slug else ())).fetchone()
    return {"spent_usd": round(r[0], 2), "engaged_usd": round(r[1], 2)}
