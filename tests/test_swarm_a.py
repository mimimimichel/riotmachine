"""Agent A : fuites de dépense et jetons Claude (plafond du jour, prises, CLI, Google image, relances seules)."""

import json
import sys

import pytest

from riotmachine import agents, cli, db, prises, production, providers, settings, worker
from riotmachine.providers import _http

sys.path.insert(0, str(__import__("pathlib").Path(__file__).parent))
from test_r_h_tournage import _seq, clip  # noqa: E402,F401  (fixture du clip de tournage)
from test_worker import _clip, _fake_claude, _wait_done  # noqa: E402


def _queue(conn, key="k", est=None, status="approved", reasons=("raison",)):
    cur = conn.execute("INSERT INTO agent_queue (key, command, reasons, fingerprint, est_usd, status, created_at, updated_at) "
                       "VALUES (?,?,?,?,?,?,?,?)",
                       (key, f"/prod {key}", json.dumps(list(reasons)), "fp", est, status, db.now(), db.now()))
    return cur.lastrowid


# 1 et 2 : plafond du jour ------------------------------------------------------------

def test_day_cap_counts_approved_not_launched_and_unknown_cost(studio, monkeypatch, tmp_path):
    record = _fake_claude(tmp_path, monkeypatch)
    cli.main(["init"])
    conn = db.connect()
    agents.put(conn, "claude_day_cap_usd", 1.5)
    agents.put(conn, "claude_run_cap_usd", 1.0)
    # un passage tué, sans coût relevé : compte le plafond du passage
    conn.execute("INSERT INTO agent_runs (clip_slug, reason, started_at, ended_at, exit_code, command_kind) "
                 "VALUES ('x','r',?,?,-15,'/prod')", (db.now(), db.now()))
    assert agents.spent_today(conn) == 1.0
    qid = _queue(conn, "a", est=0.4)
    _queue(conn, "b", est=None)           # accordée non lancée : compte le plafond du passage
    assert agents.approved_not_launched(conn, exclude_id=qid) == 1.0
    assert agents.committed_today(conn) == 2.4
    # lancement refusé : la demande repasse en attente avec la raison lisible
    assert agents.launch_approved(conn) == []
    r = conn.execute("SELECT * FROM agent_queue WHERE id=?", (qid,)).fetchone()
    assert r["status"] == "pending" and "Plafond du jour" in r["reasons"] and "$" in r["reasons"]
    assert not record.exists()


def test_launch_within_cap_still_works(studio, monkeypatch, tmp_path):
    _fake_claude(tmp_path, monkeypatch)
    cli.main(["init"])
    conn = db.connect()
    _queue(conn, "ok", est=0.5)
    assert agents.launch_approved(conn) == ["ok"]
    _wait_done(conn)


# 3 : pas de relance après arrêt au plafond ---------------------------------------------

def test_no_relaunch_after_max_budget_stop(studio, monkeypatch, tmp_path):
    cli.main(["init"])
    conn = db.connect()
    log = tmp_path / "log.txt"
    log.write_text(json.dumps({"type": "result", "subtype": "error_max_budget_usd", "total_cost_usd": 1.0}) + "\n")
    conn.execute("INSERT INTO agent_runs (clip_slug, reason, fingerprint, log_path, started_at, ended_at, exit_code, cost_usd) "
                 "VALUES ('c','r','fp',?,?,?,1,1.0)", (str(log), db.now(), "2000-01-01T00:00:00Z"))
    assert agents._worth_asking(conn, "c", "fp", True) is False
    assert agents._worth_asking(conn, "c", "autre", True) is True    # la situation a changé : nouvelle demande


# 4 : modèle par défaut ------------------------------------------------------------------

def test_default_model_is_sonnet_and_env_overrides(studio, monkeypatch):
    monkeypatch.delenv("RIOT_CLAUDE_MODEL", raising=False)
    settings.reset_caches()
    cmd = agents.build_cmd("/prod x", 1.0)
    assert cmd[cmd.index("--model") + 1] == "claude-sonnet-5-5"
    assert "Agent" in cmd[cmd.index("--allowedTools") + 1]     # le skill /prod délègue par l'outil Agent
    monkeypatch.setenv("RIOT_CLAUDE_MODEL", "claude-opus-5-5")
    settings.reset_caches()
    cmd = agents.build_cmd("/prod x", 1.0)
    assert cmd[cmd.index("--model") + 1] == "claude-opus-5-5"
    settings.reset_caches()


# 5 : refus de modération -------------------------------------------------------------------

@pytest.mark.parametrize("msg,expected", [
    ("constraint violated", False), ("train failed", False), ("brain error", False), ("Internal error", False),
    ("Veo : Responsible AI practices", True), ("blocked by RAI filters", True), ("support code 15236754", True),
    ("refusée par la modération", True), ("Usage guidelines violation", True), ("video filtered", True),
    ("blocked for safety reasons", True)])
def test_is_refusal_precise(msg, expected):
    assert prises._is_refusal(msg) is expected


# 6 : relance d'une prise qui peut coûter -----------------------------------------------------

def _take(clip, status):
    _, sid = _seq(clip)
    r = prises.shoot(clip, sid, tournage_total(clip, sid))
    tid = r["take_ids"][0]
    clip.execute("UPDATE takes SET status=?, request_id=NULL, status_url=NULL WHERE id=?", (status, tid))
    return tid


def tournage_total(clip, sid):
    from riotmachine import tournage
    return tournage.sequence_view(clip, sid)["plan"]["total_usd"]


def test_relaunch_needs_accord_when_it_can_cost(clip):
    tid = _take(clip, "failed")
    est = clip.execute("SELECT est_usd FROM takes WHERE id=?", (tid,)).fetchone()[0]
    with pytest.raises(prises.ShootError, match="accorde"):
        prises.relaunch(clip, tid)
    with pytest.raises(prises.ShootError, match="accorde"):
        prises.relaunch(clip, tid, accepted_usd=est - 0.5)
    assert clip.execute("SELECT status FROM takes WHERE id=?", (tid,)).fetchone()[0] == "failed"
    assert prises.relaunch(clip, tid, accepted_usd=est)["ok"]
    assert clip.execute("SELECT status FROM takes WHERE id=?", (tid,)).fetchone()[0] == "queued"


def test_relaunch_blocked_is_free(clip):
    tid = _take(clip, "blocked")
    assert prises.relaunch(clip, tid)["ok"]


def test_relaunch_check_verifies_provider_first(clip, monkeypatch):
    tid = _take(clip, "check")
    clip.execute("UPDATE takes SET request_id='abc', status_url='https://x/s' WHERE id=?", (tid,))
    monkeypatch.setattr(providers, "status", lambda job: "IN_PROGRESS")
    r = prises.relaunch(clip, tid)               # aucun accord requis : rien n'est renvoyé
    assert r["resumed"] and clip.execute("SELECT status FROM takes WHERE id=?", (tid,)).fetchone()[0] == "running"
    # état injoignable : on retombe sur le nouvel envoi, qui exige l'accord
    clip.execute("UPDATE takes SET status='check' WHERE id=?", (tid,))
    monkeypatch.setattr(providers, "status", lambda job: (_ for _ in ()).throw(RuntimeError("réseau")))
    with pytest.raises(prises.ShootError):
        prises.relaunch(clip, tid)


# 7 : prise sans réponse -------------------------------------------------------------------------

def test_running_without_answer_becomes_check(clip, monkeypatch):
    tid = _take(clip, "running")
    clip.execute("UPDATE takes SET updated_at='2000-01-01T00:00:00Z' WHERE id=?", (tid,))
    called = []
    monkeypatch.setattr(providers, "status", lambda job: called.append(1) or "IN_PROGRESS")
    prises.poll_running(clip)
    t = clip.execute("SELECT status, error FROM takes WHERE id=?", (tid,)).fetchone()
    assert t["status"] == "check" and "30 minutes" in t["error"] and not called


# 9 : la CLI ne signe jamais michael ------------------------------------------------------------------

def test_cli_never_signs_as_michael(monkeypatch):
    class A:
        cmd, action = "decide", None
    monkeypatch.setenv("RIOT_ACTOR", "michael")
    assert cli.actor_for(A()) != "michael"
    monkeypatch.delenv("RIOT_ACTOR")
    assert cli.actor_for(A()) != "michael"
    monkeypatch.setenv("RIOT_ACTOR", "agent:test")
    assert cli.actor_for(A()) == "agent:test"


# 10 : aucune image chez Google ---------------------------------------------------------------------------

def test_vertex_image_always_refused(studio):
    from riotmachine.providers import vertex
    with pytest.raises(_http.ProviderError, match="réservés à la vidéo"):
        vertex.submit({"kind": "image", "endpoint": "x"}, {})
    for sim in (True, False):
        with pytest.raises(_http.ProviderError, match="réservés à la vidéo"):
            providers.submit({"provider": "vertex", "kind": "image", "label": "x"}, {}, kind="image")


# 11 : échecs passagers relancés sans agent --------------------------------------------------------------

def _failed_shot(conn, studio, tmp_path, note, step="draft", job_request=None):
    _clip(conn, studio, tmp_path)
    production.import_shots(conn, "reveil", {"blocks": [{"name": "B", "shots": [
        {"t_start": 0, "t_end": 3, "description": "plan", "characters": ["jj"]}]}]})
    sid = conn.execute("SELECT id FROM shots WHERE clip_slug='reveil'").fetchone()[0]
    conn.execute("UPDATE shots SET model_key='veo-31-fast-vertex', video_prompt='p' WHERE id=?", (sid,))
    db.update(conn, "shots", sid, {"status": "failed", "failed_step": step}, by="worker", reason="test")
    db.add_note(conn, sid, "machine", note)
    if job_request is not None:
        cur = conn.execute("INSERT INTO assets (shot_id, kind, version, status, created_at) VALUES (?,?,?,?,?)",
                           (sid, step, 1, "failed", db.now()))
        conn.execute("INSERT INTO jobs (target_table, target_id, endpoint, request_id, status, created_at, updated_at) "
                     "VALUES ('assets',?,?,?,'failed',?,?)", (cur.lastrowid, "e", job_request or None, db.now(), db.now()))
    return sid


def test_transient_launch_failure_retried_by_worker_max_twice(studio, tmp_path):
    cli.main(["init"])
    conn = db.connect()
    sid = _failed_shot(conn, studio, tmp_path, "Échec du lancement (draft_todo) : Connection timed out")
    assert worker.auto_retry_failed(conn) == 1
    assert conn.execute("SELECT status FROM shots WHERE id=?", (sid,)).fetchone()[0] == "draft_todo"
    for _ in range(3):
        db.update(conn, "shots", sid, {"status": "failed", "failed_step": "draft"}, by="worker", reason="test")
        worker.auto_retry_failed(conn)
    notes = conn.execute("SELECT COUNT(*) FROM shot_notes WHERE shot_id=? AND text LIKE 'Relance automatique%'", (sid,)).fetchone()[0]
    assert notes == 2 and conn.execute("SELECT status FROM shots WHERE id=?", (sid,)).fetchone()[0] == "failed"


def test_billed_or_non_transient_failure_stays_for_agent(studio, tmp_path):
    cli.main(["init"])
    conn = db.connect()
    sid = _failed_shot(conn, studio, tmp_path, "Échec Vidéo draft v1 : HTTP 503 unavailable", job_request="req-1")
    assert worker.auto_retry_failed(conn) == 0           # un job est parti chez le fournisseur : peut-être facturé
    conn.execute("DELETE FROM shot_notes")
    db.add_note(conn, sid, "machine", "Échec du lancement (draft_todo) : prompt refusé, image invalide")
    assert worker.auto_retry_failed(conn) == 0           # pas passager
    assert worker.is_transient_error("429 quota exceeded") and not worker.is_transient_error("constraint")
