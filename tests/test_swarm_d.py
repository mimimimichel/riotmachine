"""Agent D : routes de tournage v3 (relance, montage, proposition de découpage) et libellés de l'écran."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from riotmachine import cli, montage, prises, tournage
# la régie s'importe dans les tests seulement : son import met production.BACKGROUND à True pour toute la suite
STATIC = Path(__file__).resolve().parent.parent / "riotmachine" / "regie" / "static"


@pytest.fixture
def client(studio):
    cli.main(["init"])
    from riotmachine import production
    from riotmachine.regie import app as regie_app
    production.BACKGROUND = False
    return TestClient(regie_app.app)


def test_relaunch_corps_facultatif(client, monkeypatch):
    monkeypatch.setattr(prises, "relaunch", lambda conn, take_id, **kw: {"ok": True})
    assert client.post("/api/takes/1/relaunch", json={}).status_code == 200
    assert client.post("/api/takes/1/relaunch").status_code == 200


def test_relaunch_transmet_le_montant_si_accepte(client, monkeypatch):
    seen = {}

    def fake(conn, take_id, accepted_usd=None):
        seen["usd"] = accepted_usd
        return {"ok": True}
    monkeypatch.setattr(prises, "relaunch", fake)
    assert client.post("/api/takes/1/relaunch", json={"accepted_usd": 1.92}).status_code == 200
    assert seen["usd"] == 1.92


def test_montage_erreur_en_400(client, monkeypatch):
    def boom(slug, block_nums=None):
        raise RuntimeError("ffmpeg absent")
    monkeypatch.setattr(montage, "start", boom)
    r = client.post("/api/clips/x/montage")
    assert r.status_code == 400 and "ffmpeg absent" in r.json()["detail"]


def test_proposition_501_si_absente(client, monkeypatch):
    monkeypatch.delattr(tournage, "propose_sequences", raising=False)
    monkeypatch.delattr(tournage, "apply_sequence_proposal", raising=False)
    assert client.post("/api/clips/x/sequences/propose").status_code == 501
    assert client.get("/api/clips/x/sequences/propose").status_code == 501
    assert client.post("/api/clips/x/sequences/apply-proposal", json={}).status_code == 501


def test_proposition_appelle_le_module_metier(client, monkeypatch):
    monkeypatch.setattr(tournage, "propose_sequences", lambda conn, slug: {"sequences": [{"name": "Cour"}]}, raising=False)
    monkeypatch.setattr(tournage, "apply_sequence_proposal", lambda conn, slug, body: {"ok": True, "n": len(body["sequences"])}, raising=False)
    assert client.get("/api/clips/x/sequences/propose").json()["sequences"][0]["name"] == "Cour"
    assert client.post("/api/clips/x/sequences/apply-proposal", json={"sequences": [{}]}).json() == {"ok": True, "n": 1}


def test_jargon_retire_de_la_vue():
    js = (STATIC / "v3.js").read_text().split("/* ---------- Tournage par séquence")[1]
    for banned in ("Prompt assemblé", "Profil :", "mots pièges", "non testée", "Références envoyées", "offre recommandée", "multi-plans", "—"):
        assert banned not in js, banned
    assert "Détails techniques" in js
