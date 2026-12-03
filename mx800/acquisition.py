"""
Boucle d'acquisition.

Trois invariants gouvernent ce module, et ils répondent chacun à un défaut
constaté sur le module précédent :

  1. La réassociation est INCONDITIONNELLE. Elle ne dépend ni d'un changement
     d'adresse, ni d'une redécouverte. L'ancien code la subordonnait à
     `found != monitor_ip`, condition jamais vraie : sur 8 646 lignes de
     journal, « Envoi Association Request » n'apparaît qu'une seule fois.

  2. Le MDS Create Event est TOUJOURS confirmé, même si l'Association Response
     est arrivée avant. Sans cela le moniteur ré-émet trois fois puis ABORT à
     ~10 s (comportement capturé sur SALLE1).

  3. Le watchdog est alimenté par le CHEMIN DE DONNÉES. Si plus rien ne
     s'écrit alors qu'on se croit en acquisition, on le journalise en ERROR, on
     force une réassociation, et systemd finit par redémarrer le service faute
     de battement. Un service « actif » qui n'enregistre rien devient
     impossible à ignorer.
"""

from __future__ import annotations

import logging
import time
from collections import deque
from datetime import datetime, timezone

from . import adressage, appairage
from . import pseudonymes as PS
from . import transport as TR
from .config import Configuration
from .controle import FileCommandes
from .etat import RapporteurEtat
from .machine import Etat, MachineEtats
from .protocole import constantes as C, decodage as D, trames as T
from .protocole import ondes as CAT
from .protocole import parametres as PARAM
from .stockage.base import Base, BaseIdentites
from .stockage.courbes import EcrivainCourbes

log = logging.getLogger('mx800.acquisition')

#: Attributs porteurs de valeurs numériques (PIPG p. 76-77). Définis dans
#: constantes.py ; l'ancienne valeur 0x0951 de l'attribut composé était FAUSSE
#: et faisait jeter toutes les mesures composées : PNI, PA invasive, ST.
ATTR_NU_VAL_OBS      = C.NOM_ATTR_NU_VAL_OBS
ATTR_NU_CMPD_VAL_OBS = C.NOM_ATTR_NU_CMPD_VAL_OBS

DELAI_REPONSE_ASSOC_S = 5.0     # au-delà, on considère la demande perdue
MARGE_KEEPALIVE       = 0.4     # fraction du timeout négocié

#: Durée demandée dans PollDataReqPeriod (PIPG p. 60). La requête doit être
#: renouvelée AVANT expiration (p. 61) ; on la renouvelle à la moitié.
PERIODE_ACTIVE_POLL_ETENDU_S = 30.0
#: Nombre de dégradations tolérées avant de couper les courbes. La perte des
#: courbes ne doit JAMAIS faire tomber les numerics.
ECHECS_COURBES_AVANT_COUPURE = 3

#: Écart minimal entre heure murale et horloge monotone pour parler de saut
#: d'horloge. La boucle tourne en dizaines de ms : 2 s n'est jamais du bruit.
SEUIL_SAUT_HORLOGE_S = 2.0
#: Tant que l'heure n'est pas synchronisée, NTP est revérifié à ce rythme.
PERIODE_VERIF_NTP_S = 60.0
#: Moniteur en veille : le watchdog de données attend ce multiple du seuil.
FACTEUR_SEUIL_VEILLE = 5


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='milliseconds')


class Acquisition:
    """
    Une itération = un appel à `tick()`. `executer()` boucle dessus.
    Ce découpage permet aux tests de piloter la boucle pas à pas.
    """

    def __init__(self, config: Configuration, base: Base, rapporteur: RapporteurEtat,
                 *, horloge=time.monotonic, chemin_baux=adressage.BAUX_DNSMASQ,
                 interface: str = 'eth0', commandes: FileCommandes | None = None,
                 port_moniteur: int = C.PORT_MONITEUR,
                 port_local: int = C.PORT_LOCAL,
                 consulter_arp: bool = True, horloge_murale=time.time):
        self.config = config
        #: heure du Pi (secondes Unix). Comparée à `horloge` (monotone), elle
        #: révèle les sauts d'heure : synchro NTP tardive après une coupure.
        self.horloge_murale = horloge_murale
        self.port_moniteur = port_moniteur
        self.port_local = port_local
        self.consulter_arp = consulter_arp
        self.commandes = commandes
        self.base = base
        self.rapporteur = rapporteur
        self.horloge = horloge
        self.chemin_baux = chemin_baux
        self.interface = interface

        self.machine = MachineEtats(
            backoff_min_s=config.surveillance.backoff_min_s,
            backoff_max_s=config.surveillance.backoff_max_s,
            horloge=horloge,
            session_ouverte=lambda: self.session_id is not None,
            au_changement=self._sur_transition)

        #: LAN (UDP) ou port MIB/RS232 : le reste du module ne fait pas la
        #: différence, il envoie et reçoit des messages Data Export.
        self.liaison = (
            TR.LiaisonSerie(config.liaison.port_serie, config.liaison.debit)
            if config.serie else TR.LiaisonUDP(port_local, port_moniteur))
        self.adresse: str = ''
        #: Moniteur appris, mémorisé dans le volume de données. C'est lui qui
        #: donne la salle : le Pi change de bloc, la salle suit l'appareil.
        self.moniteur: appairage.Moniteur | None = (
            appairage.charger(config.stockage.chemin)
            if config.moniteur.appairage_auto else None)
        self.session_id: int | None = None
        self.intervention_id: int | None = None
        self.code_intervention: str | None = None
        self.courbes_negociees = False
        self.timeout_association_s = 10.0
        self.bed_label = ''

        self._invoke = 1
        self._rejets_serie_cumules = 0   # rejets des ouvertures précédentes du port
        self._t_demande_assoc = 0.0
        self._t_dernier_poll = 0.0
        self._t_dernier_keepalive = 0.0
        self._t_derniere_ecriture = 0.0
        self._t_debut_silence: float | None = None
        #: heure UTC de la dernière écriture, et début du trou en cours : une
        #: interruption est enregistrée comme INTERVALLE à la reprise.
        self._utc_derniere_ecriture: str | None = None
        self._debut_trou_utc: str | None = None
        self._echecs_watchdog = 0
        # horloge du Pi
        self._repere_horloge: tuple[float, float] | None = None   # (murale, monotone)
        self._t_verif_ntp = 0.0
        self._horloge_synchronisee = False
        self._ecart_session_s: float | None = None
        self._en_cours: dict[int, list] = {}     # invoke_id -> mesures accumulées
        self._horodatage_lot: dict[int, str] = {}

        # courbes
        self.ecrivain_courbes: EcrivainCourbes | None = None
        self.courbes_actives = False
        self.ondes_demandees: list[int] = []
        self.ondes_effectives: list[int] | None = None
        self._t_poll_etendu = 0.0
        self._sequence_attendue: int | None = None
        self._dernier_reltime_ondes: int | None = None
        self._echecs_courbes = 0
        self._masques_par_canal: dict[int, dict[int, int]] = {}
        #: les courbes sont voulues pour l'intervention en cours. Survit à la
        #: perte d'association et au redémarrage du service : les courbes sont
        #: rouvertes (nouveau fichier) à chaque association. Avant ce drapeau,
        #: une seule coupure les arrêtait jusqu'à la fin de l'intervention.
        self._courbes_intervention = False

        # démographiques
        self.identites = BaseIdentites(config.base_identites)
        self.demographiques: D.Demographiques | None = None
        self.empreinte_patient: str | None = None
        self.mode_operation: int | None = None
        self._t_dernier_demog = 0.0
        #: patient admis dont l'intervention attend des données valides
        self._candidat: D.Demographiques | None = None
        self._tampon: deque = deque()
        self._lots_valides = 0

        # Empreintes patient hachées (03/12/2026 : l'IPP, ou « NOM|Prénom »,
        # était stocké en clair). Les lignes héritées sont converties AVANT la
        # reprise d'une intervention ouverte, pour que le même patient soit
        # reconnu.
        self._sel = PS.charger_sel(config.stockage.chemin)
        self.base.pseudonymiser_empreintes(self._empreinte)

        # Reprise après redémarrage. Le watchdog de données peut faire
        # redémarrer le service EN PLEINE INTERVENTION : sans reprise, le cas
        # serait coupé en deux enregistrements distincts.
        self._reprendre_intervention_ouverte()

    # ── utilitaires ─────────────────────────────────────────────────────────

    def _empreinte(self, identifiant: str | None) -> str | None:
        return PS.empreinte(identifiant, self._sel)

    @property
    def salle(self) -> str:
        """
        La salle vient du moniteur, pas d'un fichier : le Pi est déplacé d'un
        bloc à l'autre et doit suivre. Une valeur en configuration force le nom
        quand l'étiquette de lit est absente ou fantaisiste.
        """
        if self.config.site.salle:
            return self.config.site.salle
        if self.moniteur:
            return self.moniteur.salle
        return 'inconnue'

    def _prochain_invoke(self) -> int:
        self._invoke = (self._invoke % 0xFFFE) + 1
        return self._invoke

    def _sur_transition(self, t):
        self.base.enregistrer_evenement(
            niveau='WARNING' if t.apres is Etat.DECONNECTE else 'INFO',
            message=t.motif, session_id=self.session_id,
            etat_avant=str(t.avant), etat_apres=str(t.apres))
        self.rapporteur.mettre_a_jour(etat=str(t.apres), productif=self.machine.productif)
        self.rapporteur.ecrire()

    def _envoyer(self, donnees: bytes):
        try:
            self.liaison.envoyer(donnees)
        except TR.LiaisonIndisponible as e:
            self._liaison_tombee(str(e))

    def _liaison_tombee(self, motif: str):
        """
        Adaptateur USB-RS232 débranché, câble arraché. La liaison s'est fermée
        d'elle-même ; on perd l'association et la boucle retentera d'ouvrir le
        port à chaque essai, avec le backoff habituel. Le service ne s'arrête
        pas : rebrancher suffit.
        """
        log.error("Liaison perdue : %s", motif)
        if self.machine.etat is not Etat.DECONNECTE:
            self._perdre(f"liaison perdue : {motif}")

    # ── cycle de vie ────────────────────────────────────────────────────────

    def ouvrir_liaison(self):
        """
        LAN : un port déjà pris est une erreur franche (cf. LiaisonUDP.ouvrir).
        Série : un adaptateur absent n'en est pas une — le Pi peut démarrer
        avant qu'on le branche. La boucle réessaiera à chaque tentative
        d'association.
        """
        try:
            self.liaison.ouvrir()
        except TR.LiaisonIndisponible as e:
            log.warning("%s — nouvel essai à la prochaine tentative d'association", e)

    #: ancien nom, conservé pour les appelants existants
    ouvrir_socket = ouvrir_liaison

    def fermer(self, motif: str = 'arrêt'):
        if self.session_id is not None:
            self._fermer_session(motif)
        if self.liaison.ouverte:
            if self.adresse and self.machine.etat is not Etat.DECONNECTE:
                self._envoyer(T.RELEASE_REQUEST)
        self.liaison.fermer()
        self.identites.fermer()

    # ── interventions ───────────────────────────────────────────────────────

    def demarrer_intervention(self, code: str, *, courbes: bool | None = None,
                              ouverture: str = 'manuelle') -> int:
        if self.intervention_id is not None:
            self.arreter_intervention()
        self.intervention_id = self.base.ouvrir_intervention(
            code, site=self.config.site.nom, salle=self.salle,
            courbes=self.config.acquisition.courbes if courbes is None else courbes,
            ouverture=ouverture)
        self.code_intervention = code
        self.rapporteur.mettre_a_jour(intervention=code)
        log.info("Intervention %s démarrée (%s)", code, ouverture)
        self._courbes_intervention = (self.config.acquisition.courbes
                                      if courbes is None else courbes)
        if self._courbes_intervention:
            self._ouvrir_courbes()
        return self.intervention_id

    def arreter_intervention(self):
        if self.intervention_id is None:
            return
        self.base.vider_lot()
        self._fermer_courbes()
        self.base.fermer_intervention(self.intervention_id)
        log.info("Intervention %s terminée", self.code_intervention)
        self.intervention_id = None
        self.code_intervention = None
        self._courbes_intervention = False
        self.rapporteur.mettre_a_jour(intervention=None)

    # ── courbes ─────────────────────────────────────────────────────────────

    def _ouvrir_courbes(self):
        """
        Ouvre un fichier de courbes. Ne lève JAMAIS : la perte des courbes ne
        doit pas faire tomber les numerics. Le 01/12/2026, le service s'est
        arrêté à l'ouverture de chaque intervention puis l'a reprise sans
        courbes ; l'erreur est désormais journalisée et tracée en lacune.
        """
        try:
            self._ouvrir_courbes_ou_lever()
        except Exception as e:                       # noqa: BLE001
            log.exception("Ouverture des courbes impossible pour %s — les "
                          "numerics continuent", self.code_intervention)
            if self.ecrivain_courbes is not None:
                try:
                    self.ecrivain_courbes.fermer(fin_utc=_utc())
                except Exception:                    # noqa: BLE001
                    log.exception("fermeture du fichier de courbes")
                self.ecrivain_courbes = None
            self.base.enregistrer_lacune(
                type='courbes_indisponibles', session_id=self.session_id,
                intervention_id=self.intervention_id,
                detail=f"{type(e).__name__}: {e}")
            self.rapporteur.mettre_a_jour(
                alerte=f"courbes indisponibles : {type(e).__name__}: {e}")

    def _ouvrir_courbes_ou_lever(self):
        if self.ecrivain_courbes is not None or not self.code_intervention:
            return
        if not self.courbes_negociees:
            log.warning("Courbes demandées pour %s mais non négociées avec le "
                        "moniteur : seuls les numerics seront enregistrés.",
                        self.code_intervention)
            return
        session = self.base.conn.execute(
            "SELECT moniteur_reltime, moniteur_datetime_utc, ecart_horloge_s "
            "FROM sessions WHERE id=?", (self.session_id,)).fetchone()
        chemin = (self.config.courbes_dir /
                  f"{self.code_intervention}_{_utc()[:19].replace(':', '')}.h5")
        self.ecrivain_courbes = EcrivainCourbes(
            chemin, intervention=self.code_intervention,
            site=self.config.site.nom, salle=self.salle,
            session_id=self.session_id, debut_utc=_utc(),
            moniteur_reltime=session['moniteur_reltime'] if session else None,
            moniteur_datetime_utc=(session['moniteur_datetime_utc'] or '') if session else '',
            ecart_horloge_s=session['ecart_horloge_s'] if session else None)
        log.info("Courbes -> %s", chemin)
        self._demander_liste_ondes()
        # Le contexte statique arrive normalement multiplexé, un objet par
        # 1024 ms (p. 287). On le demande explicitement pour connaître tout de
        # suite la période d'échantillonnage de chaque onde : sans elle, les
        # premiers blocs seraient jetés — on ne stocke pas un signal dont on
        # ignore la fréquence (p. 84).
        self._envoyer(T.construire_poll_request(
            self._prochain_invoke(), C.NOM_MOC_VMO_METRIC_SA_RT,
            C.NOM_ATTR_GRP_VMO_STATIC))
        self._demander_poll_etendu(force=True)

    def _fermer_courbes(self):
        if self.ecrivain_courbes is None:
            return
        ecrivain = self.ecrivain_courbes
        stats = ecrivain.fermer(fin_utc=_utc())
        chemin = ecrivain.chemin
        octets = chemin.stat().st_size if chemin.exists() else 0
        try:
            somme = ecrivain.empreinte_sha256() if chemin.exists() else None
        except OSError:
            log.exception("empreinte de %s impossible", chemin)
            somme = None
        self.base.enregistrer_fichier_courbes(
            intervention_id=self.intervention_id, session_id=self.session_id,
            chemin=str(chemin), debut_utc=ecrivain.debut_utc or None,
            fin_utc=_utc(), octets=octets, sha256=somme,
            canaux=','.join(stats))
        for nom, s in stats.items():
            log.info("Courbe %s : %d échantillons, %d manquants, complétude %.2f %%",
                     nom, s['echantillons'], s['manquants'], s['completude'])
        self.ecrivain_courbes = None
        self._sequence_attendue = None

    def _demander_liste_ondes(self):
        """
        SET PRIORITY LIST puis GET pour relire la liste EFFECTIVE (PIPG p. 63-64).
        Le moniteur ignore silencieusement les entrées invalides ou en excès
        (p. 287) : sans relecture, on croirait avoir demandé ce qu'on n'a pas.
        """
        self.ondes_demandees = self.config.physio_ids_ondes
        if not self.ondes_demandees:
            return
        self.ondes_effectives = None
        self._envoyer(T.construire_set_liste_priorite(
            self._prochain_invoke(), self.ondes_demandees))
        self._envoyer(T.construire_get_liste_priorite(self._prochain_invoke()))

    def _sur_liste_ondes(self, apdu):
        try:
            attributs, _ = D.decoder_liste_attributs(apdu.donnees, 6)
            brut = attributs.get(C.NOM_ATTR_POLL_RTSA_PRIO_LIST)
            if brut is None or len(brut) < 4:
                return
            import struct as _s
            nombre, _ = _s.unpack_from('>HH', brut, 0)
            effectives = [_s.unpack_from('>I', brut, 4 + 4 * i)[0] & 0xFFFF
                          for i in range(nombre)]
        except (D.ErreurDecodage, Exception) as e:
            log.warning("liste de priorité illisible : %s", e)
            return

        self.ondes_effectives = effectives
        manquantes = [p for p in self.ondes_demandees if p not in effectives]
        if manquantes:
            noms = ', '.join((CAT.CATALOGUE[p].nom if p in CAT.CATALOGUE
                              else f'0x{p:04X}') for p in manquantes)
            log.error("Le moniteur n'a pas retenu %d onde(s) demandée(s) : %s. "
                      "Label inexistant, objet indisponible, ou limites 3 ECG / "
                      "8 non-ECG dépassées (PIPG p. 287).", len(manquantes), noms)
            self.base.enregistrer_lacune(
                type='ondes_non_retenues', session_id=self.session_id,
                intervention_id=self.intervention_id, detail=noms)
        else:
            log.info("Liste d'ondes confirmée par le moniteur : %d onde(s)",
                     len(effectives))

    def _demander_poll_etendu(self, force: bool = False):
        maintenant = self.horloge()
        if not force and maintenant - self._t_poll_etendu < PERIODE_ACTIVE_POLL_ETENDU_S / 2:
            return
        self._t_poll_etendu = maintenant
        self._envoyer(T.construire_poll_request_etendu(
            self._prochain_invoke(), C.NOM_MOC_VMO_METRIC_SA_RT,
            C.NOM_ATTR_GRP_TOUS,          # 0 : contexte multiplexé (PIPG p. 287)
            PERIODE_ACTIVE_POLL_ETENDU_S))

    def _degrader_courbes(self, motif: str):
        """
        La perte des courbes ne doit jamais faire tomber les numerics : on
        coupe, on journalise, on continue.
        """
        self._echecs_courbes += 1
        log.warning("Courbes : %s (%d/%d)", motif, self._echecs_courbes,
                    ECHECS_COURBES_AVANT_COUPURE)
        if self._echecs_courbes < ECHECS_COURBES_AVANT_COUPURE:
            return
        log.error("Courbes coupées après %d dégradations (%s). Les numerics "
                  "continuent.", self._echecs_courbes, motif)
        self.base.enregistrer_lacune(
            type='courbes_coupees', session_id=self.session_id,
            intervention_id=self.intervention_id, detail=motif)
        self._fermer_courbes()
        self.courbes_actives = False
        self._courbes_intervention = False
        self.rapporteur.mettre_a_jour(
            courbes_negociees=False,
            alerte=f"courbes coupées : {motif} — numerics maintenus")

    def _reprendre_intervention_ouverte(self):
        ouverte = self.base.intervention_ouverte()
        if ouverte is None:
            return
        self.intervention_id = ouverte['id']
        self.code_intervention = ouverte['code_recherche']
        self.empreinte_patient = ouverte['empreinte_patient']
        self._courbes_intervention = bool(ouverte['courbes_actives'])
        self.rapporteur.mettre_a_jour(intervention=self.code_intervention)
        log.warning("Reprise de l'intervention %s, restée ouverte lors du dernier "
                    "arrêt. Les données vont s'y ajouter plutôt que d'ouvrir un "
                    "second enregistrement.", self.code_intervention)
        self.base.enregistrer_lacune(
            type='service_redemarre', intervention_id=self.intervention_id,
            detail=f"reprise de {self.code_intervention} après arrêt du service")

    # ── sessions ────────────────────────────────────────────────────────────

    def _ouvrir_session(self, mds: D.MdsCreate):
        # Le moniteur donne son heure LOCALE, sans fuseau (MDS Date-and-Time).
        # On la lit dans le fuseau du Pi — l'écart observé (~4 min et non
        # ~1 h 04) montre qu'ils partagent le même — puis on la convertit en
        # UTC : la colonne s'appelle _utc, elle contenait l'heure de Paris.
        depuis_moniteur = mds.date_heure
        ecart = None
        if depuis_moniteur:
            try:
                horloge_moniteur = datetime.fromisoformat(depuis_moniteur)
                ecart = (horloge_moniteur - datetime.now()).total_seconds()
                depuis_moniteur = (horloge_moniteur.astimezone(timezone.utc)
                                   .isoformat(timespec='milliseconds'))
            except ValueError:
                pass
        source, synchro = _source_horloge()
        self._horloge_synchronisee = synchro
        self._ecart_session_s = ecart
        self._t_verif_ntp = self.horloge()
        self.mode_operation = mds.mode_operation
        if mds.en_demonstration:
            log.error("Le moniteur %s est en MODE DÉMONSTRATION (mode_op=0x%04X). "
                      "Les signaux qu'il produit sont fabriqués : ce ne sont PAS "
                      "des données patient.", self.adresse, mds.mode_operation)
        self.session_id = self.base.ouvrir_session(
            site=self.config.site.nom, salle=self.salle,
            moniteur_ip=self.adresse,
            moniteur_mac=(self.config.moniteur.mac
                          or (self.moniteur.mac if self.moniteur else '')),
            bed_label=mds.bed_label, system_id=mds.system_id, modele=mds.modele,
            courbes_negociees=int(self.courbes_negociees),
            horloge_source=source, horloge_synchronisee=int(synchro),
            moniteur_datetime_utc=depuis_moniteur,
            moniteur_reltime=mds.temps_relatif,
            ecart_horloge_s=ecart,
            mode_operation=mds.mode_operation,
            mode_demonstration=int(mds.en_demonstration))
        self.bed_label = mds.bed_label or ''
        self.rapporteur.mettre_a_jour(
            moniteur_ip=self.adresse, moniteur_bed_label=self.bed_label,
            courbes_negociees=self.courbes_negociees,
            horloge_source=source, horloge_synchronisee=synchro,
            ecart_horloge_moniteur_s=round(ecart, 1) if ecart is not None else None)
        self.rapporteur.etat.compteurs.associations += 1
        if ecart is not None and abs(ecart) > 5:
            log.warning("L'horloge du moniteur s'écarte de %.0f s de celle du Pi. "
                        "Les deux sont enregistrées ; l'écart est dans la session %d.",
                        ecart, self.session_id)

    def _fermer_session(self, motif: str):
        self.base.vider_lot()
        self._fermer_courbes()
        if self.session_id is not None:
            self.base.fermer_session(self.session_id, motif)
        self.session_id = None

    # ── boucle ──────────────────────────────────────────────────────────────

    def executer(self, jusqu_a: float | None = None):
        if not self.liaison.ouverte:
            self.ouvrir_liaison()
        self.rapporteur.notificateur.pret()
        try:
            while jusqu_a is None or self.horloge() < jusqu_a:
                self.tick()
        finally:
            self.fermer()

    def tick(self):
        self._traiter_commandes()
        self._recevoir()
        self._echeances()

    def _traiter_commandes(self):
        """
        Les commandes déposées par le serveur HTTP sont exécutées ICI, dans le
        fil de la boucle. Aucun autre fil ne touche à l'état d'acquisition.
        """
        if self.commandes is None:
            return
        while (commande := self.commandes.retirer()) is not None:
            try:
                self._executer_commande(commande)
            except Exception as e:                        # noqa: BLE001
                log.exception("commande %s en échec", commande.action)
                commande.repondre(False, f"{type(e).__name__} : {e}")

    def _executer_commande(self, commande):
        action = commande.action
        if action == 'demarrer':
            if self.intervention_id is not None:
                commande.repondre(False, f"intervention {self.code_intervention} "
                                         f"déjà en cours")
                return
            if self.machine.etat not in (Etat.ASSOCIE, Etat.ACQUISITION):
                commande.repondre(False, f"moniteur non associé (état "
                                         f"{self.machine.etat})")
                return
            if (self.config.acquisition.refuser_mode_demo
                    and C.en_demonstration(self.mode_operation)):
                commande.repondre(False, "moniteur en mode démonstration : "
                                         "enregistrement refusé")
                return
            code = commande.parametres.get('code') or self._prochain_code_recherche()
            self.demarrer_intervention(code, ouverture='manuelle')
            commande.repondre(True, f"intervention {code} démarrée", code=code)
        elif action == 'arreter':
            if self.intervention_id is None:
                commande.repondre(False, "aucune intervention en cours")
                return
            code = self.code_intervention
            self.arreter_intervention()
            commande.repondre(True, f"intervention {code} arrêtée", code=code)
        else:
            commande.repondre(False, f"action inconnue : {action}")

    # ── réception ───────────────────────────────────────────────────────────

    def _recevoir(self):
        if not self.liaison.ouverte:
            # Port série pas encore ouvert (adaptateur absent) : rien à lire.
            # On patiente pour ne pas faire tourner la boucle à vide.
            time.sleep(0.2)
            return
        try:
            donnees = self.liaison.recevoir()
        except TR.LiaisonIndisponible as e:
            self._liaison_tombee(str(e))
            return
        finally:
            if self.config.serie:
                self.rapporteur.etat.compteurs.trames_serie_rejetees = (
                    self._rejets_serie_cumules + self.liaison.desencadreur.erreurs)
        if donnees is None:
            return

        genre = D.type_message(donnees)
        if genre == 'ASSOC_RESPONSE':
            self._sur_reponse_association(donnees)
        elif genre == 'REFUSE':
            self.rapporteur.etat.compteurs.refus += 1
            self.machine.abandonner("association refusée par le moniteur "
                                    "(une autre association est peut-être active)")
        elif genre == 'ABORT':
            self.rapporteur.etat.compteurs.aborts += 1
            self._perdre("abort reçu du moniteur")
        elif genre == 'RELEASE_RESPONSE':
            self._perdre("release confirmé par le moniteur")
        elif genre == 'DONNEES':
            self._sur_donnees(donnees)

    def _sur_reponse_association(self, donnees: bytes):
        try:
            reponse = D.decoder_reponse_association(donnees)
        except D.ErreurDecodage as e:
            self.rapporteur.etat.compteurs.erreurs_decodage += 1
            self.machine.abandonner(f"Association Response illisible : {e}")
            return
        self.courbes_negociees = reponse.courbes_acceptees
        self.timeout_association_s = reponse.timeout_association_s

        if self.config.acquisition.courbes and not reponse.courbes_acceptees:
            log.error("Courbes demandées mais REFUSÉES par le moniteur "
                      "(options négociées 0x%08X). Aucune courbe ne sera acquise ; "
                      "les numerics continuent.", reponse.options_etendues)
        log.info("Association acceptée — courbes négociées : %s, MTU rx %d, timeout %.0f s",
                 "oui" if reponse.courbes_acceptees else "non",
                 reponse.max_mtu_rx, reponse.timeout_association_s)
        # On reste en ASSOCIATION : l'association n'est établie qu'une fois le
        # MDS Create confirmé. C'est ce raccourci qui faisait croire à l'ancien
        # module qu'il était connecté alors que le moniteur allait l'abandonner.

    def _sur_donnees(self, donnees: bytes):
        try:
            apdu = D.decoder_apdu(donnees)
        except D.ErreurDecodage as e:
            self.rapporteur.etat.compteurs.erreurs_decodage += 1
            log.warning("trame illisible : %s", e)
            return

        if (apdu.ro_type == C.ROIV_APDU
                and apdu.command_type == C.CMD_CONFIRMED_EVENT_REPORT):
            self._sur_mds_create(donnees)
            return
        if self.session_id is None:
            # Réponse tardive d'une association déjà perdue (elle traînait dans
            # la liaison). Sans session, rien ne peut être enregistré : la
            # traiter ferait échouer l'écriture en base.
            return
        if apdu.command_type == C.CMD_CONFIRMED_ACTION:
            self._sur_resultat_poll(donnees, apdu)
        elif apdu.command_type == C.CMD_GET:
            self._sur_liste_ondes(apdu)

    def _sur_mds_create(self, donnees: bytes):
        try:
            mds = D.decoder_mds_create(donnees)
        except D.ErreurDecodage as e:
            self.rapporteur.etat.compteurs.erreurs_decodage += 1
            log.warning("MDS Create illisible : %s", e)
            return

        # TOUJOURS confirmer, y compris si l'on est déjà associé : le moniteur
        # ré-émet l'événement et ABORT au bout de ~10 s sans confirmation.
        self._envoyer(T.construire_mds_create_result(
            mds.invoke_id, mds.managed_object, mds.event_time))

        if self.machine.etat is not Etat.ASSOCIATION:
            return

        if self.config.serie:
            self._reconnaitre_moniteur_serie(mds)

        # Épinglée en configuration : discordance = refus. Sinon l'étiquette
        # est une information qu'on suit, pas une contrainte — le Pi change de
        # salle, et un moniteur peut être ré-étiqueté.
        attendu = self.config.moniteur.bed_label
        if (self.moniteur and not attendu
                and (mds.bed_label or '') != self.moniteur.bed_label):
            log.info("Étiquette de lit du moniteur %s : %r -> %r",
                     self.moniteur.mac, self.moniteur.bed_label, mds.bed_label)
            self.moniteur.bed_label = mds.bed_label or ''
            appairage.memoriser(self.config.stockage.chemin, self.moniteur)
            self.rapporteur.mettre_a_jour(salle=self.salle)
        if self.config.moniteur.verifier_bed_label and attendu and mds.bed_label != attendu:
            self.rapporteur.mettre_a_jour(
                moniteur_conforme=False,
                alerte=f"moniteur inattendu : lit {mds.bed_label!r} au lieu de {attendu!r}")
            log.error("Le moniteur %s annonce le lit %r, or la configuration attend %r. "
                      "Acquisition REFUSÉE : enregistrer les constantes d'un autre "
                      "patient serait pire que ne rien enregistrer.",
                      self.adresse, mds.bed_label, attendu)
            self._envoyer(T.RELEASE_REQUEST)
            self.machine.abandonner("étiquette de lit non conforme")
            return

        self.rapporteur.mettre_a_jour(moniteur_conforme=True, alerte=None)
        self._ouvrir_session(mds)
        self.machine.transition(Etat.ASSOCIE, "MDS Create confirmé")
        if self.intervention_id is not None and self._courbes_intervention:
            # Reprise après coupure ou redémarrage : un nouveau fichier.
            log.info("Réouverture des courbes de %s après (ré)association",
                     self.code_intervention)
            self._ouvrir_courbes()
        self._t_dernier_poll = 0.0
        # Le watchdog de données mesure le silence DEPUIS cette association.
        # Sans cette remise à zéro, après une coupure plus longue que le seuil,
        # il se déclenchait dès la reprise et forçait une réassociation de trop.
        self._t_derniere_ecriture = self.horloge()
        self._t_dernier_keepalive = self.horloge()

    def _sur_resultat_poll(self, donnees: bytes, apdu):
        try:
            resultat = D.decoder_resultat_poll(donnees)
        except D.ErreurDecodage as e:
            self.rapporteur.etat.compteurs.erreurs_decodage += 1
            log.warning("poll result illisible : %s", e)
            return
        if resultat.type_objet == C.NOM_MOC_PT_DEMOG:
            self._sur_demographiques(resultat)
            return
        if resultat.type_objet == C.NOM_MOC_VMO_METRIC_SA_RT:
            if resultat.etendu:
                self._sur_resultat_ondes(resultat)
            else:
                # réponse au poll de contexte statique : déclare les canaux
                horodatage = _utc()
                for objet in resultat.objets:
                    self._traiter_objet_onde(objet, resultat.temps_relatif, horodatage)
            return
        if resultat.type_objet != C.NOM_MOC_VMO_METRIC_NU:
            return

        lot = self._en_cours.setdefault(resultat.invoke_id, [])
        self._horodatage_lot.setdefault(resultat.invoke_id, _utc())
        for objet in resultat.objets:
            for oid, brut in objet.attributs.items():
                if oid == ATTR_NU_VAL_OBS:
                    lot.append(D.decoder_valeur_numerique(brut))
                elif oid == ATTR_NU_CMPD_VAL_OBS:
                    lot.extend(D.decoder_valeurs_numeriques_composees(brut))

        # Fin de série = RORS_APDU (PIPG p. 44 et 58). Surtout PAS une
        # heuristique sur la taille du payload, qui coupait au mauvais endroit.
        if not resultat.dernier:
            return
        valeurs = self._en_cours.pop(resultat.invoke_id, [])
        horodatage = self._horodatage_lot.pop(resultat.invoke_id, _utc())
        if valeurs:
            self._enregistrer(valeurs, horodatage)

    def _enregistrer(self, valeurs, horodatage: str):
        if self.intervention_id is None:
            if self._candidat is not None:
                self._attendre_donnees_valides(valeurs, horodatage)
            return          # veille assumée : on interroge, on n'archive pas
        self._ecrire(valeurs, horodatage)

    def _attendre_donnees_valides(self, valeurs, horodatage: str):
        """
        Patient admis, intervention pas encore ouverte. On garde les lots en
        mémoire ; dès que le cumul de lots portant au moins une mesure valide
        atteint le seuil, l'intervention s'ouvre et reçoit tout le tampon.
        """
        self._tampon.append((valeurs, horodatage))
        if any(v.valide for v in valeurs):
            self._lots_valides += 1
        seuil = self.config.acquisition.duree_min_donnees_valides_s
        if self._lots_valides * self.config.acquisition.periode_numerics_s < seuil:
            return
        demo, tampon = self._candidat, list(self._tampon)
        self._abandonner_candidat()
        self._ouvrir_intervention_auto(demo)
        if self.intervention_id is None:
            return
        for lot, ts in tampon:
            self._ecrire(lot, ts)

    def _abandonner_candidat(self):
        self._candidat = None
        self._tampon.clear()
        self._lots_valides = 0

    def _ecrire(self, valeurs, horodatage: str):
        for v in valeurs:
            # Nom court issu du catalogue (HR, SpO2, ABPs...). None si l'identifiant
            # est inconnu : la mesure est conservée quand même, avec son physio_id
            # brut — c'est la raison d'être du format long.
            connu = PARAM.CATALOGUE.get(v.physio_id)
            self.base.empiler_mesure(
                session_id=self.session_id, intervention_id=self.intervention_id,
                ts_utc=horodatage, physio_id=v.physio_id,
                parametre=connu.court if connu else None,
                valeur=v.valeur, unite=v.unit_code, etat=v.etat, valide=v.valide)
        ecrites = self.base.vider_lot()
        if not ecrites:
            return
        self.rapporteur.signaler_donnees(ecrites)
        self._t_derniere_ecriture = self.horloge()
        self._t_debut_silence = None
        if self._debut_trou_utc is not None:
            self._clore_trou(horodatage)
        self._utc_derniere_ecriture = horodatage
        self._echecs_watchdog = 0
        if self.machine.etat is Etat.ASSOCIE:
            self.machine.transition(Etat.ACQUISITION, f"{ecrites} mesures écrites")

    def _sur_resultat_ondes(self, resultat):
        """
        Un résultat périodique de courbes (256 ms, PIPG p. 60).

        Le suivi du sequence_no est la seule façon de détecter un message perdu
        (p. 62) : le premier porte 0, les suivants s'incrémentent. Un saut est
        enregistré comme lacune ET comblé dans le fichier, pour que l'axe
        temporel reste continu.
        """
        if self.ecrivain_courbes is None:
            return
        self.rapporteur.etat.compteurs.resultats_ondes += 1

        sequence = resultat.sequence_no
        if sequence is not None:
            if sequence == 0:
                # confirmation que la requête étendue a été acceptée (p. 60)
                log.info("Poll étendu confirmé par le moniteur (sequence_no = 0)")
                self._sequence_attendue = 1
            elif self._sequence_attendue is not None:
                perdus = (sequence - self._sequence_attendue) & 0xFFFF
                if 0 < perdus < 1000:
                    self.rapporteur.etat.compteurs.ondes_manquantes += perdus
                    log.warning("%d résultat(s) de courbe perdu(s) "
                                "(sequence_no %d attendu, %d reçu)",
                                perdus, self._sequence_attendue, sequence)
                    self.base.enregistrer_lacune(
                        type='sequence_ondes_manquante', session_id=self.session_id,
                        intervention_id=self.intervention_id,
                        detail=f"{perdus} résultat(s), sequence_no "
                               f"{self._sequence_attendue} -> {sequence}")
                self._sequence_attendue = (sequence + 1) & 0xFFFF

        horodatage = _utc()
        if resultat.temps_relatif is not None and self.ecrivain_courbes is not None:
            self._dernier_reltime_ondes = resultat.temps_relatif
            self.ecrivain_courbes.ecrire_calage(
                resultat.temps_relatif, utc_s=self.horloge_murale(),
                monotone_s=self.horloge())
        for objet in resultat.objets:
            self._traiter_objet_onde(objet, resultat.temps_relatif, horodatage)

        if self.machine.etat is Etat.ASSOCIE and self.intervention_id is not None:
            # des courbes arrivent : on acquiert, même si les numerics tardent
            self.machine.transition(Etat.ACQUISITION, "courbes reçues")
        self.rapporteur.signaler_vie_sans_donnees()

    def _traiter_objet_onde(self, objet, temps_relatif: int, horodatage: str):
        # Le moniteur continue d'émettre jusqu'à expiration de l'active_period :
        # après une coupure des courbes, ces résultats tardifs sont ignorés.
        if self.ecrivain_courbes is None:
            return
        attributs = objet.attributs

        # contexte statique/dynamique, multiplexé un objet par 1024 ms (p. 287)
        specification = attributs.get(C.NOM_ATTR_SA_SPECN)
        periode = attributs.get(C.NOM_ATTR_TIME_PD_SAMP)
        calibration = attributs.get(C.NOM_ATTR_SCALE_SPECN_I16)
        masques = attributs.get(C.NOM_ATTR_SA_FIXED_VAL_SPECN)

        ondes = []
        if C.NOM_ATTR_SA_VAL_OBS in attributs:
            onde, _ = D.decoder_sa_obs_value(attributs[C.NOM_ATTR_SA_VAL_OBS])
            ondes.append(onde)
        if C.NOM_ATTR_SA_CMPD_VAL_OBS in attributs:
            # ECG composé : 3 voies à 250 sps partageant un contexte (p. 287)
            ondes.extend(D.decoder_sa_obs_value_cmp(
                attributs[C.NOM_ATTR_SA_CMPD_VAL_OBS]))
        if not ondes:
            return

        spec = D.decoder_sa_spec(specification) if specification else None
        periode_ticks = None
        if periode and len(periode) >= 4:
            import struct as _s
            periode_ticks = _s.unpack_from('>I', periode, 0)[0]
        table_masques = D.decoder_masques_qualite(masques) if masques else None

        for onde in ondes:
            canal = self.ecrivain_courbes.canaux.get(onde.physio_id)
            if canal is None:
                # p. 84 : la fréquence se LIT, elle ne se code jamais en dur.
                if periode_ticks is None:
                    log.debug("onde 0x%04X reçue avant sa période "
                              "d'échantillonnage : bloc ignoré", onde.physio_id)
                    continue
                # array_size vient de SaSpec (p. 83), pas du bloc reçu : lors
                # du poll de contexte statique le bloc est vide.
                self.ecrivain_courbes.declarer_canal(
                    onde.physio_id, periode_ticks=periode_ticks,
                    taille_tableau=(spec.taille_tableau if spec and spec.taille_tableau
                                    else onde.nombre),
                    bits_significatifs=spec.bits_significatifs if spec else 16,
                    flags=spec.flags if spec else 0)
            elif spec or periode_ticks:
                self.ecrivain_courbes.mettre_a_jour_specification(
                    onde.physio_id, periode_ticks=periode_ticks,
                    bits_significatifs=spec.bits_significatifs if spec else None,
                    flags=spec.flags if spec else None)

            if table_masques:
                self._masques_par_canal[onde.physio_id] = table_masques
            if calibration:
                self.ecrivain_courbes.ecrire_calibration(
                    onde.physio_id, D.decoder_calibration(calibration),
                    reltime=temps_relatif, ts_utc=horodatage)

            if not onde.echantillons:
                continue          # poll de contexte : rien à écrire
            combles = self.ecrivain_courbes.ecrire_bloc(
                onde.physio_id, reltime=temps_relatif,
                echantillons=onde.echantillons, etat=onde.etat,
                masques=self._masques_par_canal.get(onde.physio_id))
            if combles:
                self.rapporteur.etat.compteurs.ondes_manquantes += combles

    # ── échéances ───────────────────────────────────────────────────────────

    def _echeances(self):
        maintenant = self.horloge()
        self._surveiller_horloge(maintenant)

        if self.machine.etat is Etat.DECONNECTE:
            if self.machine.doit_reessayer():
                self._tenter_association()
            return

        if (self.machine.etat is Etat.ASSOCIATION
                and maintenant - self._t_demande_assoc > DELAI_REPONSE_ASSOC_S):
            self.rapporteur.etat.compteurs.timeouts += 1
            self._perdre(f"aucune réponse du moniteur en {DELAI_REPONSE_ASSOC_S:.0f} s")
            return

        if self.machine.etat in (Etat.ASSOCIE, Etat.ACQUISITION):
            self._surveiller_donnees(maintenant)
            self._interroger(maintenant)
            self._interroger_demographiques(maintenant)
            if self.ecrivain_courbes is not None:
                # p. 61 : renvoyer la requête AVANT expiration de l'active_period
                self._demander_poll_etendu()
            self._keepalive(maintenant)

    def _resoudre_moniteur(self) -> str | None:
        """
        Trois cas, dans l'ordre :
          1. une MAC ou une IP est épinglée en configuration : on l'utilise ;
          2. un moniteur a été appris et il est toujours sur le segment ;
          3. sinon, on appaire — c'est le cas du Pi qu'on vient de rebrancher
             dans une autre salle.
        """
        if self.config.serie:
            # Liaison point à point : rien à résoudre. Il faut seulement que le
            # port soit ouvert — c'est ici qu'on retente après un débranchement.
            if not self.liaison.ouverte:
                self._rejets_serie_cumules += self.liaison.desencadreur.erreurs
                try:
                    self.liaison.ouvrir()
                except TR.LiaisonIndisponible as e:
                    raise adressage.AdresseIntrouvable(str(e)) from e
            return self.liaison.adresse

        if self.config.moniteur.mac or self.config.moniteur.ip:
            return adressage.resoudre(
                mac=self.config.moniteur.mac, ip=self.config.moniteur.ip,
                interface=self.interface, chemin_baux=self.chemin_baux,
                consulter_arp=self.consulter_arp)

        if self.moniteur:
            try:
                adresse = adressage.resoudre(
                    mac=self.moniteur.mac, interface=self.interface,
                    chemin_baux=self.chemin_baux,
                    consulter_arp=self.consulter_arp)
                if adresse != self.moniteur.ip:
                    log.info("Le moniteur %s a changé d'adresse : %s -> %s",
                             self.moniteur.mac, self.moniteur.ip, adresse)
                    self.moniteur.ip = adresse
                    appairage.memoriser(self.config.stockage.chemin, self.moniteur)
                return adresse
            except adressage.AdresseIntrouvable:
                log.warning("Le moniteur appris (%s, salle %r) n'est plus sur le "
                            "segment. Nouvel appairage.",
                            self.moniteur.mac, self.moniteur.salle)
                self._changer_de_moniteur(None)

        if not self.config.moniteur.appairage_auto:
            raise adressage.AdresseIntrouvable(
                "aucun moniteur configuré et appairage_auto = false")

        candidats = appairage.appairer(interface=self.interface,
                                       chemin_baux=self.chemin_baux,
                                       port=self.port_moniteur,
                                       consulter_arp=self.consulter_arp)
        choisi = appairage.choisir(candidats)
        if choisi is None:
            raise adressage.AdresseIntrouvable(
                "aucun moniteur n'a accepté d'association Data Export"
                if not candidats else "plusieurs moniteurs candidats")
        self._changer_de_moniteur(choisi)
        return choisi.ip

    def _reconnaitre_moniteur_serie(self, mds: D.MdsCreate):
        """
        En liaison série il n'y a ni MAC ni appairage : le moniteur est celui
        qui est au bout du câble, et on ne le connaît qu'une fois associé. Son
        identité est le system_id qu'il annonce. S'il diffère de celui qu'on
        avait retenu, le câble a été rebranché sur un autre moniteur — donc un
        autre lit et un autre patient : l'intervention en cours est close.
        """
        identifiant = mds.system_id or ''
        if self.moniteur is not None and self.moniteur.system_id == identifiant:
            return
        self._changer_de_moniteur(appairage.Moniteur(
            mac='', ip=self.adresse, bed_label=mds.bed_label or '',
            system_id=identifiant, modele=mds.modele or '',
            mode_operation=mds.mode_operation, appris_utc=_utc()))

    def _changer_de_moniteur(self, nouveau: appairage.Moniteur | None):
        """
        Un autre moniteur, donc une autre salle et un autre patient :
        l'intervention en cours doit être close, pas prolongée.
        """
        ancien = self.moniteur
        if self.intervention_id is not None:
            log.warning("Changement de moniteur : clôture de %s", self.code_intervention)
            self.arreter_intervention()
        self.empreinte_patient = None
        self._abandonner_candidat()
        self.demographiques = None
        self.moniteur = nouveau
        if nouveau is None:
            appairage.oublier(self.config.stockage.chemin)
            return
        appairage.memoriser(self.config.stockage.chemin, nouveau)
        if ancien is None or ancien.identifiant != nouveau.identifiant:
            log.warning("Moniteur appairé : %s (%s), salle %r, %s",
                        nouveau.identifiant, nouveau.ip, nouveau.salle,
                        nouveau.modele or 'modèle inconnu')
            self.base.enregistrer_evenement(
                niveau='WARNING',
                message=f"appairage : {nouveau.identifiant} ({nouveau.ip}), salle "
                        f"{nouveau.salle!r}")
        self.rapporteur.mettre_a_jour(salle=self.salle,
                                      moniteur_bed_label=nouveau.bed_label)

    def _tenter_association(self):
        # Attente assumée d'un moniteur : Pi débranché, ou rebranché dans une
        # autre salle. Redémarrer le service n'y changerait rien et polluerait
        # l'intervention d'une lacune toutes les 90 s. On alimente le watchdog
        # À CHAQUE TENTATIVE, avant et après : l'appairage peut durer ~40 s et
        # le backoff plafonne à 60 s. Une boucle qui cesserait de réessayer
        # (la panne du 3 septembre) cesse aussi d'alimenter systemd.
        self.rapporteur.signaler_vie_sans_donnees()
        try:
            adresse = self._resoudre_moniteur()
        except adressage.AdresseIntrouvable as e:
            self.machine.abandonner(f"aucun moniteur : {e}")
            self.rapporteur.signaler_vie_sans_donnees()
            return
        if adresse is None:
            self.machine.abandonner("aucun moniteur")
            self.rapporteur.signaler_vie_sans_donnees()
            return
        self.rapporteur.signaler_vie_sans_donnees()
        self.adresse = adresse
        self.liaison.adresse = adresse
        if not self.config.serie:
            self.liaison.port_moniteur = self.port_moniteur
        self.machine.transition(Etat.ASSOCIATION, f"Association Request -> {self.adresse}")
        self._t_demande_assoc = self.horloge()
        self._envoyer(T.construire_assoc_request(
            courbes=self.config.acquisition.courbes,
            max_mtu_rx=self.config.acquisition.mtu,
            max_mtu_tx=self.config.acquisition.mtu))

    def _interroger(self, maintenant: float):
        if maintenant - self._t_dernier_poll < self.config.acquisition.periode_numerics_s:
            return
        self._t_dernier_poll = maintenant
        self._envoyer(T.construire_poll_request(
            self._prochain_invoke(), C.NOM_MOC_VMO_METRIC_NU,
            C.NOM_ATTR_GRP_METRIC_VAL_OBS))

    def _interroger_demographiques(self, maintenant: float):
        periode = self.config.acquisition.periode_demographiques_s
        if maintenant - self._t_dernier_demog < periode:
            return
        self._t_dernier_demog = maintenant
        self._envoyer(T.construire_poll_request(
            self._prochain_invoke(), C.NOM_MOC_PT_DEMOG, C.NOM_ATTR_GRP_PT_DEMOG))

    # ── démographiques et interventions automatiques ────────────────────────

    def _sur_demographiques(self, resultat):
        attributs: dict[int, bytes] = {}
        for objet in resultat.objets:
            attributs.update(objet.attributs)
        if not attributs:
            return
        demo = D.decoder_demographiques(attributs)
        precedent = self.demographiques
        self.demographiques = demo

        if precedent is None or precedent.etat != demo.etat:
            log.info("Patient : état %s%s", demo.etat_nom,
                     f" ({demo.type_nom})" if demo.type_nom else "")
        if not self.config.acquisition.intervention_auto:
            return

        if demo.admis and demo.identifiant:
            if self.empreinte_patient != self._empreinte(demo.identifiant):
                self._changer_de_patient(demo)
        elif self._candidat is not None:
            log.info("Patient %s avant %0.f s de données valides : aucune "
                     "intervention ouverte", demo.etat_nom,
                     self.config.acquisition.duree_min_donnees_valides_s)
            self._abandonner_candidat()
            self.empreinte_patient = None
        elif self.intervention_id is not None and self.empreinte_patient is not None:
            # EMPTY ou DISCHARGED : le patient a quitté l'appareil (p. 103)
            log.info("Patient %s — fin d'intervention automatique",
                     demo.etat_nom)
            self.arreter_intervention()
            self.empreinte_patient = None

    def _changer_de_patient(self, demo: 'D.Demographiques'):
        """
        Un nouvel identifiant patient : on clôt l'intervention en cours et on
        en ouvre une autre. Sans cette bascule, deux patients successifs
        seraient fondus dans un même enregistrement.
        """
        if self.intervention_id is not None:
            log.info("Nouveau patient sur le moniteur : clôture de %s",
                     self.code_intervention)
            self.arreter_intervention()

        if self.config.acquisition.refuser_mode_demo and C.en_demonstration(
                self.mode_operation):
            log.error("Ouverture d'intervention REFUSÉE : le moniteur est en mode "
                      "démonstration. Mettre refuser_mode_demo = false pour "
                      "enregistrer malgré tout (les données seront marquées).")
            self.rapporteur.mettre_a_jour(
                alerte="moniteur en mode démonstration — aucun enregistrement")
            self.empreinte_patient = self._empreinte(demo.identifiant)
            return

        self.empreinte_patient = self._empreinte(demo.identifiant)
        self._abandonner_candidat()
        seuil = self.config.acquisition.duree_min_donnees_valides_s
        if seuil > 0:
            self._candidat = demo
            # Mémoire bornée : un dossier admis sans patient ne doit pas faire
            # grossir le tampon sans fin. Au-delà, les lots les plus anciens
            # (d'avant le branchement) sont oubliés.
            self._tampon = deque(maxlen=int(4 * seuil /
                                            self.config.acquisition.periode_numerics_s) + 60)
            log.info("Patient admis : l'intervention s'ouvrira après %.0f s de "
                     "mesures valides", self.config.acquisition.duree_min_donnees_valides_s)
            return
        self._ouvrir_intervention_auto(demo)

    def _ouvrir_intervention_auto(self, demo: 'D.Demographiques'):
        code = self._prochain_code_recherche()
        self.intervention_id = self.base.ouvrir_intervention(
            code, site=self.config.site.nom, salle=self.salle,
            courbes=self.config.acquisition.courbes, ouverture='auto',
            empreinte_patient=self._empreinte(demo.identifiant),
            demonstration=C.en_demonstration(self.mode_operation))
        self.code_intervention = code
        self.rapporteur.mettre_a_jour(intervention=code, alerte=None)
        # L'identité nominative va dans sa base séparée, jamais dans mx800.db.
        # Un échec ici ne doit pas arrêter l'enregistrement des constantes.
        try:
            self.identites.enregistrer(code, {
                'patient_id': demo.patient_id, 'nom': demo.nom, 'prenom': demo.prenom,
                'date_naissance': demo.naissance,
                'sexe': demo.sexe_nom, 'type_patient': demo.type_nom,
                'admis_utc': _utc()})
        except Exception as e:                       # noqa: BLE001
            log.exception("Identité de %s NON enregistrée", code)
            self.rapporteur.mettre_a_jour(
                alerte=f"identité de {code} non enregistrée : {type(e).__name__}: {e}")
        log.info("Intervention %s ouverte automatiquement (patient admis)", code)
        self._courbes_intervention = self.config.acquisition.courbes
        if self._courbes_intervention:
            self._ouvrir_courbes()

    def _prochain_code_recherche(self) -> str:
        annee = datetime.now(timezone.utc).year
        prefixe = f"{self.config.site.nom}-{self.salle}-{annee}-"
        dernier = self.base.conn.execute(
            "SELECT code_recherche FROM interventions WHERE code_recherche LIKE ? "
            "ORDER BY code_recherche DESC LIMIT 1", (prefixe + '%',)).fetchone()
        numero = 1
        if dernier:
            try:
                numero = int(dernier['code_recherche'].rsplit('-', 1)[1]) + 1
            except (IndexError, ValueError):
                pass
        return f"{prefixe}{numero:04d}"

    def _keepalive(self, maintenant: float):
        """
        p. 63 : en poll étendu le client parle peu et le moniteur ferme
        l'association par timeout. On envoie bien avant l'échéance négociée.
        """
        periode = self.timeout_association_s * MARGE_KEEPALIVE
        if maintenant - self._t_dernier_keepalive < periode:
            return
        self._t_dernier_keepalive = maintenant
        self._envoyer(T.construire_keep_alive(self._prochain_invoke()))
        if self.intervention_id is None:
            # veille assumée : associé, aucune intervention, rien à écrire.
            # Le watchdog est alimenté par le keep-alive, pas par les données.
            self.rapporteur.signaler_vie_sans_donnees()

    def _surveiller_donnees(self, maintenant: float):
        """
        Watchdog de DONNÉES, pas de processus. Ne s'applique que si une
        intervention est en cours : sans intervention, l'absence d'écriture est
        normale, et cette distinction est portée par l'état, pas par un cas
        particulier enfoui dans le code.
        """
        if self.intervention_id is None:
            return
        seuil = self.config.surveillance.silence_donnees_s
        veille = bool(self.mode_operation and self.mode_operation & C.OPMODE_STANDBY)
        if veille:
            # Moniteur en veille (01/12/2026, mode 0x4002) : il ne produit plus
            # de numerics, et le réassocier toutes les minutes ne fait que
            # fabriquer de petits fichiers de courbes invalides. On espace.
            seuil *= FACTEUR_SEUIL_VEILLE
        derniere = self._t_derniere_ecriture or self.machine._depuis
        silence = maintenant - derniere
        if silence < seuil:
            return
        if self._debut_trou_utc is None:
            self._debut_trou_utc = self._utc_derniere_ecriture or _utc()

        self._echecs_watchdog += 1
        self.rapporteur.etat.compteurs.reassociations_forcees += 1
        log.error("Aucune donnée écrite depuis %.0f s alors que l'intervention %s "
                  "est en cours (seuil %.0f s). Réassociation forcée (échec %d/%d).",
                  silence, self.code_intervention, seuil,
                  self._echecs_watchdog, self.config.surveillance.echecs_avant_alerte)
        self.base.enregistrer_lacune(
            type='moniteur_en_veille' if veille else 'silence_donnees',
            session_id=self.session_id,
            intervention_id=self.intervention_id, duree_s=round(silence, 1),
            debut_utc=self._debut_trou_utc,
            detail=f"aucune écriture depuis {silence:.0f} s, seuil {seuil:.0f} s"
                   + (" (moniteur en veille)" if veille else ""))
        if self._echecs_watchdog >= self.config.surveillance.echecs_avant_alerte:
            self.rapporteur.mettre_a_jour(
                alerte=f"{self._echecs_watchdog} réassociations sans reprise des "
                       f"données — intervention {self.code_intervention}")
        self._t_derniere_ecriture = maintenant     # évite de boucler à chaque tick
        self._perdre("watchdog de données")

    def _clore_trou(self, reprise_utc: str):
        """
        Les données reviennent : le trou est enregistré comme un INTERVALLE
        (dernière écriture -> reprise). Les lacunes « silence » successives
        n'en donnaient que des instants (trou de 402 s du 01/12/2026, réduit
        à trois points d'une minute).
        """
        debut, self._debut_trou_utc = self._debut_trou_utc, None
        try:
            duree = (datetime.fromisoformat(reprise_utc)
                     - datetime.fromisoformat(debut)).total_seconds()
        except (TypeError, ValueError):
            duree = None
        log.warning("Données de nouveau écrites après une interruption de %s s",
                    f"{duree:.0f}" if duree is not None else "?")
        self.base.enregistrer_lacune(
            type='interruption', session_id=self.session_id,
            intervention_id=self.intervention_id, debut_utc=debut,
            fin_utc=reprise_utc,
            duree_s=round(duree, 1) if duree is not None else None,
            detail="aucune donnée écrite entre ces deux instants")

    def _surveiller_horloge(self, maintenant: float):
        """
        Deux défauts constatés le 02/12/2026, après la coupure de courant :
        le Pi a démarré sans heure fiable (session marquée « aucune »), puis
        la synchro NTP a avancé l'horloge de 88 s en pleine acquisition, sans
        que rien ne le signale. Ici :
          - un saut d'heure est détecté (heure murale vs horloge monotone),
            journalisé, tracé en lacune, et la session est corrigée ;
          - tant que l'heure n'est pas synchronisée, NTP est revérifié chaque
            minute, et la session mise à jour dès qu'il l'est.
        """
        murale = self.horloge_murale()
        if self._repere_horloge is not None:
            m0, t0 = self._repere_horloge
            saut = (murale - m0) - (maintenant - t0)
            if abs(saut) >= SEUIL_SAUT_HORLOGE_S:
                self._sur_saut_horloge(saut)
        self._repere_horloge = (murale, maintenant)

        if (not self._horloge_synchronisee and self.session_id is not None
                and maintenant - self._t_verif_ntp >= PERIODE_VERIF_NTP_S):
            self._t_verif_ntp = maintenant
            source, synchro = _source_horloge()
            if synchro:
                self._horloge_synchronisee = True
                log.warning("Horloge du Pi désormais synchronisée (%s) : session %d "
                            "mise à jour", source, self.session_id)
                self.base.mettre_a_jour_horloge_session(
                    self.session_id, horloge_source=source, horloge_synchronisee=True)
                self.rapporteur.mettre_a_jour(horloge_source=source,
                                              horloge_synchronisee=True)

    def _sur_saut_horloge(self, saut: float):
        log.warning("SAUT D'HORLOGE du Pi : %+.1f s. Les horodatages antérieurs de "
                    "cette session sont décalés d'autant ; le saut est tracé en "
                    "lacune et un point de calage des courbes est ajouté.", saut)
        self.base.enregistrer_lacune(
            type='saut_horloge', session_id=self.session_id,
            intervention_id=self.intervention_id, duree_s=round(saut, 3),
            detail=f"heure du Pi décalée de {saut:+.1f} s (synchro NTP ?) ; "
                   f"duree_s porte le saut signé, pas une durée sans données")
        if self.session_id is not None:
            source, synchro = _source_horloge()
            self._horloge_synchronisee = synchro
            if self._ecart_session_s is not None:
                # écart = horloge moniteur - horloge Pi : le Pi avance, l'écart baisse
                self._ecart_session_s -= saut
            self.base.mettre_a_jour_horloge_session(
                self.session_id, horloge_source=source, horloge_synchronisee=synchro,
                ecart_horloge_s=self._ecart_session_s)
            self.rapporteur.mettre_a_jour(
                horloge_source=source, horloge_synchronisee=synchro,
                ecart_horloge_moniteur_s=(round(self._ecart_session_s, 1)
                                          if self._ecart_session_s is not None else None))
        if self.ecrivain_courbes is not None and self._dernier_reltime_ondes is not None:
            # Le dernier RelativeTime reçu, daté avec la NOUVELLE heure : l'écart
            # de quelques centaines de ms depuis sa réception est négligeable
            # devant le saut, et la colonne monotone_s permet de le corriger.
            self.ecrivain_courbes.ecrire_calage(
                self._dernier_reltime_ondes, utc_s=self.horloge_murale(),
                monotone_s=self.horloge(), force=True)

    def _perdre(self, motif: str):
        self.rapporteur.etat.compteurs.lacunes += 1
        self._sequence_attendue = None
        if self.session_id is not None:
            self.base.enregistrer_lacune(
                type='association_perdue', session_id=self.session_id,
                intervention_id=self.intervention_id, detail=motif)
            self._fermer_session(motif)
        self.machine.abandonner(motif)


def _source_horloge() -> tuple[str, bool]:
    """
    D'où vient l'heure, et est-elle synchronisée ? Un décalage silencieux
    invalide les données : le 03/09/2026, ce Pi a démarré avec 37 jours de
    retard et a tourné six jours ainsi avant qu'un serveur NTP soit joignable.
    """
    import subprocess
    from pathlib import Path
    try:
        # Sans --value : systemd réordonne les propriétés (sortie alphabétique),
        # donc on lit par clé et jamais par position.
        sortie = subprocess.run(['timedatectl', 'show'], capture_output=True,
                                text=True, timeout=5, check=False).stdout
    except (OSError, subprocess.SubprocessError):
        return 'inconnue', False
    proprietes = dict(l.split('=', 1) for l in sortie.splitlines() if '=' in l)
    synchro = proprietes.get('NTPSynchronized') == 'yes'
    a_rtc = any(Path('/sys/class/rtc').glob('rtc*'))
    return ('ntp' if synchro else 'rtc' if a_rtc else 'aucune'), synchro
