"""Chantier B : la machine tranche la technique du tournage et coûte le moins possible (D35)."""

import pytest

from riotmachine import catalogue as cat
from riotmachine import cli, db, derush, elements, planner, production, tournage


def offer(key="o8", *, durs=(4, 6, 8), ref_durs=(8,), max_shots=3, cuts="approximate", price=0.1,
          provider="vertex", usable=True, profiles=None, refs=True, start_only=False, label=None, verified="2026-11-11"):
    modes = {"image_start": {"durations": list(durs)}}
    if not start_only:
        modes["text"] = {"durations": list(durs)}
        if refs:
            modes["references"] = {"durations": list(ref_durs), "max_refs": 3}
    return {"key": key, "label": label or key, "provider": provider, "provider_label": provider, "usable": usable,
            "prices": {"720p": price, "1080p": price * 2}, "resolutions": ["720p", "1080p"], "modes": modes,
            "multi_shot": {"max_shots": max_shots, "cuts": cuts} if max_shots > 1 else None,
            "profiles": profiles or {"decor": "ok", "action": "ok", "jeu": "weak"}, "dialect": "generic",
            "refusals_billed": False, "stale": False, "source": "test", "verified_at": verified}


def shot(i, a, b, chars=("jj",), **kw):
    return {"id": i, "num": i, "t_start": a, "t_end": b, "characters": list(chars), **kw}


# 1. mode choisi par la machine ------------------------------------------------------------------

def test_mode_never_image_start_without_start_image():
    o = offer()
    for prof in ("decor", "action", "jeu"):
        for q in ("brouillon", "final"):
            assert planner.choose_mode(o, prof, None, quality=q) != "image_start"
    only = offer(start_only=True)
    assert planner.choose_mode(only, "action", None) is None
    p = planner.plan_sequence([shot(1, 0, 3)], only)
    assert p["mode"] is None and p["blocking"] and "image de départ" in p["warnings"][-1]["text"]
    # avec une vraie image de départ, il redevient possible
    assert planner.choose_mode(only, "action", None, has_start=True) == "image_start"
    p = planner.plan_sequence([shot(1, 0, 3)], only, options={"start_image": "x.png"})
    assert p["mode"] == "image_start" and not p["blocking"]


def test_mode_by_profile_and_quality_override_kept():
    o = offer()
    assert planner.choose_mode(o, "action", None) == "references"
    assert planner.choose_mode(o, "decor", None, quality="brouillon") == "text"
    assert planner.choose_mode(o, "decor", None, quality="final", has_refs=True) == "references"
    assert planner.choose_mode(o, "decor", "image_start") == "image_start"      # surcharge de compatibilité
    p = planner.plan_sequence([shot(1, 0, 3, chars=())], o)
    assert p["mode"] == "text" and p["mode_auto"] and p["takes"][0]["duration_s"] == 4


# 2. secondes payées / utiles --------------------------------------------------------------------

def test_paid_over_useful_indicator_and_cheaper_mode_for_decor_take():
    o = offer()
    p = planner.plan_sequence([shot(1, 0, 3, chars=()), shot(2, 3, 6, jeu="porteur")], o, quality="final")
    texte, ref = p["takes"]
    assert (texte["mode"], texte["paid_s"], texte["useful_s"]) == ("text", 4, 3)      # 4 s au lieu de 8
    assert texte["ratio_label"] == "4 s payées / 3 s utiles"
    assert ref["mode"] == "references" and ref["ratio_label"] == "8 s payées / 3 s utiles"
    assert p["paid_s"] == 12 and p["useful_s"] == 6 and p["ratio_label"] == "12 s payées / 6 s utiles"


def test_waste_tip_names_cheaper_offer_with_price():
    shots = [shot(1, 0, 3)]
    veo = offer("veo", ref_durs=(8,), price=0.08)
    kling = offer("kling", ref_durs=tuple(range(3, 16)), price=0.07, max_shots=6, cuts="fixed")
    plans = planner.candidates(shots, [veo, kling], reserves={})
    cur = next(p for p in plans if p["offer"] == "veo")
    tips = planner.waste_tips(cur, plans, [veo, kling])
    assert len(tips) == 1 and tips[0]["alt_offer"] == "kling" and "0,21 $" in tips[0]["text"]


# 3. classement : profil, puis réserve bornée ----------------------------------------------------

def test_rank_reserve_only_when_under_twice_best_ok_direct_cost():
    shots = [shot(1, 0, 3)]
    reserve = {"vertex": {"remaining": 100, "label": "crédits Google"}}
    cash = offer("cash", provider="fal", price=0.05)
    # 0,64 $ contre 0,40 $ : sous 2 fois, la réserve passe devant
    ranked = planner.candidates(shots, [cash, offer("res", price=0.08)], reserves=reserve)
    assert ranked[0]["offer"] == "res" and ranked[0]["funding"] == "reserve:vertex"
    # 1,60 $ contre 0,40 $ : au-dessus de 2 fois, le prix direct le plus bas gagne
    ranked = planner.candidates(shots, [cash, offer("res", price=0.2)], reserves=reserve)
    assert ranked[0]["offer"] == "cash"


def test_rank_ok_profile_before_weak_even_with_reserve_or_cheaper_price():
    shots = [shot(1, 0, 3, jeu="porteur")]
    reserve = {"vertex": {"remaining": 100, "label": "crédits Google"}}
    weak_reserve = offer("weak", provider="vertex", price=0.05, profiles={"jeu": "weak"})
    ok_cash = offer("ok", provider="fal", price=0.06, profiles={"jeu": "ok"})
    ranked = planner.candidates(shots, [weak_reserve, ok_cash], reserves=reserve)
    assert ranked[0]["offer"] == "ok"


# 5. doublon -------------------------------------------------------------------------------------

def test_duplicate_model_keeps_cheapest_for_michael_other_is_variant():
    shots = [shot(1, 0, 3)]
    reserve = {"vertex": {"remaining": 100, "label": "crédits Google"}}
    a = offer("lite-fal", provider="fal", price=0.05, label="Veo 3.1 Lite")
    b = offer("lite-vertex", provider="vertex", price=0.06, label="Veo 3.1 Lite")
    other = offer("kling", provider="fal", price=0.1, label="Kling 3")
    plans = planner.candidates(shots, [a, b, other], reserves=reserve)
    d = planner.dedupe_by_model(plans)
    labels = [p["offer_label"] for p in d]
    assert labels.count("Veo 3.1 Lite") == 1
    lite = next(p for p in d if p["offer_label"] == "Veo 3.1 Lite")
    assert lite["offer"] == "lite-vertex"          # payé par la réserve : rien ne sort de la poche
    assert [v["offer"] for v in lite["variants"]] == ["lite-fal"]


# 6. trois choix ---------------------------------------------------------------------------------

def test_choices_three_max_with_impact_and_cost():
    shots = [shot(1, 0, 3), shot(2, 3, 6)]
    offers = [offer("cheap", provider="fal", price=0.04, profiles={"action": "weak"}),
              offer("mid", provider="fal", price=0.08),
              offer("top", provider="fal", price=0.2)]
    ranked = planner.candidates(shots, offers, reserves={})
    best = [planner.plan_sequence(shots, o, quality="final") for o in offers]
    cur = ranked[0]
    ch = planner.choices(ranked, best, offers, cur)
    assert 1 <= len(ch) <= 3
    assert {c["key"] for c in ch} <= {"eco", "equilibre", "qualite"}
    for c in ch:
        assert c["total_label"].endswith(" $") and "," in c["total_label"]
        assert c["impact"] and c["impact"][0].startswith("Coût") and c["takes"] >= 1 and c["funding_label"]
    by_key = {c["key"]: c for c in ch}
    assert by_key["eco"]["offer"] == "cheap"
    assert by_key["qualite"]["resolution"] == "1080p"


# base de données ---------------------------------------------------------------------------------

@pytest.fixture
def clip(studio, monkeypatch):
    cli.main(["init"])
    conn = db.connect()
    production.sync_character_files(conn)
    production.create_clip(conn, "Essai b", song=studio["song"], characters=["jj"], script_text="essai")
    dec = {"blocks": [
        {"name": "Le matin", "shots": [
            {"t_start": 0, "t_end": 3, "description": "JJ sort de la maison", "characters": ["jj"]},
            {"t_start": 3, "t_end": 6, "description": "JJ ferme le portail", "characters": ["jj"]},
            {"t_start": 6, "t_end": 9, "description": "Le bureau vide"},
            {"t_start": 9, "t_end": 12, "description": "JJ travaille", "characters": ["jj"]}]},
        {"name": "Le soir", "shots": [
            {"t_start": 12, "t_end": 15, "description": "Retour au jardin", "characters": ["jj"]}]}]}
    production.import_shots(conn, "essai-b", dec)
    for b in conn.execute("SELECT id FROM blocks WHERE clip_slug='essai-b'").fetchall():
        for (sid,) in conn.execute("SELECT id FROM shots WHERE block_id=?", (b[0],)).fetchall():
            production.set_cut_ok(conn, sid, True)
        production.validate_block(conn, b[0])
    monkeypatch.setattr("riotmachine.routing.providers", lambda: [{"key": "vertex", "usable": True}])
    cat.reset()
    yield conn
    cat.reset()


def _ids(conn):
    return {r["num"]: r["id"] for r in conn.execute("SELECT id, num FROM shots WHERE clip_slug='essai-b'")}


def _decors(conn):
    ids = _ids(conn)
    jardin = elements.create(conn, "essai-b", "decor", "Jardin")
    bureau = elements.create(conn, "essai-b", "decor", "Bureau")
    elements.link(conn, [ids[1], ids[2], ids[5]], jardin["id"])
    elements.link(conn, [ids[3], ids[4]], bureau["id"])
    return ids


# 4. réserves ------------------------------------------------------------------------------------

def test_reserves_count_submitting_and_check_takes(clip):
    before = cat.reserves(clip)["vertex"]["remaining"]
    for n, st in enumerate(("submitting", "check")):
        clip.execute("INSERT INTO takes (clip_slug, offer_key, mode, form, duration_s, prompt, est_usd, funding, status, "
                     "idem_key, created_at, updated_at) VALUES ('essai-b','veo-31-vertex','text','single',8,'p',2.0,"
                     "'reserve:vertex',?,?,'t','t')", (st, f"k{n}"))
    assert round(before - cat.reserves(clip)["vertex"]["remaining"], 2) == 4.0


# 7. séquences proposées -------------------------------------------------------------------------

def test_propose_sequences_by_decor_and_apply(clip):
    _decors(clip)
    prop = tournage.propose_sequences(clip, "essai-b")
    assert [p["shot_nums"] for p in prop] == [[1, 2], [3, 4], [5]]
    assert [p["decor"] for p in prop] == ["Jardin", "Bureau", "Jardin"]
    assert all(p["reason"] and p["kind"] == "new" for p in prop)
    assert clip.execute("SELECT COUNT(*) FROM sequences").fetchone()[0] == 0          # proposer n'écrit rien
    db.set_actor("michael")
    res = tournage.apply_sequence_proposal(clip, "essai-b", prop)
    assert len(res["created"]) == 3
    rows = clip.execute("SELECT name, num FROM sequences ORDER BY num").fetchall()
    assert [r["name"] for r in rows] == [p["name"] for p in prop]
    again = tournage.propose_sequences(clip, "essai-b")
    assert [p["kind"] for p in again] == ["same", "same", "same"]


def test_propose_sequences_never_moves_shot_sequences(clip):
    ids = _decors(clip)
    tournage.ensure_sequences(clip, "essai-b")
    seq1 = clip.execute("SELECT sequence_id FROM shots WHERE id=?", (ids[1],)).fetchone()[0]
    clip.execute("INSERT INTO takes (clip_slug, sequence_id, offer_key, mode, form, duration_s, prompt, status, idem_key, "
                 "created_at, updated_at) VALUES ('essai-b',?,'veo-31-vertex','text','single',8,'p','done','z','t','t')",
                 (seq1,))
    prop = tournage.propose_sequences(clip, "essai-b")
    keep = [p for p in prop if p["kind"] == "keep"]
    assert keep and keep[0]["sequence_id"] == seq1 and set(keep[0]["shot_ids"]) == {ids[1], ids[2], ids[3], ids[4]}
    tournage.apply_sequence_proposal(clip, "essai-b", prop)
    assert {r[0] for r in clip.execute("SELECT sequence_id FROM shots WHERE id IN (?,?,?,?)",
                                       (ids[1], ids[2], ids[3], ids[4]))} == {seq1}
    bad = [{"kind": "new", "name": "x", "shot_ids": [ids[1], ids[5]]}]
    with pytest.raises(tournage.TournageError, match="déjà tournée"):
        tournage.apply_sequence_proposal(clip, "essai-b", bad)


# 9. refaire -------------------------------------------------------------------------------------

def test_redo_without_motive_gives_priced_follow_ups(clip):
    from riotmachine import prises
    clip.execute("DELETE FROM sequences")
    tournage.ensure_sequences(clip, "essai-b")
    sid = clip.execute("SELECT id FROM sequences ORDER BY num").fetchone()[0]
    total = tournage.sequence_view(clip, sid)["plan"]["total_usd"]
    prises.shoot(clip, sid, total)
    for _ in range(5):
        prises.tick(clip)
    v = derush.view(clip, sid)
    s = v["shots"][0]
    assert v["motive_optional"] and v["motive_default"] == "autre"
    db.set_actor("michael")
    r = derush.redo(clip, s["takes"][0]["take_id"], s["id"], None, "le visage est flou")
    assert r["ok"] and r["suggestions"]
    first = r["suggestions"][0]
    assert first["kind"] == "same_offer" and first["label"].startswith("Retourner ce plan avec la même offre : ")
    assert first["label"].endswith(" $") and first["usd"] > 0
    row = clip.execute("SELECT motive, note FROM take_shots WHERE shot_id=?", (s["id"],)).fetchone()
    assert (row["motive"], row["note"]) == ("autre", "le visage est flou")
    again = derush.view(clip, sid)["shots"][0]
    assert again["state"] == "a_refaire" and again["redo_options"][0]["kind"] == "same_offer"


# 10. textes français ----------------------------------------------------------------------------

def test_french_texts_flagged_in_prompt_blocks(clip):
    ids = _ids(clip)
    e = elements.create(clip, "essai-b", "decor", "Salon", description="Un salon lumineux avec un canapé gris.")
    elements.link(clip, [ids[1]], e["id"])
    tournage.ensure_sequences(clip, "essai-b")
    sid = clip.execute("SELECT id FROM sequences ORDER BY num").fetchone()[0]
    v = tournage.sequence_view(clip, sid)
    fr = [f for f in v["fr_fields"] if f["kind"] == "decor"]
    assert fr and fr[0]["who"] == "Salon" and fr[0]["element_id"] == e["id"]
    assert tournage.is_french("Un salon avec un canapé") and not tournage.is_french("A bright living room with a grey sofa")
    clip.execute("UPDATE elements SET prompt='A bright living room with a grey sofa.' WHERE id=?", (e["id"],))
    v = tournage.sequence_view(clip, sid)
    assert not [f for f in v["fr_fields"] if f["kind"] == "decor"]


# 6 bis. vue complète ----------------------------------------------------------------------------

def test_sequence_view_has_choices_ratio_and_no_image_start(clip):
    tournage.ensure_sequences(clip, "essai-b")
    sid = clip.execute("SELECT id FROM sequences ORDER BY num").fetchone()[0]
    v = tournage.sequence_view(clip, sid)
    assert 1 <= len(v["choices"]) <= 3
    assert all(c["impact"] and c["total_label"] for c in v["choices"])
    assert v["alternatives_all"]
    assert all(m["key"] != "image_start" for m in v["options"]["modes"])
    assert all(t["mode"] != "image_start" for t in v["plan"]["takes"])
    assert all(t["ratio_label"] and "payées" in t["ratio_label"] for t in v["plan"]["takes"])
    labels = [a["label"] for a in v["alternatives"]] + [v["plan"]["offer_label"]]
    assert len(labels) == len(set(labels))               # plus de doublon de modèle
