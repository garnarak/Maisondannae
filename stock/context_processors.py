from django.conf import settings

from . import panier


def app_version(request):
    return {"APP_VERSION": settings.APP_VERSION}


def pieces_au_panier(request):
    """Nombre affiché à côté de l'onglet Panier."""
    session = getattr(request, "session", None)
    return {"pieces_au_panier": panier.nombre_de_pieces(session) if session is not None else 0}

