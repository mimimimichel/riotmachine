"""Mission G : coupes d'une prise multi-plans (R-H14), abandon d'un plan (R-H25), champs anglais (fr_fields)."""

import subprocess

import pytest

from riotmachine import catalogue as cat
from riotmachine import cli, db, derush, prises, production, tournage

FPS = 25


@pytest.fixture
def clip(studio, monkeypatch):
    cli.main(["init"])
    conn = db.connect()
    production.sync_character_files(conn)
    production.create_clip(conn, "Essai v3", song=studio["song"], characters=["jj"], script_text="essai")
    dec = {"blocks": [
        {"name": "Le matin", "shots": [
            {"t_start": 0, "t_end": 3, "description": "JJ sort de la maison", "characters": ["jj"]},
            {"t_start": 3, "t_end": 6.5, "description": "JJ ferme le portail", "characters": ["jj"]},
            {"t_start": 6.5, "t_end": 9, "description": "La rue vide"}]}]}
    production.import_shots(conn, "essai-v3", dec)
    b1 = conn.execute("SELECT id FROM blocks WHERE clip_slug='essai-v3' AND num=1").fetchone()[0]
    for (sid,) in conn.execute("SELECT id FROM shots WHERE block_id=?", (b1,)).fetchall():
        production.set_cut_ok(conn, sid, True)
    production.validate_block(conn, b1)
    monkeypatch.setattr("riotmachine.routing.providers", lambda: [{"key": "vertex", "usable": True}])
    cat.reset()
    yield conn
    cat.reset()


def _video(path, cut_s, total_s=6.0):
    """Deux couleurs unies collées : coupe connue à cut_s."""
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error",
                    "-f", "lavfi", "-i", f"color=c=red:s=160x90:r={FPS}:d={cut_s}",
                    "-f", "lavfi", "-i", f"color=c=blue:s=160x90:r={FPS}:d={total_s - cut_s}",
                    "-filter_complex", "[0:v][1:v]concat=n=2:v=1[v]", "-map", "[v]", "-pix_fmt", "yuv420p", str(path)],
                   check=True)


def _take(conn, studio, cut_s, planned_in=3.0):
    shots = [r[0] for r in conn.execute("SELECT id FROM shots WHERE clip_slug='essai-v3' ORDER BY num").fetchall()]
    f = studio["root"] / "clips" / "essai-v3" / "prises" / f"p{cut_s}.mp4"
    _video(f, cut_s)
    cur = conn.execute("INSERT INTO takes (clip_slug, sequence_id, offer_key, mode, form, duration_s, prompt, status, path, "
                       "created_at, updated_at) VALUES ('essai-v3', 1, 'x', 'text', 'multi', 6.0, '{}', 'done', ?, ?, ?)",
                       (production.rel(f), db.now(), db.now()))
    tid = cur.lastrowid
    conn.execute("INSERT INTO take_shots (take_id, shot_id, ord, t_in, t_out) VALUES (?,?,0,0,3)", (tid, shots[0]))
    conn.execute("INSERT INTO take_shots (take_id, shot_id, ord, t_in, t_out) VALUES (?,?,1,?,?)",
                 (tid, shots[1], planned_in, planned_in + 3.0))
    return tid, shots


def test_r_h14_coupe_dans_la_tolerance_placee_sans_alerte(clip, studio):
    tid, shots = _take(clip, studio, 3.04)
    cuts = derush.detect_cuts(production.absp(clip.execute("SELECT path FROM takes WHERE id=?", (tid,)).fetchone()[0]))
    assert len(cuts) == 1 and abs(cuts[0] - 3.04) <= 2 / FPS
    r = derush.place_windows(clip, tid)
    assert r["status"] == "place" and r["alerts"] == []
    w = clip.execute("SELECT t_in FROM take_shots WHERE take_id=? AND shot_id=?", (tid, shots[1])).fetchone()
    assert abs(w["t_in"] - 3.04) <= 2 / FPS


def test_r_h14_ecart_superieur_a_03_s_signale_avec_deux_issues(clip, studio):
    tid, shots = _take(clip, studio, 3.6)
    r = derush.place_windows(clip, tid)
    assert abs(r["windows"][1]["t_in"] - 3.6) <= 2 / FPS
    a = r["alerts"][0]
    assert a["shot_id"] == shots[1] and a["gap_s"] > 0.3 and a["choices"][-1] == "refaire"
    assert "écart de 0,6 s" in a["text"] and "0.6" not in a["text"]
    rep = derush.cut_report(clip, tid)
    assert rep["alerts"][0]["gap_s"] == a["gap_s"]
    seq = tournage.clip_sequences(clip, "essai-v3")["sequences"][0]["id"]
    clip.execute("UPDATE takes SET sequence_id=?", (seq,))
    clip.execute("UPDATE shots SET sequence_id=?", (seq,))
    v = derush.view(clip, seq)
    assert any(t["cut_alerts"] for s in v["shots"] for t in s["takes"])


def test_r_h14_branche_a_l_arrivee_de_la_prise_et_respecte_le_jugement(clip, studio):
    tid, shots = _take(clip, studio, 3.04)
    prises._place_cuts(clip, tid)
    assert derush.cut_report(clip, tid)["status"] == "place"
    tid2, _ = _take(clip, studio, 3.6)
    clip.execute("UPDATE take_shots SET verdict='keep', kept=1 WHERE take_id=? AND shot_id=?", (tid2, shots[0]))
    assert derush.place_windows(clip, tid2)["status"] == "juge"
    tid3, _ = _take(clip, studio, 3.04)
    clip.execute("UPDATE takes SET path='clips/essai-v3/prises/absent.mp4' WHERE id=?", (tid3,))
    assert derush.place_windows(clip, tid3)["status"] == "non_mesure"      # ne casse rien


def test_r_h25_abandon_ne_bouge_pas_les_voisins_et_bloque_la_zone(clip):
    d = tournage.clip_sequences(clip, "essai-v3")
    sid = d["sequences"][0]["id"]
    ids = [r[0] for r in clip.execute("SELECT id FROM shots WHERE clip_slug='essai-v3' ORDER BY num").fetchall()]
    before = [tuple(r) for r in clip.execute("SELECT id, t_start, t_end FROM shots WHERE id!=?", (ids[1],))]
    db.set_actor("michael")
    r = derush.abandon(clip, ids[1], "la clé dans la serrure, Veo n'y arrive pas")
    assert tuple(r["zones"][0]["shots"]) == (ids[0], ids[2])
    assert "abandonné" in r["zone_text"] and "3,0 s à 6,5 s" in r["zone_text"]
    assert before == [tuple(x) for x in clip.execute("SELECT id, t_start, t_end FROM shots WHERE id!=?", (ids[1],))]
    v = tournage.sequence_view(clip, sid)
    assert v["zones"] and v["zones_blocked"] == [1, 3]
    assert not v["plan"]["takes"]
    with pytest.raises(prises.ShootError, match="Zone à résoudre"):
        prises.shoot(clip, sid, 99)


def test_r_h25_la_zone_ne_bloque_que_ses_voisins(clip):
    d = tournage.clip_sequences(clip, "essai-v3")
    sid = d["sequences"][0]["id"]
    ids = [r[0] for r in clip.execute("SELECT id FROM shots WHERE clip_slug='essai-v3' ORDER BY num").fetchall()]
    db.set_actor("michael")
    derush.abandon(clip, ids[2], "")                  # dernier plan : une zone sans voisin d'après
    v = tournage.sequence_view(clip, sid)
    assert v["zones_blocked"] == [2]                   # seul le voisin d'avant attend ; le plan 1 se tourne
    assert [z["abandoned"] for z in v["zones"]] == [[ids[2]]]
    assert v["plan"]["takes"]                          # les plans libres se tournent


def test_fr_fields_prend_l_anglais_quand_il_existe(clip):
    clip.execute("INSERT INTO elements (clip_slug, kind, slug, name, description, dir, created_at) "
                 "VALUES ('essai-v3','decor','cour','La cour','Une cour pavée sous la pluie','x',?)", (db.now(),))
    eid = clip.execute("SELECT id FROM elements WHERE slug='cour'").fetchone()[0]
    first = clip.execute("SELECT id FROM shots WHERE clip_slug='essai-v3' ORDER BY num").fetchone()[0]
    clip.execute("INSERT INTO shot_elements (shot_id, element_id) VALUES (?,?)", (first, eid))
    sid = tournage.clip_sequences(clip, "essai-v3")["sequences"][0]["id"]

    def frs():
        return [f["who"] for f in tournage.sequence_view(clip, sid)["fr_fields"]]
    assert "La cour" in frs()
    clip.execute("UPDATE elements SET prompt_agent='A paved courtyard in the rain, wet stone' WHERE id=?", (eid,))
    v = tournage.sequence_view(clip, sid)
    assert "La cour" not in frs()
    assert any("paved courtyard" in t["prompt"]["text"] and "pavée" not in t["prompt"]["text"] for t in v["plan"]["takes"])
    clip.execute("UPDATE elements SET prompt='A cobbled courtyard at dusk' WHERE id=?", (eid,))
    v = tournage.sequence_view(clip, sid)
    assert any("cobbled courtyard" in t["prompt"]["text"] for t in v["plan"]["takes"])
