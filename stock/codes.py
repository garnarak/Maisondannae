"""Codes-barres : codes internes, lecture des scans, recherche d'articles et dessin EAN.

Un article porte soit le code du fournisseur (scanné une fois pour l'attribuer), soit un code
interne au format EAN-8, court et donc bien lisible sur une petite étiquette. Les EAN-8 commençant
par 2 sont réservés par la norme GS1 à l'usage interne des magasins : ils ne peuvent pas être
confondus avec le code d'un fabricant.
"""

import datetime
import re
import unicodedata

from django.db import transaction
from django.utils import timezone

from .models import Ajustement, Reference

PREFIXE_INTERNE = "2"  # suivi du numéro de la variante sur 6 chiffres, puis de la clé

# Rangée des chiffres d'un clavier français : un lecteur réglé en clavier américain y tape
# « &é"'( » au lieu de « 12345 » (« - » et « _ » sur PC, « § » et « ! » sur Mac et iPad).
AZERTY = str.maketrans("&é\"'(-è_çà§!É", "1234567890682")
_TOUT_AZERTY = re.compile(r"^[&é\"'(\-è_çà§!É]{8,}$")


class CodeInvalide(Exception):
    pass


def cle_ean(chiffres):
    """Clé de contrôle d'un EAN/UPC, à partir des chiffres qui la précèdent."""
    total = sum(int(c) * (3 if i % 2 == 0 else 1) for i, c in enumerate(reversed(chiffres)))
    return str((10 - total % 10) % 10)


def ean_valide(code):
    return bool(re.fullmatch(r"[0-9]{8}|[0-9]{12,13}", code)) and cle_ean(code[:-1]) == code[-1]


def normaliser(code):
    code = "".join(str(code or "").split())
    if _TOUT_AZERTY.match(code):
        code = code.translate(AZERTY)
    code = code.upper()
    if len(code) == 12 and ean_valide(code):
        code = "0" + code  # UPC-A : même code que l'EAN-13 précédé d'un zéro
    return code


def ressemble_a_un_code(texte):
    code = normaliser(texte)
    return len(code) >= 8 and " " not in texte.strip() and sum(c.isdigit() for c in code) >= len(code) / 2


def code_interne(reference_id):
    base = f"{PREFIXE_INTERNE}{reference_id:06d}"
    return base + cle_ean(base)


def _variante_du_code_interne(code):
    if len(code) == 8 and code.startswith(PREFIXE_INTERNE) and ean_valide(code):
        return int(code[1:7])
    return None


def trouver(code):
    """Variante correspondant à un scan : code-barres, code interne ou SKU. Un code interne déjà
    imprimé reste reconnu même si le code du fournisseur l'a remplacé ensuite."""
    normal = normaliser(code)
    if not normal:
        return None
    refs = Reference.objects.select_related("modele", "couleur", "categorie")
    ref = refs.filter(code_barres=normal).first()
    if ref is None:
        numero = _variante_du_code_interne(normal)
        ref = refs.filter(pk=numero).first() if numero else None
    return ref or refs.filter(sku__iexact=str(code).strip()).first()


@transaction.atomic
def attribuer(reference_id, code, utilisateur):
    """Attribue à une variante le code du fournisseur. Remplacer un code fournisseur déjà
    attribué est réservé aux administrateurs."""
    code = normaliser(code)
    ref = Reference.objects.select_for_update().get(pk=reference_id)
    if ref.code_barres == code:
        return ref
    if len(code) < 4 or len(code) > 40:
        raise CodeInvalide("Code-barres trop court ou trop long : scannez-le de nouveau.")
    if code.isdigit() and len(code) == 13 and not ean_valide(code):
        raise CodeInvalide(f"Le code {code} contient une erreur de lecture ou de saisie : scannez-le de nouveau.")
    numero = _variante_du_code_interne(code)
    if numero is not None and numero != ref.pk:
        raise CodeInvalide(f"Le code {code} est un code interne réservé à un autre article.")
    autre = Reference.objects.filter(code_barres=code).exclude(pk=ref.pk).first()
    if autre:
        raise CodeInvalide(
            f"Le code {code} est déjà attribué à « {autre} ». Si le fournisseur met le même code sur "
            "plusieurs tailles ou couleurs, utilisez plutôt un code interne pour chacune."
        )
    if ref.code_barres and not ref.a_code_interne and not utilisateur.is_admin:
        raise CodeInvalide("Cet article a déjà un code fournisseur : seul un administrateur peut le remplacer.")
    ref.code_barres = code
    ref.save(update_fields=["code_barres", "modifie_le"])
    return ref


@transaction.atomic
def generer(references):
    """Donne un code interne aux variantes qui n'ont aucun code. Renvoie le nombre de codes créés."""
    ids = list(references.filter(code_barres__isnull=True).values_list("pk", flat=True))
    for pk in ids:
        Reference.objects.filter(pk=pk, code_barres__isnull=True).update(code_barres=code_interne(pk))
    return len(ids)


# --- Recherche -----------------------------------------------------------------------------------

def _simple(texte):
    texte = unicodedata.normalize("NFKD", str(texte or "").replace("œ", "oe").replace("Œ", "oe"))
    return "".join(c for c in texte if not unicodedata.combining(c)).lower()


def rechercher(q):
    """Identifiants des variantes contenant tous les mots cherchés, dans n'importe quel ordre et
    sans tenir compte des accents : nom, taille, couleur, catégorie, SKU ou code-barres."""
    ref = trouver(q)
    if ref:
        return [ref.pk]
    mots = _simple(q).split()
    trouves = []
    for pk, *champs in Reference.objects.values_list("pk", "designation", "categorie__nom", "sku", "code_barres"):
        texte = _simple(" ".join(c for c in champs if c))
        jetons = set(re.split(r"[^a-z0-9]+", texte))
        # Un mot d'une ou deux lettres est une taille (« M ») : il doit correspondre en entier.
        if all(m in jetons if len(m) <= 2 else m in texte for m in mots):
            trouves.append(pk)
    return trouves


def recus_recemment(jours=7):
    """{variante: pièces reçues} sur les derniers jours."""
    recus = {}
    depuis = timezone.now() - datetime.timedelta(days=jours)
    for pk, n in Ajustement.objects.filter(
        motif=Ajustement.Motif.REASSORT, variation__gt=0, date__gte=depuis
    ).values_list("reference_id", "variation"):
        recus[pk] = recus.get(pk, 0) + n
    return recus


# --- Dessin EAN-8 et EAN-13 ----------------------------------------------------------------------

_L = ["0001101", "0011001", "0010011", "0111101", "0100011", "0110001", "0101111", "0111011", "0110111", "0001011"]
_PARITES = ["LLLLLL", "LLGLGG", "LLGGLG", "LLGGGL", "LGLLGG", "LGGLLG", "LGGGLL", "LGLGLG", "LGLGGL", "LGGLGL"]


def modules_ean(code):
    """Les modules (0 = blanc, 1 = noir) d'un EAN-8 (67) ou d'un EAN-13 (95)."""
    droite = [m.translate(str.maketrans("01", "10")) for m in _L]
    if len(code) == 8:
        return f"101{''.join(_L[int(c)] for c in code[:4])}01010{''.join(droite[int(c)] for c in code[4:])}101"
    gauche = "".join(
        _L[int(c)] if p == "L" else droite[int(c)][::-1] for c, p in zip(code[1:7], _PARITES[int(code[0])])
    )
    return f"101{gauche}01010{''.join(droite[int(c)] for c in code[7:])}101"


def dessin_ean(code):
    """Largeur totale et barres noires [(position, largeur)] en modules, marges blanches comprises
    (7 modules de chaque côté pour un EAN-8 ; 11 et 7 pour un EAN-13). None si le code n'est ni
    un EAN-8 ni un EAN-13 (code fournisseur d'un autre format)."""
    if not (len(code or "") in (8, 13) and ean_valide(code)):
        return None
    modules, marge = modules_ean(code), 7 if len(code) == 8 else 11
    return {
        "largeur": marge + len(modules) + 7,
        "barres": [(marge + m.start(), len(m.group())) for m in re.finditer("1+", modules)],
    }
