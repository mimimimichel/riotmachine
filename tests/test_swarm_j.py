"""Agent J : montage qui suit toutes les décisions (G4), trois choix du planificateur (G3), repli de référence
refusée côté vidéo (S4), tenues en anglais."""

import json
import threading
import time

import pytest

from riotmachine import catalogue as cat
from riotmachine import cli, db, montage, planner, prises, production, providers, tournage


# --- G4 : montage ----------------------------------------------------------------------------

def _wait(cond, t=5.0):
    end = time.time() + t
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.01)
    return False


def test_g4_deux_decisions_rapprochees_un_seul_montage_en_parallele(studio, monkeypatch):
    cli.main(["init"])
    gate, started, active, calls = threading.Event(), threading.Event(), [], []
    state = {"kept": 1}

    def fake_build(conn, slug, block_nums=None):
        active.append(1)
        assert len(active) == 1                  # jamais deux montages en parallèle
        calls.append(state["kept"])              # ce que ce montage voit au départ
        started.set()
        gate.wait(5)
        res = {"kept": state["kept"], "shots": 6}
        active.pop()
        return res
    monkeypatch.setattr(montage, "build", fake_build)
    slug = "clip-g4"
    assert montage.start(slug) == {"running": True}          # 1re décision : le montage part
    assert started.wait(5)
    state["kept"] = 2                                         # 2e décision, 1,8 s plus tard
    r = montage.start(slug)
    assert r["running"] and r["stale"]                        # marqué « à refaire », pas de second montage
    assert montage.status(slug)["stale"] is True
    montage.start(slug)                                       # une 3e demande ne s'ajoute pas
    gate.set()
    assert _wait(lambda: not montage.status(slug).get("running"))
    assert calls == [1, 2]                                    # exactement un relancement
    st = montage.status(slug)
    assert st["kept"] == 2 and st["shots"] == 6 and not st.get("stale")


def test_g4_compte_des_plans_gardes_apres_relance(studio, monkeypatch):
    cli.main(["init"])
    seen = []
    n = {"kept": 1}

    def fake_build(conn, slug, block_nums=None):
        seen.append(n["kept"])
        time.sleep(0.05)
        return {"kept": n["kept"], "shots": 6}
    monkeypatch.setattr(montage, "build", fake_build)
    montage.start("c2")
    n["kept"] = 2
    montage.start("c2")
    assert _wait(lambda: not montage.status("c2").get("running"))
    assert montage.status("c2")["kept"] == 2


# --- G3 : choix du planificateur -------------------------------------------------------------

def _offer(key, price, label=None, provider="fal"):
    return {"key": key, "label": label or key, "provider": provider, "prices": {"720p": price, "1080p": price * 2},
            "resolutions": ["720p", "1080p"], "modes": {"text": {"durations": [4, 6, 8]}}, "profiles": {},
            "refusals_billed": False, "max_refs": 0, "verified_at": "x"}


def _plan(offer, label, total, res, cash=None):
    return {"offer": offer, "offer_label": label, "provider": "fal", "usable": True, "mode": "text", "blocking": False,
            "profile": "decor", "resolution": res, "total_usd": total, "price_per_s": total / 10, "takes": [{"n": 1}],
            "funding": "cash", "funding_label": "carte", "cash_usd": total if cash is None else cash,
            "paid_s": 10, "useful_s": 10, "ratio_label": "x", "variants": []}


@pytest.fixture
def stub(monkeypatch):
    monkeypatch.setattr(planner, "cash_usd", lambda p: p["cash_usd"])
    monkeypatch.setattr(planner.cat, "profile_note", lambda o, prof: "ok")
    monkeypatch.setattr(planner, "impact", lambda cur, p, shot_taken=None: ["Coût : x"])


def test_g3_trois_offres_trois_choix_distincts_recommande_marque(stub):
    offers = [_offer("a", 0.05), _offer("b", 0.1), _offer("c", 0.2)]
    mk = lambda res: [_plan("a", "A", 1.0, res), _plan("b", "B", 2.0, res), _plan("c", "C", 4.0, res)]  # noqa: E731
    # le recommandé (tête) est aussi le moins cher
    ch = planner.choices(mk("720p"), mk("1080p"), offers, None)
    assert [c["label"] for c in ch] == ["Économique", "Équilibré", "Meilleure qualité"]
    assert len({(c["offer"], c["resolution"]) for c in ch}) == 3
    assert [c["recommended"] for c in ch] == [True, False, False]
    assert all(set(c) >= {"label", "recommended"} for c in ch)


def test_g3_offres_identiques_fusionnees_en_un_libelle_honnete(stub):
    offers = [_offer("a", 0.05), _offer("b", 0.1)]
    ranked = [_plan("a", "A", 1.0, "720p"), _plan("b", "B", 2.0, "720p")]
    best = [_plan("a", "A", 1.0, "720p"), _plan("b", "B", 2.0, "720p")]
    ch = planner.choices(ranked, best, offers, None)
    assert [c["label"] for c in ch] == ["Économique et Équilibré", "Meilleure qualité"]
    assert [c["recommended"] for c in ch] == [True, False]
    # une seule offre : un seul choix qui porte les trois noms
    one = planner.choices([_plan("a", "A", 1.0, "720p")], [_plan("a", "A", 1.0, "720p")], offers[:1], None)
    assert len(one) == 1 and one[0]["label"] == "Économique, Équilibré et Meilleure qualité"
    assert one[0]["recommended"] is True
    # même modèle au même coût sous deux offres : fusion
    twin = [_plan("a", "A", 1.0, "720p"), _plan("a2", "A", 1.0, "720p")]
    ch = planner.choices(twin, twin, [_offer("a", 0.05), _offer("a2", 0.05, label="A")], None)
    assert len(ch) == 1


def test_g3_meme_offre_meme_prix_a_deux_resolutions_un_seul_choix(stub):
    # simulation du 28/11 : Équilibré et Meilleure qualité identiques (même modèle, même prix), seule la résolution change
    offers = [_offer("a", 0.05), _offer("b", 0.24)]
    ranked = [_plan("b", "B", 2.4, "720p"), _plan("a", "A", 0.96, "720p")]
    best = [_plan("b", "B", 2.4, "1080p"), _plan("a", "A", 0.96, "1080p")]
    ch = planner.choices(ranked, best, offers, None)
    labels = [c["label"] for c in ch]
    assert "Économique" in labels[0] and len(ch) == 2
    twin = next(c for c in ch if c["offer"] == "b")
    assert twin["label"] == "Équilibré et Meilleure qualité" and twin["resolution"] == "1080p"
    assert twin["apply"]["resolution"] == "1080p"


def test_g3_choix_calcules_sur_toutes_les_offres_meme_apres_un_choix(stub):
    # même modèle chez deux fournisseurs : le moins cher reste l'Économique même si Michael a choisi l'autre
    plans = [_plan("cher", "Veo", 2.4, "720p"), _plan("pascher", "Veo", 0.96, "720p")]
    ded = planner.dedupe_by_model(plans)
    assert [p["offer"] for p in ded] == ["pascher"]
    assert planner.dedupe_by_model(plans, keep="cher")[0]["offer"] == "cher"   # l'affichage du choix courant


def test_g3_dedoublonnage_prefere_une_variante_qui_tourne(stub):
    # simulation du 28/11 : une variante à 0 $ qui ne peut rien tourner (blocking) masquait la vraie offre
    plans = [_plan("vertex", "Veo Fast", 0.96, "720p"), dict(_plan("runway", "Veo Fast", 0.0, "720p"), blocking=True)]
    assert planner.dedupe_by_model(plans)[0]["offer"] == "vertex"


# --- S4 : repli de référence refusée ---------------------------------------------------------

@pytest.fixture
def clip(studio, monkeypatch):
    cli.main(["init"])
    conn = db.connect()
    production.sync_character_files(conn)
    production.create_clip(conn, "Essai j", song=studio["song"], characters=["jj"], script_text="essai")
    dec = {"blocks": [{"name": "Le matin", "shots": [
        {"t_start": 0, "t_end": 3, "description": "JJ sort de la maison", "characters": ["jj"]},
        {"t_start": 3, "t_end": 6.5, "description": "JJ ferme le portail", "characters": ["jj"]}]}]}
    production.import_shots(conn, "essai-j", dec)
    b1 = conn.execute("SELECT id FROM blocks WHERE clip_slug='essai-j' AND num=1").fetchone()[0]
    for (sid,) in conn.execute("SELECT id FROM shots WHERE block_id=?", (b1,)).fetchall():
        production.set_cut_ok(conn, sid, True)
    production.validate_block(conn, b1)
    monkeypatch.setattr("riotmachine.routing.providers", lambda: [{"key": "vertex", "usable": True}])
    cat.reset()
    yield conn
    cat.reset()


def test_s4_reference_refusee_repli_sans_nouvelle_depense(clip, monkeypatch):
    sid = tournage.clip_sequences(clip, "essai-j")["sequences"][0]["id"]
    total = tournage.sequence_view(clip, sid)["plan"]["total_usd"]
    prises.shoot(clip, sid, total)
    take = db.row(clip.execute("SELECT * FROM takes ORDER BY id LIMIT 1").fetchone())
    refs = json.loads(take["refs"])
    if len(refs) < 2:
        pytest.skip("moins de deux références dans ce plan")
    bad = refs[-1]
    bad_uri = prises._data_uri(bad)
    real = providers.submit
    sent = []

    def fake(cfg, payload, **kw):
        sent.append(list(payload.get("references") or []))
        if bad_uri in (payload.get("references") or []):
            raise providers.ProviderError("Veo refuse l'image (refusée par la modération : 15236754)")
        return real(cfg, payload, **kw)
    monkeypatch.setattr(providers, "submit", fake)
    prises.submit_queued(clip)
    t = db.row(clip.execute("SELECT * FROM takes WHERE id=?", (take["id"],)).fetchone())
    assert t["status"] == "queued" and bad not in json.loads(t["refs"])
    assert tournage.ref_status(clip, bad, "vertex") == "refused_in"
    assert t["est_usd"] == take["est_usd"] and (t["cost_usd"] or 0) == 0
    assert clip.execute("SELECT COUNT(*) FROM shoot_lots").fetchone()[0] == 1       # aucun second accord, aucun lot de plus
    assert not any("/inspiration/" in r for r in json.loads(t["refs"]))
    prises.submit_queued(clip)
    assert db.row(clip.execute("SELECT status FROM takes WHERE id=?", (take["id"],)).fetchone())["status"] == "running"


def test_s4_plus_aucune_reference_utilisable_prise_bloquee_en_clair(clip, monkeypatch):
    sid = tournage.clip_sequences(clip, "essai-j")["sequences"][0]["id"]
    prises.shoot(clip, sid, tournage.sequence_view(clip, sid)["plan"]["total_usd"])
    take = db.row(clip.execute("SELECT * FROM takes ORDER BY id LIMIT 1").fetchone())

    def refuse(cfg, payload, **kw):
        raise providers.ProviderError("Veo refuse l'image (refusée par la modération : 15236754)")
    monkeypatch.setattr(providers, "submit", refuse)
    for _ in range(prises.MAX_REF_FALLBACKS + 6):
        prises.submit_queued(clip)
    t = db.row(clip.execute("SELECT * FROM takes WHERE id=?", (take["id"],)).fetchone())
    assert t["status"] == "blocked" and (t["cost_usd"] or 0) == 0
    assert "Rien n'est facturé" in t["error"] and "—" not in t["error"]
    n = clip.execute("SELECT COUNT(*) FROM changes WHERE table_name='takes' AND field='repli_reference'").fetchone()[0]
    assert n <= prises.MAX_REF_FALLBACKS


# --- tenues en anglais -----------------------------------------------------------------------

def test_looks_description_en_colonne_migree(studio):
    cli.main(["init"])
    conn = db.connect()
    assert any(r[1] == "description_en" for r in conn.execute("PRAGMA table_info(looks)"))
    assert tournage._has_look_en(conn)
