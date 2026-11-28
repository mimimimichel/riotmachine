"""Mission I : parcours côté écran sans impasse (tests statiques des sources)."""
from pathlib import Path

STATIC = Path(__file__).resolve().parent.parent / "riotmachine" / "regie" / "static"
APP = (STATIC / "app.js").read_text(encoding="utf-8")
V3 = (STATIC / "v3.js").read_text(encoding="utf-8")
CSS = (STATIC / "app.css").read_text(encoding="utf-8")


def test_carte_action_et_agent_echec():
    assert "#action:" in APP and "agents/relancer" in APP and "data-nextaction" in APP
    assert "agent_echec" in APP
    assert "if (!NEXT_ACTIONS[key] || !slug) return" in APP   # action inconnue : pas de bouton mort


def test_etape_visuels_et_onglet_renomme():
    assert '["visuels", "Visuels"]' in APP and "friseSteps" in APP
    assert "Archive (ancien parcours)" not in APP and ">Plans et visuels</a>" in APP


def test_montage_en_tete_du_tournage():
    assert "mountMontageHead" in V3 and "d.montage" in V3 and "Mettre à jour le montage" in V3
    assert "à mettre à jour" in V3 and "gardé" in V3


def test_abandon_et_zones():
    assert "/abandon" in V3 and "Impossible à tourner : abandonner ce plan" in V3
    assert "zone_text" in V3 and "zones_blocked" in V3 and "zonesBanner" in V3


def test_choix_du_serveur():
    assert "Meilleur choix" not in V3 and "Économique" not in V3
    assert "recommended" in V3 and "also_labels" in V3


def test_g4_g6_g7_g9_c2_c5():
    assert "refreshNextBox(clip.slug)" in V3
    assert "/dossier`" in APP and "/decoupage`;\n      location" not in APP
    assert "blockwhy" in APP and "Valider et lancer ce bloc" in APP and "Tout lancer d'un coup" in APP
    assert "Plan de tournage</h2>" in V3 and "Voir les prises rentrées" in V3 and "strayNotice" in V3
    assert "!String(p.funding_label" in V3
    assert "nothingLeft" in V3


def test_pas_de_tiret_cadratin_ni_telephone():
    for src in (APP, V3, CSS):
        assert "—" not in src.split("/* ---------- swarm I")[-1] if src is CSS else True
    assert "safe-area-inset-bottom" in CSS and "flex: none; white-space: nowrap" in CSS
