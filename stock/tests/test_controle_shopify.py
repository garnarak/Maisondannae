from decimal import Decimal
from unittest import mock

from django.core import mail
from django.test import SimpleTestCase, override_settings
from django.urls import reverse

from stock import services, shopify
from stock.models import EvenementShopify, Reference

from .test_shopify import CONFIG, BaseShopify

ADMINS = [("Garnik", "garnik@example.com")]


def nouveau_modele(nom, pieces=1, couleur=None, admin=None):
    modele = services.creer_modele(nom, None, Decimal("8"), Decimal("25"), ["TU"], [couleur] if couleur else [])
    variante = modele.variantes.get()
    services.entree_en_stock({variante.pk: pieces}, admin)
    shopify._en_attente.__dict__.clear()
    return modele, variante


@override_settings(**CONFIG)
class ControleDesEcarts(BaseShopify):
    def test_remet_sur_le_site_la_quantite_de_l_outil(self):
        self.boutique.variantes[self.s.sku]["quantite"] = 5  # changé à la main dans Shopify
        self.boutique.variantes[self.m.sku]["quantite"] = 2
        corrections, alertes = shopify.controler_ecarts()
        self.assertEqual(self.stock_shopify(self.s), 3)
        self.assertEqual(len(corrections), 1)
        self.assertIn("5 sur le site, remis à 3", corrections[0])
        self.assertEqual(alertes, [])
        self.s.refresh_from_db()
        self.assertTrue(self.s.shopify_inventory_item_id)  # lien appris au passage
        evenement = EvenementShopify.objects.get(action=shopify.ACTION_CONTROLE)
        self.assertEqual(evenement.statut, EvenementShopify.Statut.OK)

    def test_rien_a_signaler(self):
        self.boutique.variantes[self.s.sku]["quantite"] = 3
        self.boutique.variantes[self.m.sku]["quantite"] = 2
        with self.settings(ADMINS=ADMINS):
            self.assertEqual(shopify.controler_ecarts(), ([], []))
        self.assertNotIn("StockAJour", self.boutique.noms())
        self.assertIn("Aucun écart", EvenementShopify.objects.get(action=shopify.ACTION_CONTROLE).message)
        self.assertEqual(len(mail.outbox), 0)

    @override_settings(SHOPIFY_DELAI_CONFIRMATION=1)
    def test_une_commande_en_cours_n_est_pas_prise_pour_un_ecart(self):
        # Une cliente vient de commander sur le site : Shopify est déjà à 2, la notification
        # n'est pas encore arrivée dans l'outil (3). Elle arrive pendant le délai de confirmation.
        self.boutique.variantes[self.s.sku]["quantite"] = 2
        self.boutique.variantes[self.m.sku]["quantite"] = 2
        notification = lambda _: Reference.objects.filter(pk=self.s.pk).update(quantite=2)  # noqa: E731
        with mock.patch("stock.shopify.time.sleep", side_effect=notification) as attente:
            corrections, _ = shopify.controler_ecarts()
        attente.assert_called_once_with(1)
        self.assertEqual(corrections, [])
        self.assertEqual(self.stock_shopify(self.s), 2)
        self.assertNotIn("StockAJour", self.boutique.noms())

    @override_settings(SHOPIFY_DELAI_CONFIRMATION=1)
    def test_un_ecart_qui_dure_est_corrige_apres_confirmation(self):
        self.boutique.variantes[self.s.sku]["quantite"] = 1
        self.boutique.variantes[self.m.sku]["quantite"] = 2
        with mock.patch("stock.shopify.time.sleep"):
            corrections, _ = shopify.controler_ecarts()
        self.assertEqual(len(corrections), 1)
        self.assertEqual(self.stock_shopify(self.s), 3)

    def test_signale_ce_qu_il_ne_peut_pas_corriger_seul(self):
        self.boutique.variantes[self.s.sku]["quantite"] = 3
        self.boutique.variantes[self.m.sku]["quantite"] = 2
        self.boutique.ajouter_sans_sku("Doré", "gid://shopify/Product/7", "Petit porte-monnaie léopard")
        self.boutique.ajouter("MA0284-TU-NOIR-1", "gid://shopify/Product/8", titre="Ceinture")
        self.boutique.ajouter("BROUILLON-1", "gid://shopify/Product/9", statut="DRAFT", titre="Brouillon")
        _, absente = nouveau_modele("Blouse fleurie", 2, self.noir, self.admin)
        _, non_suivie = nouveau_modele("Gilet", 1, self.noir, self.admin)
        self.boutique.ajouter(non_suivie.sku, "gid://shopify/Product/10", titre="Gilet", suivi=False)
        with self.settings(ADMINS=ADMINS):
            _, alertes = shopify.controler_ecarts()
        texte = "\n".join(alertes)
        self.assertIn("Petit porte-monnaie léopard - Doré » est en ligne sans SKU", texte)
        self.assertIn("SKU MA0284-TU-NOIR-1, inconnu de l'outil", texte)
        self.assertNotIn("BROUILLON-1", texte)  # pas en ligne : aucune commande possible
        self.assertIn(f"Blouse fleurie", texte)
        self.assertIn("absent du site", texte)
        self.assertIn("suivi du stock est désactivé", texte)
        self.assertEqual(len(alertes), 4)
        evenement = EvenementShopify.objects.get(action=shopify.ACTION_CONTROLE)
        self.assertEqual(evenement.statut, EvenementShopify.Statut.ERREUR)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("4 point(s) à régler", mail.outbox[0].subject)
        self.assertIn("Petit porte-monnaie léopard", mail.outbox[0].body)

    def test_sku_en_double_sur_le_site(self):
        self.boutique.variantes[self.m.sku]["quantite"] = 2
        self.boutique.ajouter(self.s.sku.lower(), "gid://shopify/Product/2", titre="Doublon")
        _, alertes = shopify.controler_ecarts()
        self.assertEqual(len(alertes), 1)
        self.assertIn(f"Le SKU {self.s.sku}", alertes[0])
        self.assertNotIn("StockAJour", self.boutique.noms())  # pas de correction au hasard

    def test_lien_vers_un_produit_supprime_oublie(self):
        self.boutique.variantes[self.m.sku]["quantite"] = 2
        self.boutique.variantes[self.s.sku]["quantite"] = 3
        shopify.controler_ecarts()
        del self.boutique.variantes[self.s.sku]  # produit supprimé dans Shopify
        _, alertes = shopify.controler_ecarts()
        self.s.refresh_from_db()
        self.assertEqual(self.s.shopify_inventory_item_id, "")
        self.assertIn("absent du site", alertes[0])


@override_settings(**CONFIG)
class ControleQuotidien(BaseShopify):
    def test_une_seule_fois_par_jour_a_la_premiere_page_vue(self):
        self.client.force_login(self.admin)
        with self.settings(SHOPIFY_CONTROLE_QUOTIDIEN=True):
            self.client.get(reverse("shopify_accueil"))
            self.client.get(reverse("shopify_accueil"))
        self.assertEqual(self.boutique.noms().count("Catalogue"), 1)
        self.assertTrue(EvenementShopify.objects.filter(action=shopify.ACTION_CONTROLE).exists())

    def test_pas_pour_un_visiteur_non_connecte_ni_si_desactive(self):
        with self.settings(SHOPIFY_CONTROLE_QUOTIDIEN=True):
            self.client.get(reverse("login"))
        self.client.force_login(self.admin)
        self.client.get(reverse("shopify_accueil"))  # CONFIG : contrôle quotidien désactivé
        self.assertNotIn("Catalogue", self.boutique.noms())

    def test_une_panne_de_shopify_n_empeche_pas_d_afficher_la_page(self):
        self.client.force_login(self.admin)
        self.boutique.panne = True
        with self.settings(SHOPIFY_CONTROLE_QUOTIDIEN=True):
            self.assertEqual(self.client.get(reverse("shopify_accueil")).status_code, 200)

    def test_bouton_controler_maintenant(self):
        self.boutique.variantes[self.s.sku]["quantite"] = 9
        self.client.force_login(self.admin)
        r = self.client.post(reverse("shopify_action", args=["controler"]), follow=True)
        self.assertContains(r, "Contrôle terminé")
        self.assertContains(r, "remis à 3 comme dans l&#x27;outil")
        self.assertEqual(self.stock_shopify(self.s), 3)


class NomsProches(SimpleTestCase):
    def test_meme_article_sous_un_autre_nom(self):
        for nom, titre in [("Pantalon Velour", "Pantalon en velours"), ("Echarpe", "Écharpe imprimée"),
                           ("Leopard cuir petit", "Petit porte-monnaie léopard"), ("Pochette", "Pochette à message humoristique"),
                           ("Sans manche à lacet", "Veste sans manches gaufrée à liens"), ("Ceinture", "Ceinture")]:
            self.assertTrue(shopify.noms_proches(nom, titre), (nom, titre))

    def test_articles_differents(self):
        for nom, titre in [("Pantalon à carreaux", "Pantalon à rayures"), ("Robe portefeuille", "Jupe portefeuille cuir noir"),
                           ("Blouse fleurie", "Chemise col V bordures en dentelle"), ("Pull", "")]:
            self.assertFalse(shopify.noms_proches(nom, titre), (nom, titre))


@override_settings(**CONFIG)
class CreationAvecApercu(BaseShopify):
    def setUp(self):
        super().setUp()
        self.velour, _ = nouveau_modele("Pantalon Velour", 1, self.noir, self.admin)
        self.blouse, _ = nouveau_modele("Blouse fleurie", 2, self.noir, self.admin)
        self.boutique.ajouter("MA0186-TU-CAMEL", "gid://shopify/Product/5", titre="Pantalon en velours")
        self.client.force_login(self.admin)

    def test_l_apercu_ne_cree_rien_et_decoche_les_noms_proches(self):
        r = self.client.get(reverse("shopify_creer"))
        self.assertNotIn("CreerProduit", self.boutique.noms())
        self.assertContains(r, f'value="{self.blouse.pk}" id="m{self.blouse.pk}" checked')
        self.assertContains(r, f'value="{self.velour.pk}" id="m{self.velour.pk}" >')
        self.assertContains(r, "Oui : Pantalon en velours (en ligne)")
        self.assertContains(r, "avec le SKU MA0186-TU-CAMEL, inconnu de l&#x27;outil")

    def test_seuls_les_modeles_coches_sont_crees(self):
        r = self.client.post(reverse("shopify_creer"), {"modeles": [str(self.blouse.pk)]}, follow=True)
        self.assertContains(r, "1 produit(s) créé(s)")
        self.assertEqual(self.boutique.noms().count("CreerProduit"), 1)
        self.velour.refresh_from_db()
        self.blouse.refresh_from_db()
        self.assertEqual(self.velour.shopify_product_id, "")
        self.assertTrue(self.blouse.shopify_product_id)

    def test_rien_de_coche(self):
        r = self.client.post(reverse("shopify_creer"), {}, follow=True)
        self.assertContains(r, "rien n&#x27;a été créé")
        self.assertNotIn("CreerProduit", self.boutique.noms())


@override_settings(**CONFIG, ADMINS=ADMINS)
class AlerteCommandeRefusee(BaseShopify):
    def test_e_mail_quand_une_commande_en_ligne_ne_peut_pas_etre_enregistree(self):
        shopify.recevoir_notification("orders/create", "w-1", {
            "id": 77, "name": "#1003", "created_at": "2026-12-19T10:04:30Z",
            "line_items": [{"id": 1, "sku": "MA0186-TU-CAMEL", "title": "Pantalon en velours", "quantity": 1, "price": "39.00"}],
        })
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("commande à vérifier", mail.outbox[0].subject)
        self.assertIn("MA0186-TU-CAMEL", mail.outbox[0].body)

    def test_pas_d_e_mail_pour_une_commande_enregistree(self):
        shopify.recevoir_notification("orders/create", "w-2", {
            "id": 78, "name": "#1005", "created_at": "2026-12-19T10:04:30Z",
            "line_items": [{"id": 2, "sku": self.s.sku, "title": "Robe", "quantity": 1, "price": "60.00"}],
        })
        self.assertEqual(len(mail.outbox), 0)
