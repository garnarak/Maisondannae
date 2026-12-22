"""Contrôle des écarts entre l'outil et Shopify, pour une tâche planifiée (Render Cron Job, par
exemple `python manage.py controler_shopify` chaque nuit). Sans tâche planifiée, l'outil le lance
de lui-même à la première page vue de la journée."""

from django.core.management.base import BaseCommand, CommandError

from stock import shopify


class Command(BaseCommand):
    help = "Compare le stock du site Shopify à celui de l'outil, corrige les quantités et signale le reste."

    def handle(self, *args, **options):
        if not shopify.ClientShopify.actif():
            raise CommandError("Couplage Shopify non configuré.")
        corrections, alertes = shopify.controler_ecarts()
        self.stdout.write(f"{len(corrections)} quantité(s) corrigée(s), {len(alertes)} point(s) à régler.")
        for ligne in corrections + alertes:
            self.stdout.write(f"- {ligne}")
