"""Lecteur hors ligne posé sur la clé : données produites, identités, robustesse."""
import base64
import json

import h5py
import numpy as np

from mx800.protocole import constantes as C
from mx800.stockage import courbes as CO
from outils import lecteur as L

from test_copie import lancer, pi                    # noqa: F401  (fixture)


def _lire_js(chemin):
    """MX800.recevoir("genre","cle",{...}); -> (genre, cle, données)."""
    texte = chemin.read_text(encoding='utf-8')
    assert texte.startswith('MX800.recevoir(') and texte.rstrip().endswith(');')
    corps = texte[len('MX800.recevoir('):texte.rstrip().rindex(')')]
    genre, reste = corps.split(',', 1)
    cle, donnees = reste.split(',', 1)
    return json.loads(genre), json.loads(cle), json.loads(donnees)


def test_copier_prepare_le_lecteur(pi):                # noqa: F811
    cfg, f, cle = pi
    assert lancer(f, '--vers', str(cle)) == 0
    assert (cle / L.NOM_PAGE).is_file()
    _, _, cat = _lire_js(cle / 'mx800' / 'lecteur' / 'catalogue.js')
    assert cat['nominatif'] is True
    codes = {e['code']: e for e in cat['interventions']}
    assert set(codes) == {'HEGP-S1-2026-0001', 'HEGP-S1-2026-0002'}
    assert codes['HEGP-S1-2026-0001']['patient']['nom'] == 'DUPONT'
    # le fichier de courbes du fixture n'est pas un HDF5 : ignoré, pas bloquant
    e = codes['HEGP-S1-2026-0001']
    _, _, num = _lire_js(cle / e['chemin'] / 'numerics.js')
    noms = {p['nom'] for p in num['parametres']}
    assert {'HR', 'SpO2'} <= noms
    hr = next(p for p in num['parametres'] if p['nom'] == 'HR')
    assert hr['n'] == 49 and hr['valeurs'][0] is None, "la mesure invalide reste vide"
    assert len(num['t']) == 50 and num['t'][1] - num['t'][0] == 1000


def test_lecteur_anonyme(pi):                          # noqa: F811
    cfg, f, cle = pi
    assert lancer(f, '--vers', str(cle), '--anonyme') == 0
    texte = (cle / 'mx800' / 'lecteur' / 'catalogue.js').read_text(encoding='utf-8')
    assert 'DUPONT' not in texte and '"nominatif":false' in texte


def _h5_format2(chemin, *, n_blocs=1200, debut_utc_s=1_796_000_000.0):
    """Une onde ECG 500 Hz au format 2, calage décalé de +0,5 s par rapport au nominal."""
    tps = C.TICKS_PAR_SECONDE
    r0 = 1_000_000
    reltimes = (r0 + np.arange(n_blocs) * 2048).astype('i8')
    bruts = (np.arange(n_blocs * 128) % 4000).astype('<i2')
    qualite = np.zeros(n_blocs * 128, 'u1')
    qualite[1000:1128] = C.QUAL_MANQUANT
    qualite[5000] = C.QUAL_INVALIDE | C.QUAL_PACEMAKER
    with h5py.File(chemin, 'w') as f:
        f.attrs.update(version_format=2, ticks_par_seconde=tps,
                       debut_utc='2026-12-11T08:00:00+00:00', fin_utc='2026-12-11T08:06:00+00:00')
        s = f.create_dataset('signaux/NOM_ECG_ELEC_POTL_II', data=bruts)
        s.attrs.update(taille_tableau=128, periode_echantillonnage_ticks=16, frequence_hz=500.0,
                       unite=4274, label_nom='NLS_NOM_ECG_ELEC_POTL_II')
        f.create_dataset('temps/NOM_ECG_ELEC_POTL_II', data=reltimes)
        f.create_dataset('qualite/NOM_ECG_ELEC_POTL_II', data=qualite)
        cal = np.zeros(1, dtype=[('reltime', '<i8'), ('ts_utc', 'S32'), ('bas_absolu', '<f8'),
                                 ('haut_absolu', '<f8'), ('bas_brut', '<i4'), ('haut_brut', '<i4')])
        cal[0] = (r0, b'', -40.96, 40.955, 0, 16383)
        f.create_dataset('calibrations/NOM_ECG_ELEC_POTL_II', data=cal)
        pts = np.array([(r0, debut_utc_s + 0.5, 100.0),
                        (reltimes[-1], debut_utc_s + 0.5 + (reltimes[-1] - r0) / tps,
                         100.0 + (reltimes[-1] - r0) / tps)],
                       dtype=CO._TYPE_CALAGE)
        f.create_dataset('calage', data=pts)
    return bruts, qualite, reltimes, r0, debut_utc_s


def test_courbes_decoupees_et_datees(tmp_path):
    chemin = tmp_path / 'X_2026.h5'
    bruts, qualite, reltimes, r0, u0 = _h5_format2(chemin)
    sortie = tmp_path / 'lecteur'
    sortie.mkdir()
    pistes = L.courbes(chemin, sortie, 'c0', 'X')
    assert len(pistes) == 1
    p = pistes[0]
    assert p['libelle'] == 'ECG II' and p['unite'] == 'mV' and p['hz'] == 500.0
    assert p['manquants'] == 128 and p['invalides'] == 1
    assert p['datation'] == 'calage continu'
    # 1200 blocs de 256 ms = 307 s -> deux morceaux de 5 min au plus
    assert len(p['morceaux']) == 2

    recolle, temps = [], []
    for m in p['morceaux']:
        genre, cle, d = _lire_js(sortie / m['fichier'])
        assert genre == 'morceau' and cle == f"X/{m['fichier']}"
        recolle.append(np.frombuffer(base64.b64decode(d['bruts']), dtype='<i2'))
        temps.extend(d['t0'] + np.array(d['blocs_ms']))
        if m is p['morceaux'][0]:
            q = np.frombuffer(base64.b64decode(d['qualite']), dtype='u1')
            assert q[1000] == C.QUAL_MANQUANT
            assert q[5000] == C.QUAL_INVALIDE, "seuls invalide et manquant passent au lecteur"
            assert d['calibrations'][0]['bas'] == -40.96
    assert np.array_equal(np.concatenate(recolle), bruts)
    # heure du premier bloc : celle du calage (+0,5 s), pas le nominal
    assert abs(temps[0] - (u0 + 0.5) * 1000) < 1
    assert abs(temps[-1] - (u0 + 0.5 + (reltimes[-1] - r0) / C.TICKS_PAR_SECONDE) * 1000) < 1


def test_generation_incrementale(pi):                 # noqa: F811
    cfg, f, cle = pi
    assert lancer(f, '--vers', str(cle)) == 0
    resume = next((cle / 'mx800' / 'HEGP').glob('*/lecteur/resume.js'))
    avant = resume.stat().st_mtime_ns
    assert L.generer(cle, afficher=lambda _m: None) == 2
    assert resume.stat().st_mtime_ns == avant, "intervention inchangée : pas régénérée"
    L.generer(cle, refaire=True, afficher=lambda _m: None)
    assert resume.stat().st_mtime_ns != avant
