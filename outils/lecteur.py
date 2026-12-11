#!/usr/bin/env python3
"""
Lecteur hors ligne des données posées sur une clé USB par « mx800 copier ».

Produit, à la racine de la clé :

    LIRE_LES_DONNEES.html            la page : un double-clic l'ouvre dans
                                     Chrome, Edge, Safari ou Firefox, sur Mac
                                     ou PC, sans rien installer ni internet
    mx800/lecteur/catalogue.js       la liste des interventions (et l'identité
                                     des patients, sauf --anonyme)
    mx800/<SITE>/<CODE>/lecteur/     par intervention : résumé, numerics,
                                     courbes en morceaux de 5 minutes

Les données sont des fichiers .js et non .json : une page ouverte depuis le
disque (file://) ne peut pas lire de fichier par fetch(), mais peut charger un
script. Chaque fichier appelle MX800.recevoir(...).

Les courbes restent des entiers bruts (int16, base64) : la page applique la
calibration enregistrée. Leur heure vient du calage continu (format 2) ou, pour
les fichiers au format 1, du recalage par ouverture/fermeture du fichier
(outils.recaler_courbes) : courbes et numerics sont ainsi sur la même horloge.

La génération est incrémentale : une intervention dont les fichiers n'ont pas
changé (empreintes.sha256 identique) n'est pas régénérée.

    python3 -m outils.lecteur /media/cle            # toutes les interventions
    python3 -m outils.lecteur /media/cle --anonyme  # sans identités
    python3 -m outils.lecteur /media/cle --refaire  # tout régénérer
"""

from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import json
import logging
import shutil
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

log = logging.getLogger('mx800.lecteur')

VERSION_LECTEUR = 1
DOSSIER_RACINE = 'mx800'
NOM_PAGE = 'LIRE_LES_DONNEES.html'
DUREE_MORCEAU_S = 300.0
PAGE_SOURCE = Path(__file__).with_name('lecteur_page.html')

QUAL_INVALIDE = 0x01
QUAL_MANQUANT = 0x80

#: Libellés lisibles des ondes ; repli sur le nom brut.
LIBELLES_ONDES = {
    'NOM_ECG_ELEC_POTL_I': 'ECG I', 'NOM_ECG_ELEC_POTL_II': 'ECG II',
    'NOM_ECG_ELEC_POTL_III': 'ECG III', 'NOM_ECG_ELEC_POTL_AVR': 'ECG aVR',
    'NOM_ECG_ELEC_POTL_AVL': 'ECG aVL', 'NOM_ECG_ELEC_POTL_AVF': 'ECG aVF',
    'NOM_ECG_ELEC_POTL_V': 'ECG V', 'NOM_ECG_ELEC_POTL_V5': 'ECG V5',
    'NOM_ECG_ELEC_POTL': 'ECG (composé)',
    'NOM_PLETH': 'Pléth', 'NOM_PULS_OXIM_PLETH': 'Pléth',
    'NOM_PRESS_BLD_ART_ABP': 'PA invasive', 'NOM_PRESS_BLD_ART': 'PA invasive',
    'NOM_PRESS_BLD_ART_PULM': 'PAP', 'NOM_PRESS_BLD_VEN_CENT': 'PVC',
    'NOM_PRESS_BLD_AORT': 'P aortique', 'NOM_AWAY_CO2': 'CO2',
    'NOM_RESP': 'Respiration', 'NOM_EEG_ELEC_POTL_CRTX': 'EEG (BIS)',
}
UNITES = {4274: 'mV', 4275: 'µV', 512: '', 3872: 'mmHg', 4416: 'mmHg', 544: '%'}


def _iso_vers_ms(iso: str | None) -> float | None:
    if not iso:
        return None
    return datetime.fromisoformat(iso).timestamp() * 1000.0


def _js(nom_fichier: Path, genre: str, cle: str, donnees) -> int:
    """Écrit un fichier de données que la page charge par <script>."""
    texte = (f"MX800.recevoir({json.dumps(genre)},{json.dumps(cle)},"
             f"{json.dumps(donnees, ensure_ascii=False, separators=(',', ':'), allow_nan=False)});\n")
    nom_fichier.write_text(texte, encoding='utf-8')
    return len(texte)


def _nettoyer(valeur):
    """JSON strict : NaN et infinis deviennent null."""
    if isinstance(valeur, float) and not np.isfinite(valeur):
        return None
    return valeur


def _b64(tableau: np.ndarray) -> str:
    return base64.b64encode(np.ascontiguousarray(tableau).tobytes()).decode('ascii')


# ─── identités ──────────────────────────────────────────────────────────────

def lire_identites(dossier_site: Path, extrait: Path) -> dict[str, dict]:
    """identites.csv du site, complété par la table patient de l'extrait."""
    identites: dict[str, dict] = {}
    fichier = dossier_site / 'identites.csv'
    if fichier.is_file():
        with open(fichier, newline='', encoding='utf-8') as f:
            for ligne in csv.DictReader(f):
                identites[ligne.get('code_recherche', '')] = dict(ligne)
    try:
        conn = sqlite3.connect(f'file:{extrait}?mode=ro', uri=True)
        conn.row_factory = sqlite3.Row
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='patient'").fetchone():
            for l in conn.execute("SELECT * FROM patient"):
                identites.setdefault(l['code_recherche'], dict(l))
        conn.close()
    except sqlite3.Error:
        pass
    return identites


# ─── numerics ───────────────────────────────────────────────────────────────

def numerics(conn: sqlite3.Connection, intervention_id: int) -> dict:
    """
    Format colonnaire : un axe de temps commun (ms depuis t0), une liste de
    valeurs par paramètre alignée dessus (null quand absent ou invalide).
    """
    from mx800.protocole import parametres as P
    lignes = conn.execute(
        "SELECT ts_utc, physio_id, parametre, valeur, unite, valide FROM mesures "
        "WHERE intervention_id=? ORDER BY ts_utc", (intervention_id,)).fetchall()
    if not lignes:
        return {'t0': None, 't': [], 'parametres': []}
    instants = sorted({l[0] for l in lignes})
    index = {ts: i for i, ts in enumerate(instants)}
    t0 = _iso_vers_ms(instants[0])
    temps = [round(_iso_vers_ms(ts) - t0) for ts in instants]
    series: dict[tuple, dict] = {}
    for ts, physio, parametre, valeur, unite, valide in lignes:
        cle = (physio, unite)
        s = series.get(cle)
        if s is None:
            nom = (P.libelle_export(physio, unite) if physio in P.CATALOGUE
                   else (parametre or f'PHYSIO_{physio:04X}'))
            s = series[cle] = {'nom': nom, 'brut': parametre, 'physio_id': physio,
                               'valeurs': [None] * len(instants), 'n': 0, 'n_invalides': 0}
        if valide and valeur is not None and np.isfinite(valeur):
            s['valeurs'][index[ts]] = round(float(valeur), 3)
            s['n'] += 1
        else:
            s['n_invalides'] += 1
    params = sorted((s for s in series.values() if s['n'] > 0), key=lambda s: -s['n'])
    return {'t0': t0, 't': temps, 'parametres': params,
            'invalides_seuls': sorted(s['nom'] for s in series.values() if s['n'] == 0)}


# ─── courbes ────────────────────────────────────────────────────────────────

def _datation(f):
    """Datation d'un fichier : calage continu, ou recalage pour le format 1."""
    from mx800.stockage import datation as DT
    d = DT.depuis_fichier(f)
    if d.source == 'calage':
        return d, ('calage continu' if 'recalage_methode' not in f.attrs
                   else 'calage reconstruit')
    try:
        from outils.recaler_courbes import ancres
        info = ancres(f)
        r = np.array([info['r_debut'], info['r_fin']], dtype='f8')
        u = np.array([info['u_debut'], info['u_fin']], dtype='f8')
        if r[1] > r[0]:
            return (DT.Datation(source='calage', points=2, _reltime=r, _utc=u,
                                derive_s_par_h=info['derive_s_par_h'],
                                tps=float(f.attrs.get('ticks_par_seconde', 8000))),
                    'recalé (format 1, ±1 s)')
    except (KeyError, ValueError):
        pass
    if d.source == 'attributs':
        return d, 'calage unique (format 1, non corrigé)'
    return None, 'aucun calage'


def courbes(fichier_h5: Path, dossier: Path, prefixe: str, code: str = '') -> list[dict]:
    """
    Découpe chaque onde en morceaux de DUREE_MORCEAU_S. Chaque morceau porte :
    l'heure UTC (ms) du début de chaque bloc, les échantillons int16 bruts, la
    qualité (seulement si elle n'est pas toute nulle), et la calibration.
    """
    import h5py
    pistes = []
    with h5py.File(fichier_h5, 'r') as f:
        if 'signaux' not in f or not len(f['signaux']):
            return pistes
        datation, source_temps = _datation(f)
        if datation is None:
            log.warning("%s : aucun calage, courbes ignorées", fichier_h5.name)
            return pistes
        for nom in f['signaux']:
            jeu = f['signaux'][nom]
            temps = np.asarray(f['temps'][nom][:], dtype='i8')
            if not len(temps):
                continue
            n = int(jeu.attrs['taille_tableau'])
            freq = float(jeu.attrs['frequence_hz'])
            bruts = np.asarray(jeu[:], dtype='<i2')
            qualite = np.asarray(f['qualite'][nom][:], dtype='u1') & (QUAL_INVALIDE | QUAL_MANQUANT)
            cal = np.asarray(f['calibrations'][nom][:])
            debuts_ms = datation.utc_s(temps) * 1000.0
            unite = UNITES.get(int(jeu.attrs.get('unite', -1)), '')
            libelle = LIBELLES_ONDES.get(nom, str(jeu.attrs.get('label_nom', nom)))
            blocs_par_morceau = max(1, int(round(DUREE_MORCEAU_S * freq / n)))
            morceaux = []
            for k, i0 in enumerate(range(0, len(temps), blocs_par_morceau)):
                i1 = min(len(temps), i0 + blocs_par_morceau)
                t_blocs = debuts_ms[i0:i1]
                s = slice(i0 * n, i1 * n)
                q = qualite[s]
                # calibrations valides sur le morceau (la dernière avant son début incluse)
                cals = []
                for ligne in cal:
                    if ligne['reltime'] <= temps[i1 - 1]:
                        cals.append(ligne)
                avant = [c for c in cals if c['reltime'] <= temps[i0]]
                cals = ([avant[-1]] if avant else []) + [c for c in cals if c['reltime'] > temps[i0]]
                calib = [{'depuis_ms': _nettoyer(float(datation.utc_s(c['reltime']) * 1000.0)),
                          'bas_brut': int(c['bas_brut']), 'haut_brut': int(c['haut_brut']),
                          'bas': _nettoyer(float(c['bas_absolu'])),
                          'haut': _nettoyer(float(c['haut_absolu']))} for c in cals]
                nom_fichier = f"{prefixe}_{nom}_{k:04d}.js"
                donnees = {
                    't0': float(t_blocs[0]),
                    'blocs_ms': [round(float(x - t_blocs[0]), 2) for x in t_blocs],
                    'par_bloc': n, 'hz': freq,
                    'bruts': _b64(bruts[s]),
                    'qualite': _b64(q) if q.any() else None,
                    'calibrations': calib,
                }
                _js(dossier / nom_fichier, 'morceau', f"{code}/{nom_fichier}", donnees)
                morceaux.append({'fichier': nom_fichier, 't0': float(t_blocs[0]),
                                 't1': float(t_blocs[-1] + n / freq * 1000.0)})
            manquants = int((qualite & QUAL_MANQUANT).astype(bool).sum())
            invalides = int((qualite & QUAL_INVALIDE).astype(bool).sum())
            pistes.append({
                'canal': nom, 'libelle': libelle, 'unite': unite, 'hz': freq,
                'fichier_source': fichier_h5.name, 'datation': source_temps,
                'derive_s_par_h': _nettoyer(datation.derive_s_par_h),
                'echantillons': int(len(bruts)), 'manquants': manquants,
                'invalides': invalides, 'morceaux': morceaux,
            })
    return pistes


# ─── une intervention ───────────────────────────────────────────────────────

def _empreinte_dossier(dossier: Path) -> str:
    manifeste = dossier / 'empreintes.sha256'
    contenu = manifeste.read_bytes() if manifeste.is_file() else b''
    return hashlib.sha256(contenu + f"v{VERSION_LECTEUR}".encode()).hexdigest()[:16]


def generer_intervention(dossier: Path, *, refaire: bool = False) -> dict | None:
    """Prépare dossier/lecteur/. Renvoie l'entrée de catalogue (sans identité)."""
    extraits = sorted(dossier.glob('*.db'))
    if not extraits:
        return None
    extrait = extraits[0]
    sortie = dossier / 'lecteur'
    empreinte = _empreinte_dossier(dossier)
    resume_js = sortie / 'resume.js'
    marque = sortie / '.empreinte'
    if (not refaire and marque.is_file() and marque.read_text().strip() == empreinte
            and (sortie / 'entree.json').is_file()):
        return json.loads((sortie / 'entree.json').read_text(encoding='utf-8'))

    if sortie.exists():
        shutil.rmtree(sortie)
    sortie.mkdir(parents=True)
    conn = sqlite3.connect(f'file:{extrait}?mode=ro', uri=True)
    conn.row_factory = sqlite3.Row
    try:
        interv = conn.execute("SELECT * FROM interventions ORDER BY id LIMIT 1").fetchone()
        if interv is None:
            return None
        code = interv['code_recherche']
        num = numerics(conn, interv['id'])
        lacunes = [{k: _nettoyer(l[k]) for k in ('type', 'debut_utc', 'fin_utc', 'duree_s', 'detail')}
                   for l in conn.execute("SELECT * FROM lacunes WHERE intervention_id=? "
                                         "ORDER BY debut_utc", (interv['id'],))]
        sessions = [{k: _nettoyer(s[k]) for k in s.keys() if k in (
            'id', 'debut_utc', 'fin_utc', 'fin_motif', 'courbes_negociees', 'horloge_source',
            'horloge_synchronisee', 'ecart_horloge_s', 'git_commit', 'mode_operation',
            'moniteur_ip', 'bed_label')} for s in conn.execute("SELECT * FROM sessions ORDER BY debut_utc")]
    finally:
        conn.close()

    pistes = []
    for i, h5 in enumerate(sorted(p for p in dossier.glob('*.h5') if not p.stem.endswith('_recale'))):
        try:
            pistes.extend(courbes(h5, sortie, f"c{i}", code))
        except (OSError, KeyError, ValueError) as e:
            log.warning("%s : courbes illisibles (%s)", h5.name, e)

    # même onde sur plusieurs fichiers (reprise après coupure) : une seule piste
    fusion: dict[str, dict] = {}
    for p in sorted(pistes, key=lambda p: p['morceaux'][0]['t0'] if p['morceaux'] else 0):
        if p['canal'] in fusion:
            f = fusion[p['canal']]
            f['morceaux'] += p['morceaux']
            for k in ('echantillons', 'manquants', 'invalides'):
                f[k] += p[k]
            f['fichier_source'] += ', ' + p['fichier_source']
            if p['datation'] not in f['datation']:
                f['datation'] += ' / ' + p['datation']
        else:
            fusion[p['canal']] = p
    ordre = ('ECG', 'PRESS', 'PLETH', 'CO2', 'RESP', 'EEG')
    pistes = sorted(fusion.values(), key=lambda p: next(
        (i for i, cle in enumerate(ordre) if cle in p['canal']), len(ordre)))

    debut = _iso_vers_ms(interv['debut_utc'])
    fin = _iso_vers_ms(interv['fin_utc'])
    _js(sortie / 'numerics.js', 'numerics', code, num)
    resume = {
        'code': code, 'site': interv['site'], 'salle': interv['salle'],
        'debut_ms': debut, 'fin_ms': fin, 'ouverture': interv['ouverture'],
        'courbes': pistes, 'lacunes': lacunes, 'sessions': sessions,
        'invalides_seuls': num.get('invalides_seuls', []),
    }
    _js(resume_js, 'resume', code, resume)
    entree = {
        'code': code, 'site': interv['site'], 'salle': interv['salle'],
        'debut_ms': debut, 'fin_ms': fin,
        'n_parametres': len(num['parametres']),
        'ondes': [p['libelle'] for p in pistes],
        'n_lacunes': len([l for l in lacunes if l['type'] != 'saut_horloge']),
        'chemin': None,   # rempli par l'appelant, relatif à la page
    }
    (sortie / 'entree.json').write_text(json.dumps(entree, ensure_ascii=False), encoding='utf-8')
    marque.write_text(empreinte)
    return entree


# ─── la clé entière ─────────────────────────────────────────────────────────

def generer(racine: Path, *, anonyme: bool = False, refaire: bool = False,
            afficher=print) -> int:
    """Prépare le lecteur pour toutes les interventions de la clé. Renvoie leur nombre."""
    racine = Path(racine)
    base = racine / DOSSIER_RACINE
    if not base.is_dir():
        raise FileNotFoundError(f"pas de dossier {DOSSIER_RACINE}/ sur {racine}")
    catalogue = []
    for dossier_site in sorted(p for p in base.iterdir() if p.is_dir() and p.name != 'lecteur'):
        for dossier in sorted(p for p in dossier_site.iterdir() if p.is_dir()):
            try:
                entree = generer_intervention(dossier, refaire=refaire)
            except Exception as e:                       # une intervention ne bloque pas les autres
                log.exception("lecteur : %s", dossier.name)
                afficher(f"  lecteur : {dossier.name} ignorée ({e})")
                continue
            if entree is None:
                continue
            entree['chemin'] = (dossier / 'lecteur').relative_to(racine).as_posix()
            if not anonyme:
                extrait = next(iter(sorted(dossier.glob('*.db'))), None)
                ident = lire_identites(dossier_site, extrait).get(entree['code']) if extrait else None
                if ident:
                    entree['patient'] = {k: ident.get(k) or '' for k in (
                        'patient_id', 'nom', 'prenom', 'date_naissance', 'sexe')}
            catalogue.append(entree)
            afficher(f"  lecteur : {entree['code']} prêt")
    catalogue.sort(key=lambda e: e.get('debut_ms') or 0, reverse=True)
    (base / 'lecteur').mkdir(exist_ok=True)
    _js(base / 'lecteur' / 'catalogue.js', 'catalogue', 'catalogue', {
        'genere_utc': datetime.now(timezone.utc).isoformat(timespec='seconds'),
        'version': VERSION_LECTEUR, 'nominatif': not anonyme,
        'interventions': catalogue})
    shutil.copyfile(PAGE_SOURCE, racine / NOM_PAGE)
    return len(catalogue)


def principal(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Prépare le lecteur hors ligne sur une clé")
    ap.add_argument('racine', type=Path, help="racine de la clé (celle qui contient mx800/)")
    ap.add_argument('--anonyme', action='store_true', help="ne pas inclure les identités")
    ap.add_argument('--refaire', action='store_true', help="tout régénérer")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format='%(levelname)s %(message)s')
    try:
        n = generer(args.racine, anonyme=args.anonyme, refaire=args.refaire)
    except FileNotFoundError as e:
        print(e, file=sys.stderr)
        return 1
    print(f"{n} intervention(s) — ouvrir {args.racine / NOM_PAGE}")
    return 0


if __name__ == '__main__':
    raise SystemExit(principal())
