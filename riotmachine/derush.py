"""Dérushage plan par plan (PRODUCTION-PLANS-v3 §13 D-E, R-H13) et état v3 d'un plan (§12).

Michael juge chaque plan dans sa prise : garder, refaire avec un motif, régler la
fenêtre (début dans la prise, vitesse 0,9 à 1,1). Rien ici ne dépense : refaire
remet le plan dans le prochain plan de tournage, qui affiche son coût.
"""

from __future__ import annotations

import json
import re
import sqlite3
import subprocess
from pathlib import Path
from typing import Any

from . import db, tournage

SPEED_MIN, SPEED_MAX = 0.9, 1.1

# Motifs de « Refaire » et suite proposée (§13 E)
MOTIVES: dict[str, dict[str, str]] = {
    "visage": {"label": "Visage", "next": "Change la référence de visage dans le plan de tournage ; si ça ne suffit pas, "
               "passe sur une offre mieux notée en jeu."},
    "tenue": {"label": "Tenue ou objet faux", "next": "Vérifie la tenue du plan et les références envoyées ; ajoute la "
              "référence de l'objet."},
    "parasite": {"label": "Objet parasite", "next": "Retire le mot qui l'appelle dans l'action (mots pièges signalés) ; "
                 "il passe aussi dans « à éviter »."},
    "action": {"label": "Action, jeu", "next": "Réécris l'action du plan dans le plan de tournage (ou demande au "
               "prompteur), puis retourne-le."},
    "debut_fin": {"label": "Début ou fin du plan", "next": "Précise le début et la fin dans l'action ; le mode première "
                  "et dernière image viendra après le clip zéro."},
    "mains": {"label": "Mains, déformation", "next": "Relance telle quelle ; si ça recommence, passe sur l'offre au-dessus."},
    "raccord": {"label": "Raccord avec les voisins", "next": "Regroupe le plan avec son voisin dans une même prise "
                "(même axe), ou rapproche leurs actions."},
    "rythme": {"label": "Rythme, durée", "next": "Règle la fenêtre et la vitesse ici, sans rien dépenser ; sinon "
               "retouche le découpage."},
    "autre": {"label": "Autre", "next": "Ta remarque reste sur le plan ; corrige l'action ou les références avant de retourner."},
}

STATE_LABEL = {"a_preparer": "à préparer", "pret": "prêt", "en_tournage": "en tournage", "a_derusher": "à dérusher",
               "garde": "gardé", "a_refaire": "à refaire", "bloque": "bloqué"}


def _pairs(conn: sqlite3.Connection, shot_id: int) -> list[dict]:
    return db.rows(conn.execute(
        "SELECT ts.*, t.status AS take_status, t.path, t.offer_key, t.duration_s, t.form, t.error, t.cost_usd, "
        "t.est_usd, t.created_at AS take_created, t.mode, t.resolution FROM take_shots ts JOIN takes t ON t.id=ts.take_id "
        "WHERE ts.shot_id=? ORDER BY t.id DESC", (shot_id,)).fetchall())


def shot_state(conn: sqlite3.Connection, shot: dict, pairs: list[dict] | None = None) -> str:
    pairs = _pairs(conn, shot["id"]) if pairs is None else pairs
    if any(p["kept"] for p in pairs):
        return "garde"
    if any(p["take_status"] in ("queued", "submitting", "running") for p in pairs):
        return "en_tournage"
    if any(p["take_status"] == "done" and not p["verdict"] for p in pairs):
        return "a_derusher"
    if pairs and pairs[0]["take_status"] in ("blocked", "failed", "check"):
        return "bloque"
    if pairs and all(p["verdict"] == "redo" or p["take_status"] != "done" for p in pairs):
        return "a_refaire"
    return "pret" if shot.get("shootable") else "a_preparer"


def needs_take(conn: sqlite3.Connection, shot: dict) -> bool:
    """Le plan entre dans le prochain plan de tournage : jamais tourné, ou à refaire, ou bloqué."""
    return shot_state(conn, shot) in ("pret", "a_refaire", "bloque")


def _usd(x: float) -> str:
    return f"{x:.2f}".replace(".", ",") + " $"


def redo_suggestions(conn: sqlite3.Connection, shot_id: int, offer_key: str | None = None,
                     motive: str | None = None) -> list[dict]:
    """Suites concrètes de « Refaire », chiffrées : ce que coûterait de retourner ce plan seul.

    Chaque suite : {key, label, usd, offer, kind}. `kind` : same_offer | other_offer | window. Rien n'est lancé :
    Michael accorde le montant dans le plan de tournage. Aucune consigne adressée à Michael.
    """
    from . import catalogue as cat
    from . import planner
    shot = db.get_shot(conn, shot_id)
    slug = shot["clip_slug"]
    quality = tournage._quality(conn, slug)
    seq = tournage.seq_row(conn, shot["sequence_id"]) if shot.get("sequence_id") else {"options": {}, "profile": None}
    opts = {k: v for k, v in (seq.get("options") or {}).items() if k in ("mode", "start_image")}
    offers = cat.offers()
    reserves = cat.reserves(conn)
    by = {o["key"]: o for o in offers}
    out: list[dict] = []
    plans = {o["key"]: planner.plan_sequence([shot], o, quality=quality, options=opts, reserves=reserves)
             for o in offers}
    if offer_key in plans and plans[offer_key].get("usable") and not plans[offer_key]["blocking"]:
        p = plans[offer_key]
        out.append({"key": "same_offer", "kind": "same_offer", "offer": offer_key, "usd": p["total_usd"],
                    "label": f"Retourner ce plan avec la même offre : {_usd(p['total_usd'])}",
                    "funding_label": p.get("funding_label")})
    cur_note = cat.profile_note(by[offer_key], plans[offer_key]["profile"]) if offer_key in by else "unknown"
    rank_note = {"ok": 0, "weak": 1, "unknown": 2, "no": 3}
    pool = [p for k, p in plans.items() if k != offer_key and p.get("usable") and not p["blocking"]
            and rank_note.get(cat.profile_note(by[k], p["profile"]), 2) <= min(rank_note.get(cur_note, 2), 1)]
    if pool:
        best = min(pool, key=lambda p: (rank_note.get(cat.profile_note(by[p["offer"]], p["profile"]), 2),
                                        planner.cash_usd(p), p["total_usd"], p["offer"]))
        better = rank_note.get(cat.profile_note(by[best["offer"]], best["profile"]), 2) < rank_note.get(cur_note, 2)
        out.append({"key": "other_offer", "kind": "other_offer", "offer": best["offer"], "usd": best["total_usd"],
                    "label": (f"Retourner ce plan avec {best['offer_label']}"
                              f"{', mieux notée pour ce plan' if better else ''} : {_usd(best['total_usd'])}"),
                    "funding_label": best.get("funding_label")})
    if motive in ("rythme", "debut_fin"):
        out.append({"key": "window", "kind": "window", "offer": None, "usd": 0.0,
                    "label": "Régler le début et la vitesse dans la prise : gratuit"})
    return out


def view(conn: sqlite3.Connection, seq_id: int) -> dict[str, Any]:
    seq = tournage.seq_row(conn, seq_id)
    shots = [s for s in tournage.seq_shots(conn, seq_id) if s["shootable"]]
    clip = db.get_clip(conn, seq["clip_slug"])
    out = []
    for s in shots:
        pairs = _pairs(conn, s["id"])
        st = shot_state(conn, s, pairs)
        d = round(float(s["t_end"]) - float(s["t_start"]), 3)
        again = []
        if st == "a_refaire":
            last = next((p for p in pairs if p["verdict"] == "redo"), pairs[0] if pairs else None)
            again = redo_suggestions(conn, s["id"], last["offer_key"] if last else None,
                                     last["motive"] if last else None)
        out.append({"id": s["id"], "num": s["num"], "t_start": s["t_start"], "t_end": s["t_end"], "duration": d,
                    "redo_options": again,
                    "words": s.get("script") or s["description"], "state": st, "state_label": STATE_LABEL[st],
                    "takes": [{"take_id": p["take_id"], "status": p["take_status"], "path": p["path"],
                               "t_in": p["t_in"], "t_out": p["t_out"], "speed": p["speed"], "kept": bool(p["kept"]),
                               "verdict": p["verdict"], "motive": p["motive"], "note": p["note"],
                               "take_duration": p["duration_s"], "form": p["form"], "offer": p["offer_key"],
                               "cost_usd": p["cost_usd"] if p["cost_usd"] is not None else p["est_usd"],
                               "error": p["error"]} for p in pairs]})
    reports: dict[int, list] = {}
    for sh in out:
        for tk in sh["takes"]:
            if tk["take_id"] not in reports:
                reports[tk["take_id"]] = (cut_report(conn, tk["take_id"]) or {}).get("alerts", [])
            tk["cut_alerts"] = [a for a in reports[tk["take_id"]] if a["shot_id"] == sh["id"]]
    zs = [z for z in tournage.zones(conn, seq["clip_slug"]) if seq_id in z["sequence_ids"]]
    return {"sequence": seq, "shots": out, "zones": zs, "song_path": clip.get("song_path"),
            "motives": [{"key": k, **v} for k, v in MOTIVES.items()], "motive_optional": True,
            "motive_default": "autre"}


def _pair(conn: sqlite3.Connection, take_id: int, shot_id: int) -> dict:
    p = db.row(conn.execute("SELECT ts.*, t.duration_s, t.status AS take_status FROM take_shots ts JOIN takes t "
                            "ON t.id=ts.take_id WHERE ts.take_id=? AND ts.shot_id=?", (take_id, shot_id)).fetchone())
    if not p:
        raise tournage.TournageError("Ce plan n'est pas dans cette prise.")
    return p


def _log(conn: sqlite3.Connection, shot_id: int, field: str, old: Any, new: Any, reason: str) -> None:
    conn.execute("INSERT INTO changes (table_name, row_id, field, old, new, author, reason, created_at) "
                 "VALUES ('take_shots', ?, ?, ?, ?, ?, ?, ?)",
                 (str(shot_id), field, None if old is None else str(old), None if new is None else str(new),
                  db.actor(), reason, db.now()))


def set_window(conn: sqlite3.Connection, take_id: int, shot_id: int, t_in: float, speed: float = 1.0) -> dict:
    """Déplace la fenêtre du plan dans sa prise, ajuste la vitesse (gratuit, §14)."""
    p = _pair(conn, take_id, shot_id)
    speed = round(float(speed), 3)
    if not SPEED_MIN - 1e-6 <= speed <= SPEED_MAX + 1e-6:
        raise tournage.TournageError("La vitesse reste entre 0,9 et 1,1.")
    s = db.get_shot(conn, shot_id)
    need = (float(s["t_end"]) - float(s["t_start"])) * speed
    t_in = max(0.0, round(float(t_in), 2))
    if t_in + need > float(p["duration_s"]) + 0.01:
        raise tournage.TournageError(f"La fenêtre dépasse la fin de la prise ({p['duration_s']:.1f} s) : "
                                     f"recule le début ou accélère.")
    with db.tx(conn):
        conn.execute("UPDATE take_shots SET t_in=?, t_out=?, speed=? WHERE take_id=? AND shot_id=?",
                     (t_in, round(t_in + need, 2), speed, take_id, shot_id))
        _log(conn, shot_id, f"fenetre:{take_id}", f"{p['t_in']}@{p['speed']}", f"{t_in}@{speed}", "fenêtre réglée")
    return {"t_in": t_in, "t_out": round(t_in + need, 2), "speed": speed}


# --- coupes d'une prise multi-plans (R-H14, PRODUCTION-PLANS §8) --------------------------------

CUT_TOLERANCE_S = 0.3     # au-delà, la coupe réelle est signalée
SCENE_THRESHOLD = 0.3


def detect_cuts(path: str | Path, threshold: float = SCENE_THRESHOLD) -> list[float]:
    """Instants (s) des changements de plan détectés par ffmpeg (scene detection). Aucun modèle, aucun fournisseur."""
    r = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-i", str(path), "-an",
                        "-vf", f"select='gt(scene,{threshold})',showinfo", "-f", "null", "-"],
                       capture_output=True, text=True, timeout=300)
    if r.returncode != 0:
        raise RuntimeError(f"ffmpeg : {r.stderr.strip()[-200:]}")
    return sorted(round(float(m), 3) for m in re.findall(r"pts_time:([0-9.]+)", r.stderr))


def _speed_for(span: float, dur: float) -> float | None:
    """Vitesse (0,9 à 1,1) qui fait tenir la durée voulue dans l'espace entre deux coupes, sinon None."""
    if dur <= 0:
        return None
    sp = round(span / dur, 3)
    return sp if SPEED_MIN - 1e-6 <= sp <= SPEED_MAX + 1e-6 else None


def _fr(x: float) -> str:
    return f"{x:.1f}".replace(".", ",")


def production_path(rel: str) -> Path:
    from . import production
    return production.absp(rel)


def place_windows(conn: sqlite3.Connection, take_id: int, cuts: list[float] | None = None) -> dict:
    """Place la fenêtre de chaque plan d'une prise multi-plans sur les coupes réelles de la vidéo.

    Écart de 0,3 s ou moins : la fenêtre est posée seule, rien n'est demandé. Au-delà : le plan est signalé avec deux
    issues (ajuster la vitesse si elle reste entre 0,9 et 1,1, ou refaire). Une fenêtre déjà jugée par Michael ne bouge pas.
    """
    t = db.row(conn.execute("SELECT * FROM takes WHERE id=?", (take_id,)).fetchone())
    pairs = db.rows(conn.execute("SELECT ts.*, s.t_start, s.t_end FROM take_shots ts JOIN shots s ON s.id=ts.shot_id "
                                 "WHERE ts.take_id=? ORDER BY ts.ord", (take_id,)).fetchall())
    if not t or len(pairs) < 2 or t["status"] != "done":
        return {"status": "seul", "alerts": [], "windows": []}
    if any(p["verdict"] for p in pairs):
        return {"status": "juge", "alerts": [], "windows": []}
    if cuts is None:
        try:
            cuts = detect_cuts(production_path(t["path"]))
        except Exception as exc:    # fichier absent ou illisible : les fenêtres prévues restent, rien ne casse
            return {"status": "non_mesure", "error": str(exc)[:200], "alerts": [], "windows": []}
    dur_take = float(t["duration_s"] or 0)
    planned = [float(p["t_in"]) for p in pairs[1:]]
    avail = sorted(cuts)
    found: list[float | None] = []
    for pl in planned:
        near = [c for c in avail if abs(c - pl) <= 1.5]
        c = min(near, key=lambda x: abs(x - pl)) if near else None
        if c is not None:
            avail.remove(c)
        found.append(c)
    starts = [float(pairs[0]["t_in"])] + [f if f is not None else pl for f, pl in zip(found, planned)]
    ends = starts[1:] + [dur_take]
    windows, alerts = [], []
    with db.tx(conn):
        for i, p in enumerate(pairs):
            want = round(float(p["t_end"]) - float(p["t_start"]), 3)
            span = round(ends[i] - starts[i], 3)
            gap = None if i == 0 or found[i - 1] is None else round(abs(found[i - 1] - planned[i - 1]), 3)
            speed, t_in = 1.0, round(starts[i], 2)
            out = round(t_in + want, 2)
            if i > 0 and found[i - 1] is None:
                alerts.append({"shot_id": p["shot_id"], "kind": "coupe_absente",
                               "text": "Aucune coupe trouvée près du moment prévu : la fenêtre prévue est gardée."})
            elif gap is not None and gap > CUT_TOLERANCE_S:
                sp = _speed_for(span, want)
                sp_txt = f"{sp:.2f}".replace(".", ",") if sp else ""
                alerts.append({"shot_id": p["shot_id"], "kind": "ecart", "gap_s": gap, "speed": sp,
                               "text": (f"La coupe est tombée à {_fr(starts[i])} s au lieu de {_fr(planned[i - 1])} s "
                                        f"(écart de {_fr(gap)} s). "
                                        + (f"Régler la vitesse à {sp_txt} fait tenir le plan, ou refaire." if sp
                                           else "La vitesse ne rattrape pas l'écart : refaire le plan.")),
                               "choices": ["vitesse", "refaire"] if sp else ["refaire"]})
            if want > span + 0.01 and span > 0:
                sp = _speed_for(span, want)
                if sp:
                    speed = sp
                out = round(t_in + (span if not sp else want * sp), 2)
            windows.append({"shot_id": p["shot_id"], "t_in": t_in, "t_out": out, "speed": speed, "gap_s": gap})
            conn.execute("UPDATE take_shots SET t_in=?, t_out=?, speed=? WHERE take_id=? AND shot_id=?",
                         (t_in, out, speed, take_id, p["shot_id"]))
            if (t_in, out) != (round(float(p["t_in"]), 2), round(float(p["t_out"]), 2)):
                _log(conn, p["shot_id"], f"fenetre:{take_id}", f"{p['t_in']}-{p['t_out']}", f"{t_in}-{out}",
                     "fenêtre placée sur la coupe détectée")
        res = {"status": "place", "cuts": cuts, "windows": windows, "alerts": alerts}
        conn.execute("INSERT INTO changes (table_name, row_id, field, old, new, author, reason, created_at) "
                     "VALUES ('takes', ?, 'coupes', NULL, ?, ?, 'coupes détectées', ?)",
                     (str(take_id), json.dumps(res, ensure_ascii=False), db.actor(), db.now()))
    return res


def cut_report(conn: sqlite3.Connection, take_id: int) -> dict | None:
    """Dernier relevé des coupes d'une prise (fenêtres placées, écarts signalés)."""
    r = conn.execute("SELECT new FROM changes WHERE table_name='takes' AND row_id=? AND field='coupes' "
                     "ORDER BY id DESC LIMIT 1", (str(take_id),)).fetchone()
    return json.loads(r["new"]) if r else None


def abandon(conn: sqlite3.Connection, shot_id: int, note: str = "") -> dict:
    """Michael abandonne un plan depuis le dérushage (« Impossible à tourner »). Les voisins ne bougent pas ; la zone
    laissée devient « à résoudre » et bloque seulement le tournage de ses plans voisins (R-H25)."""
    r = tournage.abandon_shot(conn, shot_id, note)
    r["zone_text"] = r["zones"][0]["text"] if r["zones"] else ""
    return r


def keep(conn: sqlite3.Connection, take_id: int, shot_id: int) -> dict:
    p = _pair(conn, take_id, shot_id)
    if p["take_status"] != "done":
        raise tournage.TournageError("Cette prise n'est pas encore rentrée.")
    with db.tx(conn):
        conn.execute("UPDATE take_shots SET kept=0 WHERE shot_id=? AND take_id!=?", (shot_id, take_id))
        conn.execute("UPDATE take_shots SET kept=1, verdict='keep', decided_at=? WHERE take_id=? AND shot_id=?",
                     (db.now(), take_id, shot_id))
        _log(conn, shot_id, "garde", None, take_id, "plan gardé")
    return {"ok": True}


def redo(conn: sqlite3.Connection, take_id: int, shot_id: int, motive: str | None = None, note: str = "") -> dict:
    """Marque le plan à refaire. Le motif est facultatif (« autre » par défaut) : une note libre suffit.
    Renvoie des suites chiffrées (`suggestions`) ; `next` garde le texte du motif pour l'ancien écran."""
    if not motive or motive not in MOTIVES:
        motive = "autre"
    p = _pair(conn, take_id, shot_id)
    offer = conn.execute("SELECT offer_key FROM takes WHERE id=?", (take_id,)).fetchone()
    with db.tx(conn):
        conn.execute("UPDATE take_shots SET kept=0, verdict='redo', motive=?, note=?, decided_at=? "
                     "WHERE take_id=? AND shot_id=?", (motive, (note or "").strip() or None, db.now(), take_id, shot_id))
        _log(conn, shot_id, "refaire", None, f"{motive}: {note}", "plan à refaire")
        if (note or "").strip():
            db.add_note(conn, shot_id, "michael", f"Dérushage, {MOTIVES[motive]['label']} : {note.strip()}")
    sugg = redo_suggestions(conn, shot_id, offer["offer_key"] if offer else None, motive)
    return {"ok": True, "next": sugg[0]["label"] if sugg else MOTIVES[motive]["next"], "suggestions": sugg,
            "hint": MOTIVES[motive]["next"],
            "next_label": sugg[0]["label"] if sugg else MOTIVES[motive]["next"]}


def kept_segments(conn: sqlite3.Connection, slug: str, block_nums: list[int] | None = None) -> list[dict]:
    """Les plans du clip (blocs validés, ou ceux demandés) dans l'ordre du morceau, avec leur prise gardée."""
    q = ("SELECT s.id, s.num, s.t_start, s.t_end, s.description, s.script, b.num AS block_num FROM shots s "
         "LEFT JOIN blocks b ON b.id=s.block_id WHERE s.clip_slug=? AND s.deleted_at IS NULL")
    params: list[Any] = [slug]
    if block_nums:
        q += f" AND b.num IN ({','.join('?' * len(block_nums))})"
        params += block_nums
    else:
        q += " AND b.validated=1"
    out = []
    for s in db.rows(conn.execute(q + " ORDER BY s.t_start", params).fetchall()):
        k = conn.execute("SELECT ts.*, t.path FROM take_shots ts JOIN takes t ON t.id=ts.take_id WHERE ts.shot_id=? "
                         "AND ts.kept=1 AND t.status='done'", (s["id"],)).fetchone()
        out.append({**s, "take_path": k["path"] if k else None, "t_in": k["t_in"] if k else None,
                    "speed": k["speed"] if k else 1.0, "take_id": k["take_id"] if k else None})
    return out
