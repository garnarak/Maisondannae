"""Couplage avec la boutique Shopify.

- Outil → Shopify : quantités en stock et prix des variantes, liées par leur SKU.
- Shopify → outil : commandes (ventes en ligne), annulations et remboursements avec remise en stock,
  reçus par notifications signées (webhooks).

Le couplage est inactif tant que SHOPIFY_SHOP et une clé d'accès ne sont pas renseignés sur Render.
Toutes les requêtes passent par `ClientShopify.transport`, que les tests remplacent par une boutique
simulée.
"""

import base64
import hashlib
import hmac
import json
import logging
import re
import threading
import time
import unicodedata
import urllib.error
import urllib.request
import uuid
from decimal import Decimal
from difflib import SequenceMatcher

from django.conf import settings
from django.core.cache import cache
from django.core.mail import mail_admins
from django.db import connection, transaction
from django.utils import timezone

from .models import ORDRE_TAILLES, CommandeShopify, EvenementShopify, Modele, Reference, Taille, Vente

journal = logging.getLogger(__name__)
TAILLE_LOT = 25  # variantes par requête


class ErreurShopify(Exception):
    pass


def _transport_http(methode, url, entetes, corps):
    requete = urllib.request.Request(url, data=corps, headers=entetes, method=methode)
    try:
        with urllib.request.urlopen(requete, timeout=10) as reponse:
            return reponse.status, reponse.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
    except (urllib.error.URLError, TimeoutError) as e:
        raise ErreurShopify(f"Shopify injoignable : {e}") from e


class ClientShopify:
    transport = staticmethod(_transport_http)

    @staticmethod
    def actif():
        return bool(settings.SHOPIFY_SHOP and (
            settings.SHOPIFY_ACCESS_TOKEN or (settings.SHOPIFY_CLIENT_ID and settings.SHOPIFY_CLIENT_SECRET)
        ))

    def _jeton(self):
        if settings.SHOPIFY_ACCESS_TOKEN:
            return settings.SHOPIFY_ACCESS_TOKEN
        # Application du Dev Dashboard : jeton temporaire obtenu avec l'identifiant et le secret.
        jeton = cache.get("shopify_jeton")
        if jeton:
            return jeton
        corps = json.dumps({
            "grant_type": "client_credentials",
            "client_id": settings.SHOPIFY_CLIENT_ID,
            "client_secret": settings.SHOPIFY_CLIENT_SECRET,
        }).encode()
        statut, reponse = self.transport(
            "POST", f"https://{settings.SHOPIFY_SHOP}/admin/oauth/access_token",
            {"Content-Type": "application/json", "Accept": "application/json"}, corps,
        )
        if statut != 200:
            raise ErreurShopify(f"Connexion refusée par Shopify (code {statut}) : vérifiez l'identifiant et le secret.")
        donnees = json.loads(reponse)
        cache.set("shopify_jeton", donnees["access_token"], max(60, int(donnees.get("expires_in", 3600)) - 300))
        return donnees["access_token"]

    def graphql(self, requete, variables=None):
        url = f"https://{settings.SHOPIFY_SHOP}/admin/api/{settings.SHOPIFY_API_VERSION}/graphql.json"
        entetes = {"Content-Type": "application/json", "X-Shopify-Access-Token": self._jeton()}
        statut, reponse = self.transport("POST", url, entetes, json.dumps({"query": requete, "variables": variables or {}}).encode())
        if statut in (401, 403):
            raise ErreurShopify(f"Accès refusé par Shopify (code {statut}) : vérifiez la clé et ses autorisations.")
        if statut != 200:
            raise ErreurShopify(f"Erreur Shopify (code {statut}).")
        donnees = json.loads(reponse)
        if donnees.get("errors"):
            raise ErreurShopify("Erreur Shopify : " + "; ".join(e.get("message", str(e)) for e in donnees["errors"]))
        return donnees["data"]


def _verifier_erreurs(resultat, action):
    erreurs = (resultat or {}).get("userErrors") or []
    if erreurs:
        raise ErreurShopify(f"{action} : " + "; ".join(e.get("message", "") for e in erreurs))


def journaliser(sens, action, statut, message="", webhook_id="", limite=2000):
    return EvenementShopify.objects.create(sens=sens, action=action, statut=statut, message=message[:limite],
                                           webhook_id=webhook_id)


# --- Requêtes GraphQL (Admin API) -------------------------------------------------------------------

Q_BOUTIQUE = "query Boutique { shop { name } locations(first: 10) { nodes { id name } } }"
Q_VARIANTES = """query VariantesParSku($q: String!) {
  productVariants(first: 100, query: $q) { nodes { id sku product { id } inventoryItem { id } } }
}"""
M_STOCK = """mutation StockAJour($input: InventorySetQuantitiesInput!, $cle: String!) {
  inventorySetQuantities(input: $input) @idempotent(key: $cle) { userErrors { field message } }
}"""
# Forme des versions d'API plus anciennes (sans clé d'idempotence ni changeFromQuantity).
M_STOCK_ANCIEN = """mutation StockAJour($input: InventorySetQuantitiesInput!) {
  inventorySetQuantities(input: $input) { userErrors { field message } }
}"""
M_PRIX = """mutation PrixAJour($productId: ID!, $variants: [ProductVariantsBulkInput!]!) {
  productVariantsBulkUpdate(productId: $productId, variants: $variants) { userErrors { field message } }
}"""
Q_STATUTS = """query Statuts($ids: [ID!]!) { nodes(ids: $ids) { ... on Product { id status } } }"""
M_STATUT = """mutation Statut($product: ProductUpdateInput!) {
  productUpdate(product: $product) { userErrors { field message } }
}"""
# Forme des versions d'API plus anciennes.
M_STATUT_ANCIEN = """mutation Statut($input: ProductInput!) {
  productUpdate(input: $input) { userErrors { field message } }
}"""
M_PRODUIT = """mutation CreerProduit($input: ProductSetInput!) {
  productSet(synchronous: true, input: $input) {
    product { id variants(first: 100) { nodes { id sku inventoryItem { id } } } }
    userErrors { field message }
  }
}"""


def _emplacement(client):
    if settings.SHOPIFY_LOCATION_ID:
        return settings.SHOPIFY_LOCATION_ID
    emplacement = cache.get("shopify_emplacement")
    if not emplacement:
        noeuds = client.graphql(Q_BOUTIQUE)["locations"]["nodes"]
        if not noeuds:
            raise ErreurShopify("Aucun emplacement de stock dans la boutique Shopify.")
        emplacement = noeuds[0]["id"]
        cache.set("shopify_emplacement", emplacement, 3600)
    return emplacement


def tester_connexion(client=None):
    client = client or ClientShopify()
    donnees = client.graphql(Q_BOUTIQUE)
    return donnees["shop"]["name"], [e["name"] for e in donnees["locations"]["nodes"]]


def lier_variantes(variantes, client=None, verifier=False):
    """Retrouve dans Shopify les variantes de même SKU et mémorise leurs identifiants.
    Avec verifier=True, les liens déjà mémorisés sont aussi contrôlés : une variante dont le
    produit a été supprimé dans Shopify perd son lien (elle pourra être recréée)."""
    client = client or ClientShopify()
    a_lier = [v for v in variantes if v.sku and (verifier or not v.shopify_inventory_item_id)]
    for i in range(0, len(a_lier), TAILLE_LOT):
        lot = {v.sku: v for v in a_lier[i:i + TAILLE_LOT]}
        q = " OR ".join(f'sku:"{sku}"' for sku in lot)
        trouves, produits = {}, {}
        for n in client.graphql(Q_VARIANTES, {"q": q})["productVariants"]["nodes"]:
            if n.get("sku") in lot:
                trouves[n["sku"]] = (n["id"], n["inventoryItem"]["id"])
                if lot[n["sku"]].modele_id and (n.get("product") or {}).get("id"):
                    produits[lot[n["sku"]].modele_id] = n["product"]["id"]
        for modele_id, produit in produits.items():
            Modele.objects.filter(pk=modele_id).exclude(shopify_product_id=produit).update(shopify_product_id=produit)
        for sku, v in lot.items():
            ids = trouves.get(sku, ("", ""))
            if ids != (v.shopify_variant_id, v.shopify_inventory_item_id):
                v.shopify_variant_id, v.shopify_inventory_item_id = ids
                Reference.objects.filter(pk=v.pk).update(shopify_variant_id=ids[0], shopify_inventory_item_id=ids[1])


def pousser_stock(ids, client=None):
    """Envoie à Shopify la quantité en stock des variantes données. Ne lève jamais d'exception :
    un échec est noté dans le journal et la variante est marquée « à resynchroniser »."""
    if not ClientShopify.actif() or not ids:
        return
    client = client or ClientShopify()
    variantes = list(Reference.objects.filter(pk__in=ids))
    try:
        lier_variantes(variantes, client)
        liees = [v for v in variantes if v.shopify_inventory_item_id]
        if liees:
            emplacement = _emplacement(client)
            for i in range(0, len(liees), TAILLE_LOT):
                _envoyer_quantites(client, emplacement, liees[i:i + TAILLE_LOT])
        Reference.objects.filter(pk__in=[v.pk for v in liees]).update(shopify_a_synchroniser=False)
        mettre_a_jour_statuts({v.modele_id for v in liees if v.modele_id}, client)
        absentes = [v.designation for v in variantes if not v.shopify_inventory_item_id]
        message = ", ".join(f"{v.designation} : {v.quantite}" for v in liees)
        if absentes:
            message += (" — absentes de Shopify : " if message else "Absentes de Shopify : ") + ", ".join(absentes)
        journaliser(EvenementShopify.Sens.ENVOI, "Stock", EvenementShopify.Statut.OK if liees else EvenementShopify.Statut.IGNORE, message)
    except ErreurShopify as e:
        Reference.objects.filter(pk__in=ids).update(shopify_a_synchroniser=True)
        journaliser(EvenementShopify.Sens.ENVOI, "Stock", EvenementShopify.Statut.ERREUR, str(e))


def _envoyer_quantites(client, emplacement, variantes):
    """Fixe la quantité disponible dans Shopify. L'outil fait foi : pas de comparaison avec la
    quantité que Shopify croit avoir (changeFromQuantity nul)."""
    quantites = [{"inventoryItemId": v.shopify_inventory_item_id, "locationId": emplacement, "quantity": v.quantite}
                 for v in variantes]
    try:
        resultat = client.graphql(M_STOCK, {"cle": str(uuid.uuid4()), "input": {
            "name": "available", "reason": "correction",
            "quantities": [{**q, "changeFromQuantity": None} for q in quantites],
        }})["inventorySetQuantities"]
    except ErreurShopify as e:
        if not any(mot in str(e) for mot in ("idempotent", "changeFromQuantity", "compare")):
            raise
        resultat = client.graphql(M_STOCK_ANCIEN, {"input": {
            "name": "available", "reason": "correction", "ignoreCompareQuantity": True, "quantities": quantites,
        }})["inventorySetQuantities"]
    _verifier_erreurs(resultat, "Mise à jour du stock")


def _changer_statut(client, produit, statut):
    try:
        resultat = client.graphql(M_STATUT, {"product": {"id": produit, "status": statut}})["productUpdate"]
    except ErreurShopify as e:
        if "ProductUpdateInput" not in str(e) and "product" not in str(e):
            raise
        resultat = client.graphql(M_STATUT_ANCIEN, {"input": {"id": produit, "status": statut}})["productUpdate"]
    _verifier_erreurs(resultat, "Changement de statut")


def mettre_a_jour_statuts(modele_ids, client=None):
    """Un modèle épuisé (plus aucune pièce sur ses variantes présentes dans Shopify) est archivé
    dans Shopify : il disparaît de la boutique en ligne. S'il revient en stock, il retrouve le
    statut qu'il avait avant (actif ou brouillon). Un produit archivé à la main n'est jamais
    remis en ligne par l'outil."""
    client = client or ClientShopify()
    modeles = list(Modele.objects.filter(pk__in=modele_ids).prefetch_related("variantes"))
    # Toutes les variantes du modèle doivent être liées avant de conclure qu'il est épuisé
    # (sinon une taille encore en stock mais jamais envoyée serait ignorée).
    sans_produit = [m for m in modeles if not m.shopify_product_id]
    if sans_produit:  # liens créés avant la version 2.2.0 : on retrouve le produit par les SKU
        lier_variantes([v for m in sans_produit for v in m.variantes.all()], client, verifier=True)
    lier_variantes([v for m in modeles if m.shopify_product_id for v in m.variantes.all()], client)
    modeles = list(Modele.objects.filter(pk__in=modele_ids).prefetch_related("variantes"))
    modeles = [m for m in modeles if m.shopify_product_id]
    for i in range(0, len(modeles), 50):
        lot = modeles[i:i + 50]
        statuts = {n["id"]: n["status"] for n in client.graphql(Q_STATUTS, {"ids": [m.shopify_product_id for m in lot]})["nodes"]
                   if n and n.get("id")}
        for m in lot:
            liees = [v for v in m.variantes.all() if v.shopify_variant_id]
            statut = statuts.get(m.shopify_product_id)
            if not liees or statut is None:
                continue
            en_stock = sum(v.quantite for v in liees) > 0
            if not en_stock and statut != "ARCHIVED":
                _changer_statut(client, m.shopify_product_id, "ARCHIVED")
                Modele.objects.filter(pk=m.pk).update(shopify_statut_avant_archivage=statut)
                journaliser(EvenementShopify.Sens.ENVOI, "Archivage", EvenementShopify.Statut.OK,
                            f"{m} : épuisé, retiré de la boutique en ligne")
            elif en_stock and statut == "ARCHIVED" and m.shopify_statut_avant_archivage:
                _changer_statut(client, m.shopify_product_id, m.shopify_statut_avant_archivage)
                Modele.objects.filter(pk=m.pk).update(shopify_statut_avant_archivage="")
                remis = "remis en ligne" if m.shopify_statut_avant_archivage == "ACTIVE" else "remis en brouillon"
                journaliser(EvenementShopify.Sens.ENVOI, "Désarchivage", EvenementShopify.Statut.OK,
                            f"{m} : de nouveau en stock, {remis}")
            elif statut != "ARCHIVED" and m.shopify_statut_avant_archivage:
                Modele.objects.filter(pk=m.pk).update(shopify_statut_avant_archivage="")  # changé à la main


def pousser_prix(modele_id, client=None):
    """Envoie à Shopify le prix d'un modèle pour toutes ses variantes liées."""
    if not ClientShopify.actif():
        return
    client = client or ClientShopify()
    modele = Modele.objects.get(pk=modele_id)
    variantes = list(modele.variantes.all())
    try:
        lier_variantes(variantes, client)
        par_produit = {}
        for v in variantes:
            if v.shopify_variant_id:
                produit = _produit_de(client, v)
                par_produit.setdefault(produit, []).append({"id": v.shopify_variant_id, "price": str(modele.prix_vente)})
        for produit, lignes in par_produit.items():
            _verifier_erreurs(client.graphql(M_PRIX, {"productId": produit, "variants": lignes})["productVariantsBulkUpdate"],
                              "Mise à jour du prix")
        if par_produit:
            journaliser(EvenementShopify.Sens.ENVOI, "Prix", EvenementShopify.Statut.OK, f"{modele} : {modele.prix_vente} €")
    except ErreurShopify as e:
        modele.variantes.update(shopify_a_synchroniser=True)
        journaliser(EvenementShopify.Sens.ENVOI, "Prix", EvenementShopify.Statut.ERREUR, f"{modele} : {e}")


def _produit_de(client, variante):
    cle = f"shopify_produit_{variante.shopify_variant_id}"
    produit = cache.get(cle)
    if not produit:
        noeuds = client.graphql(Q_VARIANTES, {"q": f'sku:"{variante.sku}"'})["productVariants"]["nodes"]
        produit = next((n["product"]["id"] for n in noeuds if n["id"] == variante.shopify_variant_id), None)
        if not produit:
            raise ErreurShopify(f"Produit Shopify introuvable pour {variante}.")
        cache.set(cle, produit, 24 * 3600)
    return produit


def _candidats_a_creer(toutes):
    """Modèles à créer dans Shopify (aucune variante liée, au moins une pièce en stock), avec
    leurs variantes actives, et liste des produits déjà présents à qui il manque des variantes."""
    par_modele = {}
    for v in toutes:
        par_modele.setdefault(v.modele, []).append(v)
    candidats, incomplets = [], []
    for modele, toutes_vs in par_modele.items():
        if modele is None:
            continue
        vs = [v for v in toutes_vs if v.active]
        if len(vs) > 1:
            # Ancienne variante « taille unique » vide d'un modèle décliné en tailles/couleurs : inutile.
            vs = [v for v in vs if not (v.est_unique and v.quantite == 0)]
        if not vs:
            continue
        if any(v.shopify_variant_id for v in toutes_vs):
            # Déjà dans Shopify : pas de doublon. Les variantes absentes sont signalées.
            absentes = [v for v in vs if not v.shopify_variant_id]
            if absentes:
                incomplets.append(f"{modele} : " + ", ".join(f"{v.libelle_variante} (SKU {v.sku})" for v in absentes))
            continue
        if not any(v.quantite for v in vs):
            continue  # modèle épuisé : inutile de le mettre en ligne
        vs.sort(key=lambda v: (ORDRE_TAILLES.get(v.taille, 99), v.couleur.nom if v.couleur else ""))
        candidats.append((modele, vs))
    candidats.sort(key=lambda c: c[0].nom.lower())
    return candidats, incomplets


def preparer_creation(client=None):
    """Aperçu de « Créer les produits manquants » : rien n'est créé. Pour chaque modèle à créer,
    les produits du site au nom proche (souvent le même article, mis en ligne sous un autre nom
    ou avec d'autres SKU) ; et les variantes en ligne qu'aucun SKU ne relie à l'outil."""
    client = client or ClientShopify()
    catalogue = lire_catalogue(client)
    toutes = list(Reference.objects.select_related("modele", "couleur", "modele__categorie"))
    _relier_depuis_catalogue(catalogue, toutes)
    candidats, incomplets = _candidats_a_creer(toutes)
    produits = {}
    for n in catalogue:
        produits.setdefault(n["product"]["id"], n["product"])
    titres = [(p["title"], p["status"]) for p in produits.values()]
    return {
        "candidats": [{"modele": m, "variantes": vs, "pieces": sum(v.quantite for v in vs),
                       "proches": [f"{t} ({STATUTS_FR.get(s, s)})" for t, s in titres if noms_proches(m.nom, t)]}
                      for m, vs in candidats],
        "incomplets": incomplets,
        "non_relies": _variantes_non_reliees(catalogue, {v.sku.strip().upper() for v in toutes if v.sku}),
    }


def creer_produits_manquants(client=None, modele_ids=None):
    """Crée en brouillon dans Shopify les modèles dont aucune variante n'y existe encore,
    avec tailles, couleurs, prix, SKU et quantités. Avec modele_ids, seulement ces modèles-là
    (ceux cochés sur la page d'aperçu). Renvoie le nombre de produits créés et le nombre de
    produits déjà présents à compléter."""
    client = client or ClientShopify()
    toutes = list(Reference.objects.select_related("modele", "couleur", "modele__categorie"))
    lier_variantes(toutes, client, verifier=True)
    candidats, incomplets = _candidats_a_creer(toutes)
    if modele_ids is not None:
        voulus = {int(i) for i in modele_ids}
        candidats = [c for c in candidats if c[0].pk in voulus]
    emplacement = _emplacement(client) if candidats else None
    crees = 0
    for modele, vs in candidats:
        tailles = list(dict.fromkeys(v.get_taille_display() for v in vs))
        couleurs = list(dict.fromkeys(v.couleur.nom for v in vs if v.couleur))
        options = [{"name": "Taille", "values": [{"name": t} for t in tailles]}]
        if couleurs:
            options.append({"name": "Couleur", "values": [{"name": c} for c in couleurs]})

        def valeurs(v):
            o = [{"optionName": "Taille", "name": v.get_taille_display()}]
            if couleurs:
                o.append({"optionName": "Couleur", "name": v.couleur.nom if v.couleur else "Sans couleur"})
            return o

        resultat = client.graphql(M_PRODUIT, {"input": {
            "title": modele.nom, "status": "DRAFT",
            "productType": modele.categorie.nom if modele.categorie else "",
            "productOptions": options,
            "variants": [{
                "optionValues": valeurs(v), "price": str(modele.prix_vente),
                "inventoryItem": {"sku": v.sku, "tracked": True},
                "inventoryQuantities": [{"locationId": emplacement, "name": "available", "quantity": v.quantite}],
            } for v in vs],
        }})["productSet"]
        _verifier_erreurs(resultat, f"Création de « {modele} »")
        Modele.objects.filter(pk=modele.pk).update(shopify_product_id=resultat["product"]["id"],
                                                    shopify_statut_avant_archivage="")
        par_sku = {v.sku: v for v in vs}
        for n in resultat["product"]["variants"]["nodes"]:
            if n.get("sku") in par_sku:
                Reference.objects.filter(pk=par_sku[n["sku"]].pk).update(
                    shopify_variant_id=n["id"], shopify_inventory_item_id=n["inventoryItem"]["id"],
                    shopify_a_synchroniser=False,
                )
        crees += 1
        journaliser(EvenementShopify.Sens.ENVOI, "Création de produit", EvenementShopify.Statut.OK,
                    f"{modele} ({len(vs)} variante(s)), en brouillon")
    if incomplets:
        journaliser(EvenementShopify.Sens.ENVOI, "Variantes absentes de Shopify", EvenementShopify.Statut.IGNORE,
                    "Produits déjà dans Shopify, variantes à ajouter dans Shopify avec le même SKU — " + " ; ".join(incomplets))
    return crees, len(incomplets)


def resynchroniser_tout(client=None):
    """Renvoie le stock de toutes les variantes et le prix de tous les modèles présents dans
    Shopify ; archive au passage les produits épuisés."""
    client = client or ClientShopify()
    lier_variantes(list(Reference.objects.all()), client, verifier=True)
    pousser_stock(list(Reference.objects.values_list("pk", flat=True)), client)
    for modele_id in Modele.objects.exclude(shopify_product_id="").values_list("pk", flat=True):
        pousser_prix(modele_id, client)
    journaliser(EvenementShopify.Sens.ENVOI, "Renvoi complet", EvenementShopify.Statut.OK, "Stock et prix renvoyés.")


def lancer_en_arriere_plan(fonction, action="Renvoi complet"):
    """Lance une opération longue (renvoi complet, contrôle) sans faire attendre la page.
    Renvoie False quand elle a été faite tout de suite (tests)."""
    if not settings.SHOPIFY_EN_ARRIERE_PLAN:
        fonction()
        return False

    def tache():
        try:
            fonction()
        except Exception as e:  # noqa: BLE001
            journal.exception("Opération Shopify en arrière-plan")
            journaliser(EvenementShopify.Sens.ENVOI, action, EvenementShopify.Statut.ERREUR, str(e))
        finally:
            connection.close()

    threading.Thread(target=tache, daemon=True).start()
    return True


_en_attente = threading.local()


def _envoyer(stock, prix):
    try:
        if stock:
            pousser_stock(sorted(stock))
        for modele_id in sorted(prix):
            pousser_prix(modele_id)
    except Exception:  # noqa: BLE001 — un envoi raté ne doit jamais bloquer une vente
        journal.exception("Envoi vers Shopify")
        Reference.objects.filter(pk__in=stock).update(shopify_a_synchroniser=True)


def _vider_file():
    stock, prix = getattr(_en_attente, "stock", set()), getattr(_en_attente, "prix", set())
    if not (stock or prix):
        return  # déjà envoyé par un rappel précédent de la même opération
    _en_attente.stock, _en_attente.prix = set(), set()
    if not settings.SHOPIFY_EN_ARRIERE_PLAN:
        _envoyer(stock, prix)
        return

    def tache():
        try:
            _envoyer(stock, prix)
        finally:
            connection.close()

    threading.Thread(target=tache, daemon=True).start()


def _signaler(stock=(), prix=()):
    """Programme l'envoi vers Shopify une fois l'opération enregistrée en base. Les variantes et
    modèles touchés par une même opération (entrée en stock, import Excel…) partent ensemble,
    en tâche de fond pour ne pas ralentir l'écran de vente. Après une opération annulée, ce qui
    restait en attente part avec l'envoi suivant (renvoyer une quantité juste est sans effet)."""
    if not ClientShopify.actif():
        return
    if not hasattr(_en_attente, "stock"):
        _en_attente.stock, _en_attente.prix = set(), set()
    _en_attente.stock.update(stock)
    _en_attente.prix.update(prix)
    transaction.on_commit(_vider_file)  # immédiat hors transaction


def signaler_stock(*reference_ids):
    _signaler(stock=reference_ids)


def signaler_prix(modele_id):
    _signaler(prix=[modele_id])


# --- Contrôle des écarts entre l'outil et Shopify ----------------------------------------------------

ACTION_CONTROLE = "Contrôle des écarts"
STATUTS_FR = {"ACTIVE": "en ligne", "DRAFT": "brouillon", "ARCHIVED": "archivé"}
Q_CATALOGUE = """query Catalogue($apres: String) {
  productVariants(first: 250, after: $apres) {
    nodes { id sku displayName inventoryQuantity inventoryItem { id tracked } product { id title status } }
    pageInfo { hasNextPage endCursor }
  }
}"""
Q_QUANTITES = """query Quantites($ids: [ID!]!) { nodes(ids: $ids) { ... on ProductVariant { id inventoryQuantity } } }"""
MOTS_VIDES = {"a", "au", "aux", "avec", "d", "de", "des", "du", "en", "et", "l", "la", "le", "les", "un", "une"}


def lire_catalogue(client):
    """Toutes les variantes de la boutique Shopify (tous statuts), page par page."""
    noeuds, apres = [], None
    while True:
        page = client.graphql(Q_CATALOGUE, {"apres": apres})["productVariants"]
        noeuds += page["nodes"]
        if not page["pageInfo"]["hasNextPage"]:
            return noeuds
        apres = page["pageInfo"]["endCursor"]


def _mots(texte):
    texte = unicodedata.normalize("NFD", (texte or "").lower())
    texte = "".join(c for c in texte if not unicodedata.combining(c))
    return [m[:-1] if len(m) > 3 and m.endswith(("s", "x")) else m
            for m in re.findall(r"[a-z0-9]+", texte) if m not in MOTS_VIDES]


def noms_proches(nom, titre):
    """Deux désignations qui désignent sans doute le même article : « Pantalon Velour » et
    « Pantalon en velours », « Echarpe » et « Écharpe imprimée », « Leopard cuir petit » et
    « Petit porte-monnaie léopard ». Accents, pluriels et petits mots ne comptent pas."""
    a, b = _mots(nom), _mots(titre)
    if not a or not b:
        return False
    ja, jb = "".join(a), "".join(b)
    if ja == jb or SequenceMatcher(None, ja, jb).ratio() >= 0.85:
        return True
    if len(ja) >= 5 and len(jb) >= 5 and (ja in jb or jb in ja):
        return True
    communs = set(a) & set(b)
    return len(communs) >= 2 and len(communs) >= min(len(set(a)), len(set(b))) / 2


def _relier_depuis_catalogue(catalogue, variantes):
    """Met à jour les liens (variante, article de stock, produit) des variantes de l'outil d'après
    le catalogue Shopify, par SKU. Renvoie {variante: nœud Shopify} pour les SKU présents une
    seule fois, et la liste des SKU présents plusieurs fois."""
    par_sku = {}
    for n in catalogue:
        sku = (n.get("sku") or "").strip().upper()
        if sku:
            par_sku.setdefault(sku, []).append(n)
    trouves, doublons = {}, []
    for v in variantes:
        noeuds = par_sku.get((v.sku or "").strip().upper(), []) if v.sku else []
        if len(noeuds) > 1:
            doublons.append((v, noeuds))
            continue
        ids = (noeuds[0]["id"], noeuds[0]["inventoryItem"]["id"]) if noeuds else ("", "")
        if ids != (v.shopify_variant_id, v.shopify_inventory_item_id):
            v.shopify_variant_id, v.shopify_inventory_item_id = ids
            Reference.objects.filter(pk=v.pk).update(shopify_variant_id=ids[0], shopify_inventory_item_id=ids[1])
        if noeuds:
            trouves[v] = noeuds[0]
            produit = noeuds[0]["product"]["id"]
            if v.modele_id and v.modele.shopify_product_id != produit:
                Modele.objects.filter(pk=v.modele_id).update(shopify_product_id=produit)
                v.modele.shopify_product_id = produit
    return trouves, doublons


def _variantes_non_reliees(catalogue, skus_outil):
    """Variantes en ligne qu'aucun SKU ne relie à l'outil : une commande dessus serait refusée."""
    lignes = []
    for n in catalogue:
        if n["product"]["status"] != "ACTIVE":
            continue
        sku = (n.get("sku") or "").strip()
        if not sku:
            lignes.append(f"« {n['displayName']} » est en ligne sans SKU")
        elif sku.upper() not in skus_outil:
            lignes.append(f"« {n['displayName']} » est en ligne avec le SKU {sku}, inconnu de l'outil")
    return lignes


def controler_ecarts(client=None, delai_confirmation=None):
    """Compare toute la boutique Shopify à l'outil, qui fait foi :
    - les quantités différentes sont corrigées dans Shopify (après une seconde lecture, pour ne
      pas prendre une commande en cours de traitement pour un écart) ;
    - ce que l'outil ne peut pas corriger seul est signalé : variantes en ligne sans SKU ou avec un
      SKU inconnu (une commande serait refusée), SKU en double, stock non suivi, articles en stock
      dans l'outil mais absents du site.
    Le résultat est noté dans le journal et, s'il y a quelque chose, envoyé aux administrateurs.
    Renvoie (corrections, alertes)."""
    client = client or ClientShopify()
    catalogue = lire_catalogue(client)
    variantes = list(Reference.objects.select_related("modele").exclude(sku__isnull=True).exclude(sku=""))
    trouves, doublons = _relier_depuis_catalogue(catalogue, variantes)

    alertes = _variantes_non_reliees(catalogue, {v.sku.strip().upper() for v in variantes})
    for v, noeuds in doublons:
        alertes.append(f"Le SKU {v.sku} ({v}) est porté par {len(noeuds)} variantes du site ("
                       + ", ".join(f"« {n['displayName']} »" for n in noeuds) + ") : n'en garder qu'une")
    en_double = {v.pk for v, _ in doublons}
    ecarts = []
    for v in variantes:
        n = trouves.get(v)
        if n is None:
            if v.active and v.quantite > 0 and v.pk not in en_double:
                alertes.append(f"{v} : {v.quantite} en stock dans l'outil, absent du site (SKU {v.sku})")
        elif not n["inventoryItem"]["tracked"]:
            alertes.append(f"« {n['displayName']} » : le suivi du stock est désactivé dans Shopify")
        elif n["inventoryQuantity"] != v.quantite:
            ecarts.append((v, n))

    corrections = _corriger_ecarts(client, ecarts, delai_confirmation)
    _rendre_compte_du_controle(len(catalogue), corrections, alertes)
    return corrections, alertes


def _corriger_ecarts(client, ecarts, delai):
    """Remet dans Shopify la quantité de l'outil. Avec un délai, relit d'abord Shopify et l'outil :
    seuls les écarts toujours là sont corrigés."""
    if not ecarts:
        return []
    delai = settings.SHOPIFY_DELAI_CONFIRMATION if delai is None else delai
    if delai:
        time.sleep(delai)
        ids = [n["id"] for _, n in ecarts]
        sur_le_site = {}
        for i in range(0, len(ids), 100):
            for n in client.graphql(Q_QUANTITES, {"ids": ids[i:i + 100]})["nodes"]:
                if n:
                    sur_le_site[n["id"]] = n["inventoryQuantity"]
        dans_l_outil = dict(Reference.objects.filter(pk__in=[v.pk for v, _ in ecarts]).values_list("pk", "quantite"))
        confirmes = []
        for v, n in ecarts:
            site, outil = sur_le_site.get(n["id"]), dans_l_outil.get(v.pk)
            if site is not None and outil is not None and site != outil:
                v.quantite = outil
                confirmes.append((v, site))
    else:
        confirmes = [(v, n["inventoryQuantity"]) for v, n in ecarts]
    if not confirmes:
        return []
    a_envoyer = [v for v, _ in confirmes]
    emplacement = _emplacement(client)
    for i in range(0, len(a_envoyer), TAILLE_LOT):
        _envoyer_quantites(client, emplacement, a_envoyer[i:i + TAILLE_LOT])
    Reference.objects.filter(pk__in=[v.pk for v in a_envoyer]).update(shopify_a_synchroniser=False)
    mettre_a_jour_statuts({v.modele_id for v in a_envoyer if v.modele_id}, client)
    return [f"{v} : {site} sur le site, remis à {v.quantite} comme dans l'outil" for v, site in confirmes]


def _rendre_compte_du_controle(nb_variantes, corrections, alertes):
    lignes = [f"{nb_variantes} variante(s) du site comparée(s) à l'outil."]
    if corrections:
        lignes.append(f"{len(corrections)} quantité(s) corrigée(s) sur le site :")
        lignes += [f"- {c}" for c in corrections]
    if alertes:
        lignes.append(f"{len(alertes)} point(s) à régler à la main :")
        lignes += [f"- {a}" for a in alertes]
    if not (corrections or alertes):
        lignes.append("Aucun écart : le site affiche exactement le stock de l'outil.")
    texte = "\n".join(lignes)
    journaliser(EvenementShopify.Sens.ENVOI, ACTION_CONTROLE,
                EvenementShopify.Statut.ERREUR if alertes else EvenementShopify.Statut.OK, texte, limite=20000)
    if corrections or alertes:
        sujet = (f"Shopify : {len(alertes)} point(s) à régler" if alertes
                 else f"Shopify : {len(corrections)} quantité(s) corrigée(s)")
        mail_admins(sujet, texte + "\n\nDétail : Administration → Shopify.", fail_silently=True)


def controle_quotidien_si_du():
    """Lance le contrôle des écarts du jour s'il n'a pas encore eu lieu. Appelé à chaque page
    vue par un compte connecté : ne coûte qu'une lecture du cache le reste de la journée."""
    if not (settings.SHOPIFY_CONTROLE_QUOTIDIEN and ClientShopify.actif()):
        return False
    jour = timezone.localdate().isoformat()
    if cache.get("shopify_controle_fait") == jour:
        return False
    cache.set("shopify_controle_fait", jour, 26 * 3600)
    debut = timezone.localtime().replace(hour=0, minute=0, second=0, microsecond=0)
    with transaction.atomic():
        # Le journal évite de lancer deux fois le contrôle du jour (plusieurs processus du serveur).
        if EvenementShopify.objects.select_for_update().filter(action=ACTION_CONTROLE, date__gte=debut).exists():
            return False
        journaliser(EvenementShopify.Sens.ENVOI, ACTION_CONTROLE, EvenementShopify.Statut.IGNORE,
                    "Contrôle quotidien lancé (résultat dans une à deux minutes).")
    lancer_en_arriere_plan(controler_ecarts, ACTION_CONTROLE)
    return True


# --- Notifications reçues de Shopify (webhooks) ------------------------------------------------------

def signature_valide(corps, signature):
    if not settings.SHOPIFY_WEBHOOK_SECRET or not signature:
        return False
    attendu = base64.b64encode(hmac.new(settings.SHOPIFY_WEBHOOK_SECRET.encode(), corps, hashlib.sha256).digest()).decode()
    return hmac.compare_digest(attendu, signature)


def _variante_pour(ligne):
    sku = (ligne.get("sku") or "").strip()
    if sku:
        v = Reference.objects.filter(sku__iexact=sku).first()
        if v:
            return v
    variant_id = ligne.get("variant_id")
    if variant_id:
        return Reference.objects.filter(shopify_variant_id__endswith=f"/{variant_id}").first()
    return None


@transaction.atomic
def traiter_commande(donnees):
    """Commande créée sur Shopify : une vente en ligne par ligne, stock diminué."""
    from . import services

    commande, creee = CommandeShopify.objects.get_or_create(
        shopify_id=str(donnees["id"]),
        defaults={"nom": donnees.get("name") or str(donnees["id"]),
                  "date": donnees.get("created_at") or donnees.get("processed_at")},
    )
    if not creee:
        return "Commande déjà enregistrée.", EvenementShopify.Statut.IGNORE
    notes, erreur = [], False
    for ligne in donnees.get("line_items", []):
        quantite = int(ligne.get("quantity") or 0)
        if quantite <= 0:
            continue
        v = _variante_pour(ligne)
        if v is None:
            erreur = True
            notes.append(f"SKU « {ligne.get('sku') or '—'} » ({ligne.get('title', '')}) inconnu : vente non enregistrée")
            continue
        prix = Decimal(str(ligne.get("price") or "0")) - Decimal(str(ligne.get("total_discount") or "0")) / quantite
        disponible = Reference.objects.get(pk=v.pk).quantite
        if disponible < quantite:
            erreur = True
            notes.append(f"{v} : {quantite} commandée(s), {disponible} en stock")
            quantite = disponible
        if not quantite:
            signaler_stock(v.pk)  # remet Shopify d'accord avec le stock réel
        else:
            services.enregistrer_vente_en_ligne(v.pk, quantite, prix.quantize(Decimal("0.01")), commande,
                                                str(ligne.get("id", "")))
            notes.append(f"{quantite} × {v}")
    statut = EvenementShopify.Statut.ERREUR if erreur else EvenementShopify.Statut.OK
    return f"Commande {commande} : " + ("; ".join(notes) or "aucune ligne"), statut


@transaction.atomic
def traiter_annulation(donnees):
    """Commande annulée sur Shopify : ses ventes sont annulées et les articles reviennent en stock."""
    from . import services

    commande = CommandeShopify.objects.filter(shopify_id=str(donnees["id"])).first()
    if commande is None:
        return "Commande inconnue de l'outil.", EvenementShopify.Statut.IGNORE
    if commande.annulee:
        return f"Commande {commande} déjà annulée.", EvenementShopify.Statut.IGNORE
    ventes = list(commande.ventes.all())
    for vente in ventes:
        services.annuler_vente(vente.pk)
    commande.annulee = True
    commande.save(update_fields=["annulee"])
    return f"Commande {commande} annulée : {len(ventes)} vente(s) annulée(s), articles remis en stock.", EvenementShopify.Statut.OK


@transaction.atomic
def traiter_remboursement(donnees):
    """Remboursement sur Shopify : les pièces remises en stock (retour ou annulation) reviennent
    en stock et la vente est réduite d'autant. Un remboursement sans remise en stock ne change rien."""
    from . import services

    notes = []
    for ligne in donnees.get("refund_line_items", []):
        if ligne.get("restock_type") == "no_restock":
            continue
        vente = Vente.objects.filter(ligne_shopify=str(ligne.get("line_item_id"))).first()
        if vente is None:
            continue
        quantite = min(int(ligne.get("quantity") or 0), vente.quantite)
        if quantite:
            services.retour_partiel(vente.pk, quantite)
            notes.append(f"{quantite} × {vente.reference} remis en stock")
    if not notes:
        return "Remboursement sans remise en stock.", EvenementShopify.Statut.IGNORE
    return "Remboursement : " + "; ".join(notes), EvenementShopify.Statut.OK


TRAITEMENTS = {
    "orders/create": ("Commande", traiter_commande),
    "orders/cancelled": ("Annulation", traiter_annulation),
    "refunds/create": ("Remboursement", traiter_remboursement),
}


def recevoir_notification(sujet, webhook_id, donnees):
    """Traite une notification déjà authentifiée. Une même notification reçue deux fois
    (Shopify réessaie en cas de doute) n'est traitée qu'une fois."""
    if webhook_id and EvenementShopify.objects.filter(webhook_id=webhook_id).exclude(statut=EvenementShopify.Statut.ERREUR).exists():
        return
    action, traitement = TRAITEMENTS.get(sujet, (sujet, None))
    if traitement is None:
        journaliser(EvenementShopify.Sens.RECEPTION, action, EvenementShopify.Statut.IGNORE, "Notification non gérée.", webhook_id)
        return
    try:
        message, statut = traitement(donnees)
    except Exception as e:  # noqa: BLE001 — une notification mal formée ne doit jamais faire planter le site
        journal.exception("Notification Shopify %s", sujet)
        message, statut = f"Erreur de traitement : {e}", EvenementShopify.Statut.ERREUR
    journaliser(EvenementShopify.Sens.RECEPTION, action, statut, message, webhook_id)
    if statut == EvenementShopify.Statut.ERREUR:
        # Une commande en ligne que l'outil n'a pas pu enregistrer (article à 0, SKU inconnu…) :
        # à régler sans attendre, la cliente a payé.
        mail_admins(f"Shopify : {action.lower()} à vérifier", message + "\n\nDétail : Administration → Shopify.",
                    fail_silently=True)


# --- Abonnement aux notifications --------------------------------------------------------------------

Q_ABONNEMENTS = """query Abonnements { webhookSubscriptions(first: 50) { nodes { id topic uri } } }"""
M_ABONNER = """mutation Abonner($topic: WebhookSubscriptionTopic!, $uri: String!) {
  webhookSubscriptionCreate(topic: $topic, webhookSubscription: {uri: $uri, format: JSON}) {
    webhookSubscription { id } userErrors { field message }
  }
}"""
SUJETS = {"orders/create": "ORDERS_CREATE", "orders/cancelled": "ORDERS_CANCELLED", "refunds/create": "REFUNDS_CREATE"}


def abonner_notifications(adresse, client=None):
    """Demande à Shopify de prévenir l'outil (à l'adresse donnée) des commandes, annulations et
    remboursements. Renvoie le nombre d'abonnements créés (ceux déjà en place sont gardés)."""
    client = client or ClientShopify()
    existants = {(n["topic"], n.get("uri")) for n in client.graphql(Q_ABONNEMENTS)["webhookSubscriptions"]["nodes"]}
    crees = 0
    for topic in SUJETS.values():
        if (topic, adresse) in existants:
            continue
        _verifier_erreurs(client.graphql(M_ABONNER, {"topic": topic, "uri": adresse})["webhookSubscriptionCreate"],
                          f"Abonnement {topic}")
        crees += 1
    journaliser(EvenementShopify.Sens.ENVOI, "Abonnement aux notifications", EvenementShopify.Statut.OK,
                f"{crees} abonnement(s) créé(s) vers {adresse}")
    return crees
