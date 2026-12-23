"""Consignes des agents : `riot clip brief` (contexte compact) et cohérence des consignes avec la CLI."""

import json
import re
from pathlib import Path

from riotmachine import cli, db

REPO = Path(__file__).resolve().parent.parent


def _setup(studio):
    cli.main(["init"])
    conn = db.connect()
    conn.execute("INSERT INTO clips (slug, title, dir, stage, bpm, aspect_ratio, brief_ready, da, created_at, updated_at) "
                 "VALUES ('bc', 'Brief', 'clips/bc', 'production', 120, '16:9', 1, 'Lumière froide, 35mm', "
                 "'2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')")
    conn.execute("INSERT INTO blocks (clip_slug, num, name, validated, refs_checked) VALUES ('bc', 1, 'Intro', 1, 1)")
    bid = conn.execute("SELECT id FROM blocks WHERE clip_slug='bc'").fetchone()[0]
    for num, status in ((1, "image_todo"), (2, "image_review"), (3, "prompt_todo")):
        conn.execute("INSERT INTO shots (clip_slug, block_id, num, t_start, t_end, status, description, updated_at) VALUES ('bc', ?, ?, ?, ?, ?, 'plan', '2026-01-01T00:00:00Z')",
                     (bid, num, num, num + 1, status))
    conn.commit()
    return conn


def test_clip_brief_ne_liste_que_les_plans_qui_attendent_un_agent(studio, capsys):
    conn = _setup(studio)
    ids = {r["num"]: r["id"] for r in conn.execute("SELECT id, num FROM shots WHERE clip_slug='bc'")}
    db.add_note(conn, ids[1], "michael", "Plus de lumière sur le visage")
    capsys.readouterr()
    cli.main(["clip", "brief", "bc"])
    txt = capsys.readouterr().out
    assert "Lumière froide, 35mm" in txt and "Casting" in txt
    assert f"id {ids[1]} | plan 1 | image_todo" in txt and "le storyboard" in txt
    assert "Plus de lumière sur le visage" in txt
    assert f"id {ids[3]} | plan 3 | prompt_todo" in txt
    assert f"id {ids[2]} " not in txt            # image_review : attend Michael
    assert len(txt) < 2000                       # compact, pas un JSON


def test_clip_brief_sans_plan_a_traiter(studio, capsys):
    conn = _setup(studio)
    conn.execute("UPDATE shots SET status='image_review' WHERE clip_slug='bc'")
    conn.commit()
    capsys.readouterr()
    cli.main(["clip", "brief", "bc"])
    assert "Aucun plan n'attend un agent" in capsys.readouterr().out


def test_consignes_sobres_et_a_jour():
    assert len((REPO / "CLAUDE.md").read_bytes()) <= 4096
    assert len((REPO / ".claude/agents/script-doctor.md").read_bytes()) < 7000
    assert (REPO / "docs/script-doctor-reference.md").is_file()
    prod = (REPO / ".claude/skills/prod/SKILL.md").read_text(encoding="utf-8")
    assert "riot clip brief" in prod and "riot clip show $ARGUMENTS" not in prod
    assert "riot route <id> --apply" in (REPO / ".claude/agents/routeur.md").read_text(encoding="utf-8")


def test_les_consignes_ne_demandent_pas_de_commande_interdite():
    deny = json.loads((REPO / "config/agents-permissions.json").read_text())["permissions"]["deny"]
    denied = [d[len("Bash("):-1].split("*")[0].strip() for d in deny if d.startswith("Bash(riot") and "--" not in d]
    texts = [p.read_text(encoding="utf-8") for p in (REPO / ".claude/agents").glob("*.md")]
    texts.append((REPO / ".claude/skills/prod/SKILL.md").read_text(encoding="utf-8"))
    for t in texts:
        for line in t.splitlines():
            if re.search(r"jamais|ne lance|ne lance pas|réservé", line, re.I):
                continue   # citées pour dire de ne PAS les lancer
            for cmd in re.findall(r"`(riot [a-z]+(?: [a-z-]+)?)", line):
                assert not any(cmd.startswith(d) for d in denied if d), cmd
