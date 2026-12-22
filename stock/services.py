from decimal import Decimal

from django.db import transaction
from django.db.models import F, Sum
from django.utils import timezone

from . import shopify
from .models import (
    FOND_DE_CAISSE, REMISES, Ajustement, CorrectionPaiement, Modele, Panier, RecuperationEspeces, Reference,
    Taille, Vente, prix_remise,
)


class StockInsuffisant(Exception):
    pass


class PaiementInvalide(Exception):
    pass


class PanierModifie(Exception):
    """Le contenu ou le total du panier n'est plus celui affiché à la vendeuse."""


class PanierDejaEnregistre(Exception):
    pass


def _montant_especes(total, paiement, montant_especes):
    """Part en espèces d'une vente en boutique, selon le mode de paiement choisi."""
    if paiement == Vente.Paiement.ESPECES:
        return total
    if paiement == Vente.Paiement.CB:
        return Decimal(0)
    if paiement == Vente.Paiement.MIXTE:
        if montant_especes is None or not (Decimal(0) < montant_especes < total):
            raise PaiementInvalide(
                f"Pour un paiement en espèces + CB, le montant en espèces doit être compris "
                f"entre 0 et {total} €."
            )
        return montant_especes
    raise PaiementInvalide("Choisissez le mode de paiement : espèces, carte bancaire ou les deux.")


@transaction.atomic
def enregistrer_vente(
    reference_id, quantite, vendeur, canal=Vente.Canal.MAGASIN, remise_pct=0, paiement="", montant_especes=None,
    panier=None,
):
    if remise_pct != 0 and remise_pct not in REMISES:
        raise ValueError(f"Solde non autorisé : {remise_pct} %")
    ref = Reference.objects.select_for_update().get(pk=reference_id)
    if quantite > ref.quantite:
        raise StockInsuffisant(f"Stock insuffisant : {ref.quantite} en stock.")
    prix = prix_remise(ref.prix_vente, remise_pct)
    if canal == Vente.Canal.MAGASIN:
        especes = _montant_especes(prix * quantite, paiement, montant_especes)
    else:
        # Vente en ligne : payée en ligne, rien n'entre dans la caisse.
        paiement, especes = "", Decimal(0)
    Reference.objects.filter(pk=ref.pk).update(quantite=F("quantite") - quantite)
    shopify.signaler_stock(ref.pk)
    return Vente.objects.create(
        reference=ref,
        quantite=quantite,
        prix_catalogue=ref.prix_vente,
        remise_pct=remise_pct,
        prix_unitaire=prix,
        paiement=paiement,
        montant_especes=especes,
        cout_unitaire=ref.cout_achat,
        canal=canal,
        panier=panier,
        # Les ventes en ligne ne sont attribuées à aucun vendeur.
        vendeur=None if canal == Vente.Canal.EN_LIGNE else vendeur,
        saisie_par=vendeur,
    )


def _repartir_especes(totaux, paiement, especes):
    """Partage les espèces d'un paiement commun entre les ventes : [(mode de paiement, espèces)].
    Pour un paiement mixte, les premières ventes sont réglées en espèces, le reste par carte."""
    parts, reste = [], especes
    for total in totaux:
        part = min(reste, total)
        reste -= part
        mode = paiement
        if paiement == Vente.Paiement.MIXTE:
            mode = (Vente.Paiement.CB if part == 0 else Vente.Paiement.ESPECES if part == total
                    else Vente.Paiement.MIXTE)
        parts.append((mode, part if mode == Vente.Paiement.MIXTE else None))
    return parts


@transaction.atomic
def encaisser_panier(lignes, vendeur, paiement, montant_especes, total_affiche, jeton):
    """Enregistre toutes les ventes d'un panier, ou aucune. lignes : [(référence, quantité, solde)]."""
    if not lignes:
        raise PanierModifie("Le panier est vide.")
    panier, cree = Panier.objects.get_or_create(jeton=jeton, defaults={"vendeur": vendeur})
    if not cree:
        raise PanierDejaEnregistre("Ce panier est déjà enregistré.")
    # Toujours verrouillées dans le même ordre : deux paniers simultanés ne se bloquent pas.
    refs = {r.pk: r for r in Reference.objects.select_for_update().filter(pk__in=[l[0] for l in lignes]).order_by("pk")}
    totaux = []
    for pk, quantite, remise_pct in lignes:
        ref = refs.get(pk)
        disponible = ref.quantite if ref and ref.active else 0
        if quantite > disponible:
            raise StockInsuffisant(f"Stock insuffisant pour « {ref or 'article supprimé'} » : {disponible} en stock, "
                                   f"{quantite} dans le panier.")
        totaux.append(prix_remise(ref.prix_vente, remise_pct) * quantite)
    total = sum(totaux)
    if total != total_affiche:
        raise PanierModifie(f"Le total a changé : il est maintenant de {total} €. Vérifiez-le avant d'encaisser.")
    especes = _montant_especes(total, paiement, montant_especes)
    for (pk, quantite, remise_pct), (mode, part) in zip(lignes, _repartir_especes(totaux, paiement, especes)):
        enregistrer_vente(pk, quantite, vendeur, remise_pct=remise_pct, paiement=mode, montant_especes=part, panier=panier)
    return panier, total


@transaction.atomic
def annuler_vente(vente_id):
    vente = Vente.objects.select_for_update().get(pk=vente_id)
    Reference.objects.filter(pk=vente.reference_id).update(quantite=F("quantite") + vente.quantite)
    shopify.signaler_stock(vente.reference_id)
    _reafficher_si_restock(vente.reference_id)
    vente.delete()


def _reafficher_si_restock(reference_id):
    """Une ancienne « taille unique » masquée qui récupère une pièce (vente annulée, article
    rendu) redevient visible, pour que cette pièce ne disparaisse pas du stock."""
    Reference.objects.filter(
        pk=reference_id, active=False, taille=Taille.TU, couleur__isnull=True, quantite__gt=0, modele__active=True,
    ).update(active=True)


@transaction.atomic
def enregistrer_vente_en_ligne(reference_id, quantite, prix_unitaire, commande, ligne_shopify=""):
    """Vente issue d'une commande Shopify : prix réellement payé (réductions Shopify déduites),
    attribuée à personne, sans passage en caisse."""
    ref = Reference.objects.select_for_update().get(pk=reference_id)
    if quantite > ref.quantite:
        raise StockInsuffisant(f"Stock insuffisant : {ref.quantite} en stock.")
    Reference.objects.filter(pk=ref.pk).update(quantite=F("quantite") - quantite)
    shopify.signaler_stock(ref.pk)
    return Vente.objects.create(
        reference=ref, quantite=quantite, prix_catalogue=ref.prix_vente, prix_unitaire=prix_unitaire,
        cout_unitaire=ref.cout_achat, canal=Vente.Canal.EN_LIGNE, vendeur=None, saisie_par=None,
        commande_shopify=commande, ligne_shopify=ligne_shopify,
    )


@transaction.atomic
def retour_partiel(vente_id, quantite):
    """Article rendu : il revient en stock et la vente est réduite d'autant (supprimée si tout est rendu)."""
    vente = Vente.objects.select_for_update().get(pk=vente_id)
    if quantite >= vente.quantite:
        return annuler_vente(vente.pk)
    Reference.objects.filter(pk=vente.reference_id).update(quantite=F("quantite") + quantite)
    shopify.signaler_stock(vente.reference_id)
    _reafficher_si_restock(vente.reference_id)
    vente.quantite -= quantite
    vente.montant_especes = min(vente.montant_especes, vente.chiffre_affaires)
    vente.save(update_fields=["quantite", "montant_especes"])


@transaction.atomic
def ajuster_stock(reference_id, variation, motif, utilisateur, commentaire=""):
    ref = Reference.objects.select_for_update().get(pk=reference_id)
    if ref.quantite + variation < 0:
        raise StockInsuffisant(f"Le stock ne peut pas devenir négatif ({ref.quantite} en stock).")
    Reference.objects.filter(pk=ref.pk).update(quantite=F("quantite") + variation)
    shopify.signaler_stock(ref.pk)
    if variation > 0 and not ref.active:
        # Article déjà eu par le passé, de nouveau reçu : il réapparaît dans le stock.
        Reference.objects.filter(pk=ref.pk).update(active=True)
        if ref.modele_id:
            Modele.objects.filter(pk=ref.modele_id, active=False).update(active=True)
    if ref.quantite + variation == 0 and ref.est_unique and ref.modele_id and (
        ref.modele.variantes.filter(active=True).exclude(pk=ref.pk).exists()
    ):
        # Ancienne « taille unique » vidée après répartition sur les tailles/couleurs : masquée.
        Reference.objects.filter(pk=ref.pk).update(active=False)
    return Ajustement.objects.create(
        reference=ref, variation=variation, motif=motif, utilisateur=utilisateur, commentaire=commentaire
    )


def derniere_recuperation():
    return RecuperationEspeces.objects.order_by("-date").first()


def especes_en_caisse():
    """Espèces théoriquement dans la caisse : fond laissé à la dernière récupération
    (30 € avant la toute première) + espèces encaissées depuis."""
    derniere = derniere_recuperation()
    ventes = Vente.objects.all()
    if derniere:
        fond = derniere.fond_laisse
        ventes = ventes.filter(date__gt=derniere.date)
    else:
        fond = FOND_DE_CAISSE
    return fond + (ventes.aggregate(t=Sum("montant_especes"))["t"] or Decimal(0))


@transaction.atomic
def recuperer_especes(administrateur, fond_laisse=FOND_DE_CAISSE):
    if not getattr(administrateur, "is_admin", False):
        raise PermissionError("Seul un administrateur peut récupérer les espèces.")
    # Verrou : deux récupérations simultanées ne doivent pas compter deux fois les mêmes espèces.
    list(RecuperationEspeces.objects.select_for_update().all()[:1])
    en_caisse = especes_en_caisse()
    if fond_laisse < 0 or fond_laisse > en_caisse:
        raise PaiementInvalide(f"Le fond laissé doit être compris entre 0 et {en_caisse} €.")
    return RecuperationEspeces.objects.create(
        date=timezone.now(),
        administrateur=administrateur,
        especes_en_caisse=en_caisse,
        fond_laisse=fond_laisse,
        montant_recupere=en_caisse - fond_laisse,
    )


@transaction.atomic
def corriger_paiement(vente_id, paiement, montant_especes, administrateur):
    """Change le mode de paiement d'une vente en boutique (ou de tout son panier) sans toucher à sa date, sa vendeuse,
    son article ni son prix. Renvoie (vente, caisse_deja_videe) : le second indique que des
    espèces ont été récupérées depuis la vente, donc que le montant en caisse change."""
    if not getattr(administrateur, "is_admin", False):
        raise PermissionError("Seul un administrateur peut corriger un paiement.")
    vente = Vente.objects.select_for_update().get(pk=vente_id)
    if vente.canal != Vente.Canal.MAGASIN:
        raise PaiementInvalide("Une vente en ligne n'a pas de mode de paiement en boutique.")
    ventes = [vente]
    if vente.panier_id:  # payé en une fois : la correction vaut pour tout le panier
        ventes = list(Vente.objects.select_for_update().filter(panier_id=vente.panier_id).order_by("pk"))
    totaux = [v.chiffre_affaires for v in ventes]
    especes = _montant_especes(sum(totaux), paiement, montant_especes)
    for v, (mode, part) in zip(ventes, _repartir_especes(totaux, paiement, especes)):
        nouvelles = _montant_especes(v.chiffre_affaires, mode, part)
        CorrectionPaiement.objects.create(
            vente=v, administrateur=administrateur,
            ancien_paiement=v.paiement, ancien_montant_especes=v.montant_especes,
            nouveau_paiement=mode, nouveau_montant_especes=nouvelles,
        )
        v.paiement, v.montant_especes = mode, nouvelles
        v.save(update_fields=["paiement", "montant_especes"])
    vente.refresh_from_db()
    derniere = derniere_recuperation()
    return vente, bool(derniere and derniere.date >= vente.date)


@transaction.atomic
def ajouter_variantes(modele, tailles, couleurs):
    """Crée les variantes taille × couleur qui n'existent pas encore. Sans couleur choisie,
    une variante par taille, sans couleur. Renvoie le nombre de variantes créées."""
    existantes = {(v.taille, v.couleur_id) for v in modele.variantes.all()}
    creees = 0
    for taille in sorted(tailles, key=lambda t: Taille.values.index(t)):
        for couleur in (couleurs or [None]):
            cle = (taille, couleur.pk if couleur else None)
            if cle not in existantes:
                Reference.objects.create(modele=modele, taille=taille, couleur=couleur, quantite=0)
                existantes.add(cle)
                creees += 1
    demande_unique = Taille.TU in tailles and not couleurs
    if creees and not demande_unique:
        # Article à taille unique désormais décliné en tailles ou couleurs : sa variante
        # « taille unique » sans stock est masquée (elle reste dans l'historique des ventes).
        modele.variantes.filter(taille=Taille.TU, couleur__isnull=True, quantite=0).update(active=False)
    return creees


@transaction.atomic
def creer_modele(nom, categorie, cout_achat, prix_vente, tailles, couleurs):
    modele = Modele.objects.create(nom=nom, categorie=categorie, cout_achat=cout_achat, prix_vente=prix_vente)
    ajouter_variantes(modele, tailles, couleurs)
    return modele


@transaction.atomic
def reprendre_modele(modele, categorie, cout_achat, prix_vente, tailles, couleurs):
    """Article déjà eu qui revient : catégorie, coût et prix saisis s'appliquent (les ventes
    passées gardent leur coût), et les tailles × couleur choisies sont créées si besoin. Les
    variantes restent masquées tant qu'elles n'ont pas de pièces : « Reçu » les fait réapparaître."""
    modele.categorie, modele.cout_achat, modele.prix_vente = categorie, cout_achat, prix_vente
    modele.save()
    if not modele.active:
        # Réactivé sans réafficher d'un coup ses anciennes variantes vides.
        Modele.objects.filter(pk=modele.pk).update(active=True)
        modele.active = True
    ajouter_variantes(modele, tailles, couleurs)
    return modele


@transaction.atomic
def entree_en_stock(quantites, utilisateur, motif=Ajustement.Motif.REASSORT):
    """quantites : {variante_id: nombre de pièces reçues}. Chaque entrée est tracée en ajustement."""
    total = 0
    for variante_id, nombre in quantites.items():
        if nombre:
            ajuster_stock(variante_id, nombre, motif, utilisateur, "Entrée en stock")
            total += nombre
    return total
