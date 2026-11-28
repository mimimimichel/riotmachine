"""Modèles d'image : catalogue, recommandation par tâche, et lancement sur le modèle choisi.

Michael choisit le modèle à chaque génération. La régie présélectionne le premier modèle
branché de la recommandation (config/models.yaml, `recommandations`). Le modèle choisi est
le seul essayé : s'il échoue, l'erreur s'affiche telle quelle, sans repli silencieux.

Identifiants : `fournisseur:modèle` pour les gratuits (ex. cloudflare:klein-9b), la clé de
config/models.yaml pour les payants (ex. nano-banana-pro).
"""

from __future__ import annotations

import re
from pathlib import Path

from . import routing

TASKS = {
    "visuel": "Visuel d'un plan",
    "feuille_tenue": "Feuille de référence d'une tenue",
    "personnage": "Personnage (canon, pack)",
    "decor": "Décor",
    "objet": "Objet",
    "figurant": "Figurant",
}


class ModelError(Exception):
    pass


# Crédits Google = vidéo seulement : aucune image ne part chez eux.
NO_IMAGE_PROVIDERS = {"vertex", "gemini", "google"}


def is_free(model_id: str) -> bool:
    """Gratuit = listé dans `images_gratuites` ET fournisseur déclaré `free: true` dans models.yaml."""
    mid = model_id or ""
    return mid in _free_cfg() and routing.provider_is_free(mid.split(":")[0])


def forbid_google(model_key: str) -> None:
    """Refuse tout modèle d'image qui passerait par un fournisseur Google (crédits réservés à la vidéo)."""
    mid = model_key or ""
    if ":" in mid:
        provider = mid.split(":")[0]
    else:
        provider = ((routing.models_cfg().get("models") or {}).get(mid) or {}).get("provider", "fal")
    if provider in NO_IMAGE_PROVIDERS:
        raise ModelError("Les crédits Google servent à la vidéo seulement : choisis un autre modèle d'image.")


def _free_cfg() -> dict:
    return routing.models_cfg().get("images_gratuites") or {}


def catalog() -> list[dict]:
    """Tous les modèles d'image proposables, gratuits puis payants (jamais Vertex : crédits réservés à la vidéo)."""
    out = []
    for mid, c in _free_cfg().items():
        if not is_free(mid):
            continue   # fournisseur non déclaré gratuit dans models.yaml : jamais présenté comme gratuit
        provider = mid.split(":")[0]
        out.append({"id": mid, "label": c.get("label", mid), "free": True, "provider": provider,
                    "usable": routing.provider_usable(provider), "cost_usd": 0.0, "refs": int(c.get("refs", 1)),
                    "forces": c.get("forces", ""), "limites": c.get("limites", ""), "vitesse": c.get("vitesse", "")})
    for key, m in (routing.models_cfg().get("models") or {}).items():
        if m.get("kind") != "image" or m.get("provider") in NO_IMAGE_PROVIDERS:
            continue
        out.append({"id": key, "label": m.get("label", key), "free": False, "provider": m.get("provider", "fal"),
                    "usable": routing.provider_usable(m.get("provider", "fal")),
                    "cost_usd": round(routing.estimate_cost(m, mode="draft"), 3), "refs": int(m.get("max_refs", 1)),
                    "forces": m.get("forces", ""), "limites": m.get("limites", ""), "vitesse": ""})
    return out


def options(task: str) -> dict:
    """Les modèles pour une tâche : conseillés d'abord (avec la raison), puis les autres ; le défaut est le
    premier conseillé qui est branché."""
    reco = (routing.models_cfg().get("recommandations") or {}).get(task) or []
    by_id = {m["id"]: m for m in catalog()}
    out, seen = [], set()
    for rank, (mid, why) in enumerate(reco, 1):
        if mid in by_id:
            out.append({**by_id[mid], "rank": rank, "why": why})
            seen.add(mid)
    for m in by_id.values():
        if m["id"] not in seen:
            out.append({**m, "rank": None, "why": "Pas conseillé pour ça. " + (m["limites"] or "")})
    default = next((m["id"] for m in out if m["rank"] and m["usable"]), None) or \
        next((m["id"] for m in out if m["usable"]), None)
    return {"task": task, "label": TASKS.get(task, task), "default": default, "models": out}


def default(task: str) -> str | None:
    return options(task)["default"]


def get(model_id: str) -> dict:
    m = next((x for x in catalog() if x["id"] == model_id), None)
    if m is None:
        raise ModelError(f"Modèle d'image inconnu : {model_id}")
    return m


def check(model_id: str) -> dict:
    """Le modèle existe et son fournisseur est branché ; sinon un message clair."""
    forbid_google(model_id)
    m = get(model_id)
    if not m["usable"]:
        raise ModelError(f"{m['label']} n'est pas branché (page Fournisseurs : ajoute la clé de {m['provider']})")
    return m


_INPUT_REFUSAL = re.compile(
    r"moderat|modération|safety|nsfw|flagged|content.?polic|invalid image|bad image|image format|"
    r"unsupported (?:image|format|media)|input image|cannot identify image|image.{0,20}(?:rejected|refus)", re.I)


def is_input_refusal(msg: str) -> bool:
    """Le fournisseur refuse une image de référence (modération, format), pas le quota ni une panne."""
    return "quota" not in (msg or "").lower() and bool(_INPUT_REFUSAL.search(msg or ""))


def _ref_key(p: Path) -> str:
    from . import production
    try:
        return production.rel(p)
    except Exception:  # noqa: BLE001 - chemin hors du studio : on garde le chemin tel quel
        return str(p)


def _ref_state(provider: str, refs: list[Path]) -> dict[str, str]:
    from . import db, tournage
    try:
        conn = db.connect()
        return {_ref_key(r): tournage.ref_status(conn, _ref_key(r), provider) for r in refs}
    except Exception:  # noqa: BLE001 - sans base, aucune référence n'est connue comme refusée
        return {}


def _mark_refused(provider: str, ref: Path, note: str) -> None:
    from . import db, tournage
    try:
        conn = db.connect()
        tournage.set_ref_status(conn, _ref_key(ref), provider, "refused_in", note)
        conn.commit()
    except Exception:  # noqa: BLE001
        pass


def run_free(model_id: str, prompt: str, refs: list[Path], out: Path, width: int, height: int) -> None:
    """Une image sur le modèle gratuit choisi, et lui seul. Lève ModelError avec un message lisible.

    R-H7 : une référence déjà refusée par ce fournisseur n'est pas envoyée. Si le fournisseur refuse une
    référence à l'entrée, la machine retrouve laquelle (en réessayant sans chacune, de la moins prioritaire
    à la plus prioritaire), la marque refusée pour ce fournisseur et garde le résultat. Gratuit : sans frais."""
    from . import elements
    from .providers._http import ProviderError
    import subprocess
    m = check(model_id)
    provider, name = model_id.split(":", 1)
    state = _ref_state(provider, refs)
    refs = [r for r in refs if state.get(_ref_key(r)) not in ("refused_in", "refused_out")]

    def call(rs: list[Path]) -> None:
        elements._draft_one((provider, name, m["label"]), prompt, rs, out, width, height)

    try:
        try:
            call(refs)
        except ProviderError as exc:
            if not (is_input_refusal(str(exc)) and refs):
                raise
            for i in range(len(refs) - 1, -1, -1):
                try:
                    call(refs[:i] + refs[i + 1:])
                except ProviderError as exc2:
                    if is_input_refusal(str(exc2)):
                        continue
                    raise
                _mark_refused(provider, refs[i], f"refusée à l'entrée par {provider} : {str(exc)[:120]}")
                return
            raise
    except ProviderError as exc:
        raise ModelError(f"{m['label']} : {exc}. Choisis un autre modèle et relance.") from exc
    except (OSError, subprocess.CalledProcessError, ValueError) as exc:
        raise ModelError(f"{m['label']} : erreur ({exc}). Choisis un autre modèle et relance.") from exc
