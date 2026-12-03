"""
Non-régression des défauts constatés sur les exports réels du 01-02/12/2026
(interventions HEGP-MON-785519-2026-0004 à 0007).

  1. Canal qualité de l'ECG faux : des masques SA_FIX recouvrant les bits du
     signal recopiaient ses bits 0-3 (concordance 100 %).
  2. Saut d'horloge du Pi (+88 s, synchro NTP tardive après la coupure de
     courant) passé inaperçu ; session restée marquée « horloge aucune ».
  3. Dérive de l'horloge relative du moniteur (2-3 s/h) : un calage unique à
     l'association ne suffit pas.
  4. Identifiant patient en clair dans interventions.empreinte_patient.
  5. Trous enregistrés comme des instants ; boucle de réassociation sur un
     moniteur en veille ; sha256 / debut_utc des fichiers de courbes vides.
"""
import hashlib
import time
from pathlib import Path

import h5py
import pytest
import numpy as np

from mx800 import pseudonymes as PS
from mx800.machine import Etat
from mx800.protocole import constantes as C
from mx800.stockage import courbes as CO
from mx800.stockage.base import Base
from outils.simulateur import Pannes

from test_acquisition import (lancer_simulateur, pomper, port_libre,   # noqa: F401
                              acquisition)

ONDES = ['NOM_ECG_ELEC_POTL_II', 'NOM_PLETH']
AVEC_COURBES = {'acquisition': {'courbes': True, 'ondes': ONDES}}
BITS_MARQUEURS = C.QUAL_PACEMAKER | C.QUAL_DEFIB | C.QUAL_SATURATION | C.QUAL_QRS


def _demarrer(acquisition, port, code='DEC-0001', **surcharges):
    acq, base, rapporteur = acquisition(port, **(surcharges or AVEC_COURBES))
    assert pomper(acq, 8.0, lambda: acq.machine.etat is Etat.ASSOCIE)
    acq.demarrer_intervention(code)
    return acq, base, rapporteur


def _fichier(base) -> Path:
    return Path(base.conn.execute("SELECT chemin FROM fichiers_courbes").fetchone()['chemin'])


# ─── 1. masques de qualité ──────────────────────────────────────────────────

def test_masque_hors_bits_significatifs_seul_accepte():
    canal = CO.Canal(physio_id=0x0102, nom='ECG', periode_ticks=16, taille_tableau=128,
                     bits_significatifs=14)
    assert CO.EcrivainCourbes.masque_acceptable(canal, 0x8000)
    assert CO.EcrivainCourbes.masque_acceptable(canal, 0x4000)
    assert not CO.EcrivainCourbes.masque_acceptable(canal, 0x0004)
    assert not CO.EcrivainCourbes.masque_acceptable(canal, 0xC001)
    plein = CO.Canal(physio_id=1, nom='X', periode_ticks=16, taille_tableau=1,
                     bits_significatifs=16)
    assert CO.EcrivainCourbes.masque_acceptable(plein, 0x0004), \
        "à 16 bits significatifs, aucun contrôle n'est possible"


def test_masques_recouvrant_le_signal_ne_marquent_rien(acquisition):
    port = port_libre()
    lancer_simulateur(port, pannes=Pannes(masques_dans_le_signal=True))
    acq, base, _ = _demarrer(acquisition, port)
    pomper(acq, 4.0)
    acq.arreter_intervention()

    with h5py.File(_fichier(base)) as f:
        ecg = f['signaux/NOM_ECG_ELEC_POTL_II']
        q = np.array(f['qualite/NOM_ECG_ELEC_POTL_II'])
        assert len(q) > 0
        assert not (q & BITS_MARQUEURS).any(), \
            "des masques dans les bits du signal ont encore marqué des échantillons"
        assert 'pacemaker=0x0004' in ecg.attrs['masques_rejetes']
        assert 'invalide=0x8000' in ecg.attrs['masques_sa_fix']
        assert 'invalide' not in ecg.attrs['masques_rejetes']


# ─── 2-3. calage continu et saut d'horloge ──────────────────────────────────

def test_calage_continu_et_empreinte_du_fichier(acquisition, monkeypatch):
    monkeypatch.setattr(CO, 'PERIODE_CALAGE_S', 0.5)
    port = port_libre()
    lancer_simulateur(port)
    acq, base, _ = _demarrer(acquisition, port)
    pomper(acq, 4.0)
    acq.arreter_intervention()

    ligne = base.conn.execute("SELECT * FROM fichiers_courbes").fetchone()
    chemin = Path(ligne['chemin'])
    assert ligne['debut_utc'], "debut_utc du fichier de courbes vide"
    assert ligne['sha256'] == hashlib.sha256(chemin.read_bytes()).hexdigest()

    with h5py.File(chemin) as f:
        assert f.attrs['version_format'] == 2
        cal = f['calage'][:]
        assert len(cal) >= 3, f"{len(cal)} point(s) de calage en 4 s"
        assert f.attrs['points_calage'] == len(cal)
        assert np.all(np.diff(cal['reltime']) > 0)
        # l'heure du Pi avance au même rythme que le RelativeTime du moniteur
        pente = np.polyfit(cal['reltime'] / C.TICKS_PAR_SECONDE, cal['utc_s'], 1)[0]
        assert abs(pente - 1) < 0.05


def test_saut_d_horloge_detecte_et_trace(acquisition):
    port = port_libre()
    lancer_simulateur(port)
    acq, base, rapporteur = _demarrer(acquisition, port)
    decalage = [0.0]
    acq.horloge_murale = lambda: time.time() + decalage[0]
    assert pomper(acq, 6.0, lambda: acq.machine.etat is Etat.ACQUISITION)
    assert pomper(acq, 6.0, lambda: acq.ecrivain_courbes is not None
                  and acq.ecrivain_courbes._calage.shape[0] >= 1), "aucune courbe reçue"
    ecart_avant = acq._ecart_session_s

    decalage[0] = 88.0                      # la synchro NTP avance l'heure du Pi
    pomper(acq, 1.5)

    sauts = base.conn.execute(
        "SELECT duree_s, detail FROM lacunes WHERE type='saut_horloge'").fetchall()
    assert len(sauts) == 1, "le saut d'horloge doit être tracé une fois"
    assert abs(sauts[0]['duree_s'] - 88.0) < 0.5
    if ecart_avant is not None:
        session = base.conn.execute(
            "SELECT ecart_horloge_s FROM sessions WHERE id=?", (acq.session_id,)).fetchone()
        assert abs(session['ecart_horloge_s'] - (ecart_avant - 88.0)) < 0.5
    calage = acq.ecrivain_courbes._calage[:]
    assert len(calage) >= 2
    assert abs(np.diff(calage['utc_s'] - calage['monotone_s']).max() - 88.0) < 0.5, \
        "un point de calage doit encadrer le saut"


# ─── 4. pseudonymisation ────────────────────────────────────────────────────

def test_empreinte_hachee_et_salee(tmp_path):
    sel = PS.charger_sel(tmp_path)
    assert (tmp_path / PS.NOM_FICHIER_SEL).stat().st_mode & 0o077 == 0
    assert PS.charger_sel(tmp_path) == sel, "le sel doit être stable"
    e = PS.empreinte('8012706634', sel)
    assert e.startswith('h1:') and '8012706634' not in e
    assert PS.empreinte(e, sel) == e, "idempotente"
    assert PS.empreinte('8012706634', b'x' * 32) != e, "dépend du sel"


def test_empreintes_heritees_converties(tmp_path):
    base = Base(tmp_path / 'mx800.db')
    sel = PS.charger_sel(tmp_path)
    for i, brut in enumerate(['8012706634', 'NOM|Prenom', None], start=1):
        base.ouvrir_intervention(f'X-{i:04d}', site='HEGP', salle='S',
                                 empreinte_patient=brut)
    conv = lambda v: PS.empreinte(v, sel)                   # noqa: E731
    assert base.pseudonymiser_empreintes(conv) == 2
    assert base.pseudonymiser_empreintes(conv) == 0, "idempotente"
    valeurs = [r[0] for r in base.conn.execute(
        "SELECT empreinte_patient FROM interventions ORDER BY id")]
    assert valeurs[0] == PS.empreinte('8012706634', sel)
    assert valeurs[1].startswith('h1:') and 'NOM' not in valeurs[1]
    assert valeurs[2] is None
    base.fermer()


# ─── 5. trous en intervalles, veille ────────────────────────────────────────

def test_interruption_enregistree_comme_intervalle(acquisition):
    port = port_libre()
    sim, _ = lancer_simulateur(port)
    acq, base, rapporteur = acquisition(port)
    pomper(acq, 6.0, lambda: acq.machine.etat is Etat.ASSOCIE)
    acq.demarrer_intervention('DEC-0002')
    assert pomper(acq, 8.0, lambda: acq.machine.etat is Etat.ACQUISITION)

    sim.pannes.silence_apres_s = 0.0
    sim.t_association = time.monotonic() - 1
    assert pomper(acq, 20.0, lambda: rapporteur.etat.compteurs.reassociations_forcees >= 1)
    sim.pannes.silence_apres_s = None        # le moniteur revient
    assert pomper(acq, 20.0, lambda: base.conn.execute(
        "SELECT count(*) FROM lacunes WHERE type='interruption'").fetchone()[0] >= 1), \
        "la reprise doit clore le trou en intervalle"

    trou = base.conn.execute(
        "SELECT * FROM lacunes WHERE type='interruption'").fetchone()
    assert trou['debut_utc'] < trou['fin_utc']
    assert trou['duree_s'] >= 5.0            # au moins le seuil du watchdog
    silence = base.conn.execute(
        "SELECT debut_utc FROM lacunes WHERE type='silence_donnees'").fetchone()
    assert silence['debut_utc'] == trou['debut_utc'], \
        "le silence part de la dernière écriture, pas de sa détection"


def test_moniteur_en_veille_espace_les_reassociations(acquisition):
    port = port_libre()
    sim, _ = lancer_simulateur(port)
    acq, base, rapporteur = acquisition(port)
    pomper(acq, 6.0, lambda: acq.machine.etat is Etat.ASSOCIE)
    acq.demarrer_intervention('DEC-0003')
    assert pomper(acq, 8.0, lambda: acq.machine.etat is Etat.ACQUISITION)

    acq.mode_operation = C.OPMODE_MONITOR | C.OPMODE_STANDBY
    sim.pannes.silence_apres_s = 0.0
    sim.t_association = time.monotonic() - 1
    pomper(acq, 8.0)                          # > seuil normal (5 s), < 5 × seuil
    assert rapporteur.etat.compteurs.reassociations_forcees == 0, \
        "en veille, le watchdog ne doit pas réassocier à la première minute"


# ─── datation et recalage des fichiers au format 1 ──────────────────────────

def _fichier_format1(chemin: Path, *, ecart_s: float, derive_s_par_h: float):
    """
    Fichier au format 1 imitant 0006 : calage d'association faux de `ecart_s`
    (saut d'horloge non vu), horloge du moniteur qui dérive. Le premier bloc
    commence 1,5 s après l'ouverture ; le dernier finit à la fermeture.
    """
    from datetime import datetime, timezone
    tps = C.TICKS_PAR_SECONDE
    n_blocs = 14000
    ouverture = 1_796_000_000.0
    # le moniteur compte (1 - derive) secondes par seconde réelle
    facteur = 1 - derive_s_par_h / 3600
    r0 = 5_000_000
    reltimes = r0 + np.arange(n_blocs) * 2048
    with h5py.File(chemin, 'w') as f:
        a = f.attrs
        a['version_format'] = 1
        a['ticks_par_seconde'] = tps
        iso = lambda u: datetime.fromtimestamp(u, tz=timezone.utc).isoformat()   # noqa: E731
        a['debut_utc'] = iso(ouverture)
        reel_fin = ouverture + 1.5 + (n_blocs * 2048 / tps) / facteur
        a['fin_utc'] = iso(reel_fin)
        a['calage_moniteur_reltime'] = r0
        a['calage_moniteur_datetime_utc'] = iso(ouverture + 1.5 + 245.0)
        a['calage_ecart_horloge_s'] = 245.0 + ecart_s
        f.create_dataset('signaux/ECG', data=np.zeros(n_blocs * 128, 'i2'))
        f['signaux/ECG'].attrs.update(taille_tableau=128, periode_echantillonnage_ticks=16)
        q = np.zeros(n_blocs * 128, 'u1')
        q[::2] = C.QUAL_PACEMAKER
        q[::7] |= C.QUAL_INVALIDE
        f.create_dataset('qualite/ECG', data=q)
        f.create_dataset('temps/ECG', data=reltimes.astype('i8'))
    return ouverture + 1.5, reel_fin, r0, reltimes[-1] + 2048


def test_recalage_d_un_fichier_format1(tmp_path):
    from outils import recaler_courbes as R
    from mx800.stockage import datation as DT
    source = tmp_path / 'X_2026.h5'
    u_debut, u_fin, r_debut, r_fin = _fichier_format1(source, ecart_s=88.0,
                                                      derive_s_par_h=2.5)
    avant = hashlib.sha256(source.read_bytes()).hexdigest()

    cible, info = R.recaler(source, tmp_path / 'sortie')

    assert hashlib.sha256(source.read_bytes()).hexdigest() == avant, "original modifié"
    assert abs(info['derive_s_par_h'] - 2.5) < 0.1
    assert abs(info['correction_s'] - 88.0) < 0.5
    with h5py.File(source) as f:
        ancien = DT.depuis_fichier(f)
        assert ancien.source == 'attributs'
        assert abs(float(ancien.utc_s(r_debut)) - u_debut + 88.0) < 0.5
    with h5py.File(cible) as f:
        d = DT.depuis_fichier(f)
        assert d.source == 'calage'
        assert abs(float(d.utc_s(r_debut)) - u_debut) < 0.01
        assert abs(float(d.utc_s(r_fin)) - u_fin) < 0.01
        q = f['qualite/ECG'][:]
        assert not (q & C.QUAL_PACEMAKER).any(), "marques non fiables à effacer"
        assert (q[::7] & C.QUAL_INVALIDE).all(), "les invalides sont conservés"
        assert f.attrs['qualite_nettoyee']
    with pytest.raises(FileExistsError):
        R.recaler(source, tmp_path / 'sortie')


def test_datation_neutralise_un_saut_d_horloge(tmp_path):
    from mx800.stockage import datation as DT
    with h5py.File(tmp_path / 'c.h5', 'w') as f:
        f.attrs['ticks_par_seconde'] = C.TICKS_PAR_SECONDE
        # 3 points avant un saut de +88 s, 3 après ; 10 s entre points
        mono = np.arange(6) * 10.0 + 1000.0
        utc = mono + 1.7e9 + np.where(np.arange(6) >= 3, 88.0, 0.0)
        rel = (np.arange(6) * 10.0 * C.TICKS_PAR_SECONDE).astype('i8')
        f.create_dataset('calage', data=np.array(list(zip(rel, utc, mono)),
                                                 dtype=CO._TYPE_CALAGE))
        d = DT.depuis_fichier(f)
    assert d.sauts_s == [pytest.approx(88.0)]
    # tout est exprimé dans l'heure APRÈS le saut, la bonne
    assert float(d.utc_s(0)) == pytest.approx(1.7e9 + 1000.0 + 88.0)
    assert float(d.utc_s(rel[-1])) == pytest.approx(utc[-1])
