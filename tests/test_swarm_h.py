"""Agent H : la carte « Prochaine étape » et la frise disent la vérité et mènent quelque part."""

import json

import pytest

from riotmachine import analyse, cli, db, notify, production, settings, worker

TS = "2026-01-01T00:00:00Z"


@pytest.fixture
def web(studio):
    cli.main(["init"])
    from riotmachine.regie.app import app
    from fastapi.testclient import TestClient
    return TestClient(app), db.connect()


def _clip(conn, slug="h1", bpm=None, blocks=0, validated=0, brief=1):
    conn.execute("INSERT INTO clips (slug, title, dir, stage, bpm, aspect_ratio, brief_ready, created_at, updated_at) "
                 "VALUES (?, 'Titre H', ?, 'script', ?, '16:9', ?, ?, ?)", (slug, f"clips/{slug}", bpm, brief, TS, TS))
    for i in range(1, blocks + 1):
        conn.execute("INSERT INTO blocks (clip_slug, num, name, validated) VALUES (?,?,?,?)", (slug, i, f"B{i}", validated))
    conn.commit()


def _shot(conn, slug="h1", num=1, status="image_todo", block=True):
    bid = conn.execute("SELECT id FROM blocks WHERE clip_slug=? ORDER BY num LIMIT 1", (slug,)).fetchone()
    conn.execute("INSERT INTO shots (clip_slug, num, block_id, t_start, t_end, description, status, updated_at) "
                 "VALUES (?,?,?,?,?,'x',?,?)", (slug, num, bid[0] if bid and block else None, num, num + 2, status, TS))
    conn.commit()
    return conn.execute("SELECT MAX(id) FROM shots").fetchone()[0]


def _run(conn, slug="h1", code=1, log=None, ended=True):
    conn.execute("INSERT INTO agent_runs (clip_slug, reason, fingerprint, log_path, started_at, ended_at, exit_code, pid) "
                 "VALUES (?,?,?,?,?,?,?,?)", (slug, "r", "fp", log, db.now(), db.now() if ended else None, code if ended else None,
                                              None if ended else 99999999))
    conn.commit()


def _progress(web, slug="h1"):
    return web[0].get(f"/api/clips/{slug}").json()


# B1 ------------------------------------------------------------------------------------------

def test_b1_echec_d_agent_dit_la_raison_et_propose_de_relancer(web, tmp_path):
    client, conn = web
    _clip(conn)
    log = tmp_path / "a.log"
    log.write_text("# cmd\n\nboom, la commande plante\n")
    _run(conn, code=1, log=str(log))
    snap = _progress(web)
    nxt = snap["progress"]["next"]
    assert nxt["step"] == "agent_echec" and nxt["title"] == "L'agent n'a pas abouti"
    assert "oom, la commande plante" in nxt["text"] and nxt["button"] == "Relancer"
    assert nxt["href"] == "#action:relancer-agent" and nxt["wait"] is False
    assert snap["agent_running"] is False
    assert [s["state"] for s in snap["progress"]["steps"] if s["key"] == "analyse"] == ["current"]


def test_b1_relancer_redemande_le_passage_malgre_le_garde(web):
    client, conn = web
    _clip(conn)
    _run(conn, code=1)
    r = client.post("/api/clips/h1/agents/relancer").json()
    assert r["ok"] and r["next"]["step"] != "agent_echec"
    q = conn.execute("SELECT status, decided_by FROM agent_queue WHERE key='h1'").fetchone()
    assert (q["status"], q["decided_by"]) == ("approved", "michael")
    assert client.post("/api/clips/nope/agents/relancer").status_code == 404


def test_b1_bandeau_seulement_si_un_passage_tourne_vraiment(web):
    client, conn = web
    _clip(conn)
    _run(conn, code=None, ended=False)               # ligne restée ouverte, processus disparu
    assert _progress(web)["agent_running"] is False
    assert client.get("/api/overview").json()["agents_running"] == []
    import os
    conn.execute("UPDATE agent_runs SET pid=?", (os.getpid(),))
    conn.commit()
    assert _progress(web)["agent_running"] is True


def test_b1_succes_apres_echec_pas_de_carte_d_echec(web):
    _, conn = web
    _clip(conn)
    _run(conn, code=1)
    _run(conn, code=0)
    assert _progress(web)["progress"]["next"]["step"] == "analyse"


# B2 ------------------------------------------------------------------------------------------

def test_b2_analyse_ne_bloque_pas_quand_des_plans_existent(web):
    _, conn = web
    _clip(conn, blocks=1)
    _shot(conn)
    p = _progress(web)["progress"]
    assert p["next"]["step"] == "decoupage" and p["next"]["title"].startswith("Valider le bloc")
    assert {s["key"]: s["state"] for s in p["steps"]}["analyse"] == "done"


def test_b2_worker_lance_l_analyse_a_l_arrivee_du_morceau(web, studio):
    _, conn = web
    _clip(conn)
    song = production.studio() / "clips/h1/song.wav"
    song.parent.mkdir(parents=True, exist_ok=True)
    song.write_bytes(b"x")
    conn.execute("UPDATE clips SET song_path='clips/h1/song.wav'")
    conn.commit()
    worker._ANALYSING.clear(); worker._ANALYSE_FAILED.clear()
    seen = []
    assert worker.auto_analyse(conn, runner=lambda c, s: seen.append(s), background=False) == ["h1"]
    assert seen == ["h1"]
    # un échec laisse une trace au journal et n'est pas retenté tout de suite
    def boom(c, s):
        raise RuntimeError("whisper absent")
    assert worker.auto_analyse(conn, runner=boom, background=False) == ["h1"]
    assert worker.auto_analyse(conn, runner=boom, background=False) == []
    assert "whisper absent" in conn.execute("SELECT message FROM events WHERE kind='error'").fetchone()[0]
    worker._ANALYSE_FAILED.clear()


# B3 ------------------------------------------------------------------------------------------

def test_b3_le_montage_est_dans_la_reponse_de_l_onglet_tournage(web):
    client, conn = web
    _clip(conn, blocks=1, validated=1)
    _shot(conn)
    assert client.get("/api/clips/h1/sequences").json()["montage"]["state_key"] == "none"
    d = production.studio() / "clips/h1/montage"
    d.mkdir(parents=True)
    (d / "montage-blocs-valides.mp4").write_bytes(b"v")
    (d / "montage-blocs-valides.json").write_text(json.dumps(
        {"path": "clips/h1/montage/montage-blocs-valides.mp4", "shots": 3, "kept": 2, "built_at": "2026-01-02T00:00:00Z"}))
    from riotmachine import montage
    montage._status.pop("h1", None)
    m = client.get("/api/clips/h1/sequences").json()["montage"]
    assert m["url"] == "/media/clips/h1/montage/montage-blocs-valides.mp4"
    assert (m["kept"], m["shots"], m["built_at"]) == (2, 3, "2026-01-02T00:00:00Z")
    assert m["state"] == "obsolète"          # 0 plan gardé en base, 2 dans le montage
    montage._status["h1"] = {"running": True}
    assert client.get("/api/clips/h1/sequences").json()["montage"]["state"] == "en cours"
    montage._status.pop("h1", None)


# G1 ------------------------------------------------------------------------------------------

def test_g1_etape_visuels_et_carte_valider_les_visuels(web):
    _, conn = web
    _clip(conn, blocks=1, validated=1)
    sid = _shot(conn)
    keys = [s["key"] for s in _progress(web)["progress"]["steps"]]
    assert keys[keys.index("decoupage") + 1:keys.index("decoupage") + 3] == ["visuels", "tournage"]
    assert {s["key"]: s["state"] for s in _progress(web)["progress"]["steps"]}["visuels"] == "done"   # aucun visuel demandé
    conn.execute("UPDATE shots SET status='image_review' WHERE id=?", (sid,))
    conn.commit()
    p = _progress(web)["progress"]
    assert p["next"]["step"] == "visuels" and p["next"]["button"] == "Voir les visuels"
    assert p["next"]["href"] == "#/clip/h1/plans" and p["next"]["title"] == "Valider les visuels"
    assert {s["key"]: s["state"] for s in p["steps"]}["visuels"] == "current"


# S1, G4, G9 ----------------------------------------------------------------------------------

def _seq_take(conn, slug="h1"):
    conn.execute("INSERT INTO sequences (clip_slug, num, name, options, created_at, updated_at) VALUES (?,1,'S','{}',?,?)", (slug, TS, TS))
    sq = conn.execute("SELECT MAX(id) FROM sequences").fetchone()[0]
    sid = _shot(conn)
    conn.execute("UPDATE shots SET sequence_id=? WHERE id=?", (sq, sid))
    conn.execute("INSERT INTO takes (clip_slug, sequence_id, offer_key, mode, form, duration_s, prompt, status, created_at, updated_at) "
                 "VALUES (?,?,'o','text','single',2,'p','done',?,?)", (slug, sq, TS, TS))
    tid = conn.execute("SELECT MAX(id) FROM takes").fetchone()[0]
    conn.execute("INSERT INTO take_shots (take_id, shot_id, ord, t_in, t_out) VALUES (?,?,0,0,2)", (tid, sid))
    conn.commit()
    return sq, tid, sid


def test_g4_la_decision_renvoie_la_prochaine_etape_a_jour(web, monkeypatch):
    client, conn = web
    _clip(conn, blocks=1, validated=1)
    sq, tid, sid = _seq_take(conn)
    from riotmachine import montage
    monkeypatch.setattr(montage, "start", lambda slug, b=None: {"running": True})
    assert client.get("/api/clips/h1").json()["progress"]["next"]["step"] == "derushage"
    r = client.post(f"/api/takes/{tid}/shots/{sid}", json={"action": "keep"}).json()
    assert r["ok"] and r["next"]["step"] != "derushage"


def test_s1_abandon_d_un_plan(web):
    client, conn = web
    _clip(conn, blocks=1, validated=1)
    sq, tid, sid = _seq_take(conn)
    r = client.post(f"/api/shots/{sid}/abandon", json={"note": "décor introuvable"}).json()
    assert r["ok"] and "zones" in r and "zone_text" in r and "next" in r
    assert conn.execute("SELECT deleted_at FROM shots WHERE id=?", (sid,)).fetchone()[0]
    assert client.post(f"/api/shots/{sid}/abandon", json={}).status_code == 400   # déjà abandonné


def test_g9_sequence_d_un_autre_clip_renvoie_404(web):
    client, conn = web
    _clip(conn, blocks=1, validated=1)
    sq, tid, sid = _seq_take(conn)
    _clip(conn, "autre")
    assert client.get(f"/api/sequences/{sq}?clip=h1").status_code == 200
    assert client.get(f"/api/sequences/{sq}?clip=autre").status_code == 404
    assert client.get(f"/api/sequences/{sq}/derush?clip=autre").status_code == 404
    assert client.get(f"/api/sequences/{sq}/derush?clip=h1").status_code == 200


# S2, S3, G5, C3, C6 --------------------------------------------------------------------------

def test_s2_pas_de_ligne_d_accord_d_agent_en_mode_auto(web):
    client, conn = web
    _clip(conn)
    conn.execute("INSERT INTO agent_queue (key, command, reasons, fingerprint, status, created_at, updated_at) "
                 "VALUES ('h1','/prod h1','[]','fp','pending',?,?)", (TS, TS))
    conn.commit()
    ov = client.get("/api/overview").json()
    assert not [t for t in ov["todo"] if t["kind"] == "agent"] and ov["agents_pending"] == 0
    client.post("/api/conso/settings", json={"mode": "accord"})
    ov = client.get("/api/overview").json()
    assert [t for t in ov["todo"] if t["kind"] == "agent"] and ov["agents_pending"] == 1


def test_s3_libelle_de_depense_en_francais():
    assert production.ref_kind_label("canon_body") == "référence en pied"
    assert production.ref_kind_label("inconnu") == "inconnu"


def test_g5_cout_du_clip_compte_les_prises_accordees(web):
    client, conn = web
    _clip(conn, blocks=1, validated=1)
    sq, tid, sid = _seq_take(conn)
    conn.execute("UPDATE takes SET est_usd=4.32, funding='cash'")
    conn.commit()
    assert client.get("/api/clips/h1").json()["cost_usd"] == 4.32
    assert [c for c in client.get("/api/overview").json()["clips"] if c["slug"] == "h1"][0]["cost_usd"] == 4.32
    conn.execute("UPDATE takes SET status='failed'")
    conn.commit()
    assert client.get("/api/clips/h1").json()["cost_usd"] == 0


def test_c3_langue_de_whisper(monkeypatch):
    monkeypatch.delenv("RIOT_ANALYSE_LANG", raising=False)
    assert analyse.whisper_language() == "fr"
    assert analyse.whisper_language("en") == "en"
    assert analyse.whisper_language("auto") is None
    monkeypatch.setenv("RIOT_ANALYSE_LANG", "auto")
    assert analyse.whisper_language() is None


def test_c6_lien_de_notification(monkeypatch):
    monkeypatch.setattr(settings, "_load_dotenv", lambda path: None)   # le .env réel ne doit pas fausser le test
    monkeypatch.delenv("RIOT_REGIE_URL", raising=False)
    monkeypatch.setenv("RIOT_REGIE_PORT", "9123")
    settings.reset_caches()
    assert notify.regie_link("#/conso") == "http://localhost:9123/#/conso"
    monkeypatch.setenv("RIOT_REGIE_URL", "https://regie.exemple.net/")
    settings.reset_caches()
    assert notify.regie_link("#/conso") == "https://regie.exemple.net/#/conso"
    settings.reset_caches()
