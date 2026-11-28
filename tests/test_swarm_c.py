"""Coque de la régie : prochaine étape d'un clip, décisions (argent, aperçus gratuits, créatif),
une seule source pour les soldes, libellés de l'interface."""

import json
from pathlib import Path

from fastapi.testclient import TestClient

from riotmachine import cli, db, production

STATIC = Path(__file__).resolve().parent.parent / "riotmachine" / "regie" / "static"


def _client(studio):
    cli.main(["init"])
    from riotmachine.regie.app import app
    return TestClient(app), db.connect()


def _clip(conn, slug="coque", n_blocks=3):
    conn.execute("INSERT INTO clips (slug, title, dir, stage, bpm, aspect_ratio, brief_ready, created_at, updated_at) "
                 "VALUES (?, 'Le titre du clip', ?, 'decoupage_review', 120, '16:9', 1, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')",
                 (slug, f"clips/{slug}"))
    for i in range(1, n_blocks + 1):
        conn.execute("INSERT INTO blocks (clip_slug, num, name, validated) VALUES (?,?,?,0)", (slug, i, f"Bloc {i}"))
    conn.commit()


def test_prochaine_etape_reflete_les_blocs_valides(studio):
    client, conn = _client(studio)
    _clip(conn, n_blocks=4)
    conn.execute("UPDATE blocks SET validated=1 WHERE clip_slug='coque' AND num<=2")
    conn.commit()
    p = client.get("/api/clips/coque").json()["progress"]
    assert p["blocks_validated"] == 2 and p["blocks_total"] == 4
    assert p["next"]["step"] == "decoupage"
    assert "2 blocs validés sur 4" in p["next"]["text"]
    assert p["next"]["href"].endswith("/decoupage/avalider")
    states = {s["key"]: s["state"] for s in p["steps"]}
    assert states["brief"] == "done" and states["analyse"] == "done" and states["decoupage"] == "current"
    assert states["tournage"] == "todo" and [s["key"] for s in p["steps"]][-1] == "montage"
    # la frise de l'accueil vient de la même source
    ov = client.get("/api/overview").json()
    assert ov["clips"][0]["progress"]["next"]["step"] == "decoupage"


def test_prochaine_etape_tournage_puis_derushage(studio):
    client, conn = _client(studio)
    _clip(conn, n_blocks=1)
    conn.execute("UPDATE blocks SET validated=1 WHERE clip_slug='coque'")
    bid = conn.execute("SELECT id FROM blocks WHERE clip_slug='coque'").fetchone()[0]
    conn.execute("INSERT INTO sequences (clip_slug, num, name, options, created_at, updated_at) "
                 "VALUES ('coque', 1, 'Le matin', '{}', '2026-01-01', '2026-01-01')")
    sq = conn.execute("SELECT id FROM sequences").fetchone()[0]
    conn.execute("INSERT INTO shots (clip_slug, num, block_id, t_start, t_end, description, status, sequence_id, updated_at) "
                 "VALUES ('coque', 1, ?, 0, 4, 'x', 'image_todo', ?, '2026-01-01')", (bid, sq))
    conn.commit()
    nxt = client.get("/api/clips/coque").json()["progress"]["next"]
    assert nxt["step"] == "tournage" and f"/tournage/s/{sq}" in nxt["href"]
    # une prise rentrée, plan pas encore jugé : le dérushage passe en tête
    sid = conn.execute("SELECT id FROM shots WHERE clip_slug='coque'").fetchone()[0]
    conn.execute("INSERT INTO takes (clip_slug, sequence_id, offer_key, mode, form, duration_s, prompt, status, created_at, updated_at) "
                 "VALUES ('coque', ?, 'o', 'text', 'single', 4, 'p', 'done', '2026-01-01', '2026-01-01')", (sq,))
    tid = conn.execute("SELECT id FROM takes").fetchone()[0]
    conn.execute("INSERT INTO take_shots (take_id, shot_id, ord, t_in, t_out) VALUES (?,?,0,0,4)", (tid, sid))
    conn.commit()
    nxt = client.get("/api/clips/coque").json()["progress"]["next"]
    assert nxt["step"] == "derushage" and f"/tournage/d/{sq}" in nxt["href"]
    # plan gardé : plus rien à dérusher, l'étape suivante est le montage
    conn.execute("UPDATE take_shots SET kept=1, verdict='keep'")
    conn.commit()
    nxt = client.get("/api/clips/coque").json()["progress"]["next"]
    assert nxt["step"] == "montage"


def _spend(conn, label, shot_id, est=0.0, model="cloudflare:klein-9b", dedupe="d", clip="coque"):
    conn.execute("INSERT INTO spend_requests (action, args, dedupe, label, clip_slug, shot_id, model_key, provider, est_usd, funding, status, created_at) "
                 "VALUES ('image', ?, ?, ?, ?, ?, ?, 'x', ?, 'cash', 'pending', '2026-01-01T00:00:00Z')",
                 (json.dumps({"shot_id": shot_id}), dedupe, label, clip, shot_id, model, est))
    conn.commit()


def test_depenses_dedoublonnees_titres_et_chiffres_nommes(studio):
    client, conn = _client(studio)
    _clip(conn)
    _spend(conn, "Plan 15 : visuel draft, 3 propositions (FLUX.2 klein 9B (Cloudflare), gratuit)", 15, dedupe="a")
    _spend(conn, "Plan 15 : visuel draft, 3 propositions (FLUX.2 klein 9B (Cloudflare), gratuit)", 15, dedupe="b")
    _spend(conn, "Plan 8 : visuel draft, 1 proposition (fal)", 8, est=1.92, model="flux-fal", dedupe="c")
    d = client.get("/api/decisions").json()
    assert len(d["free"]) == 1 and d["free"][0]["ids"] and len(d["free"][0]["ids"]) == 2
    assert "aperçu image" in d["free"][0]["label"] and "visuel draft" not in d["free"][0]["label"]
    assert d["free"][0]["clip_title"] == "Le titre du clip"
    assert len(d["paid"]) == 1 and d["to_commit_usd"] == 1.92
    ov = client.get("/api/overview").json()
    assert ov["spend"]["free_n"] == 1 and ov["spend"]["paid_n"] == 1 and ov["spend"]["to_commit_usd"] == 1.92
    # accord sur la ligne : le doublon ne part jamais, il est refusé
    ids = d["free"][0]["ids"]
    assert client.post("/api/spend/decide", json={"ids": ids, "decision": "approve"}).json()["ok"]
    st = {r["id"]: r["status"] for r in conn.execute("SELECT id, status FROM spend_requests WHERE shot_id=15")}
    assert sorted(st.values()) == ["approved", "refused"]
    assert client.get("/api/overview").json()["spend"]["free_n"] == 0


def test_une_seule_source_de_solde(studio):
    client, conn = _client(studio)
    from riotmachine import catalogue
    res = catalogue.reserves(conn)
    if not res:
        return
    prov = next(iter(res))
    assert client.get("/api/spend").json()["credits"][prov]["remaining"] == res[prov]["remaining"]
    assert client.get("/api/budget").json()["credits"][prov]["remaining"] == res[prov]["remaining"]
    assert client.get("/api/providers").json()["credits"][prov]["remaining"] == res[prov]["remaining"]


def test_decisions_separe_creatif_et_ancien_parcours(studio):
    client, conn = _client(studio)
    _clip(conn)
    d = client.get("/api/decisions").json()
    kinds = {t["kind"] for t in d["creative"]}
    assert "decoupage" in kinds and not any(t["kind"] == "legacy" for t in d["creative"])
    assert all("Ancien parcours" in t["label"] for t in d["legacy"])


def test_navigation_et_libelles(studio):
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    for label in ("Mes clips", "Décisions", "Personnages", "décors", "Budget", "Réglages"):
        assert label in html
    for old in (">Studio<", ">Crew<", ">Fournisseurs<", ">Conso"):
        assert old not in html
    js = (STATIC / "app.js").read_text(encoding="utf-8")
    for label in ("Équipe", "Services connectés", "Aperçu image", "Décors et objets", "Notes et morceau",
                  "Générer · ", "Annuler", "La régie ne répond pas", "Archive (ancien parcours)"):
        assert label in js
    for old in ("Ne pas lancer", "Lancer · gratuit", "Visuel draft"):
        assert old not in js
    assert "—" not in html
