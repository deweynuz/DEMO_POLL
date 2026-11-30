"""
Essai complet du module sur la liaison série, sans rien installer.

Lance la VRAIE boucle d'acquisition (association, numerics, courbes,
stockage) contre le moniteur branché sur l'adaptateur USB-RS232, pendant
quelques dizaines de secondes, puis affiche ce qui a été enregistré.

Sert à valider la chaîne depuis un ordinateur portable avant de passer au Pi :

    python3 -m outils.essai_serie                # numerics, 30 s
    python3 -m outils.essai_serie --courbes      # avec les courbes
    python3 -m outils.essai_serie --duree 120 --port /dev/cu.usbserial-XXXX

Ce n'est PAS le service : pas de systemd, pas de watchdog, pas de page d'état,
pas de vérification du volume. Les données vont dans ~/mx800-essai/ et ne
contiennent aucun nom de patient (l'ouverture automatique sur admission est
désactivée ; l'enregistrement est démarré à la main, sous le code ESSAI-0001).
"""

from __future__ import annotations

import argparse
import glob
import logging
import sys
import time
import types
from datetime import datetime
from pathlib import Path

# Le service exige Python 3.11 (tomllib) et h5py. Un portable n'a pas toujours
# l'un ni l'autre : on s'en passe ici, l'essai ne lit pas de fichier TOML et
# peut tourner sans courbes.
try:
    import tomllib  # noqa: F401
except ImportError:
    _faux = types.ModuleType('tomllib')
    _faux.TOMLDecodeError = ValueError
    _faux.loads = lambda _texte: {}
    sys.modules['tomllib'] = _faux

COURBES_POSSIBLES = True
try:
    import h5py  # noqa: F401
    import numpy  # noqa: F401
except ImportError:
    COURBES_POSSIBLES = False

    class _Factice(types.ModuleType):
        """Remplaçant inerte : le stockage des courbes s'importe, sans servir."""
        def __getattr__(self, nom):
            if nom.startswith('__'):
                raise AttributeError(nom)
            return _Factice(nom)

        def __call__(self, *args, **kwargs):
            return _Factice('resultat')

    for _nom in ('h5py', 'numpy'):
        sys.modules[_nom] = _Factice(_nom)

from mx800 import acquisition as ACQ          # noqa: E402
from mx800.config import valider              # noqa: E402
from mx800.etat import RapporteurEtat         # noqa: E402
from mx800.machine import Etat                # noqa: E402
from mx800.stockage.base import Base          # noqa: E402

ONDES = ['NOM_ECG_ELEC_POTL_II', 'NOM_PLETH', 'NOM_PRESS_BLD_ART_ABP',
         'NOM_PRESS_BLD_ART', 'NOM_AWAY_CO2']


def _port_par_defaut() -> str:
    ports = sorted(glob.glob('/dev/cu.usbserial*') + glob.glob('/dev/ttyUSB*'))
    if not ports:
        sys.exit("Aucun adaptateur USB-série trouvé. Est-il branché ? "
                 "Sinon, préciser --port.")
    return ports[0]


def principal(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Essai du module en liaison série")
    ap.add_argument('--port', help="périphérique série (défaut : le premier trouvé)")
    ap.add_argument('--debit', type=int, default=115200, choices=(19200, 115200))
    ap.add_argument('--duree', type=float, default=30.0,
                    help="durée d'enregistrement en secondes (défaut 30)")
    ap.add_argument('--courbes', action='store_true', help="enregistrer aussi les courbes")
    ap.add_argument('--bavard', action='store_true', help="journal détaillé")
    args = ap.parse_args(argv)

    logging.basicConfig(level=logging.INFO if args.bavard else logging.WARNING,
                        format='%(asctime)s %(levelname)-7s %(message)s')
    courbes = args.courbes
    if courbes and not COURBES_POSSIBLES:
        print("Courbes demandées mais h5py n'est pas installé : essai en numerics "
              "seuls.\n  (pour les courbes : python3 -m pip install h5py numpy)\n")
        courbes = False

    port = args.port or _port_par_defaut()
    dossier = Path.home() / 'mx800-essai' / datetime.now().strftime('%Y%m%d-%H%M%S')
    dossier.mkdir(parents=True)

    cfg = valider({
        'site': {'nom': 'ESSAI'},
        'liaison': {'type': 'serie', 'port_serie': port, 'debit': args.debit},
        'acquisition': {'intervention_auto': False, 'refuser_mode_demo': False,
                        'courbes': courbes, 'ondes': ONDES if courbes else []},
        'surveillance': {'silence_donnees_s': 20.0},
        'stockage': {'chemin': str(dossier)},
        'etat': {'chemin': str(dossier / 'status.json')},
    })
    cfg.courbes_dir.mkdir(exist_ok=True)

    base = Base(cfg.base, version_module='essai')
    rapporteur = RapporteurEtat(cfg.chemin_etat, site=cfg.site.nom, salle='')
    acq = ACQ.Acquisition(cfg, base, rapporteur, consulter_arp=False)
    compteurs = rapporteur.etat.compteurs

    print(f"Port     : {port}, {args.debit} bauds")
    print(f"Courbes  : {'oui' if courbes else 'non'}")
    print(f"Données  : {dossier}\n")
    print("Connexion au moniteur...")

    acq.ouvrir_liaison()
    verdict = 1
    try:
        fin = time.monotonic() + 25.0
        while acq.machine.etat is not Etat.ASSOCIE and time.monotonic() < fin:
            acq.tick()
        if acq.machine.etat is not Etat.ASSOCIE:
            print("\nÉCHEC : le moniteur n'a pas accepté la connexion en 25 s.")
            print("Relancer avec --bavard pour voir le détail. Si un essai vient "
                  "d'avoir lieu, attendre 15 s : le moniteur n'accepte qu'une "
                  "connexion à la fois.")
            return 1

        print(f"Connecté. Lit annoncé par le moniteur : {acq.bed_label or '(aucun)'}")
        if courbes:
            print("Courbes négociées avec le moniteur : "
                  f"{'oui' if acq.courbes_negociees else 'NON'}")
        acq.demarrer_intervention('ESSAI-0001', courbes=courbes)
        print(f"Enregistrement pendant {args.duree:.0f} s...\n")

        debut = time.monotonic()
        prochain = debut + 5.0
        while time.monotonic() - debut < args.duree:
            acq.tick()
            if time.monotonic() >= prochain:
                prochain += 5.0
                print(f"  {time.monotonic() - debut:4.0f} s  état {acq.machine.etat}"
                      f"  ·  {compteurs.lignes_ecrites} mesures"
                      + (f"  ·  {compteurs.resultats_ondes} blocs de courbes"
                         if courbes else "")
                      + f"  ·  {compteurs.trames_serie_rejetees} trames rejetées")

        acq.arreter_intervention()

        lignes = base.conn.execute(
            "SELECT COALESCE(parametre, printf('0x%04X', physio_id)) AS nom, "
            "COUNT(*) AS n, MAX(ts_utc) AS dernier FROM mesures "
            "WHERE valide = 1 GROUP BY physio_id ORDER BY nom").fetchall()
        print("\nParamètres valides enregistrés :")
        if not lignes:
            print("  aucun")
        for ligne in lignes:
            valeur = base.conn.execute(
                "SELECT valeur FROM mesures WHERE COALESCE(parametre, "
                "printf('0x%04X', physio_id)) = ? AND valide = 1 "
                "ORDER BY ts_utc DESC LIMIT 1", (ligne['nom'],)).fetchone()
            print(f"  {ligne['nom']:<16} {ligne['n']:>5} valeurs   "
                  f"dernière : {round(valeur['valeur'], 2)}")

        fichiers = base.conn.execute(
            "SELECT chemin, octets, canaux FROM fichiers_courbes").fetchall()
        for fichier in fichiers:
            print(f"\nFichier de courbes : {fichier['chemin']}")
            print(f"  {fichier['octets']} octets, canaux : {fichier['canaux'] or 'aucun'}")

        lacunes = base.conn.execute(
            "SELECT type, detail FROM lacunes").fetchall()
        if lacunes:
            print("\nLacunes signalées :")
            for lacune in lacunes:
                print(f"  {lacune['type']} — {lacune['detail']}")

        print(f"\nTotal : {compteurs.lignes_ecrites} mesures écrites, "
              f"{compteurs.trames_serie_rejetees} trames série rejetées, "
              f"{compteurs.erreurs_decodage} erreurs de décodage.")
        if compteurs.lignes_ecrites:
            print("RÉSULTAT : le module enregistre par la liaison série.")
            verdict = 0
        else:
            print("RÉSULTAT : connecté, mais aucune mesure écrite. Le moniteur "
                  "affiche-t-il des valeurs ?")
    except KeyboardInterrupt:
        print("\nInterrompu.")
    finally:
        acq.fermer("fin de l'essai")
        base.fermer()
    return verdict


if __name__ == '__main__':
    raise SystemExit(principal())
