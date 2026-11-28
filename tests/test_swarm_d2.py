"""Agent D2 : textes visibles de la régie propres (sources statiques)."""

import re
from pathlib import Path

STATIC = Path(__file__).resolve().parent.parent / "riotmachine" / "regie" / "static"
TIRET = "—"


def _v3_sans_budget() -> str:
    """v3.js sans la vue Budget/Conso en tête (réécrite par un autre agent)."""
    src = (STATIC / "v3.js").read_text(encoding="utf-8")
    i = src.index("/* ---------- Tournage par séquence")
    return src[i:]


def _sources() -> dict[str, str]:
    return {"v3.js": _v3_sans_budget(), "app.js": (STATIC / "app.js").read_text(encoding="utf-8"),
            "index.html": (STATIC / "index.html").read_text(encoding="utf-8")}


def test_aucun_tiret_cadratin():
    for nom, src in _sources().items():
        assert TIRET not in src, nom
    assert TIRET not in (STATIC / "app.css").read_text(encoding="utf-8")


def test_aucun_plafond_lie_a_claude():
    for nom, src in _sources().items():
        for n, ligne in enumerate(src.splitlines(), 1):
            if re.search(r"plafond", ligne, re.I):
                assert not re.search(r"claude|agent", ligne, re.I), f"{nom}:{n}"


def test_pas_d_accord_pour_un_agent_claude():
    for nom, src in _sources().items():
        assert "data-agent=" not in src, nom
        assert "Pas maintenant" not in src, nom
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    # la ligne « passage d'agent à accorder » de la liste À faire et de Décisions est écartée
    assert 'x.kind !== "agent"' in app


def test_un_seul_format_des_montants():
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    assert 'const money = (n) => `${(n || 0).toFixed(2).replace(".", ",")} $`;' in app
    v3 = _v3_sans_budget()
    assert not re.search(r"toFixed\(2\)\.replace\(\"\.\", \",\"\)\}? ?\$", v3)
    assert "function usd(n) { return money(n); }" in v3


def test_libelles_de_depense_sans_identifiant_technique():
    app = (STATIC / "app.js").read_text(encoding="utf-8")
    assert "humanLabel(r.label)" in app
    assert 'plural(n.free, "aperçu gratuit", "aperçus gratuits")' in app
    assert "Morning, low warm" not in _v3_sans_budget()
