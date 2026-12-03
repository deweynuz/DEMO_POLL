"""
Empreinte pseudonyme de l'identifiant patient.

La colonne interventions.empreinte_patient sert à reconnaître le MÊME patient
après une coupure, sans stocker d'identité dans mx800.db. Jusqu'au 03/12/2026
elle contenait l'identifiant brut annoncé par le moniteur : l'IPP en clair,
ou « NOM|Prénom » quand le moniteur n'a pas d'IPP. Elle porte désormais un
HMAC-SHA256 tronqué, salé par un secret propre à ce Pi.

Le sel vit dans le volume de données, à côté de la base, en 0600. Il n'est
jamais copié sur la clé par `mx800 copier` : sans lui, une empreinte exportée
ne permet pas de remonter à l'IPP par essai exhaustif (un IPP n'a que
quelques milliards de valeurs possibles, un simple hachage se casserait).
Perdre le sel ne perd aucune donnée : seule la reconnaissance d'un patient
déjà en cours au moment de la perte est affectée.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import secrets
from pathlib import Path

log = logging.getLogger('mx800.pseudonymes')

#: Préfixe des empreintes hachées : distingue sans ambiguïté une empreinte
#: d'un identifiant brut hérité, et permet de changer d'algorithme plus tard.
PREFIXE = 'h1:'
NOM_FICHIER_SEL = 'sel_empreintes'


def charger_sel(dossier: Path) -> bytes:
    """Lit le sel du Pi, le crée (32 octets aléatoires, 0600) s'il manque."""
    chemin = Path(dossier) / NOM_FICHIER_SEL
    if chemin.exists():
        sel = chemin.read_bytes()
        if len(sel) >= 16:
            return sel
        log.error("sel %s trop court (%d octets) : régénéré", chemin, len(sel))
    chemin.parent.mkdir(parents=True, exist_ok=True)
    sel = secrets.token_bytes(32)
    descripteur = os.open(chemin, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descripteur, 'wb') as flux:
        flux.write(sel)
    log.info("sel des empreintes patient créé : %s", chemin)
    return sel


def est_empreinte(valeur: str | None) -> bool:
    return bool(valeur) and valeur.startswith(PREFIXE)


def empreinte(identifiant: str | None, sel: bytes) -> str | None:
    """HMAC-SHA256(sel, identifiant), 20 caractères hexadécimaux (80 bits)."""
    if not identifiant:
        return None
    if est_empreinte(identifiant):
        return identifiant
    condense = hmac.new(sel, identifiant.encode('utf-8'), hashlib.sha256).hexdigest()
    return PREFIXE + condense[:20]
