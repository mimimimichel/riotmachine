"""Le planificateur (PRODUCTION-PLANS-v3 §8, R-H4, R-H5, R-H28).

Fonction pure : mêmes plans, même offre, mêmes options → mêmes prises. Aucun
appel à un modèle ni à un agent. Il regroupe les plans d'une séquence en prises,
choisit la durée et la résolution, chiffre, signale ce qui coince, et compare
les offres entre elles. `impact` dit, avant que Michael ne change une option, ce
que ce changement oblige à refaire (règle D35).
"""

from __future__ import annotations

from typing import Any

from . import catalogue as cat

CLOSE = {"ECU", "CU", "MCU", "BCU"}
EPS = 0.05


def shot_profile(s: dict) -> str:
    chars = s.get("characters") or []
    if not chars:
        return "decor"
    if s.get("singing"):
        return "chant_serre" if (s.get("framing") or "").upper() in CLOSE else "chant_danse_large"
    if len(chars) >= 2:
        return "multi_personnages"
    if s.get("jeu") == "porteur":
        return "jeu"
    return "action"


def sequence_profile(shots: list[dict], forced: str | None = None) -> str:
    if forced:
        return forced
    profs = [shot_profile(s) for s in shots] or ["decor"]
    return max(profs, key=cat.PROFILE_ORDER.index)


def _dur(s: dict) -> float:
    return round(float(s["t_end"]) - float(s["t_start"]), 3)


def _alone(s: dict) -> bool:
    return s.get("jeu") == "porteur" or shot_profile(s) == "chant_serre"


def choose_mode(o: dict, profile: str, wanted: str | None, *, quality: str = "brouillon", has_refs: bool = True,
                has_start: bool = False) -> str | None:
    """Mode de génération, choisi par la machine (Michael ne le règle pas).

    - `wanted` (option posée sur la séquence) l'emporte s'il existe : compatibilité.
    - un profil qui montre un personnage prend les références quand l'offre en accepte, sinon le texte seul ;
    - un profil sans personnage (décor) prend le texte seul en brouillon (durées plus courtes, donc moins cher),
      les références en final si elles existent ;
    - « image_start » n'est jamais choisi sans image de départ réelle.
    """
    modes = o["modes"]
    if wanted and wanted in modes:
        return wanted
    if profile in cat.NEEDS_REFS:
        order = ["references", "text"]
    elif quality == "final" and has_refs:
        order = ["references", "text"]
    else:
        order = ["text", "references"]
    if has_start:
        order.append("image_start")
    for m in order:
        if m in modes:
            return m
    return None


def _groups(shots: list[dict], o: dict, mode: str) -> list[tuple[str, list[dict]]]:
    """Regroupe les plans (triés) en prises : continue (même axe), multi-plans (plans qui se suivent), seul."""
    maxd = cat.max_duration(o, mode)
    ms = o.get("multi_shot") or {}
    max_shots = int(ms.get("max_shots") or 1)
    margin = float(cat.cfg_defaults().get("cut_margin_s", 0.5)) if ms.get("cuts") == "approximate" else 0.0
    out: list[tuple[str, list[dict]]] = []
    i = 0
    while i < len(shots):
        s = shots[i]
        grp = [s]
        if not _alone(s):
            # même axe, plans qui se suivent : une prise continue
            if s.get("axe"):
                j = i + 1
                while (j < len(shots) and shots[j].get("axe") == s["axe"] and not _alone(shots[j])
                       and abs(float(shots[j]["t_start"]) - float(shots[j - 1]["t_end"])) < EPS
                       and sum(_dur(x) for x in grp) + _dur(shots[j]) <= maxd + EPS):
                    grp.append(shots[j])
                    j += 1
                if len(grp) > 1:
                    out.append(("continuous", grp))
                    i = j
                    continue
            # plans qui se suivent dans le morceau : une prise multi-plans si l'offre le permet
            j = i + 1
            while (max_shots > 1 and j < len(shots) and len(grp) < max_shots and not _alone(shots[j])
                   and abs(float(shots[j]["t_start"]) - float(shots[j - 1]["t_end"])) < EPS
                   and sum(_dur(x) for x in grp) + _dur(shots[j]) + margin * len(grp) <= maxd + EPS):
                grp.append(shots[j])
                j += 1
            if len(grp) > 1:
                out.append(("multi", grp))
                i = j
                continue
        out.append(("single", grp))
        i += 1
    return out


def _s(x: float) -> str:
    return f"{x:.1f}".replace(".0", "").replace(".", ",")


def ratio_label(paid: float, useful: float) -> str:
    """« 8 s payées / 3 s utiles » : ce qu'une prise coûte en secondes contre ce qui sert au montage."""
    return f"{_s(paid)} s payées / {_s(useful)} s utiles"


def plan_sequence(shots: list[dict], o: dict, *, quality: str = "brouillon", options: dict | None = None,
                  reserves: dict | None = None, profile: str | None = None, has_refs: bool = True) -> dict[str, Any]:
    """Prises proposées pour les plans tournables d'une séquence, avec cette offre."""
    options = options or {}
    reserves = reserves or {}
    shots = sorted(shots, key=lambda s: float(s["t_start"]))
    prof = sequence_profile(shots, profile)
    has_start = bool(options.get("start_image"))
    mode = choose_mode(o, prof, options.get("mode"), quality=quality, has_refs=has_refs, has_start=has_start)
    mode_forced = bool(options.get("mode") and options.get("mode") in o["modes"])
    warnings: list[dict] = []
    note = cat.profile_note(o, prof)
    if note == "no":
        warnings.append({"kind": "profile_no", "level": "bad",
                         "text": f"{o['label']} ne sait pas faire le profil « {cat.PROFILE_LABEL[prof]} »."})
    elif note in ("weak", "unknown"):
        warnings.append({"kind": "profile_weak", "level": "warn",
                         "text": f"{o['label']} est {'faible' if note == 'weak' else 'non évalué'} en « {cat.PROFILE_LABEL[prof]} »."})
    if not o["usable"]:
        warnings.append({"kind": "not_connected", "level": "bad",
                         "text": f"{o['provider_label']} n'est pas branché : ajoute sa clé dans Fournisseurs pour tourner."})
    if o["stale"]:
        warnings.append({"kind": "unverified", "level": "info",
                         "text": f"Capacités de {o['label']} non vérifiées par un essai depuis plus de "
                                 f"{cat.cfg_defaults().get('stale_days', 45)} jours ({o['source'] or 'source inconnue'})."})
    if mode is None:
        only_start = bool(o["modes"]) and set(o["modes"]) == {"image_start"}
        text = (f"{o['label']} ne tourne qu'à partir d'une image de départ, et il n'y en a pas encore."
                if only_start else f"{o['label']} n'a aucun mode de génération déclaré.")
        return {"offer": o["key"], "offer_label": o["label"], "provider": o["provider"], "usable": o["usable"],
                "mode": None, "profile": prof, "takes": [], "total_usd": 0.0, "funding": "cash",
                "funding_label": "paiement direct", "paid_s": 0.0, "useful_s": 0.0, "ratio_label": "",
                "warnings": warnings + [{"kind": "no_mode", "level": "bad", "text": text}], "blocking": True}
    if prof in cat.NEEDS_REFS and mode != "references":
        warnings.append({"kind": "no_refs", "level": "warn",
                         "text": f"{o['label']} ne prend pas de références en mode {cat.MODE_LABEL.get(mode, mode)} : "
                                 "le personnage sera décrit par le texte seul."})
    if mode == "references" and not has_refs:
        warnings.append({"kind": "refs_missing", "level": "bad",
                         "text": "Aucune image de référence acceptée par ce fournisseur : choisis-en une dans la séquence."})
    if mode == "image_start" and not has_start:
        warnings.append({"kind": "start_missing", "level": "bad",
                         "text": "Ce mode demande une image de départ (image maîtresse) : il n'y en a pas encore."})
    res = cat.resolution_for(o, quality, options.get("resolution"))
    price = o["prices"][res]
    ms = o.get("multi_shot") or {}
    margin = float(cat.cfg_defaults().get("cut_margin_s", 0.5)) if ms.get("cuts") == "approximate" else 0.0
    unused_alert = float(cat.cfg_defaults().get("unused_alert", 0.4))
    takes = []
    blocking = any(w["level"] == "bad" for w in warnings)
    for n, (form, grp) in enumerate(_groups(shots, o, mode)):
        gap = 0.0 if form == "continuous" else margin
        need = sum(_dur(s) for s in grp) + gap * (len(grp) - 1)
        tmode = mode
        dur = cat.fit_duration(o, tmode, need)
        alerts = []
        # une prise sans personnage (décor) n'a pas besoin des références : si le texte seul tient une durée
        # plus courte, la machine le prend, car on paie la durée (même profil, moins de secondes payées)
        if (not mode_forced and tmode == "references" and "text" in o["modes"]
                and max(shot_profile(s) for s in grp) not in cat.NEEDS_REFS):
            tdur = cat.fit_duration(o, "text", need)
            if tdur is not None and (dur is None or tdur < dur):
                tmode, dur = "text", tdur
                alerts.append({"kind": "mode_cheaper", "level": "info",
                               "text": "Sans personnage dans cette prise : texte seul, durée plus courte, donc moins chère."})
        if dur is None:
            dur = cat.max_duration(o, tmode)
            s = grp[0]
            alerts.append({"kind": "too_long", "level": "bad", "shot_id": s["id"],
                           "text": f"Le plan {s['num']} dure {_dur(s):.1f} s, {o['label']} tient {dur:.0f} s au plus "
                                   f"en mode {cat.MODE_LABEL.get(tmode, tmode)}. Il faut le recouper (le script-doctor propose) "
                                   "ou prendre une offre qui tient cette durée."})
            blocking = True
        windows, t = [], 0.0
        for s in grp:
            d = min(_dur(s), dur - t) if dur - t > 0 else _dur(s)
            windows.append({"shot_id": s["id"], "num": s["num"], "t_in": round(t, 2), "t_out": round(t + d, 2),
                            "duration": _dur(s)})
            t += d + gap
        used = sum(_dur(s) for s in grp)
        if dur and (dur - used) / dur > unused_alert:
            alerts.append({"kind": "unused", "level": "info",
                           "text": f"{_s(dur - used)} s payées non utilisées sur {_s(dur)} s."})
        cost = round(dur * price, 2)
        takes.append({"n": n + 1, "form": form, "mode": tmode, "duration_s": dur, "resolution": res, "est_usd": cost,
                      "paid_s": dur, "useful_s": round(used, 2), "ratio_label": ratio_label(dur, used),
                      "shots": windows, "alerts": alerts})
    total = round(sum(t["est_usd"] for t in takes), 2)
    paid_s = round(sum(t["paid_s"] for t in takes), 2)
    useful_s = round(sum(t["useful_s"] for t in takes), 2)
    source, label = cat.funding_for(o, total, reserves)
    return {"offer": o["key"], "offer_label": o["label"], "provider": o["provider"], "usable": o["usable"],
            "mode": mode, "mode_auto": not mode_forced, "resolution_auto": not options.get("resolution"),
            "profile": prof, "resolution": res, "price_per_s": price, "takes": takes,
            "paid_s": paid_s, "useful_s": useful_s, "ratio_label": ratio_label(paid_s, useful_s),
            "total_usd": total, "funding": source, "funding_label": label, "warnings": warnings,
            "blocking": blocking}


RESERVE_FACTOR = 2.0     # une réserve ne passe devant que si son coût reste sous 2 fois le meilleur prix direct « ok »


def cash_usd(p: dict) -> float:
    """Ce que le plan sort de la poche de Michael : rien si gratuit ou payé sur une réserve."""
    return round(p["total_usd"], 2) if p.get("funding", "cash") == "cash" else 0.0


def rank(plans: list[dict], offers: list[dict]) -> list[dict]:
    """Classe des plans chiffrés, le recommandé en tête (R-H5).

    Branchée d'abord ; profil tenu (« non » en dernier) ; vérifiée par un essai ; pas de plan trop long ;
    profil « ok » avant « faible » ; puis la source de paiement (gratuit, réserve, direct) et le coût total.
    La réserve n'a l'avantage que si son coût reste sous 2 fois le coût direct de la meilleure offre « ok » :
    au-delà, elle compte comme un paiement direct (le prix ne se dilue pas dans le financement).
    """
    by = {o["key"]: o for o in offers}

    def note_of(p: dict) -> str:
        return cat.profile_note(by[p["offer"]], p["profile"])

    def too_long(p: dict) -> bool:
        return any(a["kind"] == "too_long" for t in p["takes"] for a in t["alerts"])

    def viable(p: dict) -> bool:
        return p.get("usable", False) and p.get("mode") is not None and note_of(p) != "no" and not too_long(p)

    oks = [p["total_usd"] for p in plans if viable(p) and note_of(p) == "ok"]
    pool = oks or [p["total_usd"] for p in plans if viable(p)]
    ceiling = RESERVE_FACTOR * min(pool) if pool else None

    def tier(p: dict) -> int:
        t = cat.funding_rank(p.get("funding", "cash"))
        if t == 1 and ceiling is not None and p["total_usd"] > ceiling + 1e-9:
            return 2
        return t

    def key(p: dict) -> tuple:
        note = note_of(p)
        # une offre jamais vérifiée par un essai réel n'est pas recommandée devant une offre vérifiée
        return (not p.get("usable", False), note == "no", p.get("mode") is None, not by[p["offer"]].get("verified_at"),
                too_long(p), note != "ok", tier(p), p["total_usd"], p["offer"])
    return sorted(plans, key=key)


def candidates(shots: list[dict], offers: list[dict], **kw: Any) -> list[dict]:
    """Toutes les offres chiffrées pour ces plans (sans résolution imposée), la recommandée en tête."""
    opts = {k: v for k, v in (kw.pop("options", None) or {}).items() if k != "resolution"}
    return rank([plan_sequence(shots, o, options=opts, **kw) for o in offers], offers)


def impact(current: dict | None, alt: dict, *, shot_taken: dict[int, str] | None = None) -> list[str]:
    """Ce que change le passage de `current` à `alt`, en phrases, avant que Michael ne décide (D35).

    `shot_taken` : plans qui ont déjà une prise gardée ou à dérusher -> clé de l'offre qui l'a tournée.
    """
    lines: list[str] = []
    shot_taken = shot_taken or {}
    if current:
        d = round(alt["total_usd"] - current["total_usd"], 2)
        sign = "+" if d > 0 else ""
        lines.append(f"Coût : {usd(current['total_usd'])} → {usd(alt['total_usd'])} ({sign}{usd(d)}).")
        if len(current["takes"]) != len(alt["takes"]):
            lines.append(f"Prises : {len(current['takes'])} → {len(alt['takes'])}.")
        if current.get("funding") != alt.get("funding"):
            lines.append(f"Paiement : {current.get('funding_label')} → {alt.get('funding_label')}.")
    else:
        lines.append(f"Coût : {usd(alt['total_usd'])} en {len(alt['takes'])} prise(s), {alt.get('funding_label', '')}.")
    old_long = {a.get("shot_id") for t in (current or {}).get("takes", []) for a in t["alerts"] if a["kind"] == "too_long"}
    for t in alt["takes"]:
        for a in t["alerts"]:
            if a["kind"] == "too_long" and a.get("shot_id") not in old_long:
                lines.append("À recouper avant de tourner : " + a["text"])
    redo = [sid for sid, k in shot_taken.items() if k != alt["offer"]]
    if redo:
        lines.append(f"{len(redo)} plan(s) déjà tournés avec une autre offre seront à retourner ; "
                     "les anciennes prises restent gardables.")
    if shot_taken and any(k != alt["offer"] for k in shot_taken.values()) and any(k == alt["offer"] for k in shot_taken.values()):
        lines.append("Mélange de modèles dans la séquence : les raccords peuvent se voir.")
    for w in alt["warnings"]:
        if w["level"] in ("bad", "warn") and w["kind"] != "not_connected":
            lines.append(w["text"])
    if not alt.get("usable", True):
        lines.append("Fournisseur non branché : rien ne peut partir tant que sa clé n'est pas ajoutée.")
    return lines


# --- doublons, conseils d'économie, trois choix prêts pour l'écran ---------------------------------

def usd(x: float) -> str:
    return f"{x:.2f}".replace(".", ",") + " $"


def dedupe_by_model(plans: list[dict], keep: str | None = None) -> list[dict]:
    """Un même modèle proposé par deux fournisseurs ne s'affiche qu'une fois : celui qui coûte le moins à Michael
    (branché d'abord, puis le moins cher de sa poche, puis le moins cher en tout). L'autre devient une variante.
    `keep` : l'offre déjà choisie, jamais écartée ni fondue dans une autre."""
    groups: dict[str, list[dict]] = {}
    for p in plans:
        groups.setdefault(p["offer_label"], []).append(p)
    out = []
    for members in groups.values():
        members = sorted(members, key=lambda p: (p["offer"] != keep, bool(p.get("blocking")), not p.get("usable", False), cash_usd(p),
                                                 p["total_usd"], p["offer"]))
        best = dict(members[0])
        best["variants"] = [{"offer": m["offer"], "provider": m.get("provider"), "usable": m.get("usable"),
                             "total_usd": m["total_usd"], "total_label": usd(m["total_usd"]),
                             "funding_label": m.get("funding_label")} for m in members[1:]]
        out.append(best)
    order = {p["offer"]: i for i, p in enumerate(plans)}
    return sorted(out, key=lambda p: order[p["offer"]])


def waste_tips(plan: dict, others: list[dict], offers: list[dict]) -> list[dict]:
    """Prises qui paient bien plus de secondes qu'elles n'en utilisent, quand une autre offre tient le plan moins cher
    avec un profil qui n'est pas « non ». N'applique rien : le conseil porte son prix."""
    by = {o["key"]: o for o in offers}
    tips = []
    for t in plan.get("takes", []):
        if len(t["shots"]) != 1 or t["paid_s"] <= 0 or (t["paid_s"] - t["useful_s"]) / t["paid_s"] <= 0.4:
            continue
        w = t["shots"][0]
        best = None
        for p in others:
            if p["offer"] == plan["offer"] or not p.get("usable") or p.get("blocking"):
                continue
            if cat.profile_note(by[p["offer"]], p["profile"]) == "no":
                continue
            for t2 in p["takes"]:
                if any(x["shot_id"] == w["shot_id"] for x in t2["shots"]) and t2["useful_s"] > 0:
                    share = round(t2["est_usd"] * w["duration"] / t2["useful_s"], 2)
                    if best is None or share < best[0]:
                        best = (share, p, t2)
        if best and best[0] <= 0.7 * t["est_usd"]:
            share, p, t2 = best
            tips.append({"take": t["n"], "shot_id": w["shot_id"], "num": w["num"], "current_usd": t["est_usd"],
                         "alt_offer": p["offer"], "alt_label": p["offer_label"], "alt_usd": share,
                         "text": f"Le plan {w['num']} paie {t['ratio_label']} ({usd(t['est_usd'])}). "
                                 f"Avec {p['offer_label']}, il coûterait environ {usd(share)}."})
    return tips


CHOICE_LABELS = {"eco": "Économique", "equilibre": "Équilibré", "qualite": "Meilleure qualité"}


def _viable(p: dict, offers_by: dict) -> bool:
    return (bool(p.get("usable")) and p.get("mode") is not None and not p.get("blocking")
            and cat.profile_note(offers_by[p["offer"]], p["profile"]) != "no")


def _px(res: str) -> int:
    try:
        return int(str(res).rstrip("p"))
    except ValueError:
        return 0


def _same(a: dict, b: dict) -> bool:
    """Deux plans identiques pour Michael : même offre, ou même modèle au même prix, à la même résolution."""
    same_price = round(a["total_usd"], 2) == round(b["total_usd"], 2)
    if a.get("resolution") != b.get("resolution") and not (a["offer"] == b["offer"] and same_price):
        return False   # même offre au même prix : la résolution plus haute est offerte, un seul choix suffit
    return a["offer"] == b["offer"] or (a["offer_label"] == b["offer_label"]
                                        and round(a["total_usd"], 2) == round(b["total_usd"], 2))


def _join_labels(names: list[str]) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " et " + names[-1]


def choices(ranked: list[dict], best_quality: list[dict], offers: list[dict], current: dict | None,
            *, shot_taken: dict[int, str] | None = None) -> list[dict]:
    """Trois choix au plus : Économique, Équilibré, Meilleure qualité, prêts pour l'écran (G3).

    `ranked` : plans de la qualité du clip, le recommandé en tête.
    `best_quality` : les mêmes offres chiffrées à la résolution la plus haute (Meilleure qualité).
    Trois offres différentes donnent trois choix distincts : quand le recommandé est aussi le moins cher (ou le
    meilleur), l'Équilibré est la meilleure autre offre. Deux choix identiques (même modèle, même coût) se fondent en
    un seul dont le `label` porte les deux noms. Le choix recommandé porte `recommended: True`.
    """
    by = {o["key"]: o for o in offers}
    ok = [p for p in ranked if _viable(p, by)]
    okq = [p for p in best_quality if _viable(p, by)]
    eco = qual = rec = None
    if ok:
        rec = ok[0]
        eco = min(ok, key=lambda p: (cash_usd(p), p["total_usd"],
                                     cat.profile_note(by[p["offer"]], p["profile"]) != "ok", p["offer"]))
    if okq:
        def qkey(p: dict) -> tuple:
            o = by[p["offer"]]
            return (cat.profile_note(o, p["profile"]) != "ok", not o.get("verified_at"), -_px(p["resolution"]),
                    -p["price_per_s"], cash_usd(p), p["offer"])
        qual = min(okq, key=qkey)
    mid = rec
    if rec is not None and any(x is not None and _same(rec, x) for x in (eco, qual)):
        mid = next((p for p in ok if not any(x is not None and _same(p, x) for x in (eco, qual))), rec)
    rows: list[tuple[str, dict]] = [(k, p) for k, p in (("eco", eco), ("equilibre", mid), ("qualite", qual))
                                    if p is not None]
    out: list[dict] = []
    for key, p in rows:
        twin = next((c for c in out if _same(c["_plan"], p)), None)
        if twin:
            twin["also_labels"].append(CHOICE_LABELS[key])
            twin["label"] = _join_labels([CHOICE_LABELS[k] for k in twin["keys"]] + [CHOICE_LABELS[key]])
            twin["keys"].append(key)
            if key == "qualite":
                twin["apply"]["resolution"] = twin["resolution"] = p["resolution"]
            continue
        out.append({"key": key, "keys": [key], "label": CHOICE_LABELS[key], "also_labels": [], "_plan": p,
                    "recommended": False, "offer": p["offer"],
                    "offer_label": p["offer_label"], "provider": p.get("provider"), "mode": p["mode"],
                    "resolution": p["resolution"], "total_usd": p["total_usd"], "total_label": usd(p["total_usd"]),
                    "cash_usd": cash_usd(p), "cash_label": usd(cash_usd(p)),
                    "funding": p.get("funding"), "funding_label": p.get("funding_label"),
                    "takes": len(p["takes"]), "paid_s": p.get("paid_s"), "useful_s": p.get("useful_s"),
                    "ratio_label": p.get("ratio_label"),
                    "current": bool(current and current["offer"] == p["offer"]
                                    and current.get("resolution") == p["resolution"]),
                    "impact": impact(current, p, shot_taken=shot_taken),
                    "apply": {"offer_key": p["offer"], "resolution": p["resolution"] if key == "qualite" else None},
                    "variants": p.get("variants", []),
                    "summary": f"{p['offer_label']} · {len(p['takes'])} prise{'s' if len(p['takes']) > 1 else ''} · "
                               f"{usd(p['total_usd'])} · {p.get('funding_label')}"})
    for c in out:
        plan = c.pop("_plan")
        c["recommended"] = bool(rec is not None and _same(plan, rec))
    if out and not any(c["recommended"] for c in out):
        out[0]["recommended"] = True
    return out
