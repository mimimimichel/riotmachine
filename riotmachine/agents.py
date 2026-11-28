"""Les agents Claude sous le contrôle de Michael (R-T1, R-T4).

Quand un clip ou un personnage a besoin d'un agent, le worker dépose une
**demande** (`agent_queue`) avec ses raisons. Par défaut (mode « auto »), la
demande part au tour suivant : les agents tournent dans l'abonnement Max, sans
plafond en dollars. En mode « accord », Michael l'accorde dans la régie (page
Consommation).

Garde-fous : un plafond de relances en nombre, un délai maximal par passage, et
aucune relance tant que rien n'a bougé depuis le dernier passage réussi.
Chaque passage est lancé en sortie JSON : coût, tours et jetons sont relevés à
la fin et rangés dans `agent_runs`, pour information seulement.
"""

from __future__ import annotations

import json
import os
import re
import signal
import sqlite3
import sys
import subprocess
from pathlib import Path
from typing import Any

from . import db, notify
from .settings import get_settings

# Réglages modifiables depuis la régie, rangés dans settings_kv
DEFAULTS: dict[str, str] = {
    "agent_mode": "auto",            # auto (défaut, décision de Michael du 28/11) | accord
}

QUOTA_PAUSE_S = 1800   # pause après un passage arrêté par la limite d'usage
_QUOTA_RE = re.compile(r"usage limits?|regain access|credit balance|rate.?limit|quota|limit reached", re.I)

# passages en cours : id du passage -> processus
_running: dict[int, subprocess.Popen] = {}
_claude_missing = False


# --- réglages -------------------------------------------------------------------

def get(conn: sqlite3.Connection, key: str) -> str:
    r = conn.execute("SELECT value FROM settings_kv WHERE key=?", (key,)).fetchone()
    return r["value"] if r else DEFAULTS[key]


def put(conn: sqlite3.Connection, key: str, value: Any, by: str | None = None) -> None:
    if key not in DEFAULTS:
        raise ValueError(f"Réglage inconnu : {key}")
    value = str(value).strip()
    if key == "agent_mode" and value not in ("accord", "auto"):
        raise ValueError("Mode : « accord » ou « auto »")
    old = get(conn, key)
    conn.execute("INSERT INTO settings_kv (key, value, updated_at) VALUES (?,?,?) "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                 (key, value, db.now()))
    conn.execute("INSERT INTO changes (table_name, row_id, field, old, new, author, reason, created_at) "
                 "VALUES ('settings_kv', ?, 'value', ?, ?, ?, NULL, ?)", (key, old, value, by or db.actor(), db.now()))


def config(conn: sqlite3.Connection) -> dict:
    return {"mode": get(conn, "agent_mode")}


# --- mesures ----------------------------------------------------------------------

def _today() -> str:
    return db.now()[:10]


def spent_today(conn: sqlite3.Connection) -> float:
    """Coût mesuré aujourd'hui, pour information (équivalent API, rien n'est facturé)."""
    r = conn.execute("SELECT COALESCE(SUM(cost_usd),0) FROM agent_runs WHERE substr(started_at,1,10)=?",
                     (_today(),)).fetchone()
    return float(r[0] or 0)


def command_kind(command: str) -> str:
    return command.split()[0] if command else "?"


def estimate(conn: sqlite3.Connection, command: str) -> float | None:
    """Coût moyen des cinq derniers passages mesurés de la même commande."""
    rs = conn.execute("SELECT cost_usd FROM agent_runs WHERE command_kind=? AND cost_usd IS NOT NULL "
                      "ORDER BY id DESC LIMIT 5", (command_kind(command),)).fetchall()
    if not rs:
        return None
    return round(sum(r[0] for r in rs) / len(rs), 2)


def usage(conn: sqlite3.Connection, days: int = 14) -> list[dict]:
    """Consommation par jour et par commande (R-T4, `riot usage`)."""
    return db.rows(conn.execute(
        "SELECT substr(started_at,1,10) AS day, command_kind AS command, COUNT(*) AS runs, "
        "ROUND(SUM(cost_usd),2) AS cost_usd, SUM(COALESCE(turns,0)) AS turns, "
        "SUM(COALESCE(tokens_in,0)) AS tokens_in, SUM(COALESCE(tokens_out,0)) AS tokens_out "
        "FROM agent_runs WHERE started_at >= date('now', ?) GROUP BY day, command_kind ORDER BY day DESC, command_kind",
        (f"-{int(days)} days",)).fetchall())


# --- demandes ---------------------------------------------------------------------

def _last_runs(conn: sqlite3.Connection, key: str, n: int) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM agent_runs WHERE clip_slug=? ORDER BY id DESC LIMIT ?", (key, n)).fetchall()


def running_for(conn: sqlite3.Connection, key: str) -> bool:
    return bool(conn.execute("SELECT 1 FROM agent_runs WHERE clip_slug=? AND ended_at IS NULL", (key,)).fetchone())


def last_success_fingerprint(conn: sqlite3.Connection, key: str) -> str | None:
    r = conn.execute("SELECT fingerprint FROM agent_runs WHERE clip_slug=? AND exit_code=0 ORDER BY id DESC LIMIT 1",
                     (key,)).fetchone()
    return r["fingerprint"] if r else None


def _worth_asking(conn: sqlite3.Connection, key: str, fingerprint: str, retry: bool) -> bool:
    """Même règle que l'ancien réveil : pas de nouvelle demande pour une situation
    que l'agent vient de traiter sans la faire avancer (au plus N relances, après un délai)."""
    s = get_settings()
    if running_for(conn, key):
        return False
    if last_success_fingerprint(conn, key) == fingerprint:
        return False   # rien n'a bougé depuis le dernier passage réussi
    last = _last_runs(conn, key, s.agent_max_retries + 1)
    # Échecs à la suite (quelle que soit l'empreinte) : délai qui double à chaque échec, puis arrêt
    # après agent_max_retries + 1 échecs ; seul « Relancer » (Michael) repart alors (anti-boucle).
    fails = 0
    for r in last:
        if r["ended_at"] is None or r["exit_code"] == 0:
            break
        fails += 1
    if fails:
        if fails > s.agent_max_retries:
            return False
        return db.age_seconds(last[0]["ended_at"]) > s.agent_backoff_s * (2 ** (fails - 1))
    if not last or last[0]["fingerprint"] != fingerprint:
        return True
    if last[0]["ended_at"] is None or not retry:
        return False
    if len(last) > s.agent_max_retries and all(r["fingerprint"] == fingerprint for r in last):
        return False
    return db.age_seconds(last[0]["ended_at"]) > s.agent_backoff_s


def request(conn: sqlite3.Connection, key: str, command: str, reasons: list[str], fingerprint: str,
            retry: bool = True) -> dict | None:
    """Dépose (ou met à jour) la demande d'agent pour `key`. Retourne la demande, ou None."""
    pending = db.row(conn.execute("SELECT * FROM agent_queue WHERE key=? AND status IN ('pending','approved')",
                                  (key,)).fetchone())
    if pending:
        if pending["fingerprint"] != fingerprint:
            conn.execute("UPDATE agent_queue SET reasons=?, fingerprint=?, updated_at=? WHERE id=?",
                         (json.dumps(reasons, ensure_ascii=False), fingerprint, db.now(), pending["id"]))
        return pending
    if not _worth_asking(conn, key, fingerprint, retry):
        return None
    est = estimate(conn, command)
    # Claude tourne dans l'abonnement Max : aucun plafond en dollars (Michael, 28/11/2026)
    auto = get(conn, "agent_mode") == "auto"
    cur = conn.execute(
        "INSERT INTO agent_queue (key, command, reasons, fingerprint, est_usd, status, decided_by, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        (key, command, json.dumps(reasons, ensure_ascii=False), fingerprint, est,
         "approved" if auto else "pending", "code:auto" if auto else None, db.now(), db.now()))
    if not auto:
        notify.send_once(conn, f"agent-ask:{key}:{fingerprint}",
                         f"🤖 Un agent attend ton accord ({command}) :\n• " + "\n• ".join(reasons[:4])
                         + "\n" + notify.regie_link("#/conso"))
    return db.row(conn.execute("SELECT * FROM agent_queue WHERE id=?", (cur.lastrowid,)).fetchone())


def withdraw(conn: sqlite3.Connection, key: str) -> None:
    """La situation s'est réglée sans agent : la demande en attente devient sans objet."""
    conn.execute("UPDATE agent_queue SET status='obsolete', updated_at=? WHERE key=? AND status='pending'",
                 (db.now(), key))


def pending(conn: sqlite3.Connection) -> list[dict]:
    out = db.rows(conn.execute("SELECT * FROM agent_queue WHERE status IN ('pending','approved') ORDER BY id").fetchall())
    for r in out:
        r["reasons"] = json.loads(r["reasons"] or "[]")
    return out


def decide(conn: sqlite3.Connection, request_id: int, approve: bool, by: str | None = None) -> dict:
    r = db.row(conn.execute("SELECT * FROM agent_queue WHERE id=?", (request_id,)).fetchone())
    if not r or r["status"] != "pending":
        raise ValueError("Cette demande n'attend plus de décision.")
    conn.execute("UPDATE agent_queue SET status=?, decided_by=?, updated_at=? WHERE id=?",
                 ("approved" if approve else "refused", by or db.actor(), db.now(), request_id))
    return {**r, "status": "approved" if approve else "refused"}


# --- lancement et relevé ------------------------------------------------------------

def _agent_env() -> dict[str, str]:
    env = dict(os.environ)
    # Une clé API héritée ferait payer l'API à notre insu ; le lanceur (RIOT_CLAUDE_BIN) décide.
    env.pop("ANTHROPIC_API_KEY", None)
    # la commande `riot` vit dans le dossier bin du venv de ce processus : l'agent doit la trouver
    bindir = str(Path(sys.executable).parent)
    parts = env["PATH"].split(os.pathsep) if env.get("PATH") else []
    if bindir not in parts:
        env["PATH"] = os.pathsep.join([bindir] + parts)
    return env


DEFAULT_MODEL = "claude-sonnet-5-5"   # orchestrateur /prod : Sonnet par défaut, RIOT_CLAUDE_MODEL surcharge.
# Les sous-agents (.claude/agents/*.md) gardent leur propre modèle. Agent et Task restent permis :
# le skill /prod délègue au script-doctor, au décorateur, etc. par l'outil Agent.


# Les « allow » du fichier --settings sont ignorés quand le dossier n'est pas « de confiance » :
# tout ce que l'agent doit pouvoir lancer passe donc aussi par --allowedTools.
# Interdits volontaires (riot decide, validations, gen draft/final/lipsync, --force, rm, sqlite3) : fichier de permissions.
ALLOWED_TOOLS = ("Bash(riot *),Bash(ffmpeg *),Bash(ffprobe *),Bash(ls *),Bash(cat *),Bash(head *),Bash(tail *),"
                 "Bash(wc *),Bash(jq *),Bash(pwd),Bash(date *),Bash(echo *),Bash(mkdir *),"
                 "Read,Write,Edit,Glob,Grep,Agent,Task")


def build_cmd(command: str) -> list[str]:
    s = get_settings()
    cmd = [s.claude_bin, "-p", command,
           "--permission-mode", "acceptEdits",
           "--allowedTools", ALLOWED_TOOLS,
           "--output-format", "json"]
    perms = s.repo_root / "config" / "agents-permissions.json"
    if perms.is_file():
        cmd += ["--settings", str(perms)]
        try:   # les interdits passent aussi en ligne de commande, au cas où le fichier serait ignoré
            deny = json.loads(perms.read_text(encoding="utf-8")).get("permissions", {}).get("deny", [])
        except (OSError, json.JSONDecodeError):
            deny = []
        if deny:
            cmd += ["--disallowedTools", ",".join(deny)]
    cmd += ["--model", s.claude_model or DEFAULT_MODEL]
    return cmd


def quota_blocked(conn: sqlite3.Connection) -> str | None:
    """Raison en clair si le dernier passage a buté sur la limite d'usage : pas de relance toutes les 30 s."""
    r = conn.execute("SELECT * FROM agent_runs WHERE ended_at IS NOT NULL ORDER BY id DESC LIMIT 1").fetchone()
    if not r or r["exit_code"] in (0, None) or db.age_seconds(r["ended_at"]) > QUOTA_PAUSE_S:
        return None
    if _log_hits_quota(r["log_path"]):
        return "La limite d'usage de l'abonnement est atteinte : nouvel essai dans quelques minutes."
    return None


def launch_approved(conn: sqlite3.Connection) -> list[str]:
    global _claude_missing
    if not get_settings().agents_enabled:
        return []
    launched = []
    if get(conn, "agent_mode") == "auto":
        # les demandes restées en attente sous l'ancien régime partent aussi
        conn.execute("UPDATE agent_queue SET status='approved', decided_by='code:auto', updated_at=? WHERE status='pending'", (db.now(),))
    if quota_blocked(conn):
        return []
    for r in db.rows(conn.execute("SELECT * FROM agent_queue WHERE status='approved' ORDER BY id").fetchall()):
        if running_for(conn, r["key"]):
            continue
        run_id = _launch(conn, r)
        if run_id is None:
            if _claude_missing:
                break
            continue
        conn.execute("UPDATE agent_queue SET status='launched', run_id=?, updated_at=? WHERE id=?",
                     (run_id, db.now(), r["id"]))
        launched.append(r["key"])
    return launched


def _launch(conn: sqlite3.Connection, req: dict) -> int | None:
    global _claude_missing
    s = get_settings()
    log_path = s.logs_dir / f"agent-{req['key'].replace(':', '-')}-{db.now().replace(':', '')}.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = build_cmd(req["command"])
    log = log_path.open("w", encoding="utf-8")
    log.write(f"# {' '.join(cmd)}\n# raisons : {req['reasons']}\n\n")
    log.flush()
    try:
        proc = subprocess.Popen(cmd, cwd=s.repo_root, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                env=_agent_env(), start_new_session=True)
    except FileNotFoundError:
        notify.send_once(conn, "claude-missing", "⚠️ Claude Code introuvable : installe-le et connecte-toi (claude puis /login).")
        log.close()
        _claude_missing = True
        return None
    reasons = req["reasons"] if isinstance(req["reasons"], str) else json.dumps(req["reasons"], ensure_ascii=False)
    cur = conn.execute(
        "INSERT INTO agent_runs (clip_slug, reason, fingerprint, pid, log_path, started_at, command_kind, est_usd, requested_by) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        (req["key"], "; ".join(json.loads(reasons)), req["fingerprint"], proc.pid, str(log_path), db.now(),
         command_kind(req["command"]), req.get("est_usd"), req.get("decided_by")))
    _running[cur.lastrowid] = proc
    return cur.lastrowid


def parse_result(log_path: str | Path) -> dict:
    """Relève coût, tours et jetons dans la sortie JSON de `claude -p`."""
    if not log_path:
        return {}
    try:
        text = Path(log_path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    for line in reversed(text.splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            continue
        if d.get("type") != "result":
            continue
        u = d.get("usage") or {}
        return {"cost_usd": d.get("total_cost_usd"), "turns": d.get("num_turns"),
                "tokens_in": (u.get("input_tokens") or 0) + (u.get("cache_read_input_tokens") or 0)
                + (u.get("cache_creation_input_tokens") or 0),
                "tokens_out": u.get("output_tokens"), "subtype": d.get("subtype")}
    return {}


def _log_text(log_path) -> str:
    try:
        return Path(log_path).read_text(encoding="utf-8", errors="replace") if log_path else ""
    except OSError:
        return ""


def _log_body(log_path) -> str:
    """Le journal sans son en-tête de commande ni les avertissements de permissions."""
    lines = [l for l in _log_text(log_path).splitlines()
             if l.strip() and not l.startswith("#") and not l.startswith("Ignoring ")
             and not l.startswith("Permission deny rule") and not l.startswith("⚠")]
    return "\n".join(lines)


def _log_hits_quota(log_path) -> bool:
    return bool(_QUOTA_RE.search(_log_body(log_path)))


def outcome(run: dict) -> dict:
    """Issue d'un passage en clair : {"state": running|done|failed, "text": ...}."""
    code = run.get("exit_code")
    if not run.get("ended_at"):
        return {"state": "running", "text": "en cours"}
    if code == 0:
        return {"state": "done", "text": "réussi"}
    if code == -1:
        return {"state": "failed", "text": "interrompu : le worker a redémarré pendant le passage"}
    if code == -15:
        return {"state": "failed", "text": "arrêté : le passage a dépassé le délai maximal"}
    body = _log_body(run.get("log_path"))
    if _QUOTA_RE.search(body):
        return {"state": "failed", "text": "échoué : la limite d'usage de l'abonnement était atteinte, nouvel essai plus tard"}
    if "not found" in body.lower() or "no such file" in body.lower():
        return {"state": "failed", "text": "échoué : une commande ou un fichier est introuvable"}
    last = body.splitlines()[-1][:160] if body else ""
    return {"state": "failed", "text": "échoué" + (f" : {last}" if last else " : le lancement de l'agent a échoué")}


def reap(conn: sqlite3.Connection) -> None:
    s = get_settings()
    for run_id, proc in list(_running.items()):
        code = proc.poll()
        run = conn.execute("SELECT * FROM agent_runs WHERE id=?", (run_id,)).fetchone()
        if code is None:
            if db.age_seconds(run["started_at"]) > s.agent_timeout_s:
                _kill_group(proc.pid)
                conn.execute("UPDATE agent_runs SET ended_at=?, exit_code=? WHERE id=?", (db.now(), -15, run_id))
                _running.pop(run_id, None)
                notify.send_once(conn, f"agent-timeout:{run_id}",
                                 f"⚠️ L'agent sur <b>{_title(conn, run['clip_slug'])}</b> a été arrêté : délai maximal dépassé.")
            continue
        _running.pop(run_id, None)
        m = parse_result(run["log_path"])
        conn.execute("UPDATE agent_runs SET ended_at=?, exit_code=?, cost_usd=?, turns=?, tokens_in=?, tokens_out=? WHERE id=?",
                     (db.now(), code, m.get("cost_usd"), m.get("turns"), m.get("tokens_in"), m.get("tokens_out"), run_id))
        if code != 0:
            why = outcome({"exit_code": code, "ended_at": db.now(), "log_path": run["log_path"]})["text"]
            notify.send_once(conn, f"agent-fail:{run_id}",
                             f"⚠️ L'agent a échoué sur <b>{_title(conn, run['clip_slug'])}</b> ({why}). Journal : {run['log_path']}")


def _kill_group(pid: int | None) -> None:
    if not pid:
        return
    try:   # le numéro a pu être réattribué depuis : on n'arrête qu'un processus qui est bien un passage d'agent
        if b"--allowedTools" not in Path(f"/proc/{pid}/cmdline").read_bytes():
            return
        os.killpg(pid, signal.SIGTERM)   # le passage a sa propre session : le lanceur et claude s'arrêtent ensemble
    except OSError:
        pass


def mark_stale(conn: sqlite3.Connection) -> None:
    """Au démarrage du worker : les passages d'une session précédente ne sont plus suivis.
    Un passage encore vivant est arrêté (sinon une relance le doublerait) et noté « interrompu » (code -1)."""
    for r in conn.execute("SELECT id, pid, log_path FROM agent_runs WHERE ended_at IS NULL").fetchall():
        _kill_group(r["pid"])
        m = parse_result(r["log_path"])
        conn.execute("UPDATE agent_runs SET ended_at=?, exit_code=-1, cost_usd=COALESCE(cost_usd, ?) WHERE id=?",
                     (db.now(), m.get("cost_usd"), r["id"]))


def _title(conn: sqlite3.Connection, key: str | None) -> str:
    """Nom lisible : titre du clip, ou « casting de <personnage> »."""
    key = key or ""
    if key.startswith("personnage:"):
        return "casting de " + key.split(":", 1)[1]
    r = conn.execute("SELECT title FROM clips WHERE slug=?", (key,)).fetchone()
    return r["title"] if r else key


def recent_runs(conn: sqlite3.Connection, limit: int = 30) -> list[dict]:
    out = db.rows(conn.execute(
        "SELECT id, clip_slug AS key, reason, command_kind AS command, started_at, ended_at, exit_code, log_path, "
        "cost_usd, est_usd, turns, tokens_in, tokens_out, requested_by FROM agent_runs ORDER BY id DESC LIMIT ?",
        (limit,)).fetchall())
    for r in out:
        r["title"] = _title(conn, r["key"])
        r["outcome"] = outcome(r)
        r["seconds"] = _seconds(r["started_at"], r["ended_at"])
        r.pop("log_path", None)
    return out


def _seconds(a: str | None, b: str | None) -> int | None:
    if not a or not b:
        return None
    from datetime import datetime
    f = "%Y-%m-%dT%H:%M:%SZ"
    try:
        return max(0, int((datetime.strptime(b, f) - datetime.strptime(a, f)).total_seconds()))
    except ValueError:
        return None


def idle_clips(conn: sqlite3.Connection) -> list[dict]:
    """Clips dont le besoin n'a pas changé depuis le dernier passage réussi : l'agent ne repart pas."""
    from . import production
    out = []
    if not get_settings().agents_enabled:
        return out
    for c in conn.execute("SELECT slug, title FROM clips WHERE stage!='done' ORDER BY updated_at").fetchall():
        try:
            need = production.needs_agent(conn, c["slug"])
        except Exception:
            continue
        if need["reasons"] and last_success_fingerprint(conn, c["slug"]) == need["fingerprint"] \
                and not conn.execute("SELECT 1 FROM agent_queue WHERE key=? AND status IN ('pending','approved')",
                                     (c["slug"],)).fetchone():
            out.append({"key": c["slug"], "title": c["title"], "text": "Rien n'a bougé depuis le dernier passage"})
    return out


def overview(conn: sqlite3.Connection) -> dict:
    pend = pending(conn)
    for r in pend:
        r["title"] = _title(conn, r["key"])
    return {**config(conn), "spent_today_usd": round(spent_today(conn), 2), "pending": pend,
            "running": [_title(conn, r["clip_slug"]) for r in conn.execute("SELECT clip_slug FROM agent_runs WHERE ended_at IS NULL")],
            "usage": usage(conn), "runs": recent_runs(conn), "idle": idle_clips(conn),
            "paused": quota_blocked(conn)}
