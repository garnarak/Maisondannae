"""Page « Shopify » de l'administration et adresse de réception des notifications Shopify."""

import json

from django.conf import settings
from django.contrib import admin, messages
from django.http import HttpResponse, HttpResponseBadRequest
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from . import shopify
from .admin_excel import reserve_aux_administrateurs
from .models import CommandeShopify, EvenementShopify, Reference


@reserve_aux_administrateurs
def accueil(request):
    variantes = Reference.objects.all()
    return render(request, "admin/shopify/accueil.html", {
        **admin.site.each_context(request),
        "title": "Shopify",
        "actif": shopify.ClientShopify.actif(),
        "boutique": settings.SHOPIFY_SHOP,
        "signature": bool(settings.SHOPIFY_WEBHOOK_SECRET),
        "adresse_notifications": request.build_absolute_uri(reverse("shopify_notifications")),
        "nb_variantes": variantes.count(),
        "nb_liees": variantes.exclude(shopify_inventory_item_id="").count(),
        "nb_a_synchroniser": variantes.filter(shopify_a_synchroniser=True).count(),
        "nb_commandes": CommandeShopify.objects.count(),
        "evenements": EvenementShopify.objects.all()[:50],
        "dernier_controle": EvenementShopify.objects.filter(action=shopify.ACTION_CONTROLE)
                                                .exclude(statut=EvenementShopify.Statut.IGNORE).first(),
        "controle_quotidien": settings.SHOPIFY_CONTROLE_QUOTIDIEN,
    })


ACTIONS = {
    "tester": "Tester la connexion",
    "resynchroniser": "Tout renvoyer à Shopify",
    "controler": shopify.ACTION_CONTROLE,
    "abonner": "Recevoir les commandes",
}


@require_POST
@reserve_aux_administrateurs
def action(request, nom):
    if not shopify.ClientShopify.actif():
        messages.error(request, "Le couplage Shopify n'est pas configuré (voir les étapes ci-dessous).")
        return redirect("shopify_accueil")
    try:
        if nom == "tester":
            boutique, emplacements = shopify.tester_connexion()
            messages.success(request, f"Connexion réussie à « {boutique} ». Emplacement(s) de stock : {', '.join(emplacements) or 'aucun'}.")
        elif nom == "resynchroniser":
            if shopify.lancer_en_arriere_plan(shopify.resynchroniser_tout):
                messages.success(request, "Renvoi du stock et des prix en cours (une à deux minutes) : rechargez la page "
                                          "pour suivre le détail dans le journal ci-dessous.")
            else:
                messages.success(request, "Stock et prix renvoyés à Shopify. Le détail est dans le journal ci-dessous.")
        elif nom == "controler":
            if shopify.lancer_en_arriere_plan(lambda: shopify.controler_ecarts(), shopify.ACTION_CONTROLE):
                messages.success(request, "Contrôle en cours (une à deux minutes) : rechargez la page pour voir le résultat.")
            else:
                messages.success(request, "Contrôle terminé : le résultat est ci-dessous.")
        elif nom == "abonner":
            n = shopify.abonner_notifications(request.build_absolute_uri(reverse("shopify_notifications")))
            messages.success(request, f"Shopify préviendra désormais l'outil des commandes ({n} abonnement(s) ajouté(s)).")
        else:
            return HttpResponseBadRequest()
    except shopify.ErreurShopify as e:
        shopify.journaliser(EvenementShopify.Sens.ENVOI, ACTIONS.get(nom, nom), EvenementShopify.Statut.ERREUR, str(e))
        messages.error(request, str(e))
    return redirect("shopify_accueil")


@reserve_aux_administrateurs
def creer(request):
    """« Créer les produits manquants » en deux temps : un aperçu d'abord (rien n'est créé), où les
    modèles qui ressemblent à un produit déjà sur le site sont décochés ; puis la création des
    seuls modèles cochés."""
    if not shopify.ClientShopify.actif():
        messages.error(request, "Le couplage Shopify n'est pas configuré (voir les étapes ci-dessous).")
        return redirect("shopify_accueil")
    if request.method == "POST":
        ids = [i for i in request.POST.getlist("modeles") if i.isdigit()]
        if not ids:
            messages.warning(request, "Aucun modèle coché : rien n'a été créé.")
            return redirect("shopify_accueil")
        try:
            n, incomplets = shopify.creer_produits_manquants(modele_ids=ids)
        except shopify.ErreurShopify as e:
            shopify.journaliser(EvenementShopify.Sens.ENVOI, "Création de produit", EvenementShopify.Statut.ERREUR, str(e))
            messages.error(request, str(e))
            return redirect("shopify_accueil")
        messages.success(request, f"{n} produit(s) créé(s) dans Shopify, en brouillon : ajoutez photos et description, "
                                  "puis publiez-les depuis Shopify." if n else "Aucun produit créé.")
        return redirect("shopify_accueil")
    try:
        apercu = shopify.preparer_creation()
    except shopify.ErreurShopify as e:
        messages.error(request, str(e))
        return redirect("shopify_accueil")
    return render(request, "admin/shopify/creer.html", {
        **admin.site.each_context(request), "title": "Créer les produits manquants", **apercu,
    })


@csrf_exempt
@require_POST
def notifications(request):
    """Adresse appelée par Shopify. Seules les notifications signées avec le secret de
    l'application sont acceptées."""
    corps = request.body
    if not shopify.signature_valide(corps, request.headers.get("X-Shopify-Hmac-Sha256", "")):
        return HttpResponse("Signature invalide", status=401)
    try:
        donnees = json.loads(corps)
    except ValueError:
        return HttpResponseBadRequest()
    shopify.recevoir_notification(
        request.headers.get("X-Shopify-Topic", ""), request.headers.get("X-Shopify-Webhook-Id", ""), donnees,
    )
    return HttpResponse("OK")
