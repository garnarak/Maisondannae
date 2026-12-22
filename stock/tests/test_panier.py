from decimal import Decimal

from django.test import Client, TestCase
from django.urls import reverse

from stock import services
from stock.models import CorrectionPaiement, Modele, Panier, Reference, User, Vente


class PanierTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_user("garnik", password="x", role=User.Role.ADMIN)
        cls.lea = User.objects.create_user("lea", password="x")
        creer = lambda nom, prix, q: Reference.objects.create(designation=nom, cout_achat=Decimal("31.17"), prix_vente=Decimal(prix), quantite=q)
        cls.robe, cls.pull = creer("Robe lin", "50.00", 3), creer("Pull rose", "30.00", 1)

    def setUp(self):
        self.client.force_login(self.lea)

    def ajouter(self, ref, quantite=1, remise=0):
        return self.client.post(reverse("panier_ajouter", args=[ref.pk]), {"quantite": quantite, "remise_pct": remise})

    def scanner(self, code):
        return self.client.post(reverse("panier_code"), {"code": code})

    def payer(self, paiement="cb", **donnees):
        c = self.client.get(reverse("panier_paiement")).context
        return self.client.post(reverse("panier_paiement"),
                                {"paiement": paiement, "jeton": c["jeton"], "total": str(c["total"]), **donnees}, follow=True)

    def stocks(self):
        return [Reference.objects.get(pk=r.pk).quantite for r in (self.robe, self.pull)]

    def test_scans_puis_un_seul_paiement(self):
        self.scanner(self.robe.sku), self.scanner(self.robe.sku), self.scanner(self.pull.sku)
        r = self.client.get(reverse("panier"))
        self.assertEqual((r.context["pieces"], r.context["total"]), (3, Decimal("130.00")))
        self.assertNotContains(r, "31,17")
        self.assertEqual(self.stocks(), [3, 1])  # rien ne bouge avant la validation
        self.assertContains(self.payer(), "130,00")
        self.assertEqual(self.stocks(), [1, 0])
        self.assertEqual(Vente.objects.filter(panier=Panier.objects.get(), vendeur=self.lea, paiement="cb").count(), 2)
        self.assertFalse(self.client.get(reverse("panier")).context["lignes"])
        self.assertEqual(self.client.get(reverse("ventes")).context["jour"]["nb"], 1)

    def test_paiement_mixte_reparti_et_caisse_juste(self):
        self.ajouter(self.robe), self.ajouter(self.pull)
        avant = services.especes_en_caisse()
        self.payer("mixte", montant_especes="60")
        self.assertEqual([(v.paiement, v.montant_especes, v.montant_cb) for v in Vente.objects.order_by("pk")],
                         [("especes", 50, 0), ("mixte", 10, 20)])
        self.assertEqual(services.especes_en_caisse(), avant + 60)

    def test_mixte_invalide_garde_le_panier(self):
        self.ajouter(self.robe)
        self.assertContains(self.payer("mixte", montant_especes="80"), "doit être compris")
        self.assertEqual((Vente.objects.count(), Panier.objects.count(), self.stocks()), (0, 0, [3, 1]))
        self.payer()
        self.assertEqual(Vente.objects.count(), 1)

    def test_stock_limite_a_l_ajout(self):
        r = self.ajouter(self.pull, 2)
        self.scanner(self.pull.sku)
        r = self.client.get(reverse("panier"))
        self.assertEqual(r.context["pieces"], 1)
        self.assertContains(r, "seulement 1 en stock")

    def test_article_vendu_entre_temps_rien_n_est_enregistre(self):
        self.ajouter(self.robe), self.ajouter(self.pull)
        c = self.client.get(reverse("panier_paiement")).context
        with self.assertRaises(services.StockInsuffisant):
            services.encaisser_panier([(self.robe.pk, 1, 0), (self.pull.pk, 2, 0)], self.lea, "cb", None, Decimal("110"), "z")
        self.assertEqual((Vente.objects.count(), Panier.objects.count()), (0, 0))
        Reference.objects.filter(pk=self.pull.pk).update(quantite=0)
        self.client.post(reverse("panier_paiement"), {"paiement": "cb", "jeton": c["jeton"], "total": "80.00"})
        self.assertEqual((Vente.objects.count(), self.stocks()), (0, [3, 0]))
        self.assertContains(self.client.get(reverse("panier")), "Plus en stock")

    def test_prix_change_ou_double_envoi(self):
        self.ajouter(self.robe)
        c = self.client.get(reverse("panier_paiement")).context
        envoi = {"paiement": "cb", "jeton": c["jeton"], "total": "50.00"}
        m = Modele.objects.get(pk=self.robe.modele_id)
        m.prix_vente = Decimal("55")
        m.save()
        r = self.client.post(reverse("panier_paiement"), envoi, follow=True)
        self.assertContains(r, "Le total a changé")
        self.assertEqual(Vente.objects.count(), 0)
        self.payer()
        self.client.post(reverse("panier_paiement"), envoi)
        with self.assertRaises(services.PanierDejaEnregistre):
            services.encaisser_panier([(self.robe.pk, 1, 0)], self.lea, "cb", None, Decimal("55"), c["jeton"])
        self.assertEqual(Vente.objects.count(), 1)

    def test_soldes_quantite_retrait(self):
        self.ajouter(self.robe, 2, 20), self.ajouter(self.pull)
        self.assertEqual(self.client.get(reverse("panier")).context["total"], Decimal("110.00"))
        self.client.post(reverse("panier_solde"), {"remise_pct": 50})
        self.assertEqual(self.client.get(reverse("panier")).context["total"], Decimal("65.00"))
        self.client.post(reverse("panier_ligne", args=[self.robe.pk]), {"quantite": 1, "remise_pct": 0})
        self.client.post(reverse("panier_ligne", args=[self.pull.pk]), {"retirer": 1})
        self.assertEqual(self.client.get(reverse("panier")).context["total"], Decimal("50.00"))
        self.client.post(reverse("panier_vider"))
        self.assertEqual(self.client.get(reverse("panier")).context["pieces"], 0)

    def test_panier_propre_a_chaque_appareil_et_connexion_requise(self):
        self.ajouter(self.robe)
        autre = Client()
        self.assertEqual(autre.get(reverse("panier")).status_code, 302)
        autre.force_login(self.lea)
        self.assertEqual(autre.get(reverse("panier")).context["pieces"], 0)

    def test_nom_ou_code_inconnu_mene_au_scanner(self):
        self.assertIn(reverse("scanner") + "?q=robe", self.scanner("robe").url)

    def test_correction_et_annulation(self):
        self.ajouter(self.robe), self.ajouter(self.pull)
        self.payer()
        self.client.force_login(self.admin)
        robe, pull = Vente.objects.order_by("pk")
        url = reverse("corriger_paiement", args=[pull.pk])
        self.assertContains(self.client.get(url), "80,00")
        self.client.post(url, {"paiement": "especes"})
        self.assertEqual(sum(v.montant_especes for v in Vente.objects.all()), 80)
        self.assertEqual(CorrectionPaiement.objects.count(), 2)
        self.client.post(reverse("annuler_vente", args=[pull.pk]))
        self.assertEqual((Vente.objects.get(), self.stocks()), (robe, [2, 1]))
