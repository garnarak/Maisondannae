"""Paramètres Django. Tout ce qui varie entre développement et production vient des variables d'environnement."""

import os
from pathlib import Path

import dj_database_url

BASE_DIR = Path(__file__).resolve().parent.parent

# Version affichée dans l'application. À mettre à jour à chaque version publiée (voir CHANGELOG.md).
APP_VERSION = "2.5.0"

DEBUG = os.environ.get("DJANGO_DEBUG", "1") == "1"
SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY", "dev-only-insecure-key" if DEBUG else None)
if not SECRET_KEY:
    raise RuntimeError("DJANGO_SECRET_KEY doit être défini en production.")

ALLOWED_HOSTS = [h for h in os.environ.get("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1").split(",") if h]
# Render fournit l'adresse publique du service dans cette variable.
if os.environ.get("RENDER_EXTERNAL_HOSTNAME"):
    ALLOWED_HOSTS.append(os.environ["RENDER_EXTERNAL_HOSTNAME"])
CSRF_TRUSTED_ORIGINS = [o for o in os.environ.get("DJANGO_CSRF_TRUSTED_ORIGINS", "").split(",") if o]

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.humanize",
    "stock",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "stock.middleware.ControleShopifyQuotidien",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "stock.context_processors.app_version",
                "stock.context_processors.pieces_au_panier",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"

# SQLite en local ; en production, DATABASE_URL=postgres://...
DATABASES = {
    "default": dj_database_url.config(default=f"sqlite:///{BASE_DIR / 'db.sqlite3'}", conn_max_age=600)
}

AUTH_USER_MODEL = "stock.User"
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]
LOGIN_URL = "login"
LOGIN_REDIRECT_URL = "stock_list"
LOGOUT_REDIRECT_URL = "login"

LANGUAGE_CODE = "fr-fr"
TIME_ZONE = "Europe/Paris"
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STATICFILES_DIRS = [BASE_DIR / "static"]
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {
        "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"
        if DEBUG
        else "whitenoise.storage.CompressedManifestStaticFilesStorage"
    },
}

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

if not DEBUG:
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    SECURE_SSL_REDIRECT = os.environ.get("DJANGO_SECURE_SSL_REDIRECT", "1") == "1"
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True

# Alertes par e-mail : en production, chaque erreur du site envoie un e-mail aux
# administrateurs listés dans DJANGO_ADMINS (adresses séparées par des virgules).
# Sans DJANGO_ADMINS ni DJANGO_EMAIL_HOST, aucun e-mail n'est envoyé.
ADMINS = [(adresse.strip(), adresse.strip()) for adresse in os.environ.get("DJANGO_ADMINS", "").split(",") if adresse.strip()]
EMAIL_HOST = os.environ.get("DJANGO_EMAIL_HOST", "")
EMAIL_PORT = int(os.environ.get("DJANGO_EMAIL_PORT", "587"))
EMAIL_HOST_USER = os.environ.get("DJANGO_EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = os.environ.get("DJANGO_EMAIL_HOST_PASSWORD", "")
EMAIL_USE_TLS = os.environ.get("DJANGO_EMAIL_USE_TLS", "1") == "1"
EMAIL_TIMEOUT = 10
SERVER_EMAIL = DEFAULT_FROM_EMAIL = os.environ.get("DJANGO_EMAIL_FROM", EMAIL_HOST_USER or "webmaster@localhost")
EMAIL_SUBJECT_PREFIX = "[Maison d'Annaé] "
if not EMAIL_HOST:
    EMAIL_BACKEND = "django.core.mail.backends.console.EmailBackend"

# Journal : les erreurs apparaissent toujours dans les journaux Render, et partent par
# e-mail aux administrateurs quand le site tourne en production.
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "filters": {"production": {"()": "django.utils.log.RequireDebugFalse"}},
    "handlers": {
        "console": {"class": "logging.StreamHandler"},
        "email_admins": {
            "level": "ERROR",
            "filters": ["production"],
            "class": "django.utils.log.AdminEmailHandler",
        },
    },
    "loggers": {
        "django": {"handlers": ["console"], "level": "INFO"},
        "django.request": {"handlers": ["console", "email_admins"], "level": "ERROR", "propagate": False},
    },
}

# Couplage Shopify (désactivé tant que SHOPIFY_SHOP n'est pas renseigné). La clé d'accès ne
# vient que des variables d'environnement de Render, jamais du code.
SHOPIFY_SHOP = os.environ.get("SHOPIFY_SHOP", "")  # ex. pvwcah-c9.myshopify.com
SHOPIFY_API_VERSION = os.environ.get("SHOPIFY_API_VERSION", "2026-07")
# Soit un jeton d'accès Admin API (application personnalisée « shpat_… »)…
SHOPIFY_ACCESS_TOKEN = os.environ.get("SHOPIFY_ACCESS_TOKEN", "")
# … soit l'identifiant et le secret d'une application du Dev Dashboard (jeton obtenu automatiquement).
SHOPIFY_CLIENT_ID = os.environ.get("SHOPIFY_CLIENT_ID", "")
SHOPIFY_CLIENT_SECRET = os.environ.get("SHOPIFY_CLIENT_SECRET", "")
# Secret de signature des notifications (webhooks) ; par défaut, le secret de l'application.
SHOPIFY_WEBHOOK_SECRET = os.environ.get("SHOPIFY_WEBHOOK_SECRET", "") or SHOPIFY_CLIENT_SECRET
# Emplacement Shopify dont on met à jour le stock ; vide = le premier emplacement de la boutique.
SHOPIFY_LOCATION_ID = os.environ.get("SHOPIFY_LOCATION_ID", "")
# Envois vers Shopify en tâche de fond (les tests les font tout de suite).
SHOPIFY_EN_ARRIERE_PLAN = True
# Contrôle quotidien des écarts entre l'outil et Shopify, lancé à la première page vue de la
# journée (« 0 » pour le désactiver, par exemple si une tâche planifiée Render s'en charge).
SHOPIFY_CONTROLE_QUOTIDIEN = os.environ.get("SHOPIFY_CONTROLE_QUOTIDIEN", "1") == "1"
# Avant de corriger une quantité, le contrôle attend puis relit Shopify : une commande en ligne
# en cours de traitement n'est ainsi jamais prise pour un écart (secondes).
SHOPIFY_DELAI_CONFIRMATION = 60
