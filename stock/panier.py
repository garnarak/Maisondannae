"""Panier en cours : les articles d'une cliente, encaissés ensemble.

Il est gardé dans la session, donc propre à chaque appareil connecté : deux vendeuses ne se
mélangent pas. Il ne réserve rien : le stock est contrôlé, puis diminué, à la validation.
"""

import uuid
from decimal import Decimal

from .models import REMISES, Reference, prix_remise

CLE = "panier"


def _lire(session):
    return session.get(CLE) or {"jeton": uuid.uuid4().hex, "lignes": {}}


def _ecrire(session, panier):
    if panier["lignes"]:
        session[CLE] = panier
    else:
        session.pop(CLE, None)


def nombre_de_pieces(session):
    return sum(q for q, _ in _lire(session)["lignes"].values())


def jeton(session):
    return _lire(session)["jeton"]


def ajouter(session, ref, quantite=1, remise_pct=0):
    """Ajoute des pièces, dans la limite du stock. Renvoie le nombre réellement ajouté. Le solde
    déjà choisi pour cet article est gardé, sauf si un autre est indiqué."""
    panier = _lire(session)
    deja, remise = panier["lignes"].get(str(ref.pk), (0, 0))
    disponible = ref.quantite if ref.active else 0
    ajoutees = max(0, min(quantite, disponible - deja))
    if ajoutees:
        panier["lignes"][str(ref.pk)] = [deja + ajoutees, remise_pct or remise]
        _ecrire(session, panier)
    return ajoutees


def modifier(session, ref_pk, quantite, remise_pct):
    panier = _lire(session)
    if str(ref_pk) not in panier["lignes"]:
        return
    if quantite < 1:
        del panier["lignes"][str(ref_pk)]
    else:
        panier["lignes"][str(ref_pk)] = [quantite, remise_pct]
    _ecrire(session, panier)


def solder_tout(session, remise_pct):
    panier = _lire(session)
    for ligne in panier["lignes"].values():
        ligne[1] = remise_pct
    _ecrire(session, panier)


def vider(session):
    session.pop(CLE, None)


def contenu(session):
    """Lignes à afficher, aux prix et stocks du moment, et leur total."""
    lignes = _lire(session)["lignes"]
    refs = Reference.objects.select_related("modele", "couleur").in_bulk([int(pk) for pk in lignes])
    resultat, total = [], Decimal(0)
    for pk, (quantite, remise_pct) in lignes.items():
        ref = refs.get(int(pk))
        if ref is None:
            continue
        prix = prix_remise(ref.prix_vente, remise_pct)
        disponible = ref.quantite if ref.active else 0
        resultat.append({
            "ref": ref, "quantite": quantite, "remise_pct": remise_pct, "prix": prix, "total": prix * quantite,
            "disponible": disponible, "manque": quantite > disponible,
        })
        total += prix * quantite
    return {
        "lignes": resultat, "total": total, "pieces": sum(l["quantite"] for l in resultat),
        "manque": any(l["manque"] for l in resultat), "remises": REMISES,
    }
