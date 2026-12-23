"""Production settings for deployments outside the source directory."""

from .settings import *


DEBUG = False

SECRET_KEY = os.environ.get(
    "SECRET_KEY",
    "41wmeVGEKdurlzGzNgYRdhDCOtnmYfA2Wg7Wos90lM36-6BSbzgHWtkXPGOioxsio4ZS0K8-jA0yMve74IDAfg"
)

ALLOWED_HOSTS = ["*"]

CSRF_TRUSTED_ORIGINS = [
    "https://*.sslip.io",
    "https://*.duckdns.org",
    "https://fkalpha.duckdns.org",
    "https://kulup.130-61-177-72.sslip.io",
    "https://kulupyonetim.130-61-177-72.sslip.io",
    "http://130.61.177.72",
]

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": os.environ.get("SQLITE_DB_PATH", "/home/ozz1/database/alpha.sqlite3"),
    }
}

SECURE_BROWSER_XSS_FILTER = True
SECURE_CONTENT_TYPE_NOSNIFF = True
X_FRAME_OPTIONS = "DENY"
SECURE_SSL_REDIRECT = False
SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
