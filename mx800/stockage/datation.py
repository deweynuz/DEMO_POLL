"""
Datation des blocs de courbes : RelativeTime du moniteur -> heure UTC.

Le poll result ne porte pas d'heure absolue (PIPG p. 62). Chaque bloc n'a que
son RelativeTime (ticks de 1/8 ms). Deux sources de calage existent :

  format 2 — le jeu /calage : couples (RelativeTime reçu, heure du Pi,
    horloge monotone) relevés toutes les 10 s. On interpole entre ces points,
    ce qui absorbe la dérive de l'horloge relative du moniteur (2 à 3 s/h
    mesurés en décembre 2026). Les sauts d'heure du Pi sont neutralisés :
    toutes les heures sont ramenées sur la DERNIÈRE heure connue du Pi par
    l'horloge monotone, qui ne saute jamais.

  format 1 — un calage unique, pris à l'association (attributs calage_*). La
    dérive n'est pas corrigée, et un saut d'heure du Pi après l'association
    n'est pas vu. Les fichiers reconstruits par outils.recaler_courbes portent
    un /calage et relèvent du premier cas.

Les heures produites sont celles du Pi, comme les numerics de mx800.db : c'est
ce qui permet d'aligner courbes et numerics.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import numpy as np

TICKS_PAR_SECONDE = 8000
SEUIL_SAUT_S = 2.0


@dataclass
class Datation:
    source: str                       # 'calage' | 'attributs' | 'aucune'
    points: int = 0
    derive_s_par_h: float | None = None
    sauts_s: list[float] = field(default_factory=list)
    _reltime: np.ndarray | None = None
    _utc: np.ndarray | None = None
    _origine: tuple[int, float] | None = None   # format 1 : (reltime, utc_s)
    tps: float = TICKS_PAR_SECONDE

    def utc_s(self, reltime) -> np.ndarray:
        """Heure UTC (secondes Unix) de un ou plusieurs RelativeTime."""
        r = np.asarray(reltime, dtype='f8')
        if self.source == 'calage':
            if len(self._reltime) == 1:
                return self._utc[0] + (r - self._reltime[0]) / self.tps
            # interpolation entre points ; extrapolation linéaire aux bords
            interne = np.interp(r, self._reltime, self._utc)
            pente_d = ((self._utc[1] - self._utc[0]) / (self._reltime[1] - self._reltime[0]))
            pente_f = ((self._utc[-1] - self._utc[-2]) / (self._reltime[-1] - self._reltime[-2]))
            avant = r < self._reltime[0]
            apres = r > self._reltime[-1]
            interne = np.where(avant, self._utc[0] + (r - self._reltime[0]) * pente_d, interne)
            interne = np.where(apres, self._utc[-1] + (r - self._reltime[-1]) * pente_f, interne)
            return interne
        if self.source == 'attributs':
            r0, u0 = self._origine
            return u0 + (r - r0) / self.tps
        raise ValueError("fichier sans calage : seuls des temps relatifs sont disponibles")

    def iso(self, reltime: int) -> str:
        return (datetime.fromtimestamp(float(self.utc_s(reltime)), tz=timezone.utc)
                .isoformat(timespec='milliseconds'))


def depuis_fichier(f) -> Datation:
    """Construit la datation d'un fichier h5py ouvert."""
    a = f.attrs
    tps = float(a.get('ticks_par_seconde', TICKS_PAR_SECONDE))

    if 'calage' in f and f['calage'].shape[0] >= 1:
        cal = f['calage'][:]
        cal = cal[np.argsort(cal['reltime'], kind='stable')]
        decalage = cal['utc_s'] - cal['monotone_s']
        sauts = [float(x) for x in np.diff(decalage) if abs(x) >= SEUIL_SAUT_S]
        # tout ramener sur la dernière heure connue du Pi
        utc = cal['monotone_s'] + decalage[-1]
        reltime = cal['reltime'].astype('f8')
        # points de même RelativeTime (point forcé lors d'un saut) : garder le dernier
        _, derniers = np.unique(reltime[::-1], return_index=True)
        garder = np.sort(len(reltime) - 1 - derniers)
        reltime, utc = reltime[garder], utc[garder]
        derive = None
        if len(reltime) >= 2 and reltime[-1] - reltime[0] > 60 * tps:
            pente = np.polyfit((reltime - reltime[0]) / tps, utc - utc[0], 1)[0]
            derive = (pente - 1.0) * 3600.0
        return Datation(source='calage', points=len(reltime), derive_s_par_h=derive,
                        sauts_s=sauts, _reltime=reltime, _utc=utc, tps=tps)

    r0 = int(a.get('calage_moniteur_reltime', -1))
    dt = str(a.get('calage_moniteur_datetime_utc', ''))
    ecart = float(a.get('calage_ecart_horloge_s', float('nan')))
    if r0 >= 0 and dt and not np.isnan(ecart):
        try:
            heure_pi = datetime.fromisoformat(dt) - timedelta(seconds=ecart)
        except ValueError:
            return Datation(source='aucune', tps=tps)
        return Datation(source='attributs', points=1,
                        _origine=(r0, heure_pi.timestamp()), tps=tps)
    return Datation(source='aucune', tps=tps)
