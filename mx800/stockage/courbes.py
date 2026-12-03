"""
Écriture des courbes en HDF5.

Choix structurants, chacun motivé :

  int16 BRUTS, jamais calibrés à la volée. ScaleRangeSpec16 appartient au
  contexte DYNAMIQUE (PIPG p. 86) : sans le drapeau STATIC_SCALE, la
  calibration peut changer en cours d'acquisition. L'appliquer à la volée en
  perdant ses bornes rendrait le signal irrécupérable. Elle est donc stockée
  horodatée, dans son propre jeu de données, et appliquée à la relecture.

  Canal de QUALITÉ parallèle, un octet par échantillon. Un échantillon
  invalide, un spike de pacemaker ou une saturation de capteur ne doivent
  jamais être stockés comme une valeur physiologique ordinaire (PIPG p. 83-84).

  Axe temporel CONTINU. Quand des résultats manquent, les échantillons absents
  sont écrits — marqués QUAL_MANQUANT — plutôt que sautés. L'indice reste
  proportionnel au temps, et un trou se voit dans le canal de qualité au lieu
  de se dissimuler dans un décalage.

  Le temps de chaque bloc de 256 ms est conservé tel que le moniteur l'a émis
  (RelativeTime, ticks de 1/8 ms). La conversion vers le temps absolu se fait
  à la relecture, à partir du jeu /calage — elle reste ainsi vérifiable, et
  refaisable si le calage était faux.

  CALAGE CONTINU (format 2). Un calage unique, pris à l'association, ne
  suffit pas (exports du 01-02/12/2026) : l'horloge relative du moniteur
  dérive de 2 à 3 s par heure par rapport à l'heure NTP, et l'horloge du Pi
  peut sauter (synchro NTP tardive après une coupure : +88 s). Chaque fichier
  porte donc un jeu /calage de couples (RelativeTime reçu, heure du Pi à la
  réception, horloge monotone), relevés toutes les PERIODE_CALAGE_S secondes
  et à chaque saut d'horloge. La relecture interpole entre ces points.

  MASQUES DE QUALITÉ CONTRÔLÉS (format 2). Un marqueur SA_FIX ne peut
  occuper que les bits NON significatifs de l'échantillon : un masque qui
  recouvre les bits du signal ne marque rien, il recopie le signal. C'est ce
  qui s'est produit sur l'ECG (exports du 01-02/12/2026) — environ la moitié
  des échantillons « pacemaker », « QRS »… au hasard. Un tel masque est
  désormais rejeté, journalisé, et conservé en attribut pour analyse.
"""

from __future__ import annotations

import hashlib
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path

import h5py
import numpy as np

from ..protocole import constantes as C
from ..protocole import ondes as CAT
from ..protocole.decodage import Calibration


def probleme_h5py() -> str | None:
    """
    None si h5py peut écrire des fichiers, sinon la raison. Une copie cassée
    s'importe sans erreur mais n'a pas h5py.File (01/12/2026) : on vérifie
    ce dont on se sert, pas seulement l'import.
    """
    if not hasattr(h5py, 'File'):
        origine = getattr(h5py, '__file__', None) or list(getattr(h5py, '__path__', []))
        return (f"le module h5py chargé depuis {origine} est incomplet (pas de "
                f"h5py.File) — réinstaller : sudo apt install python3-h5py, après "
                f"pip uninstall h5py --break-system-packages")
    return None

log = logging.getLogger('mx800.courbes')

#: 1 : calage unique en attributs ; masques SA_FIX appliqués sans contrôle.
#: 2 : jeu /calage continu ; masques recouvrant le signal rejetés.
VERSION_FORMAT = 2

#: Intervalle entre deux points de calage (s). 10 s : ~1 800 lignes pour 5 h,
#: et une dérive de 3 s/h n'y fait que 8 ms entre deux points.
PERIODE_CALAGE_S = 10.0

_TYPE_CALAGE = np.dtype([
    ('reltime', '<i8'),        # RelativeTime du résultat reçu (début de période)
    ('utc_s', '<f8'),          # heure du Pi à la réception, secondes Unix
    ('monotone_s', '<f8'),     # horloge monotone du Pi : révèle les sauts d'heure
])

_TYPE_CALIBRATION = np.dtype([
    ('reltime', '<i8'), ('ts_utc', 'S32'),
    ('bas_absolu', '<f8'), ('haut_absolu', '<f8'),
    ('bas_brut', '<i4'), ('haut_brut', '<i4'),
])


@dataclass
class Canal:
    physio_id: int
    nom: str
    periode_ticks: int
    taille_tableau: int
    bits_significatifs: int = 16
    flags: int = 0
    unite: int = 0
    echantillons_ecrits: int = 0
    echantillons_manquants: int = 0
    blocs: int = 0
    dernier_reltime: int | None = None
    calibrations: int = 0
    #: masques SA_FIX reçus, tels qu'annoncés (id -> valeur)
    masques_recus: dict = field(default_factory=dict)

    @property
    def frequence_hz(self) -> float:
        return C.TICKS_PAR_SECONDE / self.periode_ticks if self.periode_ticks else 0.0

    @property
    def masque_significatif(self) -> int:
        return (1 << self.bits_significatifs) - 1


class EcrivainCourbes:
    """Un fichier HDF5 par intervention."""

    def __init__(self, chemin: Path, *, intervention: str, site: str, salle: str,
                 session_id: int | None = None, debut_utc: str = '',
                 moniteur_reltime: int | None = None,
                 moniteur_datetime_utc: str = '', ecart_horloge_s: float | None = None,
                 compression: int = 4):
        self.chemin = Path(chemin)
        self.chemin.parent.mkdir(parents=True, exist_ok=True)
        self.compression = compression
        self.canaux: dict[int, Canal] = {}
        self.debut_utc = debut_utc
        self._t_dernier_calage: float | None = None
        self._fichier = h5py.File(self.chemin, 'w')
        self._signaux = self._fichier.create_group('signaux')
        self._qualite = self._fichier.create_group('qualite')
        self._temps = self._fichier.create_group('temps')
        self._calibrations = self._fichier.create_group('calibrations')
        self._calage = self._fichier.create_dataset(
            'calage', shape=(0,), dtype=_TYPE_CALAGE, maxshape=(None,), chunks=(64,))
        self._calage.attrs['note'] = (
            "Couples (RelativeTime, heure du Pi) relevés à la réception des "
            "résultats de courbes. Interpoler linéairement entre points pour "
            "dater un bloc ; un écart entre utc_s et monotone_s signale un saut "
            "d'horloge du Pi.")

        a = self._fichier.attrs
        a['version_format'] = VERSION_FORMAT
        a['intervention'] = intervention
        a['site'] = site
        a['salle'] = salle
        a['debut_utc'] = debut_utc
        a['session_id'] = -1 if session_id is None else session_id
        # Calage temporel : le poll result ne fournit pas d'abs_time_stamp
        # (PIPG p. 62, tous les champs à 0xff). On enregistre le couple
        # (RelativeTime, Date-and-Time) lu dans le MDS Create, et l'écart
        # constaté avec l'horloge du Pi. La conversion est ainsi refaisable.
        # Calage d'ouverture, conservé pour compatibilité avec le format 1.
        # Le jeu /calage, continu, fait autorité.
        a['calage_moniteur_reltime'] = -1 if moniteur_reltime is None else moniteur_reltime
        a['calage_moniteur_datetime_utc'] = moniteur_datetime_utc
        a['calage_ecart_horloge_s'] = (float('nan') if ecart_horloge_s is None
                                       else ecart_horloge_s)
        a['ticks_par_seconde'] = C.TICKS_PAR_SECONDE
        a['note'] = ("Échantillons int16 BRUTS. Appliquer la calibration du groupe "
                     "/calibrations valide à l'instant considéré. Le canal /qualite "
                     "porte les masques SA_FIX (PIPG p. 83-84) ; l'octet "
                     f"0x{C.QUAL_MANQUANT:02X} marque un échantillon jamais reçu.")

    # ── déclaration des canaux ──────────────────────────────────────────────

    def declarer_canal(self, physio_id: int, *, periode_ticks: int,
                       taille_tableau: int, bits_significatifs: int = 16,
                       flags: int = 0) -> Canal:
        if physio_id in self.canaux:
            return self.canaux[physio_id]
        onde = CAT.CATALOGUE.get(physio_id)
        nom = onde.nom if onde else f'PHYSIO_{physio_id:04X}'
        canal = Canal(physio_id=physio_id, nom=nom, periode_ticks=periode_ticks,
                      taille_tableau=taille_tableau,
                      bits_significatifs=bits_significatifs, flags=flags,
                      unite=onde.unite if onde else 0)
        self.canaux[physio_id] = canal

        options = dict(maxshape=(None,), chunks=(max(taille_tableau, 64),),
                       compression='gzip', compression_opts=self.compression,
                       shuffle=True)
        signal = self._signaux.create_dataset(nom, shape=(0,), dtype='<i2', **options)
        self._qualite.create_dataset(nom, shape=(0,), dtype='u1', **options)
        self._temps.create_dataset(nom, shape=(0,), dtype='<i8',
                                   maxshape=(None,), chunks=(256,),
                                   compression='gzip', compression_opts=self.compression)
        self._calibrations.create_dataset(nom, shape=(0,), dtype=_TYPE_CALIBRATION,
                                          maxshape=(None,), chunks=(16,))

        s = signal.attrs
        s['physio_id'] = physio_id
        s['nom'] = nom
        s['label_nom'] = onde.label_nom if onde else ''
        s['label'] = onde.label if onde else 0
        s['unite'] = canal.unite
        s['periode_echantillonnage_ticks'] = periode_ticks
        s['frequence_hz'] = canal.frequence_hz
        s['bits_significatifs'] = bits_significatifs
        s['taille_tableau'] = taille_tableau
        s['saflags'] = flags
        s['calibration_statique'] = bool(flags & C.STATIC_SCALE)
        s['masquer_bits_non_significatifs'] = bool(flags & C.SA_EXT_VAL_RANGE)
        log.info("Canal déclaré : %s (%.1f Hz, %d éch./bloc, %d bits significatifs)",
                 nom, canal.frequence_hz, taille_tableau, bits_significatifs)
        return canal

    def mettre_a_jour_specification(self, physio_id: int, *, periode_ticks: int | None = None,
                                    bits_significatifs: int | None = None,
                                    flags: int | None = None):
        """Le contexte statique arrive multiplexé, parfois après les données (p. 287)."""
        canal = self.canaux.get(physio_id)
        if canal is None:
            return
        jeu = self._signaux[canal.nom]
        if periode_ticks and periode_ticks != canal.periode_ticks:
            log.warning("%s : période d'échantillonnage %d -> %d ticks",
                        canal.nom, canal.periode_ticks, periode_ticks)
            canal.periode_ticks = periode_ticks
            jeu.attrs['periode_echantillonnage_ticks'] = periode_ticks
            jeu.attrs['frequence_hz'] = canal.frequence_hz
        if bits_significatifs and bits_significatifs != canal.bits_significatifs:
            canal.bits_significatifs = bits_significatifs
            jeu.attrs['bits_significatifs'] = bits_significatifs
        if flags is not None and flags != canal.flags:
            canal.flags = flags
            jeu.attrs['saflags'] = flags
            jeu.attrs['calibration_statique'] = bool(flags & C.STATIC_SCALE)
            jeu.attrs['masquer_bits_non_significatifs'] = bool(flags & C.SA_EXT_VAL_RANGE)

    # ── écriture ────────────────────────────────────────────────────────────

    def _agrandir(self, jeu, valeurs: np.ndarray):
        n = jeu.shape[0]
        jeu.resize((n + len(valeurs),))
        jeu[n:] = valeurs

    def ecrire_calibration(self, physio_id: int, calibration: Calibration,
                           *, reltime: int, ts_utc: str = ''):
        canal = self.canaux.get(physio_id)
        if canal is None:
            return
        jeu = self._calibrations[canal.nom]
        nan = float('nan')
        ligne = np.array([(
            reltime, ts_utc.encode('utf-8')[:32],
            nan if calibration.borne_basse_absolue is None else calibration.borne_basse_absolue,
            nan if calibration.borne_haute_absolue is None else calibration.borne_haute_absolue,
            calibration.borne_basse_brute, calibration.borne_haute_brute,
        )], dtype=_TYPE_CALIBRATION)
        if jeu.shape[0]:
            derniere = jeu[-1]
            memes = (np.allclose([derniere['bas_absolu'], derniere['haut_absolu']],
                                 [ligne['bas_absolu'][0], ligne['haut_absolu'][0]],
                                 equal_nan=True)
                     and derniere['bas_brut'] == ligne['bas_brut'][0]
                     and derniere['haut_brut'] == ligne['haut_brut'][0])
            if memes:
                return          # inchangée : on n'enregistre que les transitions
            log.warning("%s : la calibration a changé en cours d'acquisition "
                        "(%.4g..%.4g -> %.4g..%.4g)", canal.nom,
                        derniere['bas_absolu'], derniere['haut_absolu'],
                        ligne['bas_absolu'][0], ligne['haut_absolu'][0])
        self._agrandir(jeu, ligne)
        canal.calibrations += 1

    def ecrire_bloc(self, physio_id: int, *, reltime: int, echantillons: bytes,
                    etat: int = 0, masques: dict[int, int] | None = None) -> int:
        """
        Écrit un bloc de 256 ms. Renvoie le nombre d'échantillons manquants
        comblés avant ce bloc.
        """
        canal = self.canaux.get(physio_id)
        if canal is None:
            return 0

        bruts = np.frombuffer(echantillons, dtype='>i2').astype('<i2')
        qualite = np.zeros(len(bruts), dtype='u1')

        # PIPG p. 87 : la mesure n'est valide que si le premier octet de l'état
        # est nul. Un bloc invalide est conservé mais entièrement marqué.
        if not C.mesure_valide(etat):
            qualite |= C.QUAL_INVALIDE

        # Masques par échantillon (SaFixedValSpec16, p. 83-84). Ils sont
        # extraits AVANT le masquage des bits non significatifs, faute de quoi
        # le bit de marquage disparaîtrait avec eux.
        if masques and masques != canal.masques_recus:
            self._noter_masques(canal, masques)
        for identifiant, masque in (masques or {}).items():
            bit = C.BIT_QUALITE_POUR_MASQUE.get(identifiant)
            if bit is None or not masque or not self.masque_acceptable(canal, masque):
                continue
            touches = (bruts.astype('<u2') & np.uint16(masque)) != 0
            qualite[touches] |= bit

        # p. 83 : masquer les bits non significatifs si SA_EXT_VAL_RANGE
        if canal.flags & C.SA_EXT_VAL_RANGE and canal.bits_significatifs < 16:
            bruts = (bruts.astype('<u2') & np.uint16(canal.masque_significatif)).astype('<i2')

        combles = self._combler(canal, reltime)

        self._agrandir(self._signaux[canal.nom], bruts)
        self._agrandir(self._qualite[canal.nom], qualite)
        self._agrandir(self._temps[canal.nom], np.array([reltime], dtype='<i8'))
        canal.echantillons_ecrits += len(bruts)
        canal.blocs += 1
        canal.dernier_reltime = reltime
        return combles

    @staticmethod
    def masque_acceptable(canal: Canal, masque: int) -> bool:
        """
        Un marqueur ne peut vivre que hors des bits significatifs (p. 82-84).
        Si l'onde déclare moins de 16 bits significatifs, un masque qui
        recouvre ces bits les recopierait : il est rejeté. À 16 bits
        significatifs, aucun contrôle n'est possible et le masque est appliqué.
        """
        if canal.bits_significatifs >= 16:
            return True
        return not (masque & canal.masque_significatif)

    def _noter_masques(self, canal: Canal, masques: dict[int, int]):
        """Conserve les masques annoncés et signale ceux qui sont rejetés."""
        canal.masques_recus = dict(masques)
        jeu = self._signaux[canal.nom]

        def libelle(i, v):
            return f"{C.NOMS_MASQUE_QUALITE.get(i, f'id{i}')}=0x{v:04X}"
        jeu.attrs['masques_sa_fix'] = ','.join(
            libelle(i, v) for i, v in sorted(masques.items()))
        rejetes = {i: v for i, v in masques.items()
                   if v and not self.masque_acceptable(canal, v)}
        jeu.attrs['masques_rejetes'] = ','.join(
            libelle(i, v) for i, v in sorted(rejetes.items()))
        if rejetes:
            log.warning("%s : masque(s) de qualité %s ignoré(s) — ils recouvrent "
                        "les %d bits significatifs du signal et le recopieraient "
                        "au lieu de le marquer (PIPG p. 82-84).", canal.nom,
                        jeu.attrs['masques_rejetes'], canal.bits_significatifs)

    def ecrire_calage(self, reltime: int, *, utc_s: float | None = None,
                      monotone_s: float | None = None, force: bool = False) -> bool:
        """
        Ajoute un point (RelativeTime, heure du Pi). Limité à un point toutes
        les PERIODE_CALAGE_S secondes, sauf `force` (saut d'horloge détecté).
        """
        monotone_s = time.monotonic() if monotone_s is None else monotone_s
        if (not force and self._t_dernier_calage is not None
                and monotone_s - self._t_dernier_calage < PERIODE_CALAGE_S):
            return False
        utc_s = time.time() if utc_s is None else utc_s
        self._agrandir(self._calage, np.array([(reltime, utc_s, monotone_s)],
                                              dtype=_TYPE_CALAGE))
        self._t_dernier_calage = monotone_s
        return True

    def _combler(self, canal: Canal, reltime: int) -> int:
        """
        Comble les échantillons manquants entre le dernier bloc et celui-ci,
        pour que l'indice reste proportionnel au temps.
        """
        if canal.dernier_reltime is None or not canal.periode_ticks:
            return 0
        attendu = canal.dernier_reltime + canal.taille_tableau * canal.periode_ticks
        ecart_ticks = reltime - attendu
        # Un moniteur aligne rel_time_stamp sur son horloge d'échantillonnage :
        # deux blocs consécutifs sont exactement contigus. On tolère malgré tout
        # une gigue d'un demi-bloc avant de conclure à un trou — en deçà, il
        # s'agit d'imprécision d'émission, pas d'échantillons perdus. Au-delà
        # d'un demi-bloc, un résultat entier manque nécessairement.
        tolerance = max(1, canal.taille_tableau // 2) * canal.periode_ticks
        if ecart_ticks <= tolerance:
            return 0
        manquants = int(round(ecart_ticks / canal.periode_ticks))
        if manquants <= 0:
            return 0
        # garde-fou : un recul de RelativeTime (redémarrage du moniteur) ne doit
        # pas provoquer une allocation démesurée
        plafond = int(600 * C.TICKS_PAR_SECONDE / canal.periode_ticks)
        if manquants > plafond:
            log.error("%s : saut de %d échantillons (%.1f s) — probablement un "
                      "redémarrage du moniteur. Trou tronqué à %d échantillons.",
                      canal.nom, manquants,
                      manquants * canal.periode_ticks / C.TICKS_PAR_SECONDE, plafond)
            manquants = plafond
        self._agrandir(self._signaux[canal.nom], np.zeros(manquants, dtype='<i2'))
        self._agrandir(self._qualite[canal.nom],
                       np.full(manquants, C.QUAL_MANQUANT, dtype='u1'))
        canal.echantillons_manquants += manquants
        log.warning("%s : %d échantillons manquants comblés (%.2f s)",
                    canal.nom, manquants,
                    manquants * canal.periode_ticks / C.TICKS_PAR_SECONDE)
        return manquants

    # ── clôture ─────────────────────────────────────────────────────────────

    def statistiques(self) -> dict:
        return {c.nom: {
            'physio_id': c.physio_id, 'frequence_hz': round(c.frequence_hz, 2),
            'echantillons': c.echantillons_ecrits, 'blocs': c.blocs,
            'manquants': c.echantillons_manquants,
            'completude': (round(100 * c.echantillons_ecrits /
                                 (c.echantillons_ecrits + c.echantillons_manquants), 2)
                           if c.echantillons_ecrits + c.echantillons_manquants else 0.0),
            'calibrations': c.calibrations,
        } for c in self.canaux.values()}

    def fermer(self, *, fin_utc: str = '') -> dict:
        stats = self.statistiques()
        self._fichier.attrs['fin_utc'] = fin_utc
        self._fichier.attrs['points_calage'] = self._calage.shape[0]
        for canal in self.canaux.values():
            jeu = self._signaux[canal.nom]
            jeu.attrs['echantillons'] = canal.echantillons_ecrits
            jeu.attrs['manquants'] = canal.echantillons_manquants
            jeu.attrs['blocs'] = canal.blocs
        self._fichier.close()
        return stats

    def empreinte_sha256(self) -> str:
        """Empreinte du fichier FERMÉ, pour la table fichiers_courbes."""
        h = hashlib.sha256()
        with open(self.chemin, 'rb') as flux:
            for morceau in iter(lambda: flux.read(1 << 20), b''):
                h.update(morceau)
        return h.hexdigest()
