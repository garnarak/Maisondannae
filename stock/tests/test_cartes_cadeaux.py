import datetime
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from stock import services
from stock.models import CarteCadeau, MouvementCarte, Reference, User, Vente


class CartesCadeauxTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_user("garnik", password="x", role=User.Role.ADMIN)
        cls.lea = User.objects.create_user("lea", password="x")
        creer = lambda nom, prix, q: Reference.objects.create(
            designation=nom, cout_achat=Decimal("20.00"), prix_vente=Decimal(prix), quantite=q)
        cls.robe, cls.pull = creer("Robe lin", "50.00", 3), creer("Pull rose", "30.00", 2)

    def setUp(self):
        self.client.force_login(self.lea)

    # --- outils -------------------------------------------------------------------------------
    def vendre_carte(self, montant, paiement="especes", **donnees):
        return self.client.post(reverse("cartes_cadeaux"), {"montant": montant, "paiement": paiement, **donnees},
                                follow=True)

    def carte(self, montant="50", paiement="especes"):
        return services.vendre_carte(Decimal(montant), self.lea, paiement)

    def remplir_panier(self, *refs):
        for ref in refs:
            self.client.post(reverse("panier_ajouter", args=[ref.pk]), {"quantite": 1, "remise_pct": 0})

    def payer_panier(self, carte=None, paiement="cb", **donnees):
        url = reverse("panier_paiement")
        c = self.client.get(url).context
        base = {"jeton": c["jeton"], "total": str(c["total"])}
        if carte:
            r = self.client.post(url, {**base, "carte": carte, "action": "carte"})
            if not r.context["carte"]:
                return r
            base.update(carte=r.context["carte"].numero, montant_carte=str(r.context["montant_carte"]))
        return self.client.post(url, {**base, "paiement": paiement, **donnees}, follow=True)

    def solde(self, carte):
        return CarteCadeau.objects.get(pk=carte.pk).solde

    # --- vente d'une carte ------------------------------------------------------------------------
    def test_vente_d_une_carte_numero_date_et_caisse(self):
        avant = services.especes_en_caisse()
        r = self.vendre_carte("40")
        carte = CarteCadeau.objects.get()
        self.assertEqual((carte.numero, carte.solde, carte.vendeur), ("CC-0001", Decimal("40"), self.lea))
        self.assertEqual(carte.valable_jusqu_au, services._ajouter_mois(timezone.localdate(), 12))
        self.assertContains(r, "CC-0001")
        self.assertContains(r, f"{carte.valable_jusqu_au:%d/%m/%Y}")
        self.assertEqual(services.especes_en_caisse(), avant + 40)
        # Ce n'est pas une vente d'article : ni chiffre d'affaires, ni marge.
        self.assertEqual(Vente.objects.count(), 0)
        self.vendre_carte("25", "mixte", montant_especes="5")
        deuxieme = CarteCadeau.objects.get(numero="CC-0002")
        self.assertEqual((deuxieme.montant_especes, deuxieme.montant_cb), (Decimal("5"), Decimal("20")))
        self.assertEqual(services.especes_en_caisse(), avant + 45)

    def test_montant_ou_paiement_invalide(self):
        self.assertContains(self.vendre_carte("0"), "Indiquez le montant")
        self.assertContains(self.vendre_carte("30", "mixte", montant_especes="30"), "doit être compris")
        self.assertContains(self.vendre_carte("30", "carte"), "se paie en espèces")
        self.assertFalse(CarteCadeau.objects.exists())

    def test_date_de_fin_un_an_plus_tard(self):
        self.assertEqual(services._ajouter_mois(datetime.date(2026, 12, 24), 12), datetime.date(2027, 12, 24))
        self.assertEqual(services._ajouter_mois(datetime.date(2028, 2, 29), 12), datetime.date(2029, 2, 28))

    def test_retrouver_une_carte_par_son_numero(self):
        carte = self.carte()
        for saisie in ("CC-0001", "cc 1", "1"):
            self.assertRedirects(self.client.get(reverse("cartes_cadeaux"), {"q": saisie}),
                                 reverse("carte_cadeau", args=[carte.pk]))
        self.assertContains(self.client.get(reverse("cartes_cadeaux"), {"q": "CC-0009"}, follow=True), "Aucune carte")
        r = self.client.get(reverse("cartes_cadeaux"))
        self.assertEqual(r.context["total_en_cours"], Decimal("50"))

    # --- paiement avec une carte -----------------------------------------------------------------
    def test_carte_puis_cb_pour_le_reste(self):
        carte = self.carte("60")
        self.remplir_panier(self.robe, self.pull)  # 80 €
        r = self.payer_panier("CC-0001", "cb")
        self.assertContains(r, "Carte cadeau CC-0001 (60,00 €) + carte bancaire")
        self.assertEqual(self.solde(carte), 0)
        robe, pull = Vente.objects.order_by("pk")
        self.assertEqual((robe.paiement, robe.montant_carte, robe.montant_cb), ("carte", 50, 0))
        self.assertEqual((pull.paiement, pull.montant_carte, pull.montant_cb), ("cb", 10, 20))
        self.assertEqual(pull.libelle_paiement, "Carte cadeau + CB")
        # Le chiffre d'affaires est compté maintenant, à l'achat des articles.
        self.assertEqual(sum(v.chiffre_affaires for v in Vente.objects.all()), 80)
        self.assertEqual(MouvementCarte.objects.get().montant, 60)

    def test_carte_et_especes_pour_le_reste(self):
        self.carte("50")
        self.remplir_panier(self.robe, self.pull)
        avant = services.especes_en_caisse()
        self.payer_panier("CC-0001", "especes")
        self.assertEqual(services.especes_en_caisse(), avant + 30)

    def test_carte_qui_couvre_tout_garde_le_reste(self):
        carte = self.carte("100")
        self.remplir_panier(self.robe, self.pull)
        url = reverse("panier_paiement")
        c = self.client.get(url).context
        r = self.client.post(url, {"jeton": c["jeton"], "total": str(c["total"]), "carte": "cc1", "action": "carte"})
        self.assertEqual((r.context["montant_carte"], r.context["reste"]), (80, 0))
        self.assertContains(r, "Valider : payé par carte cadeau")
        self.assertNotContains(r, "Espèces ·")
        r = self.payer_panier("CC-0001", "carte")
        self.assertContains(r, "Il reste 20,00 € sur la carte cadeau CC-0001")
        self.assertEqual(self.solde(carte), 20)
        self.assertEqual(set(Vente.objects.values_list("paiement", flat=True)), {"carte"})
        # Deuxième achat avec le reste : la carte est vidée, la cliente paie le complément.
        self.remplir_panier(self.pull)
        self.assertContains(self.payer_panier("CC-0001", "cb"), "entièrement utilisée")
        self.assertEqual(self.solde(carte), 0)

    def test_carte_seule_refusee_si_elle_ne_couvre_pas_tout(self):
        self.carte("20")
        self.remplir_panier(self.pull)
        r = self.payer_panier("CC-0001", "carte")
        self.assertContains(r, "il reste 10")
        self.assertEqual((Vente.objects.count(), self.solde(CarteCadeau.objects.get())), (0, 20))

    def test_cartes_refusees(self):
        self.remplir_panier(self.pull)
        self.assertContains(self.payer_panier("CC-0042"), "Aucune carte cadeau n° CC-0042")
        expiree = self.carte()
        CarteCadeau.objects.filter(pk=expiree.pk).update(valable_jusqu_au=timezone.localdate() - datetime.timedelta(days=1))
        self.assertContains(self.payer_panier("CC-0001"), "a expiré")
        vide = self.carte()
        CarteCadeau.objects.filter(pk=vide.pk).update(solde=0)
        self.assertContains(self.payer_panier("CC-0002"), "déjà été entièrement utilisée")
        annulee = self.carte()
        services.annuler_carte(annulee.pk, self.admin)
        self.assertContains(self.payer_panier("CC-0003"), "a été annulée")
        self.assertEqual(Vente.objects.count(), 0)

    def test_montant_superieur_au_solde_refuse(self):
        carte = self.carte("20")
        self.remplir_panier(self.pull)
        c = self.client.get(reverse("panier_paiement")).context
        r = self.client.post(reverse("panier_paiement"), {"jeton": c["jeton"], "total": str(c["total"]), "carte": "CC-0001",
                                                          "montant_carte": "30", "paiement": "carte"})
        self.assertContains(r, "doit être compris entre 0 et 20")
        self.assertEqual((Vente.objects.count(), self.solde(carte)), (0, 20))

    def test_vente_a_l_unite_avec_une_carte(self):
        carte = self.carte("30")
        url = reverse("paiement", args=[self.robe.pk])
        champs = {"quantite": 1, "remise_pct": 0, "retour": "stock_list"}
        r = self.client.post(url, {**champs, "carte": "CC-0001", "action": "carte"})
        self.assertEqual(r.context["reste"], 20)
        r = self.client.post(url, {**champs, "carte": "CC-0001", "montant_carte": "30", "paiement": "mixte",
                                   "montant_especes": "5"}, follow=True)
        self.assertContains(r, "Carte cadeau CC-0001 (30,00 €) + espèces + cb")
        vente = Vente.objects.get()
        self.assertEqual((vente.montant_carte, vente.montant_especes, vente.montant_cb), (30, 5, 15))
        self.assertEqual(self.solde(carte), 0)

    # --- annulations, retours, corrections ---------------------------------------------------------
    def test_vente_annulee_rend_le_montant_a_la_carte(self):
        carte = self.carte("60")
        self.remplir_panier(self.robe, self.pull)
        self.payer_panier("CC-0001", "cb")
        services.annuler_vente(Vente.objects.get(reference=self.pull).pk)
        self.assertEqual(self.solde(carte), 10)
        self.assertEqual(MouvementCarte.objects.last().montant, -10)
        self.assertContains(self.client.get(reverse("carte_cadeau", args=[carte.pk])), "+10,00")

    def test_article_rendu_rembourse_d_abord_la_carte(self):
        carte = self.carte("60")
        vente = services.enregistrer_vente(self.robe.pk, 2, self.lea, paiement="cb", carte="CC-0001",
                                           montant_carte=Decimal("60"))
        self.assertEqual((vente.montant_carte, vente.montant_cb), (60, 40))
        services.retour_partiel(vente.pk, 1)
        vente.refresh_from_db()
        self.assertEqual((vente.montant_carte, vente.montant_cb, self.solde(carte)), (50, 0, 10))

    def test_correction_du_paiement_hors_carte(self):
        self.carte("60")
        self.remplir_panier(self.robe, self.pull)
        self.payer_panier("CC-0001", "cb")
        robe, pull = Vente.objects.order_by("pk")
        # Tout le panier : seule la part hors carte (20 € de CB) devient des espèces.
        services.corriger_paiement(robe.pk, "especes", None, self.admin)
        robe.refresh_from_db(), pull.refresh_from_db()
        self.assertEqual((robe.paiement, robe.montant_carte), ("carte", 50))
        self.assertEqual((pull.paiement, pull.montant_especes, pull.montant_carte, pull.montant_cb), ("especes", 20, 10, 0))
        # Vente payée entièrement par carte : rien à corriger.
        self.carte("30")
        seule = services.enregistrer_vente(self.pull.pk, 1, self.lea, paiement="carte", carte="CC-0002",
                                           montant_carte=Decimal("30"))
        with self.assertRaisesMessage(services.PaiementInvalide, "entièrement par carte cadeau"):
            services.corriger_paiement(seule.pk, "especes", None, self.admin)
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(reverse("corriger_paiement", args=[seule.pk])), "rien à corriger")

    def test_annulation_d_une_carte(self):
        carte = self.carte("40")
        r = self.client.post(reverse("annuler_carte", args=[carte.pk]))
        self.assertEqual(r.status_code, 403)
        self.client.force_login(self.admin)
        avant = services.especes_en_caisse()
        self.client.post(reverse("annuler_carte", args=[carte.pk]))
        self.assertTrue(CarteCadeau.objects.get(pk=carte.pk).annulee_le)
        self.assertEqual(services.especes_en_caisse(), avant - 40)
        utilisee = self.carte("40")
        services.utiliser_carte(utilisee, Decimal("10"), Decimal("30"), self.lea, "test")
        with self.assertRaisesMessage(services.CarteInvalide, "déjà servi"):
            services.annuler_carte(utilisee.pk, self.admin)

    # --- caisse et listes ---------------------------------------------------------------------------
    def test_caisse_et_liste_des_ventes(self):
        self.carte("60", "cb")
        self.remplir_panier(self.robe, self.pull)
        self.payer_panier("CC-0001", "cb")
        self.assertContains(self.client.get(reverse("ventes")), "10,00 € carte cadeau CC-0001 + 20,00 € CB")
        self.client.force_login(self.admin)
        mois = self.client.get(reverse("caisse")).context["suivi"][0]
        # CB : 60 € de carte vendue + 20 € de complément ; 60 € d'achats payés avec la carte.
        self.assertEqual((mois["cb"], mois["cartes_vendues"], mois["carte_utilisee"], mois["non_renseigne"]),
                         (80, 60, 60, 0))


class CartesOffertesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_user("garnik", password="x", role=User.Role.ADMIN)
        cls.lea = User.objects.create_user("lea", password="x")
        cls.robe = Reference.objects.create(designation="Robe lin", cout_achat=Decimal("20.00"),
                                            prix_vente=Decimal("50.00"), quantite=3)

    def offrir(self, montant="20", motif="Concours Instagram"):
        return self.client.post(reverse("offrir_carte"), {"montant": montant, "motif": motif}, follow=True)

    def test_reserve_aux_administrateurs(self):
        self.client.force_login(self.lea)
        self.assertEqual(self.client.post(reverse("offrir_carte"), {"montant": "20", "motif": "x"}).status_code, 403)
        self.assertNotContains(self.client.get(reverse("cartes_cadeaux")), "Offrir une carte cadeau")
        with self.assertRaises(PermissionError):
            services.offrir_carte(Decimal("20"), self.lea, "x")
        self.assertFalse(CarteCadeau.objects.exists())

    def test_offrir_motif_obligatoire_et_rien_dans_la_caisse(self):
        self.client.force_login(self.admin)
        self.assertContains(self.offrir(motif="  "), "Indiquez pourquoi")
        avant = services.especes_en_caisse()
        r = self.offrir()
        carte = CarteCadeau.objects.get()
        self.assertTrue(carte.offerte)
        self.assertEqual((carte.numero, carte.motif, carte.solde), ("CC-0001", "Concours Instagram", 20))
        self.assertContains(r, "offerte")
        self.assertEqual(services.especes_en_caisse(), avant)
        # Les cartes vendues et offertes partagent la même numérotation.
        self.assertEqual(services.vendre_carte(Decimal("30"), self.lea, "cb").numero, "CC-0002")
        mois = self.client.get(reverse("caisse")).context["suivi"][0]
        self.assertEqual((mois["cb"], mois["cartes_vendues"]), (30, 30))

    def test_achat_avec_une_carte_offerte_compte_comme_une_remise(self):
        carte = services.offrir_carte(Decimal("20"), self.admin, "Geste commercial")
        vente = services.enregistrer_vente(self.robe.pk, 1, self.lea, paiement="cb", carte=carte.numero,
                                           montant_carte=Decimal("20"))
        self.assertEqual((vente.montant_offert, vente.montant_carte, vente.montant_cb), (20, 0, 30))
        self.assertEqual((vente.chiffre_affaires, vente.marge, vente.montant_remise), (30, 10, 20))
        self.assertEqual(vente.libelle_paiement, "Carte offerte + CB")
        self.client.force_login(self.admin)
        mois = self.client.get(reverse("caisse")).context["suivi"][0]
        self.assertEqual((mois["cb"], mois["carte_utilisee"], mois["non_renseigne"]), (30, 0, 0))
        totaux = self.client.get(reverse("ventes")).context["jour"]
        self.assertEqual(totaux["ca"], 30)
        self.assertContains(self.client.get(reverse("ventes")), "20,00 € carte offerte CC-0001 (remise)")
        # Article rendu : la remise revient sur la carte.
        services.annuler_vente(vente.pk)
        self.assertEqual(CarteCadeau.objects.get(pk=carte.pk).solde, 20)

    def test_carte_offerte_dans_un_panier(self):
        services.offrir_carte(Decimal("60"), self.admin, "Concours")
        self.client.force_login(self.lea)
        self.client.post(reverse("panier_ajouter", args=[self.robe.pk]), {"quantite": 1, "remise_pct": 0})
        url = reverse("panier_paiement")
        c = self.client.get(url).context
        base = {"jeton": c["jeton"], "total": str(c["total"])}
        r = self.client.post(url, {**base, "carte": "1", "action": "carte"})
        self.assertEqual(r.context["reste"], 0)
        self.client.post(url, {**base, "carte": "CC-0001", "montant_carte": "50", "paiement": "carte"})
        vente = Vente.objects.get()
        self.assertEqual((vente.paiement, vente.montant_offert, vente.chiffre_affaires, vente.marge), ("carte", 50, 0, -20))
        self.assertEqual(CarteCadeau.objects.get().solde, 10)
