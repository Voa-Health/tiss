"""Aplica os níveis de acesso e a cota diária."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import urllib.request
from collections.abc import Callable
from functools import partial
from typing import Any

from .._requisicao_segura import abrir
from ._context import CallContext
from ._keys import ANONYMOUS_LIMIT, KEYS_URL, TIER_LIMITS, UNLIMITED_TIER, Access
from ._ops_schemas import Op
from ._service import configured

Counter = Callable[[str, int], int]
_counter: Counter | None = None
_ANONYMOUS_OPERATIONS = ("sandbox_", "lista_de_espera")
_CLOUD_GUIA = "tiss_cloud_guia"
_PAYMENT_REQUIRED_CODE = 10190002


def _redis(key: str, ttl: int, *, strict: bool = False) -> int:
    request = urllib.request.Request(
        f"{os.environ['KV_REST_API_URL'].rstrip('/')}/pipeline",
        data=json.dumps([["INCR", key], ["EXPIRE", key, ttl]]).encode(),
        headers={
            "Authorization": f"Bearer {os.environ['KV_REST_API_TOKEN']}",
            "Content-Type": "application/json",
        },
    )
    with abrir(request, timeout=2) as response:
        results = json.load(response)
        if not strict:
            return int(results[0]["result"])
        increment, expiration = results
        used, expires = increment["result"], expiration["result"]
        if type(used) is not int or used < 1 or type(expires) is not int or expires != 1:
            raise ValueError("Resposta inválida do contador.")
        return used


def _kv_configured() -> bool:
    return bool(os.environ.get("KV_REST_API_URL") and os.environ.get("KV_REST_API_TOKEN"))


def set_counter(counter: Counter | None) -> None:
    global _counter  # noqa: PLW0603
    _counter = counter


def seconds_until_reset() -> int:
    return _seconds_until_reset(dt.datetime.now(dt.timezone.utc))


def _seconds_until_reset(now: dt.datetime) -> int:
    tomorrow = dt.datetime.combine(now.date() + dt.timedelta(days=1), dt.time(), dt.timezone.utc)
    return int((tomorrow - now).total_seconds()) + 1


def _key(subject: str, day: dt.date) -> str:
    return f"tiss:{day.isoformat()}:{hashlib.sha256(subject.encode()).hexdigest()[:32]}"


def _denied(status: int, code: str, message: str, link: str) -> tuple[int, dict[str, Any]]:
    return status, {"erro": {"codigo": code, "mensagem": message, "link": link}}


def _unavailable() -> tuple[int, dict[str, Any]]:
    return _denied(503, "cota_indisponivel", "Contagem diária indisponível.", KEYS_URL)


def admit(
    op_name: str, ctx: CallContext, scope: str | None = None
) -> tuple[int, dict[str, Any]] | None:
    """Devolva a recusa da chamada, ou `None` quando ela cabe no escopo e no nível."""
    access = ctx.access
    # O modo local e instalações sem backend não dependem de chaves.
    if ctx.local:
        return None
    backend = configured()
    if ctx.hosted and (not backend or ctx.auth_unavailable):
        return _unavailable()
    if not backend:
        return None
    if access is None and not op_name.startswith(_ANONYMOUS_OPERATIONS):
        return _denied(
            401, "chave_obrigatoria", "Esta operação exige chave da organização.", KEYS_URL
        )
    if access is not None and scope is not None and scope not in access.scopes:
        return _denied(403, "escopo_ausente", f"A chave não tem o escopo {scope}.", KEYS_URL)
    if access is not None and access.tier == UNLIMITED_TIER:
        return None
    kv = _kv_configured()
    if ctx.hosted and not kv:
        return _unavailable()
    counter = _counter
    if counter is None and kv:
        counter = partial(_redis, strict=ctx.hosted)
    if counter is None:
        return None
    if access is None:
        subject, limit = f"ip:{ctx.client_ip}", ANONYMOUS_LIMIT
    else:
        subject, limit = f"org:{access.org}", TIER_LIMITS[access.tier]
    try:
        now = dt.datetime.now(dt.timezone.utc)
        used = counter(_key(subject, now.date()), _seconds_until_reset(now))
        if ctx.hosted and (type(used) is not int or used < 1):
            return _unavailable()
    except (OSError, ValueError, LookupError, TypeError):
        return _unavailable()
    except Exception:
        if not ctx.hosted:
            raise
        return _unavailable()
    if used > limit:
        message = (
            f"Limite de {limit} chamadas por dia atingido. Veja o uso e a cobrança no console."
        )
        return _denied(429, "limite_diario", message, KEYS_URL)
    return None


def payment_required(op: Op, access: Access | None) -> tuple[int, dict[str, Any]] | None:
    """Devolva o 402 do backend quando a op é paga e a org não tem meio de pagamento."""
    billing = access.billing if access is not None else None
    if (
        not op.paid
        or billing is None
        or not billing.enforced
        or billing.payment_method_active
        or (op.usage_kind == _CLOUD_GUIA and billing.cloud_free_remaining > 0)
    ):
        return None
    return 402, {
        "code": _PAYMENT_REQUIRED_CODE,
        "error_name": "PAYMENT_REQUIRED",
        "error": "Cadastre uma forma de pagamento para usar este módulo.",
        "status": 402,
        "metadata": {"billing_url": billing.billing_url},
    }


__all__ = ["admit", "payment_required", "seconds_until_reset", "set_counter"]
