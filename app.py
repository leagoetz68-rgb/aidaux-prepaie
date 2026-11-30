import json
import os

from flask import Flask, Response, jsonify, render_template, request, send_from_directory, session

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "change-moi-en-prod")

# Système de comptes partagé (login individuel par email + mot de passe,
# lien "définir mon mot de passe" envoyé par email). Voir auth.py — copié
# tel quel depuis les autres applis AID'Aux, base de comptes commune via
# AUTH_DATABASE_URL (ou DATABASE_URL).
import auth  # noqa: E402

auth.init_auth_db()
app.register_blueprint(auth.bp)
auth.proteger(app)


# ---- Stockage partagé du tableau (une ligne par agence + mois) ----
# Remplace l'ancien localStorage : toutes les personnes connectées voient
# et modifient les mêmes données, stockées dans la même base Neon que les
# comptes.
def init_sheets_db():
    conn = auth._conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS prepaie_sheets (
                    agence TEXT NOT NULL,
                    mois TEXT NOT NULL,
                    data JSONB NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    PRIMARY KEY (agence, mois)
                )
                """
            )
            # Mois ajoutés au fur et à mesure depuis l'interface
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS prepaie_mois (
                    mois TEXT PRIMARY KEY,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
                )
                """
            )
        conn.commit()
    finally:
        conn.close()


init_sheets_db()


@app.route("/api/mois", methods=["GET"])
def api_get_mois():
    conn = auth._conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT mois FROM prepaie_mois")
            rows = cur.fetchall()
    finally:
        conn.close()
    return jsonify({"mois": [r[0] for r in rows]})


@app.route("/api/mois", methods=["POST"])
def api_add_mois():
    body = request.get_json(silent=True) or {}
    mois = (body.get("mois") or "").strip()
    if not mois:
        return jsonify({"ok": False}), 400
    conn = auth._conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO prepaie_mois (mois) VALUES (%s) ON CONFLICT DO NOTHING",
                (mois,),
            )
        conn.commit()
    finally:
        conn.close()
    return jsonify({"ok": True})


@app.route("/api/sheet", methods=["GET"])
def api_get_sheet():
    agence = request.args.get("agence", "")
    mois = request.args.get("mois", "")
    conn = auth._conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT data FROM prepaie_sheets WHERE agence = %s AND mois = %s",
                (agence, mois),
            )
            row = cur.fetchone()
    finally:
        conn.close()
    if row is None:
        return jsonify({"rows": None}), 404
    return jsonify({"rows": row[0]})


@app.route("/api/sheet", methods=["PUT", "POST"])
def api_put_sheet():
    agence = request.args.get("agence", "")
    mois = request.args.get("mois", "")
    body = request.get_json(silent=True) or {}
    rows = body.get("rows", [])
    conn = auth._conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO prepaie_sheets (agence, mois, data, updated_at)
                VALUES (%s, %s, %s, now())
                ON CONFLICT (agence, mois)
                DO UPDATE SET data = EXCLUDED.data, updated_at = now()
                """,
                (agence, mois, json.dumps(rows)),
            )
        conn.commit()
    finally:
        conn.close()
    return jsonify({"ok": True})


# ---- Commande Swile : fiche de chaque salarié (civilité, email, naissance) ----
# Sert à produire le fichier de commande au format exact demandé par Swile.
def init_swile_db():
    conn = auth._conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS prepaie_swile (
                    cle TEXT PRIMARY KEY,
                    civilite TEXT NOT NULL DEFAULT '',
                    prenom TEXT NOT NULL DEFAULT '',
                    nom TEXT NOT NULL DEFAULT '',
                    email TEXT NOT NULL DEFAULT '',
                    naissance TEXT NOT NULL DEFAULT '',
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
                )
                """
            )
        conn.commit()
    finally:
        conn.close()


init_swile_db()
CHAMPS_SWILE = ("civilite", "prenom", "nom", "email", "naissance")


@app.route("/api/swile", methods=["GET"])
def api_get_swile():
    conn = auth._conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT cle, civilite, prenom, nom, email, naissance FROM prepaie_swile")
            rows = cur.fetchall()
    finally:
        conn.close()
    return jsonify({"salaries": [dict(zip(("cle",) + CHAMPS_SWILE, r)) for r in rows]})


@app.route("/api/swile", methods=["PUT", "POST"])
def api_put_swile():
    body = request.get_json(silent=True) or {}
    conn = auth._conn()
    try:
        with conn.cursor() as cur:
            for s in body.get("salaries") or []:
                cle = str(s.get("cle") or "").strip()
                if not cle:
                    continue
                v = [str(s.get(k) or "").strip() for k in CHAMPS_SWILE]
                cur.execute(
                    """
                    INSERT INTO prepaie_swile (cle, civilite, prenom, nom, email, naissance, updated_at)
                    VALUES (%s, %s, %s, %s, %s, %s, now())
                    ON CONFLICT (cle) DO UPDATE SET civilite = EXCLUDED.civilite,
                        prenom = EXCLUDED.prenom, nom = EXCLUDED.nom, email = EXCLUDED.email,
                        naissance = EXCLUDED.naissance, updated_at = now()
                    """,
                    [cle] + v,
                )
        conn.commit()
    finally:
        conn.close()
    return jsonify({"ok": True})


# (L'ancienne adresse /api/admin/reset-sheets, qui effaçait toutes les feuilles
# d'un simple clic, a été retirée.)


# ---- Ximi : tickets restaurant calculés depuis le planning ----
# L'API Ximi (api/interventions/all) ne sait pas filtrer par date : comme dans
# Aid'Aux Suivi, on la lit page par page et on garde en base les interventions
# du mois demandé (table prepaie_ximi_interventions). Chaque appel de
# /api/ximi/rafraichir lit des pages pendant quelques secondes et reprend là où
# le précédent s'est arrêté (Vercel coupe les requêtes trop longues).
#
# Règle des tickets (définie avec Léa) : par jour, on additionne
#   - les prestations faites ou prévues (pas les annulées, statut -3),
#   - les intervacations = le temps entre la fin d'une prestation et le début
#     de la suivante, si ce trou ne dépasse pas la limite réglable (sinon c'est
#     une coupure / un retour au domicile, qui ne compte pas).
# 6 h ou plus dans la journée = 1 ticket. Les formations ne sont pas lisibles
# par l'API (accès refusé) : elles restent à ajouter à la main.
XIMI_STATUT_ANNULE = -3
SEUIL_TICKET_MIN = 6 * 60
TRIS_XIMI = ["Start desc", "-Start", "Start:desc", "StartDesc"]
MOIS_FR = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août",
           "septembre", "octobre", "novembre", "décembre"]


def init_ximi_db():
    conn = auth._conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS prepaie_ximi_interventions (
                    id BIGINT PRIMARY KEY,
                    agent_id BIGINT,
                    agent_nom TEXT,
                    debut TIMESTAMP,
                    fin TIMESTAMP,
                    statut INTEGER,
                    vu_le TIMESTAMPTZ NOT NULL DEFAULT now()
                )
                """
            )
            cur.execute(
                "CREATE TABLE IF NOT EXISTS prepaie_ximi_etat (cle TEXT PRIMARY KEY, valeur TEXT)"
            )
        conn.commit()
    finally:
        conn.close()


init_ximi_db()


def _etat(cur, cle, defaut=None):
    cur.execute("SELECT valeur FROM prepaie_ximi_etat WHERE cle = %s", (cle,))
    row = cur.fetchone()
    return row[0] if row else defaut


def _set_etat(cur, cle, valeur):
    cur.execute(
        """INSERT INTO prepaie_ximi_etat (cle, valeur) VALUES (%s, %s)
           ON CONFLICT (cle) DO UPDATE SET valeur = EXCLUDED.valeur""",
        (cle, str(valeur)),
    )


def _heure_paris():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo("Europe/Paris"))


def _dt_ximi(texte):
    from datetime import datetime
    try:
        return datetime.fromisoformat(str(texte or "")[:19])
    except ValueError:
        return None


@app.route("/api/ximi/rafraichir", methods=["POST"])
def api_ximi_rafraichir():
    """Lit des pages d'interventions Ximi pendant ~7 s. À rappeler tant que
    « termine » vaut false. Si un tour complet date de moins de 20 min, rien à
    relire (sauf ?force=1)."""
    import time
    from datetime import datetime, timedelta
    from psycopg2.extras import execute_values
    import ximi

    t0 = time.time()
    offset = 0
    maintenant = datetime.now()
    # Mois par mois : on ne garde (et, si Ximi trie par date, on ne lit) que le
    # mois affiché dans Pré-paie. Chaque mois a sa propre progression.
    bornes = _mois_bornes(request.args.get("mois"))
    if not bornes:
        return jsonify({"ok": False, "erreur": "Mois illisible"}), 400
    bas, haut = bornes
    k = "_" + request.args.get("mois", "").strip().lower()
    conn = auth._conn()
    try:
        with conn.cursor() as cur:
            offset = int(_etat(cur, "offset" + k, 0))
            fini_le = _dt_ximi(_etat(cur, "dernier_tour_iso" + k))
            if offset == 0 and fini_le and not request.args.get("force") \
                    and maintenant - fini_le < timedelta(minutes=20):
                return jsonify({"ok": True, "termine": True, "lues": 0,
                                "dernier_tour": _etat(cur, "dernier_tour" + k)})
            # Tri par date décroissante, si Ximi l'accepte : on s'arrête alors dès
            # qu'on atteint des interventions trop anciennes au lieu de relire
            # tout l'historique. On essaie une syntaxe par appel (Vercel coupe à ~10 s).
            tri = _etat(cur, "tri")
            if tri is None:
                essais = [t for t in TRIS_XIMI if t not in (_etat(cur, "tris_rates") or "").split("|")]
                if essais:
                    ok = False
                    try:
                        test = ximi.get("api/interventions/all",
                                        {"Top": 30, "Offset": 0, "Sorting": essais[0]}, timeout=7)
                        dates = [_dt_ximi(x.get("Start")) for x in test.get("Results", [])]
                        dates = [d for d in dates if d]
                        ok = len(dates) > 5 and dates == sorted(dates, reverse=True) \
                            and dates[0] > maintenant - timedelta(days=30)
                    except Exception:
                        pass
                    if ok:
                        _set_etat(cur, "tri", essais[0])
                        _set_etat(cur, "offset" + k, 0)  # nouvel ordre : on repart du début
                        offset = 0
                    else:
                        _set_etat(cur, "tris_rates", (_etat(cur, "tris_rates") or "") + "|" + essais[0])
                    conn.commit()
                    return jsonify({"ok": True, "termine": False, "lues": offset,
                                    "etape": "test du tri"})
                _set_etat(cur, "tri", "")
                tri = ""
            if offset == 0:
                _set_etat(cur, "debut_tour" + k, maintenant.isoformat())
            termine, pages = False, 0
            # Vercel coupe une requête au bout de ~10 s : petites pages, pas de
            # nouvelle page après 2 s, une page trop lente est abandonnée.
            while time.time() - t0 < 2:
                params = {"Top": 250, "Offset": offset, "ComputeHasMoreRows": "true"}
                if tri:
                    params["Sorting"] = tri
                res = ximi.get("api/interventions/all", params, timeout=7)
                items = res.get("Results", []) if isinstance(res, dict) else []
                pages += 1
                lignes = []
                for it in items:
                    debut, fin = _dt_ximi(it.get("Start")), _dt_ximi(it.get("End"))
                    if not debut or not fin or not (bas <= debut < haut):
                        continue
                    agent = it.get("Agent") or {}
                    lignes.append((it.get("Id"), agent.get("Id"),
                                   (agent.get("DisplayName") or "").strip(),
                                   debut, fin, it.get("Status")))
                if lignes:
                    execute_values(cur, """
                        INSERT INTO prepaie_ximi_interventions
                            (id, agent_id, agent_nom, debut, fin, statut)
                        VALUES %s
                        ON CONFLICT (id) DO UPDATE SET
                            agent_id = EXCLUDED.agent_id, agent_nom = EXCLUDED.agent_nom,
                            debut = EXCLUDED.debut, fin = EXCLUDED.fin,
                            statut = EXCLUDED.statut, vu_le = now()
                    """, lignes)
                offset += len(items)
                trop_vieux = tri and items and all(
                    (_dt_ximi(x.get("Start")) or maintenant) < bas for x in items)
                if not res.get("HasMoreRows") or not items or trop_vieux:
                    termine = True
                    break
            if termine:
                # tour complet : on oublie ce qui n'existe plus dans Ximi et ce qui est trop vieux
                cur.execute("""DELETE FROM prepaie_ximi_interventions
                               WHERE debut >= %s AND debut < %s AND vu_le < %s""",
                            (bas, haut, _etat(cur, "debut_tour" + k, maintenant.isoformat())))
                cur.execute("DELETE FROM prepaie_ximi_interventions WHERE debut < %s",
                            (maintenant - timedelta(days=400),))
                _set_etat(cur, "dernier_tour" + k, _heure_paris().strftime("%d/%m/%Y %H:%M"))
                _set_etat(cur, "dernier_tour_iso" + k, maintenant.isoformat())
                _set_etat(cur, "offset" + k, 0)
            else:
                _set_etat(cur, "offset" + k, offset)
            dernier = _etat(cur, "dernier_tour" + k)
        conn.commit()
    except Exception as e:
        # page Ximi trop lente ou refusée : on garde ce qui est lu, le navigateur réessaie
        with conn.cursor() as cur:
            _set_etat(cur, "offset" + k, offset)
        conn.commit()
        return jsonify({"ok": False, "erreur": str(e)[:400], "lues": offset}), 502
    finally:
        conn.close()
    return jsonify({"ok": True, "termine": termine, "lues": offset, "dernier_tour": dernier})


def _cle_nom(nom):
    """'AMIRI, Saeideh' / 'Amiri Saeïdeh' -> 'amiri saeideh' (mots triés)."""
    import re
    import unicodedata
    t = unicodedata.normalize("NFKD", str(nom or "")).encode("ascii", "ignore").decode().lower()
    return " ".join(sorted(re.findall(r"[a-z]+", t)))


def _mois_bornes(mois):
    """'Octobre 2026' -> (datetime 1er octobre, datetime 1er novembre)."""
    from datetime import datetime
    parties = (mois or "").strip().lower().split()
    if len(parties) != 2 or parties[0] not in MOIS_FR or not parties[1].isdigit():
        return None
    m, a = MOIS_FR.index(parties[0]) + 1, int(parties[1])
    return datetime(a, m, 1), datetime(a + (m == 12), m % 12 + 1, 1)


def _minutes_du_jour(creneaux, limite_min):
    """Prestations + intervacations (trous <= limite) d'une journée, en minutes."""
    creneaux = sorted(creneaux)
    fusion = []
    for d, f in creneaux:  # deux prestations qui se chevauchent ne comptent qu'une fois
        if fusion and d <= fusion[-1][1]:
            fusion[-1][1] = max(fusion[-1][1], f)
        else:
            fusion.append([d, f])
    total = sum((f - d).total_seconds() / 60 for d, f in fusion)
    for (_, f1), (d2, _) in zip(fusion, fusion[1:]):
        trou = (d2 - f1).total_seconds() / 60
        if 0 < trou <= limite_min:
            total += trou
    return round(total)


@app.route("/api/ximi/tickets")
def api_ximi_tickets():
    """Tickets proposés pour un mois : {cle_nom: {nom, tickets, jours: [...]}}."""
    bornes = _mois_bornes(request.args.get("mois"))
    if not bornes:
        return jsonify({"ok": False, "erreur": "Mois illisible"}), 400
    try:
        limite = max(0, min(600, int(request.args.get("limite", 120))))
    except ValueError:
        limite = 120
    conn = auth._conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT agent_nom, debut, fin FROM prepaie_ximi_interventions
                   WHERE debut >= %s AND debut < %s AND statut IS DISTINCT FROM %s
                     AND agent_nom <> ''""",
                (bornes[0], bornes[1], XIMI_STATUT_ANNULE),
            )
            rows = cur.fetchall()
            dernier = _etat(cur, "dernier_tour_" + request.args.get("mois", "").strip().lower())
    finally:
        conn.close()
    par_agent = {}
    for nom, debut, fin in rows:
        if fin <= debut:
            continue
        a = par_agent.setdefault(_cle_nom(nom), {"nom": nom, "jours": {}})
        a["jours"].setdefault(debut.date().isoformat(), []).append((debut, fin))
    resultat = {}
    for cle, a in par_agent.items():
        jours = []
        for jour, creneaux in sorted(a["jours"].items()):
            minutes = _minutes_du_jour(creneaux, limite)
            jours.append({"date": jour, "minutes": minutes, "ticket": minutes >= SEUIL_TICKET_MIN})
        resultat[cle] = {"nom": a["nom"], "tickets": sum(j["ticket"] for j in jours), "jours": jours}
    return jsonify({"ok": True, "agents": resultat, "dernier_tour": dernier, "limite": limite})


# ---- Diagnostic Ximi (temporaire) ----
# Sert à trouver où l'API Ximi range les intervacations (le bleu du planning)
# et les formations (l'orange), pour les lire au lieu de les deviner.
#   /api/ximi/diagnostic?nom=Singer&date=2026-10-30  -> fiches Ximi complètes
#        des prestations de ce salarié ce jour-là
#   /api/ximi/diagnostic?essais=1  -> teste des adresses possibles de l'API
#        (formations, activités, absences...) ; si « suite » est renvoyé,
#        rappeler avec &depuis=<suite>
ESSAIS_XIMI = [
    "swagger/v1/swagger.json", "swagger/docs/v1", "api/swagger.json",
    "api/intervacations", "api/interventionGaps", "api/travels",
    "api/trainings", "api/formations", "api/trainingSessions",
    "api/activities", "api/agentActivities", "api/otherActivities",
    "api/absences", "api/agentAbsences", "api/unavailabilities",
    "api/agentUnavailabilities", "api/events", "api/appointments",
    "api/plannings", "api/planningItems", "api/schedules", "api/workingTimes",
]


@app.route("/api/ximi/diagnostic")
def api_ximi_diagnostic():
    import time
    from datetime import datetime, timedelta
    import requests as rq
    import ximi

    t0 = time.time()
    if request.args.get("essais"):
        depuis = int(request.args.get("depuis", 0) or 0)
        resultats = []
        i = depuis
        while i < len(ESSAIS_XIMI) and time.time() - t0 < 7:
            chemin = ESSAIS_XIMI[i]
            try:
                r = rq.get(f"{ximi.BASE_URL}/{chemin}", headers=ximi._headers(),
                           params={"Top": 3, "Offset": 0}, timeout=2.5)
                texte = r.text or ""
                info = {"adresse": chemin, "code": r.status_code}
                if r.status_code < 400 and "swagger" in chemin:
                    try:
                        chemins = sorted((r.json().get("paths") or {}).keys())
                        info["toutes_les_adresses"] = chemins
                    except Exception:
                        info["extrait"] = texte[:1500]
                else:
                    info["extrait"] = texte[:1500]
                resultats.append(info)
            except Exception as e:
                resultats.append({"adresse": chemin, "erreur": str(e)[:200]})
            i += 1
        return jsonify({"ok": True, "resultats": resultats,
                        "suite": i if i < len(ESSAIS_XIMI) else None})

    nom = (request.args.get("nom") or "").strip()
    try:
        jour = datetime.strptime(request.args.get("date", ""), "%Y-%m-%d")
    except ValueError:
        return jsonify({"ok": False, "erreur": "Indiquer ?nom=...&date=AAAA-MM-JJ (ou ?essais=1)"}), 400
    conn = auth._conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT id, agent_id, agent_nom, debut, fin, statut
                           FROM prepaie_ximi_interventions
                           WHERE debut >= %s AND debut < %s AND agent_nom ILIKE %s
                           ORDER BY debut""",
                        (jour, jour + timedelta(days=1), "%" + nom + "%"))
            rows = cur.fetchall()
    finally:
        conn.close()
    fiches = []
    for id_, agent_id, agent_nom, debut, fin, statut in rows[:8]:
        fiche = {"id": id_, "agent": agent_nom, "agent_id": agent_id,
                 "debut": debut.isoformat(), "fin": fin.isoformat(), "statut": statut}
        if time.time() - t0 < 7:
            try:
                fiche["ximi"] = ximi.get(f"api/interventions/{id_}", timeout=2.5)
            except Exception as e:
                fiche["ximi_erreur"] = str(e)[:300]
        fiches.append(fiche)
    return jsonify({"ok": True, "nb": len(rows), "fiches": fiches,
                    "remarque": "Si nb vaut 0 : lancer d'abord « Calculer tickets » sur ce mois."})


# --- Application installable (écran d'accueil iPhone / Android) ---
MANIFEST = {
    "name": "Aid'Aux Pré-paie",
    "short_name": "Aid'Aux Pré-paie",
    "description": "Pré-paie AID'Aux",
    "start_url": "/",
    "scope": "/",
    "display": "standalone",
    "background_color": "#ffffff",
    "theme_color": "#1B2A6B",
    "lang": "fr",
    "icons": [
        {"src": "/static/icons/icon-192.png", "sizes": "192x192", "type": "image/png"},
        {"src": "/static/icons/icon-512.png", "sizes": "512x512", "type": "image/png"},
        {"src": "/static/icons/icon-512-maskable.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
    ],
}

# Service worker minimal : sans cache, tout passe par le réseau (données toujours à jour).
SERVICE_WORKER = """self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', e => e.waitUntil(self.clients.claim()));
self.addEventListener('fetch', () => {});
"""


@app.route("/manifest.webmanifest")
def manifest():
    return Response(json.dumps(MANIFEST, ensure_ascii=False), mimetype="application/manifest+json")


@app.route("/sw.js")
def service_worker():
    return Response(SERVICE_WORKER, mimetype="application/javascript", headers={"Cache-Control": "no-cache"})


@app.route("/")
def index():
    return render_template("index.html", user_email=session.get("user_email", ""))


# favicon.ico et logo.png restent à la racine du repo (pas besoin de les
# déplacer dans un dossier static/) : on les sert explicitement d'ici.
@app.route("/favicon.ico")
def favicon():
    return send_from_directory(app.root_path, "favicon.ico")


@app.route("/logo.png")
def logo():
    return send_from_directory(app.root_path, "logo.png")


if __name__ == "__main__":
    app.run(debug=True)
