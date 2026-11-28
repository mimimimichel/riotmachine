"""Routes de la régie pour le tournage v3 : séquences, plan de tournage, prises, dérushage, montage."""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from .. import db, prises, production, tournage

router = APIRouter()


def _conn():
    conn = db.connect()
    db.init_db(conn)
    db.set_actor("michael")
    return conn


def _err(exc: Exception) -> HTTPException:
    return HTTPException(status_code=400, detail=str(exc))


def _next_for(conn, slug: str | None) -> dict | None:
    """La carte « Prochaine étape » à jour après une décision (G4)."""
    if not slug:
        return None
    try:
        from .app import clip_progress
        return clip_progress(conn, db.get_clip(conn, slug))["next"]
    except LookupError:
        return None


def _check_clip(conn, clip: str | None, seq_id: int) -> None:
    """G9 : une séquence demandée sous le mauvais clip n'existe pas (404), au lieu d'afficher celle d'un autre clip."""
    row = conn.execute("SELECT clip_slug FROM sequences WHERE id=?", (seq_id,)).fetchone()
    if row is None or (clip and row["clip_slug"] != clip):
        raise HTTPException(status_code=404, detail="Cette séquence n'existe pas dans ce clip.")


ERRORS = (prises.ShootError, tournage.TournageError, production.ProductionError, LookupError, ValueError)


def montage_info(conn, slug: str) -> dict[str, Any]:
    """Dernier montage du clip : URL servie, état (en cours, prêt, obsolète), plans gardés, date (B3)."""
    from .. import montage
    st = montage.status(slug)
    out: dict[str, Any] = {"url": None, "state": "aucun", "state_key": "none", "kept": 0, "shots": 0,
                           "built_at": None, "error": st.get("error")}
    if st.get("running"):
        out.update(state="en cours", state_key="running")
    path = st.get("path")
    if not path:
        d = production.absp(f"{db.get_clip(conn, slug).get('dir') or 'clips/' + slug}/montage")
        files = sorted(d.glob("montage-*.mp4"), key=lambda p: p.stat().st_mtime) if d and d.is_dir() else []
        if files:
            path = production.rel(files[-1])
            meta = files[-1].with_suffix(".json")
            try:
                st = {**st, **json.loads(meta.read_text(encoding="utf-8"))} if meta.is_file() else st
            except (OSError, ValueError):
                pass
            from datetime import datetime, timezone
            out["built_at"] = st.get("built_at") or datetime.fromtimestamp(
                files[-1].stat().st_mtime, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if path:
        out.update(url="/media/" + str(path).lstrip("/"), kept=st.get("kept", 0), shots=st.get("shots", 0),
                   built_at=st.get("built_at") or out["built_at"])
        if out["state_key"] != "running":
            changed = conn.execute(
                "SELECT COUNT(*) FROM take_shots ts JOIN takes t ON t.id=ts.take_id WHERE t.clip_slug=? AND ts.decided_at > ?",
                (slug, out["built_at"] or "")).fetchone()[0] if out["built_at"] else 0
            now_kept = conn.execute(
                "SELECT COUNT(DISTINCT ts.shot_id) FROM take_shots ts JOIN takes t ON t.id=ts.take_id "
                "WHERE t.clip_slug=? AND t.status='done' AND ts.kept=1", (slug,)).fetchone()[0]
            stale = bool(changed) or (st.get("kept") is not None and now_kept != st.get("kept"))
            out.update(state="obsolète" if stale else "prêt", state_key="stale" if stale else "ready")
    return out


@router.get("/api/clips/{slug}/sequences")
def clip_sequences(slug: str) -> dict[str, Any]:
    conn = _conn()
    out = tournage.clip_sequences(conn, slug)
    try:
        out["montage"] = montage_info(conn, slug)
    except LookupError:
        out["montage"] = None
    return out


@router.get("/api/sequences/{seq_id}")
def sequence(seq_id: int, clip: str | None = None) -> dict[str, Any]:
    conn = _conn()
    _check_clip(conn, clip, seq_id)
    try:
        return tournage.sequence_view(conn, seq_id)
    except ERRORS as exc:
        raise _err(exc)


class NewSequence(BaseModel):
    name: str
    shot_ids: list[int] = []


@router.post("/api/clips/{slug}/sequences")
def new_sequence(slug: str, body: NewSequence) -> dict[str, Any]:
    try:
        return tournage.create_sequence(_conn(), slug, body.name, body.shot_ids)
    except ERRORS as exc:
        raise _err(exc)


class SeqUpdate(BaseModel):
    name: str | None = None
    fiche: str | None = None
    profile: str | None = None
    offer_key: str | None = None
    clear_offer: bool = False
    options: dict | None = None


@router.post("/api/sequences/{seq_id}")
def update_sequence(seq_id: int, body: SeqUpdate) -> dict[str, Any]:
    fields = {k: v for k, v in body.model_dump().items() if v is not None and k != "clear_offer"}
    if body.clear_offer:   # retour au choix de la machine : offre et résolution reviennent à la recommandation
        fields["offer_key"] = None
        fields["options"] = {**(fields.get("options") or {}), "resolution": None}
    try:
        return tournage.update_sequence(_conn(), seq_id, **fields)
    except ERRORS as exc:
        raise _err(exc)


class MoveShots(BaseModel):
    shot_ids: list[int]


@router.post("/api/sequences/{seq_id}/shots")
def move_shots(seq_id: int, body: MoveShots) -> dict[str, Any]:
    try:
        return tournage.move_shots(_conn(), body.shot_ids, seq_id)
    except ERRORS as exc:
        raise _err(exc)


class ShotAttrs(BaseModel):
    jeu: str | None = None
    axe: str | None = None
    composition: str | None = None
    action_en: str | None = None
    look: dict | None = None          # {"character": "jj", "look": "black-tailor"} ; look vide = aucune


@router.post("/api/shots/{shot_id}/attrs")
def shot_attrs(shot_id: int, body: ShotAttrs) -> dict[str, Any]:
    conn = _conn()
    fields = {k: v for k, v in body.model_dump().items() if v is not None and k != "look"}
    try:
        with db.tx(conn):
            if body.look:
                from .. import elements
                elements.set_shot_look(conn, shot_id, body.look["character"], body.look.get("look") or None)
                db.update(conn, "shots", shot_id, {"looks_manual": 1}, reason="tenue posée à la main")
            if fields:
                tournage.set_shot_attrs(conn, shot_id, **fields)
    except ERRORS as exc:
        raise _err(exc)
    return {"ok": True}


class Quality(BaseModel):
    quality: str


@router.post("/api/clips/{slug}/quality")
def clip_quality(slug: str, body: Quality) -> dict[str, Any]:
    try:
        tournage.set_quality(_conn(), slug, body.quality)
    except ERRORS as exc:
        raise _err(exc)
    return {"ok": True}


class Shoot(BaseModel):
    accepted_usd: float
    take_ns: list[int] | None = None


@router.post("/api/sequences/{seq_id}/shoot")
def shoot(seq_id: int, body: Shoot) -> dict[str, Any]:
    """Michael accorde la dépense affichée (R-H8, R-H12) : rien ne part avant, rien au-delà."""
    try:
        return prises.shoot(_conn(), seq_id, body.accepted_usd, body.take_ns, by="michael")
    except ERRORS as exc:
        raise _err(exc)


class Relaunch(BaseModel):
    accepted_usd: float | None = None


@router.post("/api/takes/{take_id}/relaunch")
def relaunch(take_id: int, body: Relaunch | None = None) -> dict[str, Any]:
    """Relance une prise. Le montant accordé est transmis à prises.relaunch s'il sait le recevoir."""
    import inspect
    kwargs: dict[str, Any] = {}
    if "accepted_usd" in inspect.signature(prises.relaunch).parameters:
        kwargs["accepted_usd"] = body.accepted_usd if body else None
    try:
        return prises.relaunch(_conn(), take_id, **kwargs)
    except ERRORS as exc:
        raise _err(exc)


# --- dérushage et montage -----------------------------------------------------------------

@router.get("/api/sequences/{seq_id}/derush")
def derush_view(seq_id: int, clip: str | None = None) -> dict[str, Any]:
    from .. import derush
    conn = _conn()
    _check_clip(conn, clip, seq_id)
    try:
        return derush.view(conn, seq_id)
    except ERRORS as exc:
        raise _err(exc)


class Verdict(BaseModel):
    action: str                 # keep | redo | window
    motive: str | None = None
    note: str = ""
    t_in: float | None = None
    speed: float = 1.0


@router.post("/api/takes/{take_id}/shots/{shot_id}")
def take_shot(take_id: int, shot_id: int, body: Verdict) -> dict[str, Any]:
    from .. import derush
    conn = _conn()
    from .. import montage
    try:
        if body.action == "keep":
            out = derush.keep(conn, take_id, shot_id)
        elif body.action == "redo":
            out = derush.redo(conn, take_id, shot_id, body.motive or "autre", body.note)
        elif body.action == "window":
            out = derush.set_window(conn, take_id, shot_id, body.t_in or 0.0, body.speed)
        else:
            out = None
    except ERRORS as exc:
        raise _err(exc)
    if out is not None:
        slug = conn.execute("SELECT clip_slug FROM takes WHERE id=?", (take_id,)).fetchone()[0]
        montage.start(slug)        # le montage suit chaque décision, en tâche de fond (R-M1)
        return {**out, "next": _next_for(conn, slug)}
    raise _err(ValueError("Action inconnue"))


class Abandon(BaseModel):
    note: str = ""


@router.post("/api/shots/{shot_id}/abandon")
def shot_abandon(shot_id: int, body: Abandon | None = None) -> dict[str, Any]:
    """« Impossible à tourner » : le plan sort du découpage, sa zone devient « à résoudre » (R-H25)."""
    from .. import derush
    conn = _conn()
    try:
        r = derush.abandon(conn, shot_id, body.note if body else "")
    except ERRORS as exc:
        raise _err(exc)
    slug = conn.execute("SELECT clip_slug FROM shots WHERE id=?", (shot_id,)).fetchone()[0]
    return {"ok": True, "zones": r["zones"], "zone_text": r["zone_text"], "next": _next_for(conn, slug)}


@router.post("/api/clips/{slug}/agents/relancer")
def agents_relancer(slug: str) -> dict[str, Any]:
    """Michael redemande le passage d'agent qui a échoué : le garde anti-boucle ne s'applique pas à sa demande."""
    import json as _json
    from .. import agents
    conn = _conn()
    try:
        db.get_clip(conn, slug)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    if agents.running_for(conn, slug):
        raise HTTPException(status_code=400, detail="Un agent travaille déjà sur ce clip.")
    need = production.needs_agent(conn, slug)
    reasons = need["reasons"] or ["Relance demandée par Michael"]
    fp = need["fingerprint"]
    with db.tx(conn):
        row = conn.execute("SELECT id FROM agent_queue WHERE key=? AND status IN ('pending','approved')", (slug,)).fetchone()
        if row:
            conn.execute("UPDATE agent_queue SET status='approved', decided_by='michael', reasons=?, fingerprint=?, updated_at=? "
                         "WHERE id=?", (_json.dumps(reasons, ensure_ascii=False), fp, db.now(), row["id"]))
        else:
            conn.execute("INSERT INTO agent_queue (key, command, reasons, fingerprint, est_usd, status, decided_by, created_at, updated_at) "
                         "VALUES (?,?,?,?,?,?,?,?,?)",
                         (slug, f"/prod {slug}", _json.dumps(reasons, ensure_ascii=False), fp, agents.estimate(conn, f"/prod {slug}"),
                          "approved", "michael", db.now(), db.now()))
        db.log_event(conn, slug, "script", "Nouveau passage d'agent demandé")
    return {"ok": True, "next": _next_for(conn, slug)}


@router.post("/api/clips/{slug}/montage")
def montage_start(slug: str) -> dict[str, Any]:
    from .. import montage
    try:
        return montage.start(slug)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Le montage ne peut pas démarrer : {exc}")


@router.get("/api/clips/{slug}/montage")
def montage_status(slug: str) -> dict[str, Any]:
    from .. import montage
    return montage.status(slug)


# --- découpage en séquences par lieu (déterministe, aucune dépense) -------------------------

def _need(name: str):
    fn = getattr(tournage, name, None)
    if fn is None:
        raise HTTPException(status_code=501, detail="Le découpage en séquences par lieu n'est pas encore disponible.")
    return fn


@router.post("/api/clips/{slug}/sequences/propose")
@router.get("/api/clips/{slug}/sequences/propose")
def propose_sequences(slug: str) -> Any:
    fn = _need("propose_sequences")
    try:
        return fn(_conn(), slug)
    except ERRORS as exc:
        raise _err(exc)


@router.post("/api/clips/{slug}/sequences/apply-proposal")
def apply_proposal(slug: str, body: dict[str, Any] | None = None) -> Any:
    fn = _need("apply_sequence_proposal")
    try:
        return fn(_conn(), slug, body or {})
    except ERRORS as exc:
        raise _err(exc)
