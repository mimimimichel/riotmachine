"""Tournage v3 : séquences, références, prompt assemblé, plan de tournage, prises.

PRODUCTION-PLANS-v3 §4 à §13. Les calculs sont dans `planner` (pur) et
`catalogue` (configuration) ; ce module lit et écrit la base.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from typing import Any

from . import catalogue as cat
from . import db, planner, production

SHOT_ATTRS = {"jeu": ("aucun", "present", "porteur"), "composition": ("libre", "stricte"), "role_ab": ("A", "B")}
SEQ_FIELDS = {"name", "fiche", "profile", "offer_key", "options", "master_path"}


class TournageError(Exception):
    pass


# --- lecture ------------------------------------------------------------------------

def _json(v: Any, default: Any) -> Any:
    if v is None or v == "":
        return default
    if isinstance(v, (dict, list)):
        return v
    try:
        return json.loads(v)
    except (TypeError, json.JSONDecodeError):
        return default


def seq_row(conn: sqlite3.Connection, seq_id: int) -> dict:
    r = db.row(conn.execute("SELECT * FROM sequences WHERE id=?", (seq_id,)).fetchone())
    if not r:
        raise TournageError(f"Séquence {seq_id} inconnue")
    r["options"] = _json(r["options"], {})
    return r


def seq_shots(conn: sqlite3.Connection, seq_id: int) -> list[dict]:
    shots = db.rows(conn.execute(
        "SELECT s.*, b.num AS block_num, b.name AS block_name, COALESCE(b.validated,0) AS block_validated "
        "FROM shots s LEFT JOIN blocks b ON b.id=s.block_id WHERE s.sequence_id=? AND s.deleted_at IS NULL "
        "ORDER BY s.t_start", (seq_id,)).fetchall())
    seq = conn.execute("SELECT options FROM sequences WHERE id=?", (seq_id,)).fetchone()
    seq_looks = _json(seq["options"] if seq else None, {}).get("looks") or {}
    for s in shots:
        s["looks"] = _json(s.get("looks"), {})
        s["shootable"] = bool(s["block_validated"])
    apply_looks(conn, shots, seq_looks)
    return shots


# --- zones à résoudre et abandon d'un plan (R-H25, §14.1) ---------------------------------

ZONE_EPS = 0.05


def _sec(x: float) -> str:
    return f"{x:.1f}".replace(".", ",")


def abandon_shot(conn: sqlite3.Connection, shot_id: int, reason: str = "") -> dict:
    """Michael abandonne un plan (« Impossible à tourner »). Le plan sort du découpage, restaurable ; aucun
    voisin ne bouge. Le trou laissé devient une zone « à résoudre » qui bloque le tournage de ses plans voisins."""
    s = db.get_shot(conn, shot_id)
    if not s or s.get("deleted_at"):
        raise TournageError("Ce plan n'est plus dans le découpage.")
    with db.tx(conn):
        db.update(conn, "shots", shot_id, {"deleted_at": db.now()}, reason="plan abandonné")
        conn.execute("INSERT INTO changes (table_name, row_id, field, old, new, author, reason, created_at) "
                     "VALUES ('shots', ?, 'abandon', NULL, ?, ?, 'plan abandonné', ?)",
                     (str(shot_id), (reason or "").strip() or "abandonné", db.actor(), db.now()))
        db.add_note(conn, shot_id, "michael", f"Plan abandonné : {(reason or '').strip() or 'impossible à tourner'}")
    zs = [z for z in zones(conn, s["clip_slug"]) if shot_id in z["abandoned"]]
    return {"ok": True, "zones": zs}


def zones(conn: sqlite3.Connection, slug: str) -> list[dict]:
    """Zones à résoudre du clip : trou ou chevauchement entre plans d'un même bloc, ou plan abandonné non remplacé.
    Jamais corrigées d'office (§14.1). Les plans qui bordent la zone ne se tournent pas tant qu'elle reste ouverte."""
    live = db.rows(conn.execute(
        "SELECT s.id, s.num, s.t_start, s.t_end, s.block_id, s.sequence_id, COALESCE(b.num, 0) AS bnum FROM shots s "
        "LEFT JOIN blocks b ON b.id=s.block_id WHERE s.clip_slug=? AND s.deleted_at IS NULL "
        "ORDER BY COALESCE(b.num, 0), s.t_start, s.id", (slug,)).fetchall())
    gone = db.rows(conn.execute(
        "SELECT s.id, s.num, s.t_start, s.t_end, s.block_id, s.sequence_id, COALESCE(b.num, 0) AS bnum, "
        "(SELECT new FROM changes c WHERE c.table_name='shots' AND c.row_id=CAST(s.id AS TEXT) AND c.field='abandon' "
        "ORDER BY c.id DESC LIMIT 1) AS why FROM shots s LEFT JOIN blocks b ON b.id=s.block_id "
        "WHERE s.clip_slug=? AND s.deleted_at IS NOT NULL", (slug,)).fetchall())
    gone = [g for g in gone if g["why"] is not None]
    out: list[dict] = []
    by_block: dict[Any, list[dict]] = {}
    for s in live:
        by_block.setdefault(s["block_id"], []).append(s)
    for bid, lst in by_block.items():
        for a, b in zip(lst, lst[1:]):
            d = float(b["t_start"]) - float(a["t_end"])
            if abs(d) > ZONE_EPS:
                out.append({"kind": "trou" if d > 0 else "chevauchement",
                            "t_start": float(a["t_end"]) if d > 0 else float(b["t_start"]),
                            "t_end": float(b["t_start"]) if d > 0 else min(float(a["t_end"]), float(b["t_end"])),
                            "block_id": bid, "shots": [a["id"], b["id"]], "nums": [a["num"], b["num"]],
                            "sequence_ids": {a["sequence_id"], b["sequence_id"]}, "abandoned": [], "reasons": []})
    for g in gone:
        lo, hi = float(g["t_start"]), float(g["t_end"])
        cover = sorted((max(lo, float(s["t_start"])), min(hi, float(s["t_end"]))) for s in by_block.get(g["block_id"], [])
                       if float(s["t_start"]) < hi and float(s["t_end"]) > lo)
        free, cur = [], lo
        for a, b in cover:
            if a - cur > ZONE_EPS:
                free.append((cur, a))
            cur = max(cur, b)
        if hi - cur > ZONE_EPS:
            free.append((cur, hi))
        for a, b in free:
            z = next((z for z in out if z["kind"] == "trou" and z["block_id"] == g["block_id"]
                      and z["t_start"] < b and z["t_end"] > a), None)
            if z is None:
                nb = [s for s in by_block.get(g["block_id"], []) if abs(float(s["t_end"]) - a) < ZONE_EPS
                      or abs(float(s["t_start"]) - b) < ZONE_EPS]
                z = {"kind": "trou", "t_start": a, "t_end": b, "block_id": g["block_id"], "shots": [s["id"] for s in nb],
                     "nums": [s["num"] for s in nb], "sequence_ids": {s["sequence_id"] for s in nb}, "abandoned": [],
                     "reasons": []}
                out.append(z)
            z["abandoned"].append(g["id"])
            z["sequence_ids"].add(g["sequence_id"])
            why_g = (g["why"] or "").strip()
            z["reasons"].append(f"plan {g['num']} abandonné" + (f" : {why_g}" if why_g and why_g.lower() not in ("abandonné", "impossible à tourner") else ""))
    for z in out:
        z["sequence_ids"] = sorted(x for x in z["sequence_ids"] if x is not None)
        z["duration"] = round(z["t_end"] - z["t_start"], 3)
        nums = [str(n) for n in z["nums"]]
        who = (f"du plan {nums[0]}" if len(nums) == 1 else
               f"des plans {', '.join(nums[:-1])} et {nums[-1]}" if nums else "de ce passage")
        why = f" ({' ; '.join(z['reasons'])})" if z["reasons"] else ""
        z["text"] = (f"Zone à résoudre de {_sec(z['t_start'])} s à {_sec(z['t_end'])} s, "
                     f"{'trou' if z['kind'] == 'trou' else 'chevauchement'}{why}. "
                     f"Le tournage {who} attend ta décision : rallonge un voisin, ajoute un plan ou remets le plan abandonné.")
    out.sort(key=lambda z: z["t_start"])
    return out


def char_name(conn: sqlite3.Connection, slug: str) -> str:
    r = conn.execute("SELECT name FROM characters WHERE slug=?", (slug,)).fetchone()
    return (r["name"] if r and r["name"] else slug)


def char_looks(conn: sqlite3.Connection, slug: str) -> list[dict]:
    """Toutes les tenues d'un personnage du studio."""
    return [{"slug": r["slug"], "name": r["name"] or r["slug"]} for r in conn.execute(
        "SELECT slug, name FROM looks WHERE character_slug=? ORDER BY name, slug", (slug,))]


def apply_looks(conn: sqlite3.Connection, shots: list[dict], seq_looks: dict) -> None:
    """Tenue portée par chaque personnage dans chaque plan (`looks_eff`) et d'où elle vient (`looks_src`).

    Ordre : la tenue posée sur le plan ; sinon celle choisie pour la séquence ; sinon, si le personnage
    n'a qu'une seule tenue, celle-là (rien à choisir). Avec plusieurs tenues et aucun choix : aucune,
    et la séquence le signale.
    """
    cache: dict[str, list[dict]] = {}
    for s in shots:
        eff, src = {}, {}
        for ch in s.get("characters") or []:
            if ch not in cache:
                cache[ch] = char_looks(conn, ch)
            valid = {l["slug"] for l in cache[ch]}
            if s["looks"].get(ch) in valid:
                eff[ch], src[ch] = s["looks"][ch], "plan"
            elif seq_looks.get(ch) in valid:
                eff[ch], src[ch] = seq_looks[ch], "séquence"
            elif len(cache[ch]) == 1:
                eff[ch], src[ch] = cache[ch][0]["slug"], "seule tenue"
        s["looks_eff"], s["looks_src"] = eff, src


def _quality(conn: sqlite3.Connection, slug: str) -> str:
    r = conn.execute("SELECT quality FROM clips WHERE slug=?", (slug,)).fetchone()
    return (r["quality"] if r else None) or "brouillon"


def shot_taken(conn: sqlite3.Connection, shot_ids: list[int]) -> dict[int, str]:
    """Plans qui ont déjà une prise tournée (gardée ou à dérusher) -> offre de cette prise."""
    if not shot_ids:
        return {}
    marks = ",".join("?" * len(shot_ids))
    out = {}
    for r in conn.execute(f"SELECT ts.shot_id, t.offer_key FROM take_shots ts JOIN takes t ON t.id=ts.take_id "
                          f"WHERE ts.shot_id IN ({marks}) AND t.status='done' AND COALESCE(ts.verdict,'')!='redo' "
                          f"ORDER BY t.id", shot_ids):
        out[r["shot_id"]] = r["offer_key"]
    return out


# --- références (R-H7) -----------------------------------------------------------------

# La tenue passe juste après le visage : sans elle, le modèle habille le personnage au hasard (Michael, 15/11)
REF_PRIORITY = {"visage": 0, "tenue": 1, "maitresse": 2, "pied": 3, "objet": 4, "decor": 5, "autre": 6}
ASSET_LABEL = {"canon": "visage", "canon_body": "en pied", "details": "visage (détail)", "expressions": "expressions",
               "fullbody": "en pied", "turnaround": "tour complet", "sheet": "planche", "lighting": "lumières"}
CHAR_KIND = {"canon": "visage", "details": "visage", "expressions": "visage", "fullbody": "pied", "canon_body": "pied",
             "turnaround": "pied", "sheet": "pied", "lighting": "autre"}


def ref_status(conn: sqlite3.Connection, path: str, provider: str) -> str:
    r = conn.execute("SELECT status FROM ref_status WHERE path=? AND provider=?", (path, provider)).fetchone()
    return r["status"] if r else "untested"


def set_ref_status(conn: sqlite3.Connection, path: str, provider: str, status: str, note: str = "") -> None:
    conn.execute("INSERT INTO ref_status (path, provider, status, note, updated_at) VALUES (?,?,?,?,?) "
                 "ON CONFLICT(path, provider) DO UPDATE SET status=excluded.status, note=excluded.note, "
                 "updated_at=excluded.updated_at", (path, provider, status, note, db.now()))


def ref_candidates(conn: sqlite3.Connection, seq: dict, shots: list[dict], provider: str) -> list[dict]:
    """Images que Michael a choisies pour ce clip et qui peuvent partir en référence.
    Jamais une image « inspiration seulement » (R-L3, R-H7)."""
    slug = seq["clip_slug"]
    out: list[dict] = []
    seen: set[str] = set()

    def add(path: str | None, kind: str, who: str, label: str) -> None:
        if not path or path in seen or "/inspiration/" in path:
            return
        p = production.absp(path)
        if not p or not p.is_file():
            return
        seen.add(path)
        out.append({"path": path, "kind": kind, "who": who, "label": label,
                    "status": ref_status(conn, path, provider)})

    if seq.get("master_path"):
        add(seq["master_path"], "maitresse", "séquence", "image maîtresse")
    chars = sorted({c for s in shots for c in (s.get("characters") or [])})
    casting = {r["character_slug"]: r for r in conn.execute("SELECT * FROM castings WHERE clip_slug=?", (slug,))}
    for ch in chars:
        cast = casting.get(ch)
        if not cast:
            continue
        v = conn.execute("SELECT id FROM character_versions WHERE character_slug=? AND version=?",
                         (ch, cast["version"])).fetchone()
        if v:
            for a in conn.execute("SELECT kind, path FROM character_assets WHERE version_id=? AND status='kept' "
                                  "AND path IS NOT NULL ORDER BY id", (v["id"],)):
                add(a["path"], CHAR_KIND.get(a["kind"], "autre"), ch,
                    f"{char_name(conn, ch)} · {ASSET_LABEL.get(a['kind'], a['kind'])}")
        looks = {s.get("looks_eff", {}).get(ch) for s in shots}
        names = {l["slug"]: l["name"] for l in char_looks(conn, ch)}
        for lk in sorted(x for x in looks if x):
            from . import look_sheets
            for p in look_sheets.refs(conn, ch, lk):
                add(production.rel(p), "tenue", ch, f"{char_name(conn, ch)} · tenue {names.get(lk, lk)}")
    ids = [s["id"] for s in shots]
    if ids:
        marks = ",".join("?" * len(ids))
        for e in conn.execute(f"SELECT DISTINCT e.id, e.kind, e.name, e.slug FROM shot_elements se JOIN elements e "
                              f"ON e.id=se.element_id WHERE se.shot_id IN ({marks}) ORDER BY e.kind, e.name", ids):
            for i in conn.execute("SELECT path FROM element_images WHERE element_id=? AND status='kept' "
                                  "AND COALESCE(role,'')!='inspi' ORDER BY id DESC", (e["id"],)):
                add(i["path"], "objet" if e["kind"] == "objet" else "decor" if e["kind"] == "decor" else "autre",
                    e["slug"], e["name"])
    out.sort(key=lambda r: (REF_PRIORITY.get(r["kind"], 9), r["who"], r["path"]))
    return out


def look_ref_gaps(conn: sqlite3.Connection, shots: list[dict]) -> list[str]:
    """Tenues portées dans ces plans qui n'ont aucune image pouvant partir en référence."""
    from . import look_sheets
    used = {(ch, lk) for s in shots for ch, lk in (s.get("looks_eff") or {}).items()}
    out = []
    for ch, lk in sorted(used):
        if not look_sheets.refs(conn, ch, lk):
            name = next((l["name"] for l in char_looks(conn, ch) if l["slug"] == lk), lk)
            out.append(f"La tenue « {name} » de {char_name(conn, ch)} n'a aucune image de référence : elle ne part "
                       "qu'en texte. Dans la fiche de la tenue (Personnages), crée la feuille de référence ou garde-en une.")
    return out


def element_gaps(conn: sqlite3.Connection, shots: list[dict]) -> list[str]:
    """Objets et décors liés aux plans qui n'ont aucune image utilisable (seulement de l'inspiration)."""
    ids = [s["id"] for s in shots]
    if not ids:
        return []
    marks = ",".join("?" * len(ids))
    out = []
    for e in conn.execute(f"SELECT DISTINCT e.id, e.name FROM shot_elements se JOIN elements e ON e.id=se.element_id "
                          f"WHERE se.shot_id IN ({marks})", ids):
        ok = conn.execute("SELECT 1 FROM element_images WHERE element_id=? AND status='kept' AND COALESCE(role,'')!='inspi'",
                          (e["id"],)).fetchone()
        if not ok:
            out.append(f"{e['name']} n'a pas d'image de référence (seulement de l'inspiration, ou rien) : "
                       "dans Références, choisis « Utiliser cette image telle quelle » pour l'envoyer.")
    return out


def look_gaps(conn: sqlite3.Connection, shots: list[dict]) -> list[str]:
    """Personnages qui ont plusieurs tenues et dont aucune n'est choisie : le modèle les habillerait au hasard."""
    miss: dict[str, list[int]] = {}
    for s in shots:
        for ch in s.get("characters") or []:
            if ch not in (s.get("looks_eff") or {}) and len(char_looks(conn, ch)) > 1:
                miss.setdefault(ch, []).append(s["num"])
    return [f"{char_name(conn, ch)} a plusieurs tenues et aucune n'est choisie (plan{'s' if len(n) > 1 else ''} "
            f"{', '.join(map(str, n))}) : choisis sa tenue pour la séquence, ci-dessous." for ch, n in miss.items()]


def pick_refs(cands: list[dict], max_refs: int, chosen: list[str] | None) -> list[dict]:
    """Sélection : le choix de Michael s'il existe, sinon par priorité ; jamais une image refusée."""
    usable = [c for c in cands if c["status"] not in ("refused_in", "refused_out")]
    if chosen:
        by = {c["path"]: c for c in usable}
        return [by[p] for p in chosen if p in by][:max_refs]
    picked, kinds = [], set()
    for c in usable:                      # un de chaque sorte d'abord (visage, maîtresse, pied, objet…)
        if c["kind"] not in kinds and len(picked) < max_refs:
            picked.append(c)
            kinds.add(c["kind"])
    for c in usable:
        if c not in picked and len(picked) < max_refs:
            picked.append(c)
    picked.sort(key=lambda r: REF_PRIORITY.get(r["kind"], 9))
    return picked


# --- prompt (R-H6) --------------------------------------------------------------------

DEFAULT_TRAPS = ["lock", "padlock", "shoot", "fire", "crash", "strike", "cast", "gun", "kill", "blow"]
DEFAULT_NEGATIVE = "extra hands, extra fingers, text, watermark, subtitles, morphing face, blurry, padlock"


TRAP_EXCEPTIONS = ["locked-off", "locked off", "lock-off", "unlock"]   # termes de caméra ou sans danger


def traps(text: str, words: list[str] | None = None) -> list[str]:
    words = words or DEFAULT_TRAPS
    for ok in TRAP_EXCEPTIONS:
        text = re.sub(re.escape(ok), " ", text or "", flags=re.I)
    found = []
    for w in words:
        if re.search(rf"\b{re.escape(w)}\w*", text or "", re.I):
            found.append(w)
    return found


def _mentions(conn: sqlite3.Connection, slug: str, text: str) -> str:
    names = {r["slug"]: r["name"] for r in conn.execute("SELECT slug, name FROM elements WHERE clip_slug=?", (slug,))}
    names.update({r["slug"]: r["name"] for r in conn.execute("SELECT slug, name FROM characters")})

    def sub(m: re.Match) -> str:
        key = m.group(1)
        if key in names:
            return names[key]
        if "-" in key and key.split("-", 1)[0] in names:   # @jj-black-tailor -> tenue de JJ
            return f"{names[key.split('-', 1)[0]]}'s {key.split('-', 1)[1].replace('-', ' ')} outfit"
        return key.replace("-", " ")
    return re.sub(r"@([a-z0-9][a-z0-9-]*)", sub, text or "")


def shot_action(conn: sqlite3.Connection, s: dict) -> str:
    """Bloc Action d'un plan : celui du prompteur ou de Michael, sinon le prompt détaillé du plan."""
    return (s.get("action_en") or _mentions(conn, s["clip_slug"], s.get("detail") or s.get("description") or "")).strip()


def _has_look_en(conn: sqlite3.Connection) -> bool:
    """La table des tenues porte-t-elle un champ anglais `description_en` ? (pas encore au schéma)"""
    return any(r[1] == "description_en" for r in conn.execute("PRAGMA table_info(looks)"))


def _identity(conn: sqlite3.Connection, slug: str, shots: list[dict]) -> list[dict]:
    blocks = []
    chars = sorted({c for s in shots for c in (s.get("characters") or [])})
    casting = {r["character_slug"]: r for r in conn.execute("SELECT * FROM castings WHERE clip_slug=?", (slug,))}
    for ch in chars:
        cast = casting.get(ch)
        if not cast:
            continue
        txt = production.resume_text(conn, ch, cast["version"]) or _adn_identity(production.adn_text(conn, ch, cast["version"]))
        if txt:
            blocks.append({"block": "Identité", "who": ch, "source": "référentiel", "text": txt.strip()})
        looks = {s.get("looks_eff", {}).get(ch) for s in shots}
        for lk in sorted(x for x in looks if x):
            r = conn.execute(f"SELECT description{', description_en' if _has_look_en(conn) else ''} FROM looks "
                             f"WHERE character_slug=? AND slug=?", (ch, lk)).fetchone()
            if r:
                en = (r["description_en"] if _has_look_en(conn) else "") or ""
                if en.strip():
                    blocks.append({"block": "Tenue", "who": ch, "source": "référentiel", "text": en.strip(),
                                   "field": "description_en"})
                elif r["description"]:
                    blocks.append({"block": "Tenue", "who": ch, "source": "référentiel", "text": r["description"].strip()})
    return blocks


def _adn_identity(adn: str) -> str:
    """Le paragraphe « Identité » de adn.md (texte à injecter), ou le premier paragraphe."""
    m = re.search(r"##\s*Identit[ée][^\n]*\n+(.+?)(\n##|\Z)", adn or "", re.S)
    return (m.group(1) if m else (adn or "")).strip()


def _objects(conn: sqlite3.Connection, shots: list[dict]) -> list[dict]:
    ids = [s["id"] for s in shots]
    if not ids:
        return []
    marks = ",".join("?" * len(ids))
    out = []
    for e in conn.execute(f"SELECT DISTINCT e.id, e.kind, e.name, COALESCE(NULLIF(e.prompt,''), NULLIF(e.prompt_agent,''), e.description) AS d, "
                          f"(COALESCE(e.prompt,'')!='' OR COALESCE(e.prompt_agent,'')!='') AS has_en "
                          f"FROM shot_elements se JOIN elements e ON e.id=se.element_id WHERE se.shot_id IN ({marks}) "
                          f"AND e.kind IN ('objet','decor') ORDER BY e.kind DESC, e.name", ids):
        if e["d"]:
            out.append({"block": "Objets" if e["kind"] == "objet" else "Décor", "who": e["name"],
                        "source": "référentiel", "text": f"{e['name']}: {e['d'].strip()}",
                        "element_id": e["id"], "kind": e["kind"], "field": "prompt" if e["has_en"] else "description"})
    return out


FR_WORDS = {"le", "la", "les", "des", "un", "une", "du", "de", "et", "est", "avec", "dans", "sur", "pour", "qui",
            "au", "aux", "elle", "il", "ils", "son", "sa", "ses", "par", "pas", "ne", "se", "ce", "cette", "plan"}
FR_ACCENTS = re.compile(r"[àâçéèêëîïôùûœ]", re.I)


def is_french(text: str | None) -> bool:
    """Texte probablement en français : une lettre accentuée, ou au moins deux mots outils français. Pas de modèle."""
    t = text or ""
    if FR_ACCENTS.search(t):
        return True
    words = re.findall(r"[a-zà-ÿ']+", t.lower())
    return sum(1 for w in words if w in FR_WORDS) >= 2


def fr_fields(blocks_and_shots: list[dict]) -> list[dict]:
    """Textes non anglais qui partent dans un prompt anglais (à signaler à l'écran, jamais traduits par un modèle)."""
    out, seen = [], set()
    for b in blocks_and_shots:
        if not b.get("fr"):
            continue
        k = (b["kind"], b["who"], b.get("shot_id"))
        if k in seen:
            continue
        seen.add(k)
        out.append(b)
    return out


def _camera(s: dict) -> str:
    parts = [x for x in (s.get("framing"), s.get("camera")) if x]
    return ", ".join(parts)


def _ts(t: float) -> str:
    return f"00:{int(t):02d}"


def build_prompt(conn: sqlite3.Connection, seq: dict, take: dict, shots_by_id: dict[int, dict], o: dict) -> dict:
    """Prompt d'une prise : blocs du référentiel (non éditables par un agent) + action et caméra par plan,
    mis au format du modèle par son dialecte."""
    shots = [shots_by_id[w["shot_id"]] for w in take["shots"]]
    blocks = _identity(conn, seq["clip_slug"], shots) + _objects(conn, shots)
    if seq.get("fiche"):
        blocks.append({"block": "Séquence", "who": seq["name"], "source": "fiche de séquence", "text": seq["fiche"].strip()})
    for b in blocks:
        b["lang"] = "fr" if is_french(b["text"]) else "en"
    per_shot = []
    for w in take["shots"]:
        s = shots_by_id[w["shot_id"]]
        per_shot.append({"shot_id": s["id"], "num": s["num"], "t_in": w["t_in"], "t_out": w["t_out"],
                         "action": shot_action(conn, s), "camera": _camera(s),
                         "action_source": "toi" if s.get("action_edited") else "prompteur" if s.get("action_en") else "prompt détaillé du plan",
                         "lang": "fr" if is_french(shot_action(conn, s)) else "en"})
    dialect = o.get("dialect", "generic")
    head = "\n".join(b["text"] for b in blocks)
    if len(per_shot) == 1:
        body = per_shot[0]["action"] + (f" Camera: {per_shot[0]['camera']}." if per_shot[0]["camera"] else "")
    elif dialect == "veo":
        body = "\n".join(f"[{_ts(p['t_in'])}-{_ts(max(p['t_out'], p['t_in'] + 1))}] {p['action']}"
                         + (f" Camera: {p['camera']}." if p["camera"] else "") for p in per_shot)
        if take["form"] == "continuous":
            body = "One continuous take, no cut.\n" + body
        else:
            body = f"{len(per_shot)} shots with hard cuts at the given times.\n" + body
    else:
        body = "\n".join(f"Shot {i + 1} ({p['t_out'] - p['t_in']:.1f} s): {p['action']}"
                         + (f" Camera: {p['camera']}." if p["camera"] else "") for i, p in enumerate(per_shot))
    text = (head + "\n\n" + body).strip()
    agent_text = " ".join(p["action"] for p in per_shot)
    return {"blocks": blocks, "shots": per_shot, "text": text, "negative": DEFAULT_NEGATIVE,
            "traps": traps(agent_text)}


# --- vue d'une séquence ------------------------------------------------------------

def _fr_list(conn: sqlite3.Connection, plan: dict) -> list[dict]:
    """Textes en français qui partent dans les prompts de ce plan de tournage (`fr_fields`)."""
    rows: list[dict] = []
    for t in plan["takes"]:
        pr = t.get("prompt") or {}
        for b in pr.get("blocks", []):
            if b.get("lang") == "fr":
                kind = {"Décor": "decor", "Objets": "objet", "Identité": "identite", "Tenue": "tenue",
                        "Séquence": "sequence"}.get(b["block"], "autre")
                rows.append({"fr": True, "kind": kind, "who": b["who"], "element_id": b.get("element_id"),
                             "field": b.get("field") or ("fiche" if kind == "sequence" else "référentiel"),
                             "take": t["n"], "excerpt": b["text"][:90],
                             "fix": ("Remplir une fois le champ anglais de ce décor ou objet (agent décorateur)."
                                     if b.get("element_id") else "Texte du référentiel : à écrire en anglais à la source.")})
        for sh in pr.get("shots", []):
            if sh.get("lang") == "fr":
                rows.append({"fr": True, "kind": "action", "who": f"plan {sh['num']}", "element_id": None,
                             "shot_id": sh["shot_id"], "field": "action_en", "take": t["n"], "excerpt": sh["action"][:90],
                             "fix": "Le prompteur écrit l'action en anglais une fois (champ action du plan)."})
    return fr_fields(rows)


def sequence_view(conn: sqlite3.Connection, seq_id: int, detail: bool = True, *,
                  offers: list[dict] | None = None, reserves: dict | None = None) -> dict:
    from . import derush
    seq = seq_row(conn, seq_id)
    shots = seq_shots(conn, seq_id)
    for x in shots:
        x["state"] = derush.shot_state(conn, x)
        x["state_label"] = derush.STATE_LABEL[x["state"]]
    # le plan de tournage ne porte que les plans qui ont besoin d'une prise (jamais tournés, à refaire, bloqués)
    zs = [z for z in zones(conn, seq["clip_slug"]) if seq_id in z["sequence_ids"]]
    zone_shots = {i for z in zs for i in z["shots"]}
    for x in shots:
        x["blocked_zone"] = x["id"] in zone_shots
    shootable = [s for s in shots if s["shootable"] and s["state"] in ("pret", "a_refaire", "bloque")
                 and not s["blocked_zone"]]
    offers = offers if offers is not None else cat.offers()
    reserves = reserves if reserves is not None else cat.reserves(conn)
    quality = _quality(conn, seq["clip_slug"])
    opts = {k: v for k, v in seq["options"].items() if k in ("mode", "start_image")}
    ranked, best_q = [], []
    for o in offers:
        has_refs = bool(pick_refs(ref_candidates(conn, seq, shootable, o["provider"]), 3, None)) if detail else True
        ranked.append(planner.plan_sequence(shootable, o, quality=quality, options=opts, reserves=reserves,
                                            profile=seq.get("profile"), has_refs=has_refs))
        if detail and quality != "final":
            best_q.append(planner.plan_sequence(shootable, o, quality="final", options=opts, reserves=reserves,
                                                profile=seq.get("profile"), has_refs=has_refs))
    ranked = planner.rank(ranked, offers)
    if detail and quality == "final":
        best_q = ranked
    recommended = ranked[0] if ranked else None
    chosen_key = seq.get("offer_key") or (recommended["offer"] if recommended else None)
    o = next((x for x in offers if x["key"] == chosen_key), None)
    out: dict[str, Any] = {"sequence": seq, "shots": shots, "quality": quality, "zones": zs,
                           "zones_blocked": [x["num"] for x in shots if x["blocked_zone"]],
                           "profile": planner.sequence_profile(shootable, seq.get("profile")),
                           "profile_label": cat.PROFILE_LABEL[planner.sequence_profile(shootable, seq.get("profile"))],
                           "recommended": recommended["offer"] if recommended else None,
                           "chosen_by_michael": bool(seq.get("offer_key")),
                           "waiting_blocks": sorted({s["block_num"] for s in shots if not s["shootable"] and s["block_num"]}),
                           "reserves": reserves}
    if not o:
        out.update({"plan": None, "badge": "aucune offre", "alternatives": [], "choices": [], "fr_fields": []})
        return out
    refs = ref_candidates(conn, seq, shootable, o["provider"])
    mode_refs = (o["modes"].get("references") or {}).get("max_refs", 0)
    chosen_refs = pick_refs(refs, int(mode_refs or 0), seq["options"].get("refs"))
    plan = planner.plan_sequence(shootable, o, quality=quality, options=seq["options"], reserves=reserves,
                                 profile=seq.get("profile"), has_refs=bool(chosen_refs))
    taken = shot_taken(conn, [s["id"] for s in shootable])
    by_id = {s["id"]: s for s in shots}
    for t in plan["takes"]:
        if t["mode"] == "references":
            t_shots = [by_id[w["shot_id"]] for w in t["shots"]]
            t["refs"] = pick_refs(ref_candidates(conn, seq, t_shots, o["provider"]), int(mode_refs or 0),
                                  seq["options"].get("refs"))
    for t in plan["takes"]:
        if detail:
            t["prompt"] = build_prompt(conn, seq, t, by_id, o)
        t["already"] = [w["num"] for w in t["shots"] if w["shot_id"] in taken]
    out["plan"] = plan
    out["badge"] = ((f"{cat.PROFILE_LABEL[plan['profile']]} · {plan['offer_label']} · {len(plan['takes'])} prise"
                    f"{'s' if len(plan['takes']) > 1 else ''} · " + f"{plan['total_usd']:.2f} $".replace(".", ",") + f" · {plan['funding_label']}")
                    if shootable else ("tous les plans validés sont tournés" if any(x["shootable"] for x in shots)
                                       else "aucun plan d'un bloc validé"))
    if detail:
        out["refs"] = [{**r, "selected": any(c["path"] == r["path"] for c in chosen_refs)} for r in refs]
        out["max_refs"] = mode_refs
        out["gaps"] = look_gaps(conn, shootable) + look_ref_gaps(conn, shootable) + element_gaps(conn, shootable)
        chars = sorted({c for x in shots for c in (x.get("characters") or [])})
        seq_looks = seq["options"].get("looks") or {}
        out["looks"] = []
        for ch in chars:
            opts = char_looks(conn, ch)
            if opts:
                out["looks"].append({"character": ch, "name": char_name(conn, ch), "options": opts,
                                     "sequence": seq_looks.get(ch), "auto": len(opts) == 1})
        for x in shots:
            x["action"] = shot_action(conn, x)
            x["traps"] = traps(x["action"])
        deduped = planner.dedupe_by_model(ranked, keep=o["key"])
        out["alternatives"] = [{"offer": p["offer"], "label": p["offer_label"], "provider": p.get("provider"),
                                "usable": p.get("usable"), "total_usd": p["total_usd"],
                                "total_label": planner.usd(p["total_usd"]), "takes": len(p["takes"]),
                                "funding_label": p.get("funding_label"), "mode": p["mode"],
                                "resolution": p.get("resolution"), "blocking": p["blocking"],
                                "ratio_label": p.get("ratio_label"),
                                "recommended": p["offer"] == out["recommended"], "variants": p.get("variants", []),
                                "impact": planner.impact(plan, p, shot_taken=taken)}
                               for p in deduped if p["offer"] != o["key"]]
        out["alternatives_all"] = [{"offer": p["offer"], "label": p["offer_label"], "provider": p.get("provider"),
                                    "total_usd": p["total_usd"], "usable": p.get("usable"),
                                    "funding_label": p.get("funding_label")} for p in ranked]
        # les trois choix se calculent sur toutes les offres, jamais sur celle déjà choisie (sinon l'Économique
        # disparaît dès que Michael prend un autre choix du même modèle)
        out["choices"] = (planner.choices(planner.dedupe_by_model(ranked), planner.dedupe_by_model(best_q), offers, plan,
                                          shot_taken=taken) if shootable else [])
        for tip in planner.waste_tips(plan, ranked, offers):
            out.setdefault("tips", []).append(tip)
            for t in plan["takes"]:
                if t["n"] == tip["take"]:
                    t["alerts"].append({"kind": "cheaper_elsewhere", "level": "info", "text": tip["text"]})
        out["fr_fields"] = _fr_list(conn, plan)
        has_start = bool(seq["options"].get("start_image"))
        out["options"] = {"modes": [{"key": m, "label": cat.MODE_LABEL.get(m, m),
                                     "durations": (o["modes"][m] or {}).get("durations")} for m in o["modes"]
                                    if m != "image_start" or has_start],
                          "resolutions": [{"key": r, "price_per_s": o["prices"][r]} for r in o["resolutions"]]}
        out["option_impacts"] = _option_impacts(conn, seq, shootable, o, plan, quality, reserves, bool(chosen_refs), taken)
    return out


def _option_impacts(conn, seq, shootable, o, plan, quality, reserves, has_refs, taken) -> dict:
    """Pour chaque autre mode et chaque autre résolution : ce que le changement donnerait (D35)."""
    out: dict[str, dict] = {"mode": {}, "resolution": {}}
    for m in o["modes"]:
        if m == plan["mode"] or (m == "image_start" and not seq["options"].get("start_image")):
            continue
        alt = planner.plan_sequence(shootable, o, quality=quality, options={**seq["options"], "mode": m},
                                    reserves=reserves, profile=seq.get("profile"), has_refs=has_refs)
        out["mode"][m] = {"total_usd": alt["total_usd"], "impact": planner.impact(plan, alt, shot_taken=taken)}
    for r in o["resolutions"]:
        if r == plan.get("resolution"):
            continue
        alt = planner.plan_sequence(shootable, o, quality=quality, options={**seq["options"], "resolution": r},
                                    reserves=reserves, profile=seq.get("profile"), has_refs=has_refs)
        out["resolution"][r] = {"total_usd": alt["total_usd"], "impact": planner.impact(plan, alt, shot_taken=taken)}
    return out


def ensure_sequences(conn: sqlite3.Connection, slug: str) -> None:
    """Un bloc dont aucun plan n'a de séquence reçoit une séquence à son nom (Michael la découpe ensuite)."""
    for b in conn.execute("SELECT b.id, b.name FROM blocks b WHERE b.clip_slug=? AND EXISTS (SELECT 1 FROM shots s "
                          "WHERE s.block_id=b.id AND s.deleted_at IS NULL AND s.sequence_id IS NULL) AND NOT EXISTS "
                          "(SELECT 1 FROM shots s WHERE s.block_id=b.id AND s.sequence_id IS NOT NULL) ORDER BY b.num",
                          (slug,)).fetchall():
        with db.tx(conn):
            num = conn.execute("SELECT COALESCE(MAX(num),0)+1 FROM sequences WHERE clip_slug=?", (slug,)).fetchone()[0]
            cur = conn.execute("INSERT INTO sequences (clip_slug, num, name, created_at, updated_at) VALUES (?,?,?,?,?)",
                               (slug, num, b["name"], db.now(), db.now()))
            for r in conn.execute("SELECT id FROM shots WHERE block_id=? AND deleted_at IS NULL", (b["id"],)).fetchall():
                db.update(conn, "shots", r["id"], {"sequence_id": cur.lastrowid}, by="code:tournage",
                          reason="séquence par défaut du bloc")


def clip_sequences(conn: sqlite3.Connection, slug: str) -> dict:
    ensure_sequences(conn, slug)
    seqs = [r["id"] for r in conn.execute("SELECT id FROM sequences WHERE clip_slug=? ORDER BY num", (slug,))]
    offers, reserves = cat.offers(), cat.reserves(conn)     # une seule fois pour toutes les séquences
    views = [sequence_view(conn, sid, detail=False, offers=offers, reserves=reserves) for sid in seqs]
    loose = db.rows(conn.execute("SELECT id, num, t_start, t_end, description FROM shots WHERE clip_slug=? "
                                 "AND deleted_at IS NULL AND sequence_id IS NULL ORDER BY t_start", (slug,)).fetchall())
    return {"sequences": [{"id": v["sequence"]["id"], "num": v["sequence"]["num"], "name": v["sequence"]["name"],
                           "badge": v["badge"], "profile": v["profile"],
                           "total_usd": (v["plan"] or {}).get("total_usd", 0),
                           "blocking": (v["plan"] or {}).get("blocking", True),
                           "waiting_blocks": v["waiting_blocks"],
                           "shots": [{"id": s["id"], "num": s["num"], "t_start": s["t_start"], "t_end": s["t_end"],
                                      "description": s["description"], "shootable": s["shootable"],
                                      "block_num": s["block_num"], "jeu": s["jeu"], "axe": s["axe"], "state_label": s["state_label"]}
                                     for s in v["shots"]]} for v in views],
            "loose_shots": loose, "reserves": reserves, "quality": _quality(conn, slug)}


# --- écritures de Michael -----------------------------------------------------------

def create_sequence(conn: sqlite3.Connection, slug: str, name: str, shot_ids: list[int] | None = None) -> dict:
    name = (name or "").strip()
    if not name:
        raise TournageError("Donne un nom à la séquence")
    with db.tx(conn):
        num = conn.execute("SELECT COALESCE(MAX(num),0)+1 FROM sequences WHERE clip_slug=?", (slug,)).fetchone()[0]
        cur = conn.execute("INSERT INTO sequences (clip_slug, num, name, created_at, updated_at) VALUES (?,?,?,?,?)",
                           (slug, num, name, db.now(), db.now()))
        sid = cur.lastrowid
        for shot in shot_ids or []:
            _move(conn, shot, sid, slug)
    return seq_row(conn, sid)


def _move(conn: sqlite3.Connection, shot_id: int, seq_id: int | None, slug: str) -> None:
    s = db.get_shot(conn, shot_id)
    if s["clip_slug"] != slug:
        raise TournageError(f"Le plan {shot_id} n'est pas dans ce clip")
    db.update(conn, "shots", shot_id, {"sequence_id": seq_id}, reason="séquence")


def move_shots(conn: sqlite3.Connection, shot_ids: list[int], seq_id: int) -> dict:
    seq = seq_row(conn, seq_id)
    with db.tx(conn):
        for sid in shot_ids:
            _move(conn, sid, seq_id, seq["clip_slug"])
        _drop_empty(conn, seq["clip_slug"])
    return seq


def _drop_empty(conn: sqlite3.Connection, slug: str) -> None:
    """Une séquence vidée de ses plans et sans prise disparaît (rien de généré n'est perdu)."""
    for r in conn.execute("SELECT id FROM sequences WHERE clip_slug=? AND id NOT IN (SELECT sequence_id FROM shots "
                          "WHERE sequence_id IS NOT NULL AND deleted_at IS NULL) AND id NOT IN "
                          "(SELECT sequence_id FROM takes WHERE sequence_id IS NOT NULL)", (slug,)).fetchall():
        conn.execute("DELETE FROM sequences WHERE id=?", (r["id"],))


def update_sequence(conn: sqlite3.Connection, seq_id: int, **fields: Any) -> dict:
    seq = seq_row(conn, seq_id)
    bad = set(fields) - SEQ_FIELDS
    if bad:
        raise TournageError(f"Champ inconnu : {', '.join(sorted(bad))}")
    if "offer_key" in fields and fields["offer_key"]:
        cat.offer(fields["offer_key"])
    if "profile" in fields and fields["profile"] and fields["profile"] not in cat.PROFILE_ORDER:
        raise TournageError("Profil inconnu")
    if "options" in fields:
        new = dict(fields["options"] or {})
        if "looks" in new:
            looks = {**(seq["options"].get("looks") or {}), **(new["looks"] or {})}
            for ch, lk in list(looks.items()):
                if not lk:
                    looks.pop(ch)
                elif lk not in {l["slug"] for l in char_looks(conn, ch)}:
                    raise TournageError(f"Tenue inconnue pour {char_name(conn, ch)} : {lk}")
            new["looks"] = looks
        opts = {**seq["options"], **new}
        fields["options"] = json.dumps({k: v for k, v in opts.items() if v not in (None, "", [], {})}, ensure_ascii=False)
    fields["updated_at"] = db.now()
    db.update(conn, "sequences", seq_id, fields, reason="Michael")
    return seq_row(conn, seq_id)


def set_shot_attrs(conn: sqlite3.Connection, shot_id: int, **fields: Any) -> dict:
    clean = {}
    for k, v in fields.items():
        if k in SHOT_ATTRS:
            if v not in SHOT_ATTRS[k]:
                raise TournageError(f"{k} : valeur attendue parmi {', '.join(SHOT_ATTRS[k])}")
            clean[k] = v
        elif k == "axe":
            clean[k] = (v or "").strip() or None
        elif k == "action_en":
            clean[k] = (v or "").strip() or None
            clean["action_edited"] = 1 if clean[k] and db.actor() == "michael" else 0
        else:
            raise TournageError(f"Attribut inconnu : {k}")
    return db.update(conn, "shots", shot_id, clean, reason="attributs v3")


def set_quality(conn: sqlite3.Connection, slug: str, quality: str) -> None:
    if quality not in ("brouillon", "final"):
        raise TournageError("Qualité : brouillon ou final")
    db.update(conn, "clips", slug, {"quality": quality}, reason="qualité du clip")


def idem_key(*parts: Any) -> str:
    return hashlib.sha1(json.dumps(parts, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()[:24]


# --- proposition de découpage en séquences (déterministe, n'applique rien) -------------------------

GAP_BREAK_S = 4.0       # un trou plus long entre deux plans coupe la séquence
INSERT_MAX_S = 3.0      # un insert (1 à 2 plans, 3 s au plus) pris entre deux plans du même décor y reste rattaché


def _locked_sequence_ids(conn: sqlite3.Connection, slug: str) -> set[int]:
    """Séquences qui ont déjà des prises (quel que soit leur état) : elles ne bougent jamais."""
    return {r[0] for r in conn.execute("SELECT DISTINCT sequence_id FROM takes WHERE clip_slug=? "
                                       "AND sequence_id IS NOT NULL", (slug,))}


def _seq_name(decor: str | None, nums: list[int], used: dict[str, int]) -> str:
    base = decor or "Sans décor"
    span = f"plan {nums[0]}" if len(nums) == 1 else f"plans {nums[0]} à {nums[-1]}"
    used[base] = used.get(base, 0) + 1
    return f"{base} ({span})"


def propose_sequences(conn: sqlite3.Connection, slug: str) -> list[dict]:
    """Découpage proposé du clip en séquences, d'après le décor des plans et la continuité du temps.

    Déterministe, sans modèle, n'écrit rien. Un plan a pour lieu le décor qui lui est lié (Références) ; s'il en a
    plusieurs, celui du plan d'avant s'il en fait partie, sinon le plus utilisé du clip ; sans décor lié, il reste
    dans le lieu du plan d'avant. Un trou de plus de 4 s dans le temps coupe. Un insert court (1 à 2 plans, 3 s au
    plus) entre deux plans du même décor reste dans la séquence. Les séquences qui ont déjà des prises sont
    reprises telles quelles (`kind: keep`) et coupent aussi la suite.

    Sortie : liste dans l'ordre du temps. Chaque élément : kind (new | same | keep), name, decor, shot_ids,
    shot_nums, t_start, t_end, reason, sequence_id (same et keep), from_sequences.
    """
    shots = db.rows(conn.execute("SELECT id, num, t_start, t_end, sequence_id FROM shots WHERE clip_slug=? "
                                 "AND deleted_at IS NULL ORDER BY t_start", (slug,)).fetchall())
    if not shots:
        return []
    locked = _locked_sequence_ids(conn, slug)
    seq_names = {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM sequences WHERE clip_slug=?", (slug,))}
    decors: dict[int, list[str]] = {}
    names: dict[str, str] = {}
    freq: dict[str, int] = {}
    for r in conn.execute("SELECT se.shot_id, e.slug, e.name FROM shot_elements se JOIN elements e ON e.id=se.element_id "
                          "JOIN shots s ON s.id=se.shot_id WHERE s.clip_slug=? AND s.deleted_at IS NULL "
                          "AND e.kind='decor' ORDER BY e.name", (slug,)):
        decors.setdefault(r["shot_id"], []).append(r["slug"])
        names[r["slug"]] = r["name"]
        freq[r["slug"]] = freq.get(r["slug"], 0) + 1
    # lieu de chaque plan
    place: dict[int, str | None] = {}
    prev: str | None = None
    for s in shots:
        cands = decors.get(s["id"]) or []
        if cands:
            prev = prev if prev in cands else sorted(cands, key=lambda c: (-freq[c], c))[0]
        place[s["id"]] = prev
    nxt: str | None = None            # plans de tête sans décor : le lieu du premier plan qui en a un
    for s in reversed(shots):
        if place[s["id"]] is None and nxt is not None:
            place[s["id"]] = nxt
        elif place[s["id"]] is not None:
            nxt = place[s["id"]]
    # tronçons
    runs: list[dict] = []
    for s in shots:
        last = runs[-1] if runs else None
        if s["sequence_id"] in locked:
            if last and last["locked"] == s["sequence_id"]:
                last["shots"].append(s)
            else:
                runs.append({"locked": s["sequence_id"], "shots": [s], "decor": None})
            continue
        if (last and not last["locked"] and last["decor"] == place[s["id"]]
                and float(s["t_start"]) - float(last["shots"][-1]["t_end"]) <= GAP_BREAK_S):
            last["shots"].append(s)
        else:
            runs.append({"locked": None, "shots": [s], "decor": place[s["id"]]})
    # inserts courts entre deux tronçons du même décor
    changed = True
    while changed:
        changed = False
        for i in range(1, len(runs) - 1):
            a, m, b = runs[i - 1], runs[i], runs[i + 1]
            dur = sum(float(x["t_end"]) - float(x["t_start"]) for x in m["shots"])
            if (not a["locked"] and not m["locked"] and not b["locked"] and a["decor"] and a["decor"] == b["decor"]
                    and m["decor"] != a["decor"] and len(m["shots"]) <= 2 and dur <= INSERT_MAX_S):
                a["shots"] = a["shots"] + m["shots"] + b["shots"]
                a["inserts"] = a.get("inserts", 0) + len(m["shots"]) + b.get("inserts", 0)
                del runs[i:i + 2]
                changed = True
                break
    # sortie
    existing: dict[frozenset, int] = {}
    for sid in seq_names:
        if sid in locked:
            continue
        ids = frozenset(r[0] for r in conn.execute("SELECT id FROM shots WHERE sequence_id=? AND deleted_at IS NULL", (sid,)))
        if ids:
            existing[ids] = sid
    used: dict[str, int] = {}
    out = []
    for r in runs:
        ids = [x["id"] for x in r["shots"]]
        nums = [x["num"] for x in r["shots"]]
        base = {"shot_ids": ids, "shot_nums": nums, "t_start": r["shots"][0]["t_start"], "t_end": r["shots"][-1]["t_end"],
                "from_sequences": sorted({x["sequence_id"] for x in r["shots"] if x["sequence_id"]})}
        if r["locked"]:
            out.append({**base, "kind": "keep", "sequence_id": r["locked"], "name": seq_names.get(r["locked"], ""),
                        "decor": None, "reason": "Déjà tournée : cette séquence ne bouge pas."})
            continue
        decor = names.get(r["decor"]) if r["decor"] else None
        why = (f"Même décor ({decor}), plans qui se suivent." if decor
               else "Aucun décor lié à ces plans : à relier dans Références pour mieux découper.")
        if r.get("inserts"):
            why += f" {r['inserts']} insert(s) court(s) d'un autre lieu restent dans la séquence."
        same = existing.get(frozenset(ids))
        if same:
            out.append({**base, "kind": "same", "sequence_id": same, "name": seq_names[same], "decor": decor,
                        "reason": "Déjà telle quelle. " + why})
        else:
            out.append({**base, "kind": "new", "sequence_id": None, "name": _seq_name(decor, nums, used),
                        "decor": decor, "reason": why})
    return out


def apply_sequence_proposal(conn: sqlite3.Connection, slug: str, proposal: list[dict] | dict) -> dict:
    """Applique une proposition de `propose_sequences` (ou une version retouchée par Michael).

    Les séquences avec des prises ne bougent jamais : un plan qui en fait partie fait refuser la proposition.
    Une séquence existante dont tous les plans restent ensemble est reprise (fiche, offre, tenues gardées) ;
    une séquence vidée disparaît, sa fiche reste dans le journal. Renvoie le détail de ce qui a changé."""
    items = proposal.get("sequences", []) if isinstance(proposal, dict) else list(proposal or [])
    items = [i for i in items if i.get("kind", "new") in ("new", "same")]
    locked = _locked_sequence_ids(conn, slug)
    live = {r["id"]: r for r in db.rows(conn.execute("SELECT id, sequence_id FROM shots WHERE clip_slug=? "
                                                     "AND deleted_at IS NULL", (slug,)).fetchall())}
    seen: set[int] = set()
    for it in items:
        if not it.get("shot_ids"):
            raise TournageError("Une séquence proposée n'a aucun plan.")
        for sid in it["shot_ids"]:
            if sid not in live:
                raise TournageError(f"Le plan {sid} n'est pas dans ce clip.")
            if live[sid]["sequence_id"] in locked:
                raise TournageError("Un plan appartient à une séquence déjà tournée : elle ne bouge pas. "
                                    "Recharge la proposition.")
            if sid in seen:
                raise TournageError("Un plan est proposé dans deux séquences.")
            seen.add(sid)
    old_ids = [r[0] for r in conn.execute("SELECT id FROM sequences WHERE clip_slug=?", (slug,)).fetchall()
               if r[0] not in locked]
    old_shots = {sid: {s for s, r in live.items() if r["sequence_id"] == sid} for sid in old_ids}
    result: dict[str, Any] = {"created": [], "reused": [], "removed": [], "kept": sorted(locked)}
    claimed: set[int] = set()
    with db.tx(conn):
        target: list[tuple[dict, int]] = []
        for it in items:
            ids = set(it["shot_ids"])
            fits = [sid for sid in old_ids if sid not in claimed and old_shots[sid] and old_shots[sid] <= ids]
            if fits:
                best = max(fits, key=lambda sid: (len(old_shots[sid]), -sid))
                claimed.add(best)
                if it.get("kind") != "same" and it.get("name"):
                    db.update(conn, "sequences", best, {"name": it["name"], "updated_at": db.now()}, reason="découpage proposé")
                target.append((it, best))
                result["reused"].append(best)
            else:
                num = conn.execute("SELECT COALESCE(MAX(num),0)+1 FROM sequences WHERE clip_slug=?", (slug,)).fetchone()[0]
                cur = conn.execute("INSERT INTO sequences (clip_slug, num, name, created_at, updated_at) VALUES (?,?,?,?,?)",
                                   (slug, num, (it.get("name") or "Séquence").strip(), db.now(), db.now()))
                # la nouvelle séquence hérite de la fiche, de l'offre et des tenues de la séquence d'où vient
                # la majorité de ses plans : Michael ne perd pas ce qu'il avait écrit
                srcs = [live[s]["sequence_id"] for s in it["shot_ids"] if live[s]["sequence_id"]]
                if srcs:
                    src = max(set(srcs), key=srcs.count)
                    r = conn.execute("SELECT fiche, offer_key, options FROM sequences WHERE id=?", (src,)).fetchone()
                    if r:
                        conn.execute("UPDATE sequences SET fiche=?, offer_key=?, options=? WHERE id=?",
                                     (r["fiche"], r["offer_key"], r["options"], cur.lastrowid))
                target.append((it, cur.lastrowid))
                result["created"].append(cur.lastrowid)
        for it, seq_id in target:
            for sid in it["shot_ids"]:
                if live[sid]["sequence_id"] != seq_id:
                    _move(conn, sid, seq_id, slug)
        # séquences laissées vides : retirées, fiche gardée au journal
        for sid in old_ids:
            if sid in claimed or sid in result["created"]:
                continue
            n = conn.execute("SELECT COUNT(*) FROM shots WHERE sequence_id=? AND deleted_at IS NULL", (sid,)).fetchone()[0]
            if n:
                continue
            r = conn.execute("SELECT name, fiche FROM sequences WHERE id=?", (sid,)).fetchone()
            if r and conn.execute("SELECT 1 FROM takes WHERE sequence_id=? LIMIT 1", (sid,)).fetchone() is None:
                if r["fiche"]:
                    db.log_event(conn, slug, "sequence", f"Fiche de la séquence « {r['name']} » retirée avec elle : {r['fiche']}")
                conn.execute("DELETE FROM sequences WHERE id=?", (sid,))
                result["removed"].append(sid)
        _renumber(conn, slug, locked)
    return result


def _renumber(conn: sqlite3.Connection, slug: str, locked: set[int]) -> None:
    """Numérote les séquences libres dans l'ordre du temps, sans toucher au numéro des séquences déjà tournées."""
    taken = {r["num"] for r in conn.execute("SELECT num FROM sequences WHERE clip_slug=? AND id IN (%s)" % (
        ",".join(str(int(i)) for i in locked) or "0"), (slug,))}
    free = [r["id"] for r in conn.execute(
        "SELECT q.id FROM sequences q WHERE q.clip_slug=? AND q.id NOT IN (%s) "
        "ORDER BY COALESCE((SELECT MIN(t_start) FROM shots WHERE sequence_id=q.id AND deleted_at IS NULL), 1e9), q.id" % (
            ",".join(str(int(i)) for i in locked) or "0"), (slug,))]
    nums, n = [], 0
    while len(nums) < len(free):
        n += 1
        if n not in taken:
            nums.append(n)
    # deux temps : la contrainte d'unicité (clip, numéro) interdit les échanges directs
    for sid in free:
        conn.execute("UPDATE sequences SET num=-id WHERE id=?", (sid,))
    for sid, num in zip(free, nums):
        conn.execute("UPDATE sequences SET num=? WHERE id=?", (num, sid))
