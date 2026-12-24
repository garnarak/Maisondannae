from decimal import Decimal

from django.test import TestCase
from django.urls import reverse

from stock import codes, services
from stock.models import Categorie, Couleur, Reference, User, Vente


class CodesBarresTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_user("garnik", password="x", role=User.Role.ADMIN)
        cls.vendeuse = User.objects.create_user("lea", password="x")
        noir, ecru = Couleur.objects.get_or_create(nom="Noir")[0], Couleur.objects.get_or_create(nom="Écru")[0]
        cat = Categorie.objects.get_or_create(nom="Robe")[0]
        cls.modele = services.creer_modele("Robe Élégante lin", cat, Decimal("31.17"), Decimal("89"), ["S", "M"], [noir, ecru])
        cls.m_noir = cls.modele.variantes.get(taille="M", couleur=noir)
        cls.s_ecru = cls.modele.variantes.get(taille="S", couleur=ecru)
        services.entree_en_stock({cls.m_noir.pk: 3, cls.s_ecru.pk: 1}, cls.admin)

    def setUp(self):
        self.client.force_login(self.vendeuse)

    def scan(self, q, **kw):
        return self.client.get(reverse("scanner"), {"q": q, **kw})

    def test_code_interne_valide_stable_et_unique(self):
        self.assertEqual(codes.generer(Reference.objects.all()), 4)
        self.assertEqual(codes.generer(Reference.objects.all()), 0)
        self.m_noir.refresh_from_db()
        self.assertTrue(codes.ean_valide(self.m_noir.code_barres))
        self.assertTrue(self.m_noir.a_code_interne)
        self.assertEqual(codes.trouver(self.m_noir.code_barres), self.m_noir)

    def test_code_interne_a_8_chiffres(self):
        self.assertEqual([codes.code_interne(n) for n in (1, 12, 150, 999999)], ["20000011", "20000127", "20001506", "29999996"])
        self.assertEqual(codes.dessin_ean("20000127")["largeur"], 81)
        self.assertEqual(codes.dessin_ean("4006381333931")["largeur"], 113)
        self.assertIsNone(codes.dessin_ean("ABC-12345"))

    def test_generer_garde_le_code_fournisseur(self):
        codes.attribuer(self.m_noir.pk, "4006381333931", self.vendeuse)
        codes.generer(Reference.objects.all())
        self.m_noir.refresh_from_db()
        self.assertEqual(self.m_noir.code_barres, "4006381333931")

    def test_etiquette_interne_reconnue_apres_code_fournisseur(self):
        codes.attribuer(self.m_noir.pk, "4006381333931", self.vendeuse)
        self.assertEqual(codes.trouver(codes.code_interne(self.m_noir.pk)), self.m_noir)

    def test_lecteur_en_clavier_francais_et_upc(self):
        codes.attribuer(self.m_noir.pk, "4006381333931", self.vendeuse)
        for tape in ("'àà-\"_&\"\"\"ç\"&", "'àà§\"!&\"\"\"ç\"&"):  # PC, puis Mac / iPad
            self.assertEqual(codes.trouver(tape), self.m_noir, tape)
        codes.attribuer(self.s_ecru.pk, "036000291452", self.vendeuse)
        self.assertEqual(codes.trouver("0036000291452"), self.s_ecru)

    def test_codes_refuses(self):
        codes.attribuer(self.m_noir.pk, "4006381333931", self.vendeuse)
        for pk, code in ((self.s_ecru.pk, "4006381333931"), (self.s_ecru.pk, "4006381333932"),
                         (self.s_ecru.pk, codes.code_interne(self.m_noir.pk)), (self.s_ecru.pk, ""),
                         (self.m_noir.pk, "5901234123457")):
            with self.assertRaises(codes.CodeInvalide, msg=code):
                codes.attribuer(pk, code, self.vendeuse)
        codes.attribuer(self.m_noir.pk, "5901234123457", self.admin)

    def test_scan_connu_affiche_la_fiche_sans_le_cout(self):
        codes.generer(Reference.objects.all())
        r = self.scan(codes.code_interne(self.m_noir.pk))
        self.assertEqual(r.context["ref"], self.m_noir)
        self.assertContains(r, "89,00")
        self.assertContains(r, "Autres tailles")
        self.assertNotContains(r, "31,17")

    def test_bouton_appareil_photo_pour_tous(self):
        for compte in (self.vendeuse, self.admin):
            self.client.force_login(compte)
            self.assertContains(self.client.get(reverse("scanner")), "Scanner avec l'appareil photo")

    def test_code_inconnu_puis_attribution(self):
        r = self.scan("4006381333931")
        self.assertContains(r, "Code inconnu")
        r = self.scan("4006381333931", article="noir elegante M")
        self.assertEqual([v.pk for v in r.context["resultats"]], [self.m_noir.pk])
        r = self.client.post(reverse("code_barres", args=[self.m_noir.pk]), {"code": "4006381333931"}, follow=True)
        self.assertEqual(r.context["ref"], self.m_noir)
        self.assertEqual(self.scan("4006381333931").context["ref"], self.m_noir)

    def test_recherche_mots_accents_taille(self):
        self.assertEqual(codes.rechercher("ecru s"), [self.s_ecru.pk])
        self.assertEqual(len(codes.rechercher("lin robe")), 4)
        r = self.client.get(reverse("stock_list"), {"q": "ELEGANTE ecru"})
        self.assertEqual([v.pk for v in r.context["references"]], [self.s_ecru.pk])

    def test_vente_depuis_le_scanner_y_revient(self):
        r = self.client.post(reverse("vendre", args=[self.m_noir.pk]), {"quantite": 1, "remise_pct": 0, "retour": "scanner"})
        self.assertIn("retour=scanner", r.url)
        r = self.client.post(reverse("paiement", args=[self.m_noir.pk]),
                             {"quantite": 1, "remise_pct": 0, "paiement": "cb", "retour": "scanner"})
        self.assertRedirects(r, reverse("scanner"))
        self.assertEqual(Vente.objects.count(), 1)

    def test_etiquettes(self):
        r = self.client.get(reverse("etiquettes"))
        self.assertEqual({v.pk: v.nombre for v in r.context["lignes"]}, {self.m_noir.pk: 3, self.s_ecru.pk: 1})
        r = self.client.post(reverse("imprimer_etiquettes"), {f"n_{self.m_noir.pk}": 3, "format": "a4", "debut": 64})
        self.assertEqual([len(p) for p in r.context["pages"]], [65, 1])
        self.assertContains(r, codes.code_interne(self.m_noir.pk))  # code créé à l'impression
        self.assertNotContains(r, "31,17")
        r = self.client.post(reverse("imprimer_etiquettes"), {f"n_{self.m_noir.pk}": 2, "format": "rouleau"})
        self.assertEqual(len(r.context["pages"]), 2)
        r = self.client.post(reverse("imprimer_etiquettes"), {f"n_{self.m_noir.pk}": 2, "format": "rouleau62"})
        self.assertContains(r, "62mm 29mm")
        self.assertEqual(len(r.context["pages"]), 2)
        self.assertRedirects(self.client.post(reverse("imprimer_etiquettes"), {f"n_{self.m_noir.pk}": 9999}), reverse("etiquettes"))

    def test_selection_d_une_recherche_a_l_autre(self):
        url = reverse("selection_etiquettes")
        r = self.client.get(reverse("etiquettes"), {"q": "noir"})
        self.assertContains(r, "89,00 €")  # colonne prix
        self.assertContains(r, '<td data-label="Couleur">Noir</td>', html=False)
        self.client.post(url, {"action": "ajouter", f"n_{self.m_noir.pk}": 2, "retour": "/etiquettes/?q=noir"})
        self.client.post(url, {"action": "ajouter", f"n_{self.s_ecru.pk}": 1, f"n_{self.m_noir.pk}": 0})
        r = self.client.get(reverse("etiquettes"), {"q": "zzz"})
        self.assertContains(r, "Sélection à imprimer")
        self.assertEqual({v.pk: v.nombre for v in r.context["selection"]}, {self.m_noir.pk: 2, self.s_ecru.pk: 1})
        self.assertEqual(r.context["total_selection"], 3)
        self.client.post(url, {"action": f"retirer_{self.m_noir.pk}"})
        r = self.client.get(reverse("etiquettes"))
        self.assertEqual([v.pk for v in r.context["selection"]], [self.s_ecru.pk])
        r = self.client.post(url, {"action": "vider", "retour": "https://exemple.com/"})
        self.assertRedirects(r, reverse("etiquettes"))  # pas de redirection vers un autre site
        self.assertNotContains(self.client.get(reverse("etiquettes")), "Sélection à imprimer")

    def test_page_modele(self):
        self.client.force_login(self.admin)
        url = reverse("modele_edit", args=[self.modele.pk])
        self.client.post(url, {"action": "codes", f"c_{self.m_noir.pk}": "4006381333931", "generer": "1"})
        self.assertFalse(Reference.objects.filter(code_barres=None).exists())
        self.assertEqual(codes.trouver("4006381333931"), self.m_noir)
        r = self.client.post(url, {"action": "entree", f"q_{self.m_noir.pk}": "2"}, follow=True)
        self.assertContains(r, f'?refs={self.m_noir.pk}:2">Imprimer les étiquettes')
        for nom in ("scanner", "etiquettes"):
            self.client.logout()
            self.assertEqual(self.client.get(reverse(nom)).status_code, 302)
