import datetime
from decimal import Decimal
from functools import wraps

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db.models import Case, Count, DecimalField, ExpressionWrapper, F, Max, Q, Sum, When
from django.db.models.functions import TruncMonth
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme, urlencode
from django.utils import formats, timezone
from django.utils.html import format_html
from django.views.decorators.http import require_POST

from . import codes, panier, services
from .forms import AjustementForm, ModeleForm, PaiementForm, RecuperationForm, VariantesForm, VenteForm
from .models import CarteCadeau, FOND_DE_CAISSE, ORDRE_TAILLES, REMISES, SEUIL_STOCK_FAIBLE, Categorie, Modele, Taille, RecuperationEspeces, Reference, User, Vente, prix_remise

MONEY = DecimalField(max_digits=14, decimal_places=2)
# Chiffre d'affaires : ce qui est réglé par la cliente ; une carte cadeau offerte compte comme une remise.
CA = ExpressionWrapper(F("prix_unitaire") * F("quantite") - F("montant_offert"), output_field=MONEY)
REMISE = ExpressionWrapper((F("prix_catalogue") - F("prix_unitaire")) * F("quantite") + F("montant_offert"),
                           output_field=MONEY)
COUT = ExpressionWrapper(F("cout_unitaire") * F("quantite"), output_field=MONEY)


def admin_required(view):
    @wraps(view)
    @login_required
    def wrapper(request, *args, **kwargs):
        if not request.user.is_admin:
            raise PermissionDenied
        return view(request, *args, **kwargs)

    return wrapper


@login_required
def stock_list(request):
    q = request.GET.get("q", "").strip()
    # Les articles épuisés (0 pièce) ne sont affichés que sur demande.
    epuises = request.GET.get("epuises") == "1"
    refs = (
        Reference.objects.filter(active=True, **({} if epuises else {"quantite__gt": 0}))
        .select_related("categorie", "couleur", "modele")
        # Variantes d'un même modèle regroupées, tailles dans l'ordre XS → XXL.
        .annotate(ordre_taille=Case(*[When(taille=t, then=i) for t, i in ORDRE_TAILLES.items()], default=99))
        .order_by("modele__nom", "ordre_taille", "couleur__nom")
    )
    if q:
        trouves = codes.rechercher(q)
        refs = refs.filter(pk__in=trouves)
        if epuises:
            # Une recherche précise retrouve aussi les anciens articles masqués (article déjà eu
            # qui revient lors d'un arrivage).
            refs = (Reference.objects.filter(pk__in=trouves)
                    .select_related("categorie", "couleur", "modele")
                    .annotate(ordre_taille=Case(*[When(taille=t, then=i) for t, i in ORDRE_TAILLES.items()], default=99))
                    .order_by("modele__nom", "ordre_taille", "couleur__nom"))
    categorie = request.GET.get("categorie", "")
    if categorie.isdigit():
        refs = refs.filter(categorie_id=int(categorie))
    valeur = ExpressionWrapper(F("quantite") * F("cout_achat"), output_field=MONEY)
    valeur_vente = ExpressionWrapper(F("quantite") * F("prix_vente"), output_field=MONEY)
    totaux = refs.aggregate(
        pieces=Sum("quantite"), cout_total=Sum(valeur), vente_totale=Sum(valeur_vente), nb=Count("id")
    )
    return render(
        request,
        "stock/stock_list.html",
        {
            "pieces_en_stock": totaux["pieces"] or 0,
            "nb_references": totaux["nb"],
            # Coût d'achat et prix de vente totaux : réservés aux administrateurs.
            "cout_total": (totaux["cout_total"] or Decimal(0)) if request.user.is_admin else None,
            "vente_totale": (totaux["vente_totale"] or Decimal(0)) if request.user.is_admin else None,
            "filtre_actif": bool(q or categorie.isdigit() or epuises),
            "epuises": epuises,
            "references": refs,
            "q": q,
            "categorie_choisie": int(categorie) if categorie.isdigit() else None,
            "categories": Categorie.objects.all(),
            "seuil": SEUIL_STOCK_FAIBLE,
            "vente_form": VenteForm(),
        },
    )


def ruptures(request):
    """Ancienne adresse de l'onglet « Rupture » (supprimé en 2.2.0) : le stock avec les épuisés."""
    return redirect(f"{reverse('stock_list')}?epuises=1")


@login_required
@require_POST
def vendre(request, pk):
    ref = get_object_or_404(Reference, pk=pk, active=True)
    form = VenteForm(request.POST)
    if form.is_valid():
        # Vente en boutique : le mode de paiement est choisi sur l'écran suivant. Les ventes en
        # ligne arrivent de Shopify (depuis 2.2.0, plus de bouton « En ligne » dans le stock).
        url = reverse("paiement", args=[ref.pk])
        retour = "&retour=scanner" if request.POST.get("retour") == "scanner" else ""
        return redirect(f"{url}?quantite={form.cleaned_data['quantite']}&remise_pct={form.cleaned_data['remise_pct']}{retour}")
    messages.error(request, "Quantité ou solde invalide.")
    return redirect(request.POST.get("next") or "stock_list")


def _decimal(texte):
    texte = str(texte or "").strip().replace(",", ".")
    return Decimal(texte) if texte else None


def _contexte_carte(request, total, sans_carte):
    """Carte cadeau proposée sur l'écran de paiement : (contexte, erreur). La carte n'est débitée
    qu'à la validation du paiement."""
    numero = request.POST.get("carte", "").strip() if request.method == "POST" else ""
    contexte = {"carte": None, "montant_carte": Decimal(0), "reste": total, "sans_carte": sans_carte}
    if not numero:
        return contexte, None
    try:
        carte = services.trouver_carte(numero)
    except services.CarteInvalide as e:
        return contexte, str(e)
    montant = min(carte.solde, total)
    if request.POST.get("action") != "carte":  # montant affiché à la vendeuse, revérifié au débit
        try:
            montant = _decimal(request.POST.get("montant_carte")) or montant
        except ArithmeticError:
            pass
    contexte.update(carte=carte, montant_carte=montant, reste=total - montant, solde_apres=carte.solde - montant)
    return contexte, None


def _libelle_paiement(paiement, carte, montant_carte):
    if not (carte and montant_carte):
        return Vente.Paiement(paiement).label
    texte = f"carte cadeau {carte.numero} ({formats.number_format(montant_carte, 2, use_l10n=True)} €)"
    if paiement != Vente.Paiement.CARTE:
        texte += f" + {Vente.Paiement(paiement).label.lower()}"
    return texte[0].upper() + texte[1:]


def _message_solde(request, carte):
    if carte:
        carte.refresh_from_db()
        solde = formats.number_format(carte.solde, 2, use_l10n=True)
        messages.info(request, f"Il reste {solde} € sur la carte cadeau {carte.numero}, valable jusqu'au "
                               f"{carte.valable_jusqu_au:%d/%m/%Y}." if carte.solde else
                      f"La carte cadeau {carte.numero} est maintenant entièrement utilisée.")


@login_required
def paiement(request, pk):
    ref = get_object_or_404(Reference, pk=pk, active=True)
    donnees = request.POST if request.method == "POST" else request.GET
    # Vente commencée sur l'écran Scanner : on y revient, prêt pour l'article suivant.
    retour = "scanner" if donnees.get("retour") == "scanner" else "stock_list"
    form = PaiementForm(donnees)
    vente_form = VenteForm(donnees)
    if not vente_form.is_valid():
        messages.error(request, "Quantité ou solde invalide.")
        return redirect("stock_list")
    quantite = vente_form.cleaned_data["quantite"]
    remise_pct = vente_form.cleaned_data["remise_pct"]
    prix = prix_remise(ref.prix_vente, remise_pct)
    champs = [("quantite", quantite), ("remise_pct", remise_pct), ("retour", retour)]
    sans_carte = f"{reverse('paiement', args=[ref.pk])}?{urlencode(champs)}"
    contexte_carte, erreur = _contexte_carte(request, prix * quantite, sans_carte)
    if request.method == "POST" and request.POST.get("action") != "carte":
        if form.is_valid():
            carte, montant_carte = contexte_carte["carte"], contexte_carte["montant_carte"]
            try:
                if request.POST.get("carte") and not carte:
                    raise services.CarteInvalide(erreur)
                vente = services.enregistrer_vente(
                    ref.pk, quantite, request.user, remise_pct=remise_pct,
                    paiement=form.cleaned_data["paiement"],
                    montant_especes=form.cleaned_data["montant_especes"],
                    carte=carte, montant_carte=montant_carte,
                )
            except (services.StockInsuffisant, services.PaiementInvalide, ValueError) as e:
                erreur = str(e)
            else:
                prix_txt = formats.number_format(vente.prix_unitaire, 2, use_l10n=True)
                solde = f" soldé −{vente.remise_pct} % à {prix_txt} € pièce" if vente.remise_pct else ""
                mode = _libelle_paiement(vente.paiement, carte, montant_carte)
                messages.success(request, f"Vente en boutique enregistrée : {vente.quantite} × {ref}{solde} — {mode}.")
                _message_solde(request, carte)
                return redirect(retour)
        else:
            erreur = "Choisissez le mode de paiement et, pour un paiement mixte, le montant en espèces."
    return render(
        request,
        "stock/paiement.html",
        {"ref": ref, "quantite": quantite, "remise_pct": remise_pct, "prix": prix,
         "total": prix * quantite, "erreur": erreur, "montant_especes": donnees.get("montant_especes", ""),
         "retour": retour, "champs": champs, **contexte_carte},
    )


@admin_required
def caisse(request):
    form = RecuperationForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        try:
            rec = services.recuperer_especes(request.user, form.cleaned_data["fond_laisse"])
        except services.PaiementInvalide as e:
            form.add_error("fond_laisse", str(e))
        else:
            montant = formats.number_format(rec.montant_recupere, 2, use_l10n=True)
            fond = formats.number_format(rec.fond_laisse, 2, use_l10n=True)
            messages.success(request, f"Récupération enregistrée : {montant} € récupérés, {fond} € laissés dans la caisse.")
            return redirect("caisse")

    tz = timezone.get_current_timezone()
    debut = timezone.localdate().replace(day=1)
    debut_historique = datetime.datetime.combine(debut.replace(year=debut.year - 1), datetime.time.min, tzinfo=tz)
    ventes_boutique = Vente.objects.filter(canal=Vente.Canal.MAGASIN, date__gte=debut_historique)
    mois = {}
    for ligne in (
        ventes_boutique.annotate(mois=TruncMonth("date", tzinfo=tz)).values("mois")
        .annotate(especes=Sum("montant_especes"), ca=Sum(CA), carte=Sum("montant_carte"))
    ):
        mois[ligne["mois"].date()] = {"especes": ligne["especes"] or Decimal(0), "ca": ligne["ca"] or Decimal(0),
                                      "carte_utilisee": ligne["carte"] or Decimal(0)}
    for ligne in (
        ventes_boutique.filter(paiement__in=[Vente.Paiement.CB, Vente.Paiement.MIXTE])
        .annotate(mois=TruncMonth("date", tzinfo=tz)).values("mois")
        .annotate(ca=Sum(CA), especes=Sum("montant_especes"), carte=Sum("montant_carte"))
    ):
        mois[ligne["mois"].date()]["cb"] = ((ligne["ca"] or Decimal(0)) - (ligne["especes"] or Decimal(0))
                                            - (ligne["carte"] or Decimal(0)))
    # Cartes cadeaux vendues : leur argent entre dans la caisse (espèces ou CB), sans être du chiffre d'affaires.
    for ligne in (
        CarteCadeau.objects.filter(annulee_le__isnull=True, offerte=False, date__gte=debut_historique)
        .annotate(mois=TruncMonth("date", tzinfo=tz)).values("mois")
        .annotate(montant=Sum("montant_initial"), especes=Sum("montant_especes"))
    ):
        m = mois.setdefault(ligne["mois"].date(), {"especes": Decimal(0), "ca": Decimal(0), "carte_utilisee": Decimal(0)})
        m["especes"] += ligne["especes"] or Decimal(0)
        m["cb"] = m.get("cb", Decimal(0)) + (ligne["montant"] or Decimal(0)) - (ligne["especes"] or Decimal(0))
        m["cartes_vendues"] = ligne["montant"] or Decimal(0)
        m["ca"] += ligne["montant"] or Decimal(0)
    for ligne in (
        RecuperationEspeces.objects.filter(date__gte=debut_historique)
        .annotate(mois=TruncMonth("date", tzinfo=tz)).values("mois").annotate(recupere=Sum("montant_recupere"))
    ):
        mois.setdefault(ligne["mois"].date(), {"especes": Decimal(0), "ca": Decimal(0), "carte_utilisee": Decimal(0)}
                        )["recupere"] = ligne["recupere"]
    suivi = [
        {"mois": m, "especes": v["especes"], "cb": v.get("cb", Decimal(0)),
         "recupere": v.get("recupere", Decimal(0)),
         "cartes_vendues": v.get("cartes_vendues", Decimal(0)), "carte_utilisee": v["carte_utilisee"],
         "non_renseigne": v["ca"] - v["especes"] - v.get("cb", Decimal(0)) - v["carte_utilisee"]}
        for m, v in sorted(mois.items(), reverse=True)
    ]
    # Mois sans aucun paiement renseigné (avant la gestion de la caisse) : rien à suivre.
    suivi = [m for m in suivi if m["especes"] or m["cb"] or m["recupere"] or m["carte_utilisee"]]
    derniere = services.derniere_recuperation()
    en_caisse = services.especes_en_caisse()
    fond = form.data.get("fond_laisse") if form.is_bound else None
    try:
        fond_valeur = Decimal(str(fond).replace(",", ".")) if fond not in (None, "") else min(FOND_DE_CAISSE, en_caisse)
    except ArithmeticError:
        fond_valeur = FOND_DE_CAISSE
    return render(
        request,
        "stock/caisse.html",
        {
            "form": form,
            "en_caisse": en_caisse,
            "fond_valeur": f"{fond_valeur:.2f}",
            "a_recuperer": max(en_caisse - fond_valeur, Decimal(0)),
            "derniere": derniere,
            "recuperations": RecuperationEspeces.objects.select_related("administrateur")[:30],
            "suivi": suivi,
            "fond_defaut": FOND_DE_CAISSE,
        },
    )


@login_required
def ajuster(request, pk):
    ref = get_object_or_404(Reference, pk=pk)
    form = AjustementForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        try:
            services.ajuster_stock(
                ref.pk,
                form.cleaned_data["variation"],
                form.cleaned_data["motif"],
                request.user,
                form.cleaned_data["commentaire"],
            )
        except services.StockInsuffisant as e:
            form.add_error("variation", str(e))
        else:
            messages.success(request, f"Stock de « {ref} » ajusté.")
            return redirect("ajuster", pk=ref.pk)
    ref.refresh_from_db()
    return render(
        request,
        "stock/ajuster.html",
        {"ref": ref, "form": form, "ajustements": ref.ajustements.select_related("utilisateur")[:20]},
    )


SESSION_SELECTION = "etiquettes_selection"


def _tri_variantes(variantes):
    return sorted(variantes, key=lambda v: (
        v.designation if not v.modele_id else v.modele.nom, ORDRE_TAILLES.get(v.taille, 99),
        v.couleur.nom if v.couleur else ""))


@login_required
def scanner(request):
    """Écran de tous les jours : un scan (ou une recherche) mène à la fiche de l'article, d'où
    l'on vend, ajuste ou imprime une étiquette. Un code inconnu peut être attribué aussitôt."""
    q = request.GET.get("q", "").strip()
    article = request.GET.get("article", "").strip()  # recherche de l'article d'un code inconnu
    contexte = {"q": q, "article": article, "seuil": SEUIL_STOCK_FAIBLE}
    toutes = Reference.objects.select_related("modele", "couleur", "categorie")
    ref = codes.trouver(q) if q else None
    if q and ref is None:
        if codes.ressemble_a_un_code(q):
            contexte["code_inconnu"] = codes.normaliser(q)
            cherche = article
        else:
            cherche = q
        if cherche:
            # Articles en stock d'abord ; ceux à 0 restent trouvables (retour, réassort).
            resultats = _tri_variantes(toutes.filter(pk__in=codes.rechercher(cherche), active=True))
            resultats.sort(key=lambda v: v.quantite == 0)
            if len(resultats) == 1 and "code_inconnu" not in contexte:
                ref = resultats[0]
            contexte.update(resultats=resultats[:60], nb_resultats=len(resultats), cherche=cherche)
    if ref:
        contexte["ref"] = ref
        contexte["autres"] = _tri_variantes(
            toutes.filter(modele_id=ref.modele_id, active=True).exclude(pk=ref.pk))
    return render(request, "stock/scanner.html", contexte)


@login_required
@require_POST
def code_barres(request, pk):
    """Attribue le code scanné à un article, ou lui génère un code interne."""
    ref = get_object_or_404(Reference, pk=pk)
    if request.POST.get("action") == "generer":
        if codes.generer(Reference.objects.filter(pk=pk)):
            messages.success(request, f"Code interne créé pour « {ref} ». Imprimez son étiquette.")
        else:
            messages.info(request, "Cet article a déjà un code-barres.")
    else:
        try:
            codes.attribuer(pk, request.POST.get("code", ""), request.user)
            messages.success(request, f"Code attribué à « {ref} ». Il sera reconnu dès le prochain scan.")
        except codes.CodeInvalide as e:
            messages.error(request, str(e))
    return redirect(f"{reverse('scanner')}?{urlencode({'q': ref.sku})}")


def _apres_ajout(request, ref, ajoutees, demandees):
    if ajoutees:
        messages.success(request, format_html(
            '{} × {} ajouté au panier. <a href="{}">Voir le panier</a>', ajoutees, ref, reverse("panier")))
    if ajoutees < demandees:
        messages.error(request, f"« {ref} » : seulement {ref.quantite if ref.active else 0} en stock, panier compris.")


@login_required
def panier_voir(request):
    return render(request, "stock/panier.html", panier.contenu(request.session))


@login_required
@require_POST
def panier_ajouter(request, pk):
    ref = get_object_or_404(Reference, pk=pk)
    form = VenteForm(request.POST)
    if form.is_valid():
        quantite = form.cleaned_data["quantite"]
        _apres_ajout(request, ref, panier.ajouter(request.session, ref, quantite, form.cleaned_data["remise_pct"]), quantite)
    else:
        messages.error(request, "Quantité ou solde invalide.")
    suite = request.POST.get("next", "")
    return redirect(suite if url_has_allowed_host_and_scheme(suite, {request.get_host()}, request.is_secure()) else "scanner")


@login_required
@require_POST
def panier_code(request):
    """Scan depuis l'écran Panier : l'article est ajouté aussitôt. Un nom ou un code inconnu mène
    à la recherche de l'onglet Scanner."""
    code = request.POST.get("code", "").strip()
    ref = codes.trouver(code)
    if ref is None:
        return redirect(f"{reverse('scanner')}?{urlencode({'q': code})}" if code else "panier")
    if not panier.ajouter(request.session, ref):
        _apres_ajout(request, ref, 0, 1)
    return redirect("panier")


@login_required
@require_POST
def panier_ligne(request, pk):
    form = VenteForm(request.POST)
    if "retirer" in request.POST:
        panier.modifier(request.session, pk, 0, 0)
    elif form.is_valid():
        panier.modifier(request.session, pk, form.cleaned_data["quantite"], form.cleaned_data["remise_pct"])
    else:
        messages.error(request, "Quantité ou solde invalide.")
    return redirect("panier")


@login_required
@require_POST
def panier_solde(request):
    remise = request.POST.get("remise_pct", "")
    if remise.isdigit() and int(remise) in [0, *REMISES]:
        panier.solder_tout(request.session, int(remise))
    return redirect("panier")


@login_required
@require_POST
def panier_vider(request):
    panier.vider(request.session)
    messages.success(request, "Panier vidé. Aucune vente n'a été enregistrée.")
    return redirect("panier")


@login_required
def panier_paiement(request):
    contenu = panier.contenu(request.session)
    if not contenu["lignes"] or contenu["manque"]:
        return redirect("panier")
    jeton = panier.jeton(request.session)
    champs = [("jeton", jeton), ("total", str(contenu["total"]))]
    contexte_carte, erreur = _contexte_carte(request, contenu["total"], reverse("panier_paiement"))
    carte, montant_carte = contexte_carte["carte"], contexte_carte["montant_carte"]
    if request.method == "POST" and request.POST.get("action") != "carte":
        try:
            montant, affiche = (Decimal(request.POST.get(c, "").strip().replace(",", ".") or "0")
                                for c in ("montant_especes", "total"))
            if request.POST.get("jeton") != jeton:
                raise services.PanierModifie("Le panier a changé. Vérifiez-le avant d'encaisser.")
            if request.POST.get("carte") and not carte:
                raise services.CarteInvalide(erreur)
            encaisse, total = services.encaisser_panier(
                [(l["ref"].pk, l["quantite"], l["remise_pct"]) for l in contenu["lignes"]],
                request.user, request.POST.get("paiement", ""), montant, affiche, jeton,
                carte=carte, montant_carte=montant_carte,
            )
        except services.PanierDejaEnregistre as e:
            panier.vider(request.session)
            messages.info(request, str(e))
            return redirect("panier")
        except (services.StockInsuffisant, services.PanierModifie) as e:
            messages.error(request, f"Rien n'a été enregistré. {e}")
            return redirect("panier")
        except services.PaiementInvalide as e:
            erreur = str(e)
        except ArithmeticError:
            erreur = "Montant en espèces invalide."
        else:
            panier.vider(request.session)
            mode = _libelle_paiement(Vente.Paiement.CARTE if montant_carte == total else request.POST["paiement"],
                                     carte, montant_carte)
            messages.success(request, f"{encaisse} enregistré : {contenu['pieces']} article(s), "
                             f"{formats.number_format(total, 2, use_l10n=True)} € — {mode}.")
            _message_solde(request, carte)
            return redirect("panier")
    return render(request, "stock/panier_paiement.html", {
        **contenu, "jeton": jeton, "erreur": erreur, "montant_especes": request.POST.get("montant_especes", ""),
        "champs": champs, **contexte_carte})


# Formats d'étiquettes, le premier étant proposé par défaut : imprimante à rouleau (50 × 30 mm
# courant, ou 62 × 29 mm Brother DK-11209), ou planche A4 autocollante de 65.
FORMATS_ETIQUETTES = {
    "rouleau": "Rouleau · 50 × 30 mm",
    "rouleau62": "Rouleau Brother · 62 × 29 mm",
    "a4": "Planche A4 · 65 étiquettes (38 × 21 mm)",
}
MAX_ETIQUETTES = 650


def _nombres(donnees):
    """{variante: nombre d'étiquettes} lu dans les champs « n_<id> » d'un formulaire."""
    return {int(c[2:]): int(v) for c, v in donnees.items()
            if c.startswith("n_") and c[2:].isdigit() and v.isdigit() and len(v) < 5}


def _selection(request):
    return {int(pk): n for pk, n in request.session.get(SESSION_SELECTION, {}).items() if n}


@login_required
def etiquettes(request):
    q = request.GET.get("q", "").strip()
    choix = request.GET.get("choix", "")
    nombres = {}
    for morceau in request.GET.get("refs", "").split(","):
        pk, _, n = morceau.partition(":")
        if pk.isdigit() and n.isdigit():
            nombres[int(pk)] = int(n)
    en_stock = Reference.objects.filter(active=True, quantite__gt=0)
    if nombres:
        refs = Reference.objects.filter(pk__in=nombres)
        choix = "refs"
    elif q:
        refs = Reference.objects.filter(active=True, pk__in=codes.rechercher(q))
    elif choix == "sans_code":
        refs = en_stock.filter(code_barres__isnull=True)
    elif choix == "stock":
        refs = en_stock
    else:
        choix, nombres = "recus", codes.recus_recemment()
        refs = en_stock.filter(pk__in=nombres)
    lignes = _tri_variantes(refs.select_related("modele", "couleur"))
    for r in lignes:
        r.nombre = nombres.get(r.pk, 0) if choix == "refs" else min(nombres.get(r.pk, 0), r.quantite)
    selection = _selection(request)
    choisies = _tri_variantes(Reference.objects.filter(pk__in=selection).select_related("modele", "couleur"))
    for r in choisies:
        r.nombre = selection[r.pk]
    return render(request, "stock/etiquettes.html", {
        "lignes": lignes, "q": q, "choix": choix, "formats": FORMATS_ETIQUETTES,
        "sans_code": en_stock.filter(code_barres__isnull=True).count(),
        "selection": choisies, "total_selection": sum(r.nombre for r in choisies),
        "retour": request.get_full_path(),
    })


@login_required
@require_POST
def selection_etiquettes(request):
    """Sélection d'étiquettes gardée d'une recherche à l'autre, pour tout imprimer en une fois :
    « ajouter » les nombres saisis dans une liste de résultats, « retirer » une ligne, « vider »."""
    selection = _selection(request)
    action = request.POST.get("action", "")
    if action == "ajouter":
        ajout = {pk: n for pk, n in _nombres(request.POST).items() if n}
        if ajout:
            selection.update(ajout)
            messages.success(request, f"{sum(ajout.values())} étiquette(s) ajoutée(s) à la sélection.")
        else:
            messages.warning(request, "Indiquez un nombre d'étiquettes sur au moins une ligne avant de l'ajouter.")
    elif action.startswith("retirer_") and action[8:].isdigit():
        selection.pop(int(action[8:]), None)
    elif action == "vider":
        selection = {}
    request.session[SESSION_SELECTION] = {str(pk): n for pk, n in selection.items()}
    retour = request.POST.get("retour", "")
    return redirect(retour if retour.startswith(reverse("etiquettes")) else "etiquettes")


@login_required
@require_POST
def codes_manquants(request):
    n = codes.generer(Reference.objects.filter(active=True, quantite__gt=0))
    messages.success(request, f"{n} code(s) interne(s) créé(s)." if n else "Tous les articles en stock ont déjà un code.")
    return redirect(f"{reverse('etiquettes')}?choix=stock")


@login_required
@require_POST
def imprimer_etiquettes(request):
    nombres = {pk: n for pk, n in _nombres(request.POST).items() if n}
    total = sum(nombres.values())
    if not total or total > MAX_ETIQUETTES:
        messages.error(request, f"Trop d'étiquettes d'un coup ({total}) : {MAX_ETIQUETTES} au maximum." if total
                       else "Indiquez combien d'étiquettes imprimer pour au moins un article.")
        return redirect("etiquettes")
    # Un article sans code en reçoit un ici : une étiquette imprimée est toujours scannable.
    codes.generer(Reference.objects.filter(pk__in=nombres))
    liste = []
    for ref in _tri_variantes(Reference.objects.filter(pk__in=nombres).select_related("modele", "couleur")):
        ref.dessin = codes.dessin_ean(ref.code_barres)
        liste += [ref] * nombres[ref.pk]
    format_choisi = request.POST.get("format") if request.POST.get("format") in FORMATS_ETIQUETTES else "rouleau"
    debut = request.POST.get("debut", "")
    vides = min(int(debut), 65) - 1 if format_choisi == "a4" and debut.isdigit() and int(debut) else 0
    cases = [None] * vides + liste
    par_page = 65 if format_choisi == "a4" else 1
    return render(request, "stock/etiquettes_impression.html", {
        "pages": [cases[i:i + par_page] for i in range(0, len(cases), par_page)],
        "format": format_choisi, "total": total,
    })


@admin_required
def modele_create(request):
    form = ModeleForm(request.POST or None)
    variantes_form = VariantesForm(request.POST or None, initial={"tailles": [Taille.TU]})
    if request.method == "POST" and form.is_valid() and variantes_form.is_valid():
        d = form.cleaned_data
        modele = services.creer_modele(
            d["nom"], d["categorie"], d["cout_achat"], d["prix_vente"],
            variantes_form.cleaned_data["tailles"], list(variantes_form.cleaned_data["couleurs"]),
        )
        messages.success(
            request, f"Modèle « {modele} » créé avec {modele.variantes.count()} variante(s). Indiquez les quantités reçues."
        )
        return redirect("modele_edit", pk=modele.pk)
    if request.method == "POST" and request.POST.get("reprendre") and form.modele_existant:
        # Article déjà eu : « Reprendre cet article » applique la saisie à l'ancien modèle,
        # comme s'il était créé, en gardant son historique.
        if set(form.errors) == {"nom"} and variantes_form.is_valid() and str(form.modele_existant.pk) == request.POST["reprendre"]:
            modele = services.reprendre_modele(
                form.modele_existant, form.cleaned_data["categorie"], form.cleaned_data["cout_achat"],
                form.cleaned_data["prix_vente"], variantes_form.cleaned_data["tailles"],
                list(variantes_form.cleaned_data["couleurs"]),
            )
            messages.success(request, f"Article « {modele} » repris, avec son historique. Indiquez les quantités reçues.")
            return redirect("modele_edit", pk=modele.pk)
    return render(request, "stock/modele_form.html", {"form": form, "variantes_form": variantes_form})


@admin_required
def modele_edit(request, pk):
    modele = get_object_or_404(Modele, pk=pk)
    action = request.POST.get("action") if request.method == "POST" else None
    form = ModeleForm(request.POST if action == "modele" else None, instance=modele)
    variantes_form = VariantesForm(request.POST if action == "variantes" else None)
    variantes = list(modele.variantes.select_related("couleur"))
    variantes.sort(key=lambda v: (ORDRE_TAILLES.get(v.taille, 99), v.couleur.nom if v.couleur else ""))

    if action == "modele" and form.is_valid():
        form.save()
        messages.success(request, f"Modèle « {modele} » enregistré.")
        return redirect("modele_edit", pk=modele.pk)
    if action == "variantes" and variantes_form.is_valid():
        tailles, couleurs = variantes_form.cleaned_data["tailles"], list(variantes_form.cleaned_data["couleurs"])
        n = services.ajouter_variantes(modele, tailles, couleurs)
        messages.success(request, f"{n} variante(s) ajoutée(s)." if n else "Ces variantes existent déjà.")
        unique = modele.variantes.filter(taille=Taille.TU, couleur__isnull=True).first()
        if n and unique and modele.variantes.count() > 1:
            if not unique.active:
                messages.info(request, "La variante « Taille unique », sans stock, est masquée.")
            elif unique.quantite:
                messages.warning(request, f"La variante « Taille unique » a encore {unique.quantite} pièce(s) : "
                                 "répartissez-les sur les nouvelles variantes (entrée en stock), puis mettez-la à 0 "
                                 "avec « Ajuster » ; elle sera alors masquée.")
        return redirect("modele_edit", pk=modele.pk)
    if action == "variantes" and not variantes_form.is_valid():
        messages.error(request, "Variantes non ajoutées : " + " ".join(
            e for erreurs in variantes_form.errors.values() for e in erreurs))
    if action == "entree":
        quantites, erreur = {}, False
        for v in variantes:
            brut = request.POST.get(f"q_{v.pk}", "").strip()
            if brut:
                if not brut.isdigit():
                    erreur = True
                    continue
                quantites[v.pk] = int(brut)
        if erreur:
            messages.error(request, "Les quantités doivent être des nombres entiers positifs.")
        else:
            total = services.entree_en_stock(quantites, request.user)
            if total:
                recus = ",".join(f"{pk}:{n}" for pk, n in quantites.items() if n)
                messages.success(request, format_html(
                    '{} pièce(s) entrée(s) en stock. <a href="{}?refs={}">Imprimer les étiquettes</a>',
                    total, reverse("etiquettes"), recus))
            else:
                messages.success(request, "Aucune quantité saisie.")
            return redirect("modele_edit", pk=modele.pk)

    if action == "codes":
        erreurs = []
        for v in variantes:
            saisi = request.POST.get(f"c_{v.pk}", "").strip()
            try:
                if saisi:
                    codes.attribuer(v.pk, saisi, request.user)
                elif v.code_barres and f"c_{v.pk}" in request.POST and not v.a_code_interne:
                    Reference.objects.filter(pk=v.pk).update(code_barres=None)
            except codes.CodeInvalide as e:
                erreurs.append(f"{v.libelle_variante} : {e}")
        if "generer" in request.POST and not erreurs:
            n = codes.generer(modele.variantes.all())
            messages.success(request, f"{n} code(s) interne(s) créé(s)." if n else "Toutes les variantes ont déjà un code.")
        elif not erreurs:
            messages.success(request, "Codes-barres enregistrés.")
        for e in erreurs:
            messages.error(request, e)
        return redirect("modele_edit", pk=modele.pk)

    return render(request, "stock/modele_edit.html", {
        "modele": modele, "form": form, "variantes_form": variantes_form, "variantes": variantes,
        "total": sum(v.quantite for v in variantes),
    })


@admin_required
def reference_edit(request, pk):
    """Ancienne adresse « Modifier » d'une référence : mène à son modèle."""
    ref = get_object_or_404(Reference, pk=pk)
    return redirect("modele_edit", pk=ref.modele_id)


def _totaux(qs):
    t = qs.aggregate(ca=Sum(CA), cout=Sum(COUT), remises=Sum(REMISE), pieces=Sum("quantite"),
        # Un panier compte pour une seule vente, quel que soit son nombre d'articles.
        nb=Count("id", filter=Q(panier__isnull=True)) + Count("panier", distinct=True))
    ca = t["ca"] or Decimal(0)
    return {
        "ca": ca,
        "pieces": t["pieces"] or 0,
        "nb": t["nb"],
        "remises": t["remises"] or Decimal(0),
        "marge": ca - (t["cout"] or Decimal(0)),
        "ca_boutique": qs.filter(canal=Vente.Canal.MAGASIN).aggregate(v=Sum(CA))["v"] or Decimal(0),
        "ca_en_ligne": qs.filter(canal=Vente.Canal.EN_LIGNE).aggregate(v=Sum(CA))["v"] or Decimal(0),
    }


@login_required
def ventes(request, mes_ventes=False, vendeuse=None, en_ligne=False):
    today = timezone.localdate()
    debut_mois = today.replace(day=1)
    qs = Vente.objects.select_related("reference__categorie", "vendeur", "carte_cadeau")
    if mes_ventes:
        qs = qs.filter(vendeur=request.user)
        titre = "Mes ventes"
    elif vendeuse is not None:
        qs = qs.filter(vendeur=vendeuse)
        titre = f"Ventes de {vendeuse.get_short_name() or vendeuse.username}"
    elif en_ligne:
        qs = qs.filter(canal=Vente.Canal.EN_LIGNE)
        titre = "Ventes en ligne"
    else:
        titre = "Ventes"
    ventes_jour = qs.filter(date__date=today)
    ventes_mois = qs.filter(date__date__gte=debut_mois, date__date__lte=today)

    # Historique du mois (hors aujourd'hui), regroupé par jour avec un total par jour.
    jours = []
    for v in ventes_mois.filter(date__date__lt=today):
        jour = timezone.localtime(v.date).date()
        if not jours or jours[-1]["date"] != jour:
            jours.append({"date": jour, "ventes": [], "ca": Decimal(0), "pieces": 0})
        jours[-1]["ventes"].append(v)
        jours[-1]["ca"] += v.chiffre_affaires
        jours[-1]["pieces"] += v.quantite

    return render(
        request,
        "stock/ventes.html",
        {
            "ventes_jour": ventes_jour,
            "jour": _totaux(ventes_jour),
            "mois": _totaux(ventes_mois),
            "debut_mois": debut_mois,
            "jours": jours,
            "mes_ventes": mes_ventes,
            "vendeuse": vendeuse,
            "en_ligne": en_ligne,
            "toutes": not (mes_ventes or vendeuse or en_ligne),
            "titre": titre,
            # Boutons par vendeuse, réservés à l'administrateur.
            "vendeuses": (
                User.objects.filter(role=User.Role.RESTREINT, is_active=True).order_by("first_name", "username")
                if request.user.is_admin
                else []
            ),
        },
    )


@login_required
def mes_ventes(request):
    return ventes(request, mes_ventes=True)


@login_required
def ventes_en_ligne(request):
    return ventes(request, en_ligne=True)


@admin_required
def ventes_vendeuse(request, pk):
    vendeuse = get_object_or_404(User, pk=pk)
    return ventes(request, vendeuse=vendeuse)


@admin_required
def corriger_paiement(request, pk):
    vente = get_object_or_404(Vente.objects.select_related("reference", "vendeur"), pk=pk, canal=Vente.Canal.MAGASIN)
    erreur = None
    if request.method == "POST":
        try:
            montant = request.POST.get("montant_especes", "").strip().replace(",", ".")
            montant = Decimal(montant) if montant else None
            vente, caisse_deja_videe = services.corriger_paiement(
                vente.pk, request.POST.get("paiement", ""), montant, request.user
            )
        except (services.PaiementInvalide, ArithmeticError) as e:
            erreur = str(e) if isinstance(e, services.PaiementInvalide) else "Montant en espèces invalide."
        else:
            quoi, mode = vente.reference, vente.get_paiement_display()
            if vente.panier_id:
                quoi, mode = vente.panier, Vente.Paiement(request.POST["paiement"]).label
            messages.success(request, f"Paiement corrigé : {quoi} — {mode}.")
            if caisse_deja_videe:
                messages.warning(
                    request,
                    "Des espèces ont été récupérées depuis cette vente : le montant théorique en caisse a changé. "
                    "Vérifiez la caisse.",
                )
            return redirect(request.POST.get("next") or "ventes")
    ventes_payees = list(vente.panier.ventes.select_related("reference")) if vente.panier_id else [vente]
    carte = sum(v.montant_carte for v in ventes_payees)
    return render(request, "stock/corriger_paiement.html", {
        "ventes": ventes_payees, "total": sum(v.chiffre_affaires for v in ventes_payees), "carte": carte,
        "a_corriger": sum(v.chiffre_affaires for v in ventes_payees) - carte,
        "especes": sum(v.montant_especes for v in ventes_payees), "cb": sum(v.montant_cb for v in ventes_payees),
        "vente": vente, "erreur": erreur, "next": request.GET.get("next") or request.POST.get("next", ""),
    })


@admin_required
@require_POST
def annuler_vente(request, pk):
    vente = get_object_or_404(Vente, pk=pk)
    services.annuler_vente(vente.pk)
    messages.success(request, f"Vente annulée, stock de « {vente.reference} » rétabli.")
    return redirect("ventes")


def _mois_courant(param):
    try:
        return datetime.datetime.strptime(param, "%Y-%m").date()
    except (TypeError, ValueError):
        return timezone.localdate().replace(day=1)


def _mois_suivant(d):
    return (d.replace(day=28) + datetime.timedelta(days=4)).replace(day=1)


def _taux(marge, ca):
    return (marge / ca * 100) if ca else None


@admin_required
def marge(request):
    debut = _mois_courant(request.GET.get("mois"))
    fin = _mois_suivant(debut)
    tz = timezone.get_current_timezone()
    start = datetime.datetime.combine(debut, datetime.time.min, tzinfo=tz)
    end = datetime.datetime.combine(fin, datetime.time.min, tzinfo=tz)
    ventes_mois = Vente.objects.filter(date__gte=start, date__lt=end)

    totaux = ventes_mois.aggregate(
        ca=Sum(CA), cout=Sum(COUT), remises=Sum(REMISE), pieces=Sum("quantite"),
        pieces_soldees=Sum("quantite", filter=Q(remise_pct__gt=0)),
    )
    ca = totaux["ca"] or Decimal(0)
    cout = totaux["cout"] or Decimal(0)

    par_reference = (
        ventes_mois.values("reference__modele__nom")
        .annotate(pieces=Sum("quantite"), ca=Sum(CA), cout=Sum(COUT))
        .annotate(marge=ExpressionWrapper(F("ca") - F("cout"), output_field=MONEY))
        .order_by("-marge")
    )
    for r in par_reference:
        r["taux"] = _taux(r["marge"], r["ca"])
        r["taux_marge"] = _taux(r["marge"], r["cout"])

    par_canal = []
    for valeur, libelle in Vente.Canal.choices:
        t = ventes_mois.filter(canal=valeur).aggregate(ca=Sum(CA), cout=Sum(COUT), pieces=Sum("quantite"))
        ca_canal = t["ca"] or Decimal(0)
        marge_canal = ca_canal - (t["cout"] or Decimal(0))
        par_canal.append(
            {"libelle": libelle, "pieces": t["pieces"] or 0, "ca": ca_canal, "marge": marge_canal,
             "taux": _taux(marge_canal, ca_canal), "taux_marge": _taux(marge_canal, t["cout"] or Decimal(0))}
        )

    debut_historique = debut.replace(year=debut.year - 1)
    historique = (
        Vente.objects.filter(
            date__gte=datetime.datetime.combine(debut_historique, datetime.time.min, tzinfo=tz), date__lt=end
        )
        .annotate(mois=TruncMonth("date", tzinfo=tz))
        .values("mois")
        .annotate(ca=Sum(CA), cout=Sum(COUT))
        .annotate(marge=ExpressionWrapper(F("ca") - F("cout"), output_field=MONEY))
        .order_by("-mois")
    )
    for h in historique:
        h["taux"] = _taux(h["marge"], h["ca"])
        h["taux_marge"] = _taux(h["marge"], h["cout"])

    precedent = (debut - datetime.timedelta(days=1)).replace(day=1)
    return render(
        request,
        "stock/marge.html",
        {
            "debut": debut,
            "ca": ca,
            "cout": cout,
            "marge": ca - cout,
            # Taux de marque = marge ÷ prix de vente ; taux de marge = marge ÷ coût d'achat.
            "taux": _taux(ca - cout, ca),
            "taux_marge": _taux(ca - cout, cout),
            "pieces": totaux["pieces"] or 0,
            "remises": totaux["remises"] or Decimal(0),
            "pieces_soldees": totaux["pieces_soldees"] or 0,
            "par_reference": par_reference,
            "par_canal": par_canal,
            "historique": historique,
            "precedent": precedent.strftime("%Y-%m"),
            "suivant": fin.strftime("%Y-%m") if fin <= timezone.localdate() else None,
        },
    )


@login_required
def cartes_cadeaux(request):
    """Vendre une carte cadeau, retrouver une carte par son numéro, voir les cartes en cours."""
    q = request.GET.get("q", "").strip()
    if q:
        numero = services.normaliser_numero(q)
        carte = CarteCadeau.objects.filter(numero=numero).first() if numero else None
        if carte:
            return redirect("carte_cadeau", pk=carte.pk)
        messages.error(request, f"Aucune carte cadeau n° {numero or q}.")
        return redirect("cartes_cadeaux")
    erreur = None
    if request.method == "POST":
        try:
            carte = services.vendre_carte(_decimal(request.POST.get("montant")), request.user,
                                          request.POST.get("paiement", ""), _decimal(request.POST.get("montant_especes")))
        except services.PaiementInvalide as e:
            erreur = str(e)
        except ArithmeticError:
            erreur = "Montant invalide."
        else:
            montant = formats.number_format(carte.montant_initial, 2, use_l10n=True)
            messages.success(request, format_html(
                "Carte cadeau de {} € vendue. Écrivez sur la carte : <strong>{}</strong> — valable jusqu'au "
                "<strong>{}</strong>.", montant, carte.numero, f"{carte.valable_jusqu_au:%d/%m/%Y}"))
            return redirect("carte_cadeau", pk=carte.pk)
    aujourd_hui = timezone.localdate()
    valides = CarteCadeau.objects.filter(annulee_le__isnull=True, valable_jusqu_au__gte=aujourd_hui)
    en_cours = valides.filter(solde__gt=0).select_related("vendeur").order_by("valable_jusqu_au", "numero")
    expirees = (CarteCadeau.objects.filter(annulee_le__isnull=True, valable_jusqu_au__lt=aujourd_hui, solde__gt=0)
                .order_by("-valable_jusqu_au")[:50])
    return render(request, "stock/cartes_cadeaux.html", {
        "en_cours": en_cours, "total_en_cours": en_cours.aggregate(t=Sum("solde"))["t"] or Decimal(0),
        "expirees": expirees, "erreur": erreur, "donnees": request.POST,
        "dernieres": CarteCadeau.objects.select_related("vendeur")[:20],
    })


@admin_required
@require_POST
def offrir_carte(request):
    try:
        carte = services.offrir_carte(_decimal(request.POST.get("montant")), request.user, request.POST.get("motif"))
    except services.PaiementInvalide as e:
        messages.error(request, str(e))
        return redirect("cartes_cadeaux")
    except ArithmeticError:
        messages.error(request, "Montant invalide.")
        return redirect("cartes_cadeaux")
    montant = formats.number_format(carte.montant_initial, 2, use_l10n=True)
    messages.success(request, format_html(
        "Carte cadeau de {} € offerte. Écrivez sur la carte : <strong>{}</strong> — valable jusqu'au "
        "<strong>{}</strong>.", montant, carte.numero, f"{carte.valable_jusqu_au:%d/%m/%Y}"))
    return redirect("carte_cadeau", pk=carte.pk)


@login_required
def carte_cadeau(request, pk):
    carte = get_object_or_404(CarteCadeau.objects.select_related("vendeur", "annulee_par"), pk=pk)
    return render(request, "stock/carte_cadeau.html", {
        "carte": carte, "mouvements": carte.mouvements.select_related("utilisateur"),
        "annulable": not carte.annulee_le and not carte.mouvements.exists(),
    })


@admin_required
@require_POST
def annuler_carte(request, pk):
    try:
        carte, caisse_deja_videe = services.annuler_carte(pk, request.user)
    except services.CarteInvalide as e:
        messages.error(request, str(e))
    else:
        messages.success(request, f"Carte cadeau {carte} annulée : son montant ne compte plus dans la caisse.")
        if caisse_deja_videe:
            messages.warning(request, "Des espèces ont été récupérées depuis la vente de cette carte : "
                                      "le montant théorique en caisse a changé. Vérifiez la caisse.")
    return redirect("carte_cadeau", pk=pk)
