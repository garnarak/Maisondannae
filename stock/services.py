import calendar
from decimal import Decimal

from django.db import transaction
from django.db.models import F, Sum
from django.utils import timezone

from . import shopify
from .models import (
    DUREE_CARTE_CADEAU_MOIS, FOND_DE_CAISSE, REMISES, Ajustement, CarteCadeau, CorrectionPaiement, Modele,
    MouvementCarte, Panier, RecuperationEspeces, Reference, Taille, Vente, prix_remise,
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
    """Part en espèces d'une vente en boutique, selon le mode de paiement choisi. total : ce qui
    reste à payer en espèces ou par CB (après une éventuelle carte cadeau)."""
    if paiement == Vente.Paiement.CARTE or (total == 0 and paiement):
        if total:
            raise PaiementInvalide(f"La carte cadeau ne couvre pas tout : il reste {total} € à payer "
                                   f"en espèces ou par carte bancaire.")
        return Decimal(0)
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
    panier=None, carte=None, montant_carte=Decimal(0), debiter_carte=True,
):
    """Vente en boutique ou en ligne. carte / montant_carte : part payée avec une carte cadeau
    (numéro ou carte). La carte est débitée ici, sauf pour un panier, débité une seule fois
    pour toutes ses ventes (debiter_carte=False)."""
    if remise_pct != 0 and remise_pct not in REMISES:
        raise ValueError(f"Solde non autorisé : {remise_pct} %")
    ref = Reference.objects.select_for_update().get(pk=reference_id)
    if quantite > ref.quantite:
        raise StockInsuffisant(f"Stock insuffisant : {ref.quantite} en stock.")
    prix = prix_remise(ref.prix_vente, remise_pct)
    montant_carte = Decimal(montant_carte or 0)
    if not montant_carte:
        carte = None
    if canal == Vente.Canal.MAGASIN:
        if carte and montant_carte and debiter_carte:
            carte = utiliser_carte(carte, montant_carte, prix * quantite, vendeur, f"{quantite} × {ref}")
        especes = _montant_especes(prix * quantite - montant_carte, paiement, montant_especes)
        if montant_carte and prix * quantite == montant_carte:
            paiement = Vente.Paiement.CARTE
        if not isinstance(carte, CarteCadeau) and carte and montant_carte:
            carte = CarteCadeau.objects.get(numero=normaliser_numero(carte))
    else:
        # Vente en ligne : payée en ligne, rien n'entre dans la caisse.
        paiement, especes, carte, montant_carte = "", Decimal(0), None, Decimal(0)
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
        carte_cadeau=carte if montant_carte else None,
        # Carte offerte : ce qu'elle règle est une remise, pas un paiement.
        montant_carte=Decimal(0) if carte and carte.offerte else montant_carte,
        montant_offert=montant_carte if carte and carte.offerte else Decimal(0),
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
def encaisser_panier(lignes, vendeur, paiement, montant_especes, total_affiche, jeton, carte=None,
                     montant_carte=Decimal(0)):
    """Enregistre toutes les ventes d'un panier, ou aucune. lignes : [(référence, quantité, solde)].
    carte / montant_carte : part payée avec une carte cadeau, le reste en espèces et/ou CB."""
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
    montant_carte = Decimal(montant_carte or 0)
    if carte and montant_carte:
        carte = utiliser_carte(carte, montant_carte, total, vendeur, f"Panier n° {panier.pk}", panier=panier)
    else:
        carte, montant_carte = None, Decimal(0)
    especes = _montant_especes(total - montant_carte, paiement, montant_especes)
    # La carte règle les premières ventes, le reste est payé en espèces et/ou par CB.
    parts_carte, reste = [], montant_carte
    for t in totaux:
        parts_carte.append(min(reste, t))
        reste -= parts_carte[-1]
    restes = [t - c for t, c in zip(totaux, parts_carte)]
    a_payer = iter(_repartir_especes([r for r in restes if r], paiement, especes))
    for (pk, quantite, remise_pct), part_carte, r in zip(lignes, parts_carte, restes):
        mode, part = next(a_payer) if r else (Vente.Paiement.CARTE, None)
        enregistrer_vente(pk, quantite, vendeur, remise_pct=remise_pct, paiement=mode, montant_especes=part,
                          panier=panier, carte=carte, montant_carte=part_carte, debiter_carte=False)
    return panier, total


@transaction.atomic
def annuler_vente(vente_id):
    vente = Vente.objects.select_for_update().get(pk=vente_id)
    Reference.objects.filter(pk=vente.reference_id).update(quantite=F("quantite") + vente.quantite)
    shopify.signaler_stock(vente.reference_id)
    _reafficher_si_restock(vente.reference_id)
    if vente.montant_carte or vente.montant_offert:
        _recrediter_carte(vente.carte_cadeau_id, vente.montant_carte + vente.montant_offert,
                          f"Vente annulée : {vente.quantite} × {vente.reference}")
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
    # Le remboursement revient d'abord sur la carte cadeau qui a servi, puis comme avant.
    brut = vente.prix_unitaire * vente.quantite
    avant = vente.montant_carte + vente.montant_offert
    carte = min(avant, brut)
    if carte < avant:
        _recrediter_carte(vente.carte_cadeau_id, avant - carte, f"Article rendu : {quantite} × {vente.reference}")
    if vente.montant_offert:
        vente.montant_offert = carte
    else:
        vente.montant_carte = carte
    vente.montant_especes = min(vente.montant_especes, brut - carte)
    vente.save(update_fields=["quantite", "montant_especes", "montant_carte", "montant_offert"])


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
    cartes = CarteCadeau.objects.filter(annulee_le__isnull=True)
    if derniere:
        fond = derniere.fond_laisse
        ventes = ventes.filter(date__gt=derniere.date)
        cartes = cartes.filter(date__gt=derniere.date)
    else:
        fond = FOND_DE_CAISSE
    return (fond + (ventes.aggregate(t=Sum("montant_especes"))["t"] or Decimal(0))
            + (cartes.aggregate(t=Sum("montant_especes"))["t"] or Decimal(0)))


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
    # La part payée en carte cadeau ne change pas : seul le reste (espèces / CB) est corrigé.
    ventes = [v for v in ventes if v.chiffre_affaires - v.montant_carte > 0]
    if not ventes:
        raise PaiementInvalide("Cette vente a été payée entièrement par carte cadeau : il n'y a rien à corriger.")
    if paiement == Vente.Paiement.CARTE:
        raise PaiementInvalide("Choisissez espèces, carte bancaire ou les deux.")
    totaux = [v.chiffre_affaires - v.montant_carte for v in ventes]
    especes = _montant_especes(sum(totaux), paiement, montant_especes)
    for v, (mode, part) in zip(ventes, _repartir_especes(totaux, paiement, especes)):
        nouvelles = _montant_especes(v.chiffre_affaires - v.montant_carte, mode, part)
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


class CarteInvalide(PaiementInvalide):
    pass


def _ajouter_mois(jour, mois):
    """Même jour, mois plus tard ; le dernier jour du mois s'il n'existe pas (29 février…)."""
    annee, m = divmod(jour.month - 1 + mois, 12)
    annee, m = jour.year + annee, m + 1
    return jour.replace(year=annee, month=m, day=min(jour.day, calendar.monthrange(annee, m)[1]))


def _numero_suivant():
    numeros = [int(n[3:]) for n in CarteCadeau.objects.values_list("numero", flat=True) if n[3:].isdigit()]
    return f"CC-{max(numeros, default=0) + 1:04d}"


def normaliser_numero(texte):
    """« cc 12 », « CC-0012 », « 12 » → « CC-0012 »."""
    chiffres = "".join(c for c in str(texte) if c.isdigit())
    return f"CC-{int(chiffres):04d}" if chiffres else ""


def _creer_carte(montant, vendeur, **champs):
    # Verrou : deux cartes créées en même temps ne doivent pas recevoir le même numéro.
    list(CarteCadeau.objects.select_for_update().order_by("pk")[:1])
    maintenant = timezone.now()
    return CarteCadeau.objects.create(
        numero=_numero_suivant(), date=maintenant, montant_initial=montant, solde=montant,
        valable_jusqu_au=_ajouter_mois(timezone.localdate(maintenant), DUREE_CARTE_CADEAU_MOIS),
        vendeur=vendeur, **champs,
    )


@transaction.atomic
def vendre_carte(montant, vendeur, paiement, montant_especes=None):
    """Vend une carte cadeau à montant libre : son numéro (CC-0001…) est à écrire sur la carte."""
    if montant is None or montant <= 0:
        raise PaiementInvalide("Indiquez le montant de la carte cadeau.")
    if paiement == Vente.Paiement.CARTE:
        raise PaiementInvalide("Une carte cadeau se paie en espèces, par carte bancaire ou les deux.")
    especes = _montant_especes(montant, paiement, montant_especes)
    return _creer_carte(montant, vendeur, paiement=paiement, montant_especes=especes)


@transaction.atomic
def offrir_carte(montant, administrateur, motif):
    """Carte cadeau offerte (concours, geste commercial…) : réservée aux administrateurs, rien n'entre
    dans la caisse, et ce qu'elle règle est compté comme une remise."""
    if not getattr(administrateur, "is_admin", False):
        raise PermissionError("Seul un administrateur peut offrir une carte cadeau.")
    if montant is None or montant <= 0:
        raise PaiementInvalide("Indiquez le montant de la carte cadeau.")
    motif = (motif or "").strip()
    if not motif:
        raise PaiementInvalide("Indiquez pourquoi la carte est offerte (ex. : concours Instagram, geste commercial).")
    return _creer_carte(montant, administrateur, offerte=True, motif=motif[:200])


def trouver_carte(numero):
    """Carte utilisable (ni annulée, ni expirée, ni vide) ; sinon CarteInvalide, message en clair."""
    numero = normaliser_numero(numero)
    carte = CarteCadeau.objects.filter(numero=numero).first() if numero else None
    if not carte:
        raise CarteInvalide(f"Aucune carte cadeau n° {numero or '?'}. Vérifiez le numéro écrit sur la carte.")
    if carte.annulee_le:
        raise CarteInvalide(f"La carte cadeau {carte} a été annulée.")
    if carte.expiree:
        raise CarteInvalide(f"La carte cadeau {carte} a expiré le {carte.valable_jusqu_au:%d/%m/%Y}.")
    if not carte.solde:
        raise CarteInvalide(f"La carte cadeau {carte} a déjà été entièrement utilisée.")
    return carte


@transaction.atomic
def utiliser_carte(carte, montant, total, utilisateur, libelle, panier=None):
    """Déduit montant du solde d'une carte (numéro ou carte) pour un achat de total €."""
    numero = carte.numero if isinstance(carte, CarteCadeau) else carte
    trouver_carte(numero)  # message clair si la carte n'est pas utilisable
    carte = CarteCadeau.objects.select_for_update().get(numero=normaliser_numero(numero))
    if not (Decimal(0) < montant <= min(carte.solde, total)):
        raise CarteInvalide(f"Le montant payé avec la carte {carte} doit être compris entre 0 et "
                            f"{min(carte.solde, total)} € (solde : {carte.solde} €).")
    carte.solde -= montant
    carte.save(update_fields=["solde"])
    MouvementCarte.objects.create(carte=carte, montant=montant, solde_apres=carte.solde, utilisateur=utilisateur,
                                  panier=panier, libelle=libelle)
    return carte


def _recrediter_carte(carte_id, montant, libelle):
    carte = CarteCadeau.objects.select_for_update().get(pk=carte_id)
    carte.solde += montant
    carte.save(update_fields=["solde"])
    MouvementCarte.objects.create(carte=carte, montant=-montant, solde_apres=carte.solde, utilisateur=None,
                                  libelle=libelle)


@transaction.atomic
def annuler_carte(carte_id, administrateur):
    """Annule une carte vendue par erreur, tant qu'elle n'a pas servi : son argent sort de la caisse."""
    if not getattr(administrateur, "is_admin", False):
        raise PermissionError("Seul un administrateur peut annuler une carte cadeau.")
    carte = CarteCadeau.objects.select_for_update().get(pk=carte_id)
    if carte.annulee_le:
        raise CarteInvalide(f"La carte cadeau {carte} est déjà annulée.")
    if carte.mouvements.exists():
        raise CarteInvalide(f"La carte cadeau {carte} a déjà servi : elle ne peut plus être annulée.")
    carte.annulee_le, carte.annulee_par = timezone.now(), administrateur
    carte.save(update_fields=["annulee_le", "annulee_par"])
    derniere = derniere_recuperation()
    return carte, bool(derniere and derniere.date >= carte.date)
