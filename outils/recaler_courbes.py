#!/usr/bin/env python3
"""
Recalage après coup des fichiers de courbes au format 1.

Les fichiers écrits avant le 03/12/2026 n'ont qu'un calage, pris à
l'association. Deux défauts en découlent (exports du 01-02/12/2026) :

  - un saut d'heure du Pi APRÈS l'association n'est pas vu. Le 02/12, la
    synchro NTP a avancé l'heure de 88 s : les courbes des interventions 0006
    et 0007 étaient décalées de 86 et 99 s par rapport aux numerics ;
  - la dérive de l'horloge relative du moniteur (2 à 3 s/h) n'est pas corrigée.

L'outil ne touche JAMAIS au fichier d'origine. Il écrit une copie
`<nom>_recale.h5` qui reçoit :

  - un jeu /calage reconstruit à partir de deux ancres prises en heure du Pi,
    la même horloge que les numerics :
      ouverture  : le premier bloc commence DECALAGE_DEBUT_S après l'ouverture
                   du fichier (attribut debut_utc). Mesuré entre 0,9 et 2,5 s
                   sur les fichiers où le calage était juste ;
      fermeture  : le dernier bloc se termine juste avant la fermeture
                   (attribut fin_utc) ;
    la pente entre les deux ancres absorbe la dérive. Si elle est invraisemblable
    (plus de DERIVE_MAX_S_PAR_H), seule l'ancre d'ouverture est gardée ;
  - un canal de qualité nettoyé : les bits pacemaker / défib / saturation /
    QRS, non fiables en format 1, sont effacés. « invalide » et « MANQUANT »
    sont conservés.

Incertitude : environ ±1 s sur la position absolue, à comparer aux 86-99 s
d'erreur corrigés. Les attributs recalage_* de la copie la consignent.

    python3 -m outils.recaler_courbes /media/cle/HEGP-*/*.h5
    python3 -m outils.recaler_courbes FICHIER.h5 --sortie /tmp/recales
"""

from __future__ import annotations

import argparse
import hashlib
import shutil
import sys
from datetime import datetime
from pathlib import Path

import h5py
import numpy as np

from mx800.protocole import constantes as C
from mx800.stockage import datation as DT

DECALAGE_DEBUT_S = 1.5
INCERTITUDE_S = 1.0
DERIVE_MAX_S_PAR_H = 10.0
BITS_NON_FIABLES = C.QUAL_PACEMAKER | C.QUAL_DEFIB | C.QUAL_SATURATION | C.QUAL_QRS

_TYPE_CALAGE = np.dtype([('reltime', '<i8'), ('utc_s', '<f8'), ('monotone_s', '<f8')])


def _sha256(chemin: Path) -> str:
    h = hashlib.sha256()
    with open(chemin, 'rb') as flux:
        for morceau in iter(lambda: flux.read(1 << 20), b''):
            h.update(morceau)
    return h.hexdigest()


def ancres(f) -> dict:
    """Calcule les deux ancres et la pente. Ne modifie rien."""
    a = f.attrs
    tps = float(a.get('ticks_par_seconde', C.TICKS_PAR_SECONDE))
    canaux = [n for n in f['signaux'] if f['temps'][n].shape[0]]
    if not canaux:
        raise ValueError("aucun bloc dans ce fichier")
    debut = datetime.fromisoformat(str(a['debut_utc'])).timestamp()
    fin = datetime.fromisoformat(str(a['fin_utc'])).timestamp() if a.get('fin_utc') else None

    r_debut = min(int(f['temps'][n][0]) for n in canaux)
    fins = []
    for n in canaux:
        jeu = f['signaux'][n]
        duree_bloc = int(jeu.attrs['taille_tableau']) * int(jeu.attrs['periode_echantillonnage_ticks'])
        fins.append(int(f['temps'][n][-1]) + duree_bloc)
    r_fin = max(fins)

    u_debut = debut + DECALAGE_DEBUT_S
    resultat = {'r_debut': r_debut, 'u_debut': u_debut, 'r_fin': r_fin, 'u_fin': None,
                'derive_s_par_h': None, 'methode': 'ouverture seule, pente nominale'}
    duree_rel = (r_fin - r_debut) / tps
    if fin is not None and duree_rel > 600:
        pente = (fin - u_debut) / duree_rel
        derive = (pente - 1.0) * 3600.0
        if abs(derive) <= DERIVE_MAX_S_PAR_H:
            resultat.update(u_fin=fin, derive_s_par_h=derive,
                            methode='ancres ouverture et fermeture du fichier')
        else:
            resultat['rejet'] = (f"pente ouverture-fermeture invraisemblable "
                                 f"({derive:+.1f} s/h) : fermeture ignorée")
    if resultat['u_fin'] is None:
        resultat['u_fin'] = u_debut + duree_rel

    # décalage par rapport au calage d'origine (format 1), pour information
    ancienne = DT.depuis_fichier(f)
    if ancienne.source == 'attributs':
        resultat['correction_s'] = u_debut - float(ancienne.utc_s(r_debut))
    return resultat


def recaler(source: Path, dossier_sortie: Path | None = None, *,
            ecraser: bool = False) -> tuple[Path, dict]:
    dossier_sortie = dossier_sortie or source.parent
    dossier_sortie.mkdir(parents=True, exist_ok=True)
    cible = dossier_sortie / f"{source.stem}_recale.h5"
    if cible.exists() and not ecraser:
        raise FileExistsError(f"{cible} existe déjà (--ecraser pour le remplacer)")

    with h5py.File(source, 'r') as f:
        if int(f.attrs.get('version_format', 1)) >= 2 or 'calage' in f:
            raise ValueError("fichier déjà au format 2 : il porte son propre calage")
        if not f.attrs.get('fin_utc'):
            raise ValueError("fichier non fermé (pas de fin_utc) : à recaler après "
                             "la fin de l'intervention")
        info = ancres(f)

    empreinte_source = _sha256(source)
    shutil.copyfile(source, cible)
    with h5py.File(cible, 'r+') as f:
        cal = np.array([(info['r_debut'], info['u_debut'], info['u_debut']),
                        (info['r_fin'], info['u_fin'], info['u_fin'])], dtype=_TYPE_CALAGE)
        jeu = f.create_dataset('calage', data=cal, maxshape=(None,))
        jeu.attrs['note'] = ("Calage RECONSTRUIT après coup (outils.recaler_courbes), "
                             "à partir des heures d'ouverture et de fermeture du fichier.")
        effaces = {}
        for nom in f['qualite']:
            q = f['qualite'][nom]
            valeurs = q[:]
            touches = int((valeurs & BITS_NON_FIABLES).astype(bool).sum())
            if touches:
                q[:] = valeurs & np.uint8(~BITS_NON_FIABLES & 0xFF)
            effaces[nom] = touches
        a = f.attrs
        a['qualite_nettoyee'] = True
        a['recalage_methode'] = info['methode']
        a['recalage_incertitude_s'] = INCERTITUDE_S
        a['recalage_derive_s_par_h'] = (np.nan if info['derive_s_par_h'] is None
                                        else info['derive_s_par_h'])
        a['recalage_correction_s'] = info.get('correction_s', np.nan)
        a['recalage_source'] = source.name
        a['recalage_source_sha256'] = empreinte_source
        a['recalage_bits_effaces'] = ','.join(f"{n}={k}" for n, k in effaces.items())
    if _sha256(source) != empreinte_source:
        raise RuntimeError(f"{source} a changé pendant le recalage — copie à refaire")
    info['effaces'] = effaces
    info['cible'] = cible
    return cible, info


def principal(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Recalage des courbes au format 1 (copie)")
    ap.add_argument('fichiers', type=Path, nargs='+')
    ap.add_argument('--sortie', type=Path, help="dossier des copies (défaut : à côté)")
    ap.add_argument('--ecraser', action='store_true', help="remplacer une copie existante")
    args = ap.parse_args(argv)
    code = 0
    for source in args.fichiers:
        if source.stem.endswith('_recale'):
            continue
        try:
            cible, info = recaler(source, args.sortie, ecraser=args.ecraser)
        except (ValueError, FileExistsError, OSError, KeyError) as e:
            print(f"{source.name} : ignoré — {e}", file=sys.stderr)
            code = 1
            continue
        correction = info.get('correction_s')
        derive = info['derive_s_par_h']
        print(f"{source.name}")
        print(f"  -> {cible.name}")
        print(f"     {info['methode']}"
              + (f", dérive {derive:+.1f} s/h" if derive is not None else ""))
        if 'rejet' in info:
            print(f"     {info['rejet']}")
        if correction is not None:
            print(f"     décalage corrigé au début : {correction:+.1f} s (± {INCERTITUDE_S:.0f} s)")
        nettoyes = {n: k for n, k in info['effaces'].items() if k}
        if nettoyes:
            print("     marques non fiables effacées : "
                  + ', '.join(f"{n} {k}" for n, k in nettoyes.items()))
    return code


if __name__ == '__main__':
    raise SystemExit(principal())
