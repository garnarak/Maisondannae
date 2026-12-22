from django.urls import path

from . import views

urlpatterns = [
    path("", views.stock_list, name="stock_list"),
    path("ruptures/", views.ruptures, name="ruptures"),
    path("modeles/nouveau/", views.modele_create, name="modele_create"),
    path("modeles/<int:pk>/", views.modele_edit, name="modele_edit"),
    path("references/<int:pk>/modifier/", views.reference_edit, name="reference_edit"),
    path("references/<int:pk>/vendre/", views.vendre, name="vendre"),
    path("references/<int:pk>/paiement/", views.paiement, name="paiement"),
    path("caisse/", views.caisse, name="caisse"),
    path("references/<int:pk>/ajuster/", views.ajuster, name="ajuster"),
    path("scanner/", views.scanner, name="scanner"),
    path("references/<int:pk>/code-barres/", views.code_barres, name="code_barres"),
    path("panier/", views.panier_voir, name="panier"),
    path("panier/ajouter/<int:pk>/", views.panier_ajouter, name="panier_ajouter"),
    path("panier/code/", views.panier_code, name="panier_code"),
    path("panier/article/<int:pk>/", views.panier_ligne, name="panier_ligne"),
    path("panier/solde/", views.panier_solde, name="panier_solde"),
    path("panier/vider/", views.panier_vider, name="panier_vider"),
    path("panier/paiement/", views.panier_paiement, name="panier_paiement"),
    path("etiquettes/", views.etiquettes, name="etiquettes"),
    path("etiquettes/codes-manquants/", views.codes_manquants, name="codes_manquants"),
    path("etiquettes/imprimer/", views.imprimer_etiquettes, name="imprimer_etiquettes"),
    path("ventes/", views.ventes, name="ventes"),
    path("ventes/mes-ventes/", views.mes_ventes, name="mes_ventes"),
    path("ventes/vendeuse/<int:pk>/", views.ventes_vendeuse, name="ventes_vendeuse"),
    path("ventes/en-ligne/", views.ventes_en_ligne, name="ventes_en_ligne"),
    path("ventes/<int:pk>/annuler/", views.annuler_vente, name="annuler_vente"),
    path("ventes/<int:pk>/paiement/", views.corriger_paiement, name="corriger_paiement"),
    path("marge/", views.marge, name="marge"),
]
