"""Les agents Claude : partent seuls par défaut, sur accord si Michael le choisit (R-T1), coût mesuré sans plafond (R-T4)."""

import json
import os
import stat
import time

from riotmachine import agents, cli, db, production, settings, worker

RESULT = {"type": "result", "subtype": "success", "total_cost_usd": 0.42, "num_turns": 7,
          "usage": {"input_tokens": 1000, "cache_read_input_tokens": 500, "output_tokens": 300}}


def _fake_claude(tmp_path, monkeypatch, backoff="600"):
    fake = tmp_path / "claude"
    record = tmp_path / "appel.txt"
    fake.write_text(f"#!/bin/sh\necho \"$@\" > {record}\necho \"cle=${{ANTHROPIC_API_KEY:-absente}}\" >> {record}\n"
                    f"echo '{json.dumps(RESULT)}'\n")
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("RIOT_CLAUDE_BIN", str(fake))
    monkeypatch.setenv("RIOT_AGENTS_ENABLED", "1")
    monkeypatch.setenv("RIOT_AGENT_BACKOFF", backoff)
    settings.reset_caches()
    return record


def _wait_done(conn):
    for _ in range(50):
        agents.reap(conn)
        if not agents._running:
            return
        time.sleep(0.1)


def _clip(conn, studio, tmp_path, title="Réveil"):
    script = tmp_path / "s.md"
    script.write_text("un script", encoding="utf-8")
    production.create_clip(conn, title, song=studio["song"], script_file=script, characters=["jj"])


def test_r_t1_agent_waits_for_michael(studio, monkeypatch, tmp_path):
    """Mode « accord » : la demande attend Michael."""
    record = _fake_claude(tmp_path, monkeypatch)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ne-doit-pas-passer")
    cli.main(["init"])
    conn = db.connect()
    agents.put(conn, "agent_mode", "accord")
    _clip(conn, studio, tmp_path)

    # le worker dépose une demande, il ne lance rien
    assert worker.wake_agents(conn) == []
    assert not record.exists()
    req = agents.pending(conn)
    assert len(req) == 1 and req[0]["status"] == "pending" and req[0]["command"] == "/prod reveil"
    assert req[0]["reasons"]
    # dix tours de plus : toujours une seule demande, aucun lancement
    for _ in range(10):
        assert worker.wake_agents(conn) == []
    assert len(agents.pending(conn)) == 1

    db.set_actor("michael")
    agents.decide(conn, req[0]["id"], True)
    db.set_actor("worker")
    assert worker.wake_agents(conn) == ["reveil"]
    _wait_done(conn)
    content = record.read_text()
    assert "-p /prod reveil" in content and "--max-budget-usd" not in content
    assert "--output-format json" in content and "agents-permissions.json" in content
    assert "cle=absente" in content
    run = conn.execute("SELECT * FROM agent_runs ORDER BY id DESC LIMIT 1").fetchone()
    assert run["cost_usd"] == 0.42 and run["turns"] == 7 and run["tokens_in"] == 1500 and run["tokens_out"] == 300
    assert run["requested_by"] == "michael"

    # même situation après le passage : pas de nouvelle demande
    assert worker.wake_agents(conn) == []
    assert agents.pending(conn) == []
    # la situation change : nouvelle demande, estimée sur le passage mesuré
    conn.execute("UPDATE clips SET stage='decoupage_review' WHERE slug='reveil'")
    conn.execute("INSERT INTO reviews (clip_slug, gate, decision, comment, created_at) "
                 "VALUES ('reveil','decoupage','change','plus court',?)", (db.now(),))
    worker.wake_agents(conn)
    (r2,) = agents.pending(conn)
    assert r2["status"] == "pending" and r2["est_usd"] == 0.42
    os.environ.pop("ANTHROPIC_API_KEY", None)


def test_r_t1_refused_and_withdrawn(studio, monkeypatch, tmp_path):
    _fake_claude(tmp_path, monkeypatch)
    cli.main(["init"])
    conn = db.connect()
    agents.put(conn, "agent_mode", "accord")
    _clip(conn, studio, tmp_path)
    worker.wake_agents(conn)
    (r,) = agents.pending(conn)
    agents.decide(conn, r["id"], False)
    assert worker.wake_agents(conn) == []
    assert conn.execute("SELECT status FROM agent_queue WHERE id=?", (r["id"],)).fetchone()[0] == "refused"
    # le besoin disparaît : une demande en attente devient sans objet
    conn.execute("UPDATE clips SET stage='done' WHERE slug='reveil'")
    conn.execute("INSERT INTO agent_queue (key, command, reasons, fingerprint, status, created_at, updated_at) "
                 "VALUES ('reveil','/prod reveil','[]','x','pending',?,?)", (db.now(), db.now()))
    conn.execute("UPDATE clips SET stage='script' WHERE slug='reveil'")
    monkeypatch.setattr(production, "needs_agent", lambda c, s: {"reasons": [], "fingerprint": "z"})
    worker.wake_agents(conn)
    assert agents.pending(conn) == []


def test_r_t4_auto_is_default_and_pending_request_leaves_next_tick(studio, monkeypatch, tmp_path):
    record = _fake_claude(tmp_path, monkeypatch)
    cli.main(["init"])
    conn = db.connect()
    assert agents.get(conn, "agent_mode") == "auto"
    _clip(conn, studio, tmp_path)
    assert worker.wake_agents(conn) == ["reveil"]
    _wait_done(conn)
    assert "--max-budget-usd" not in record.read_text()
    assert agents.spent_today(conn) == 0.42
    # une demande restée en attente (ancien régime) part au tour suivant en mode auto
    conn.execute("INSERT INTO agent_queue (key, command, reasons, fingerprint, status, created_at, updated_at) "
                 "VALUES ('autre','/prod autre','[]','z','pending',?,?)", (db.now(), db.now()))
    assert agents.launch_approved(conn) == ["autre"]
    _wait_done(conn)
    # aucune limite en dollars : un coût mesuré énorme ne bloque rien
    conn.execute("UPDATE agent_runs SET cost_usd=500")
    conn.execute("UPDATE clips SET stage='decoupage_review' WHERE slug='reveil'")
    conn.execute("INSERT INTO reviews (clip_slug, gate, decision, comment, created_at) "
                 "VALUES ('reveil','decoupage','change','plus court',?)", (db.now(),))
    assert worker.wake_agents(conn) == ["reveil"]
    _wait_done(conn)


def test_same_fingerprint_after_success_does_not_restart(studio, monkeypatch, tmp_path):
    """Rien n'a bougé depuis le dernier passage réussi : pas de nouveau passage, même sans délai d'attente."""
    _fake_claude(tmp_path, monkeypatch, backoff="0")
    cli.main(["init"])
    conn = db.connect()
    _clip(conn, studio, tmp_path)
    assert worker.wake_agents(conn) == ["reveil"]
    _wait_done(conn)
    time.sleep(1.1)
    for _ in range(3):
        assert worker.wake_agents(conn) == []
    assert conn.execute("SELECT COUNT(*) FROM agent_runs").fetchone()[0] == 1
    idle = agents.overview(conn)["idle"]
    assert idle and idle[0]["key"] == "reveil" and "Rien n'a bougé" in idle[0]["text"]


def test_quota_failure_is_explained_and_not_looped(studio, monkeypatch, tmp_path):
    fake = tmp_path / "claude"
    fake.write_text("#!/bin/sh\necho 'API Error: 400 You have reached your specified API usage limits.'\nexit 1\n")
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("RIOT_CLAUDE_BIN", str(fake))
    monkeypatch.setenv("RIOT_AGENTS_ENABLED", "1")
    settings.reset_caches()
    cli.main(["init"])
    conn = db.connect()
    _clip(conn, studio, tmp_path)
    assert worker.wake_agents(conn) == ["reveil"]
    _wait_done(conn)
    run = agents.recent_runs(conn)[0]
    assert run["outcome"]["state"] == "failed" and "limite d'usage" in run["outcome"]["text"]
    assert agents.quota_blocked(conn)
    # autre clip à traiter : rien ne repart pendant la pause, la demande reste en file
    production.create_clip(conn, "Autre", song=studio["song"], script_text="Plan 1 — 0:00.0 → 0:04.0 — JJ chante",
                           characters=["jj"])
    for _ in range(3):
        assert worker.wake_agents(conn) == []
    assert conn.execute("SELECT COUNT(*) FROM agent_runs").fetchone()[0] == 1
    assert agents.overview(conn)["paused"]


def test_outcome_texts():
    base = {"ended_at": "2026-01-01T00:00:00Z", "log_path": None}
    assert agents.outcome({**base, "exit_code": 0})["text"] == "réussi"
    assert "redémarré" in agents.outcome({**base, "exit_code": -1})["text"]
    assert "délai maximal" in agents.outcome({**base, "exit_code": -15})["text"]
    assert agents.outcome({"ended_at": None, "exit_code": None})["state"] == "running"


def test_command_has_riot_on_path_no_budget_flag_and_full_allowlist(studio, monkeypatch):
    import sys
    from pathlib import Path
    settings.reset_caches()
    cmd = agents.build_cmd("/prod x")
    assert "--max-budget-usd" not in cmd
    allowed = cmd[cmd.index("--allowedTools") + 1]
    for need in ("Bash(riot *)", "Bash(ls *)", "Bash(ffprobe *)"):
        assert need in allowed
    assert "Bash(riot decide *)" in cmd[cmd.index("--disallowedTools") + 1]
    assert str(Path(sys.executable).parent) in agents._agent_env()["PATH"].split(":")
    perms = json.loads((settings.get_settings().repo_root / "config" / "agents-permissions.json").read_text())
    assert not any(r.startswith("Write(") for r in perms["permissions"]["allow"] + perms["permissions"]["deny"])


def test_r_t1_idle_means_no_agent(studio, monkeypatch, tmp_path):
    """Sans clip à traiter : aucun lancement, aucune demande."""
    record = _fake_claude(tmp_path, monkeypatch)
    cli.main(["init"])
    conn = db.connect()
    for _ in range(20):
        assert worker.wake_agents(conn) == []
    assert agents.pending(conn) == [] and not record.exists()


def test_waits_for_michael_script(studio, monkeypatch, tmp_path):
    """Timecodes manquants : pas de nouvelle demande tant que Michael ne modifie pas son script."""
    _fake_claude(tmp_path, monkeypatch, backoff="0")
    cli.main(["init"])
    conn = db.connect()
    agents.put(conn, "agent_mode", "accord")
    production.create_clip(conn, "Sans temps", song=studio["song"], script_text="Une idée, pas de timecodes",
                           characters=["jj"])
    worker.wake_agents(conn)
    (r,) = agents.pending(conn)
    agents.decide(conn, r["id"], True)
    assert worker.wake_agents(conn) == ["sans-temps"]
    _wait_done(conn)
    time.sleep(1.1)
    assert worker.wake_agents(conn) == []          # même avec un délai d'attente nul
    assert agents.pending(conn) == []
    production.update_script(conn, "sans-temps", "Plan 1 — 0:00.0 → 0:04.0 — JJ chante")
    worker.wake_agents(conn)
    assert len(agents.pending(conn)) == 1


def test_r_t4_settings_validated(studio):
    cli.main(["init"])
    conn = db.connect()
    import pytest
    with pytest.raises(ValueError):
        agents.put(conn, "agent_mode", "toujours")
    with pytest.raises(ValueError):
        agents.put(conn, "claude_day_cap_usd", 5)    # plus de plafond en dollars
    agents.put(conn, "agent_mode", "accord")
    assert agents.config(conn) == {"mode": "accord"}
