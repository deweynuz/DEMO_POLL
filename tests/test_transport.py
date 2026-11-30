"""
Liaison série MIB/RS232 : tramage, puis acquisition de bout en bout à travers
un pseudo-terminal relié au simulateur (outils/pont_serie.py).

Le tramage est vérifié contre les exemples chiffrés du guide (PIPG p. 31-32).
Les tests de bout en bout prouvent ensuite que la chaîne série fonctionne et
se comporte bien quand la liaison est abîmée ou débranchée ; le pont utilisant
le même code d'encadrement, ils ne remplacent pas un essai sur un moniteur.
"""
import tomllib
from pathlib import Path

import pytest

from mx800 import acquisition as ACQ, transport as TR
from mx800.config import ErreurConfiguration, valider
from mx800.etat import RapporteurEtat
from mx800.machine import Etat
from mx800.stockage.base import Base
from outils.pont_serie import PontSerie
from tests.test_acquisition import lancer_simulateur, pomper, port_libre

ONDES = ['NOM_ECG_ELEC_POTL_II', 'NOM_PLETH']


# ═══════════════════════════════════════════════════════════════════════════
# Tramage
# ═══════════════════════════════════════════════════════════════════════════

def test_fcs_valeur_de_controle():
    """Valeur de contrôle publiée du FCS 16 bits de la RFC 1662 (CRC-16/X-25)."""
    assert TR.fcs16(b'123456789') == 0x906E


def test_exemples_du_guide():
    """
    Les deux exemples chiffrés du PIPG, p. 31-32. Ils sont donnés SANS
    l'en-tête de trame : on vérifie donc le FCS, son ordre d'émission et la
    transparence, qui sont les trois points où une erreur rendrait le Pi
    inaudible pour le moniteur.
    """
    def trame_sans_entete(donnees: bytes) -> bytes:
        import struct
        corps = donnees + struct.pack('<H', TR.fcs16(donnees))
        sortie = bytearray([TR.BOF])
        for octet in corps:
            if octet in (TR.BOF, TR.EOF, TR.ECHAPPEMENT):
                sortie += bytes((TR.ECHAPPEMENT, octet ^ TR.MASQUE_ECHAPPEMENT))
            else:
                sortie.append(octet)
        return bytes(sortie + bytes([TR.EOF]))

    # exemple 1 : « 0xc0 0x3a 0x71 0x9b 0x26 0xc1 »
    assert trame_sans_entete(bytes([0x3A, 0x71])) == bytes.fromhex('c03a719b26c1')
    # exemple 2 : le FCS contient 0xc1, qui doit être échappé en 0x7d 0xe1
    assert trame_sans_entete(bytes([0x3A, 0x91])) == bytes.fromhex('c03a91957de1c1')


def test_encadrer_applique_le_meme_tramage_que_le_guide():
    """encadrer() = en-tête (p. 30) + le tramage vérifié ci-dessus."""
    import struct
    message = bytes([0x3A, 0x91])
    corps = bytes([0x11, 0x01, 0x00, 0x02]) + message
    fcs = struct.pack('<H', TR.fcs16(corps))
    attendu = bytearray([0xC0])
    for octet in corps + fcs:
        attendu += (bytes((0x7D, octet ^ 0x20)) if octet in (0xC0, 0xC1, 0x7D)
                    else bytes([octet]))
    attendu.append(0xC1)
    assert TR.encadrer(message) == bytes(attendu)


def test_type_de_trame_inconnu_ignore_sans_erreur():
    """p. 31 : protocol_id ou msg_type inconnu -> ignorer le message."""
    import struct
    d = TR.Desencadreur()
    for protocole, genre in ((0x12, 0x01), (0x11, 0x02)):
        corps = struct.pack('>BBH', protocole, genre, 3) + b'abc'
        corps += struct.pack('<H', TR.fcs16(corps))
        assert d.alimenter(bytes([TR.BOF]) + corps + bytes([TR.EOF])) == []
    assert d.ignorees == 2 and d.erreurs == 0


def test_cadence_d_emission_bornee(tmp_path):
    """
    p. 30 : le moniteur ignore ce qui dépasse 4 trames par 128 ms. Dix
    messages envoyés d'un coup doivent donc être étalés par la liaison.
    """
    import os, time
    maitre, esclave = os.openpty()
    try:
        liaison = TR.LiaisonSerie(os.ttyname(esclave))
        liaison.ouvrir()
        debut = time.monotonic()
        for _ in range(10):
            liaison.envoyer(b'\xe1\x00')
        duree = time.monotonic() - debut
        liaison.fermer()
    finally:
        os.close(maitre); os.close(esclave)
    # 10 trames = 3 fenêtres entamées : au moins 2 attentes
    assert duree >= 2 * TR.FENETRE_S * 0.9, duree


def test_aller_retour_avec_octets_reserves():
    message = bytes([0x0D, TR.BOF, 0x01, TR.EOF, TR.ECHAPPEMENT, 0x7E, 0x00, 0xFF])
    trame = TR.encadrer(message)
    assert trame[0] == TR.BOF and trame[-1] == TR.EOF
    # aucun octet réservé ne doit subsister à l'intérieur de la trame
    assert TR.BOF not in trame[1:-1] and TR.EOF not in trame[1:-1]
    assert TR.Desencadreur().alimenter(trame) == [message]


def test_tous_les_octets_passent():
    message = bytes(range(256)) * 3
    assert TR.Desencadreur().alimenter(TR.encadrer(message)) == [message]


def test_reception_morcelee_et_trames_collees():
    """Un port série livre les octets par paquets arbitraires."""
    a, b = b'\xe1\x00premier', b'\xe1\x00second\xc0\xc1'
    flux = TR.encadrer(a) + TR.encadrer(b)
    d = TR.Desencadreur()
    recus = []
    for i in range(len(flux)):
        recus += d.alimenter(flux[i:i + 1])
    assert recus == [a, b]
    assert TR.Desencadreur().alimenter(flux) == [a, b]
    assert d.erreurs == 0


def test_trame_abimee_rejetee_et_comptee():
    """Une trame au FCS faux n'est jamais remise ; la suivante passe."""
    bonne = b'\xe1\x00message intact'
    abimee = bytearray(TR.encadrer(b'\xe1\x00message abime'))
    abimee[6] ^= 0x04
    d = TR.Desencadreur()
    assert d.alimenter(bytes(abimee) + TR.encadrer(bonne)) == [bonne]
    assert d.erreurs == 1
    assert 'FCS' in d.dernier_motif


def test_trame_tronquee_puis_reprise():
    """Début de trame perdu, ou trame coupée par une nouvelle : pas de mélange."""
    bonne = b'\xe1\x00ok'
    tronquee = TR.encadrer(b'\xe1\x00jamais terminee')[:-5]
    d = TR.Desencadreur()
    assert d.alimenter(b'\x00bruit\x55' + tronquee + TR.encadrer(bonne)) == [bonne]
    assert d.erreurs == 1


def test_longueur_annoncee_fausse():
    import struct
    corps = struct.pack('>BBH', TR.PROTOCOLE_DATA_EXPORT, TR.TYPE_MESSAGE, 99) + b'abc'
    corps += struct.pack('<H', TR.fcs16(corps))
    d = TR.Desencadreur()
    assert d.alimenter(bytes([TR.BOF]) + corps + bytes([TR.EOF])) == []
    assert 'longueur' in d.dernier_motif


# ═══════════════════════════════════════════════════════════════════════════
# Configuration
# ═══════════════════════════════════════════════════════════════════════════

def _brut(tmp_path: Path, port_serie: str = '/dev/ttyUSB0', **surcharges) -> dict:
    brut = tomllib.loads(f'''
[site]
nom = "HEGP"
salle = ""
[liaison]
type = "serie"
port_serie = "{port_serie}"
[acquisition]
periode_numerics_s = 0.5
[surveillance]
silence_donnees_s = 5.0
echecs_avant_alerte = 2
backoff_min_s = 0.2
backoff_max_s = 0.8
[stockage]
chemin = "{tmp_path}"
''')
    for section, valeurs in surcharges.items():
        brut.setdefault(section, {}).update(valeurs)
    return brut


def test_configuration_serie_valide(tmp_path):
    cfg = valider(_brut(tmp_path))
    assert cfg.serie and cfg.liaison.debit == 115200
    assert cfg.acquisition.mtu == 1000      # PIPG p. 71


def test_lan_reste_le_defaut(tmp_path):
    brut = _brut(tmp_path)
    del brut['liaison']
    assert not valider(brut).serie


@pytest.mark.parametrize('surcharge, attendu', [
    ({'liaison': {'type': 'usb'}}, 'type invalide'),
    ({'liaison': {'debit': 9600}}, 'debit'),
    ({'liaison': {'debit': 57600}}, 'debit'),
    ({'acquisition': {'mtu': 1364}}, 'mtu'),
    ({'liaison': {'port_serie': 'ttyUSB0'}}, 'port_serie'),
    ({'moniteur': {'mac': '00:09:fb:00:00:01'}}, 'liaison série'),
    ({'liaison': {'vitesse': 115200}}, 'clé inconnue'),
])
def test_configuration_serie_refusee(tmp_path, surcharge, attendu):
    with pytest.raises(ErreurConfiguration, match=attendu):
        valider(_brut(tmp_path, **surcharge))


# ═══════════════════════════════════════════════════════════════════════════
# Bout en bout : acquisition -> pseudo-terminal -> pont -> simulateur
# ═══════════════════════════════════════════════════════════════════════════

@pytest.fixture
def banc(tmp_path):
    """Simulateur + pont série + acquisition configurée en liaison série."""
    a_fermer = []

    def fabriquer(*, bed_label='REA-07', sim_kwargs=None, **surcharges):
        port = port_libre()
        sim, fil = lancer_simulateur(port, bed_label=bed_label, **(sim_kwargs or {}))
        pont = PontSerie(port).demarrer()
        cfg = valider(_brut(tmp_path, port_serie=pont.chemin, **surcharges))
        base = Base(tmp_path / 'mx800.db', version_module='test')
        rapporteur = RapporteurEtat(tmp_path / 'status.json',
                                    site=cfg.site.nom, salle=cfg.site.salle)
        acq = ACQ.Acquisition(cfg, base, rapporteur, consulter_arp=False)
        acq.ouvrir_liaison()
        a_fermer.extend([acq, pont, sim])
        return acq, base, rapporteur, pont, sim

    yield fabriquer
    for objet in a_fermer:
        try:
            objet.fermer('fin de test') if isinstance(objet, ACQ.Acquisition) \
                else objet.arreter()
        except OSError:
            pass


def test_numerics_par_la_liaison_serie(banc):
    acq, base, rapporteur, pont, sim = banc()
    assert isinstance(acq.liaison, TR.LiaisonSerie)
    assert pomper(acq, 10.0, lambda: acq.machine.etat is Etat.ASSOCIE), \
        "pas d'association par la liaison série"
    # La salle vient du moniteur, comme en LAN : c'est son étiquette de lit.
    assert acq.salle == 'REA-07'
    assert acq.moniteur is not None and acq.moniteur.mac == ''

    acq.demarrer_intervention('SERIE-0001')
    assert pomper(acq, 10.0, lambda: acq.machine.etat is Etat.ACQUISITION)
    pomper(acq, 2.0)
    lignes = base.conn.execute("SELECT COUNT(*) FROM mesures").fetchone()[0]
    assert lignes > 0
    session = base.conn.execute("SELECT salle, moniteur_ip FROM sessions").fetchone()
    assert session['salle'] == 'REA-07'
    assert session['moniteur_ip'] == pont.chemin
    assert rapporteur.etat.compteurs.trames_serie_rejetees == 0
    assert sim.stats['mds_confirme'] == 1


def test_courbes_par_la_liaison_serie(banc):
    acq, base, rapporteur, _, _ = banc(
        acquisition={'courbes': True, 'ondes': ONDES})
    assert pomper(acq, 10.0, lambda: acq.machine.etat is Etat.ASSOCIE)
    assert acq.courbes_negociees
    acq.demarrer_intervention('SERIE-0002')
    assert pomper(acq, 10.0,
                  lambda: rapporteur.etat.compteurs.resultats_ondes >= 8), \
        "aucun résultat de courbe reçu par la liaison série"
    acq.arreter_intervention()
    assert base.conn.execute("SELECT COUNT(*) FROM fichiers_courbes").fetchone()[0] == 1


def test_trames_abimees_comptees_sans_arreter_l_acquisition(banc):
    acq, base, rapporteur, pont, _ = banc()
    assert pomper(acq, 10.0, lambda: acq.machine.etat is Etat.ASSOCIE)
    acq.demarrer_intervention('SERIE-0003')
    assert pomper(acq, 10.0, lambda: acq.machine.etat is Etat.ACQUISITION)

    pont.corrompre = 3
    assert pomper(acq, 10.0,
                  lambda: rapporteur.etat.compteurs.trames_serie_rejetees >= 3)
    avant = base.conn.execute("SELECT COUNT(*) FROM mesures").fetchone()[0]
    pomper(acq, 2.0)
    apres = base.conn.execute("SELECT COUNT(*) FROM mesures").fetchone()[0]
    assert apres > avant, "l'acquisition doit survivre à des trames abîmées"
    assert acq.machine.etat is Etat.ACQUISITION


def test_adaptateur_absent_au_demarrage(tmp_path):
    """Le Pi démarre sans adaptateur : pas d'exception, on attend et on réessaie."""
    cfg = valider(_brut(tmp_path, port_serie='/dev/mx800-absent'))
    base = Base(tmp_path / 'mx800.db', version_module='test')
    rapporteur = RapporteurEtat(tmp_path / 'status.json', site='HEGP', salle='')
    acq = ACQ.Acquisition(cfg, base, rapporteur, consulter_arp=False)
    acq.ouvrir_liaison()
    pomper(acq, 1.5)
    assert acq.machine.etat is Etat.DECONNECTE
    acq.fermer('fin de test')


def test_debranchement_puis_rebranchement(banc):
    """
    L'adaptateur USB est débranché en pleine intervention, puis rebranché.
    Le service ne doit ni planter ni rester bloqué : il perd l'association,
    le note comme lacune, et repart seul.
    """
    acq, base, _, pont, sim = banc()
    assert pomper(acq, 10.0, lambda: acq.machine.etat is Etat.ASSOCIE)
    acq.demarrer_intervention('SERIE-0004')
    assert pomper(acq, 10.0, lambda: acq.machine.etat is Etat.ACQUISITION)

    pont.arreter()
    assert pomper(acq, 10.0, lambda: acq.machine.etat is Etat.DECONNECTE), \
        "le débranchement n'a pas été détecté"
    lacunes = [l['type'] for l in base.conn.execute("SELECT type FROM lacunes")]
    assert 'association_perdue' in lacunes

    # Le moniteur, lui, abandonne l'association faute de nouvelles du client.
    assert pomper(acq, 20.0, lambda: sim.etat == sim.LIBRE)
    nouveau = PontSerie(sim.port).demarrer()
    try:
        acq.liaison.peripherique = acq.liaison.adresse = nouveau.chemin
        assert pomper(acq, 20.0, lambda: acq.machine.etat is Etat.ACQUISITION), \
            "l'acquisition n'a pas repris après le rebranchement"
        # même moniteur : l'intervention continue, elle n'est pas coupée en deux
        assert acq.code_intervention == 'SERIE-0004'
    finally:
        nouveau.arreter()


def test_cable_rebranche_sur_un_autre_moniteur(banc):
    """
    Même câble, autre lit : le system_id annoncé change. C'est un autre
    patient, l'intervention en cours doit être close.
    """
    acq, base, _, pont, sim = banc(bed_label='REA-07')
    assert pomper(acq, 10.0, lambda: acq.machine.etat is Etat.ASSOCIE)
    acq.demarrer_intervention('SERIE-0005')
    assert pomper(acq, 10.0, lambda: acq.machine.etat is Etat.ACQUISITION)

    sim.bed_label, sim.system_id = 'REA-08', b'\x00\x09\xfb\x00\x00\x99'
    acq._perdre("câble déplacé (test)")
    assert pomper(acq, 20.0, lambda: acq.machine.etat is Etat.ASSOCIE
                  and acq.salle == 'REA-08')
    assert acq.intervention_id is None, \
        "changer de moniteur doit clore l'intervention"
