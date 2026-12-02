"""
Liaisons avec le moniteur : LAN (UDP) ou port MIB/RS232 (série).

Le protocole Data Export est le même sur les deux liaisons ; seul le transport
change. Tout ce qui est au-dessus — association, polls, décodage — ignore par
où passent les octets : il appelle `envoyer(message)` et `recevoir()`.

Pourquoi une liaison série : en réanimation la prise réseau du moniteur est
prise par le réseau clinique (ICCA), et l'export LAN n'y est de toute façon pas
disponible. Le port MIB/RS232, lui, reste utilisable en parallèle.

Source : PIPG rév. G.0, « Transport Protocols for the MIB/RS232 Interface »,
p. 30-31 (Fixed Baudrate Protocol). Le tramage est vérifié contre les deux
exemples chiffrés du guide (p. 31, repris dans tests/test_transport.py).
Essayé sur un MX800 le 30/11/2026 (numerics et courbes, 115 200 bauds).

Le protocole AutoSpeed (IrDA, p. 32) n'est pas implémenté : le moniteur doit
être réglé sur « Fix 115200 » ou « Fix 19200 » (p. 22).

Dépendance : aucune. La liaison série passe par `termios` (bibliothèque
standard, Linux), pas par pyserial : rien à installer sur le Pi.
"""

from __future__ import annotations

import logging
import os
import select
import socket
import struct
import termios
import time
from collections import deque

log = logging.getLogger('mx800.transport')

# ─────────────────────────────────────────────────────────────────────────────
# Tramage du « Fixed Baudrate Protocol » — PIPG p. 30-31
# ─────────────────────────────────────────────────────────────────────────────

BOF = 0xC0            # Beginning Of Frame                         p. 30
EOF = 0xC1            # End Of Frame                               p. 30
ECHAPPEMENT = 0x7D    # Control Escape                             p. 31
MASQUE_ECHAPPEMENT = 0x20   # « complement bit 5 »                 p. 31
_A_ECHAPPER = (BOF, EOF, ECHAPPEMENT)                            # p. 31

PROTOCOLE_DATA_EXPORT = 0x11   # FrameHdr.protocol_id              p. 30
TYPE_MESSAGE = 0x01            # FrameHdr.msg_type : Association
                               # Control ou Data Export Command    p. 31

# p. 30 : « The baudrate can be set to 115kBit/s or 19.2kBit/s. » 1 bit de
# start, 8 bits de données, pas de parité, 1 bit de stop, pas de contrôle de flux.
DEBIT_DEFAUT = 115200
DEBITS = {19200: termios.B19200, 115200: termios.B115200}

# p. 71 : « The largest negotiable MTU is 1364 bytes for the LAN interface and
# 1000 Bytes for the MIB/RS232 interface. »
MTU_MAX_SERIE = 1000

# p. 30 : « The monitor will process up to 4 frames within 128ms. If a client
# sends more frames, additional frames are ignored. » Ignorées SANS signal :
# un poll perdu ainsi ne se verrait qu'à l'absence de réponse. On s'impose
# donc la limite à l'émission, avec une marge sur la fenêtre.
TRAMES_PAR_FENETRE = 4
FENETRE_S = 0.160

#: Garde-fou : au-delà, on n'est plus dans une trame mais dans du bruit.
TAILLE_MAX_TRAME = 4096


def fcs16(donnees: bytes) -> int:
    """
    FCS 16 bits, p. 31 : CRC-CCITT « not the popular XMODEM variation »,
    calculé comme dans IrLAP et PPP (RFC 1171), et dont on transmet le
    complément à un. Soit : polynôme réfléchi 0x8408, initialisé à 0xFFFF,
    complémenté. La valeur renvoyée est celle qui part sur la ligne, octet de
    poids faible en premier.

    Exemples du guide (p. 31) : 3A 71 -> 9B 26 sur la ligne ; 3A 91 -> 95 C1.
    """
    fcs = 0xFFFF
    for octet in donnees:
        fcs ^= octet
        for _ in range(8):
            fcs = (fcs >> 1) ^ 0x8408 if fcs & 1 else fcs >> 1
    return fcs ^ 0xFFFF


def encadrer(message: bytes) -> bytes:
    """
    Message Data Export -> trame série.

    BOF | en-tête (protocol_id, msg_type, longueur u16) | message | FCS | EOF

    p. 30-31. La longueur de l'en-tête est celle du message, sans les octets
    de transparence. Le FCS couvre l'en-tête et le message ; il est émis octet
    de poids faible en premier. La transparence s'applique à tout ce qui est
    entre BOF et EOF, FCS compris (second exemple du guide, p. 31-32).
    """
    corps = struct.pack('>BBH', PROTOCOLE_DATA_EXPORT, TYPE_MESSAGE,
                        len(message)) + message
    corps += struct.pack('<H', fcs16(corps))
    trame = bytearray([BOF])
    for octet in corps:
        if octet in _A_ECHAPPER:
            trame += bytes((ECHAPPEMENT, octet ^ MASQUE_ECHAPPEMENT))
        else:
            trame.append(octet)
    trame.append(EOF)
    return bytes(trame)


class Desencadreur:
    """
    Flux d'octets -> messages Data Export, au fil de l'eau.

    Une trame abîmée n'est JAMAIS remise à l'appelant : elle est comptée dans
    `erreurs` avec son motif, puis jetée. Le compteur est remonté dans l'état
    du service — une liaison série qui perd des trames doit se voir, pas
    seulement produire des trous dans les données.

    p. 280 : vérifier que les messages au checksum faux sont bien jetés, et
    borner la taille d'une trame au cas où un EOF se perd.
    """

    def __init__(self):
        self._tampon = bytearray()
        self._dans_trame = False
        self._echappe = False
        self.trames = 0
        self.erreurs = 0
        self.ignorees = 0      # trames intactes mais d'un type inconnu
        self.dernier_motif = ''

    def _rejeter(self, motif: str):
        self.erreurs += 1
        self.dernier_motif = motif
        log.debug("trame série rejetée : %s", motif)

    def alimenter(self, octets: bytes) -> list[bytes]:
        messages = []
        for octet in octets:
            if octet == BOF:
                if self._dans_trame and self._tampon:
                    self._rejeter("nouvelle trame avant la fin de la précédente")
                self._tampon.clear()
                self._dans_trame, self._echappe = True, False
            elif not self._dans_trame:
                continue                      # bruit entre deux trames
            elif octet == EOF:
                self._dans_trame = False
                if self._echappe:
                    # p. 31, Frame Abort : 0x7D suivi de EOF, sans FCS
                    self._rejeter("trame abandonnée par l'émetteur")
                else:
                    message = self._verifier(bytes(self._tampon))
                    if message is not None:
                        self.trames += 1
                        messages.append(message)
                self._tampon.clear()
                self._echappe = False
            elif octet == ECHAPPEMENT:
                self._echappe = True
            else:
                self._tampon.append(octet ^ MASQUE_ECHAPPEMENT
                                    if self._echappe else octet)
                self._echappe = False
                if len(self._tampon) > TAILLE_MAX_TRAME:
                    self._rejeter(f"trame de plus de {TAILLE_MAX_TRAME} octets")
                    self._tampon.clear()
                    self._dans_trame = False
        return messages

    def _verifier(self, corps: bytes) -> bytes | None:
        if len(corps) < 6:
            self._rejeter(f"trame trop courte ({len(corps)} octets)")
            return None
        recu = struct.unpack_from('<H', corps, len(corps) - 2)[0]
        calcule = fcs16(corps[:-2])
        if recu != calcule:
            self._rejeter(f"FCS invalide (reçu 0x{recu:04X}, calculé 0x{calcule:04X})")
            return None
        protocole, type_message, longueur = struct.unpack_from('>BBH', corps, 0)
        message = corps[4:-2]
        if protocole != PROTOCOLE_DATA_EXPORT or type_message != TYPE_MESSAGE:
            # p. 31 : « If a client receives messages with an unknown
            # protocol_id or msg_type, it should ignore the message. »
            # Ce n'est pas une erreur de transmission : la trame est intacte.
            self.ignorees += 1
            log.debug("trame série ignorée : protocol_id 0x%02X, msg_type 0x%02X",
                      protocole, type_message)
            return None
        if longueur != len(message):
            self._rejeter(f"longueur annoncée {longueur}, reçue {len(message)}")
            return None
        return message


# ─────────────────────────────────────────────────────────────────────────────
# Liaisons
# ─────────────────────────────────────────────────────────────────────────────

class LiaisonIndisponible(OSError):
    """La liaison ne peut pas être ouverte ou vient de tomber. Réessayer."""


class LiaisonUDP:
    """LAN : un datagramme = un message. Comportement historique du module."""

    genre = 'lan'

    def __init__(self, port_local: int, port_moniteur: int):
        self.port_local = port_local
        self.port_moniteur = port_moniteur
        self.sock: socket.socket | None = None
        self.adresse = ''

    @property
    def ouverte(self) -> bool:
        return self.sock is not None

    def ouvrir(self):
        """
        PAS de SO_REUSEADDR : en UDP il autoriserait deux sockets à se lier au
        même port, et les datagrammes du moniteur seraient répartis entre eux
        au hasard. Deux instances du service se voleraient la moitié des
        mesures, chacune croyant fonctionner. Constaté le 09/09/2026 : une
        suite de tests lancée pendant que le service tournait recevait des
        paquets du vrai moniteur. Mieux vaut un échec franc au démarrage.
        """
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.settimeout(0.2)
        try:
            self.sock.bind(('', self.port_local))
        except OSError as e:
            self.sock.close()
            self.sock = None
            raise RuntimeError(
                f"port {self.port_local} déjà utilisé ({e}). Une autre instance "
                f"du service tourne-t-elle ? « sudo ss -lunp | grep {self.port_local} »"
            ) from e

    def envoyer(self, donnees: bytes):
        """
        Un envoi peut échouer sans que rien ne soit cassé : tant que le
        moniteur est éteint, eth0 n'a pas de porteuse, donc pas de route, et
        sendto lève « Network is unreachable ». C'est exactement la situation
        d'une reprise de courant, où le Pi démarre avant le moniteur. Ce n'est
        pas une raison d'arrêter le service : on le signale, et la boucle
        d'acquisition réessaie avec son backoff.
        """
        if self.sock and self.adresse:
            try:
                self.sock.sendto(donnees, (self.adresse, self.port_moniteur))
            except OSError as e:
                raise LiaisonIndisponible(
                    f"envoi vers {self.adresse} impossible ({e.strerror or e}) — "
                    f"câble débranché ou moniteur éteint ?") from e

    def recevoir(self) -> bytes | None:
        try:
            donnees, pair = self.sock.recvfrom(65535)
        except socket.timeout:
            return None
        except OSError as e:
            log.error("réception impossible : %s", e)
            return None
        if pair[0] != self.adresse:
            log.warning("paquet ignoré : reçu de %s, attendu de %s",
                        pair[0], self.adresse)
            return None
        return donnees

    def fermer(self):
        if self.sock:
            self.sock.close()
            self.sock = None


class LiaisonSerie:
    """
    Port MIB/RS232 du moniteur, via un adaptateur USB-RS232 (/dev/ttyUSB0).

    8 bits, sans parité, 1 bit de stop, aucun contrôle de flux (p. 30). Le
    câble ne porte que la masse, TxD et RxD — broches 4, 5 et 7 du RJ45 du
    moniteur pour les séries MP20-90 et MX (p. 18).

    L'adaptateur peut être absent au démarrage ou débranché en cours de route.
    Ce n'est pas une raison d'arrêter le service : `ouvrir()` et les
    entrées-sorties lèvent LiaisonIndisponible, et la boucle d'acquisition
    réessaie avec son backoff habituel.
    """

    genre = 'serie'

    def __init__(self, peripherique: str, debit: int = DEBIT_DEFAUT,
                 attente_s: float = 0.2):
        if debit not in DEBITS:
            raise ValueError(f"débit série non géré : {debit}")
        self.peripherique = peripherique
        self.debit = debit
        self.attente_s = attente_s
        self.fd: int | None = None
        self.desencadreur = Desencadreur()
        self._file: deque[bytes] = deque()
        self._emissions: deque[float] = deque(maxlen=TRAMES_PAR_FENETRE)
        #: Sur une liaison point à point, « l'adresse » du moniteur est le port.
        self.adresse = peripherique

    @property
    def ouverte(self) -> bool:
        return self.fd is not None

    def ouvrir(self):
        try:
            fd = os.open(self.peripherique,
                         os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        except OSError as e:
            raise LiaisonIndisponible(
                f"{self.peripherique} inaccessible ({e.strerror}). L'adaptateur "
                f"USB-RS232 est-il branché, et l'utilisateur du service est-il "
                f"dans le groupe dialout ?") from e
        try:
            attrs = termios.tcgetattr(fd)
            vitesse = DEBITS[self.debit]
            # mode brut : aucun traitement des octets par le noyau
            attrs[0] = 0                                             # iflag
            attrs[1] = 0                                             # oflag
            attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL  # cflag : 8N1
            attrs[3] = 0                                             # lflag
            attrs[4] = attrs[5] = vitesse
            attrs[6][termios.VMIN] = 0
            attrs[6][termios.VTIME] = 0
            termios.tcsetattr(fd, termios.TCSANOW, attrs)
            termios.tcflush(fd, termios.TCIOFLUSH)
        except (termios.error, OSError) as e:
            os.close(fd)
            raise LiaisonIndisponible(
                f"{self.peripherique} : réglage du port impossible ({e})") from e
        self.fd = fd
        self.desencadreur = Desencadreur()
        self._file.clear()
        log.info("Liaison série ouverte : %s, %d bauds, 8N1",
                 self.peripherique, self.debit)

    def envoyer(self, donnees: bytes):
        if self.fd is None:
            return
        trame = encadrer(donnees)
        # Limite du moniteur : 4 trames par 128 ms, le surplus est ignoré
        # (p. 30). Si la fenêtre est pleine, on attend qu'elle se libère.
        if len(self._emissions) == TRAMES_PAR_FENETRE:
            attente = self._emissions[0] + FENETRE_S - time.monotonic()
            if attente > 0:
                time.sleep(attente)
        self._emissions.append(time.monotonic())
        try:
            while trame:
                try:
                    ecrits = os.write(self.fd, trame)
                except BlockingIOError:
                    select.select([], [self.fd], [], 1.0)
                    continue
                trame = trame[ecrits:]
        except OSError as e:
            self.fermer()
            raise LiaisonIndisponible(
                f"{self.peripherique} : écriture impossible ({e.strerror})") from e

    def recevoir(self) -> bytes | None:
        """Un message par appel ; None s'il n'y en a pas de complet."""
        if self._file:
            return self._file.popleft()
        if self.fd is None:
            return None
        try:
            pret, _, _ = select.select([self.fd], [], [], self.attente_s)
            if not pret:
                return None
            octets = os.read(self.fd, 4096)
        except BlockingIOError:
            return None
        except OSError as e:
            self.fermer()
            raise LiaisonIndisponible(
                f"{self.peripherique} : lecture impossible ({e.strerror})") from e
        if not octets:
            # Lecture vide sur un descripteur signalé prêt : le périphérique a
            # disparu (adaptateur USB débranché).
            self.fermer()
            raise LiaisonIndisponible(f"{self.peripherique} a disparu")
        self._file.extend(self.desencadreur.alimenter(octets))
        return self._file.popleft() if self._file else None

    def fermer(self):
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None
