"""Rate-limiting partagé (slowapi).

Importé par main.py pour installer le middleware et par les routes pour appliquer
des limites par endpoint. Si slowapi n'est pas installé (ancien environnement),
on expose un limiter no-op pour éviter de casser l'app.
"""

from __future__ import annotations

import hmac
import ipaddress
import logging
import os

logger = logging.getLogger(__name__)


class _NoopLimiter:
    """Limiter de secours : laisse passer tout, log un warning au premier appel."""

    _warned = False

    def limit(self, _spec: str):
        def _decorator(func):
            return func

        return _decorator

    def exempt(self, func):
        return func

    def _warn_once(self) -> None:
        if not self._warned:
            logger.warning(
                "slowapi non installé — rate-limiting désactivé. "
                "Installe slowapi (pip install slowapi) pour réactiver."
            )
            self._warned = True


try:
    from slowapi import Limiter
    from slowapi.errors import RateLimitExceeded
    from slowapi.middleware import SlowAPIMiddleware
    from slowapi.util import get_remote_address

    SLOWAPI_AVAILABLE = True
except Exception:  # pragma: no cover — environnement sans slowapi
    SLOWAPI_AVAILABLE = False
    RateLimitExceeded = Exception  # type: ignore[assignment,misc]
    SlowAPIMiddleware = None  # type: ignore[assignment]

    def get_remote_address(_request):  # type: ignore[no-redef]
        return "anonymous"


def _trusted_app(request) -> bool:
    """Le serveur d'une de nos apps (Débloque-moi…), reconnu à sa clé S2S."""
    from routes.s2s import _load_s2s_keys

    given = (request.headers.get("x-api-key") or "").strip().encode()
    return bool(given) and any(hmac.compare_digest(given, k.encode()) for k in _load_s2s_keys())


def _identifier(request) -> str:
    """Qui compte dans la limite : l'élève connecté, sinon son adresse IP.

    Le site appelle auth-api depuis son propre serveur : sans cela, tous ses
    élèves partageraient une seule limite. Le jeton est vérifié (signature et
    date), un faux jeton retombe donc sur l'IP. Avant la connexion, le site
    transmet l'IP de l'élève (``X-Client-Ip``), crue seulement avec sa clé S2S.
    """
    from security import decode_token

    auth = request.headers.get("authorization") or ""
    if auth.startswith("Bearer "):
        try:
            sub = (decode_token(auth[7:].strip()) or {}).get("sub")
        except Exception:
            sub = None
        if sub:
            return f"user:{sub}"
    forwarded = (request.headers.get("x-client-ip") or "").strip()
    if forwarded and _trusted_app(request):
        try:
            return f"ip:{ipaddress.ip_address(forwarded)}"
        except ValueError:
            pass
    return f"ip:{get_remote_address(request)}"


def _default_limit() -> str:
    # Lu à chaque appel : le fichier .env est chargé après l'import de ce module.
    return os.getenv("RATE_LIMIT_DEFAULT", "").strip() or "120/minute"


def _build_limiter():
    if not SLOWAPI_AVAILABLE:
        return _NoopLimiter()
    return Limiter(key_func=_identifier, default_limits=[_default_limit], headers_enabled=True)


limiter = _build_limiter()


def install_rate_limiter(app) -> None:
    """Attache le limiter à l'app FastAPI (à appeler depuis main.py)."""
    if not SLOWAPI_AVAILABLE:
        logger.warning(
            "slowapi non installé — endpoints sensibles non protégés contre le brute-force."
        )
        return
    app.state.limiter = limiter

    class _Middleware(SlowAPIMiddleware):
        async def dispatch(self, request, call_next):
            # Débits et remboursements demandés par nos serveurs, pour tous les
            # élèves à la fois : pas de limite. Une mauvaise clé reste limitée.
            if request.url.path.startswith("/s2s/") and _trusted_app(request):
                return await call_next(request)
            return await super().dispatch(request, call_next)

    app.add_middleware(_Middleware)

    from fastapi import Request
    from fastapi.responses import JSONResponse

    @app.exception_handler(RateLimitExceeded)
    async def _rl_handler(_request: Request, exc: RateLimitExceeded):
        return JSONResponse(
            status_code=429,
            content={
                "detail": "Trop de requêtes — réessaie dans un instant.",
                "limit": str(exc.detail) if hasattr(exc, "detail") else None,
            },
        )
