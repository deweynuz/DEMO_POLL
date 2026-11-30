"""Réglages après installation : nom de salle, sans casser la configuration."""
import pytest

from mx800 import config as K
from mx800.stockage import base as B
from outils import console, reglages as R

CONFIG = '''# en-tête
[site]
nom = "HEGP"
# salle vide = celle qu'annonce le moniteur
salle = "S3B3"

[moniteur]
mac = ""
bed_label = "S3B3"   # épinglé
verifier_bed_label = true

[stockage]
chemin = "{donnees}"
'''


@pytest.fixture
def pi(tmp_path, monkeypatch):
    f = tmp_path / 'config.toml'
    f.write_text(CONFIG.format(donnees=tmp_path / 'pi'))
    redemarrages = []
    monkeypatch.setattr(R, 'redemarrer_service', lambda: redemarrages.append(1) or True)
    return f, redemarrages


def lancer(f, *args):
    return console.principal(['--config', str(f), '--sans-couleur', '--port', '1', *args])


def test_modifier_toml_garde_les_commentaires():
    texte = R.modifier_toml(CONFIG, {('site', 'salle'): 'Bloc 4', ('moniteur', 'bed_label'): ''})
    assert 'salle = "Bloc 4"' in texte and 'bed_label = ""' in texte
    assert '# salle vide = celle qu\'annonce le moniteur' in texte and '# en-tête' in texte
    assert 'nom = "HEGP"' in texte and 'verifier_bed_label = true' in texte


def test_modifier_toml_ajoute_une_cle_absente():
    texte = R.modifier_toml('[site]\nnom = "HEGP"\n[moniteur]\nmac = ""\n',
                            {('site', 'salle'): 'S1', ('moniteur', 'bed_label'): ''})
    assert texte == '[site]\nsalle = "S1"\nnom = "HEGP"\n[moniteur]\nbed_label = ""\nmac = ""\n'
    with pytest.raises(R.ErreurReglage):
        R.modifier_toml('[site]\nnom = "x"\n', {('moniteur', 'bed_label'): ''})


def test_salle_impose_un_nom_sans_verrouiller_le_moniteur(pi, capsys):
    f, redemarrages = pi
    assert lancer(f, 'salle', 'Bloc 4') == 0
    cfg = K.charger(f)
    # le nom étiquette les données ; l'étiquette du moniteur n'est plus exigée
    assert cfg.site.salle == 'Bloc 4' and cfg.moniteur.bed_label == ''
    assert redemarrages == [1]
    assert len(list(f.parent.glob('config.toml.bak.*'))) == 1


def test_salle_auto_leve_l_epinglage(pi):
    f, _ = pi
    assert lancer(f, 'salle', 'auto') == 0
    cfg = K.charger(f)
    assert cfg.site.salle == '' and cfg.moniteur.bed_label == ''


def test_salle_sans_argument_ne_change_rien(pi, capsys):
    f, redemarrages = pi
    avant = f.read_text()
    assert lancer(f, 'salle') == 0
    sortie = capsys.readouterr().out
    assert 'S3B3' in sortie and 'épinglé' in sortie
    assert f.read_text() == avant and redemarrages == []


def test_salle_nom_invalide_rien_n_est_ecrit(pi):
    f, redemarrages = pi
    avant = f.read_text()
    assert lancer(f, 'salle', 'a"b') == 1
    assert lancer(f, 'salle', 'x' * 40) == 1
    assert f.read_text() == avant and redemarrages == []


def test_salle_refusee_pendant_une_intervention(pi, capsys):
    f, redemarrages = pi
    cfg = K.charger(f)
    b = B.Base(cfg.base)
    b.ouvrir_intervention('HEGP-S3B3-2026-0001', site='HEGP', salle='S3B3')
    b.fermer()
    avant = f.read_text()
    assert lancer(f, 'salle', 'Bloc 4') == 1
    assert 'en cours' in capsys.readouterr().out
    assert f.read_text() == avant and redemarrages == []
    assert lancer(f, 'salle', 'Bloc 4', '--forcer') == 0
    assert K.charger(f).site.salle == 'Bloc 4'



# ─── liaison : réseau ou port série ─────────────────────────────────────────

def test_liaison_passe_en_serie(pi, capsys):
    """Section [liaison] absente au départ : elle est ajoutée, le reste est gardé."""
    f, redemarrages = pi
    assert lancer(f, 'liaison', 'serie', '--port-serie', '/dev/ttyUSB7') == 0
    cfg = K.charger(f)
    assert cfg.serie and cfg.liaison.port_serie == '/dev/ttyUSB7'
    assert cfg.liaison.debit == 115200
    assert cfg.acquisition.mtu == 1000          # maximum sur MIB/RS232
    assert redemarrages == [1]
    texte = f.read_text()
    assert '# salle vide = celle qu\'annonce le moniteur' in texte
    assert 'debit = 115200' in texte            # entier, pas chaîne
    assert 'Fix 115200' in capsys.readouterr().out


def test_liaison_retour_au_reseau(pi):
    f, redemarrages = pi
    assert lancer(f, 'liaison', 'serie', '--port-serie', '/dev/ttyUSB7', '--debit', '19200') == 0
    assert K.charger(f).liaison.debit == 19200
    assert lancer(f, 'liaison', 'lan') == 0
    cfg = K.charger(f)
    assert not cfg.serie and cfg.acquisition.mtu == 1364
    # le port et le débit restent en mémoire pour le prochain passage en série
    assert cfg.liaison.port_serie == '/dev/ttyUSB7' and cfg.liaison.debit == 19200
    assert redemarrages == [1, 1]


def test_liaison_serie_leve_l_epinglage_par_mac(tmp_path, monkeypatch, capsys):
    f = tmp_path / 'config.toml'
    f.write_text(CONFIG.format(donnees=tmp_path / 'pi').replace(
        'mac = ""', 'mac = "00:09:fb:00:00:01"'))
    monkeypatch.setattr(R, 'redemarrer_service', lambda: True)
    assert lancer(f, 'liaison', 'serie', '--port-serie', '/dev/ttyUSB0') == 0
    assert K.charger(f).moniteur.mac == ''
    assert 'épinglage' in capsys.readouterr().out


def test_liaison_sans_argument_ne_change_rien(pi, capsys):
    f, redemarrages = pi
    avant = f.read_text()
    assert lancer(f, 'liaison') == 0
    assert f.read_text() == avant and redemarrages == []
    sortie = capsys.readouterr().out
    assert 'réseau' in sortie and 'mx800 liaison serie' in sortie


def test_liaison_refusee_pendant_une_intervention(pi, capsys):
    f, redemarrages = pi
    cfg = K.charger(f)
    b = B.Base(cfg.base)
    b.ouvrir_intervention('HEGP-S3B3-2026-0001', site='HEGP', salle='S3B3')
    b.fermer()
    avant = f.read_text()
    assert lancer(f, 'liaison', 'serie', '--port-serie', '/dev/ttyUSB0') == 1
    assert f.read_text() == avant and redemarrages == []
    assert 'en cours' in capsys.readouterr().out
    assert lancer(f, 'liaison', 'serie', '--port-serie', '/dev/ttyUSB0', '--forcer') == 0


def test_liaison_serie_choisit_le_seul_adaptateur_branche(pi, monkeypatch):
    f, _ = pi
    monkeypatch.setattr(R, 'ports_serie', lambda: ['/dev/serial/by-id/usb-FTDI_TEST-if00'])
    assert lancer(f, 'liaison', 'serie') == 0
    assert K.charger(f).liaison.port_serie == '/dev/serial/by-id/usb-FTDI_TEST-if00'


def test_liaison_serie_plusieurs_adaptateurs_il_faut_choisir(pi, monkeypatch, capsys):
    f, redemarrages = pi
    monkeypatch.setattr(R, 'ports_serie', lambda: ['/dev/ttyUSB0', '/dev/ttyUSB1'])
    avant = f.read_text()
    assert lancer(f, 'liaison', 'serie') == 1
    assert f.read_text() == avant and redemarrages == []
    assert '--port-serie' in capsys.readouterr().out


def test_ports_serie_prefere_le_nom_stable(tmp_path):
    (tmp_path / 'ttyUSB0').touch()
    assert R.ports_serie(tmp_path) == [str(tmp_path / 'ttyUSB0')]
    (tmp_path / 'serial' / 'by-id').mkdir(parents=True)
    (tmp_path / 'serial' / 'by-id' / 'usb-FTDI_X-if00-port0').touch()
    assert R.ports_serie(tmp_path) == [str(tmp_path / 'serial' / 'by-id' / 'usb-FTDI_X-if00-port0')]


def test_regler_liaison_refuse_un_debit_inconnu(pi):
    f, _ = pi
    avant = f.read_text()
    with pytest.raises(R.ErreurReglage):
        R.regler_liaison(f, 'serie', debit=9600)
    assert f.read_text() == avant
