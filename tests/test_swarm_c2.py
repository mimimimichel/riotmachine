"""Agent C2 : brouillons gratuits sans accord, repli sur une référence refusée (R-H7), cache des fournisseurs."""

import json
import os

import pytest

from riotmachine import cli, db, elements, image_models, production, providers, routing, tournage
from riotmachine.providers._http import ProviderError
from riotmachine.settings import get_settings


@pytest.fixture
def shot(studio, monkeypatch):
    cli.main(["init"])
    conn = db.connect()
    production.create_clip(conn, "Libre", song=studio["song"], characters=["jj"])
    production.import_shots(conn, "libre", [{"t_start": 0, "t_end": 4, "description": "x", "characters": ["jj"]}])
    conn.execute("UPDATE blocks SET validated=1 WHERE clip_slug=?", ("libre",))
    sid = conn.execute("SELECT id FROM shots").fetchone()["id"]
    production.update_shot(conn, sid, image_prompt="x")
    # ces tests portent sur le régime « brouillons gratuits sans accord », que Michael n'a pas activé
    monkeypatch.setattr(production, "free_without_accord", lambda: True)
    monkeypatch.setattr(production, "BACKGROUND", False)   # importer la régie le met à True pour toute la suite
    monkeypatch.setattr(providers, "simulated", lambda provider="fal": False)
    monkeypatch.setattr(routing, "provider_has_key", lambda key: True)
    monkeypatch.setattr(production.routing, "provider_usable", lambda key: True)
    made = []

    def fake(backend, text, refs, out, w, h):
        made.append(backend)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"png")
    monkeypatch.setattr(elements, "_draft_one", fake)
    return conn, sid, made


def _free_request(conn, sid, model="cloudflare:klein-9b"):
    args = {"shot_id": sid, "force": False, "count": 1, "model": model}
    cur = conn.execute(
        "INSERT INTO spend_requests (action, args, dedupe, label, model_key, provider, est_usd, funding, status, "
        "created_at, shot_id) VALUES ('image',?,?,?,?,?,0,'free','pending',?,?)",
        (json.dumps(args), f"image:old{model}", "Plan 1 : visuel draft", model, "gratuit", db.now(), sid))
    conn.commit()
    return cur.lastrowid


def test_free_provider_is_declared_in_yaml_only(studio, monkeypatch):
    cli.main(["init"])
    assert routing.provider_is_free("cloudflare") and routing.provider_is_free("huggingface")
    assert not routing.provider_is_free("fal") and not routing.provider_is_free("vertex")
    assert image_models.is_free("cloudflare:klein-9b") and image_models.is_free("huggingface:flux2-dev")
    assert not image_models.is_free("nano-banana-2") and not image_models.is_free("vertex:klein-9b")
    assert not image_models.is_free("cloudflare:inconnu")
    monkeypatch.setattr(routing, "provider_is_free", lambda key: False)   # non déclaré : jamais gratuit
    assert not image_models.is_free("cloudflare:klein-9b")
    assert all(not m["free"] for m in image_models.catalog())


def test_free_draft_starts_without_request_paid_still_asks(shot):
    conn, sid, made = shot
    r = production.launch_image(conn, sid, model="cloudflare:klein-9b")
    assert r["free"] and r["cost_usd"] == 0 and made
    assert conn.execute("SELECT COUNT(*) FROM spend_requests").fetchone()[0] == 0
    paid = production.launch_image(conn, sid, model="nano-banana-2")
    assert paid["status"] == "pending" and paid["est_usd"] > 0


def test_no_image_path_reaches_google(shot):
    conn, sid, made = shot
    assert all(m["provider"] not in ("vertex", "gemini", "google") for m in image_models.catalog())
    for key in ("nano-banana-pro-vertex", "nano-banana-2-vertex"):
        with pytest.raises(image_models.ModelError):
            image_models.check(key)
        with pytest.raises(production.ProductionError):
            production.launch_image(conn, sid, model=key)
        with pytest.raises(production.ProductionError):
            production.launch_character_asset(conn, "jj", 1, "canon", "t", "p", model_key=key)
    assert not made


def test_old_free_pending_requests_are_granted_by_code(shot):
    conn, sid, made = shot
    rid = _free_request(conn, sid)
    paid = conn.execute(
        "INSERT INTO spend_requests (action, args, dedupe, label, model_key, provider, est_usd, funding, status, created_at) "
        "VALUES ('image','{}','image:p','payant','nano-banana-2','fal',0.1,'cash','pending',?)", (db.now(),)).lastrowid
    conn.commit()
    assert [r["id"] for r in production.spend_requests(conn, "pending")] == [paid]   # la lecture accorde la gratuite
    r = conn.execute("SELECT * FROM spend_requests WHERE id=?", (rid,)).fetchone()
    assert r["status"] == "approved" and r["decided_by"] == "code:gratuit"
    assert production.run_approved_spend(conn) == 1 and made
    assert conn.execute("SELECT status FROM spend_requests WHERE id=?", (rid,)).fetchone()[0] == "done"
    assert conn.execute("SELECT status FROM spend_requests WHERE id=?", (paid,)).fetchone()[0] == "pending"


def test_quota_out_waits_for_tomorrow_without_looping(shot):
    conn, sid, made = shot
    conn.execute("INSERT INTO assets (shot_id, kind, version, path, model_key, status, error, created_at) "
                 "VALUES (?,?,?,?,?,?,?,?)", (sid, "image", 99, "x.png", "cloudflare:klein-9b", "failed",
                                              "quota gratuit du jour épuisé", db.now()))
    conn.commit()
    rid = _free_request(conn, sid)
    assert production.run_approved_spend(conn) == 0 and not made
    r = conn.execute("SELECT status, note FROM spend_requests WHERE id=?", (rid,)).fetchone()
    assert r["status"] == "pending" and "demain" in r["note"]      # reste visible, change de modèle possible
    # déjà accordée avant l'épuisement : elle attend aussi, sans échec ni boucle
    conn.execute("UPDATE spend_requests SET status='approved', note=NULL WHERE id=?", (rid,))
    conn.commit()
    assert production.run_approved_spend(conn) == 0 and not made
    r = conn.execute("SELECT status, note FROM spend_requests WHERE id=?", (rid,)).fetchone()
    assert r["status"] == "approved" and "demain" in r["note"]
    assert production.run_approved_spend(conn) == 0 and not made           # pas de boucle, pas d'échec
    res = production.launch_image(conn, sid, model="cloudflare:klein-9b")
    assert res["waiting"] and "demain" in res["message"] and not made
    # un autre fournisseur gratuit n'est pas touché
    assert production.launch_image(conn, sid, model="huggingface:flux2-dev")["free"]


def test_r_h7_refused_reference_falls_back_to_next(studio, monkeypatch):
    cli.main(["init"])
    monkeypatch.setattr(routing, "provider_usable", lambda key: True)
    root = studio["root"]
    refs = []
    for n in ("a", "b", "c"):
        p = root / "refs" / f"{n}.png"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x")
        refs.append(p)
    sent = []

    def fake(backend, text, rs, out, w, h):
        sent.append([r.name for r in rs])
        if refs[1] in rs:
            raise ProviderError("Image d'entrée refusée par la modération")
        out.write_bytes(b"png")
    monkeypatch.setattr(elements, "_draft_one", fake)
    out = root / "o.png"
    image_models.run_free("cloudflare:klein-9b", "p", refs, out, 64, 64)
    assert out.is_file()
    conn = db.connect()
    assert tournage.ref_status(conn, production.rel(refs[1]), "cloudflare") == "refused_in"
    assert tournage.ref_status(conn, production.rel(refs[0]), "cloudflare") == "untested"
    sent.clear()
    image_models.run_free("cloudflare:klein-9b", "p", refs, out, 64, 64)
    assert sent == [["a.png", "c.png"]]            # la référence refusée ne repart plus chez ce fournisseur
    # le quota ne marque aucune référence
    def quota(*a):
        raise ProviderError("quota gratuit épuisé")
    monkeypatch.setattr(elements, "_draft_one", quota)
    with pytest.raises(image_models.ModelError):
        image_models.run_free("cloudflare:klein-9b", "p", [refs[0]], out, 64, 64)
    assert tournage.ref_status(conn, production.rel(refs[0]), "cloudflare") == "untested"


def test_providers_cache_counts_and_sees_key_changes(studio, monkeypatch):
    cli.main(["init"])
    monkeypatch.delenv("RIOT_FAL_MOCK", raising=False)
    monkeypatch.delenv("FAL_KEY", raising=False)
    monkeypatch.delenv("RIOT_DISABLED_PROVIDERS", raising=False)
    real = routing._compute_providers
    calls = []
    monkeypatch.setattr(routing, "_compute_providers", lambda: calls.append(1) or real())
    for _ in range(900):
        routing.provider_usable("fal")
    assert len(calls) <= 1                                   # avant : 900 calculs
    assert not routing.provider_usable("fal")
    monkeypatch.setenv("FAL_KEY", "abc")
    assert routing.provider_usable("fal")                    # le changement d'une clé se voit tout de suite
    monkeypatch.setenv("RIOT_DISABLED_PROVIDERS", "fal")
    assert not routing.provider_usable("fal")
    # une copie : modifier le résultat ne pollue pas le cache
    routing.providers()[0]["usable"] = "x"
    assert routing.providers()[0]["usable"] != "x"
    # le fichier de config change : recalcul
    n = len(calls)
    p = get_settings().models_path
    st = p.stat()
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
    try:
        routing.providers()
        assert len(calls) == n + 1
    finally:
        os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))


def test_par_defaut_un_brouillon_gratuit_attend_le_go(studio, monkeypatch):
    """Règle de Michael : aucune génération, même gratuite, sans son go."""
    cli.main(["init"])
    conn = db.connect()
    assert production.free_without_accord() is False
    production.create_clip(conn, "Go", song=studio["song"], characters=["jj"])
    production.import_shots(conn, "go", [{"t_start": 0, "t_end": 4, "description": "x", "characters": ["jj"]}])
    conn.execute("UPDATE blocks SET validated=1 WHERE clip_slug=?", ("go",))
    sid = conn.execute("SELECT id FROM shots").fetchone()["id"]
    production.update_shot(conn, sid, image_prompt="x")
    monkeypatch.setattr(production, "BACKGROUND", False)
    monkeypatch.setattr(providers, "simulated", lambda provider="fal": False)
    monkeypatch.setattr(routing, "provider_has_key", lambda key: True)
    monkeypatch.setattr(production.routing, "provider_usable", lambda key: True)
    launched = []
    monkeypatch.setattr(production, "_launch_free_image", lambda *a, **k: launched.append(1) or {})
    production.launch_image(conn, sid, model="cloudflare:klein-9b")
    assert not launched
    assert conn.execute("SELECT status FROM spend_requests").fetchone()["status"] == "pending"
    assert production.grant_free_spends(conn) == 0
