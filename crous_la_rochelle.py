"""
Surveillance des logements CROUS à La Rochelle -> notification téléphone (ntfy)

Interroge directement l'API du site officiel trouverunlogement.lescrous.fr
et t'envoie une notification urgente dès qu'un NOUVEAU logement apparaît.

Installation :  pip install requests
Lancement   :  python crous_la_rochelle.py
"""
import json
import os
import time
from datetime import datetime
from zoneinfo import ZoneInfo
from pathlib import Path

import requests

# ============ CONFIGURATION ============

# Nom long et unique : sur ntfy.sh, toute personne qui le connaît peut lire tes notifs.
NTFY_TOPIC = os.getenv("NTFY_TOPIC", "")

# RUN_ONCE=1 : une seule vérification puis arrêt (mode GitHub Actions)
RUN_ONCE = os.getenv("RUN_ONCE") == "1"

# Zone surveillée : La Rochelle + Lagord, Aytré, Puilboreau, Périgny
LON_OUEST, LAT_NORD = -1.26, 46.21
LON_EST, LAT_SUD = -1.04, 46.11

PRIX_MAX_EUROS = None   # ex : 450 ; None = pas de limite
INTERVALLE = 120        # secondes entre deux vérifications

# Un logement qui disparaît puis réapparaît est signalé de nouveau s'il est resté
# absent au moins ce nombre de minutes (évite les fausses alertes si l'API "clignote").
ABSENCE_MIN_MINUTES = 10
# Au-delà de ce nombre d'alertes dans un même passage, on envoie un seul résumé.
MAX_ALERTES_PAR_PASSAGE = 5
# On oublie les logements absents depuis plus longtemps que ça (taille du fichier).
OUBLI_APRES_JOURS = 10
# Si la surveillance échoue sans interruption pendant ce temps, tu reçois une alerte.
PANNE_ALERTE_MINUTES = 30
# Chaque jour à partir de cette heure (heure de Paris), une notif discrète
# confirme que la surveillance tourne toujours. None pour désactiver.
HEURE_SIGNE_DE_VIE = 9

# =======================================

BASE = "https://trouverunlogement.lescrous.fr"
FICHE = BASE + "/tools/{phase}/accommodations/{id}"
PARIS = ZoneInfo("Europe/Paris")
ETAT = Path(__file__).with_name("logements_vus.json")
HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
    "Origin": BASE,
    "Referer": BASE + "/",
}


def log(msg):
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


def notifier(titre, message, lien=None, priorite=5):
    """Envoie la notif (3 essais). Renvoie True seulement si ntfy l'a bien reçue."""
    if not NTFY_TOPIC:
        log("ERREUR : NTFY_TOPIC est vide, vérifie le secret GitHub.")
        return False
    corps = {"topic": NTFY_TOPIC, "title": titre, "message": message,
             "priority": priorite, "tags": ["house", "rotating_light"]}
    if lien:
        corps["click"] = lien
        corps["actions"] = [{"action": "view", "label": "Voir l'annonce", "url": lien}]
    for essai in range(3):
        try:
            r = requests.post("https://ntfy.sh", json=corps, timeout=20)
            if r.status_code == 200:
                return True
            log(f"ntfy a refusé la notification : {r.status_code} {r.text[:200]}")
        except requests.RequestException as e:
            log(f"Erreur ntfy : {e}")
        time.sleep(5 * (essai + 1))
    return False


def phases_actives():
    """Liste des phases de réservation ouvertes (l'ID change à chaque phase)."""
    r = requests.get(BASE + "/api/fr/tools", headers=HEADERS, timeout=30)
    r.raise_for_status()
    maintenant = datetime.now().astimezone()
    actives = []
    for t in r.json():
        try:
            debut = datetime.fromisoformat(t["startDate"])
            fin = datetime.fromisoformat(t["endDate"])
        except (KeyError, ValueError, TypeError):
            continue
        # Date sans fuseau horaire : on la considère à l'heure de Paris
        if debut.tzinfo is None:
            debut = debut.replace(tzinfo=PARIS)
        if fin.tzinfo is None:
            fin = fin.replace(tzinfo=PARIS)
        if t.get("enabled") and t.get("published") and debut <= maintenant <= fin:
            actives.append(t)
    return actives


def chercher(phase):
    """Tous les logements disponibles dans la zone pour une phase donnée."""
    items, page = [], 1
    while True:
        payload = {
            "idTool": phase["id"],
            "need_aggregation": True,
            "page": page,
            "pageSize": 200,
            "sector": None,
            "occupationModes": [],
            "location": [{"lon": LON_OUEST, "lat": LAT_NORD},
                         {"lon": LON_EST, "lat": LAT_SUD}],
            "residence": None,
            "precision": 7,
            "equipment": [],
            "price": {"min": 0,
                      "max": PRIX_MAX_EUROS * 100 if PRIX_MAX_EUROS else 10_000_000},
            "toolMechanism": phase.get("mechanism", "residual"),
        }
        r = requests.post(f"{BASE}/api/fr/search/{phase['id']}",
                          json=payload, headers=HEADERS, timeout=30)
        r.raise_for_status()
        res = r.json().get("results") or {}
        lot = res.get("items") or []
        items += lot
        total = res.get("total", 0)
        if isinstance(total, dict):
            total = total.get("value", 0)
        if not lot or len(items) >= int(total) or page >= 20:
            return items
        page += 1


def decrire(item):
    nom = item.get("label") or "Logement"
    res = (item.get("residence") or {}).get("label") or ""
    loyer = ""
    try:
        rent = (item.get("occupationModes") or [{}])[0].get("rent") or {}
        if rent.get("min") is not None:
            loyer = f"{rent['min'] / 100:.0f} €"
            if rent.get("max") and rent["max"] != rent["min"]:
                loyer += f"–{rent['max'] / 100:.0f} €"
    except (AttributeError, TypeError, IndexError):
        pass
    return nom, " · ".join(x for x in (res, loyer) if x)


def charger_etat():
    try:
        etat = json.loads(ETAT.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        etat = {}
    maintenant = time.time()
    # Ancien format : simple liste "vus" -> on considère ces logements comme en ligne
    if "en_ligne" not in etat:
        etat["en_ligne"] = {cle: maintenant for cle in etat.get("vus", [])}
    etat.setdefault("absents", {})
    etat.setdefault("phases_init", [])
    etat.setdefault("alerte_aucune_phase", False)
    etat.setdefault("debut_panne", None)
    etat.setdefault("panne_signalee", False)
    etat.setdefault("signe_de_vie", "")
    etat.pop("vus", None)
    return etat


def sauver_etat(etat):
    ETAT.write_text(json.dumps(etat, sort_keys=True, indent=0), encoding="utf-8")


def signaler_panne(etat, erreur):
    """Si la surveillance échoue trop longtemps, on te prévient (une seule fois)."""
    maintenant = time.time()
    if etat.get("debut_panne") is None:
        etat["debut_panne"] = maintenant
    duree = (maintenant - etat["debut_panne"]) / 60
    if duree >= PANNE_ALERTE_MINUTES and not etat.get("panne_signalee"):
        if notifier("⚠️ Surveillance CROUS en panne",
                    f"Échec depuis {duree:.0f} min, tu ne reçois plus d'alertes ! "
                    f"Va voir le site toi-même. Erreur : {erreur[:150]}",
                    BASE, priorite=4):
            etat["panne_signalee"] = True
    sauver_etat(etat)


def main():
    etat = charger_etat()
    en_ligne = etat["en_ligne"]     # clé -> moment où il est apparu
    absents = etat["absents"]       # clé -> moment où il a disparu
    phases_init = set(etat["phases_init"])
    log("Surveillance CROUS La Rochelle démarrée.")

    while True:
        try:
            maintenant = time.time()
            phases = phases_actives()
            if not phases:
                log("Aucune phase de réservation ouverte en ce moment.")
                if not etat["alerte_aucune_phase"]:
                    notifier("CROUS : aucune phase ouverte",
                             "Le script attend l'ouverture d'une nouvelle phase.", priorite=3)
                    etat["alerte_aucune_phase"] = True
            else:
                etat["alerte_aucune_phase"] = False

            for phase in phases:
                pid = phase["id"]
                items = chercher(phase)
                actuels = {f"{pid}:{i['id']}": i for i in items if i.get("id") is not None}

                if pid not in phases_init:
                    # Nouvelle phase de réservation : une seule alerte URGENTE avec le
                    # nombre de logements déjà en ligne (ils sont peut-être réservables !)
                    log(f"Phase « {phase['name']} » : {len(actuels)} logement(s) déjà en ligne.")
                    ok = notifier(f"🆕 Nouvelle phase CROUS : {len(actuels)} logement(s)",
                                  f"{phase['name']} vient d'ouvrir. {len(actuels)} logement(s) "
                                  "à La Rochelle en ce moment. Tu seras prévenu des suivants.",
                                  BASE + f"/tools/{pid}/search",
                                  priorite=5 if actuels else 3)
                    if ok:
                        for cle in actuels:
                            en_ligne[cle] = maintenant
                        phases_init.add(pid)
                    continue

                # 1) Logements qui ont disparu depuis le dernier passage
                prefixe = f"{pid}:"
                for cle in [c for c in en_ligne if c.startswith(prefixe) and c not in actuels]:
                    del en_ligne[cle]
                    absents[cle] = maintenant
                    log(f"Disparu : {cle}")

                # 2) Logements nouveaux ou revenus
                alertes = []
                for cle, item in actuels.items():
                    if cle in en_ligne:
                        continue
                    parti = absents.get(cle)
                    if parti is not None and maintenant - parti < ABSENCE_MIN_MINUTES * 60:
                        log(f"Revenu après une courte absence (pas d'alerte) : {cle}")
                        absents.pop(cle)
                        en_ligne[cle] = maintenant
                        continue
                    nom, details = decrire(item)
                    lien = FICHE.format(phase=pid, id=item["id"])
                    statut = "De retour" if parti is not None else "Nouveau"
                    log(f"{statut.upper()} : {nom} | {details} | {lien}")
                    alertes.append((cle, statut, nom, details, lien))

                # Un logement n'est marqué « signalé » QUE si la notif est bien partie.
                # Sinon il sera de nouveau signalé au prochain passage.
                if len(alertes) > MAX_ALERTES_PAR_PASSAGE:
                    envoyes = [a[0] for a in alertes] if notifier(
                        f"🏠 {len(alertes)} logements disponibles !",
                        "Plusieurs logements viennent d'apparaître à La Rochelle.",
                        BASE + f"/tools/{pid}/search") else []
                else:
                    envoyes = []
                    for cle, statut, nom, details, lien in alertes:
                        emoji = "🔁" if statut == "De retour" else "🏠"
                        if notifier(f"{emoji} {statut} : {nom}", details or "La Rochelle", lien):
                            envoyes.append(cle)
                for cle in envoyes:
                    absents.pop(cle, None)
                    en_ligne[cle] = maintenant
                if len(envoyes) < len(alertes):
                    log(f"{len(alertes) - len(envoyes)} notif(s) non envoyée(s), nouvel essai au prochain passage.")

                log(f"{len(actuels)} logement(s) en ligne, {len(alertes)} alerte(s).")

            # Ménage : on oublie les très vieux absents
            limite = maintenant - OUBLI_APRES_JOURS * 86400
            for cle in [c for c, t in absents.items() if t < limite]:
                del absents[cle]

            # Vérification réussie : fin d'une éventuelle panne
            if etat["panne_signalee"]:
                notifier("✅ Surveillance CROUS rétablie",
                         "Le site répond de nouveau, la surveillance a repris.", priorite=3)
            etat["debut_panne"] = None
            etat["panne_signalee"] = False

            # Signe de vie quotidien (notif discrète, sans son)
            ici = datetime.now(PARIS)
            jour = ici.strftime("%Y-%m-%d")
            if (HEURE_SIGNE_DE_VIE is not None and ici.hour >= HEURE_SIGNE_DE_VIE
                    and etat["signe_de_vie"] != jour):
                nb = sum(1 for c in en_ligne
                         if any(c.startswith(f"{p['id']}:") for p in phases))
                if notifier("🟢 Surveillance CROUS OK",
                            f"Tout fonctionne. {nb} logement(s) en ligne à La Rochelle.",
                            priorite=2):
                    etat["signe_de_vie"] = jour

            etat["phases_init"] = sorted(phases_init)
            sauver_etat(etat)
        except Exception as e:
            if isinstance(e, requests.RequestException):
                log(f"Erreur réseau : {e} (nouvel essai au prochain tour)")
            else:
                log(f"Erreur inattendue : {type(e).__name__} : {e}")
            signaler_panne(etat, f"{type(e).__name__} : {e}")

        if RUN_ONCE:
            return
        time.sleep(INTERVALLE)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log("Arrêt.")
