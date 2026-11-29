"""Logique de production : clips, plans, générations, validations, personnages.

Tout ce qui est déterministe vit ici (appelé par la CLI `riot`, le worker et la
régie). Les agents Claude ne font que le travail de jugement : analyser le
script, écrire les prompts, décrire les plans, contrôler la cohérence et trier
les retours.
"""

from __future__ import annotations

import hashlib
import json
import random
import re
import shutil
import sqlite3
import subprocess
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from . import credits, db, fal, media, notify, providers, routing
from .settings import get_settings, load_models

IMAGE_EXT = {".png", ".jpg", ".jpeg", ".webp"}
# sheet : feuille de personnage (plusieurs vues sur une image), souvent faite par Michael lui-même
# canon : la tête (gros plan neutre) ; canon_body : en pied, dans la tenue de référence (les deux font foi)
REF_KIND_ORDER = ["canon", "canon_body", "sheet", "turnaround", "fullbody", "expressions", "lighting", "details"]
PACK_KINDS = REF_KIND_ORDER


class ProductionError(Exception):
    pass


class BudgetError(ProductionError):
    pass


# --- Chemins ---------------------------------------------------------------

def studio() -> Path:
    return get_settings().studio_root


def rel(p: Path | str) -> str:
    """Chemin relatif à studio/ (ce qu'on stocke en base)."""
    p = Path(p).resolve()
    try:
        return str(p.relative_to(studio()))
    except ValueError:
        return str(p)


def absp(p: str | None) -> Path | None:
    if not p:
        return None
    path = Path(p)
    return path if path.is_absolute() else studio() / path


def slugify(text: str) -> str:
    s = text.lower().strip()
    s = re.sub(r"[àáâãä]", "a", s)
    s = re.sub(r"[èéêë]", "e", s)
    s = re.sub(r"[ìíîï]", "i", s)
    s = re.sub(r"[òóôõö]", "o", s)
    s = re.sub(r"[ùúûü]", "u", s)
    s = re.sub(r"ç", "c", s)
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    return s or "clip"


def is_demo(clip_slug: str) -> bool:
    """Les clips « demo-… » sont toujours simulés et ignorés par les agents."""
    return clip_slug.startswith("demo-")


def _ext_from_url(url: str, default: str) -> str:
    suffix = Path(urlparse(url).path).suffix.lower()
    return suffix if suffix and len(suffix) <= 5 else default


# --- Personnages -----------------------------------------------------------

def create_character(conn: sqlite3.Connection, slug: str, name: str, notes: str = "") -> dict:
    slug = slugify(slug)
    (studio() / "characters" / slug / "looks").mkdir(parents=True, exist_ok=True)
    conn.execute(
        "INSERT OR IGNORE INTO characters (slug, name, notes, created_at) VALUES (?,?,?,?)",
        (slug, name, notes, db.now()),
    )
    return db.row(conn.execute("SELECT * FROM characters WHERE slug=?", (slug,)).fetchone())


def new_character_version(conn: sqlite3.Connection, slug: str, notes: str = "") -> dict:
    ch = conn.execute("SELECT * FROM characters WHERE slug=?", (slug,)).fetchone()
    if ch is None:
        raise ProductionError(f"Personnage inconnu : {slug}")
    version = conn.execute(
        "SELECT COALESCE(MAX(version),0)+1 FROM character_versions WHERE character_slug=?", (slug,)
    ).fetchone()[0]
    vdir = studio() / "characters" / slug / f"v{version}"
    for sub in REF_KIND_ORDER[1:]:
        (vdir / sub).mkdir(parents=True, exist_ok=True)
    conn.execute(
        "INSERT INTO character_versions (character_slug, version, status, dir, notes, created_at) "
        "VALUES (?,?,?,?,?,?)",
        (slug, version, "draft", rel(vdir), notes, db.now()),
    )
    db.log_event(conn, None, "casting", f"{slug} : nouvelle version v{version} (brouillon)")
    return character_version(conn, slug, version)


def character_version(conn: sqlite3.Connection, slug: str, version: int) -> dict:
    v = db.row(conn.execute(
        "SELECT * FROM character_versions WHERE character_slug=? AND version=?", (slug, version)
    ).fetchone())
    if v is None:
        raise ProductionError(f"Version inconnue : {slug} v{version}")
    return v


def sync_character_files(conn: sqlite3.Connection, slug: str | None = None) -> int:
    """Enregistre en base les fichiers déposés à la main dans studio/characters/.

    Arborescence attendue : characters/<slug>/v<N>/canon.png, turnaround/*.png...
    Les fichiers ajoutés à la main sont considérés comme retenus (kept).
    """
    added = 0
    base = studio() / "characters"
    if not base.is_dir():
        return 0
    for cdir in sorted(base.iterdir()):
        if not cdir.is_dir() or (slug and cdir.name != slug):
            continue
        meta = _read_character_yaml(cdir)
        create_character(conn, cdir.name, meta.get("name", cdir.name.upper()), meta.get("notes", ""))
        for vdir in sorted(cdir.glob("v[0-9]*")):
            if not vdir.is_dir() or not re.fullmatch(r"v\d+", vdir.name):
                continue
            version = int(vdir.name[1:])
            vmeta = (meta.get("versions") or {}).get(version) or {}
            existing = conn.execute(
                "SELECT id FROM character_versions WHERE character_slug=? AND version=?",
                (cdir.name, version),
            ).fetchone()
            if existing is None:
                conn.execute(
                    "INSERT INTO character_versions (character_slug, version, status, dir, notes, created_at) "
                    "VALUES (?,?,?,?,?,?)",
                    (cdir.name, version, vmeta.get("status", "draft"), rel(vdir), vmeta.get("notes", ""), db.now()),
                )
                existing = conn.execute(
                    "SELECT id FROM character_versions WHERE character_slug=? AND version=?",
                    (cdir.name, version),
                ).fetchone()
            vid = existing["id"]
            for f in sorted(vdir.rglob("*")):
                if f.suffix.lower() not in IMAGE_EXT or f.name.startswith("."):
                    continue
                kind = "canon" if f.stem == "canon" else (f.parent.name if f.parent != vdir else "details")
                r = rel(f)
                if conn.execute("SELECT 1 FROM character_assets WHERE path=?", (r,)).fetchone():
                    continue
                conn.execute(
                    "INSERT INTO character_assets (version_id, kind, label, path, status, created_at) "
                    "VALUES (?,?,?,?,?,?)",
                    (vid, kind, f.stem, r, "kept", db.now()),
                )
                added += 1
        canon = meta.get("canon_version")
        if canon:
            db.update(conn, "characters", cdir.name, {"canon_version": int(canon)}, reason="character.yaml")
        for ldir in sorted((cdir / "looks").glob("*")):
            if ldir.name.startswith("."):      # .supprimees : tenues retirées, jamais une tenue
                continue
            if ldir.is_dir():
                desc_file = ldir / "look.md"
                desc = desc_file.read_text(encoding="utf-8") if desc_file.is_file() else ""
                conn.execute(
                    "INSERT OR IGNORE INTO looks (character_slug, slug, description, dir) VALUES (?,?,?,?)",
                    (cdir.name, ldir.name, desc, rel(ldir)),
                )
    return added


def _read_character_yaml(cdir: Path) -> dict:
    f = cdir / "character.yaml"
    if not f.is_file():
        return {}
    import yaml
    return yaml.safe_load(f.read_text(encoding="utf-8")) or {}


def character_refs(conn: sqlite3.Connection, slug: str, version: int, look: str | None = None,
                   limit: int = 6) -> list[Path]:
    """Images de référence à envoyer au modèle : canon d'abord, puis le reste du pack."""
    v = character_version(conn, slug, version)
    assets = db.rows(conn.execute(
        "SELECT * FROM character_assets WHERE version_id=? AND status='kept' AND path IS NOT NULL",
        (v["id"],),
    ).fetchall())
    order = {k: i for i, k in enumerate(REF_KIND_ORDER)}
    assets.sort(key=lambda a: (order.get(a["kind"], 99), a["id"]))
    refs = [absp(a["path"]) for a in assets if absp(a["path"]) and absp(a["path"]).is_file()]
    if look:
        from . import look_sheets
        look_imgs = look_sheets.refs(conn, slug, look)
        # le canon reste en tête, la tenue passe juste après (sa feuille de référence d'abord)
        refs = refs[:1] + look_imgs[:2] + refs[1:]
    return refs[:limit]


def resume_text(conn: sqlite3.Connection, slug: str, version: int) -> str:
    """Le résumé visuel : le seul texte du personnage envoyé tel quel aux modèles d'image (60 à 120 mots)."""
    v = character_version(conn, slug, version)
    f = absp(v["dir"]) / "resume.md"
    return f.read_text(encoding="utf-8").strip() if f.is_file() else ""


def save_resume(conn: sqlite3.Connection, slug: str, version: int, text: str) -> None:
    v = character_version(conn, slug, version)
    if v["status"] != "draft":
        raise ProductionError("Une version validée ne se modifie plus : crée une nouvelle version")
    (absp(v["dir"]) / "resume.md").write_text(text.strip() + "\n", encoding="utf-8")
    db.log_event(conn, None, "casting", f"{slug} v{version} : résumé visuel mis à jour")


def adn_text(conn: sqlite3.Connection, slug: str, version: int) -> str:
    v = character_version(conn, slug, version)
    f = absp(v["dir"]) / "adn.md"
    return f.read_text(encoding="utf-8") if f.is_file() else ""


# --- Accord de Michael avant toute dépense -------------------------------------
# Chaque génération payante (crédits gratuits compris) attend son accord dans la
# régie, avec son coût estimé. Les vidéos passent déjà par la validation du plan
# vidéo (prompt, modèle, coût) : elles ne repassent pas par ici.

def _needs_approval(provider: str, cost: float, demo: bool, approved: bool) -> bool:
    if approved or demo or providers.simulated(provider):
        return False
    cfg = load_models().get("approval") or {}
    if not cfg.get("required", True):
        return False
    return cost > float(cfg.get("auto_under_usd", 0) or 0)


def _forbid_google_image(model_key: str) -> None:
    """Crédits Google = vidéo seulement : aucun chemin d'image ne part chez Vertex ou Google."""
    from . import image_models
    try:
        image_models.forbid_google(model_key)
    except image_models.ModelError as exc:
        raise ProductionError(str(exc)) from exc


def _free_model_of(r: dict) -> str | None:
    """Le modèle gratuit d'une demande de dépense, ou None si elle est payante."""
    from . import image_models
    mk = r.get("model_key") or ""
    return mk if image_models.is_free(mk) else None


def _free_quota_wait(conn: sqlite3.Connection, model: str) -> str | None:
    """Texte lisible si le quota du jour de ce fournisseur gratuit est épuisé, sinon None."""
    prov = model.split(":")[0]
    out = quota_out(conn).get(prov)
    if not out:
        return None
    label = (routing.models_cfg().get("providers") or {}).get(prov, {}).get("label", prov)
    return f"Quota gratuit du jour épuisé chez {label} : la génération reprend demain, ou change de modèle gratuit."


def _ensure_decided_by(conn: sqlite3.Connection) -> None:
    cols = {r[1] for r in conn.execute("PRAGMA table_info(spend_requests)")}
    if "decided_by" not in cols:
        conn.execute("ALTER TABLE spend_requests ADD COLUMN decided_by TEXT")


def free_without_accord() -> bool:
    """Règle de Michael : aucune génération, même gratuite, sans son go. Seul un réglage explicite
    (approval.free_without_accord: true dans models.yaml) laisse partir les brouillons gratuits seuls."""
    return bool((routing.models_cfg().get("approval") or {}).get("free_without_accord", False))


ASK_FREE = "Brouillon gratuit : il attend ton go."


def grant_free_spends(conn: sqlite3.Connection) -> int:
    """Une demande gratuite en attente (brouillon d'un fournisseur déclaré gratuit) n'a pas à attendre Michael :
    le code l'accorde (decided_by « code:gratuit ») et le worker la lance. Les demandes payantes restent en attente."""
    if not free_without_accord():
        return 0
    pend = [dict(r) for r in conn.execute("SELECT * FROM spend_requests WHERE status='pending'").fetchall()]
    ids, dups, seen = [], [], set()
    for r in pend:
        free = _free_model_of(r) if r["action"] in SPEND_MODEL_ARG else None
        if not free:
            continue
        twin = (r["action"], r["shot_id"], r["character_slug"], r["label"], r["model_key"])
        if twin in seen:   # même demande en double : une seule part, l'autre est écartée
            dups.append(r["id"])
            continue
        seen.add(twin)
        wait = _free_quota_wait(conn, free)
        if wait:   # quota épuisé : la demande reste visible avec sa raison, Michael peut changer de modèle gratuit
            if r["note"] != wait:
                conn.execute("UPDATE spend_requests SET note=? WHERE id=?", (wait, r["id"]))
                conn.commit()
            continue
        ids.append(r["id"])
    if not ids:
        return 0
    with db.tx(conn):
        _ensure_decided_by(conn)
        for i in dups:
            conn.execute("UPDATE spend_requests SET status='refused', decided_by='code:gratuit', decided_at=?, "
                         "note='doublon d une demande gratuite déjà lancée' WHERE id=? AND status='pending'", (db.now(), i))
        for i in ids:
            conn.execute("UPDATE spend_requests SET status='approved', decided_by='code:gratuit', decided_at=?, "
                         "note=COALESCE(note, 'accordée par le code : brouillon gratuit') WHERE id=? AND status='pending'",
                         (db.now(), i))
    return len(ids)


def _wait_free_quota(conn: sqlite3.Connection, action: str, args: dict, dedupe: str, label: str, model: str,
                     reason: str, *, detail: str = "", clip_slug: str | None = None,
                     character_slug: str | None = None, shot_id: int | None = None) -> dict:
    """Quota gratuit épuisé : la demande attend demain avec sa raison (le plan ne boucle pas). Elle reste visible
    pour que Michael puisse passer sur un autre modèle gratuit ; le code l'accorde seul dès que le quota revient."""
    res = _ask_spend(conn, action, args, dedupe, label, 0.0, {"provider": "gratuit"}, model, detail=detail,
                     clip_slug=clip_slug, character_slug=character_slug, shot_id=shot_id)
    conn.execute("UPDATE spend_requests SET note=? WHERE id=? AND status='pending'", (reason, res["spend_request"]))
    conn.commit()
    return {**res, "waiting": True, "message": reason}


def _ask_spend(conn: sqlite3.Connection, action: str, args: dict, dedupe: str, label: str, cost: float,
               mcfg: dict, model_key: str, *, detail: str = "", clip_slug: str | None = None,
               character_slug: str | None = None, shot_id: int | None = None) -> dict:
    """Enregistre la demande (une seule fois) et renvoie son état, sans rien lancer."""
    key = f"{action}:{dedupe}"
    row = db.row(conn.execute(
        "SELECT * FROM spend_requests WHERE dedupe=? AND status IN ('pending','approved','refused') "
        "ORDER BY id DESC LIMIT 1", (key,)).fetchone())
    if row is None:
        provider = mcfg.get("provider", "fal")
        with db.tx(conn):
            cur = conn.execute(
                "INSERT INTO spend_requests (action, args, dedupe, label, detail, clip_slug, character_slug, shot_id, "
                "model_key, provider, est_usd, funding, status, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (action, json.dumps(args), key, label, detail[:2000] or None, clip_slug, character_slug, shot_id,
                 model_key, provider, round(cost, 4), credits.funding_for(conn, provider, cost), "pending", db.now()))
            db.log_event(conn, clip_slug, "depense", f"À valider : {label} ({cost:.2f} $)")
        row = db.row(conn.execute("SELECT * FROM spend_requests WHERE id=?", (cur.lastrowid,)).fetchone())
    msg = {"pending": "en attente de l'accord de Michael",
           "approved": "accordée, lancement au prochain tour du worker",
           "refused": "refusée par Michael : change la demande (prompt, image) avant de la reproposer"}[row["status"]]
    return {"spend_request": row["id"], "status": row["status"], "est_usd": row["est_usd"],
            "funding": row["funding"], "message": f"Dépense {msg} ({row['est_usd']:.2f} $)"}


def _hash(*parts: Any) -> str:
    return hashlib.sha1(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()[:12]


def spend_requests(conn: sqlite3.Connection, status: str = "pending") -> list[dict]:
    if status == "pending":
        grant_free_spends(conn)   # les demandes gratuites déjà en base ne restent pas en attente
    rows = conn.execute("SELECT * FROM spend_requests WHERE status=? ORDER BY id", (status,)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["model_label"] = (routing.models_cfg()["models"].get(d["model_key"]) or {}).get("label", d["model_key"])
        if ":" in (d["model_key"] or ""):
            from . import image_models
            try:
                d["model_label"] = image_models.get(d["model_key"])["label"]
            except image_models.ModelError:
                pass
        d["free"] = ":" in (d["model_key"] or "") or not d["est_usd"]
        if d["shot_id"]:
            sh = conn.execute("SELECT num FROM shots WHERE id=?", (d["shot_id"],)).fetchone()
            d["shot_num"] = sh["num"] if sh else None
        out.append(d)
    return out


def quota_out(conn: sqlite3.Connection) -> dict[str, dict]:
    """Fournisseurs gratuits dont le quota du jour est épuisé : un échec « quota » depuis minuit UTC
    (heure de remise à zéro de Cloudflare), sans réussite du même fournisseur après."""
    from datetime import datetime, timezone
    day = datetime.now(timezone.utc).strftime("%Y-%m-%dT00:00:00Z")
    out: dict[str, dict] = {}
    for r in conn.execute("SELECT model_key, error, created_at FROM assets WHERE status='failed' AND error LIKE '%quota%' "
                          "AND created_at>=? ORDER BY created_at", (day,)):
        mk = r["model_key"] or ""
        if ":" in mk:
            out[mk.split(":")[0]] = {"since": r["created_at"], "error": r["error"]}
    for prov, v in list(out.items()):
        if conn.execute("SELECT 1 FROM assets WHERE model_key LIKE ? AND status!='failed' AND created_at>? LIMIT 1",
                        (prov + ":%", v["since"])).fetchone():
            del out[prov]
    return out


SPEND_MODEL_ARG = {"image": "model", "element_image": "model", "character_asset": "model_key"}


def change_spend_model(conn: sqlite3.Connection, request_id: int, model_id: str) -> dict:
    """Michael passe une dépense en attente sur un autre modèle gratuit (quota épuisé chez le premier)."""
    from . import image_models
    r = db.row(conn.execute("SELECT * FROM spend_requests WHERE id=? AND status='pending'", (request_id,)).fetchone())
    if r is None:
        raise ProductionError("Cette demande n'est plus en attente")
    if r["action"] not in SPEND_MODEL_ARG:
        raise ProductionError("Le modèle de cette demande ne se change pas ici")
    try:
        m = image_models.check(model_id)
    except image_models.ModelError as exc:
        raise ProductionError(str(exc)) from exc
    if not m["free"]:
        raise ProductionError("Ici, on ne passe que sur un modèle gratuit ; un modèle payant se choisit dans le plan")
    args = json.loads(r["args"])
    args[SPEND_MODEL_ARG[r["action"]]] = model_id
    old = image_models.get(r["model_key"])["label"] if image_models.is_free(r["model_key"] or "") else (r["model_key"] or "")
    label = r["label"].replace(old, m["label"]) if old and old in (r["label"] or "") else r["label"]
    with db.tx(conn):
        conn.execute("UPDATE spend_requests SET args=?, model_key=?, provider='gratuit', est_usd=0, label=? WHERE id=?",
                     (json.dumps(args), model_id, label, request_id))
        db.log_event(conn, r["clip_slug"], "depense", f"{label} : passé sur {m['label']}")
    return {"ok": True, "label": label}


def decide_spend(conn: sqlite3.Connection, ids: list[int], decision: str, note: str = "") -> int:
    """Michael accorde (le worker lance) ou refuse une ou plusieurs dépenses."""
    if decision not in ("approve", "refuse"):
        raise ProductionError(f"Décision inconnue : {decision}")
    n = 0
    with db.tx(conn):
        for i in ids:
            r = conn.execute("SELECT * FROM spend_requests WHERE id=? AND status='pending'", (i,)).fetchone()
            if r is None:
                continue
            conn.execute("UPDATE spend_requests SET status=?, note=?, decided_at=? WHERE id=?",
                         ("approved" if decision == "approve" else "refused", note or None, db.now(), i))
            if decision == "refuse" and r["action"] == "image_hd" and r["shot_id"]:
                # pas de HD : le visuel validé sert tel quel pour la vidéo
                db.update_where(conn, "shots", "id=? AND status='hd_todo'", (r["shot_id"],), {"status": "prompt_todo"},
                                by="michael", reason="HD refusée : le visuel validé sert tel quel")
            if decision == "refuse" and r["action"] == "image" and r["shot_id"] and note:
                db.add_note(conn, r["shot_id"], "michael", f"Visuel refusé avant génération : {note}")
            n += 1
    return n


def run_approved_spend(conn: sqlite3.Connection) -> int:
    """Worker : lance les dépenses accordées par Michael."""
    from . import elements
    actions = {"image": launch_image, "image_hd": launch_image_hd, "canon_hd": launch_canon_hd,
               "character_asset": launch_character_asset, "element_image": elements.launch_image}
    done = 0
    grant_free_spends(conn)
    for r in conn.execute("SELECT * FROM spend_requests WHERE status='approved' ORDER BY id").fetchall():
        free = _free_model_of(dict(r))
        wait = _free_quota_wait(conn, free) if free else None
        if wait:   # quota gratuit épuisé : on ne boucle pas, la demande attend le lendemain
            if r["note"] != wait:
                conn.execute("UPDATE spend_requests SET note=? WHERE id=?", (wait, r["id"]))
                conn.commit()
            continue
        try:
            actions[r["action"]](conn, **json.loads(r["args"]), approved=True)
            conn.execute("UPDATE spend_requests SET status='done' WHERE id=?", (r["id"],))
            done += 1
        except Exception as exc:  # noqa: BLE001 - l'échec est montré à Michael
            conn.execute("UPDATE spend_requests SET status='failed', note=? WHERE id=?", (str(exc)[:500], r["id"]))
            db.log_event(conn, r["clip_slug"], "error", f"{r['label']} : {exc}")
    return done


def launch_character_asset(conn: sqlite3.Connection, slug: str, version: int, kind: str,
                           label: str, prompt: str, ref_paths: list[str] | None = None,
                           model_key: str | None = None, approved: bool = False) -> dict:
    """Génère une image du pack de référence (agent casting)."""
    v = character_version(conn, slug, version)
    if v["status"] != "draft":
        raise ProductionError(f"{slug} v{version} est {v['status']} : on ne modifie qu'une version brouillon")
    cfg = load_models()
    from . import image_models
    if not model_key and kind in ("canon", "canon_body") and v.get("canon_model"):
        model_key = v["canon_model"]                       # le modèle choisi par Michael pour la canon
    paid_key = routing.pick_model("casting")
    if not model_key:
        model_key = paid_key if providers.simulated(routing.model(paid_key).get("provider", "fal")) \
            else image_models.default("personnage")
    if not model_key:
        raise ProductionError("Aucun modèle d'image branché (page Fournisseurs)")
    _forbid_google_image(model_key)
    free_model = model_key if image_models.is_free(model_key) else None
    key = paid_key if free_model else model_key
    mcfg = routing.model(key)
    if not free_model and not providers.simulated(mcfg.get("provider", "fal")):
        try:
            image_models.check(key)
        except image_models.ModelError as exc:
            raise ProductionError(str(exc)) from exc
    if ref_paths:
        refs = [Path(p) if Path(p).is_absolute() else studio() / p for p in ref_paths]
    else:
        # la canon de la version en cours prime ; sinon celle de la version validée
        own_canon = conn.execute("SELECT 1 FROM character_assets WHERE version_id=? AND kind='canon' "
                                 "AND status='kept'", (v["id"],)).fetchone()
        ch = conn.execute("SELECT canon_version FROM characters WHERE slug=?", (slug,)).fetchone()
        base_version = version if own_canon or not (ch and ch["canon_version"]) else ch["canon_version"]
        refs = character_refs(conn, slug, base_version, limit=int(mcfg.get("max_refs", 6)))
    if free_model:
        # fournisseur déclaré gratuit dans models.yaml : aucune facture possible, le brouillon part sans accord
        wait = None if approved else (_free_quota_wait(conn, free_model) or (None if free_without_accord() else ASK_FREE))
        if wait:
            return _wait_free_quota(conn, "character_asset",
                                    {"slug": slug, "version": version, "kind": kind, "label": label, "prompt": prompt,
                                     "ref_paths": ref_paths, "model_key": free_model},
                                    _hash(slug, version, kind, label, prompt, ref_paths, free_model),
                                    f"{slug} v{version} : {ref_kind_label(kind)} « {label} » ({image_models.get(free_model)['label']}, gratuit)",
                                    free_model, wait, detail=prompt, character_slug=slug)
        return _launch_free_character(conn, v, kind, label, prompt, [p for p in refs if p.is_file()], free_model)
    image_urls = [fal.to_data_uri(p) for p in refs if p.is_file()]
    payload = routing.build_payload(mcfg, prompt=prompt, image_urls=image_urls, mode="final",
                                    aspect_ratio=_casting_aspect(kind))
    cost = routing.estimate_cost(mcfg, mode="final")
    if _needs_approval(mcfg.get("provider", "fal"), cost, False, approved):
        return _ask_spend(conn, "character_asset",
                          {"slug": slug, "version": version, "kind": kind, "label": label, "prompt": prompt,
                           "ref_paths": ref_paths, "model_key": key},
                          _hash(slug, version, kind, label, prompt, ref_paths, key),
                          f"{slug} v{version} : {ref_kind_label(kind)} « {label} »", cost, mcfg, key,
                          detail=prompt, character_slug=slug)
    sub = providers.submit(mcfg, payload, kind="image", label=f"{slug} {kind} {label}")
    out = absp(v["dir"]) / kind / f"{slugify(label)}-{sub['request_id'][-6:]}.png"
    with db.tx(conn):
        cur = conn.execute(
            "INSERT INTO character_assets (version_id, kind, label, path, prompt, model_key, cost_usd, funding, status, "
            "created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (v["id"], kind, label, rel(out), prompt, key, cost,
             credits.funding_for(conn, mcfg.get("provider", "fal"), cost), "generating", db.now()),
        )
        _insert_job(conn, "character_assets", cur.lastrowid, mcfg["endpoint"], sub, out)
    return {"asset_id": cur.lastrowid, "request_id": sub["request_id"], "refs": [rel(p) for p in refs], "cost_usd": cost}


FREE_CHAR_SIZE = {"canon": (896, 1152), "canon_body": (768, 1344), "turnaround": (1344, 768), "fullbody": (768, 1344)}


def _launch_free_character(conn: sqlite3.Connection, v: dict, kind: str, label: str, prompt: str,
                           refs: list[Path], model: str = "cloudflare:klein-9b") -> dict:
    """Image de personnage gratuite, sur le modèle choisi par Michael."""
    out = absp(v["dir"]) / kind / f"{slugify(label) or kind}-{db.now()[11:19].replace(':', '')}.png"
    with db.tx(conn):
        cur = conn.execute(
            "INSERT INTO character_assets (version_id, kind, label, path, prompt, model_key, cost_usd, funding, status, "
            "created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (v["id"], kind, label, rel(out), prompt, model, 0, "free", "generating", db.now()))
    asset_id = cur.lastrowid
    w, h = FREE_CHAR_SIZE.get(kind, (1024, 1024))
    if BACKGROUND:
        import threading
        threading.Thread(target=_run_free_character, args=(asset_id, prompt, refs[:4], out, w, h, model),
                         daemon=True).start()
    else:
        _run_free_character(asset_id, prompt, refs[:4], out, w, h, model)
    return {"asset_id": asset_id, "cost_usd": 0, "free": True, "refs": [rel(p) for p in refs[:4]]}


def _run_free_character(asset_id: int, prompt: str, refs: list[Path], out: Path, w: int, h: int,
                        model: str = "cloudflare:klein-9b") -> None:
    from . import image_models
    conn = db.connect()
    try:
        image_models.run_free(model, prompt, refs, out, w, h)
    except image_models.ModelError as exc:
        conn.execute("UPDATE character_assets SET status='failed', error=? WHERE id=?", (str(exc)[:2000], asset_id))
        conn.commit()
        return
    conn.execute("UPDATE character_assets SET status='proposed', model_key=? WHERE id=?", (model, asset_id))
    conn.commit()


def _casting_aspect(kind: str) -> str:
    return {"fullbody": "9:16", "canon_body": "9:16", "turnaround": "16:9"}.get(kind, "3:4")


def review_character_asset(conn: sqlite3.Connection, asset_id: int, decision: str) -> None:
    """decision : keep, reject ou canon (devient l'image canon de la version)."""
    a = db.row(conn.execute("SELECT * FROM character_assets WHERE id=?", (asset_id,)).fetchone())
    if a is None:
        raise ProductionError(f"Image de référence inconnue : {asset_id}")
    if decision == "reject":
        conn.execute("UPDATE character_assets SET status='rejected' WHERE id=?", (asset_id,))
        return
    if decision == "keep":
        conn.execute("UPDATE character_assets SET status='kept' WHERE id=?", (asset_id,))
        return
    if decision == "canon_body":
        make_canon(conn, asset_id, "canon_body")   # échange de rôle, sans copie
        return
    if decision == "canon":
        src = absp(a["path"])
        v = db.row(conn.execute("SELECT * FROM character_versions WHERE id=?", (a["version_id"],)).fetchone())
        vdir = absp(v["dir"])
        dest = vdir / f"canon{src.suffix.lower()}"
        with db.tx(conn):
            # l'ancienne canon et les autres candidates deviennent de simples images « détails »
            others = conn.execute(
                "SELECT id, path, status, parent_id FROM character_assets WHERE version_id=? AND kind='canon' AND id!=?",
                (v["id"], asset_id),
            ).fetchall()
            for o in others:
                if o["status"] != "kept":
                    # candidate non retenue (canon HD en attente, autre proposition) : écartée, pas versée au pack
                    conn.execute("UPDATE character_assets SET status='rejected' WHERE id=?", (o["id"],))
                    continue
                op = absp(o["path"])
                new_path = o["path"]
                if op and op.is_file() and op.resolve() == dest.resolve():
                    archived = vdir / "details" / f"ancienne-canon-{o['id']}{op.suffix}"
                    archived.parent.mkdir(parents=True, exist_ok=True)
                    op.rename(archived)
                    new_path = rel(archived)
                # une ancienne canon n'est plus utilisée comme référence tant que Michael ne la regarde pas
                conn.execute(
                    "UPDATE character_assets SET kind='details', path=?, "
                    "status=CASE WHEN status='kept' THEN 'proposed' ELSE status END WHERE id=?",
                    (new_path, o["id"]),
                )
            for stale in vdir.glob("canon.*"):
                if stale.resolve() != src.resolve():
                    archived = vdir / "details" / f"ancienne-canon-{stale.stem}-{asset_id}{stale.suffix}"
                    archived.parent.mkdir(parents=True, exist_ok=True)
                    stale.rename(archived)
            if src.resolve() != dest.resolve():
                src.rename(dest)
            conn.execute(
                "UPDATE character_assets SET kind='canon', label='canon', path=?, status='kept' WHERE id=?",
                (rel(dest), asset_id),
            )
            _advance_canon(conn, a["version_id"])
        return
    raise ProductionError(f"Décision inconnue : {decision}")


def validate_character_version(conn: sqlite3.Connection, slug: str, version: int) -> None:
    """Michael seulement : la version devient la canon du personnage."""
    v = character_version(conn, slug, version)
    has_canon = conn.execute(
        "SELECT 1 FROM character_assets WHERE version_id=? AND kind='canon' AND status='kept'", (v["id"],)
    ).fetchone()
    if not has_canon:
        raise ProductionError("Impossible de valider : la version n'a pas d'image canon")
    with db.tx(conn):
        db.update(conn, "character_versions", v["id"], {"status": "validated"}, by="michael", reason="version validée")
        db.update(conn, "characters", slug, {"canon_version": version}, by="michael", reason="version validée")
        db.log_event(conn, None, "casting", f"{slug} v{version} validée et devient la canon")


def character_snapshot(conn: sqlite3.Connection, slug: str) -> dict:
    ch = db.row(conn.execute("SELECT * FROM characters WHERE slug=?", (slug,)).fetchone())
    if ch is None:
        raise ProductionError(f"Personnage inconnu : {slug}")
    versions = db.rows(conn.execute(
        "SELECT * FROM character_versions WHERE character_slug=? ORDER BY version DESC", (slug,)
    ).fetchall())
    for v in versions:
        v["assets"] = db.rows(conn.execute(
            "SELECT * FROM character_assets WHERE version_id=? ORDER BY kind, id", (v["id"],)
        ).fetchall())
        for a in v["assets"]:
            if str(a.get("remote_url") or "").startswith("data:"):
                a["remote_url"] = None
        # un fichier disparu du disque ne s'affiche pas en image cassée (la ligne reste en base)
        v["missing_files"] = [a["path"] for a in v["assets"] if a.get("path") and not absp(a["path"]).is_file()]
        v["assets"] = [a for a in v["assets"] if not (a.get("path") and not absp(a["path"]).is_file())]
        adn = absp(v["dir"]) / "adn.md"
        v["adn"] = adn.read_text(encoding="utf-8") if adn.is_file() else ""
        res = absp(v["dir"]) / "resume.md"
        v["resume"] = res.read_text(encoding="utf-8").strip() if res.is_file() else ""
        v["generating"] = sum(1 for a in v["assets"] if a["status"] == "generating")
        v["essais"] = version_essais(absp(v["dir"]))
    ch["versions"] = versions
    ch["clips"] = db.rows(conn.execute(
        "SELECT clip_slug, version, look_slug FROM castings WHERE character_slug=?", (slug,)
    ).fetchall())
    looks = db.rows(conn.execute("SELECT * FROM looks WHERE character_slug=? ORDER BY slug", (slug,)).fetchall())
    from . import look_sheets
    for lk in looks:
        lk.update(look_sheets.view(conn, lk))
        lk["images"] = ([lk["sheet"]["path"]] if lk["sheet"] else []) + [p["path"] for p in lk["photos"]]
        lk["clips"] = [c["clip_slug"] for c in ch["clips"] if c["look_slug"] == lk["slug"]]
    ch["looks"] = looks
    from . import image_models
    ch["image_models"] = {t: image_models.options(t) for t in ("personnage", "feuille_tenue")}
    hd_key = routing.pick_model("canon_hd")
    hd_cfg = routing.model(hd_key)
    ch["canon_hd"] = {"cost_usd": round(routing.estimate_cost(hd_cfg, mode="final"), 3), "model": hd_cfg.get("label", hd_key),
                      "usable": routing.provider_usable(hd_cfg.get("provider", "fal")) and hd_cfg.get("provider") != "vertex"}
    ch["spend"] = spend_requests(conn, "pending")
    ch["spend"] = [r for r in ch["spend"] if r["character_slug"] == slug]
    return ch


VIDEO_EXT = {".mp4", ".mov", ".webm"}


def version_essais(vdir: Path) -> list[dict]:
    """Tout ce qui a été produit pour une version hors du pack : tests, essais, vidéos.
    Rangé dans <version>/essais/, avec une légende par fichier dans legendes.json."""
    edir = vdir / "essais"
    if not edir.is_dir():
        return []
    caps = {}
    if (edir / "legendes.json").is_file():
        caps = json.loads((edir / "legendes.json").read_text(encoding="utf-8"))
    out = []
    for p in sorted(edir.iterdir()):
        ext = p.suffix.lower()
        if ext in IMAGE_EXT or ext in VIDEO_EXT:
            out.append({"path": rel(p), "type": "video" if ext in VIDEO_EXT else "image", "caption": caps.get(p.name, "")})
    return out


def save_adn(conn: sqlite3.Connection, slug: str, version: int, text: str) -> None:
    """Michael corrige la fiche du personnage (texte ajouté à chaque demande d'image)."""
    v = character_version(conn, slug, version)
    if v["status"] != "draft":
        raise ProductionError("Une version validée ne se modifie plus : crée une nouvelle version")
    (absp(v["dir"]) / "adn.md").write_text(text.strip() + "\n", encoding="utf-8")
    db.log_event(conn, None, "casting", f"{slug} v{version} : fiche mise à jour")


def create_look(conn: sqlite3.Connection, slug: str, name: str, description: str = "",
                clip_slug: str | None = None) -> dict:
    """Une tenue : qui la porte (slug du personnage), un nom, une description, des photos.

    Créée pour un clip (clip_slug) ou tenue signature du personnage (sans clip). Elle se cite
    partout avec @personnage-tenue, y compris dans un autre clip, sans rien rattacher."""
    if not conn.execute("SELECT 1 FROM characters WHERE slug=?", (slug,)).fetchone():
        raise ProductionError(f"Personnage inconnu : {slug}")
    lslug = slugify(name)
    if not lslug:
        raise ProductionError("Donne un nom à la tenue")
    if conn.execute("SELECT 1 FROM looks WHERE character_slug=? AND slug=?", (slug, lslug)).fetchone():
        raise ProductionError(f"@{look_key(slug, lslug)} existe déjà : réutilise-la, ou donne un autre nom "
                              f"(ex. {lslug}-hiver)")
    ldir = studio() / "characters" / slug / "looks" / lslug
    ldir.mkdir(parents=True, exist_ok=True)
    (ldir / "look.md").write_text(f"# {name}\n\n{description.strip()}\n", encoding="utf-8")
    conn.execute("INSERT INTO looks (character_slug, slug, description, dir, clip_slug, name) VALUES (?,?,?,?,?,?)",
                 (slug, lslug, description.strip() or name, rel(ldir), clip_slug, name.strip()))
    db.log_event(conn, clip_slug, "casting", f"Tenue @{look_key(slug, lslug)} créée")
    return {"slug": lslug, "key": look_key(slug, lslug), "dir": rel(ldir)}


def move_look(conn: sqlite3.Connection, slug: str, look: str, new_slug: str) -> str:
    """Change le porteur d'une tenue : la référence @ change, et chaque plan qui la citait est réécrit."""
    lk = conn.execute("SELECT * FROM looks WHERE character_slug=? AND slug=?", (slug, look)).fetchone()
    if lk is None:
        raise ProductionError(f"Tenue inconnue : {look}")
    if new_slug == slug:
        return look_key(slug, look)
    if not conn.execute("SELECT 1 FROM characters WHERE slug=?", (new_slug,)).fetchone():
        raise ProductionError(f"Personnage inconnu : {new_slug}")
    if conn.execute("SELECT 1 FROM looks WHERE character_slug=? AND slug=?", (new_slug, look)).fetchone():
        raise ProductionError(f"@{look_key(new_slug, look)} existe déjà")
    old_key, new_key = look_key(slug, look), look_key(new_slug, look)
    old_dir = absp(lk["dir"])
    new_dir = studio() / "characters" / new_slug / "looks" / look
    new_dir.parent.mkdir(parents=True, exist_ok=True)
    with db.tx(conn):
        if old_dir and old_dir.is_dir() and not new_dir.exists():
            old_dir.rename(new_dir)
        conn.execute("UPDATE looks SET character_slug=?, dir=? WHERE id=?", (new_slug, rel(new_dir), lk["id"]))
        n = 0
        for sh in conn.execute("SELECT id, description, detail, looks FROM shots WHERE description LIKE ? OR detail LIKE ? "
                               "OR looks LIKE ?", (f"%@{old_key}%", f"%@{old_key}%", f'%"{look}"%')).fetchall():
            looks = json.loads(sh["looks"] or "{}")
            if looks.get(slug) == look:
                looks.pop(slug); looks[new_slug] = look
            db.update(conn, "shots", sh["id"], {
                "description": (sh["description"] or "").replace(f"@{old_key}", f"@{new_key}"),
                "detail": (sh["detail"] or "").replace(f"@{old_key}", f"@{new_key}"),
                "looks": json.dumps(looks) if looks else None}, reason=f"tenue déplacée : @{old_key} devient @{new_key}")
            n += 1
        conn.execute("UPDATE castings SET look_slug=NULL WHERE character_slug=? AND look_slug=?", (slug, look))
        db.log_event(conn, lk["clip_slug"], "casting", f"Tenue @{old_key} portée désormais par {new_slug} : @{new_key} ({n} plan(s) réécrit(s))")
    from . import elements
    for (sid,) in conn.execute("SELECT id FROM shots WHERE description LIKE ? OR detail LIKE ?",
                               (f"%@{new_key}%", f"%@{new_key}%")).fetchall():
        elements.link_mentions(conn, sid)   # le nouveau porteur joue dans ces plans
    return new_key


def delete_look(conn: sqlite3.Connection, slug: str, look: str) -> dict:
    """Michael supprime une tenue (R-E5).

    Elle sort des castings et des plans qui la portaient ; le texte des plans n'est pas
    réécrit (le @ qui reste est signalé). Les photos et feuilles ne sont pas détruites :
    le dossier part dans looks/.supprimees/."""
    lk = db.row(conn.execute("SELECT * FROM looks WHERE character_slug=? AND slug=?", (slug, look)).fetchone())
    if lk is None:
        raise ProductionError(f"Tenue inconnue : {look}")
    key = look_key(slug, look)
    worn, cited = [], []
    with db.tx(conn):
        conn.execute("UPDATE castings SET look_slug=NULL WHERE character_slug=? AND look_slug=?", (slug, look))
        for sh in conn.execute("SELECT id, num, looks FROM shots WHERE looks LIKE ?", (f'%"{look}"%',)).fetchall():
            looks = json.loads(sh["looks"] or "{}")
            if looks.get(slug) != look:
                continue
            looks.pop(slug)
            db.update(conn, "shots", sh["id"], {"looks": json.dumps(looks) if looks else None},
                      reason=f"tenue @{key} supprimée")
            worn.append(sh["num"])
        cited = [r["num"] for r in conn.execute(
            "SELECT num FROM shots WHERE deleted_at IS NULL AND (LOWER(description) LIKE ? OR LOWER(detail) LIKE ?) "
            "ORDER BY num", (f"%@{key}%", f"%@{key}%")).fetchall()]
        conn.execute("DELETE FROM look_images WHERE look_id=?", (lk["id"],))
        conn.execute("DELETE FROM looks WHERE id=?", (lk["id"],))
        db.log_event(conn, lk["clip_slug"], "casting", f"Tenue @{key} supprimée"
                     + (f" (encore citée dans les plans {', '.join(map(str, cited))})" if cited else ""))
    src = absp(lk["dir"]) if lk.get("dir") else None
    kept = None
    if src and src.is_dir():
        dest = src.parent / ".supprimees" / f"{look}-{db.now().replace(':', '').replace('-', '')}"
        dest.parent.mkdir(parents=True, exist_ok=True)
        src.rename(dest)
        kept = rel(dest)
    return {"key": key, "worn": worn, "cited": cited, "kept": kept}


def clip_looks(conn: sqlite3.Connection, clip_slug: str) -> list[dict]:
    """Les tenues d'un clip : créées pour lui, ou citées dans ses plans (même venues d'un autre clip)."""
    text = " ".join(f"{r['description'] or ''} {r['detail'] or ''}".lower() for r in
                    conn.execute("SELECT description, detail FROM shots WHERE clip_slug=?", (clip_slug,)).fetchall())
    used = set()
    for r in conn.execute("SELECT looks FROM shots WHERE clip_slug=? AND looks IS NOT NULL", (clip_slug,)).fetchall():
        for c, l in json.loads(r["looks"]).items():
            used.add(look_key(c, l))
    out = []
    for lk in studio_looks(conn):
        cited = f"@{lk['slug']}" in text or lk["slug"] in used
        if lk["clip"] == clip_slug or cited:
            out.append({**lk, "cited": cited, "here": lk["clip"] == clip_slug})
    return out


def update_look(conn: sqlite3.Connection, slug: str, look: str, description: str) -> None:
    """Michael précise la description d'une tenue (ce qui doit être identique d'un plan à l'autre)."""
    lk = conn.execute("SELECT dir FROM looks WHERE character_slug=? AND slug=?", (slug, look)).fetchone()
    if lk is None:
        raise ProductionError(f"Tenue inconnue : {look}")
    conn.execute("UPDATE looks SET description=? WHERE character_slug=? AND slug=?", (description.strip(), slug, look))
    f = absp(lk["dir"]) / "look.md"
    f.write_text(f"# {look}\n\n{description.strip()}\n", encoding="utf-8")


def look_key(character_slug: str, look_slug: str) -> str:
    """La référence @ d'une tenue : personnage-tenue (ex. @jj-bureau)."""
    return f"{character_slug}-{look_slug}"


def studio_looks(conn: sqlite3.Connection) -> list[dict]:
    """Toutes les tenues, citables avec @personnage-tenue dans les plans."""
    from . import look_sheets
    out = []
    for lk in db.rows(conn.execute("SELECT l.*, c.name AS cname FROM looks l JOIN characters c ON c.slug=l.character_slug "
                                   "ORDER BY c.name, l.slug").fetchall()):
        v = look_sheets.view(conn, lk)
        imgs = ([v["sheet"]["path"]] if v["sheet"] else []) + [p["path"] for p in v["photos"]]
        out.append({"slug": look_key(lk["character_slug"], lk["slug"]), "character": lk["character_slug"],
                    "character_name": lk["cname"], "clip": lk["clip_slug"],
                    "look": lk["slug"], "name": f"{lk['cname']} · {(lk['name'] or lk['slug'].replace('-', ' '))}",
                    "description": lk["description"] or "", "images": imgs,
                    "thumb": imgs[0] if imgs else None,
                    "sent": "feuille" if v["sheet"] else "tenue" if imgs else None, **v})
    return out


def shot_look(conn: sqlite3.Connection, shot: dict, character_slug: str, casting: dict | None) -> str | None:
    """La tenue d'un personnage dans un plan : celle citée dans le plan, sinon celle du casting du clip."""
    looks = shot.get("looks")
    looks = json.loads(looks) if isinstance(looks, str) and looks else (looks or {})
    return looks.get(character_slug) or (casting or {}).get("look_slug")


def add_look_image(conn: sqlite3.Connection, slug: str, look: str, src: str | Path) -> str:
    lk = conn.execute("SELECT dir FROM looks WHERE character_slug=? AND slug=?", (slug, look)).fetchone()
    if lk is None:
        raise ProductionError(f"Tenue inconnue : {look}")
    src = Path(src)
    if src.suffix.lower() not in IMAGE_EXT:
        raise ProductionError("Une photo de tenue doit être une image (png, jpg, webp)")
    dest = _free_name(absp(lk["dir"]) / f"{slugify(src.stem) or 'photo'}{src.suffix.lower()}")
    shutil.copy(src, dest)
    from . import look_sheets
    full = db.row(conn.execute("SELECT * FROM looks WHERE character_slug=? AND slug=?", (slug, look)).fetchone())
    look_sheets.add_photo(conn, full, dest)
    return rel(dest)


# --- Personnages : parcours dans la régie -----------------------------------------
#
# 1. Michael dépose le brouillon de la canon (une image qu'il a faite ailleurs).
# 2. La canon HD est générée automatiquement par agrandissement fidèle.
# 3. Michael compare brouillon et HD côte à côte, puis valide la HD, la fait
#    refaire, ou garde le brouillon tel quel.
# 4. Michael écrit ses instructions et lance le pack : l'agent directeur-casting
#    génère les autres images (angles, silhouette, expressions, lumières...).
# 5. Michael garde ou rejette chaque image (avec un commentaire), relance si besoin,
#    puis valide la version.

def new_character(conn: sqlite3.Connection, name: str, notes: str = "") -> dict:
    if not name.strip():
        raise ProductionError("Donne un nom au personnage")
    slug = slugify(name)
    if conn.execute("SELECT 1 FROM characters WHERE slug=?", (slug,)).fetchone():
        raise ProductionError(f"Le personnage {name} existe déjà")
    create_character(conn, slug, name.strip(), notes)
    new_character_version(conn, slug)
    return character_snapshot(conn, slug)


def _draft_version(conn: sqlite3.Connection, slug: str, version: int) -> dict:
    v = character_version(conn, slug, version)
    if v["status"] != "draft":
        raise ProductionError(f"{slug} v{version} est validée : crée une nouvelle version pour la faire évoluer")
    return v


def upload_canon_draft(conn: sqlite3.Connection, slug: str, version: int, src: str | Path) -> dict:
    """Michael dépose le brouillon de la canon ; la canon HD part aussitôt."""
    v = _draft_version(conn, slug, version)
    src = Path(src)
    if src.suffix.lower() not in IMAGE_EXT:
        raise ProductionError("Le brouillon de la canon doit être une image (png, jpg, webp)")
    vdir = absp(v["dir"])
    dest = _free_name(vdir / "brouillons" / f"canon-brouillon{src.suffix.lower()}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(src, dest)
    with db.tx(conn):
        conn.execute("UPDATE character_assets SET status='rejected' WHERE version_id=? AND kind='canon_draft' "
                     "AND status='kept'", (v["id"],))
        cur = conn.execute(
            "INSERT INTO character_assets (version_id, kind, label, path, status, created_at) VALUES (?,?,?,?,?,?)",
            (v["id"], "canon_draft", "brouillon canon", rel(dest), "kept", db.now()),
        )
        db.log_event(conn, None, "casting", f"{slug} v{version} : brouillon de canon déposé")
    draft_id = cur.lastrowid
    launch_canon_hd(conn, slug, version)
    return db.row(conn.execute("SELECT * FROM character_assets WHERE id=?", (draft_id,)).fetchone())


def _put_canon(conn: sqlite3.Connection, v: dict, src: Path) -> str:
    """La canon de la version devient `src` ; l'ancienne canon passe dans les détails (rien n'est perdu)."""
    vdir = absp(v["dir"])
    for old in conn.execute("SELECT * FROM character_assets WHERE version_id=? AND kind='canon' AND status='kept'",
                            (v["id"],)).fetchall():
        op = absp(old["path"])
        if op and op.is_file():
            archived = _free_name(vdir / "details" / f"ancienne-canon-{old['id']}{op.suffix}")
            archived.parent.mkdir(parents=True, exist_ok=True)
            op.rename(archived)
            conn.execute("UPDATE character_assets SET kind='details', path=?, label='ancienne canon' WHERE id=?",
                         (rel(archived), old["id"]))
        else:
            conn.execute("UPDATE character_assets SET status='rejected' WHERE id=?", (old["id"],))
    dest = vdir / f"canon{src.suffix.lower()}"
    shutil.copy(src, dest)
    return rel(dest)


def _advance_canon(conn: sqlite3.Connection, version_id: int) -> dict:
    """Après un choix de canon : la tête choisie, le directeur de casting fait le corps à partir d'elle ;
    les deux choisies, la canon est finie."""
    v = db.row(conn.execute("SELECT * FROM character_versions WHERE id=?", (version_id,)).fetchone())
    has = lambda k: conn.execute("SELECT 1 FROM character_assets WHERE version_id=? AND kind=? AND status='kept'",
                                 (version_id, k)).fetchone()
    if v.get("canon_status") in ("requested", "review"):
        db.update(conn, "character_versions", version_id,
                  {"canon_status": "done" if has("canon") and has("canon_body") else "requested"})
    return v


def make_canon(conn: sqlite3.Connection, asset_id: int, role: str = "canon") -> None:
    """Une image devient la canon tête (role=canon) ou la canon en pied (role=canon_body) ; l'ancienne
    reprend la place de celle-ci dans le pack. Aucune copie : les images échangent seulement leur rôle.
    Une candidate (proposée par le directeur de casting) est gardée au passage."""
    if role not in ("canon", "canon_body"):
        raise ProductionError("Rôle de canon : canon (tête) ou canon_body (en pied)")
    a = db.row(conn.execute("SELECT a.*, v.status AS vstatus, v.id AS vid FROM character_assets a "
                            "JOIN character_versions v ON v.id=a.version_id WHERE a.id=?", (asset_id,)).fetchone())
    if a is None or a["status"] not in ("kept", "proposed") or not a["path"]:
        raise ProductionError("Image inconnue")
    if a["vstatus"] != "draft":
        raise ProductionError("Une version validée ne se modifie plus : crée une nouvelle version")
    if a["kind"] == role and a["status"] == "kept":
        return
    back = a["kind"] if a["kind"] not in ("canon", "canon_body", "canon_draft") or a["status"] != "kept" else "sheet"
    with db.tx(conn):
        conn.execute("UPDATE character_assets SET kind=? WHERE version_id=? AND kind=? AND status='kept'",
                     (back if back not in ("canon", "canon_body") else "sheet", a["vid"], role))
        # les autres candidates de ce rôle sont écartées
        conn.execute("UPDATE character_assets SET status='rejected' WHERE version_id=? AND kind=? AND status='proposed' "
                     "AND id!=?", (a["vid"], role, asset_id))
        conn.execute("UPDATE character_assets SET kind=?, status='kept' WHERE id=?", (role, asset_id))
        v = _advance_canon(conn, a["vid"])
        db.log_event(conn, None, "casting", f"{v['character_slug']} v{v['version']} : canon "
                     f"{'tête' if role == 'canon' else 'en pied'} choisie par Michael")


def add_pack_images(conn: sqlite3.Connection, slug: str, version: int, kind: str, srcs: list,
                    label: str | None = None) -> list[dict]:
    """Michael dépose ses propres images dans le pack de référence : gardées telles quelles, sans génération."""
    if kind not in PACK_KINDS:
        raise ProductionError(f"Catégorie inconnue : {kind}")
    v = _draft_version(conn, slug, version)
    out = []
    with db.tx(conn):
        for src in srcs:
            src = Path(src)
            if src.suffix.lower() not in IMAGE_EXT:
                raise ProductionError("Une image est attendue (png, jpg, webp)")
            folder = "sheet" if kind in ("canon", "canon_body") else kind
            dest = _free_name(absp(v["dir"]) / folder / f"{slugify(src.stem) or folder}{src.suffix.lower()}")
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(src, dest)
            cur = conn.execute(
                "INSERT INTO character_assets (version_id, kind, label, path, status, created_at, comment) "
                "VALUES (?,?,?,?,?,?,?)", (v["id"], "sheet" if kind in ("canon", "canon_body") else kind, label or src.stem, rel(dest),
                                           "kept", db.now(), "image de Michael"))
            out.append(db.row(conn.execute("SELECT * FROM character_assets WHERE id=?", (cur.lastrowid,)).fetchone()))
        db.log_event(conn, None, "casting", f"{slug} v{version} : {len(out)} image(s) de Michael ajoutée(s) au pack ({kind})")
    if kind in ("canon", "canon_body") and out:
        make_canon(conn, out[-1]["id"], kind)   # la dernière image déposée comme canon le devient, sans copie
    return out


def set_asset_kind(conn: sqlite3.Connection, asset_id: int, kind: str) -> None:
    """Michael change la catégorie d'une image de son pack (feuille, angles, détails...)."""
    if kind not in PACK_KINDS or kind == "canon":
        raise ProductionError(f"Catégorie inconnue : {kind}")
    a = db.row(conn.execute("SELECT a.*, v.status AS vstatus FROM character_assets a JOIN character_versions v "
                            "ON v.id=a.version_id WHERE a.id=?", (asset_id,)).fetchone())
    if a is None:
        raise ProductionError("Image inconnue")
    if a["vstatus"] != "draft":
        raise ProductionError("Une version validée ne se modifie plus : crée une nouvelle version")
    conn.execute("UPDATE character_assets SET kind=? WHERE id=?", (kind, asset_id))


def draft_to_pack(conn: sqlite3.Connection, slug: str, version: int, asset_id: int, kind: str) -> dict:
    """Un brouillon déposé est pris tel quel : comme canon, ou dans une catégorie du pack. Pas de HD payante."""
    v = _draft_version(conn, slug, version)
    a = db.row(conn.execute("SELECT * FROM character_assets WHERE id=? AND version_id=?", (asset_id, v["id"])).fetchone())
    if a is None or not absp(a["path"]) or not absp(a["path"]).is_file():
        raise ProductionError("Brouillon introuvable")
    added = add_pack_images(conn, slug, version, kind, [absp(a["path"])], label=a["label"])
    conn.execute("UPDATE character_assets SET status='rejected', comment='rangé dans tes images' WHERE id=?", (asset_id,))
    # la canon HD demandée pour ce brouillon n'a plus lieu d'être
    for r in conn.execute("SELECT id, args FROM spend_requests WHERE action='canon_hd' AND status='pending' "
                          "AND character_slug=?", (slug,)).fetchall():
        if json.loads(r["args"]).get("version") in (version, None):
            conn.execute("UPDATE spend_requests SET status='refused', note=?, decided_at=? WHERE id=?",
                         ("le brouillon est pris tel quel", db.now(), r["id"]))
    return added[0]


def studio_characters(conn: sqlite3.Connection) -> list[dict]:
    """Tous les personnages du studio, pour les citer avec @ : nom, slug et une vignette."""
    out = []
    for ch in conn.execute("SELECT slug, name, canon_version FROM characters ORDER BY name").fetchall():
        thumb = conn.execute(
            "SELECT a.path FROM character_assets a JOIN character_versions v ON v.id=a.version_id "
            "WHERE v.character_slug=? AND a.status='kept' AND a.path IS NOT NULL AND a.kind IN ('canon','sheet','canon_draft') "
            "ORDER BY CASE a.kind WHEN 'canon' THEN 0 WHEN 'sheet' THEN 1 ELSE 2 END, "
            "(v.version = COALESCE(?, v.version)) DESC, a.id DESC LIMIT 1", (ch["slug"], ch["canon_version"])).fetchone()
        out.append({"slug": ch["slug"], "name": ch["name"], "thumb": thumb["path"] if thumb else None,
                    "sent": "canon" if thumb else None})
    return out


def cast_for_mention(conn: sqlite3.Connection, clip_slug: str, character_slug: str) -> bool:
    """Un personnage du studio cité par @slug dans un plan est casté dans le clip s'il ne l'est pas.
    Sa version validée de référence d'abord ; à défaut, sa dernière version en préparation."""
    if conn.execute("SELECT 1 FROM castings WHERE clip_slug=? AND character_slug=?", (clip_slug, character_slug)).fetchone():
        return False
    ch = conn.execute("SELECT * FROM characters WHERE slug=?", (character_slug,)).fetchone()
    if ch is None:
        raise ProductionError(f"Personnage inconnu : {character_slug}")
    version = ch["canon_version"] or conn.execute(
        "SELECT MAX(version) FROM character_versions WHERE character_slug=?", (character_slug,)).fetchone()[0]
    set_casting(conn, clip_slug, character_slug, version, allow_draft=True)
    db.log_event(conn, clip_slug, "casting", f"{ch['name']} casté (v{version}) : cité dans un plan")
    return True


def launch_canon_hd(conn: sqlite3.Connection, slug: str, version: int, model_key: str | None = None,
                    approved: bool = False) -> dict:
    v = _draft_version(conn, slug, version)
    draft = db.row(conn.execute(
        "SELECT * FROM character_assets WHERE version_id=? AND kind='canon_draft' AND status='kept' "
        "ORDER BY id DESC LIMIT 1", (v["id"],)).fetchone())
    if draft is None:
        raise ProductionError("Dépose d'abord le brouillon de la canon")
    model_key = model_key or routing.pick_model("canon_hd")
    mcfg = routing.model(model_key)
    payload = routing.build_payload(mcfg, prompt=_canon_hd_prompt(absp(v["dir"])),
                                    image_urls=[fal.to_data_uri(absp(draft["path"]))], mode="final",
                                    aspect_ratio="3:4")
    if _needs_approval(mcfg.get("provider", "fal"), routing.estimate_cost(mcfg, mode="final"), False, approved):
        tries = conn.execute("SELECT COUNT(*) FROM character_assets WHERE parent_id=?", (draft["id"],)).fetchone()[0]
        return _ask_spend(conn, "canon_hd", {"slug": slug, "version": version, "model_key": model_key},
                          _hash(slug, version, draft["id"], tries), f"{slug} v{version} : canon HD photoréaliste",
                          routing.estimate_cost(mcfg, mode="final"), mcfg, model_key,
                          detail=f"À partir du brouillon {draft['path']}", character_slug=slug)
    sub = providers.submit(mcfg, payload, kind="image", label=f"{slug} canon HD")
    out = absp(v["dir"]) / "brouillons" / f"canon-hd-{sub['request_id'][-6:]}.png"
    with db.tx(conn):
        cur = conn.execute(
            "INSERT INTO character_assets (version_id, kind, label, path, model_key, cost_usd, funding, status, "
            "parent_id, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (v["id"], "canon", "canon HD", rel(out), model_key, routing.estimate_cost(mcfg, mode="final"),
             credits.funding_for(conn, mcfg.get("provider", "fal"), routing.estimate_cost(mcfg, mode="final")),
             "generating", draft["id"], db.now()),
        )
        _insert_job(conn, "character_assets", cur.lastrowid, mcfg["endpoint"], sub, out)
        db.log_event(conn, None, "casting", f"{slug} v{version} : canon HD lancée ({mcfg.get('label', model_key)})")
    return {"asset_id": cur.lastrowid, "model_key": model_key}


def canon_hd_from_canon(conn: sqlite3.Connection, slug: str, version: int) -> dict:
    """Michael demande une version HD réaliste de la canon actuelle (bouton avec le prix : c'est son accord).
    Le résultat arrive dans les candidates ; la canon actuelle ne change pas tant qu'il n'a pas choisi."""
    v = _draft_version(conn, slug, version)
    canon = db.row(conn.execute("SELECT * FROM character_assets WHERE version_id=? AND kind='canon' AND status='kept' "
                                "ORDER BY id DESC LIMIT 1", (v["id"],)).fetchone())
    if canon is None or not absp(canon["path"]) or not absp(canon["path"]).is_file():
        raise ProductionError("Choisis d'abord une canon")
    src = absp(canon["path"])
    dest = _free_name(absp(v["dir"]) / "brouillons" / f"canon-pour-hd{src.suffix.lower()}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(src, dest)
    with db.tx(conn):
        conn.execute("UPDATE character_assets SET status='rejected' WHERE version_id=? AND kind='canon_draft' "
                     "AND status='kept'", (v["id"],))
        conn.execute("INSERT INTO character_assets (version_id, kind, label, path, status, created_at) VALUES (?,?,?,?,?,?)",
                     (v["id"], "canon_draft", "canon (source de la HD)", rel(dest), "kept", db.now()))
    return launch_canon_hd(conn, slug, version, approved=True)


def _canon_hd_prompt(vdir: Path) -> str:
    """Prompt de la canon HD : le brouillon de Michael devient une photo réaliste, même personnage.

    Seul le résumé visuel part au modèle : la fiche complète est trop longue pour un modèle d'image
    (elle sert aux agents). Sans résumé, le début de la fiche, coupé."""
    res = (vdir / "resume.md").read_text(encoding="utf-8").strip() if (vdir / "resume.md").is_file() else ""
    adn = (vdir / "adn.md").read_text(encoding="utf-8").strip() if (vdir / "adn.md").is_file() else ""
    instr = (vdir / "instructions.md").read_text(encoding="utf-8") if (vdir / "instructions.md").is_file() else ""
    desc = res or adn[:1200]
    return ("Turn the reference image into a true photograph of the same character, person or animal: keep exactly "
            "the same face (or head and muzzle), eyes (shape and color), nose, skin or coat (texture, length, volume, "
            "color, markings), hair if any, outfit if any, proportions and pose. Do not beautify, do not change "
            "identity. Natural textures, healthy even skin with no visible pores or blemishes, never plastic. 85mm lens, f/2.8, soft natural light, neutral background, "
            "true-to-life colors, high resolution."
            + (f"\n\nCharacter: {desc}" if desc else "")
            + (f"\n\nDirector's notes (French):\n{instr.strip()}" if instr.strip() else ""))


def review_canon_hd(conn: sqlite3.Connection, asset_id: int, decision: str, comment: str = "") -> None:
    """approve : la HD devient la canon. redo : on refait la HD (autre outil).
    use_draft : le brouillon devient la canon tel quel."""
    a = db.row(conn.execute("SELECT * FROM character_assets WHERE id=?", (asset_id,)).fetchone())
    if a is None or a["kind"] != "canon" or not a.get("parent_id"):
        raise ProductionError("Ce n'est pas une canon HD")
    v = db.row(conn.execute("SELECT * FROM character_versions WHERE id=?", (a["version_id"],)).fetchone())
    if decision == "approve":
        review_character_asset(conn, asset_id, "canon")
        return
    if decision == "redo":
        conn.execute("UPDATE character_assets SET status='rejected', comment=? WHERE id=?", (comment or None, asset_id))
        launch_canon_hd(conn, v["character_slug"], v["version"])
        return
    if decision == "use_draft":
        draft = db.row(conn.execute("SELECT * FROM character_assets WHERE id=?", (a["parent_id"],)).fetchone())
        src = absp(draft["path"])
        copy = src.with_name(f"canon-depuis-brouillon-{asset_id}{src.suffix}")
        shutil.copy(src, copy)
        with db.tx(conn):
            conn.execute("UPDATE character_assets SET status='rejected', comment=? WHERE id=?",
                         (comment or "Brouillon gardé tel quel", asset_id))
            cur = conn.execute(
                "INSERT INTO character_assets (version_id, kind, label, path, status, parent_id, created_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (v["id"], "canon", "canon (brouillon)", rel(copy), "proposed", draft["id"], db.now()),
            )
        review_character_asset(conn, cur.lastrowid, "canon")
        return
    raise ProductionError("Décision : approve, redo ou use_draft")


def set_instructions(conn: sqlite3.Connection, slug: str, version: int, text: str) -> None:
    v = _draft_version(conn, slug, version)
    db.update(conn, "character_versions", v["id"], {"instructions": text.strip()}, by="michael")
    (absp(v["dir"]) / "instructions.md").write_text(text.strip() + "\n", encoding="utf-8")


def request_canon(conn: sqlite3.Connection, slug: str, version: int, note: str = "", model: str | None = None) -> None:
    """Michael demande au directeur de casting de préparer la canon : la tête d'abord, puis le corps
    en pied à partir de la tête choisie. Sa note précise ce qu'il veut (facultatif), et il choisit le modèle."""
    v = _draft_version(conn, slug, version)
    if model:
        from . import image_models
        try:
            image_models.check(model)
        except image_models.ModelError as exc:
            raise ProductionError(str(exc)) from exc
        db.update(conn, "character_versions", v["id"], {"canon_model": model}, by="michael")
    if note.strip():
        (absp(v["dir"]) / "canon-demande.md").write_text(note.strip() + "\n", encoding="utf-8")
    with db.tx(conn):
        db.update(conn, "character_versions", v["id"], {"canon_status": "requested"}, by="michael", reason="canon demandée")
        db.log_event(conn, None, "casting", f"{slug} v{version} : canon demandée au directeur de casting")


def canon_waiting(conn: sqlite3.Connection, slug: str, version: int) -> None:
    """Le directeur de casting a déposé ses propositions : Michael choisit."""
    v = character_version(conn, slug, version)
    db.update(conn, "character_versions", v["id"], {"canon_status": "review"}, reason="propositions déposées")


def request_pack(conn: sqlite3.Connection, slug: str, version: int) -> None:
    """Michael lance la génération du pack d'après ses instructions (agent directeur-casting)."""
    v = _draft_version(conn, slug, version)
    if not conn.execute("SELECT 1 FROM character_assets WHERE version_id=? AND kind='canon' AND status='kept'",
                        (v["id"],)).fetchone():
        raise ProductionError("Valide d'abord la canon HD")
    if not (v.get("instructions") or "").strip():
        raise ProductionError("Écris d'abord tes instructions pour le pack")
    with db.tx(conn):
        db.update(conn, "character_versions", v["id"], {"pack_status": "requested"}, by="michael", reason="pack demandé")
        db.log_event(conn, None, "casting", f"{slug} v{version} : pack demandé")


def pack_done(conn: sqlite3.Connection, slug: str, version: int) -> None:
    """L'agent a lancé toutes les images du pack demandé."""
    v = character_version(conn, slug, version)
    db.update(conn, "character_versions", v["id"], {"pack_status": "done"}, reason="pack lancé")
    db.log_event(conn, None, "casting", f"{slug} v{version} : pack lancé par le directeur de casting")


def comment_character_asset(conn: sqlite3.Connection, asset_id: int, comment: str) -> None:
    conn.execute("UPDATE character_assets SET comment=? WHERE id=?", (comment.strip() or None, asset_id))


def characters_needing_agent(conn: sqlite3.Connection) -> list[dict]:
    """Versions brouillon dont Michael a demandé le pack (le worker réveille /casting)."""
    out = []
    for v in db.rows(conn.execute(
            "SELECT * FROM character_versions WHERE status='draft' AND (pack_status='requested' "
            "OR canon_status='requested')").fetchall()):
        kept = [r[0] for r in conn.execute("SELECT kind FROM character_assets WHERE version_id=? AND status='kept' "
                                           "AND kind IN ('canon','canon_body')", (v["id"],))]
        what = "canon demandée" if v.get("canon_status") == "requested" else "pack demandé"
        fp = hashlib.sha1(json.dumps([v["id"], v.get("instructions"), what, sorted(kept)]).encode()).hexdigest()[:16]
        out.append({"slug": v["character_slug"], "version": v["version"], "fingerprint": fp, "what": what})
    return out


# --- Clips ------------------------------------------------------------------

def create_clip(conn: sqlite3.Connection, title: str, *, slug: str | None = None,
                song: str | Path | None = None, vocals: str | Path | None = None,
                script_text: str | None = None, script_file: str | Path | None = None,
                bpm: float | None = None, aspect: str = "16:9", budget_usd: float | None = None,
                characters: list[str] | None = None, pitch: str | None = None,
                concept: str | None = None, lyrics_text: str | None = None,
                dossier: list[str | Path] | None = None, lyrics_files: list[str | Path] | None = None) -> dict:
    slug = slugify(slug or title)
    cdir = studio() / "clips" / slug
    if conn.execute("SELECT 1 FROM clips WHERE slug=?", (slug,)).fetchone():
        raise ProductionError(f"Le clip {slug} existe déjà")
    for sub in ("song", "script", "dossier", "storyboard", "drafts", "finals", "montage", "work"):
        (cdir / sub).mkdir(parents=True, exist_ok=True)
    script_path = None
    if script_file:
        script_text = Path(script_file).read_text(encoding="utf-8")
    if script_text:
        dest = cdir / "script" / "script.md"
        dest.write_text(script_text, encoding="utf-8")
        script_path = rel(dest)
    budget = budget_usd if budget_usd is not None else load_models().get("budget", {}).get("default_clip_usd")
    with db.tx(conn):
        conn.execute(
            "INSERT INTO clips (slug, title, dir, stage, script_path, bpm, aspect_ratio, budget_usd, pitch, concept, "
            "brief_ready, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (slug, title, rel(cdir), "script", script_path, bpm, aspect, budget, pitch, concept,
             1 if script_text else 0, db.now(), db.now()),
        )
        for c in characters or []:
            set_casting(conn, slug, c)
        db.log_event(conn, slug, "clip", f"Clip créé : {title}")
    if song:
        add_clip_file(conn, slug, "song", song)
    if vocals:
        add_clip_file(conn, slug, "vocals", vocals)
    for f in dossier or []:
        add_clip_file(conn, slug, "dossier", f)
    for f in lyrics_files or []:
        add_clip_file(conn, slug, "lyrics", f)
    if lyrics_text and lyrics_text.strip():
        save_lyrics_text(conn, slug, lyrics_text)
    return db.get_clip(conn, slug)


def add_clip_file(conn: sqlite3.Connection, slug: str, kind: str, src: str | Path,
                  label: str | None = None) -> dict:
    """Range un fichier déposé par Michael dans le dossier du clip.

    song / vocals : le morceau et la voix isolée (un seul de chaque, remplacé).
    dossier : dossier de réalisation, direction artistique, storytelling, moodboard.
    lyrics : paroles. reference : images ou documents de référence.
    Les documents (pdf, docx, txt, md) sont aussi convertis en texte pour les agents.
    """
    if kind not in db.CLIP_FILE_KINDS:
        raise ProductionError(f"Type de fichier inconnu : {kind}")
    clip = db.get_clip(conn, slug)
    src = Path(src)
    cdir = studio() / clip["dir"]
    name = label or src.name
    if kind in ("song", "vocals"):
        dest = cdir / "song" / f"{'master' if kind == 'song' else 'vocals'}{src.suffix.lower()}"
        for old in (cdir / "song").glob(("master" if kind == "song" else "vocals") + ".*"):
            # jamais effacé : l'ancien fichier part dans song/retires/
            bin_dir = old.parent / "retires"
            bin_dir.mkdir(exist_ok=True)
            old.rename(_free_name(bin_dir / f"{old.stem}-{db.now()[:10]}{old.suffix}"))
    else:
        folder = cdir / {"lyrics": "script", "source": "dossier/sources"}.get(kind, "dossier")
        folder.mkdir(parents=True, exist_ok=True)
        dest = _free_name(folder / _safe_name(src.name))
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(src, dest)
    text_path = media.extract_text(dest)
    if text_path and kind not in ("song", "vocals"):
        text_path = _readable_copy(text_path)
    with db.tx(conn):
        if kind in ("song", "vocals"):
            conn.execute("DELETE FROM clip_files WHERE clip_slug=? AND kind=?", (slug, kind))
            col = "song_path" if kind == "song" else "vocals_path"
            db.update(conn, "clips", slug, {col: rel(dest)}, reason="fichier déposé")
            if kind == "song":
                try:
                    db.update(conn, "clips", slug, {"duration_s": media.duration(dest)}, reason="durée du morceau")
                except media.MediaError:
                    pass
        cur = conn.execute(
            "INSERT INTO clip_files (clip_slug, kind, label, path, text_path, created_at) VALUES (?,?,?,?,?,?)",
            (slug, kind, name, rel(dest), rel(text_path) if text_path else None, db.now()),
        )
        db.touch(conn, "clips", slug)
        db.log_event(conn, slug, "dossier", f"Fichier ajouté ({FILE_KIND_LABEL.get(kind, kind)}) : {name}")
    return db.row(conn.execute("SELECT * FROM clip_files WHERE id=?", (cur.lastrowid,)).fetchone())


FILE_KIND_LABEL = {"song": "morceau", "vocals": "voix isolée", "dossier": "dossier de réalisation",
                   "lyrics": "paroles", "reference": "référence", "source": "source du script doctor"}


def _readable_copy(text_path: Path) -> Path:
    """Une transcription ou une conversation copiée tient souvent sur des lignes immenses,
    que les agents lisent mal. Dans ce cas, une copie `.lu.txt` coupe ces lignes
    (sans rien retirer) et sert de version texte."""
    try:
        text = Path(text_path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return text_path
    if all(len(line) <= 1500 for line in text.splitlines()):
        return text_path
    import textwrap
    out_lines: list[str] = []
    for line in text.splitlines():
        out_lines.extend(textwrap.wrap(line, 800, break_long_words=False, break_on_hyphens=False) or [""])
    out = Path(text_path).with_name(Path(text_path).name + ".lu.txt")
    out.write_text("\n".join(out_lines) + "\n", encoding="utf-8")
    return out


def add_source_text(conn: sqlite3.Connection, slug: str, label: str, text: str) -> dict:
    """Michael colle une conversation, une transcription ou des notes : aucune limite de taille."""
    if not text.strip():
        raise ProductionError("Le texte est vide")
    label = (label or "").strip() or f"Texte collé le {db.now()[:10]}"
    stamp = db.now()[:16].replace("T", "-").replace(":", "")
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / f"{stamp}-{slugify(label)[:50] or 'source'}.txt"
        src.write_text(text.strip() + "\n", encoding="utf-8")
        return add_clip_file(conn, slug, "source", src, label=label)


def memoire_file(clip: dict) -> Path:
    return studio() / clip["dir"] / "script" / "memoire.md"


def memoire_text(conn: sqlite3.Connection, slug: str) -> str:
    f = memoire_file(db.get_clip(conn, slug))
    return f.read_text(encoding="utf-8") if f.is_file() else ""


def sources_unread(conn: sqlite3.Connection, slug: str) -> list[dict]:
    """Sources que le script doctor n'a pas encore reprises dans la mémoire de réalisation."""
    clip = db.get_clip(conn, slug)
    read = set(json.loads(clip.get("memoire_sources") or "[]"))
    return [f for f in clip_files(conn, slug) if f["kind"] == "source" and f["id"] not in read]


def save_memoire(conn: sqlite3.Connection, slug: str, text: str, by: str = "agent") -> None:
    """La mémoire de réalisation : ce que Michael a décidé, écarté (et pourquoi), ajusté.

    Écrite par le script doctor après lecture de toutes les sources ; Michael peut la corriger.
    Quand l'agent l'enregistre, toutes les sources présentes sont marquées comme lues."""
    clip = db.get_clip(conn, slug)
    if not text.strip():
        raise ProductionError("La mémoire est vide")
    f = memoire_file(clip)
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(text.strip() + "\n", encoding="utf-8")
    with db.tx(conn):
        if by == "agent":
            ids = [r[0] for r in conn.execute(
                "SELECT id FROM clip_files WHERE clip_slug=? AND kind IN ('source','dossier') ORDER BY id", (slug,))]
            db.update(conn, "clips", slug, {"memoire_sources": json.dumps(ids), "memoire_status": "none"},
                      reason="sources relues par le script-doctor")
        db.log_event(conn, slug, "script", "Mémoire de réalisation mise à jour" + (" par Michael" if by == "michael" else ""))


def set_visual_hd(conn: sqlite3.Connection, slug: str, on: bool) -> None:
    """Visuel HD avant la vidéo : facultatif. Sans, le visuel validé sert tel quel d'image de départ."""
    db.get_clip(conn, slug)
    db.update(conn, "clips", slug, {"visual_hd": 1 if on else 0}, reason="visuel HD " + ("activé" if on else "désactivé"))
    if not on:   # les plans qui attendaient leur HD passent à la suite
        db.update_where(conn, "shots", "clip_slug=? AND status='hd_todo'", (slug,), {"status": "prompt_todo"},
                        reason="visuel HD désactivé sur le clip")
    db.log_event(conn, slug, "settings", f"Visuel HD avant la vidéo : {'oui' if on else 'non'}")


def set_da(conn: sqlite3.Connection, slug: str, text: str) -> None:
    """La direction artistique de Michael : courte, elle fait foi sur le dossier, les sources et les agents."""
    db.get_clip(conn, slug)
    db.update(conn, "clips", slug, {"da": text.strip() or None}, by="michael", reason="direction artistique")
    db.log_event(conn, slug, "script", "Direction artistique mise à jour par Michael")


# Style photo par défaut (demande de Michael, 03/11/2026) : réel comme un vrai clip bien filmé, jamais moche.
STYLE_DEFAULT = (
    "Photorealistic, like a frame from a high-end music video shot on a cinema camera: real people, real places, "
    "real light, professional cinematography and art direction. Flattering and polished, never ugly: healthy even "
    "skin with a natural finish, no visible pores, no blemishes, no greasy shine, no exaggerated wrinkles or flaws; "
    "clean styling, neat hair, tidy sets. Controlled cinematic lighting with soft contrast, rich natural colours, "
    "subtle fine film grain. Not CGI, not a 3D render, not an illustration, no plastic or waxy skin, no heavy beauty filter."
)


def style_text(clip: dict | None) -> str:
    """Le style photo du clip, ajouté tel quel à chaque prompt d'image."""
    return ((clip or {}).get("style_image") or "").strip() or STYLE_DEFAULT


def with_style(prompt: str, clip: dict | None) -> str:
    style = style_text(clip)
    return prompt if style in prompt else f"{prompt.rstrip()}\n\nPHOTO STYLE: {style}"


def set_style(conn: sqlite3.Connection, slug: str, text: str) -> None:
    """Michael règle le style photo du clip (vide : retour au style par défaut)."""
    db.get_clip(conn, slug)
    db.update(conn, "clips", slug, {"style_image": text.strip() or None}, by="michael", reason="style photo")
    db.log_event(conn, slug, "script", "Style photo des images mis à jour par Michael")


def apply_da(conn: sqlite3.Connection, slug: str) -> str:
    """Michael demande que tout soit réaligné sur sa direction artistique."""
    clip = db.get_clip(conn, slug)
    if not (clip.get("da") or "").strip():
        raise ProductionError("Écris d'abord la direction artistique")
    with db.tx(conn):
        if clip["stage"] in ("script", "decoupage_review"):
            conn.execute(
                "INSERT INTO reviews (clip_slug, gate, decision, comment, handled, created_at) VALUES (?,?,?,?,?,?)",
                (slug, "decoupage", "change",
                 "Applique la direction artistique de Michael (`da` dans riot clip show), qui fait foi sur tout : "
                 "relis chaque plan (ce qu'on voit, prompt détaillé, look des blocs) et la mémoire de réalisation, "
                 "corrige tout ce qui la contredit, même si le dossier ou une source disait autre chose. "
                 "Ne touche pas aux prompts écrits par Michael : signale-les dans notes.md.", 0, db.now()))
            where = "le scénariste reprend le découpage"
        else:
            where = "les prochains visuels et vidéos la suivent ; les plans déjà validés ne bougent pas"
        if conn.execute("SELECT 1 FROM elements WHERE clip_slug=?", (slug,)).fetchone():
            db.update(conn, "clips", slug, {"decors_status": "requested"}, reason="la DA change : décors à revoir")
        db.log_event(conn, slug, "script", f"Direction artistique à appliquer : {where}")
    return where


def request_memoire(conn: sqlite3.Connection, slug: str) -> None:
    """Michael demande au script doctor de relire les sources (nouvelles conversations, notes)."""
    db.get_clip(conn, slug)
    if not conn.execute("SELECT 1 FROM clip_files WHERE clip_slug=? AND kind IN ('source','dossier')", (slug,)).fetchone():
        raise ProductionError("Ajoute d'abord une source : conversation, transcription ou notes")
    with db.tx(conn):
        db.update(conn, "clips", slug, {"memoire_status": "requested"}, by="michael", reason="sources envoyées au script-doctor")
        db.log_event(conn, slug, "script", "Sources envoyées au script doctor (relecture et mémoire de réalisation)")


def _safe_name(name: str) -> str:
    stem, suffix = Path(name).stem, Path(name).suffix.lower()
    return f"{slugify(stem)[:60]}{suffix}"


def _free_name(path: Path) -> Path:
    if not path.exists():
        return path
    for i in range(2, 1000):
        cand = path.with_name(f"{path.stem}-{i}{path.suffix}")
        if not cand.exists():
            return cand
    raise ProductionError("Trop de fichiers du même nom")


def remove_clip_file(conn: sqlite3.Connection, file_id: int) -> None:
    f = db.row(conn.execute("SELECT * FROM clip_files WHERE id=?", (file_id,)).fetchone())
    if f is None:
        raise ProductionError("Fichier inconnu")
    if f["kind"] == "song":
        raise ProductionError("Le morceau se remplace, il ne se supprime pas")
    with db.tx(conn):
        conn.execute("DELETE FROM clip_files WHERE id=?", (file_id,))
        if f["kind"] == "vocals":
            db.update(conn, "clips", f["clip_slug"], {"vocals_path": None}, reason="fichier retiré")
        db.log_event(conn, f["clip_slug"], "dossier", f"Fichier retiré : {f['label']}")
    # Le fichier reste sur le disque dans un sous-dossier « retires » : rien n'est perdu.
    src = absp(f["path"])
    if src and src.is_file():
        bin_dir = src.parent / "retires"
        bin_dir.mkdir(exist_ok=True)
        src.rename(_free_name(bin_dir / src.name))


def save_lyrics_text(conn: sqlite3.Connection, slug: str, text: str) -> None:
    """Paroles collées dans la régie : enregistrées dans script/paroles.md."""
    clip = db.get_clip(conn, slug)
    dest = studio() / clip["dir"] / "script" / "paroles.md"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(text.strip() + "\n", encoding="utf-8")
    with db.tx(conn):
        conn.execute("DELETE FROM clip_files WHERE clip_slug=? AND kind='lyrics' AND path=?", (slug, rel(dest)))
        if text.strip():
            conn.execute(
                "INSERT INTO clip_files (clip_slug, kind, label, path, text_path, created_at) VALUES (?,?,?,?,?,?)",
                (slug, "lyrics", "Paroles (saisies dans la régie)", rel(dest), rel(dest), db.now()),
            )
        db.touch(conn, "clips", slug)
        db.log_event(conn, slug, "dossier", "Paroles mises à jour")


def update_brief(conn: sqlite3.Connection, slug: str, *, title: str | None = None, pitch: str | None = None,
                 concept: str | None = None, aspect: str | None = None, budget_usd: float | None = None) -> dict:
    """Michael modifie le titre, le pitch, le concept ou les réglages du clip."""
    db.get_clip(conn, slug)
    fields = {col: (val.strip() if isinstance(val, str) else val)
              for col, val in (("title", title), ("pitch", pitch), ("concept", concept), ("aspect_ratio", aspect),
                               ("budget_usd", budget_usd)) if val is not None}
    if aspect is not None and aspect not in ("16:9", "9:16", "1:1", "4:5"):
        raise ProductionError("Format inconnu")
    if fields:
        db.update(conn, "clips", slug, fields, by="michael", reason="dossier du clip")
    return db.get_clip(conn, slug)


def submit_brief(conn: sqlite3.Connection, slug: str) -> None:
    """Michael envoie son dossier au script doctor, qui prépare le découpage."""
    clip = db.get_clip(conn, slug)
    if clip["stage"] != "script":
        raise ProductionError("Le découpage est déjà fait")
    if not clip.get("song_path"):
        raise ProductionError("Ajoute d'abord le morceau")
    has_shots = conn.execute("SELECT 1 FROM shots WHERE clip_slug=? AND deleted_at IS NULL", (slug,)).fetchone()
    has_docs = conn.execute(
        "SELECT 1 FROM clip_files WHERE clip_slug=? AND kind IN ('dossier','lyrics')", (slug,)).fetchone()
    if not (has_shots or has_docs or clip.get("script_path")):
        raise ProductionError("Saisis ton découpage ou dépose ton dossier de réalisation avant d'envoyer")
    with db.tx(conn):
        db.update(conn, "clips", slug, {"brief_ready": 1}, by="michael", reason="dossier envoyé au script-doctor")
        db.log_event(conn, slug, "script", "Dossier envoyé au scénariste")


def clip_files(conn: sqlite3.Connection, slug: str) -> list[dict]:
    return db.rows(conn.execute("SELECT * FROM clip_files WHERE clip_slug=? ORDER BY kind, id", (slug,)).fetchall())


def set_casting(conn: sqlite3.Connection, clip_slug: str, character_slug: str,
                version: int | None = None, look: str | None = None, allow_draft: bool = False) -> None:
    ch = conn.execute("SELECT * FROM characters WHERE slug=?", (character_slug,)).fetchone()
    if ch is None:
        raise ProductionError(f"Personnage inconnu : {character_slug}")
    version = version or ch["canon_version"]
    if not version:
        raise ProductionError(f"{character_slug} n'a pas de version canon validée")
    v = character_version(conn, character_slug, version)
    if v["status"] != "validated" and not allow_draft:
        raise ProductionError(f"{character_slug} v{version} n'est pas validée : seule une version validée peut être castée")
    conn.execute(
        "INSERT INTO castings (clip_slug, character_slug, version, look_slug) VALUES (?,?,?,?) "
        "ON CONFLICT(clip_slug, character_slug) DO UPDATE SET version=excluded.version, look_slug=excluded.look_slug",
        (clip_slug, character_slug, version, look),
    )


def set_stage(conn: sqlite3.Connection, slug: str, stage: str) -> None:
    if stage not in db.CLIP_STAGES:
        raise ProductionError(f"Étape invalide : {stage}")
    db.update(conn, "clips", slug, {"stage": stage}, reason="étape du clip")
    db.log_event(conn, slug, "stage", f"Étape : {stage}")


SHOT_FIELDS = {"num", "section", "t_start", "t_end", "script", "description", "detail", "framing", "motion", "camera",
               "characters", "singing", "notes", "id", "block", "model_key", "split_from"}
BLOCK_FIELDS = {"name", "brief", "intention", "look", "shots", "num", "id"}


def _norm(text: Any) -> str:
    return " ".join(str(text or "").split())


def _michael_text(old: dict | None, text: str, base: str, prod: str) -> dict:
    """R-A3 : Michael écrit `base` (script, brief). La version de production `prod` (description,
    intention) le suit tant qu'aucun agent ne l'a transformée ; ensuite elle reste et se marque à mettre à jour."""
    fields: dict[str, Any] = {base: text}
    untouched = old is None or _norm(old.get(prod)) in ("", _norm(old.get(base)))
    if untouched:
        fields[prod] = text
        if base == "script":
            fields["prod_outdated"] = 0
    elif base == "script" and _norm(text) != _norm(old.get(base)):
        fields["prod_outdated"] = 1
    return fields


def _check_agent_keeps_words(where: str, script: Any, description: Any) -> None:
    """Un agent complète la description de Michael, il ne la reformule pas : ses mots restent tels quels."""
    if _norm(script) and _norm(script) not in _norm(description):
        raise ProductionError(f"{where} : garde les mots de Michael tels quels (« {_norm(script)[:80]} ») "
                              "et ajoute tes compléments à la suite ; `script` ne se modifie pas")


def _flatten_decoupage(data: Any) -> list[tuple[dict, list[dict]]]:
    """Accepte {"blocks": [{name, intention, look, shots: [...]}]}, {"shots": [...]} ou une liste de plans.

    Sans blocs, les plans sont regroupés par « section » (une section = un bloc).
    """
    if isinstance(data, dict) and "blocks" in data:
        out = []
        for i, b in enumerate(data["blocks"], 1):
            unknown = set(b) - BLOCK_FIELDS
            if unknown:
                raise ProductionError(f"Bloc {i} : champs inconnus {sorted(unknown)}")
            if not str(b.get("name") or "").strip():
                raise ProductionError(f"Bloc {i} : il faut un nom (intro, couplet 1, refrain…)")
            out.append(({"id": int(b["id"]) if b.get("id") else None, "name": b["name"].strip(),
                         "intention": b.get("intention"), "brief": b.get("brief"), "look": b.get("look")},
                        list(b.get("shots") or [])))
        return out
    shots = data["shots"] if isinstance(data, dict) else data
    groups: list[tuple[dict, list[dict]]] = []
    for sh in sorted(shots, key=lambda x: float(x.get("t_start", 0))):
        name = (sh.get("section") or "Séquence").strip()
        if not groups or groups[-1][0]["name"] != name:
            groups.append(({"name": name, "intention": None, "look": None}, []))
        groups[-1][1].append(sh)
    return groups


def import_shots(conn: sqlite3.Connection, slug: str, shots: Any, by: str = "agent") -> int:
    """Enregistre le découpage d'un clip (tant qu'il n'est pas validé). Retourne le nombre de plans.

    Un plan qui porte son `id` est mis à jour sur place : il garde ses liens aux
    décors, son historique et son prompt détaillé. Un plan coupé en deux
    (`split_from`) reprend les décors du plan d'origine. Les plans absents sont supprimés.
    `by` = "michael" quand le découpage vient de la régie : un prompt détaillé
    qu'il a changé est alors marqué comme le sien.
    """
    clip = db.get_clip(conn, slug)
    if clip["stage"] not in ("script", "decoupage_review"):
        raise ProductionError("Le découpage est déjà validé : modifie les plans un par un avec `riot shot set`")
    cast = {c["character_slug"] for c in db.casting_for_clip(conn, slug)}
    blocks = _flatten_decoupage(shots)
    existing = {r["id"]: db.row(r) for r in conn.execute("SELECT * FROM shots WHERE clip_slug=? AND deleted_at IS NULL",
                                                          (slug,)).fetchall()}
    locked = {r["id"] for r in conn.execute(
        "SELECT s.id FROM shots s JOIN blocks b ON b.id=s.block_id WHERE s.clip_slug=? AND b.validated=1 AND s.deleted_at IS NULL", (slug,))}
    sent_ids = {int(s["id"]) for _, items in _flatten_decoupage(shots) for s in items if s.get("id")}
    if locked - sent_ids:
        raise ProductionError("Un bloc validé ne se modifie plus : garde tous ses plans tels quels dans le découpage "
                              f"(plans manquants : {sorted(existing[i]['num'] for i in locked - sent_ids)})")
    n = 0
    for bi, (block, items) in enumerate(blocks, 1):
        for s in items:
            n += 1
            where = f"Bloc « {block['name']} », plan {n}"
            unknown = set(s) - SHOT_FIELDS
            if unknown:
                raise ProductionError(f"{where} : champs inconnus {sorted(unknown)}")
            if by == "michael":
                if s.get("description") in (None, "") and s.get("script") not in (None, ""):
                    s["description"] = s["script"]   # la régie n'envoie que le texte de Michael
            else:
                if "script" in s:
                    raise ProductionError(f"{where} : `script` est le texte de Michael, un agent n'y touche pas "
                                          "(écris la version de production dans `description`)")
                if block.get("brief") is not None:
                    raise ProductionError(f"Bloc « {block['name']} » : `brief` est le texte de Michael, un agent "
                                          "n'y touche pas (écris dans `intention`)")
                prev = existing.get(int(s["id"])) if s.get("id") else None
                if prev is not None:
                    _check_agent_keeps_words(where, prev.get("script"), s.get("description"))
            for req in ("t_start", "t_end", "description"):
                if s.get(req) in (None, ""):
                    raise ProductionError(f"{where} : il manque {'le début' if req == 't_start' else 'la fin' if req == 't_end' else 'la description'}")
            if float(s["t_end"]) <= float(s["t_start"]):
                raise ProductionError(f"{where} : la fin doit être après le début")
            if s.get("framing") and s["framing"] not in db.FRAMINGS:
                raise ProductionError(f"{where} : cadrage '{s['framing']}' invalide ({', '.join(db.FRAMINGS)})")
            if s.get("motion") and s["motion"] not in db.MOTIONS:
                raise ProductionError(f"{where} : mouvement '{s['motion']}' invalide ({', '.join(db.MOTIONS)})")
            if s.get("model_key"):
                cfg = routing.model(s["model_key"])
                if cfg.get("kind") != "video":
                    raise ProductionError(f"{where} : {s['model_key']} n'est pas un modèle vidéo")
            missing = set(s.get("characters") or []) - cast
            if missing:
                raise ProductionError(f"{where} : personnages non castés dans ce clip : {sorted(missing)}")
    with db.tx(conn):
        old_blocks = {r["num"]: r["id"] for r in conn.execute("SELECT id, num FROM blocks WHERE clip_slug=?", (slug,))}
        block_nums = {bid: bnum for bnum, bid in old_blocks.items()}
        who = "michael" if by == "michael" else None   # sinon : l'agent de la commande (db.actor())
        db.free_numbers(conn, "shots", slug)    # libère les numéros (étape transitoire, non journalisée)
        db.free_numbers(conn, "blocks", slug)
        kept: set[int] = set()
        num = 0
        for bi, (block, items) in enumerate(blocks, 1):
            bid = block.get("id") if block.get("id") in block_nums else None   # un bloc qui porte son id le garde
            if bid is None and bi in old_blocks and old_blocks[bi] in block_nums:
                bid = old_blocks[bi]   # sans id : apparié par position
            if bid is not None:
                old_blocks.pop(block_nums.pop(bid))
                db.renumber(conn, "blocks", bid, bi, None)
                bfields = {"name": block["name"]}
                if who == "michael":
                    oldb = db.row(conn.execute("SELECT * FROM blocks WHERE id=?", (bid,)).fetchone())
                    text = block["brief"] if block.get("brief") is not None else block.get("intention")
                    bfields.update(_michael_text(oldb, text, "brief", "intention"))
                else:
                    bfields["intention"] = block.get("intention")
                if block.get("look") is not None:
                    bfields["look"] = block.get("look")
                db.update_where(conn, "blocks", "id=? AND validated=0", (bid,), bfields, by=who, reason="découpage enregistré")
            else:
                text = block["brief"] if block.get("brief") is not None else block.get("intention")
                bid = conn.execute("INSERT INTO blocks (clip_slug, num, name, intention, brief, look) VALUES (?,?,?,?,?,?)",
                                   (slug, bi, block["name"], text, text if who == "michael" else None,
                                    block.get("look"))).lastrowid
            for s in sorted(items, key=lambda x: float(x["t_start"])):
                num += 1
                sid = int(s["id"]) if s.get("id") and int(s["id"]) in existing else None
                old = existing.get(sid) if sid else None
                detail = (s.get("detail") or "").strip() or None
                if old is not None and ("detail" not in s or (by != "michael" and old.get("detail_edited"))):
                    detail = old.get("detail")   # le texte de Michael n'est jamais réécrit par un agent
                edited = old.get("detail_edited", 0) if old else 0
                if by == "michael" and old is not None and detail != old.get("detail"):
                    edited = 1
                elif by == "michael" and old is None and detail:
                    edited = 1
                if sid in locked:   # plan d'un bloc validé : rien ne change, seul son numéro suit l'ordre
                    db.renumber(conn, "shots", sid, num, old["num"] if old else None, by=who)
                    kept.add(sid)
                    continue

                def keep(k: str, val: Any) -> Any:   # un champ absent du découpage garde sa valeur
                    return old[k] if (old is not None and k not in s) else val
                if who == "michael":
                    words = _michael_text(old, (s.get("script") or s["description"]).strip(), "script", "description")
                else:
                    words = {"description": s["description"].strip(), "prod_outdated": 0}
                fields = {"block_id": bid, "section": block["name"], "t_start": float(s["t_start"]),
                          "t_end": float(s["t_end"]), **words, "detail": detail,
                          "detail_edited": edited, "framing": keep("framing", s.get("framing") or None),
                          "motion": keep("motion", s.get("motion") or None), "camera": keep("camera", s.get("camera") or None),
                          "characters": keep("characters", json.dumps(s.get("characters") or [])),
                          "singing": keep("singing", 1 if s.get("singing") else 0), "notes": keep("notes", s.get("notes")),
                          "model_key": s.get("model_key") or (old or {}).get("model_key")}
                if old is not None:
                    db.renumber(conn, "shots", sid, num, old["num"], by=who)
                    db.update(conn, "shots", sid, fields, by=who, reason="découpage enregistré")
                    kept.add(sid)
                else:
                    cols = ["num", *fields, "updated_at", "clip_slug", "status"]
                    new_id = conn.execute(
                        f"INSERT INTO shots ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                        (num, *fields.values(), db.now(), slug, "image_todo")).lastrowid
                    src = s.get("split_from")
                    if src and int(src) in existing:
                        conn.execute("INSERT OR IGNORE INTO shot_elements (shot_id, element_id, state, manual) "
                                     "SELECT ?, element_id, state, manual FROM shot_elements WHERE shot_id=?", (new_id, int(src)))
        if by != "michael":
            for sid, old in existing.items():
                new_row = conn.execute("SELECT description, detail, t_start, t_end FROM shots WHERE id=?", (sid,)).fetchone()
                if new_row and (new_row["description"], new_row["detail"], new_row["t_start"], new_row["t_end"]) != (
                        old.get("description"), old.get("detail"), old.get("t_start"), old.get("t_end")):
                    db.update(conn, "shots", sid, {"cut_ok": 0}, by=who, reason="plan modifié par l'agent : à revalider")
        gone = set(existing) - kept
        for sid in gone:
            conn.execute("UPDATE spend_requests SET status='refused', note='plan retiré du découpage' "
                         "WHERE shot_id=? AND status='pending'", (sid,))
            if conn.execute("SELECT 1 FROM assets WHERE shot_id=?", (sid,)).fetchone():
                # un plan qui a déjà des images ou des vidéos : retiré du découpage, gardé en base, restaurable
                db.update(conn, "shots", sid, {"deleted_at": db.now()}, by=who, reason="retiré du découpage")
                db.renumber(conn, "shots", sid, -sid, None)   # hors découpage : numéro négatif, jamais en collision
                continue
            conn.execute("DELETE FROM shot_notes WHERE shot_id=?", (sid,))
            conn.execute("DELETE FROM shot_elements WHERE shot_id=?", (sid,))
            conn.execute("DELETE FROM shots WHERE id=?", (sid,))
        for bid in old_blocks.values():
            if not conn.execute("SELECT 1 FROM shots WHERE block_id=?", (bid,)).fetchone():   # un bloc qui garde un plan retiré reste
                conn.execute("DELETE FROM blocks WHERE id=? AND validated=0", (bid,))
        db.touch(conn, "clips", slug)
        db.log_event(conn, slug, "decoupage", f"Découpage enregistré : {len(blocks)} blocs, {num} plans")
    from . import elements
    for r in conn.execute("SELECT id FROM shots WHERE clip_slug=?", (slug,)).fetchall():
        elements.link_mentions(conn, r["id"])
    return num


def restore_shot(conn: sqlite3.Connection, shot_id: int) -> dict:
    """Remet dans le découpage un plan retiré (R-A2) : il reprend sa place par temps dans son bloc."""
    shot = db.get_shot(conn, shot_id)
    if not shot.get("deleted_at"):
        raise ProductionError("Ce plan est déjà dans le découpage")
    with db.tx(conn):
        db.update(conn, "shots", shot_id, {"deleted_at": None}, reason="plan restauré")
        _renumber_clip(conn, shot["clip_slug"])
        db.log_event(conn, shot["clip_slug"], "decoupage", f"Plan restauré dans le découpage : {shot['description'][:60]}")
    return db.get_shot(conn, shot_id)


def _renumber_clip(conn: sqlite3.Connection, slug: str) -> None:
    """Renumérote les plans présents : par bloc, puis par temps. Les plans retirés gardent leur numéro."""
    order = conn.execute(
        "SELECT s.id, s.num FROM shots s LEFT JOIN blocks b ON b.id=s.block_id "
        "WHERE s.clip_slug=? AND s.deleted_at IS NULL ORDER BY COALESCE(b.num, 1e9), s.t_start, s.id", (slug,)).fetchall()
    old = {r["id"]: r["num"] for r in order}
    db.free_numbers(conn, "shots", slug)
    for i, r in enumerate(order, 1):
        db.renumber(conn, "shots", r["id"], i, old[r["id"]])
    for r in conn.execute("SELECT id FROM shots WHERE clip_slug=? AND deleted_at IS NOT NULL", (slug,)).fetchall():
        db.renumber(conn, "shots", r["id"], -r["id"], None)   # hors découpage : numéro négatif, jamais en collision


def deleted_shots(conn: sqlite3.Connection, slug: str) -> list[dict]:
    """Les plans retirés du découpage mais gardés (ils ont des assets), avec ce qu'ils ont coûté."""
    out = []
    for r in conn.execute("SELECT * FROM shots WHERE clip_slug=? AND deleted_at IS NOT NULL ORDER BY deleted_at DESC",
                          (slug,)).fetchall():
        sh = db.row(r)
        sh["cost_usd"] = round(conn.execute("SELECT COALESCE(SUM(cost_usd),0) FROM assets WHERE shot_id=?",
                                            (sh["id"],)).fetchone()[0], 3)
        sh["n_assets"] = conn.execute("SELECT COUNT(*) FROM assets WHERE shot_id=?", (sh["id"],)).fetchone()[0]
        out.append(sh)
    return out


def decoupage(conn: sqlite3.Connection, slug: str) -> list[dict]:
    """Le découpage sous forme de blocs contenant leurs plans."""
    blocks = db.rows(conn.execute("SELECT * FROM blocks WHERE clip_slug=? ORDER BY num", (slug,)).fetchall())
    shots = db.rows(conn.execute("SELECT * FROM shots WHERE clip_slug=? AND deleted_at IS NULL ORDER BY num", (slug,)).fetchall())
    by_block: dict[int | None, list] = {}
    for sh in shots:
        by_block.setdefault(sh.get("block_id"), []).append(sh)
    for b in blocks:
        b["shots"] = by_block.pop(b["id"], [])
        if b["shots"]:
            b["t_start"], b["t_end"] = b["shots"][0]["t_start"], b["shots"][-1]["t_end"]
    if by_block:  # plans d'un ancien découpage sans bloc
        orphans = [sh for v in by_block.values() for sh in v]
        blocks.append({"id": None, "num": len(blocks) + 1, "name": "Sans bloc", "intention": None, "shots": orphans,
                       "t_start": orphans[0]["t_start"], "t_end": orphans[-1]["t_end"]})
    return blocks


SETTABLE = {"section", "script", "description", "detail", "framing", "motion", "camera", "characters", "singing", "tier",
            "model_key", "route_reason", "seed", "image_prompt", "video_prompt", "negative_prompt", "notes", "t_start", "t_end"}


def update_shot(conn: sqlite3.Connection, shot_id: int, **fields: Any) -> dict:
    clean: dict[str, Any] = {}
    for k, v in fields.items():
        if v is None:
            continue
        if k not in SETTABLE:
            raise ProductionError(f"Champ non modifiable : {k}")
        if k == "script" and db.actor() != "michael":
            raise ProductionError("`script` est le texte de Michael : il se modifie dans la régie, jamais par un agent")
        if k == "detail" and db.get_shot(conn, shot_id).get("detail_edited"):
            raise ProductionError("Michael a écrit ce prompt détaillé lui-même : on ne le réécrit pas. "
                                  "Écris tes compléments dans le prompt image ou vidéo.")
        if k == "framing" and v not in db.FRAMINGS:
            raise ProductionError(f"Cadrage invalide : {v}")
        if k == "motion" and v not in db.MOTIONS:
            raise ProductionError(f"Mouvement invalide : {v}")
        if k == "tier" and v not in routing.tier_order():
            raise ProductionError(f"Palier invalide : {v}")
        if k == "model_key":
            routing.model(v)
        if k == "characters" and not isinstance(v, str):
            v = json.dumps(v)
        if k == "singing":
            v = 1 if v in (True, 1, "1", "true", "oui", "yes") else 0
        clean[k] = v
    if "script" in clean:
        clean.update(_michael_text(db.get_shot(conn, shot_id), str(clean["script"]).strip(), "script", "description"))
    elif "description" in clean and db.actor() != "michael":
        _check_agent_keeps_words(f"Plan {shot_id}", db.get_shot(conn, shot_id).get("script"), clean["description"])
        clean["prod_outdated"] = 0
    if clean:
        db.update(conn, "shots", shot_id, clean)
        if "description" in fields or "detail" in fields:
            from . import elements
            elements.link_mentions(conn, shot_id)
    return db.get_shot(conn, shot_id)


def set_detail(conn: sqlite3.Connection, shot_id: int, text: str) -> dict:
    """Michael modifie à la main le prompt détaillé d'un plan : il devient le sien."""
    shot = db.get_shot(conn, shot_id)
    db.update(conn, "shots", shot_id, {"detail": text.strip() or None, "detail_edited": 1 if text.strip() else 0},
              by="michael", reason="prompt détaillé réécrit par Michael")
    db.log_event(conn, shot["clip_slug"], "decoupage", f"Plan {shot['num']} : prompt détaillé modifié par Michael")
    from . import elements
    elements.link_mentions(conn, shot_id)
    return db.get_shot(conn, shot_id)


def validate_block(conn: sqlite3.Connection, block_id: int) -> dict:
    """Michael valide un bloc du découpage : ses plans partent en production, sans attendre les autres blocs.
    Quand tous les blocs sont validés, le clip entier passe en production."""
    b = db.row(conn.execute("SELECT * FROM blocks WHERE id=?", (block_id,)).fetchone())
    if b is None:
        raise ProductionError("Bloc inconnu")
    if b["validated"]:
        return {"block": b["num"], "already": True}
    shots = db.rows(conn.execute("SELECT * FROM shots WHERE block_id=? AND deleted_at IS NULL ORDER BY num", (block_id,)).fetchall())
    if not shots:
        raise ProductionError("Ce bloc n'a aucun plan")
    todo = [s["num"] for s in shots if not s.get("cut_ok")]
    if todo:
        raise ProductionError(f"Valide d'abord tous les plans du bloc (reste : {', '.join(map(str, todo))})")
    pend = conn.execute("SELECT COUNT(*) FROM reviews WHERE gate='decoupage' AND handled=0 AND shot_id IN "
                        f"({','.join('?' * len(shots))})", [s["id"] for s in shots]).fetchone()[0]
    if pend:
        raise ProductionError("Une modif demandée au scénariste est encore en cours dans ce bloc")
    from . import elements
    with db.tx(conn):
        for sh in shots:   # les liens suivent les @ du texte
            elements.link_mentions(conn, sh["id"])
        # le scripte vérifie les références du bloc avant que les visuels partent
        db.update(conn, "blocks", block_id, {"validated": 1, "refs_checked": 0}, by="michael", reason="bloc validé")
        db.log_event(conn, b["clip_slug"], "decoupage", f"Bloc « {b['name']} » validé : ses {len(shots)} plans partent en production")
        left = conn.execute("SELECT COUNT(*) FROM blocks WHERE clip_slug=? AND validated=0", (b["clip_slug"],)).fetchone()[0]
        if not left:
            conn.execute("INSERT INTO reviews (clip_slug, gate, decision, comment, handled, created_at) VALUES (?,?,?,?,?,?)",
                         (b["clip_slug"], "decoupage", "approve", "tous les blocs validés", 1, db.now()))
            set_stage(conn, b["clip_slug"], "production")
    return {"block": b["num"], "clip_in_production": not left}


def block_refs_checked(conn: sqlite3.Connection, clip_slug: str, num: int, note: str = "") -> None:
    """Le scripte a vérifié les références du bloc : ses visuels peuvent partir."""
    b = conn.execute("SELECT * FROM blocks WHERE clip_slug=? AND num=?", (clip_slug, num)).fetchone()
    if b is None:
        raise ProductionError(f"Bloc inconnu : {num}")
    with db.tx(conn):
        db.update(conn, "blocks", b["id"], {"refs_checked": 1}, reason="références vérifiées par le scripte")
        db.log_event(conn, clip_slug, "decoupage", f"Bloc « {b['name']} » : références vérifiées par le scripte"
                     + (f" ({note})" if note else "") + ", les visuels partent")


def shot_ref(conn: sqlite3.Connection, shot_id: int, slug: str) -> str:
    """Relie un plan à une référence (personnage, tenue personnage-tenue, décor, objet, figurant) sans toucher
    à son texte. Le lien est gardé comme s'il avait été posé à la main."""
    from . import elements
    shot = db.get_shot(conn, shot_id)
    slug = slug.lstrip("@").strip().lower()
    e = conn.execute("SELECT id FROM elements WHERE clip_slug=? AND slug=?", (shot["clip_slug"], slug)).fetchone()
    if e:
        elements.link(conn, [shot_id], e["id"], manual=True)
        return "element"
    if conn.execute("SELECT 1 FROM characters WHERE slug=?", (slug,)).fetchone():
        elements.add_character(conn, shot_id, slug)
        return "personnage"
    lk = conn.execute("SELECT character_slug, slug FROM looks WHERE character_slug || '-' || slug = ?", (slug,)).fetchone()
    if lk:
        elements.add_character(conn, shot_id, lk["character_slug"])
        elements.set_shot_look(conn, shot_id, lk["character_slug"], lk["slug"])
        db.update(conn, "shots", shot_id, {"looks_manual": 1}, reason="tenue posée à la main")
        return "tenue"
    raise ProductionError(f"@{slug} : aucun personnage, tenue ou élément de ce nom")


def shot_in_production(conn: sqlite3.Connection, shot: dict) -> bool:
    """Un plan est en production quand le clip l'est, ou quand son bloc a été validé."""
    if db.get_clip(conn, shot["clip_slug"])["stage"] == "production":
        return True
    r = conn.execute("SELECT validated FROM blocks WHERE id=?", (shot.get("block_id"),)).fetchone()
    return bool(r and r["validated"])


def set_cut_ok(conn: sqlite3.Connection, shot_id: int, ok: bool) -> None:
    """Michael valide (ou dévalide) un plan du découpage, avant de valider le découpage entier."""
    shot = db.get_shot(conn, shot_id)
    if db.get_clip(conn, shot["clip_slug"])["stage"] not in ("script", "decoupage_review"):
        raise ProductionError("Le découpage est déjà validé")
    db.update(conn, "shots", shot_id, {"cut_ok": 1 if ok else 0}, by="michael", reason="plan validé dans le découpage" if ok else "validation retirée")


def request_shot_change(conn: sqlite3.Connection, shot_id: int, comment: str) -> None:
    """Michael demande au scénariste de modifier un seul plan du découpage."""
    shot = db.get_shot(conn, shot_id)
    if db.get_clip(conn, shot["clip_slug"])["stage"] not in ("script", "decoupage_review"):
        raise ProductionError("Le découpage est déjà validé : demande la modif dans le panneau du plan")
    if not comment.strip():
        raise ProductionError("Écris ce que tu veux changer")
    with db.tx(conn):
        conn.execute("INSERT INTO reviews (clip_slug, shot_id, gate, decision, comment, handled, created_at) "
                     "VALUES (?,?,?,?,?,?,?)", (shot["clip_slug"], shot_id, "decoupage", "change", comment.strip(), 0, db.now()))
        db.update(conn, "shots", shot_id, {"cut_ok": 0}, by="michael", reason="demande de modification du découpage")
        db.add_note(conn, shot_id, "michael", comment.strip())
        db.log_event(conn, shot["clip_slug"], "decoupage", f"Plan {shot['num']} : modif demandée au scénariste")


def request_completion(conn: sqlite3.Connection, slug: str) -> None:
    """Le découpage a des plans incomplets : le script doctor les complète (prompt détaillé,
    cadrage, mouvement) sans toucher aux timecodes ni au texte écrit par Michael."""
    clip = db.get_clip(conn, slug)
    if clip["stage"] not in ("script", "decoupage_review"):
        raise ProductionError("Le découpage est déjà validé")
    conn.execute("INSERT INTO reviews (clip_slug, gate, decision, comment, handled, created_at) VALUES (?,?,?,?,?,?)",
                 (slug, "decoupage", "change", "Compléter les plans incomplets : prompt détaillé, cadrage, mouvement, "
                  "caméra. Ne change ni les timecodes, ni les descriptions courtes, ni les prompts écrits par Michael.",
                  0, db.now()))
    db.log_event(conn, slug, "decoupage", "Complétion des plans demandée au script doctor")


def set_block_look(conn: sqlite3.Connection, slug: str, num: int, text: str) -> None:
    """Lumière et étalonnage communs aux plans d'un bloc (continuité entre plans voisins)."""
    b = conn.execute("SELECT id FROM blocks WHERE clip_slug=? AND num=?", (slug, num)).fetchone()
    if b is None:
        raise ProductionError(f"Bloc {num} inconnu dans {slug}")
    db.update(conn, "blocks", b["id"], {"look": text.strip() or None}, reason="lumière du bloc")


def block_reference(conn: sqlite3.Connection, shot: dict) -> tuple[Path | None, str]:
    """Continuité dans un bloc : le premier visuel validé du bloc (autre que ce plan)
    sert de référence de lumière et d'étalonnage, avec la phrase « look » du bloc."""
    if not shot.get("block_id"):
        return None, ""
    b = conn.execute("SELECT look FROM blocks WHERE id=?", (shot["block_id"],)).fetchone()
    look = (b["look"] or "").strip() if b else ""
    r = conn.execute(
        "SELECT a.path FROM assets a JOIN shots s ON s.id=a.shot_id WHERE s.block_id=? AND s.id!=? AND s.deleted_at IS NULL "
        "AND a.kind='image' AND a.status='validated' ORDER BY s.num, a.version DESC LIMIT 1",
        (shot["block_id"], shot["id"])).fetchone()
    ref = absp(r["path"]) if r and r["path"] else None
    if ref is not None and not ref.is_file():
        ref = None
    text = ""
    if look:
        text += f"\n\nLighting and color grade shared by the whole sequence: {look}"
    if ref is not None:
        text += ("\n\nThe last reference image is an approved frame from the same sequence: match its lighting, "
                 "color grade, lens feel and set dressing. Do not copy its framing or pose.")
    return ref, text


REF_KIND_FR = {"canon": "tête de référence", "canon_body": "référence en pied", "sheet": "planche de référence",
               "turnaround": "tour du personnage", "fullbody": "en pied", "expressions": "expressions",
               "lighting": "éclairages", "details": "détails"}


def ref_kind_label(kind: str) -> str:
    return REF_KIND_FR.get(kind, kind)


def clip_spent(conn: sqlite3.Connection, slug: str, funding: str = "cash") -> float:
    """Dépense d'un clip : images (db.clip_cost) plus prises vidéo accordées. Une prise compte à son coût réel,
    sinon à son estimation accordée ; une prise échouée ou bloquée ne compte que si un coût réel est relevé.
    funding : 'cash' (argent) ou 'credits' (enveloppes de crédits) ; une prise gratuite ne compte pas."""
    mark = "cash" if funding == "cash" else "reserve:%"
    op = "=" if funding == "cash" else "LIKE"
    r = conn.execute(
        "SELECT COALESCE(SUM(COALESCE(cost_usd, CASE WHEN status IN ('failed','blocked') THEN 0 ELSE est_usd END)),0) "
        f"FROM takes WHERE clip_slug=? AND funding {op} ?", (slug, mark)).fetchone()
    return db.clip_cost(conn, slug, funding) + float(r[0] or 0)


def _check_budget(conn: sqlite3.Connection, slug: str, extra: float, force: bool,
                  model_cfg: dict | None = None) -> None:
    clip = db.get_clip(conn, slug)
    budget = clip.get("budget_usd")
    if not budget or force:
        return
    if model_cfg and credits.funding_for(conn, model_cfg.get("provider", "fal"), extra) == "credits":
        return   # payé par des crédits : le budget en argent n'est pas touché
    spent = clip_spent(conn, slug)
    if spent + extra > budget:
        raise BudgetError(
            f"Budget du clip dépassé : {spent:.2f} $ dépensés + {extra:.2f} $ estimés > {budget:.2f} $. "
            "Demande à Michael d'augmenter le budget (riot clip budget) ou relance avec --force."
        )


def _insert_job(conn: sqlite3.Connection, table: str, target_id: int, endpoint: str,
                sub: dict, out: Path) -> int:
    cur = conn.execute(
        "INSERT INTO jobs (target_table, target_id, endpoint, provider, request_id, status_url, response_url, "
        "output_path, status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (table, target_id, endpoint, sub.get("provider", "fal"), sub["request_id"], sub["status_url"],
         sub["response_url"], rel(out), "queued", db.now(), db.now()),
    )
    return cur.lastrowid


def _create_asset(conn: sqlite3.Connection, shot: dict, kind: str, out_dir: str, ext: str,
                  prompt: str | None, model_key: str, seed: int | None, params: dict, cost: float,
                  endpoint: str, sub: dict) -> dict:
    version = db.next_asset_version(conn, shot["id"], kind)
    funding = "cash" if is_demo(shot["clip_slug"]) else \
        credits.funding_for(conn, routing.model(model_key).get("provider", "fal"), cost)
    suffix = {"lipsync": "-lipsync", "image_hd": "-hd"}.get(kind, "")
    out = studio() / "clips" / shot["clip_slug"] / out_dir / f"plan-{shot['num']:03d}{suffix}-v{version}{ext}"
    with db.tx(conn):
        conn.execute(
            "UPDATE assets SET status='superseded' WHERE shot_id=? AND kind=? AND status IN ('ready','failed')",
            (shot["id"], kind),
        )
        cur = conn.execute(
            "INSERT INTO assets (shot_id, kind, version, path, prompt, model_key, seed, params, cost_usd, funding, "
            "status, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (shot["id"], kind, version, rel(out), prompt, model_key, seed,
             json.dumps({k: v for k, v in params.items() if not str(v).startswith("data:")}),
             cost, funding, "generating", db.now()),
        )
        _insert_job(conn, "assets", cur.lastrowid, endpoint, sub, out)
    return {"asset_id": cur.lastrowid, "version": version, "path": rel(out), "cost_usd": cost,
            "request_id": sub["request_id"]}


def launch_image(conn: sqlite3.Connection, shot_id: int, force: bool = False, approved: bool = False,
                 count: int | None = None, model: str | None = None) -> dict:
    shot = db.get_shot(conn, shot_id)
    if not shot_in_production(conn, shot):
        raise ProductionError(f"Plan {shot['num']} : son bloc n'est pas encore validé par Michael")
    chk = conn.execute("SELECT refs_checked FROM blocks WHERE id=?", (shot.get("block_id"),)).fetchone()
    if chk and not chk["refs_checked"]:
        raise ProductionError(f"Plan {shot['num']} : le scripte vérifie encore les références de son bloc")
    if not shot.get("image_prompt"):
        raise ProductionError("Le plan n'a pas encore de prompt image (riot shot set --image-prompt)")
    clip = db.get_clip(conn, shot["clip_slug"])
    cfg = load_models()
    from . import image_models
    key = routing.pick_model("storyboard")
    if model is None and providers.simulated(routing.model(key).get("provider", "fal")):
        model = key                                  # simulation : le modèle payant factice
    model = model or image_models.default("visuel")
    if not model:
        raise ProductionError("Aucun modèle d'image branché (page Fournisseurs)")
    _forbid_google_image(model)
    if not providers.simulated(routing.model(key).get("provider", "fal")) or image_models.is_free(model):
        try:
            minfo = image_models.check(model)
        except image_models.ModelError as exc:
            raise ProductionError(str(exc)) from exc
    else:
        minfo = {"free": False, "refs": 6}
    free = minfo["free"]
    if not free:
        key = model
    mcfg = {"max_refs": minfo["refs"], "provider": "gratuit"} if free else routing.model(key)
    casting = {c["character_slug"]: c for c in db.casting_for_clip(conn, clip["slug"])}
    refs: list[Path] = []
    per_char = max(2, int(mcfg.get("max_refs", 6)) // max(1, len(shot["characters"]) or 1))
    look_text = ""
    for c in shot["characters"]:
        if c in casting:
            lk = shot_look(conn, shot, c, casting[c])
            refs += character_refs(conn, c, casting[c]["version"], lk, limit=per_char)
            if lk:
                d = conn.execute("SELECT description FROM looks WHERE character_slug=? AND slug=?", (c, lk)).fetchone()
                if d and d["description"]:
                    look_text += f"\n- Outfit of {c} ({lk}), identical in every shot where it appears: {d['description']}"
    if look_text:
        look_text = "\n\nOutfits (keep them exactly as in their reference photos):" + look_text
    from . import elements
    missing = elements.missing_refs(conn, shot_id)
    if missing:   # pas bloquant : le visuel part sans leur image, d'après leur fiche
        db.add_note(conn, shot_id, "machine", f"Visuel lancé sans image de référence pour : {', '.join(missing)}.")
    el_refs, el_text = elements.shot_context(conn, shot_id)
    el_text = look_text + el_text
    block_ref, block_text = block_reference(conn, shot)
    # ordre : une image par personnage, puis le décor et les objets, puis le reste du pack ;
    # le visuel validé du même bloc ferme la liste (référence de lumière)
    max_refs = int(mcfg.get("max_refs", 6))
    firsts = refs[:1] if refs else []
    room = max_refs - (1 if block_ref else 0)
    refs = (firsts + el_refs + refs[1:])[:room] + ([block_ref] if block_ref else [])
    if not block_ref:
        block_text = block_text.split("\n\nThe last reference")[0]
    el_text += block_text
    el_text = with_style(el_text, clip)
    if free:
        n = variants_count(count, free=True)
        # fournisseur déclaré gratuit dans models.yaml : aucune facture possible, le brouillon part sans accord
        wait = None if approved else (_free_quota_wait(conn, model) or (None if free_without_accord() else ASK_FREE))
        if wait:
            return _wait_free_quota(conn, "image", {"shot_id": shot_id, "force": force, "count": n, "model": model},
                                    _hash(shot_id, shot["image_prompt"], model, n),
                                    f"Plan {shot['num']} : visuel draft, {n} proposition{'s' if n > 1 else ''} "
                                    f"({minfo['label']}, gratuit)",
                                    model, wait, detail=shot["image_prompt"], clip_slug=clip["slug"], shot_id=shot_id)
        return _launch_free_image(conn, shot, shot["image_prompt"] + el_text, refs, clip, n, model)
    n = variants_count(count, free=False)
    image_urls = [fal.to_data_uri(p) for p in refs]
    unit = routing.estimate_cost(mcfg, mode="draft")
    cost = unit * n
    _check_budget(conn, clip["slug"], cost, force, mcfg)
    payload = routing.build_payload(mcfg, prompt=shot["image_prompt"] + el_text, image_urls=image_urls,
                                    aspect_ratio=clip["aspect_ratio"], mode="draft")
    if _needs_approval(mcfg.get("provider", "fal"), cost, is_demo(clip["slug"]), approved):
        return _ask_spend(conn, "image", {"shot_id": shot_id, "force": force, "count": n, "model": key},
                          _hash(shot_id, shot["image_prompt"], key, n),
                          f"Plan {shot['num']} : visuel draft, {n} proposition{'s' if n > 1 else ''}",
                          cost, mcfg, key, detail=shot["image_prompt"], clip_slug=clip["slug"], shot_id=shot_id)
    created = []
    for _ in range(n):
        sub = providers.submit(mcfg, payload, kind="image", label=f"plan {shot['num']} image")
        created.append(_create_asset(conn, shot, "image", "storyboard", ".png", shot["image_prompt"], key, None,
                                     payload, unit, mcfg["endpoint"], sub))
    db.set_shot_status(conn, shot_id, "image_gen")
    res = dict(created[0])
    res.update({"assets": [c["asset_id"] for c in created], "cost_usd": round(cost, 4), "refs": [rel(p) for p in refs]})
    return res


# Les générations gratuites tournent dans un fil à part seulement dans un processus qui dure (régie,
# worker). Lancées depuis la ligne de commande, elles vont au bout avant de rendre la main.
BACKGROUND = False

FREE_SIZE = {"16:9": (1280, 720), "9:16": (720, 1280), "1:1": (1024, 1024), "4:5": (896, 1120)}


def variants_cfg() -> dict:
    c = load_models().get("propositions") or {}
    return {"gratuit": int(c.get("gratuit", 3)), "payant": int(c.get("payant", 1)), "max": int(c.get("max", 4))}


def variants_count(count: int | None, free: bool) -> int:
    """Nombre de propositions d'un lancement : celui choisi par Michael, sinon le réglage par défaut."""
    c = variants_cfg()
    n = int(count) if count else c["gratuit" if free else "payant"]
    return max(1, min(c["max"], n))


def image_launch_info(shot: dict) -> dict:
    """Pour la régie : nombre de propositions par défaut (gratuit ou payant) ; les modèles et leurs prix
    sont dans clip.image_models.visuel."""
    c = variants_cfg()
    return {"counts": {"gratuit": c["gratuit"], "payant": c["payant"]}, "max": c["max"], "task": "visuel"}


def _launch_free_image(conn: sqlite3.Connection, shot: dict, prompt: str, refs: list[Path], clip: dict,
                       count: int = 3, model: str = "cloudflare:klein-9b") -> dict:
    """Visuel draft gratuit sur le modèle choisi par Michael : plusieurs propositions, il garde la meilleure."""
    jobs = []
    with db.tx(conn):
        conn.execute("UPDATE assets SET status='superseded' WHERE shot_id=? AND kind='image' "
                     "AND status IN ('ready','failed','generating')", (shot["id"],))
        for _ in range(count):
            version = db.next_asset_version(conn, shot["id"], "image")
            out = studio() / "clips" / shot["clip_slug"] / "storyboard" / f"plan-{shot['num']:03d}-v{version}.png"
            cur = conn.execute(
                "INSERT INTO assets (shot_id, kind, version, path, prompt, model_key, params, cost_usd, funding, status, "
                "created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (shot["id"], "image", version, rel(out), prompt, model, "{}", 0, "free", "generating", db.now()))
            jobs.append((cur.lastrowid, out))
        db.set_shot_status(conn, shot["id"], "image_gen")
    w, h = FREE_SIZE.get(clip["aspect_ratio"], (1280, 720))
    args = (jobs, shot["id"], prompt, refs[:4], w, h, model)
    if BACKGROUND:
        import threading
        threading.Thread(target=_run_free_image, args=args, daemon=True).start()
    else:
        _run_free_image(*args)
    return {"assets": [j[0] for j in jobs], "cost_usd": 0, "free": True, "refs": [rel(p) for p in refs[:4]]}


def _run_free_image(jobs: list, shot_id: int, prompt: str, refs: list[Path], w: int, h: int,
                    model: str = "cloudflare:klein-9b") -> None:
    from . import image_models
    conn = db.connect()
    errors, made = [], 0
    for asset_id, out in jobs:
        if errors:   # le modèle a déjà refusé : inutile d'insister sur les propositions suivantes
            conn.execute("UPDATE assets SET status='failed', error=? WHERE id=?", (errors[-1][:2000], asset_id))
            continue
        try:
            image_models.run_free(model, prompt, refs, out, w, h)
        except image_models.ModelError as exc:
            errors.append(str(exc))
            conn.execute("UPDATE assets SET status='failed', error=? WHERE id=?", (str(exc)[:2000], asset_id))
            continue
        conn.execute("UPDATE assets SET status='ready', model_key=? WHERE id=?", (model, asset_id))
        made += 1
    shot = db.get_shot(conn, shot_id)
    qc = load_models().get("qc", {})
    with db.tx(conn):
        if shot["status"] == "change_requested":
            pass   # Michael a demandé une modif pendant la génération : sa demande passe d'abord
        elif made:
            db.set_shot_status(conn, shot_id, "image_qc" if qc.get("images", True) else "image_review")
            db.log_event(conn, shot["clip_slug"], "asset", f"Plan {shot['num']} : {made} proposition(s) de visuel gratuites prêtes")
        else:
            db.update(conn, "shots", shot_id, {"status": "failed", "failed_step": "image"}, by="worker",
                      reason="aucune proposition de visuel n'a abouti")
            db.add_note(conn, shot_id, "machine", ("Visuel non fait. " + " · ".join(dict.fromkeys(errors)))[:400])


def launch_image_hd(conn: sqlite3.Connection, shot_id: int, force: bool = False,
                    model_key: str | None = None, approved: bool = False) -> dict:
    """Agrandit l'image de travail validée par Michael (automatique, fidèle à l'original)."""
    shot = db.get_shot(conn, shot_id)
    image = db.row(conn.execute(
        "SELECT * FROM assets WHERE shot_id=? AND kind='image' AND status='validated' ORDER BY version DESC LIMIT 1",
        (shot_id,),
    ).fetchone())
    if image is None:
        raise ProductionError("Aucune image validée par Michael pour ce plan")
    clip = db.get_clip(conn, shot["clip_slug"])
    if not model_key:
        tries = conn.execute("SELECT COUNT(*) FROM assets WHERE shot_id=? AND kind='image_hd' AND status='rejected'",
                             (shot_id,)).fetchone()[0]
        model_key = routing.pick_model("upscale_fallback" if tries else "upscale")
    mcfg = routing.model(model_key)
    cost = routing.estimate_cost(mcfg, mode="final")
    _check_budget(conn, clip["slug"], cost, force, mcfg)
    ref = image["remote_url"] if image["remote_url"] and not str(image["remote_url"]).startswith("mock://") \
        else fal.to_data_uri(absp(image["path"]))
    payload = routing.build_payload(mcfg, image_urls=[ref], mode="final")
    if _needs_approval(mcfg.get("provider", "fal"), cost, is_demo(clip["slug"]), approved):
        return _ask_spend(conn, "image_hd", {"shot_id": shot_id, "force": force, "model_key": model_key},
                          _hash(shot_id, image["id"], model_key), f"Plan {shot['num']} : visuel HD",
                          cost, mcfg, model_key, detail="Agrandissement du visuel validé",
                          clip_slug=clip["slug"], shot_id=shot_id)
    sub = providers.submit(mcfg, payload, kind="image", label=f"plan {shot['num']} HD")
    params = {**payload, "from_image": image["id"]}
    res = _create_asset(conn, shot, "image_hd", "storyboard", ".png", None, model_key, None,
                        params, cost, mcfg["endpoint"], sub)
    db.set_shot_status(conn, shot_id, "hd_gen")
    return res


def keyframe_for_video(conn: sqlite3.Connection, shot_id: int) -> dict | None:
    """L'image de départ de la vidéo : la HD si elle est retenue, sinon l'image validée."""
    hd = db.row(conn.execute(
        "SELECT * FROM assets WHERE shot_id=? AND kind='image_hd' AND status IN ('validated','ready') "
        "ORDER BY version DESC LIMIT 1", (shot_id,)).fetchone())
    if hd:
        return hd
    return db.row(conn.execute(
        "SELECT * FROM assets WHERE shot_id=? AND kind='image' AND status='validated' ORDER BY version DESC LIMIT 1",
        (shot_id,)).fetchone())


def submit_video_plan(conn: sqlite3.Connection, shot_id: int) -> dict:
    """L'orchestrateur présente à Michael le plan vidéo : modèle, prompt, coût. Rien n'est encore dépensé."""
    shot = db.get_shot(conn, shot_id)
    if shot["status"] not in ("prompt_todo", "video_review"):
        raise ProductionError(f"Le plan {shot['num']} n'est pas à l'étape du prompt vidéo ({shot['status']})")
    if not shot.get("model_key"):
        raise ProductionError("Le plan n'a pas de modèle : lance d'abord `riot route <id> --apply`")
    if not shot.get("video_prompt"):
        raise ProductionError("Le plan n'a pas de prompt vidéo (riot shot set --video-prompt)")
    est = routing.route_shot(shot, model_key=shot["model_key"])
    db.set_shot_status(conn, shot_id, "video_review")
    db.log_event(conn, shot["clip_slug"], "videoplan",
                 f"Plan {shot['num']} : plan vidéo prêt ({est['model_label']}, ~{est['cost_total_usd']:.2f} $)")
    return est


def step_actions(conn: sqlite3.Connection, shot: dict) -> dict:
    """Ce que Michael peut faire sur l'étape en cours d'un plan : la lancer maintenant, ou la passer."""
    st = shot["status"]
    run = {"image_todo": "Générer le visuel maintenant" if shot.get("image_prompt") else None,
           "failed": "Relancer le visuel" if shot.get("failed_step") == "image" and shot.get("image_prompt") else None,
           "image_review": None,
           "hd_todo": "Lancer le visuel HD maintenant",
           "prompt_todo": "Présenter le plan vidéo" if shot.get("video_prompt") and shot.get("model_key") else None,
           "draft_todo": "Lancer la vidéo draft maintenant",
           "final_todo": "Lancer la vidéo HD maintenant",
           "lipsync_todo": "Lancer le lip-sync maintenant"}.get(st)
    skip = {"image_qc": "Passer le contrôle du visuel",
            "hd_todo": "Passer le visuel HD (le visuel draft sert tel quel)",
            "hd_gen": "Passer le visuel HD", "hd_qc": "Passer le visuel HD", "hd_review": "Passer le visuel HD",
            "draft_qc": "Passer le contrôle de la vidéo",
            "final_todo": "Passer la vidéo HD (la vidéo draft sert de finale)",
            "lipsync_todo": "Passer le lip-sync"}.get(st)
    return {"run": run, "skip": skip}


def run_step(conn: sqlite3.Connection, shot_id: int, count: int | None = None, model: str | None = None) -> dict:
    """Michael lance l'étape en cours tout de suite (son clic vaut accord, le coût est affiché)."""
    shot = db.get_shot(conn, shot_id)
    st = shot["status"]
    # son clic vaut accord : la demande en attente pour ce plan est close
    conn.execute("UPDATE spend_requests SET status='done', note='lancé depuis le plan', decided_at=? "
                 "WHERE shot_id=? AND status='pending'", (db.now(), shot_id))
    if st == "image_todo" or (st == "failed" and shot.get("failed_step") == "image"):
        if st == "failed":
            db.set_shot_status(conn, shot_id, "image_todo")
        return launch_image(conn, shot_id, approved=True, count=count, model=model)
    if st == "hd_todo":
        return launch_image_hd(conn, shot_id, approved=True)
    if st == "prompt_todo":
        return submit_video_plan(conn, shot_id)
    if st == "draft_todo":
        return launch_draft(conn, shot_id)
    if st == "final_todo":
        return launch_final(conn, shot_id)
    if st == "lipsync_todo":
        return launch_lipsync(conn, shot_id)
    raise ProductionError("Rien à lancer à cette étape")


def skip_step(conn: sqlite3.Connection, shot_id: int) -> str:
    """Michael passe l'étape en cours ; le plan va à l'étape suivante avec ce qui existe déjà."""
    shot = db.get_shot(conn, shot_id)
    st = shot["status"]
    nxt = {"image_qc": "image_review", "hd_todo": "prompt_todo", "hd_gen": "prompt_todo", "hd_qc": "prompt_todo",
           "hd_review": "prompt_todo", "draft_qc": "draft_review", "lipsync_todo": "final_review"}.get(st)
    with db.tx(conn):
        if st == "final_todo":
            draft = db.latest_asset(conn, shot_id, "draft")
            if not draft:
                raise ProductionError("Pas de vidéo draft à garder comme finale")
        elif nxt is None:
            raise ProductionError("Cette étape ne se passe pas")
        else:
            db.set_shot_status(conn, shot_id, nxt)
        db.add_note(conn, shot_id, "michael", f"Étape passée par Michael ({st}).")
    if st == "final_todo":
        return _keep_draft_as_final(conn, shot, draft)["status"]
    return nxt


def regenerate_image(conn: sqlite3.Connection, shot_id: int, prompt: str | None = None,
                     count: int | None = None, model: str | None = None) -> dict:
    """Michael réécrit le prompt du visuel (ou le garde) et relance tout de suite (son clic vaut accord)."""
    shot = db.get_shot(conn, shot_id)
    if shot["status"] not in ("image_todo", "image_qc", "image_review", "change_requested", "failed", "prompt_todo",
                              "hd_todo", "hd_review", "video_review"):
        raise ProductionError("La vidéo de ce plan est déjà partie : demande une modif pour revenir au visuel")
    with db.tx(conn):
        if prompt is not None and prompt.strip() and prompt.strip() != (shot.get("image_prompt") or "").strip():
            db.update(conn, "shots", shot_id, {"image_prompt": prompt.strip()}, by="michael", reason="prompt du visuel réécrit")
            db.add_note(conn, shot_id, "michael", "Prompt du visuel réécrit par Michael.")
        db.set_shot_status(conn, shot_id, "image_todo")
        conn.execute("UPDATE spend_requests SET status='done', note='relancé depuis le plan', decided_at=? "
                     "WHERE shot_id=? AND status='pending'", (db.now(), shot_id))
    return launch_image(conn, shot_id, approved=True, count=count, model=model)


def upload_shot_asset(conn: sqlite3.Connection, shot_id: int, kind: str, src: str | Path) -> dict:
    """Michael dépose son propre contenu pour une étape du plan (fait ailleurs, à la main).
    Il devient une proposition comme les autres et le plan passe à la validation de cette étape."""
    targets = {"image": ("storyboard", IMAGE_EXT, "image_review"), "image_hd": ("storyboard", IMAGE_EXT, "prompt_todo"),
               "draft": ("drafts", VIDEO_EXT, "draft_review"), "final": ("finals", VIDEO_EXT, "final_review")}
    if kind not in targets:
        raise ProductionError("Étape : image, image_hd, draft ou final")
    folder, exts, nxt = targets[kind]
    src = Path(src)
    if src.suffix.lower() not in exts:
        raise ProductionError("Une image est attendue" if exts is IMAGE_EXT else "Une vidéo est attendue (mp4, mov, webm)")
    shot = db.get_shot(conn, shot_id)
    version = db.next_asset_version(conn, shot_id, kind)
    suffix = {"image_hd": "-hd"}.get(kind, "")
    dest = studio() / "clips" / shot["clip_slug"] / folder / f"plan-{shot['num']:03d}{suffix}-v{version}-michael{src.suffix.lower()}"
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(src, dest)
    if kind in ("draft", "final"):
        from .providers._http import strip_audio
        try:
            strip_audio(dest)   # la musique vient de Suno
        except Exception:   # noqa: BLE001 - une vidéo sans piste son passe telle quelle
            pass
    with db.tx(conn):
        cur = conn.execute(
            "INSERT INTO assets (shot_id, kind, version, path, prompt, model_key, params, cost_usd, funding, status, created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (shot_id, kind, version, rel(dest), None, "michael", "{}", 0, "free", "validated" if kind == "image_hd" else "ready",
             db.now()))
        db.set_shot_status(conn, shot_id, nxt)
        db.add_note(conn, shot_id, "michael", f"Contenu déposé par Michael pour l'étape {KIND_LABEL.get(kind, kind)} (v{version}).")
        db.log_event(conn, shot["clip_slug"], "asset", f"Plan {shot['num']} : {KIND_LABEL.get(kind, kind)} déposé par Michael")
    return {"asset_id": cur.lastrowid, "version": version, "status": nxt}


MICHAEL_CHOICE = "Choisi par Michael"
# Le modèle vidéo d'un plan se change tant que la vidéo n'est pas partie.
MODEL_OPEN_STATUSES = {"image_todo", "image_gen", "image_qc", "image_review", "hd_todo", "hd_gen", "hd_qc",
                       "hd_review", "prompt_todo", "video_review", "change_requested", "failed"}


def choose_model(conn: sqlite3.Connection, shot_id: int, model_key: str) -> dict:
    """Michael choisit le modèle vidéo d'un plan, à tout moment avant le lancement de la vidéo."""
    shot = db.get_shot(conn, shot_id)
    clip = db.get_clip(conn, shot["clip_slug"])
    if shot_in_production(conn, shot) and shot["status"] not in MODEL_OPEN_STATUSES:
        raise ProductionError("La vidéo de ce plan est déjà partie : demande une modif pour changer de modèle")
    cfg = routing.model(model_key)
    if cfg.get("kind") != "video":
        raise ProductionError(f"{model_key} n'est pas un modèle vidéo")
    if not routing.provider_usable(cfg.get("provider", "fal")):
        raise ProductionError(f"Le fournisseur {cfg.get('provider')} n'est pas branché")
    est = routing.route_shot({**shot, "aspect_ratio": clip["aspect_ratio"]}, model_key=model_key)
    db.update(conn, "shots", shot_id, {"model_key": model_key, "tier": est["tier"], "route_reason": MICHAEL_CHOICE},
              by="michael", reason="modèle vidéo choisi")
    if shot["status"] == "video_review" and shot.get("model_key") != model_key:
        db.add_note(conn, shot_id, "machine", f"Modèle changé pour {est['model_label']} : "
                    "le prompt vidéo a été écrit pour l'ancien modèle, relis-le avant de valider.")
    db.log_event(conn, shot["clip_slug"], "videoplan", f"Plan {shot['num']} : modèle choisi par Michael, {est['model_label']}")
    return est


def choose_lipsync(conn: sqlite3.Connection, shot_id: int, model_key: str | None) -> dict:
    """Michael choisit le lip-sync d'un plan chanté (vide = celui par défaut)."""
    shot = db.get_shot(conn, shot_id)
    if shot["status"] in ("lipsync_gen", "done"):
        raise ProductionError("Le lip-sync de ce plan est déjà fait ou en cours")
    if model_key:
        cfg = routing.model(model_key)
        if cfg.get("kind") != "lipsync":
            raise ProductionError(f"{model_key} n'est pas un modèle de lip-sync")
    db.update(conn, "shots", shot_id, {"lipsync_key": model_key or None}, by="michael", reason="lip-sync choisi")
    return db.get_shot(conn, shot_id)


def edit_video_prompt(conn: sqlite3.Connection, shot_id: int, prompt: str) -> None:
    shot = db.get_shot(conn, shot_id)
    if shot["status"] != "video_review":
        raise ProductionError("Le prompt se modifie au moment de valider le plan vidéo")
    if not prompt.strip():
        raise ProductionError("Le prompt est vide")
    db.update(conn, "shots", shot_id, {"video_prompt": prompt.strip()}, by="michael", reason="prompt vidéo réécrit")
    db.log_event(conn, shot["clip_slug"], "videoplan", f"Plan {shot['num']} : prompt vidéo modifié par Michael")


def launch_draft(conn: sqlite3.Connection, shot_id: int, force: bool = False) -> dict:
    shot = db.get_shot(conn, shot_id)
    if not shot.get("video_prompt"):
        raise ProductionError("Le plan n'a pas de prompt vidéo (riot shot set --video-prompt)")
    if not shot.get("model_key"):
        raise ProductionError("Le plan n'a pas de modèle : lance d'abord `riot route <id> --apply`")
    image = keyframe_for_video(conn, shot_id)
    if image is None:
        raise ProductionError("Aucune image validée par Michael pour ce plan")
    clip = db.get_clip(conn, shot["clip_slug"])
    mcfg = routing.model(shot["model_key"])
    if not is_demo(clip["slug"]) and not routing.provider_usable(mcfg.get("provider", "fal")):
        raise ProductionError(f"Le fournisseur {mcfg.get('provider')} n'est pas branché")
    duration = routing.choose_duration(mcfg, routing.shot_seconds(shot))
    seed = shot.get("seed") or random.randint(1, 2**31 - 1)
    cost = routing.estimate_cost(mcfg, duration, "draft")
    _check_budget(conn, clip["slug"], cost, force, mcfg)
    image_ref = image["remote_url"] if image["remote_url"] and not str(image["remote_url"]).startswith("mock://") \
        else fal.to_data_uri(absp(image["path"]))
    payload = routing.build_payload(
        mcfg, prompt=shot["video_prompt"], image_urls=[image_ref], duration=duration, seed=seed,
        negative_prompt=shot.get("negative_prompt"), aspect_ratio=clip["aspect_ratio"], mode="draft",
    )
    sub = providers.submit(mcfg, payload, kind="video", label=f"plan {shot['num']} draft",
                     seconds=duration)
    res = _create_asset(conn, shot, "draft", "drafts", ".mp4", shot["video_prompt"], shot["model_key"], seed,
                        payload, cost, mcfg["endpoint"], sub)
    db.update(conn, "shots", shot_id, {"seed": seed}, by="worker", reason="brouillon vidéo lancé")
    db.set_shot_status(conn, shot_id, "draft_gen")
    return res


def launch_final(conn: sqlite3.Connection, shot_id: int, force: bool = False) -> dict:
    """Rendu final du draft validé : upscale (identique au draft) ou re-rendu même seed."""
    shot = db.get_shot(conn, shot_id)
    draft = db.row(conn.execute(
        "SELECT * FROM assets WHERE shot_id=? AND kind='draft' AND status='validated' ORDER BY version DESC LIMIT 1",
        (shot_id,),
    ).fetchone())
    if draft is None:
        raise ProductionError("Aucun draft validé pour ce plan")
    clip = db.get_clip(conn, shot["clip_slug"])
    vcfg = routing.model(draft["model_key"])
    final_mode = vcfg.get("final_mode", "upscale")
    duration = routing.choose_duration(vcfg, routing.shot_seconds(shot))
    if final_mode == "keep":
        return _keep_draft_as_final(conn, shot, draft)
    if final_mode == "upscale":
        key = load_models()["upscale"]
        mcfg = routing.model(key)
        video_ref = draft["remote_url"] or fal.to_data_uri(absp(draft["path"]))
        payload = routing.build_payload(mcfg, video_url=video_ref, mode="final")
        prompt, seed = draft["prompt"], draft["seed"]
    else:
        key, mcfg = draft["model_key"], vcfg
        image = keyframe_for_video(conn, shot_id)
        image_ref = image["remote_url"] or fal.to_data_uri(absp(image["path"]))
        payload = routing.build_payload(
            mcfg, prompt=draft["prompt"], image_urls=[image_ref], duration=duration, seed=draft["seed"],
            negative_prompt=shot.get("negative_prompt"), aspect_ratio=clip["aspect_ratio"], mode="final",
        )
        prompt, seed = draft["prompt"], draft["seed"]
    cost = routing.estimate_cost(mcfg, duration, "final")
    _check_budget(conn, clip["slug"], cost, force, mcfg)
    sub = providers.submit(mcfg, payload, kind="video", label=f"plan {shot['num']} final",
                     seconds=duration)
    res = _create_asset(conn, shot, "final", "finals", ".mp4", prompt, key, seed, payload, cost,
                        mcfg["endpoint"], sub)
    db.set_shot_status(conn, shot_id, "final_gen")
    res["final_mode"] = final_mode
    return res


def _keep_draft_as_final(conn: sqlite3.Connection, shot: dict, draft: dict) -> dict:
    """Modèle sans basse résolution : le draft validé est déjà le final."""
    version = db.next_asset_version(conn, shot["id"], "final")
    src = absp(draft["path"])
    out = studio() / "clips" / shot["clip_slug"] / "finals" / f"plan-{shot['num']:03d}-v{version}{src.suffix}"
    out.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(src, out)
    next_status = "lipsync_todo" if shot["singing"] and not routing.native_lipsync(shot.get("model_key")) else "final_review"
    with db.tx(conn):
        cur = conn.execute(
            "INSERT INTO assets (shot_id, kind, version, path, remote_url, prompt, model_key, seed, params, "
            "cost_usd, status, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (shot["id"], "final", version, rel(out), draft["remote_url"], draft["prompt"], draft["model_key"],
             draft["seed"], json.dumps({"final_mode": "keep", "from_draft": draft["id"]}), 0.0, "ready", db.now()),
        )
        db.set_shot_status(conn, shot["id"], next_status)
    return {"asset_id": cur.lastrowid, "version": version, "path": rel(out), "cost_usd": 0.0,
            "final_mode": "keep", "status": next_status}


def launch_lipsync(conn: sqlite3.Connection, shot_id: int, force: bool = False) -> dict:
    shot = db.get_shot(conn, shot_id)
    clip = db.get_clip(conn, shot["clip_slug"])
    final = db.row(conn.execute(
        "SELECT * FROM assets WHERE shot_id=? AND kind='final' AND status IN ('ready','validated') "
        "ORDER BY version DESC LIMIT 1",
        (shot_id,),
    ).fetchone())
    if final is None:
        raise ProductionError("Pas de rendu final pour ce plan")
    voice = clip.get("vocals_path") or clip.get("song_path")
    if not voice:
        raise ProductionError("Ni piste voix ni morceau pour ce clip")
    slice_path = studio() / clip["dir"] / "work" / f"voix-plan-{shot['num']:03d}.mp3"
    media.cut_audio(absp(voice), float(shot["t_start"]), float(shot["t_end"]), slice_path)
    key = routing.lipsync_model_key(routing.shot_seconds(shot), shot.get("lipsync_key"))
    mcfg = routing.model(key)
    if not routing.provider_usable(mcfg.get("provider", "fal")):
        raise ProductionError(f"Lip-sync impossible : {mcfg.get('label', key)} passe par {mcfg.get('provider')}, "
                              "qui n'est pas branché. Choisis un autre lip-sync sur le plan, ou branche ce fournisseur.")
    video_ref = final["remote_url"] or fal.to_data_uri(absp(final["path"]))
    payload = routing.build_payload(mcfg, video_url=video_ref, audio_url=fal.to_data_uri(slice_path), mode="final")
    cost = routing.estimate_cost(mcfg, routing.shot_seconds(shot), "final")
    _check_budget(conn, clip["slug"], cost, force, mcfg)
    sub = providers.submit(mcfg, payload, kind="video", label=f"plan {shot['num']} lipsync",
                     seconds=routing.shot_seconds(shot))
    res = _create_asset(conn, shot, "lipsync", "finals", ".mp4", None, key, final["seed"], payload, cost,
                        mcfg["endpoint"], sub)
    db.set_shot_status(conn, shot_id, "lipsync_gen")
    return res


# --- Fin de génération -------------------------------------------------------

KIND_LABEL = {"image": "image de travail", "image_hd": "image HD", "draft": "brouillon vidéo",
              "final": "rendu final", "lipsync": "lip-sync"}

def on_job_done(conn: sqlite3.Connection, job: dict, result: dict) -> None:
    """Le worker a récupéré le résultat d'un job : on télécharge et on fait avancer le plan."""
    table = job["target_table"]
    if table == "element_images":
        from . import elements
        elements.on_job_done(conn, job, result)
        return
    if table == "character_assets":
        asset = db.row(conn.execute("SELECT * FROM character_assets WHERE id=?", (job["target_id"],)).fetchone())
        mcfg = routing.model(asset["model_key"])
        url = routing.extract_output(result, mcfg["output"])
        dest = absp(job["output_path"])
        dest = dest.with_suffix(_ext_from_url(url, dest.suffix))
        providers.download(url, dest, job.get("provider") or "fal")
        with db.tx(conn):
            conn.execute("UPDATE character_assets SET status='proposed', path=?, remote_url=? WHERE id=?",
                         (rel(dest), None if str(url).startswith("data:") else url, asset["id"]))
            conn.execute("UPDATE jobs SET status='done', updated_at=? WHERE id=?", (db.now(), job["id"]))
        return

    asset = db.row(conn.execute("SELECT * FROM assets WHERE id=?", (job["target_id"],)).fetchone())
    mcfg = routing.model(asset["model_key"])
    url = routing.extract_output(result, mcfg["output"])
    dest = absp(job["output_path"])
    dest = dest.with_suffix(_ext_from_url(url, dest.suffix))
    providers.download(url, dest, job.get("provider") or "fal")
    if asset["kind"] in ("draft", "final"):
        # la musique vient de Suno : aucune piste son ne doit rester dans les plans
        from .providers._http import strip_audio
        strip_audio(dest)
    seed = result.get("seed") if isinstance(result, dict) else None
    shot = db.get_shot(conn, asset["shot_id"])
    qc = load_models().get("qc", {})
    next_status = {
        "image": "image_qc" if qc.get("images", True) else "image_review",
        "image_hd": "hd_qc" if qc.get("images_hd", True) else "prompt_todo",
        "draft": "draft_qc" if qc.get("drafts", False) else "draft_review",
        "final": "lipsync_todo" if shot["singing"] and not routing.native_lipsync(shot.get("model_key")) else "final_review",
        "lipsync": "final_review",
    }[asset["kind"]]
    # Une URL « data: » (Vertex renvoie la vidéo en base64) ne se garde pas en base :
    # le fichier est sur disque, et 3 Mo de base64 partiraient dans chaque réponse de l'API.
    remote = None if str(url).startswith("data:") else url
    with db.tx(conn):
        conn.execute(
            "UPDATE assets SET status='ready', path=?, remote_url=?, seed=COALESCE(seed, ?) WHERE id=?",
            (rel(dest), remote, seed, asset["id"]),
        )
        conn.execute("UPDATE jobs SET status='done', updated_at=? WHERE id=?", (db.now(), job["id"]))
        if not _siblings_generating(conn, asset) and shot["status"] != "change_requested":
            db.set_shot_status(conn, shot["id"], next_status)
        db.log_event(conn, shot["clip_slug"], "asset",
                     f"Plan {shot['num']} : {KIND_LABEL.get(asset['kind'], asset['kind'])} v{asset['version']} prêt")


def _siblings_generating(conn: sqlite3.Connection, asset: dict) -> bool:
    """Autres propositions du même lancement encore en route (plusieurs visuels draft payants)."""
    return asset["kind"] == "image" and conn.execute(
        "SELECT 1 FROM assets WHERE shot_id=? AND kind='image' AND status='generating' AND id!=?",
        (asset["shot_id"], asset["id"])).fetchone() is not None


def _siblings_ready(conn: sqlite3.Connection, asset: dict) -> bool:
    return conn.execute("SELECT 1 FROM assets WHERE shot_id=? AND kind='image' AND status='ready' AND id!=?",
                        (asset["shot_id"], asset["id"])).fetchone() is not None


def on_job_failed(conn: sqlite3.Connection, job: dict, error: str) -> None:
    with db.tx(conn):
        conn.execute("UPDATE jobs SET status='failed', last_error=?, updated_at=? WHERE id=?",
                     (error[:2000], db.now(), job["id"]))
        if job["target_table"] in ("character_assets", "element_images"):
            conn.execute(f"UPDATE {job['target_table']} SET status='failed', error=? WHERE id=?",
                         (error[:2000], job["target_id"]))
            return
        conn.execute("UPDATE assets SET status='failed', error=?, cost_usd=0 WHERE id=?",
                     (error[:2000], job["target_id"]))
        asset = db.row(conn.execute("SELECT * FROM assets WHERE id=?", (job["target_id"],)).fetchone())
        shot = db.get_shot(conn, asset["shot_id"])
        if asset["kind"] == "image" and _siblings_generating(conn, asset):
            pass   # d'autres propositions sont encore en route : le plan attend
        elif asset["kind"] == "image" and _siblings_ready(conn, asset):
            qc = load_models().get("qc", {})
            db.set_shot_status(conn, shot["id"], "image_qc" if qc.get("images", True) else "image_review")
        else:
            db.update(conn, "shots", shot["id"], {"status": "failed", "failed_step": asset["kind"]}, by="worker",
                      reason="génération en échec")
        db.add_note(conn, shot["id"], "machine", f"Échec {KIND_LABEL.get(asset['kind'], asset['kind'])} v{asset['version']} : {error[:400]}")
        db.log_event(conn, shot["clip_slug"], "error", f"Plan {shot['num']} : échec {asset['kind']} — {error[:200]}")


# --- Contrôle qualité (agent) ------------------------------------------------

def qc_result(conn: sqlite3.Connection, shot_id: int, passed: bool, note: str = "") -> str:
    shot = db.get_shot(conn, shot_id)
    if shot["status"] not in ("image_qc", "hd_qc", "draft_qc"):
        raise ProductionError(f"Le plan {shot['num']} n'est pas en contrôle ({shot['status']})")
    kind = {"image_qc": "image", "hd_qc": "image_hd", "draft_qc": "draft"}[shot["status"]]
    retries_cfg = load_models().get("qc", {}).get("max_auto_retries", 2)
    if isinstance(retries_cfg, dict):
        retries_cfg = retries_cfg.get({"image": "images", "image_hd": "images_hd", "draft": "drafts"}[kind], 1)
    max_retries = int(retries_cfg)
    # R-F7 : la HD contrôlée attend toujours Michael, qui clôt ainsi la partie visuelle du plan
    pass_status = {"image": "image_review", "image_hd": "hd_review", "draft": "draft_review"}[kind]
    retry_status = {"image": "image_todo", "image_hd": "hd_todo", "draft": "draft_todo"}[kind]
    giveup_status = {"image": "image_review", "image_hd": "hd_review", "draft": "draft_review"}[kind]
    asset = db.latest_asset(conn, shot_id, kind)
    if passed:
        status = pass_status
        db.update(conn, "shots", shot_id, {"qc_retries": 0}, reason="contrôle terminé")
    elif kind == "image":
        # visuel draft : l'avis du contrôleur est un conseil. Les propositions restent visibles,
        # Michael garde celle qu'il veut ou relance (rien ne se relance sans son accord).
        status = "image_review"
        db.update(conn, "shots", shot_id, {"qc_retries": 0}, reason="contrôle terminé")
        db.add_note(conn, shot_id, "controleur", f"Avis du contrôleur sur les propositions : {note}")
    elif shot["qc_retries"] < max_retries:
        status = retry_status
        db.update(conn, "shots", shot_id, {"qc_retries": shot["qc_retries"] + 1}, reason="contrôle refusé")
        db.add_note(conn, shot_id, "controleur", f"Contrôle {KIND_LABEL[kind]} refusé : {note}")
        if asset:
            conn.execute("UPDATE assets SET status='rejected', error=? WHERE id=?", (f"QC : {note}", asset["id"]))
    else:
        # trop d'essais : Michael tranche avec la remarque de l'agent
        status = giveup_status
        db.update(conn, "shots", shot_id, {"qc_retries": 0}, reason="contrôle terminé")
        db.add_note(conn, shot_id, "controleur", f"À vérifier (contrôle auto non concluant) : {note}")
        if kind == "image_hd" and asset and asset["status"] == "rejected":
            conn.execute("UPDATE assets SET status='ready' WHERE id=?", (asset["id"],))
    db.set_shot_status(conn, shot_id, status)
    db.log_event(conn, shot["clip_slug"], "qc",
                 f"Plan {shot['num']} : contrôle {KIND_LABEL[kind]} {'OK' if passed else 'refusé'} {note}".strip())
    return status


def qc_frames(conn: sqlite3.Connection, shot_id: int) -> list[str]:
    """Extrait des images du dernier draft pour que l'agent puisse le regarder."""
    asset = db.latest_asset(conn, shot_id, "draft")
    if asset is None or not asset["path"]:
        raise ProductionError("Pas de draft à contrôler")
    out = absp(asset["path"]).parent / f".frames-{Path(asset['path']).stem}"
    return [str(p) for p in media.extract_frames(absp(asset["path"]), out, 3)]


# --- Validations de Michael --------------------------------------------------

def review_decoupage(conn: sqlite3.Connection, slug: str, decision: str, comment: str = "") -> None:
    clip = db.get_clip(conn, slug)
    if clip["stage"] != "decoupage_review":
        raise ProductionError("Le découpage n'est pas en attente de validation")
    with db.tx(conn):
        conn.execute(
            "INSERT INTO reviews (clip_slug, gate, decision, comment, handled, created_at) VALUES (?,?,?,?,?,?)",
            (slug, "decoupage", decision, comment, 1 if decision == "approve" else 0, db.now()),
        )
        if decision == "approve":
            set_stage(conn, slug, "production")
            db.update_where(conn, "blocks", "clip_slug=?", (slug,), {"validated": 1}, by="michael", reason="découpage validé")


def review_shot(conn: sqlite3.Connection, shot_id: int, decision: str, comment: str = "",
                asset_id: int | None = None) -> str:
    """Décision de Michael sur un plan en attente.

    Portes : images (image de travail), hd (écart signalé sur la HD), videoplan
    (prompt + modèle + coût), drafts, finals. Décisions : approve, change, et pour
    la porte hd, use_work_image (garder l'image de travail comme départ de la vidéo).
    """
    shot = db.get_shot(conn, shot_id)
    gate = db.REVIEW_STATUSES.get(shot["status"])
    if gate is None and asset_id and decision == "approve" and shot["status"] in ("image_todo", "image_qc", "change_requested"):
        # Michael garde une proposition sans attendre le contrôleur ni une relance
        a = conn.execute("SELECT kind FROM assets WHERE id=? AND shot_id=?", (asset_id, shot_id)).fetchone()
        if a and a["kind"] == "image":
            gate = "images"
    at_gate = gate is not None
    if gate is None and decision == "change":
        # une demande de modif est possible à toute étape : l'orchestrateur la trie
        gate = _gate_for_status(shot["status"])
    if gate is None:
        raise ProductionError(f"Le plan {shot['num']} n'attend pas de validation ({shot['status']})")
    if decision not in ("approve", "change", "use_work_image"):
        raise ProductionError("Décision : approve, change ou use_work_image")
    if decision == "use_work_image" and gate != "hd":
        raise ProductionError("use_work_image ne vaut que pour la HD")
    if decision == "change" and not comment.strip():
        raise ProductionError("Explique la modification souhaitée")
    kind = {"images": "image", "hd": "image_hd", "videoplan": None, "drafts": "draft", "finals": None}[gate]
    if asset_id:
        asset = db.row(conn.execute("SELECT * FROM assets WHERE id=? AND shot_id=?", (asset_id, shot_id)).fetchone())
    elif kind:
        asset = db.latest_asset(conn, shot_id, kind)
    elif gate == "finals":
        asset = db.latest_asset(conn, shot_id, "lipsync") if shot["singing"] else None
        asset = asset or db.latest_asset(conn, shot_id, "final")
    else:
        asset = None
    with db.tx(conn):
        conn.execute(
            "INSERT INTO reviews (clip_slug, shot_id, asset_id, gate, decision, comment, handled, created_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (shot["clip_slug"], shot_id, asset["id"] if asset else None, gate,
             "change" if decision == "change" else "approve", comment, 0 if decision == "change" else 1, db.now()),
        )
        if decision == "change":
            db.add_note(conn, shot_id, "michael", comment)
        if decision == "use_work_image":
            if asset:
                conn.execute("UPDATE assets SET status='rejected' WHERE id=?", (asset["id"],))
            new_status = "prompt_todo"
        elif decision == "approve":
            if asset:
                conn.execute("UPDATE assets SET status='validated' WHERE id=?", (asset["id"],))
                conn.execute(
                    "UPDATE assets SET status='superseded' WHERE shot_id=? AND kind=? AND id!=? AND status='ready'",
                    (shot_id, asset["kind"], asset["id"]),
                )
            new_status = {"images": "hd_todo", "hd": "prompt_todo", "videoplan": "draft_todo",
                          "drafts": "final_todo", "finals": "done"}[gate]
            if gate == "images" and not db.get_clip(conn, shot["clip_slug"]).get("visual_hd"):
                new_status = "prompt_todo"   # pas de visuel HD : le visuel validé part tel quel vers la vidéo
            if gate == "images":
                # une proposition gardée annule la relance en attente
                conn.execute("UPDATE spend_requests SET status='refused', note='Michael a gardé une proposition', "
                             "decided_at=? WHERE shot_id=? AND action='image' AND status='pending'", (db.now(), shot_id))
                # une nouvelle image validée rend caduques les HD précédentes
                conn.execute("UPDATE assets SET status='superseded' WHERE shot_id=? AND kind='image_hd' "
                             "AND status IN ('ready','validated')", (shot_id,))
            if gate == "finals":
                for k in ("final", "lipsync"):
                    other = db.latest_asset(conn, shot_id, k)
                    if other and other["status"] == "ready":
                        conn.execute("UPDATE assets SET status='validated' WHERE id=?", (other["id"],))
        else:
            if asset and at_gate and asset["status"] in ("ready", "validated"):
                conn.execute("UPDATE assets SET status='rejected' WHERE id=?", (asset["id"],))
            # le lancement en attente portait sur l'ancienne version du plan
            conn.execute("UPDATE spend_requests SET status='refused', note='remplacé par une demande de modif', "
                         "decided_at=? WHERE shot_id=? AND status='pending'", (db.now(), shot_id))
            new_status = "change_requested"
        db.set_shot_status(conn, shot_id, new_status)
        _maybe_finish_clip(conn, shot["clip_slug"])
    return new_status


def _gate_for_status(status: str) -> str:
    """Étape d'un plan hors porte de validation, pour ranger une demande de modif."""
    if status.startswith("hd_"):
        return "hd"
    if status in ("prompt_todo",):
        return "videoplan"
    if status.startswith("draft_"):
        return "drafts"
    if status.startswith(("final_", "lipsync_")) or status == "done":
        return "finals"
    return "images"


def approve_all(conn: sqlite3.Connection, slug: str, gate: str, block_id: int | None = None) -> int:
    status = {v: k for k, v in db.REVIEW_STATUSES.items()}.get(gate)
    if not status:
        raise ProductionError(f"Porte inconnue : {gate}")
    q, params = "SELECT id FROM shots WHERE clip_slug=? AND status=? AND deleted_at IS NULL", [slug, status]
    if block_id:
        q += " AND block_id=?"
        params.append(block_id)
    ids = [r["id"] for r in conn.execute(q + " ORDER BY num", params).fetchall()]
    for sid in ids:
        review_shot(conn, sid, "approve")
    return len(ids)


ROUTES = {
    "storyboard": "image_todo",   # l'image ne va pas (compo, décor, tenue, visage)
    "hd": "hd_todo",              # la HD a perdu quelque chose : on refait l'agrandissement
    "prompteur": "prompt_todo",   # mouvement, caméra, action à réécrire
    "routeur": "prompt_todo",     # rendu insuffisant : on monte d'un palier
    "finition": "final_todo",     # refaire le rendu final / lip-sync
    "script": "image_todo",       # le plan lui-même change (description, durée)
}


def handle_review(conn: sqlite3.Connection, review_id: int, route: str, note: str = "") -> dict:
    """L'orchestrateur a trié un retour de Michael : on renvoie le plan à la bonne étape."""
    if route not in ROUTES:
        raise ProductionError(f"Route inconnue : {route} ({', '.join(ROUTES)})")
    rv = db.row(conn.execute("SELECT * FROM reviews WHERE id=?", (review_id,)).fetchone())
    if rv is None or rv["handled"]:
        raise ProductionError("Retour inconnu ou déjà traité")
    with db.tx(conn):
        if rv["gate"] == "decoupage":
            conn.execute("UPDATE reviews SET handled=1, route=?, handled_note=? WHERE id=?", (route, note, review_id))
            return {"review": review_id, "route": route}
        shot = db.get_shot(conn, rv["shot_id"])
        status = ROUTES[route]
        if route == "routeur":
            db.update(conn, "shots", shot["id"], {"tier": routing.upgrade_tier(shot.get("tier")), "model_key": None},
                      reason=f"retour de Michael trié vers {route}")
        if route in ("storyboard", "script"):
            db.update(conn, "shots", shot["id"], {"seed": None}, reason=f"retour de Michael trié vers {route}")
        db.update(conn, "shots", shot["id"], {"qc_retries": 0}, reason=f"retour de Michael trié vers {route}")
        if note:
            db.add_note(conn, shot["id"], "orchestrateur", f"Retour envoyé vers {route} : {note}")
        db.set_shot_status(conn, shot["id"], status)
        conn.execute("UPDATE reviews SET handled=1, route=?, handled_note=? WHERE id=?", (route, note, review_id))
        db.log_event(conn, shot["clip_slug"], "retour", f"Plan {shot['num']} renvoyé vers {route}")
    return {"review": review_id, "shot": shot["num"], "route": route, "status": status}


DISCARD_GATE = {"image": ("image_review", "image_qc"), "image_hd": ("hd_review",), "draft": ("draft_review",),
                "final": ("final_review",), "lipsync": ("final_review",)}
DISCARD_LABEL = {"image": "proposition de visuel", "image_hd": "version HD du visuel", "draft": "vidéo draft",
                 "final": "vidéo HD", "lipsync": "version lip-sync"}


def discard_asset(conn: sqlite3.Connection, asset_id: int, note: str = "") -> dict:
    """R-B8 : Michael écarte une proposition. S'il n'en reste plus à l'étape en attente, le plan repart."""
    a = db.row(conn.execute("SELECT * FROM assets WHERE id=?", (asset_id,)).fetchone())
    if a is None or a["kind"] not in DISCARD_GATE:
        raise ProductionError("Proposition inconnue")
    if a["status"] == "validated":
        raise ProductionError("Déjà validée : passe par « Corriger » sur cette étape")
    if a["status"] not in ("ready", "rejected"):
        raise ProductionError("Cette proposition n'est pas prête")
    shot = db.get_shot(conn, a["shot_id"])
    label = DISCARD_LABEL[a["kind"]]
    with db.tx(conn):
        conn.execute("UPDATE assets SET status='rejected', error=? WHERE id=?",
                     ("Écartée par Michael" + (f" : {note.strip()}" if note.strip() else ""), asset_id))
        if note.strip():
            db.add_note(conn, shot["id"], "michael", f"{label} v{a['version']} écartée : {note.strip()}")
        db.log_event(conn, shot["clip_slug"], "retour", f"Plan {shot['num']} : {label} v{a['version']} écartée par Michael")
    left = conn.execute("SELECT COUNT(*) FROM assets WHERE shot_id=? AND kind=? AND status='ready'",
                        (shot["id"], a["kind"])).fetchone()[0]
    status = shot["status"]
    if not left and status in DISCARD_GATE[a["kind"]]:
        if a["kind"] == "image":
            with db.tx(conn):
                db.add_note(conn, shot["id"], "michael", "Toutes les propositions du visuel sont écartées"
                            + (f" : {note.strip()}" if note.strip() else ", propose autre chose."))
                db.update(conn, "shots", shot["id"], {"seed": None, "qc_retries": 0}, reason="propositions écartées par Michael")
                db.set_shot_status(conn, shot["id"], "image_todo")
            status = "image_todo"
        else:
            status = review_shot(conn, shot["id"], "change",
                                 f"J'ai écarté la {label}" + (f" : {note.strip()}" if note.strip() else "."), asset_id)
    return {"asset": asset_id, "left": left, "status": status}


REDO_STEPS = {
    # étape à refaire : (porte, route, sorte de l'asset validé, sortes produites ensuite)
    "image": ("images", "storyboard", "image", ("image_hd", "draft", "final", "lipsync")),
    "hd": ("hd", "hd", "image_hd", ("draft", "final", "lipsync")),
    "plan": ("videoplan", "prompteur", None, ("draft", "final", "lipsync")),
}


def redo_from(conn: sqlite3.Connection, shot_id: int, step: str, comment: str) -> dict:
    """R-B7 : Michael demande une modif d'une étape déjà validée ; le plan repart de là."""
    if step not in REDO_STEPS:
        raise ProductionError(f"Étape à refaire : {', '.join(REDO_STEPS)}")
    if not comment.strip():
        raise ProductionError("Explique la modification souhaitée")
    shot = db.get_shot(conn, shot_id)
    if shot["status"].endswith("_gen"):
        raise ProductionError("Une génération est en cours sur ce plan : attends qu'elle finisse")
    gate, route, kind, after = REDO_STEPS[step]
    asset = db.row(conn.execute(
        "SELECT * FROM assets WHERE shot_id=? AND kind=? AND status='validated' ORDER BY id DESC LIMIT 1",
        (shot_id, kind)).fetchone()) if kind else None
    label = {"image": "visuel draft", "hd": "visuel HD", "plan": "plan vidéo"}[step]
    with db.tx(conn):
        cur = conn.execute(
            "INSERT INTO reviews (clip_slug, shot_id, asset_id, gate, decision, comment, handled, created_at) "
            "VALUES (?,?,?,?,?,?,0,?)",
            (shot["clip_slug"], shot_id, asset["id"] if asset else None, gate, "change", comment, db.now()))
        db.add_note(conn, shot_id, "michael", f"Modif du {label} : {comment}")
        if asset:
            conn.execute("UPDATE assets SET status='rejected' WHERE id=?", (asset["id"],))
        marks = ",".join("?" * len(after))
        conn.execute(f"UPDATE assets SET status='superseded' WHERE shot_id=? AND kind IN ({marks}) "
                     "AND status IN ('ready','validated')", (shot_id, *after))
        conn.execute("UPDATE spend_requests SET status='refused', note='remplacé par une demande de modif', "
                     "decided_at=? WHERE shot_id=? AND status='pending'", (db.now(), shot_id))
        # l'ancien retour non traité est remplacé par celui-ci
        conn.execute("UPDATE reviews SET handled=1, route=?, handled_note='remplacé par une demande sur une étape antérieure' "
                     "WHERE shot_id=? AND handled=0 AND id!=?", (route, shot_id, cur.lastrowid))
    out = handle_review(conn, cur.lastrowid, route, f"demande de Michael sur le {label}")
    db.log_event(conn, shot["clip_slug"], "retour", f"Plan {shot['num']} : Michael fait refaire le {label}, la chaîne repart")
    return out


def _maybe_finish_clip(conn: sqlite3.Connection, slug: str) -> None:
    left = conn.execute("SELECT COUNT(*) FROM shots WHERE clip_slug=? AND status!='done' AND deleted_at IS NULL", (slug,)).fetchone()[0]
    total = conn.execute("SELECT COUNT(*) FROM shots WHERE clip_slug=? AND deleted_at IS NULL", (slug,)).fetchone()[0]
    if total and not left:
        set_stage(conn, slug, "done")


FAILED_STEP_STATUS = {"image": "image_todo", "image_hd": "hd_todo", "draft": "draft_todo", "final": "final_todo",
                      "lipsync": "lipsync_todo"}


def retry_failed(conn: sqlite3.Connection, shot_id: int) -> str:
    """Remet un plan en échec à l'étape qui a échoué."""
    shot = db.get_shot(conn, shot_id)
    if shot["status"] != "failed":
        raise ProductionError("Le plan n'est pas en échec")
    step = shot.get("failed_step")
    if not step:
        last = db.row(conn.execute(
            "SELECT * FROM assets WHERE shot_id=? AND status='failed' ORDER BY id DESC LIMIT 1", (shot_id,)
        ).fetchone())
        step = last["kind"] if last else None
    if not step:
        # plan sans trace de l'étape : on repart de la dernière étape validée, pas du début
        has = lambda k, st="validated": conn.execute(
            "SELECT 1 FROM assets WHERE shot_id=? AND kind=? AND status=?", (shot_id, k, st)).fetchone()
        if has("draft"):
            step = "final"
        elif has("image") and shot.get("video_prompt") and shot.get("model_key"):
            step = "draft"
        elif has("image"):
            step = "image_hd"
        else:
            step = "image"
    status = FAILED_STEP_STATUS.get(step, "image_todo")
    if status == "draft_todo" and not (shot.get("model_key") and shot.get("video_prompt")):
        status = "prompt_todo"
    db.update(conn, "shots", shot_id, {"failed_step": None}, reason="relance après échec")
    db.set_shot_status(conn, shot_id, status)
    return status


# --- Carnet de rodage des modèles -----------------------------------------------

def rodage(conn: sqlite3.Connection, model_key: str | None = None) -> list[dict]:
    """Ce que l'historique dit de chaque modèle vidéo : validé du premier coup ou refait,
    sur quels types de plans, avec les commentaires de Michael. Le routeur le lit."""
    q = ("SELECT a.id, a.model_key, a.version, a.status, a.cost_usd, s.framing, s.motion, s.num, s.clip_slug, "
         "s.description FROM assets a JOIN shots s ON s.id=a.shot_id WHERE a.kind='draft' AND a.status!='generating'")
    params: list = []
    if model_key:
        q += " AND a.model_key=?"
        params.append(model_key)
    stats: dict[str, dict] = {}
    for a in db.rows(conn.execute(q, params).fetchall()):
        m = stats.setdefault(a["model_key"], {"model": a["model_key"], "drafts": 0, "valides": 0, "refaits": 0,
                                              "echecs": 0, "cout_usd": 0.0, "par_mouvement": {}, "retours": []})
        m["drafts"] += 1
        m["cout_usd"] = round(m["cout_usd"] + (a["cost_usd"] or 0), 2)
        mv = m["par_mouvement"].setdefault(a["motion"] or "?", {"valides": 0, "refaits": 0})
        rv = conn.execute("SELECT decision, comment FROM reviews WHERE asset_id=? AND gate='drafts' "
                          "ORDER BY id DESC LIMIT 1", (a["id"],)).fetchone()
        if a["status"] == "failed":
            m["echecs"] += 1
        elif rv and rv["decision"] == "approve" or a["status"] == "validated":
            m["valides"] += 1
            mv["valides"] += 1
        elif rv and rv["decision"] == "change":
            m["refaits"] += 1
            mv["refaits"] += 1
            m["retours"].append(f"{a['clip_slug']} plan {a['num']} ({a['framing'] or '?'}, {a['motion'] or '?'}) : "
                                f"{rv['comment']}")
    out = list(stats.values())
    for m in out:
        jugés = m["valides"] + m["refaits"]
        m["taux_premier_coup"] = round(m["valides"] / jugés, 2) if jugés else None
    return sorted(out, key=lambda m: -m["drafts"])


# --- Vues --------------------------------------------------------------------

def shot_view(conn: sqlite3.Connection, shot: dict) -> dict:
    assets = db.rows(conn.execute(
        "SELECT * FROM assets WHERE shot_id=? ORDER BY kind, version", (shot["id"],)
    ).fetchall())
    for a in assets:   # une vidéo en base64 (Vertex) ne part pas dans l'API : le fichier est sur disque
        if str(a.get("remote_url") or "").startswith("data:"):
            a["remote_url"] = None
        # une génération échouée garde son chemin prévu sans fichier : la régie ne l'affiche pas
        a["missing"] = bool(a.get("path")) and not absp(a["path"]).is_file()
    s = dict(shot)
    s["assets"] = assets
    s["reviews"] = db.rows(conn.execute(
        "SELECT * FROM reviews WHERE shot_id=? ORDER BY id DESC LIMIT 10", (shot["id"],)
    ).fetchall())
    s["cost_usd"] = round(sum(a["cost_usd"] or 0 for a in assets), 3)
    clip_aspect = conn.execute("SELECT aspect_ratio FROM clips WHERE slug=?", (shot["clip_slug"],)).fetchone()
    shot = {**shot, "aspect_ratio": clip_aspect[0] if clip_aspect else None}
    if shot.get("model_key"):
        try:
            s["estimate"] = routing.route_shot(shot, model_key=shot["model_key"])
        except routing.RoutingError:
            s["estimate"] = None
    if shot["status"] == "video_review":
        s["model_options"] = routing.model_options(shot)
    s["historique"] = db.shot_notes(conn, shot["id"])
    s["changes"] = db.history(conn, "shots", shot["id"], limit=50)   # R-A4 : qui a changé quoi
    from . import elements
    s["elements"] = [{"id": e["id"], "slug": e["slug"], "name": e["name"], "kind": e["kind"], "state": e["shot_state"],
                      "states": e["states"], "ref": (e["refs"] or [None])[0]} for e in elements.for_shot(conn, shot["id"])]
    # modèle vidéo effectif (choisi, ou celui par défaut) et écart de durée
    key = shot.get("model_key") or routing.default_video_model()
    try:
        cfg = routing.model(key)
        s["video_model"] = {"key": key, "label": cfg.get("label", key), "chosen": bool(shot.get("model_key")),
                            "by_michael": shot.get("route_reason") == MICHAEL_CHOICE}
        s["fit"] = routing.duration_fit(cfg, routing.shot_seconds(shot))
        if not shot.get("model_key") or shot["status"] not in ("video_review",):
            s["video_cost"] = routing.route_shot(shot, model_key=key)["cost_total_usd"]
    except routing.RoutingError:
        s["video_model"], s["fit"] = None, None
    s["waiting"] = shot_waiting(conn, shot)
    s["owner"] = shot_owner(conn, shot, s["waiting"])
    if s["waiting"] == "spend":
        r = conn.execute("SELECT est_usd FROM spend_requests WHERE shot_id=? AND status='pending' ORDER BY id DESC",
                         (shot["id"],)).fetchone()
        s["spend_usd"] = r["est_usd"] if r else None
    if shot.get("singing"):
        if routing.native_lipsync(key):
            s["lipsync"] = {"native": True, "label": "Fait par le modèle vidéo"}
        else:
            lk = routing.lipsync_model_key(routing.shot_seconds(shot), shot.get("lipsync_key"))
            lm = routing.model(lk)
            s["lipsync"] = {"key": lk, "label": lm.get("label", lk), "chosen": bool(shot.get("lipsync_key")),
                            "usable": routing.provider_usable(lm.get("provider", "fal"))}
    s["actions"] = step_actions(conn, s)
    if s["status"] in ("image_todo", "image_qc", "image_review", "change_requested", "failed"):
        s["image_launch"] = image_launch_info(s)
    return s


def shot_waiting(conn: sqlite3.Connection, shot: dict) -> str | None:
    """Pourquoi un plan à faire n'avance pas : la machine attend Michael, pas un agent."""
    if conn.execute("SELECT 1 FROM spend_requests WHERE shot_id=? AND status='pending'", (shot["id"],)).fetchone():
        return "spend"
    return None


def shot_owner(conn: sqlite3.Connection, shot: dict, waiting: str | None) -> dict:
    """R-F1 : qui est attendu sur ce plan (db.STATUS_OWNER, avec les cas particuliers)."""
    status = shot["status"]
    who, why = db.STATUS_OWNER.get(status, "agent:orchestrateur"), ""
    if shot.get("deleted_at"):
        who, why = "personne", "retiré du découpage"
    elif not shot_in_production(conn, shot):
        who, why = "michael", "valider son bloc dans le Découpage"
    elif waiting == "spend":
        who, why = "michael", "accord de dépense"
    elif status == "image_todo" and conn.execute(
            "SELECT 1 FROM blocks WHERE id=? AND refs_checked=0", (shot.get("block_id"),)).fetchone():
        who, why = "agent:script-doctor", "vérifier les références du bloc"
    elif status == "prompt_todo":
        if shot.get("model_key") and shot.get("video_prompt"):
            who, why = "agent:orchestrateur", "présenter le plan vidéo (riot shot submit)"
        elif shot.get("model_key"):
            who, why = "agent:prompteur", "écrire le prompt vidéo"
        else:
            why = "choisir le modèle"
    elif status == "failed" and shot.get("failed_step") in ("final", "lipsync"):
        who, why = "agent:finition", f"relancer l'étape {shot.get('failed_step')}"
    elif status == "change_requested":
        why = "trier ta demande de modification"
    elif who == "michael":
        why = "valider"
    label = db.OWNER_LABEL.get(who, who)
    return {"who": who, "name": label, "why": why,
            "label": "Terminé" if status == "done" else f"En attente de : {label}" + (f" ({why})" if why else "")}


def clip_snapshot(conn: sqlite3.Connection, slug: str, compact: bool = False) -> dict:
    clip = db.get_clip(conn, slug)
    shots = db.rows(conn.execute("SELECT * FROM shots WHERE clip_slug=? AND deleted_at IS NULL ORDER BY num", (slug,)).fetchall())
    clip["casting"] = db.casting_for_clip(conn, slug)
    clip["deleted_shots"] = deleted_shots(conn, slug)
    clip["cost_cash_usd"] = round(clip_spent(conn, slug), 3)
    clip["credits_used_usd"] = round(clip_spent(conn, slug, "credits"), 3)
    clip["cost_usd"] = round(clip["cost_cash_usd"] + clip["credits_used_usd"], 3)   # tout ce qui est dépensé, prises accordées comprises
    clip["decors_pending"] = conn.execute(
        "SELECT COUNT(*) FROM elements e WHERE e.clip_slug=? AND NOT EXISTS (SELECT 1 FROM element_images i "
        "WHERE i.element_id=e.id AND i.status='kept' AND i.role='hd')", (slug,)).fetchone()[0]
    counts: dict[str, int] = {}
    for s in shots:
        counts[s["status"]] = counts.get(s["status"], 0) + 1
    clip["status_counts"] = counts
    clip["pending_reviews"] = db.rows(conn.execute(
        "SELECT * FROM reviews WHERE clip_slug=? AND handled=0 AND decision='change' ORDER BY id", (slug,)
    ).fetchall())
    if compact:
        clip["shots"] = shots
    else:
        clip["shots"] = [shot_view(conn, s) for s in shots]
    script = absp(clip.get("script_path"))
    clip["script"] = script.read_text(encoding="utf-8") if script and script.is_file() else ""
    clip["blocks"] = [{k: v for k, v in b.items() if k != "shots"} | {"shot_ids": [x["id"] for x in b["shots"]]}
                      for b in decoupage(conn, slug)]
    clip["files"] = clip_files(conn, slug)
    for f in clip["files"]:
        p = absp(f.get("text_path") or f["path"])
        f["size"] = p.stat().st_size if p and p.is_file() else None
    clip["memoire_path"] = rel(memoire_file(clip))
    clip["sources_unread"] = [f["id"] for f in sources_unread(conn, slug)]
    validated_blocks = {r["id"] for r in conn.execute("SELECT id FROM blocks WHERE clip_slug=? AND validated=1", (slug,))}
    for sh in clip["shots"]:   # en production : clip en production, ou bloc validé par Michael
        sh["en_production"] = clip["stage"] == "production" or sh.get("block_id") in validated_blocks
    clip["needs_agent"] = needs_agent(conn, slug)["reasons"]
    clip["characters_all"] = studio_characters(conn)   # citables avec @slug dans les plans
    from . import image_models
    clip["image_models"] = {t: image_models.options(t) for t in image_models.TASKS}
    clip["style_effective"] = style_text(clip)
    clip["style_default"] = STYLE_DEFAULT
    clip["looks_all"] = studio_looks(conn)             # tenues, citables avec @personnage-tenue
    if not compact:
        clip["video_default"] = routing.default_video_model()
        clip["video_models"] = routing.video_models()
        clip["lipsync_models"] = routing.lipsync_options()
        from . import elements
        clip["elements"] = elements.index(conn, slug)
        clip["memoire"] = memoire_text(conn, slug)
        clip["video_cost_usd"] = round(sum(sh.get("video_cost") or (sh.get("estimate") or {}).get("cost_total_usd") or 0
                                           for sh in clip["shots"]), 2)
        clip["incomplete"] = [sh["num"] for sh in clip["shots"] if not (sh.get("framing") and sh.get("motion")
                                                                         and sh.get("detail"))]
    return clip


def needs_agent(conn: sqlite3.Connection, slug: str) -> dict:
    """Ce qui demande un agent Claude sur ce clip (utilisé par le worker)."""
    clip = db.get_clip(conn, slug)
    reasons: list[str] = []
    n_shots = conn.execute("SELECT COUNT(*) FROM shots WHERE clip_slug=? AND deleted_at IS NULL", (slug,)).fetchone()[0]
    if is_demo(slug):
        return {"clip": slug, "reasons": [], "fingerprint": "demo", "retry_on_backoff": False}
    if clip.get("scenario_status") == "requested":
        reasons.append("scenariste: brainstorm à exploiter (propositions pour Michael)")
    if clip.get("memoire_status") == "requested" and not (clip["stage"] == "script" and clip.get("brief_ready")):
        reasons.append("script_doctor: sources à relire, mémoire de réalisation et plans à mettre à jour"
                       if clip["stage"] in ("script", "decoupage_review") else
                       "script_doctor: sources à relire, mémoire de réalisation à mettre à jour")
    if clip["stage"] == "script" and clip.get("brief_ready"):
        reasons.append("script_doctor: découpage à compléter" if n_shots else "script_doctor: découpage à extraire du dossier")
    pending_dec = conn.execute(
        "SELECT COUNT(*) FROM reviews WHERE clip_slug=? AND gate='decoupage' AND handled=0", (slug,)
    ).fetchone()[0]
    if pending_dec:
        reasons.append("script_doctor: retours sur le découpage")
    n_out = conn.execute("SELECT COUNT(*) FROM shots WHERE clip_slug=? AND deleted_at IS NULL AND prod_outdated=1",
                         (slug,)).fetchone()[0]
    if n_out:
        reasons.append(f"script_doctor: {n_out} plan(s) dont Michael a changé le texte : production à mettre à jour")
    n_look = conn.execute("SELECT COUNT(*) FROM elements WHERE clip_slug=? AND prompt_status='requested'",
                          (slug,)).fetchone()[0]
    if n_look:
        reasons.append(f"decorateur: {n_look} image(s) de départ à regarder (fiche et prompt HD)")
    if clip["stage"] in ("decoupage_review", "production") and n_shots:
        n_el = conn.execute("SELECT COUNT(*) FROM elements WHERE clip_slug=?", (slug,)).fetchone()[0]
        # le repérage part de plans complets (prompt détaillé écrit), pas des seules lignes courtes
        n_bare = conn.execute("SELECT COUNT(*) FROM shots WHERE clip_slug=? AND deleted_at IS NULL AND COALESCE(detail,'')=''",
                              (slug,)).fetchone()[0]
        if clip.get("decors_status") == "requested" or (clip.get("decors_status", "todo") == "todo" and not n_el
                                                        and not n_bare):
            reasons.append("decorateur: décors, objets et figurants à repérer (plans complets)")
    for b in conn.execute("SELECT num, name FROM blocks WHERE clip_slug=? AND validated=1 AND refs_checked=0 ORDER BY num",
                          (slug,)).fetchall():
        reasons.append(f"script_doctor: références du bloc {b['num']} « {b['name']} » à vérifier avant production")
    n_prod = n_shots if clip["stage"] == "production" else conn.execute(
        "SELECT COUNT(*) FROM shots s JOIN blocks b ON b.id=s.block_id WHERE s.clip_slug=? AND b.validated=1 AND s.deleted_at IS NULL",
        (slug,)).fetchone()[0]
    if n_prod:
        prod_filter = (" AND COALESCE(block_id, 0) NOT IN (SELECT id FROM blocks WHERE clip_slug=s.clip_slug AND refs_checked=0)"
                       if clip["stage"] == "production" else
                       " AND block_id IN (SELECT id FROM blocks WHERE clip_slug=s.clip_slug AND validated=1 AND refs_checked=1)")
        for status in db.AGENT_STATUSES:
            # rien n'attend les décors : un plan part avec les références qui existent (HD, sinon brouillon)
            n = conn.execute("SELECT COUNT(*) FROM shots s WHERE clip_slug=? AND status=? AND deleted_at IS NULL AND id NOT IN "
                             "(SELECT shot_id FROM spend_requests WHERE shot_id IS NOT NULL "
                             "AND status IN ('pending','approved'))" + prod_filter, (slug, status)).fetchone()[0]
            if n:
                reasons.append(f"{status}: {n} plan(s)")
    brief_sig = None
    if clip["stage"] == "script":
        files = conn.execute("SELECT id FROM clip_files WHERE clip_slug=? ORDER BY id", (slug,)).fetchall()
        script = absp(clip.get("script_path"))
        st = script.stat() if script and script.is_file() else None
        brief_sig = [[r[0] for r in files], clip.get("pitch"), clip.get("concept"),
                     [st.st_mtime_ns, st.st_size] if st else None]
    fp = hashlib.sha1(json.dumps([reasons, _shot_fingerprint(conn, slug), brief_sig]).encode()).hexdigest()[:16]
    # À l'étape script, si l'agent n'a pas pu avancer (timecodes manquants), on
    # attend que Michael modifie son dossier au lieu de réessayer régulièrement.
    return {"clip": slug, "reasons": reasons, "fingerprint": fp, "retry_on_backoff": clip["stage"] != "script"}


def update_script(conn: sqlite3.Connection, slug: str, text: str) -> None:
    """Michael complète ou corrige son script (timecodes par plan) avant le découpage."""
    clip = db.get_clip(conn, slug)
    if clip["stage"] != "script":
        raise ProductionError("Le découpage est déjà fait : commente-le plutôt dans la régie")
    if not text.strip():
        raise ProductionError("Le script est vide")
    dest = studio() / clip["dir"] / "script" / "script.md"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(text, encoding="utf-8")
    db.update(conn, "clips", slug, {"script_path": rel(dest)}, by="michael", reason="script mis à jour")
    db.log_event(conn, slug, "script", "Script mis à jour par Michael")


def _shot_fingerprint(conn: sqlite3.Connection, slug: str) -> list:
    marks = ",".join("?" * len(db.AGENT_STATUSES))
    return [tuple(r) for r in conn.execute(
        f"SELECT num, status, updated_at FROM shots WHERE clip_slug=? AND deleted_at IS NULL AND status IN ({marks}) ORDER BY num",
        (slug, *db.AGENT_STATUSES),
    ).fetchall()]


def assemble_clip(conn: sqlite3.Connection, slug: str) -> Path:
    """Montage du clip sur le morceau avec la meilleure version disponible de chaque plan."""
    clip = db.get_clip(conn, slug)
    shots = db.rows(conn.execute("SELECT * FROM shots WHERE clip_slug=? AND deleted_at IS NULL ORDER BY num", (slug,)).fetchall())
    segments = []
    for s in shots:
        best = None
        for kind in ("lipsync", "final", "draft", "image_hd", "image"):
            a = conn.execute(
                "SELECT * FROM assets WHERE shot_id=? AND kind=? AND status IN ('validated','ready') "
                "ORDER BY (status='validated') DESC, version DESC LIMIT 1",
                (s["id"], kind),
            ).fetchone()
            if a and absp(a["path"]) and absp(a["path"]).is_file():
                best = absp(a["path"])
                break
        segments.append({"path": best, "seconds": routing.shot_seconds(s)})
    out = studio() / clip["dir"] / "montage" / f"montage-{db.now().replace(':', '').replace('-', '')}.mp4"
    song_offset = float(shots[0]["t_start"]) if shots else 0.0
    media.assemble(segments, absp(clip.get("song_path")), out, clip["aspect_ratio"], song_offset)
    db.log_event(conn, slug, "montage", f"Montage généré : {out.name}")
    return out


def review_digest(conn: sqlite3.Connection, slug: str) -> str | None:
    """Texte de notification quand des plans attendent Michael."""
    clip = db.get_clip(conn, slug)
    parts = []
    if clip["stage"] == "decoupage_review":
        n = conn.execute("SELECT COUNT(*) FROM shots WHERE clip_slug=? AND deleted_at IS NULL", (slug,)).fetchone()[0]
        parts.append(f"découpage en {n} plans")
    labels = {"image_review": "image(s)", "hd_review": "image(s) HD à vérifier",
              "video_review": "plan(s) vidéo (prompt, modèle, coût)", "draft_review": "brouillon(s) vidéo",
              "final_review": "final(s)"}
    for status, label in labels.items():
        n = conn.execute("SELECT COUNT(*) FROM shots WHERE clip_slug=? AND status=? AND deleted_at IS NULL", (slug, status)).fetchone()[0]
        if n:
            parts.append(f"{n} {label}")
    if not parts:
        return None
    link = notify.regie_link(f"#/clip/{slug}")
    return f"🎬 <b>{clip['title']}</b> : à valider — {', '.join(parts)}.\n{link}"
