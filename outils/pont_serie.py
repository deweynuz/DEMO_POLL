"""
Pont série <-> simulateur.

Le simulateur MX800 parle UDP. Ce pont lui ajoute un « port MIB/RS232 » : il
crée un pseudo-terminal, y lit les trames série du module d'acquisition, en
extrait les messages et les remet au simulateur en UDP — et fait le chemin
inverse pour les réponses.

    module d'acquisition  ⇄  /dev/pts/N  ⇄  pont  ⇄  UDP  ⇄  simulateur

Il sert aux tests automatisés de la liaison série, et à la mise au point sur
le Pi sans moniteur :

    python3 -m outils.simulateur --port 24105 &
    python3 -m outils.pont_serie --port 24105
    # -> affiche le périphérique à mettre dans [liaison] port_serie

Ce n'est PAS une validation du tramage : le pont utilise le même code
d'encadrement que le module. Il prouve que la chaîne fonctionne de bout en
bout, pas que les trames sont celles qu'attend un vrai moniteur.
"""

from __future__ import annotations

import argparse
import logging
import os
import select
import socket
import threading
import tty

from mx800 import transport as TR

log = logging.getLogger('mx800.pont_serie')


class PontSerie:
    def __init__(self, port_simulateur: int, adresse: str = '127.0.0.1'):
        self.cible = (adresse, port_simulateur)
        self.maitre, self.esclave = os.openpty()
        tty.setraw(self.esclave)
        #: périphérique à donner au module d'acquisition
        self.chemin = os.ttyname(self.esclave)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind((adresse, 0))
        self.desencadreur = TR.Desencadreur()
        self._arret = threading.Event()
        self._fil: threading.Thread | None = None
        #: panne injectable : abîmer les N prochaines trames vers le module
        self.corrompre = 0
        self.vers_module = 0
        self.vers_simulateur = 0

    def demarrer(self) -> 'PontSerie':
        self._fil = threading.Thread(target=self._boucle, daemon=True)
        self._fil.start()
        return self

    def _boucle(self):
        while not self._arret.is_set():
            try:
                prets, _, _ = select.select([self.maitre, self.sock], [], [], 0.05)
            except (OSError, ValueError):
                return
            for source in prets:
                try:
                    if source is self.sock:
                        message, _ = self.sock.recvfrom(65535)
                        trame = bytearray(TR.encadrer(message))
                        if self.corrompre > 0:
                            self.corrompre -= 1
                            trame[len(trame) // 2] ^= 0x01
                        os.write(self.maitre, bytes(trame))
                        self.vers_module += 1
                    else:
                        for message in self.desencadreur.alimenter(
                                os.read(self.maitre, 4096)):
                            self.sock.sendto(message, self.cible)
                            self.vers_simulateur += 1
                except OSError:
                    if self._arret.is_set():
                        return

    def arreter(self):
        """Ferme les deux bouts : pour le module, c'est un adaptateur débranché."""
        self._arret.set()
        if self._fil:
            self._fil.join(timeout=2.0)
        for fd in (self.maitre, self.esclave):
            try:
                os.close(fd)
            except OSError:
                pass
        self.sock.close()


def principal(argv=None):
    ap = argparse.ArgumentParser(description="Pont série vers le simulateur MX800")
    ap.add_argument('--adresse', default='127.0.0.1')
    ap.add_argument('--port', type=int, default=24105,
                    help="port UDP du simulateur")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(message)s')
    pont = PontSerie(args.port, args.adresse).demarrer()
    print(f"Périphérique série simulé : {pont.chemin}")
    print("À mettre dans la configuration :")
    print(f'  [liaison]\n  type = "serie"\n  port_serie = "{pont.chemin}"')
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        pont.arreter()


if __name__ == '__main__':
    principal()
