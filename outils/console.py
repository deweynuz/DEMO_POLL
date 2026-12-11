#!/usr/bin/env python3
"""
Commande d'exploitation `mx800`.

Conçue pour être utilisable par quelqu'un qui n'a pas écrit le code, y compris
sous stress. Chaque sortie répond à une question précise, et les messages
d'erreur disent quoi faire.

    mx800 etat                     est-ce que ça enregistre, là, maintenant ?
    mx800 demarrer [CODE]          ouvrir une intervention
    mx800 arreter                  clore l'intervention en cours
    mx800 interventions            ce qui a été enregistré
    mx800 exporter CODE            sortir une intervention en CSV
    mx800 copier                   copier les interventions terminées sur une clé USB
    mx800 salle [NOM|auto]         voir ou changer le nom de la salle
    mx800 liaison [lan|serie]      voir ou changer la liaison : réseau ou port série
    mx800 reseau                   état du réseau ; --configurer pour (re)configurer eth0
    mx800 moniteurs                quels moniteurs sont visibles
    mx800 diagnostiquer            pourquoi ça ne marche pas
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

from mx800 import config as K
from mx800 import adressage
from mx800.protocole import constantes as C
from mx800.stockage import base as B
from mx800.stockage import volume as V
from outils import copie as X
from outils import reglages as R

VERT, ROUGE, ORANGE, GRIS, NORMAL = '\033[32m', '\033[31m', '\033[33m', '\033[90m', '\033[0m'


def _couleur(actif: bool = True):
    if not actif or not sys.stdout.isatty():
        globals().update(VERT='', ROUGE='', ORANGE='', GRIS='', NORMAL='')


def _api(chemin: str, port: int, methode: str = 'GET', corps: dict | None = None,
         delai: float = 5.0) -> dict | None:
    url = f'http://127.0.0.1:{port}{chemin}'
    donnees = json.dumps(corps or {}).encode() if methode == 'POST' else None
    requete = urllib.request.Request(url, data=donnees, method=methode,
                                     headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(requete, timeout=delai) as reponse:
            return json.loads(reponse.read())
    except (urllib.error.URLError, OSError, json.JSONDecodeError):
        return None


def _etat(cfg: K.Configuration, port: int) -> tuple[dict | None, str]:
    """Renvoie (état, origine). Le service en direct, sinon status.json."""
    vivant = _api('/api/etat', port)
    if vivant is not None:
        return vivant, 'service'
    if cfg.chemin_etat.exists():
        try:
            return json.loads(cfg.chemin_etat.read_text(encoding='utf-8')), 'fichier'
        except (OSError, json.JSONDecodeError):
            pass
    return None, 'absent'


# ─────────────────────────────────────────────────────────────────────────────

def cmd_etat(args, cfg) -> int:
    etat, origine = _etat(cfg, args.port)
    if args.json:
        print(json.dumps(etat, ensure_ascii=False, indent=2) if etat else '{}')
        return 0 if etat else 4
    if etat is None:
        print(f"{ROUGE}SERVICE INJOIGNABLE{NORMAL} — ni page d'état sur le port "
              f"{args.port}, ni {cfg.chemin_etat}")
        print("  sudo systemctl status mx800.service")
        return 4

    productif = etat.get('productif') and etat.get('intervention')
    if etat.get('alerte'):
        print(f"{ORANGE}ATTENTION{NORMAL}  {etat['alerte']}")
    entete = (f"{VERT}ENREGISTREMENT EN COURS{NORMAL}" if productif
              else f"{ROUGE}PAS D'ENREGISTREMENT{NORMAL}")
    print(f"{entete}   {etat.get('site','?')} · salle {etat.get('salle','?')} "
          f"· état {etat.get('etat','?')}")
    if origine == 'fichier':
        print(f"{GRIS}  (service injoignable — état lu dans {cfg.chemin_etat}, "
              f"peut être périmé){NORMAL}")

    compteurs = etat.get('compteurs', {})
    lignes = [
        ("intervention",        etat.get('intervention') or '—'),
        ("débit",               f"{etat.get('debit_lignes_par_min', 0):g} lignes/min"),
        ("dernière écriture",   f"il y a {etat.get('silence_donnees_s')} s"
                                if etat.get('silence_donnees_s') is not None else '—'),
        ("moniteur",            f"{etat.get('moniteur_bed_label') or '?'} "
                                f"({etat.get('moniteur_ip') or '?'})"),
        ("courbes",             "négociées" if etat.get('courbes_negociees') else "non"),
        ("horloge",             f"{etat.get('horloge_source')} "
                                f"({'synchronisée' if etat.get('horloge_synchronisee') else 'NON SYNCHRONISÉE'})"),
        ("écart moniteur",      f"{etat.get('ecart_horloge_moniteur_s')} s"
                                if etat.get('ecart_horloge_moniteur_s') is not None else '—'),
        ("disque libre",        f"{etat.get('disque_libre_mo')} Mo"),
        ("lignes écrites",      compteurs.get('lignes_ecrites', 0)),
        ("coupures",            compteurs.get('aborts', 0) + compteurs.get('timeouts', 0)),
        ("lacunes",             compteurs.get('lacunes', 0)),
        *([("trames rejetées",   compteurs.get('trames_serie_rejetees', 0))]
          if cfg.serie else []),
        ("réassoc. forcées",    compteurs.get('reassociations_forcees', 0)),
    ]
    for etiquette, valeur in lignes:
        print(f"  {etiquette:<20} {valeur}")
    return 0 if productif else 1


def cmd_demarrer(args, cfg) -> int:
    reponse = _api('/api/demarrer', args.port, 'POST',
                   {'code': args.code} if args.code else {})
    if reponse is None:
        print(f"{ROUGE}Service injoignable{NORMAL} sur le port {args.port}.")
        return 4
    print(('' if reponse['ok'] else ROUGE) + reponse['message'] + NORMAL)
    return 0 if reponse['ok'] else 1


def cmd_arreter(args, cfg) -> int:
    reponse = _api('/api/arreter', args.port, 'POST')
    if reponse is None:
        print(f"{ROUGE}Service injoignable{NORMAL} sur le port {args.port}.")
        return 4
    print(('' if reponse['ok'] else ROUGE) + reponse['message'] + NORMAL)
    return 0 if reponse['ok'] else 1


def cmd_interventions(args, cfg) -> int:
    if not cfg.base.exists():
        print(f"aucune base : {cfg.base}")
        return 4
    conn = sqlite3.connect(f'file:{cfg.base}?mode=ro', uri=True)
    conn.row_factory = sqlite3.Row
    lignes = conn.execute("""
        SELECT i.code_recherche, i.debut_utc, i.fin_utc, i.demonstration,
               (SELECT count(*) FROM mesures m WHERE m.intervention_id = i.id) AS mesures,
               (SELECT count(*) FROM lacunes l WHERE l.intervention_id = i.id) AS lacunes,
               (SELECT count(*) FROM fichiers_courbes f WHERE f.intervention_id = i.id) AS courbes
        FROM interventions i ORDER BY i.id DESC LIMIT ?""", (args.limite,)).fetchall()
    purgees = _purgees(conn)
    if not lignes:
        print("aucune intervention enregistrée")
        return 0
    print(f"{'Code':<26}{'Début (UTC)':<26}{'État':<12}{'mesures':>9}"
          f"{'lacunes':>9}{'courbes':>9}")
    for l in lignes:
        etat = 'EN COURS' if l['fin_utc'] is None else 'terminée'
        if l['demonstration']:
            etat += ' DÉMO'
        if l['code_recherche'] in purgees:
            etat = 'sur clé'
        print(f"{l['code_recherche']:<26}{l['debut_utc'][:19]:<26}{etat:<12}"
              f"{l['mesures']:>9}{l['lacunes']:>9}{l['courbes']:>9}")
    if purgees:
        print(f"{GRIS}  « sur clé » : mesures et courbes copiées sur une clé USB puis "
              f"retirées du Pi (mx800 copier --supprimer){NORMAL}")
    conn.close()
    return 0


def _purgees(conn) -> set[str]:
    """Codes des interventions dont les données ont été retirées du Pi après copie."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='archives'").fetchone():
        return set()                      # base pas encore migrée
    return {r[0] for r in conn.execute(
        "SELECT i.code_recherche FROM archives a JOIN interventions i "
        "ON i.id = a.intervention_id WHERE a.purge_utc IS NOT NULL")}


def cmd_exporter(args, cfg) -> int:
    """
    Export d'une intervention en CSV. Format LARGE : une colonne par
    paramètre, ce qui est ce qu'on manipule en analyse — le format long de la
    base est un choix de stockage, pas d'exploitation.
    """
    if not cfg.base.exists():
        print(f"aucune base : {cfg.base}")
        return 4
    conn = sqlite3.connect(f'file:{cfg.base}?mode=ro', uri=True)
    conn.row_factory = sqlite3.Row
    interv = conn.execute("SELECT * FROM interventions WHERE code_recherche=?",
                          (args.code,)).fetchone()
    if interv is None:
        print(f"intervention inconnue : {args.code}")
        print("  mx800 interventions   pour la liste")
        return 1

    condition = "" if args.invalides else " AND valide = 1"
    if not conn.execute(f"SELECT 1 FROM mesures WHERE intervention_id = ?{condition} LIMIT 1",
                        (interv['id'],)).fetchone():
        if args.code in _purgees(conn):
            print(f"{args.code} a été copiée sur une clé USB puis retirée du Pi : "
                  f"ses données sont sur la clé")
        else:
            print(f"aucune mesure pour {args.code}"
                  + ("" if args.invalides else " (essayer --invalides)"))
        return 1

    destination = args.sortie or (cfg.exports_dir / f"{args.code}.csv")
    instants, parametres = X.ecrire_csv_large(conn, interv['id'], Path(destination),
                                              invalides=args.invalides)

    print(f"{instants} instants × {parametres} paramètres → {destination}")
    if not args.invalides:
        print(f"{GRIS}  mesures invalides exclues (état non nul, PIPG p. 77) — "
              f"--invalides pour les inclure{NORMAL}")
    if not args.nominatif:
        print(f"{GRIS}  export pseudonymisé : seul {args.code} identifie le patient. "
              f"--nominatif pour joindre l'identité.{NORMAL}")
    else:
        identites = sqlite3.connect(f'file:{cfg.base_identites}?mode=ro', uri=True)
        identites.row_factory = sqlite3.Row
        ligne = identites.execute("SELECT * FROM identites WHERE code_recherche=?",
                                  (args.code,)).fetchone()
        if ligne:
            ddn = ligne['date_naissance'] if 'date_naissance' in ligne.keys() else None
            print(f"{ORANGE}  IDENTITÉ : {ligne['nom']} {ligne['prenom']}"
                  f"{f', née/né le {ddn}' if ddn else ''} (ID {ligne['patient_id']}){NORMAL}")
            print(f"{ORANGE}  Ce fichier contient des données de santé nominatives.{NORMAL}")
        identites.close()

    courbes = conn.execute("SELECT chemin, octets FROM fichiers_courbes "
                           "WHERE intervention_id=?", (interv['id'],)).fetchall()
    for c in courbes:
        print(f"  courbes : {c['chemin']} ({(c['octets'] or 0) / 1e6:.1f} Mo)")
        print(f"            python3 -m outils.relire_courbes {c['chemin']}")
    conn.close()
    return 0


def _choisir_cle(args, cfg) -> tuple[Path, X.Cle | None] | int:
    """Renvoie (racine montée, clé) — clé None si --vers désigne un dossier."""
    if args.vers and Path(args.vers).is_dir():
        return Path(args.vers), None
    cles = X.cles_usb()
    if args.vers:
        cles = [c for c in cles if c.peripherique == str(args.vers)]
        if not cles:
            print(f"{ROUGE}{args.vers} n'est ni un dossier ni une clé USB en "
                  f"exFAT, FAT32 ou NTFS{NORMAL}")
            return 1
    if not cles:
        print(f"{ROUGE}aucune clé USB lisible (exFAT, FAT32 ou NTFS) n'est branchée{NORMAL}")
        print("  vérifier : lsblk -o NAME,SIZE,FSTYPE,TRAN")
        return 1
    if len(cles) > 1:
        print("plusieurs clés USB sont branchées, préciser laquelle :")
        for c in cles:
            print(f"  mx800 copier --vers {c.peripherique}    ({c.taille}, {c.format})")
        return 1
    cle = cles[0]
    # La clé ne doit pas être le volume où le service enregistre : la démonter
    # couperait l'acquisition.
    _, peripherique_donnees, _ = V.uuid_du_chemin(cfg.stockage.chemin)
    if peripherique_donnees == cle.peripherique:
        print(f"{ROUGE}{cle.peripherique} est le volume d'enregistrement du service : "
              f"les données y sont déjà{NORMAL}")
        return 1
    if cle.monte_sur and not X.demonter(cle.monte_sur):
        print(f"{ROUGE}{cle.peripherique} est montée sur {cle.monte_sur} et ne se "
              f"démonte pas (fichier ouvert ?){NORMAL}")
        return 1
    return X.monter(cle), cle


def cmd_copier(args, cfg) -> int:
    """
    Copie les interventions terminées sur une clé USB, relit la clé, puis —
    avec --supprimer — retire du Pi ce qui a été relu à l'identique.
    """
    if not cfg.base.exists():
        print(f"aucune base : {cfg.base}")
        return 4
    try:
        choix = _choisir_cle(args, cfg)
    except X.ErreurCopie as e:
        print(f"{ROUGE}{e}{NORMAL}")
        return 1
    if isinstance(choix, int):
        return choix
    racine, cle = choix
    if cle:
        print(f"clé {cle.peripherique} ({cle.taille}, {cle.format})")

    echecs = 0
    try:
        # Passe par Base : c'est elle qui amène le schéma à jour (table archives).
        B.Base(cfg.base).fermer()
        conn = sqlite3.connect(cfg.base, timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        purgees = _purgees(conn)
        a_copier = [i for i in X.interventions_terminees(conn, args.codes or None)
                    if i['code_recherche'] not in purgees]
        en_cours = conn.execute("SELECT code_recherche FROM interventions "
                                "WHERE fin_utc IS NULL").fetchall()
        for l in en_cours:
            print(f"{ORANGE}  {l[0]} : en cours, non copiée — « mx800 arreter » pour la "
                  f"clore, puis relancer{NORMAL}")
        if not a_copier:
            print("aucune intervention terminée à copier")
            return 0

        besoin = sum(c.stat().st_size for i in a_copier for c in X._courbes_de(conn, cfg, i))
        besoin += 250 * conn.execute(
            "SELECT count(*) FROM mesures WHERE intervention_id IS NOT NULL").fetchone()[0]
        libre = shutil.disk_usage(racine).free
        if besoin > libre:
            print(f"{ROUGE}place insuffisante sur la clé : {besoin / 1e6:.0f} Mo "
                  f"nécessaires, {libre / 1e6:.0f} Mo libres{NORMAL}")
            return 1

        copies = []
        for interv in a_copier:
            c = X.copier_intervention(cfg, conn, interv, racine,
                                      fat32=bool(cle and cle.format == 'vfat'),
                                      nominatif=not args.anonyme)
            copies.append(c)
        valables = [c for c in copies if not c.erreur]
        if not args.anonyme and valables:
            n = X.ecrire_identites(cfg, valables, racine, cfg.site.nom)
            print(f"{ORANGE}  identites.csv : {n} patient(s) — la clé contient des "
                  f"données de santé nominatives{NORMAL}")
        try:
            (racine / X.DOSSIER_RACINE).mkdir(exist_ok=True)
            (racine / X.DOSSIER_RACINE / 'LISEZMOI.txt').write_text(X.LISEZMOI, encoding='utf-8')
        except OSError:
            pass
        # Lecteur hors ligne (LIRE_LES_DONNEES.html) : toutes les interventions de
        # la clé, y compris celles copiées auparavant. Un échec ne compromet pas
        # la copie, qui est vérifiée ensuite indépendamment.
        try:
            from outils import lecteur
            print(f"{GRIS}  préparation du lecteur…{NORMAL}")
            n = lecteur.generer(racine, anonyme=args.anonyme, afficher=lambda _m: None)
            print(f"  lecteur : {n} intervention(s) — ouvrir {lecteur.NOM_PAGE} "
                  f"à la racine de la clé")
        except Exception as e:                    # noqa: BLE001
            print(f"{ORANGE}  lecteur non préparé : {e}{NORMAL}")

        # Relecture. Clé montée par nous : démontage puis remontage en lecture
        # seule, pour relire le support et non la mémoire du noyau.
        if cle:
            if not X.demonter(racine):
                print(f"{ROUGE}la clé ne se démonte pas : relecture impossible{NORMAL}")
                return 1
            racine = X.monter(cle, lecture_seule=True)
        else:
            os.sync()
        uuid_cle = cle.uuid if cle else V.uuid_du_chemin(racine)[0]

        for c in copies:
            if not c.erreur:
                X.verifier_copie(cfg, conn, c, racine)
            if not c.verifiee:
                echecs += 1
                print(f"  {ROUGE}ÉCHEC{NORMAL}   {c.code} : {c.erreur}")
                continue
            if not c.deja_presente or not conn.execute(
                    "SELECT 1 FROM archives WHERE intervention_id=? AND purge_utc IS NULL",
                    (c.intervention_id,)).fetchone():
                X.enregistrer_archive(conn, c, uuid_cle=uuid_cle)
            detail = (f"{c.comptes.get('mesures', 0)} mesures, "
                      f"{len(c.courbes_source)} fichier(s) de courbes")
            suffixe = " (déjà sur la clé)" if c.deja_presente else ""
            if args.supprimer:
                mesures, octets = X.purger(conn, c)
                suffixe += f" — retirée du Pi ({octets / 1e6:.1f} Mo de courbes)"
            print(f"  {VERT}vérifiée{NORMAL} {c.code} : {detail}{suffixe}")
        conn.close()
    except X.ErreurCopie as e:
        print(f"{ROUGE}{e}{NORMAL}")
        return 1
    finally:
        if cle:
            if X.demonter(X.POINT_MONTAGE):
                print(f"\nClé démontée : {VERT}vous pouvez la retirer.{NORMAL}")
            else:
                print(f"\n{ORANGE}la clé n'a pas pu être démontée : ne pas la retirer, "
                      f"lancer sudo umount {X.POINT_MONTAGE}{NORMAL}")
    if echecs:
        print(f"{ROUGE}{echecs} intervention(s) non vérifiée(s) : rien n'en a été "
              f"retiré du Pi. Relancer mx800 copier.{NORMAL}")
        return 1
    if not args.supprimer:
        print(f"{GRIS}  les données restent aussi sur le Pi — --supprimer pour les "
              f"en retirer après relecture de la clé{NORMAL}")
    return 0


def cmd_salle(args, cfg) -> int:
    """Sans argument : la salle actuelle. Avec un nom, ou « auto » : la change."""
    etat, _ = _etat(cfg, args.port)
    if args.nom is None:
        if cfg.site.salle:
            print(f"salle : {cfg.site.salle}  (nom imposé par « mx800 salle »)")
        else:
            actuelle = (etat or {}).get('salle') or 'inconnue tant qu\'aucun moniteur ne répond'
            print(f"salle : {actuelle}  (automatique : étiquette de lit du moniteur, "
                  f"ou MON-xxxxxx s'il n'en a pas)")
        if cfg.moniteur.bed_label:
            print(f"{ORANGE}épinglé : seul un moniteur étiqueté {cfg.moniteur.bed_label!r} "
                  f"est accepté — « mx800 salle auto » lève ce verrou{NORMAL}")
        print(f"{GRIS}  mx800 salle NOM    imposer un nom\n"
              f"  mx800 salle auto   revenir au nom du moniteur{NORMAL}")
        return 0

    nom = '' if args.nom.lower() == 'auto' else args.nom.strip()
    if cfg.base.exists() and not args.forcer:
        conn = sqlite3.connect(f'file:{cfg.base}?mode=ro', uri=True)
        ouverte = conn.execute("SELECT code_recherche FROM interventions "
                               "WHERE fin_utc IS NULL").fetchone()
        conn.close()
        if ouverte:
            print(f"{ROUGE}intervention {ouverte[0]} en cours{NORMAL} : changer la salle "
                  f"redémarre le service et y laisserait une lacune.\n"
                  f"  mx800 arreter, puis relancer — ou ajouter --forcer")
            return 1
    try:
        R.regler_salle(args.config, nom)
    except (R.ErreurReglage, OSError) as e:
        print(f"{ROUGE}{e}{NORMAL}")
        return 1
    print(f"salle : {nom}" if nom else "salle : automatique (celle du moniteur)")
    if nom:
        print(f"{GRIS}  ce nom reste en place si le Pi change de salle : le rechanger "
              f"alors, ou « mx800 salle auto »{NORMAL}")
    if R.redemarrer_service():
        print(f"{VERT}service redémarré{NORMAL} — vérifier avec mx800 etat")
        return 0
    print(f"{ORANGE}configuration écrite, mais le service n'a pas redémarré : "
          f"sudo systemctl restart {R.SERVICE}{NORMAL}")
    return 1


def cmd_liaison(args, cfg) -> int:
    """Sans argument : la liaison actuelle. Avec « lan » ou « serie » : la change."""
    ports = R.ports_serie()
    if args.genre is None:
        if cfg.serie:
            present = Path(cfg.liaison.port_serie).exists()
            print(f"liaison : série (port MIB/RS232 du moniteur)")
            print(f"  adaptateur   {cfg.liaison.port_serie}  "
                  + (f"{VERT}présent{NORMAL}" if present else f"{ROUGE}absent{NORMAL}"))
            print(f"  débit        {cfg.liaison.debit} bauds")
        else:
            print("liaison : réseau (LAN, prise eth0)")
        print("  adaptateurs USB-série branchés : "
              + (', '.join(ports) if ports else 'aucun'))
        print(f"{GRIS}  mx800 liaison serie [--port-serie /dev/...] [--debit 115200|19200]\n"
              f"  mx800 liaison lan{NORMAL}")
        return 0

    if cfg.base.exists() and not args.forcer:
        conn = sqlite3.connect(f'file:{cfg.base}?mode=ro', uri=True)
        ouverte = conn.execute("SELECT code_recherche FROM interventions "
                               "WHERE fin_utc IS NULL").fetchone()
        conn.close()
        if ouverte:
            print(f"{ROUGE}intervention {ouverte[0]} en cours{NORMAL} : changer de liaison "
                  f"redémarre le service et l'interromprait.\n"
                  f"  mx800 arreter, puis relancer — ou ajouter --forcer")
            return 1

    port_serie = args.port_serie or ''
    if args.genre == 'serie' and not port_serie:
        # Rien de précisé : on garde le port configuré s'il est branché, sinon
        # on prend l'adaptateur présent — s'il n'y en a qu'un, il n'y a pas à choisir.
        if not Path(cfg.liaison.port_serie).exists():
            if len(ports) == 1:
                port_serie = ports[0]
            elif len(ports) > 1:
                print(f"{ROUGE}plusieurs adaptateurs USB-série branchés{NORMAL} — préciser "
                      "lequel avec --port-serie :")
                for port in ports:
                    print(f"  {port}")
                return 1
    try:
        R.regler_liaison(args.config, args.genre, port_serie=port_serie,
                         debit=args.debit or 0)
    except (R.ErreurReglage, K.ErreurConfiguration, OSError) as e:
        print(f"{ROUGE}{e}{NORMAL}")
        return 1
    nouvelle = K.charger(args.config)
    if nouvelle.serie:
        print(f"liaison : série sur {nouvelle.liaison.port_serie}, "
              f"{nouvelle.liaison.debit} bauds")
        if not Path(nouvelle.liaison.port_serie).exists():
            print(f"{ORANGE}  adaptateur absent pour l'instant : le service attendra "
                  f"qu'on le branche{NORMAL}")
        print(f"{GRIS}  sur le moniteur : port MIB/RS232 en « Sorti1 » (DtOut1), "
              f"Export données sur « Fix {nouvelle.liaison.debit} »{NORMAL}")
        if cfg.moniteur.mac or cfg.moniteur.ip:
            print(f"{GRIS}  épinglage par MAC/IP levé : sans objet sur un câble série{NORMAL}")
    else:
        print("liaison : réseau (LAN, prise eth0)")
        reseau = R.etat_reseau()
        if not reseau['eth0'] or not reseau['dnsmasq']:
            print(f"{ORANGE}  eth0 ou dnsmasq n'est pas configuré : le moniteur n'obtiendra "
                  f"pas d'adresse — mx800 reseau --configurer{NORMAL}")
    if R.redemarrer_service():
        print(f"{VERT}service redémarré{NORMAL} — vérifier avec mx800 etat")
        return 0
    print(f"{ORANGE}configuration écrite, mais le service n'a pas redémarré : "
          f"sudo systemctl restart {R.SERVICE}{NORMAL}")
    return 1


def cmd_reseau(args, cfg) -> int:
    if args.configurer:
        return R.configurer_reseau()
    if cfg.serie:
        print(f"{GRIS}Ce Pi est en liaison série : le réseau moniteur ci-dessous ne sert "
              f"pas. Voir « mx800 liaison ».{NORMAL}")
    e = R.etat_reseau()
    oui, non = f"{VERT}oui{NORMAL}", f"{ROUGE}non{NORMAL}"
    print("Réseau moniteur (eth0)")
    print(f"  câble branché     {oui if e['cable'] else non}")
    print(f"  adresse du Pi     {' '.join(e['eth0']) or ROUGE + 'aucune' + NORMAL}")
    print(f"  dnsmasq (BOOTP)   {oui if e['dnsmasq'] else non}")
    print(f"  moniteurs Philips ayant reçu une adresse : {len(e['baux_philips'])}")
    for mac, ip in e['baux_philips']:
        print(f"    {mac}  {ip}")
    if not e['eth0'] or not e['dnsmasq']:
        print(f"\n{ORANGE}le moniteur ne peut pas obtenir d'adresse : "
              f"mx800 reseau --configurer{NORMAL}")
    print(f"{GRIS}  mx800 reseau --configurer   (re)configurer eth0 et dnsmasq\n"
          f"  mx800 moniteurs             les moniteurs qui répondent{NORMAL}")
    return 0


def cmd_moniteurs(args, cfg) -> int:
    if cfg.serie:
        print("Ce Pi est en liaison série : le moniteur est celui qui est au bout du "
              "câble.\n  mx800 etat      le moniteur connecté\n  mx800 liaison   "
              "l'adaptateur et le débit")
        return 0
    visibles = adressage.inventaire()
    if not visibles:
        print("aucun moniteur Philips visible sur eth0")
        print("  cat /var/lib/misc/dnsmasq.leases     baux attribués")
        print("  systemctl status dnsmasq            serveur DHCP/BOOTP")
        return 1
    attendue = (cfg.moniteur.mac or '').lower()
    print(f"{'MAC':<20}{'Adresse':<17}{'Origine':<16}")
    for mac, ip, origine in visibles:
        marque = f"  {VERT}<- configuré{NORMAL}" if mac == attendue else ''
        print(f"{mac:<20}{ip:<17}{origine:<16}{marque}")
    if attendue and attendue not in {m for m, _, _ in visibles}:
        print(f"\n{ROUGE}Le moniteur configuré ({attendue}) n'est pas visible.{NORMAL}")
        return 1
    return 0


def cmd_diagnostiquer(args, cfg) -> int:
    """Passe en revue tout ce qui peut empêcher l'acquisition de fonctionner."""
    problemes = []

    def verifier(libelle: str, ok: bool, detail: str = '', bloquant: bool = True,
                 explication: str = ''):
        """
        `detail` décrit la constatation, `explication` dit pourquoi c'est un
        problème — et n'apparaît donc que si c'en est un.
        """
        marque = f"{VERT}ok{NORMAL}" if ok else (f"{ROUGE}NON{NORMAL}" if bloquant
                                                 else f"{ORANGE}! {NORMAL}")
        texte = detail if ok or not explication else f"{detail} — {explication}".strip(' —')
        print(f"  [{marque}] {libelle}" + (f"  {GRIS}{texte}{NORMAL}" if texte else ''))
        if not ok and bloquant:
            problemes.append(libelle)

    print("Configuration")
    verifier("fichier lisible et valide", True, str(args.config))
    verifier("site et salle renseignés", bool(cfg.site.nom and cfg.site.salle),
             f"{cfg.site.nom} / {cfg.site.salle}")

    print("\nStockage")
    try:
        info = V.verifier(cfg.stockage.chemin, site=cfg.site.nom, salle=cfg.site.salle,
                          uuid_attendu=cfg.stockage.uuid)
        verifier("volume vérifié", True,
                 f"{info.peripherique or '?'} — {info.libre_mo} Mo libres")
        verifier("espace suffisant", info.libre_mo >= cfg.surveillance.seuil_disque_mo,
                 f"seuil {cfg.surveillance.seuil_disque_mo} Mo")
    except V.VolumeInvalide as e:
        verifier("volume vérifié", False, str(e))

    print("\nHorloge")
    from mx800.acquisition import _source_horloge
    source, synchro = _source_horloge()
    verifier("source de temps", source != 'aucune', source, bloquant=False,
             explication="ni RTC matériel ni NTP joignable")
    verifier("horloge synchronisée", synchro, source, bloquant=False,
             explication="sans synchronisation, les horodatages ne sont pas "
                         "défendables en recherche")
    if source == 'ntp':
        print(f"       {GRIS}NTP dépend d'une liaison vers l'extérieur. En salle, "
              f"sans elle et sans RTC, l'horloge dérivera.{NORMAL}")

    if cfg.serie:
        print("\nLiaison série")
        port = Path(cfg.liaison.port_serie)
        verifier("adaptateur USB-RS232 présent", port.exists(), str(port),
                 explication="le brancher ; « mx800 liaison » liste ceux qui sont vus")
        verifier("débit", True, f"{cfg.liaison.debit} bauds — le moniteur doit être sur "
                                f"« Fix {cfg.liaison.debit} », port en « Sorti1 »")
    else:
        print("\nRéseau")
        visibles = adressage.inventaire()
        verifier("moniteurs Philips visibles", bool(visibles),
                 f"{len(visibles)} sur eth0")
        try:
            adresse = adressage.resoudre(mac=cfg.moniteur.mac, ip=cfg.moniteur.ip)
            verifier("moniteur configuré résolu", True, adresse)
            joignable = subprocess.run(['ping', '-c1', '-W1', adresse],
                                       capture_output=True, timeout=5,
                                       check=False).returncode == 0
            verifier("moniteur joignable", joignable, adresse)
        except adressage.AdresseIntrouvable as e:
            verifier("moniteur configuré résolu", False, str(e))

    print("\nService")
    etat, origine = _etat(cfg, args.port)
    verifier("service joignable", origine == 'service', f"port {args.port}",
             bloquant=False, explication="service arrêté, ou page d'état désactivée")
    if etat:
        verifier("association établie",
                 etat.get('etat') in ('ASSOCIE', 'ACQUISITION'), etat.get('etat', '?'))
        verifier("enregistrement en cours", bool(etat.get('productif')),
                 etat.get('intervention') or 'aucune intervention', bloquant=False)
        verifier("aucune alerte", not etat.get('alerte'), etat.get('alerte') or '')
        if cfg.serie:
            rejets = etat.get('compteurs', {}).get('trames_serie_rejetees', 0)
            verifier("trames série intactes", rejets == 0, f"{rejets} rejetée(s)",
                     bloquant=False, explication="câble, débit ou masse à vérifier")

    print()
    if problemes:
        print(f"{ROUGE}{len(problemes)} problème(s) bloquant(s){NORMAL} : "
              + ', '.join(problemes))
        return 1
    print(f"{VERT}Aucun problème bloquant.{NORMAL}")
    return 0


# ─────────────────────────────────────────────────────────────────────────────

def principal(argv=None) -> int:
    ap = argparse.ArgumentParser(prog='mx800', description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--config', type=Path, default=K.CHEMIN_DEFAUT)
    ap.add_argument('--port', type=int, default=8080, help="port de la page d'état")
    ap.add_argument('--sans-couleur', action='store_true')
    sous = ap.add_subparsers(dest='commande', required=True)

    p = sous.add_parser('etat', help="est-ce que ça enregistre, là, maintenant ?")
    p.add_argument('--json', action='store_true')
    p.set_defaults(fonction=cmd_etat)

    p = sous.add_parser('demarrer', help="ouvrir une intervention")
    p.add_argument('code', nargs='?', help="code de recherche (sinon attribué)")
    p.set_defaults(fonction=cmd_demarrer)

    p = sous.add_parser('arreter', help="clore l'intervention en cours")
    p.set_defaults(fonction=cmd_arreter)

    p = sous.add_parser('interventions', help="ce qui a été enregistré")
    p.add_argument('--limite', type=int, default=20)
    p.set_defaults(fonction=cmd_interventions)

    p = sous.add_parser('exporter', help="sortir une intervention en CSV")
    p.add_argument('code')
    p.add_argument('--sortie', type=Path)
    p.add_argument('--invalides', action='store_true',
                   help="inclure les mesures dont l'état n'est pas nul")
    p.add_argument('--nominatif', action='store_true',
                   help="afficher l'identité du patient (données de santé)")
    p.set_defaults(fonction=cmd_exporter)

    p = sous.add_parser('copier', help="copier les interventions terminées sur une clé USB")
    p.add_argument('codes', nargs='*', help="codes à copier (défaut : toutes les terminées)")
    p.add_argument('--vers', help="clé (/dev/sda1) ou dossier déjà monté ; "
                                  "défaut : la clé USB branchée")
    p.add_argument('--supprimer', action='store_true',
                   help="retirer du Pi les mesures et courbes relues à l'identique sur la clé")
    # Par défaut l'identité accompagne les données (usage local, décision du
    # 01/12/2026). --nominatif reste accepté pour les scripts existants.
    p.add_argument('--anonyme', action='store_true',
                   help="ne joindre ni identites.csv ni la table patient des extraits")
    p.add_argument('--nominatif', action='store_true', help=argparse.SUPPRESS)
    p.set_defaults(fonction=cmd_copier)

    p = sous.add_parser('salle', help="voir ou changer le nom de la salle")
    p.add_argument('nom', nargs='?', help="nouveau nom, ou « auto » pour celui du moniteur")
    p.add_argument('--forcer', action='store_true',
                   help="changer même pendant une intervention")
    p.set_defaults(fonction=cmd_salle)

    p = sous.add_parser('liaison', help="voir ou changer la liaison : réseau ou port série")
    p.add_argument('genre', nargs='?', choices=('lan', 'serie'),
                   help="lan : prise réseau eth0 ; serie : port MIB/RS232 par adaptateur USB")
    p.add_argument('--port-serie', help="périphérique de l'adaptateur (défaut : celui qui est branché)")
    p.add_argument('--debit', type=int, choices=(19200, 115200),
                   help="débit du port série, comme sur le moniteur")
    p.add_argument('--forcer', action='store_true',
                   help="changer même pendant une intervention")
    p.set_defaults(fonction=cmd_liaison)

    p = sous.add_parser('reseau', help="état du réseau, ou sa (re)configuration")
    p.add_argument('--configurer', action='store_true',
                   help="eth0 en 192.168.100.1 et dnsmasq pour les moniteurs")
    p.set_defaults(fonction=cmd_reseau)

    p = sous.add_parser('moniteurs', help="quels moniteurs sont visibles")
    p.set_defaults(fonction=cmd_moniteurs)

    p = sous.add_parser('diagnostiquer', help="pourquoi ça ne marche pas")
    p.set_defaults(fonction=cmd_diagnostiquer)

    args = ap.parse_args(argv)
    _couleur(not args.sans_couleur)
    try:
        cfg = K.charger(args.config)
    except K.ErreurConfiguration as e:
        print(f"{ROUGE}{e}{NORMAL}", file=sys.stderr)
        return 2
    return args.fonction(args, cfg)


if __name__ == '__main__':
    raise SystemExit(principal())
