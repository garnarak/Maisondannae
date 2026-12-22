"""Déclenchement du contrôle quotidien des écarts avec Shopify."""

import logging

from . import shopify

journal = logging.getLogger(__name__)


class ControleShopifyQuotidien:
    """À la première page vue de la journée par un compte connecté, lance en tâche de fond le
    contrôle des écarts entre l'outil et Shopify. La page n'attend pas : le résultat arrive dans
    Administration → Shopify (et par e-mail aux administrateurs s'il y a quelque chose à régler)."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        reponse = self.get_response(request)
        utilisateur = getattr(request, "user", None)
        if request.method == "GET" and utilisateur is not None and utilisateur.is_authenticated:
            try:
                shopify.controle_quotidien_si_du()
            except Exception:  # noqa: BLE001 — le contrôle ne doit jamais empêcher d'afficher une page
                journal.exception("Lancement du contrôle Shopify")
        return reponse
