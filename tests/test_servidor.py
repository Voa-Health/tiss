"""Testes da API, do servidor MCP e da operadora simulada."""

from __future__ import annotations

import asyncio
import csv
import datetime as dt
import http.client
import http.server
import io
import json
import logging
import os
import re
import socket
import sqlite3
import sys
import threading
import time
import urllib.request
import zipfile
from copy import deepcopy
from importlib.metadata import PackageNotFoundError
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.client.streamable_http import streamablehttp_client
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager

import tiss
from scripts._manutencao_ans import _DOMINIOS_GENERICOS
from scripts._manutencao_dtiss import bake_dtiss
from tiss import _requisicao_segura, dominio, examples, operadoras, referencia, sandbox
from tiss import sandbox as sandbox_module
from tiss.__main__ import _org_secret, _send_map
from tiss._glosa import glosa
from tiss._requisicao_segura import RedirecionamentoMesmaOrigem, RedirecionamentoRecusado
from tiss.sandbox import _GLOSAS, SandboxError, demonstrativo, enviar_lote
from tiss.server import (
    _docs,
    _keys,
    _oauth,
    _ops,
    _published_rules,
    _quota,
    _rejection_map,
    _service,
    _usage,
)
from tiss.server._context import CallContext
from tiss.server._docs import search_docs
from tiss.server._http import create_app
from tiss.server._keys import ANONYMOUS_LIMIT, LIMITS
from tiss.server._mcp import OPEN_DATA_RESOURCES, OPEN_DATA_TOOLS
from tiss.server._ops import OPS, _docs_corpus, call, token_estimate
from tiss.server._ops_schemas import PAID_KINDS, Op, _object
from tiss.server._prompts import PROMPTS
from tiss.server._quota import set_counter
from tiss.server._service import ServiceError, post, set_transport
from tiss.server._telemetry import _deliver, set_sink
from tiss.tuss import lookup, search

ROOT = Path(__file__).resolve().parents[1]
HTTP_OK = 200
HTTP_ACCEPTED = 202
HTTP_FOUND = 302
HTTP_UNAUTHORIZED = 401
HTTP_PAYMENT_REQUIRED = 402
HTTP_FORBIDDEN = 403
HTTP_NOT_FOUND = 404
HTTP_CONTENT_TOO_LARGE = 413
HTTP_TOO_MANY = 429
HTTP_UNPROCESSABLE = 422
HTTP_UNAVAILABLE = 503
PROTOCOL_NUMBER_LENGTH = 12


def _check_request_body_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TISS_MAX_BODY_BYTES", "16")

    async def check() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app()), base_url="http://test"
        ) as client:
            for path, content_type in (
                ("/v1/validate", "application/xml"),
                ("/v1/validate", "application/json"),
                ("/mcp", "application/json"),
                ("/mcp/open-data", "application/json"),
            ):

                async def chunks() -> Any:
                    yield b"x" * 16
                    yield b"\xff"
                    pytest.fail("O corpo continuou sendo lido após ultrapassar o limite.")

                response = await client.post(
                    path,
                    content=chunks(),
                    headers={"Content-Type": content_type, "Content-Length": "16"},
                )
                assert response.status_code == HTTP_CONTENT_TOO_LARGE
                assert response.json()["erro"]["codigo"] == "corpo_muito_grande"

            response = await client.get("/v1/limits")
            assert response.status_code == HTTP_OK

    asyncio.run(check())


def _check_mcp_body_budget(monkeypatch):
    monkeypatch.delenv("TISS_MAX_BODY_BYTES", raising=False)
    monkeypatch.delenv("TISS_BACKEND_URL", raising=False)
    calls = []
    dispatch = StreamableHTTPSessionManager.handle_request

    async def tracked(manager, scope, receive, send):
        calls.append(scope["path"])
        await dispatch(manager, scope, receive, send)

    monkeypatch.setattr(StreamableHTTPSessionManager, "handle_request", tracked)
    limit = 4 * 1024**2
    request = b'{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    app = create_app()

    async def check():
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client,
        ):
            for path in ("/mcp", "/mcp/open-data"):

                async def chunks(overflow):
                    yield request
                    yield b" " * (limit - len(request))
                    if overflow:
                        yield b" "
                        pytest.fail("Leitura após exceder o orçamento.")

                calls.clear()
                response = await client.post(path, content=chunks(True), headers=headers)
                assert "content-length" not in response.request.headers
                assert response.status_code == HTTP_CONTENT_TOO_LARGE
                assert not calls
                response = await client.post(path, content=chunks(False), headers=headers)
                assert response.status_code == HTTP_OK
                assert response.json()["result"]["tools"]
                assert calls == [path]

            lote = tiss.parse_lote(examples.load("lote-valido"))
            sample = lote["guias"][0]
            lote["guias"] = []
            for index in range(100):
                guia = deepcopy(sample)
                guia["cabecalho_guia"]["numero_guia_prestador"] = f"{index + 1:06}"
                item = guia["procedimentos_executados"][0]
                guia["procedimentos_executados"] = [
                    {**item, "sequencial_item": index + 1} for index in range(50)
                ]
                for field, value in guia["valor_total"].items():
                    guia["valor_total"][field] = str(float(value) * 50)
                lote["guias"].append(guia)
            xml = tiss.build_lote(lote).decode()
            response = await client.post(
                "/mcp",
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "tiss_validate", "arguments": {"xml": xml}},
                },
            )
            assert response.json()["result"]["structuredContent"]["valid"]

    asyncio.run(check())


def _check_mcp_resource_admission(tiss_service: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    tiss_service.add_key("sk_voa_no_scopes", scopes=["tiss:build"])
    counter_calls: list[str] = []
    monkeypatch.setattr(_quota, "_counter", lambda key, ttl: counter_calls.append(key) or 1)
    with TestClient(create_app()) as client:

        def request(
            method: str, params: dict[str, Any], key: str | None = None, path: str = "/mcp"
        ) -> Any:
            headers = {"Accept": "application/json, text/event-stream"}
            if key is not None:
                headers["Authorization"] = f"Bearer {key}"
            response = client.post(
                path,
                headers=headers,
                json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
            )
            assert response.status_code == HTTP_OK
            return response.json()

        params = {"uri": "tiss://sadt/catalogo"}
        assert request("resources/list", {})["result"]["resources"]
        assert request("resources/read", params)["error"]["code"] == HTTP_UNAUTHORIZED
        assert (
            request("resources/read", params, "sk_voa_no_scopes")["error"]["code"] == HTTP_FORBIDDEN
        )
        assert not counter_calls

        result = request("resources/read", params, "sk_voa_verified", "/mcp/open-data")
        assert result["result"]["contents"]
        assert len(counter_calls) == 1
        request("tools/call", {"name": "tiss_sadt_catalog", "arguments": {}}, "sk_voa_verified")
        assert len(counter_calls) == 2
        assert len(set(counter_calls)) == 1

        monkeypatch.setattr(_quota, "_counter", lambda key, ttl: 1001)
        result = request("resources/read", params, "sk_voa_verified")
        assert result["error"]["code"] == HTTP_TOO_MANY
    _usage.wait(5)


def _check_open_data_contract(path: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TISS_BACKEND_URL", raising=False)
    headers = {"Accept": "application/json, text/event-stream"}
    with TestClient(create_app()) as client:

        def request(method: str, params: dict[str, Any] | None = None) -> Any:
            response = client.post(
                path,
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": method,
                    "params": params or {},
                },
            )
            assert response.status_code == HTTP_OK
            return response.json()["result"]

        tools = request("tools/list")["tools"]
        tool_names = {tool["name"] for tool in tools}
        if path == "/mcp":
            assert tools == json.loads((ROOT / "schemas/mcp-tools.json").read_text())
            assert "operadora_rede" in tool_names
        else:
            assert tool_names == OPEN_DATA_TOOLS
            assert "operadora_rede" not in tool_names
            assert all(
                tool["annotations"]
                == {
                    "readOnlyHint": True,
                    "destructiveHint": False,
                    "openWorldHint": False,
                }
                for tool in tools
            )
            assert request("prompts/list")["prompts"] == []
            resources = request("resources/list")["resources"]
            templates = request("resources/templates/list")["resourceTemplates"]
            assert {item["name"] for item in resources + templates} == OPEN_DATA_RESOURCES
            result = request("tools/call", {"name": "tiss_validate", "arguments": {}})
            assert result["isError"]
            assert "Tool desconhecida" in result["content"][0]["text"]
            for uri in ["tiss://docs/readme", "tiss://docs/api", "tiss://schemas/lote"]:
                response = client.post(
                    path,
                    headers=headers,
                    json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "resources/read",
                        "params": {"uri": uri},
                    },
                )
                assert "error" in response.json()


def _check_open_data_auth(token: str | None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_oauth, "_cache", {})

    monkeypatch.setenv("TISS_BACKEND_URL", "https://backend.example")
    monkeypatch.setenv("TISS_SERVICE_SECRET", "synthetic-service")
    seen: list[str] = []

    def identity(path: str, bearer: str) -> Any:
        assert path == "/oauth/tiss/identity"
        if bearer.startswith("oauth-test-"):
            seen.append(bearer)
        if bearer == "oauth-test-revoked":
            raise ServiceError(HTTP_UNAUTHORIZED)
        return {
            "organization": {"id": "synthetic-org"},
            "tier": {
                "oauth-tier-unlimited": "unlimited",
                "oauth-tier-gold": "gold",
            }.get(bearer, "login"),
            "usage_grant_id": "synthetic-grant" if bearer == "oauth-test-active" else None,
        }

    _keys.clear_cache()
    _service.set_get_transport(identity)

    def key_introspection(path: str, body: dict[str, Any]) -> dict[str, Any]:
        assert path == "/tiss/service/keys/introspect"
        return {
            "active": True,
            "key_id": "synthetic-key",
            "organization": {"id": "synthetic-org"},
            "tier": {
                "sk_voa_tier_unlimited": "unlimited",
                "sk_voa_tier_gold": "gold",
            }.get(body["key"], "login"),
            "scopes": ["tiss:validate"],
        }

    set_transport(key_introspection)
    headers = {"Accept": "application/json, text/event-stream"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    usage_events: list[dict[str, Any]] = []

    def report_usage(path: str, body: dict[str, Any]) -> None:
        assert path == "/tiss/service/usage"
        usage_events.extend(body["events"])

    monkeypatch.setattr(_usage, "post", report_usage)
    try:
        _keys.clear_cache()
        assert _keys.resolve("sk_voa_tier_unlimited").tier == _keys.UNLIMITED_TIER
        _keys.clear_cache()
        with pytest.raises(ServiceError) as key_error:
            _keys.resolve("sk_voa_tier_gold")
        assert key_error.value.status == HTTP_UNAVAILABLE

        monkeypatch.setattr(_oauth, "_cache", {})
        assert _oauth.resolve("oauth-tier-unlimited").tier == _keys.UNLIMITED_TIER
        monkeypatch.setattr(_oauth, "_cache", {})
        with pytest.raises(ServiceError) as oauth_error:
            _oauth.resolve("oauth-tier-gold")
        assert oauth_error.value.status == HTTP_UNAVAILABLE

        with TestClient(create_app()) as client:
            for _ in range(2):
                response = client.post(
                    "/mcp/open-data",
                    headers=headers,
                    json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/list",
                        "params": {},
                    },
                )
                expected = (
                    HTTP_OK
                    if token in {"oauth-test-active", "oauth-test-internal", "sk_voa_subset"}
                    else HTTP_UNAUTHORIZED
                )
                assert response.status_code == expected
                if expected == HTTP_UNAUTHORIZED:
                    assert response.headers["www-authenticate"] == (
                        'Bearer resource_metadata="https://backend.example/.well-known/'
                        'oauth-protected-resource/tiss", scope="voa:tiss"'
                    )
            if token and not token.startswith("sk_"):
                assert client.post("/mcp", headers=headers).status_code == HTTP_UNAUTHORIZED
                assert seen == [token]
            assert usage_events == []
            if token in {"oauth-test-active", "oauth-test-internal"}:
                counter_calls: list[str] = []
                monkeypatch.setattr(
                    _quota, "_counter", lambda key, ttl: counter_calls.append(key) or 1
                )
                response = client.post(
                    "/mcp/open-data",
                    headers=headers,
                    json={
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {"name": "tiss_sadt_catalog", "arguments": {}},
                    },
                )
                assert not response.json()["result"]["isError"]
                assert len(counter_calls) == 1
                _usage.wait(5)
                if token == "oauth-test-active":
                    (event,) = usage_events
                    assert set(event) == {
                        "source_event_id",
                        "grant_id",
                        "kind",
                        "occurred_at",
                        "metadata",
                    }
                    assert (event["grant_id"], event["kind"]) == (
                        "synthetic-grant",
                        "tiss_api_call",
                    )
                    assert event["metadata"] == {"operation": "sadt_catalog"}
                else:
                    assert usage_events == []
    finally:
        _service.set_get_transport(None)
        set_transport(None)
        _keys.clear_cache()


_CONS_HEADER = (
    "ID_EVENTO_ATENCAO_SAUDE",
    "CD_MODALIDADE",
    "NM_MODALIDADE",
    "UF_PRESTADOR",
    "PORTE",
)
_DET_HEADER = (
    "ID_EVENTO_ATENCAO_SAUDE",
    "CD_PROCEDIMENTO",
    "CD_TABELA_REFERENCIA",
    "QT_ITEM_EVENTO_INFORMADO",
    "VL_ITEM_EVENTO_INFORMADO",
    "VL_ITEM_PAGO_FORNECEDOR",
    "IND_PACOTE",
    "IND_TABELA_PROPRIA",
)


def _csv(header: tuple[str, ...], rows: list[tuple[str, ...]]) -> bytes:
    content = io.StringIO()
    writer = csv.writer(content, delimiter=";", lineterminator="\r\n")
    writer.writerow(header)
    writer.writerows(rows)
    return ("\ufeff" + content.getvalue()).encode("utf-8")


def _write_zip(path: Path, filename: str, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        mes = path.name.split("_")[1]
        info = zipfile.ZipInfo(
            filename,
            date_time=(int(mes[:4]), int(mes[4:]), 28, 0, 0, 0),
        )
        info.compress_type = zipfile.ZIP_DEFLATED
        archive.writestr(info, content)


def _rows(semester: str) -> tuple[list[tuple[str, ...]], list[tuple[str, ...]]]:
    cons: list[tuple[str, ...]] = []
    det: list[tuple[str, ...]] = []
    index = 1

    def add(row: tuple[str, ...]) -> None:
        nonlocal index
        code, modality, size, total, qty, paid, package = row
        cons.append((str(index), "1", modality, "SP", size))
        det.append((str(index), code, "22", qty, total, paid, package, "0"))
        index += 1

    if semester == "2025-2":
        for current in range(31):
            add(
                (
                    "123",
                    "Consulta",
                    "Médio",
                    "1000,00" if current == 30 else ("20,00" if current in {0, 29} else "10,00"),
                    "2" if current == 0 else "1",
                    ("100,00" if current == 28 else "5,00") if current < 29 else "",
                    "1" if current < 2 else "0",
                )
            )
        for _ in range(3):
            add(("123", "Consulta", "Médio", "", "", "", "1"))
        add(("123", "Exame", "Médio", "10,00", "1", "5,00", "0"))
        for _ in range(30):
            add(("124", "Consulta", "Pequeno", "20,00", "2", "", "0"))
        for valor, contagem in (("10,00", 10), ("20,00", 10), ("30,00", 9), ("1000,00", 1)):
            for _ in range(contagem):
                add(("125", "Consulta", "Pequeno", valor, "1", "", "0"))
        for _ in range(29):
            add(("999", "Consulta", "Pequeno", "7,00", "1", "", "0"))
        add(("777", "Consulta", "Médio", "2,00", "1", "", "0"))
        det[-1] = (*det[-1][:2], "00", *det[-1][3:])
        add(("782", "Consulta", "Médio", "2,00", "1", "", "0"))
        det[-1] = (*det[-1][:2], "90", *det[-1][3:])
        add(("783", "Consulta", "Médio", "2,00", "1", "", "0"))
        det[-1] = (*det[-1][:2], "98", *det[-1][3:])
        add(("778", "Consulta", "Médio", "2,00", "1", "", "0"))
        det[-1] = (*det[-1][:7], "1")
        add(("779", "Consulta", "Médio", "", "1", "", "0"))
        add(("ABC", "Consulta", "Médio", "2,00", "1", "", "0"))
        add(("780", "Consulta", "Médio", "2,00", "", "", "0"))
        add(("781", "Consulta", "Médio", "2,00", "0", "", "0"))
    elif semester == "2024-1":
        for _ in range(30):
            add(("456", "Consulta", "Médio", "12,00", "1", "", "0"))
    return cons, det


@pytest.fixture
def referencia_sintetica(tmp_path: Path) -> tuple[Path, Path, Path]:
    origem = tmp_path / "origem"
    for semester, months in (("2025-2", range(7, 13)), ("2024-1", range(1, 7))):
        year = semester[:4]
        cons_rows, det_rows = _rows(semester)
        for month in months:
            month_id = f"{year}{month:02d}"
            for category, kind in (("AMBULATORIAL", "AMB"), ("HOSPITALAR", "HOSP")):
                directory = origem / category / year / "SP"
                populated = semester in {"2025-2", "2024-1"} and month == months.start
                current_cons = cons_rows if populated and kind == "AMB" else []
                current_det = det_rows if populated and kind == "AMB" else []
                prefix = f"SP_{month_id}_{kind}"
                _write_zip(
                    directory / f"{prefix}_CONS.zip",
                    "cons.csv",
                    _csv(_CONS_HEADER, current_cons),
                )
                _write_zip(
                    directory / f"{prefix}_DET.zip",
                    "det.csv",
                    _csv(_DET_HEADER, current_det),
                )
    (origem / "AMBULATORIAL/2025/SP/SP_202507_AMB_REM.zip").write_bytes(b"conteudo invalido")
    saida = tmp_path / "saida"
    manifesto = tmp_path / "manifesto.json"
    bake_dtiss(
        ["2024-1", "2025-2"],
        ufs=["SP"],
        origem=origem,
        out=saida,
        manifesto=manifesto,
        workers=1,
        particoes=2,
    )
    return saida / "referencia-dtiss.sqlite", manifesto, origem


def _referencia_pipeline_e_interfaces(
    referencia_sintetica: tuple[Path, Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    banco, manifesto_path, origem = referencia_sintetica
    bake_dtiss(
        ["2024-1", "2025-2"],
        ufs=["SP"],
        origem=origem,
        out=tmp_path / "segunda",
        manifesto=tmp_path / "segundo-manifesto.json",
        workers=1,
        particoes=2,
    )
    second = tmp_path / "segunda"
    assert banco.read_bytes() == (second / banco.name).read_bytes()
    assert (
        banco.with_name(f"{banco.name}.gz").read_bytes()
        == (second / f"{banco.name}.gz").read_bytes()
    )
    assert (banco.parent / "semestres/2025-2.jsonl.gz").read_bytes() == (
        second / "semestres/2025-2.jsonl.gz"
    ).read_bytes()
    assert (banco.parent / "semestres/2024-1.jsonl.gz").read_bytes() == (
        second / "semestres/2024-1.jsonl.gz"
    ).read_bytes()
    assert json.loads(manifesto_path.read_text(encoding="utf-8")) == json.loads(
        (tmp_path / "segundo-manifesto.json").read_text(encoding="utf-8")
    )
    manifest = json.loads(manifesto_path.read_text(encoding="utf-8"))
    assert manifest["atualizado_em"] == "2025-12-28"
    assert manifest["semestres"] == ["2024-1", "2025-2"]
    assert len(manifest["fontes"]) == 48
    assert manifest["contagens"] == {
        "eventos": 162,
        "itens_lidos": 162,
        "itens_usados": 154,
        "celulas_publicadas": 16,
        "celulas_suprimidas": 6,
        "blocos_pago_publicados": 2,
    }
    with pytest.raises(ValueError, match="a partir de 2023"):
        bake_dtiss(
            ["2022-2"],
            ufs=["SP"],
            origem=origem,
            out=tmp_path / "inválida",
            manifesto=tmp_path / "inválido.json",
            workers=1,
        )

    compressed = banco.with_name(f"{banco.name}.gz")
    remotes = json.loads(manifesto_path.read_text(encoding="utf-8"))
    local_manifest = tmp_path / "local-manifest.json"
    remotes["url"] = compressed.as_uri()
    local_manifest.write_text(json.dumps(remotes), encoding="utf-8")
    monkeypatch.setattr(referencia, "_MANIFEST_PATH", local_manifest)
    monkeypatch.delenv("TISS_REFERENCIA", raising=False)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    referencia._conectar.cache_clear()
    assert referencia._caminho_banco().read_bytes() == banco.read_bytes()
    remotes["url"] = (tmp_path / "ausente.gz").as_uri()
    local_manifest.write_text(json.dumps(remotes), encoding="utf-8")
    assert referencia.fonte().startswith("ANS, D-TISS")
    remotes["url"] = compressed.as_uri()
    remotes["sha256"] = "0" * 64
    local_manifest.write_text(json.dumps(remotes), encoding="utf-8")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache-invalido"))
    with pytest.raises(referencia.ReferenciaIndisponivel, match="não corresponde"):
        referencia._caminho_banco()

    monkeypatch.setenv("TISS_REFERENCIA", str(banco))
    referencia._conectar.cache_clear()
    assert referencia.semestres() == ["2024-1", "2025-2"]
    expected = referencia.valor("123", uf="sp", modalidade="CONSULTA", porte="MÉDIO")
    assert expected is not None
    assert expected["n"] == 31
    assert expected["aviso"] == (
        "A ANS informa valores atípicos em VL_ITEM_EVENTO_INFORMADO em 2025; quando IQR > 0, "
        "os itens acima de Q3 + 3×IQR de cada célula foram excluídos e a fração excluída "
        "é publicada."
    )
    assert expected["valor_unitario_informado"] == {
        "mediana": 10.0,
        "p25": 10.0,
        "p75": 10.0,
        "excluidos_pct": 0.0,
    }
    assert expected["pacote_pct"] == 14.71
    assert expected["valor_unitario_pago_fornecedor"] is None
    marginal = referencia.valor("123", uf="SP", porte="Médio")
    assert marginal is not None
    assert marginal["n"] == 32
    assert marginal["valor_unitario_pago_fornecedor"]["n"] == 30
    assert marginal["valor_unitario_pago_fornecedor"]["mediana"] == 5.0
    assert marginal["valor_unitario_pago_fornecedor"]["p25"] == 5.0
    assert marginal["valor_unitario_pago_fornecedor"]["p75"] == 5.0
    assert marginal["valor_unitario_pago_fornecedor"]["excluidos_pct"] == 0.0
    assert marginal["pacote_pct"] == 14.29
    positive_iqr = referencia.valor("125", uf="SP")
    assert positive_iqr is not None and positive_iqr["n"] == 30
    assert positive_iqr["valor_unitario_informado"] == {
        "mediana": 20.0,
        "p25": 10.0,
        "p75": 30.0,
        "excluidos_pct": 3.33,
    }
    assert referencia.valor("124", uf="SP")["valor_unitario_informado"]["mediana"] == 10.0
    assert referencia.valor("999", uf="SP") is None
    with sqlite3.connect(banco) as connection:
        assert (
            connection.execute("SELECT 1 FROM celula WHERE codigo = ?", ("ABC",)).fetchone() is None
        )
    assert referencia.valor("780", uf="SP") is None
    assert referencia.valor("781", uf="SP") is None
    assert referencia.valor("782", uf="SP") is None
    assert referencia.valor("783", uf="SP") is None
    previous = referencia.valor("456", uf="SP", semestre="2024-1")
    assert previous is not None and previous["aviso"] is None
    with pytest.raises(ValueError, match="Valores válidos"):
        referencia.valor("123", uf="SP", modalidade="Desconhecida")
    with pytest.raises(ValueError, match=r"a partir de 2023|Semestres disponíveis"):
        referencia.valor("123", uf="SP", semestre="2022-2")

    app = create_app()
    params = {"codigo": "123", "uf": "SP", "modalidade": "Consulta", "porte": "Médio"}
    with TestClient(app, headers={"Authorization": "Bearer sk_voa_verified"}) as client:
        response = client.get("/v1/referencia", params=params)
        assert response.status_code == 200
        assert response.json()["referencia"] == expected
        assert token_estimate(response.json()) <= next(
            op.max_tokens for op in OPS if op.name == "referencia"
        )
        invalid_uf = client.get("/v1/referencia", params={"codigo": "123", "uf": "XX"})
        assert invalid_uf.status_code == 422
        invalid_modality = client.get(
            "/v1/referencia",
            params={**params, "modalidade": "Desconhecida"},
        )
        assert invalid_modality.status_code == 422
        initialized = client.post(
            "/mcp",
            headers={"Accept": "application/json, text/event-stream"},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "test", "version": "1"},
                },
            },
        )
        assert initialized.status_code == 200
        tool_response = client.post(
            "/mcp",
            headers={
                "Accept": "application/json, text/event-stream",
                "MCP-Protocol-Version": "2025-03-26",
            },
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "tiss_referencia", "arguments": params},
            },
        )
        assert tool_response.status_code == 200
        assert tool_response.json()["result"]["structuredContent"]["referencia"] == expected
        monkeypatch.setenv("TISS_REFERENCIA", str(tmp_path / "ausente.sqlite"))
        unavailable = client.get("/v1/referencia", params=params)
        assert unavailable.status_code == 503
        assert unavailable.json()["erro"]["codigo"] == "referencia_indisponivel"
        monkeypatch.delenv("TISS_REFERENCIA", raising=False)
        monkeypatch.setattr(referencia, "_MANIFEST_PATH", tmp_path / "ausente.json")
        unavailable_manifest = client.get("/v1/referencia", params=params)
        assert unavailable_manifest.status_code == 503
        assert unavailable_manifest.json()["erro"]["codigo"] == "referencia_indisponivel"


@pytest.fixture(autouse=True)
def server_state(tiss_service):
    """Isola telemetria, chaves e contador diário entre os testes."""
    used: dict[str, int] = {}
    set_sink(None)
    set_counter(lambda key, ttl: used.update({key: used.get(key, 0) + 1}) or used[key])
    yield
    set_sink(None)
    set_counter(None)


def _bearer(tier: str = "verified") -> dict[str, str]:
    return {"Authorization": f"Bearer sk_voa_{tier}"}


def _cases() -> list[tuple[str, dict[str, Any], dict[str, Any]]]:
    xml = examples.load("lote-valido")
    lote = tiss.parse_lote(xml)
    fix_lote = json.loads(
        (ROOT / "tests/fixtures/lotes/corrigivel-valor-divergente.json").read_text()
    )
    fix_report = tiss.check(fix_lote).to_dict()
    audit_context = {"tabela_operadora": {"procedimentos": []}}
    audit_report = tiss.audit(lote, contexto=audit_context, operadora="000000").to_dict()
    assert audit_report["findings"]
    built = tiss.build_lote(lote)
    demonstrativo_oficial = (ROOT / "tests/fixtures/demonstrativo-oficial.xml").read_bytes()
    parsed = tiss.parse_demonstrativo(demonstrativo_oficial)
    reconciliation = tiss.plan_reconciliation([], [])
    sandbox_result = enviar_lote(xml, registro_ans="000000")
    request = json.loads((ROOT / "tests/fixtures/autorizacao-solicitacao.json").read_text())
    authorization_xml = tiss.build_autorizacao(request)
    authorization_response = sandbox.responder_autorizacao(request)
    return [
        ("validate", {"lote": lote}, tiss.check(lote).to_dict()),
        (
            "parse_demonstrativo",
            {"xml": demonstrativo_oficial.decode()},
            {"decisoes": [decision.to_dict() for decision in parsed]},
        ),
        (
            "plan_reconciliation",
            {"decisoes": [], "guias": []},
            {
                "propostas": [],
                "sem_par": [decision.to_dict() for decision in reconciliation.sem_par],
                "ambiguas": [decision.to_dict() for decision in reconciliation.ambiguas],
            },
        ),
        (
            "tuss_lookup",
            {"code": "10101012", "tabela": "22"},
            {"resultados": lookup("10101012", tabela="22", include_expired=True)},
        ),
        (
            "tuss_search",
            {"text": "ressonância magnética", "tabela": "22", "limite": 5},
            {"resultados": search("ressonância magnética", tabela="22", include_expired=False)[:5]},
        ),
        (
            "sadt_missing",
            {"values": {}},
            {"faltando": tiss.sadt_missing({})},
        ),
        ("sadt_catalog", {}, tiss.sadt_catalog()),
        ("operadora_perfil", {"registro_ans": "005711"}, operadoras.perfil("005711")),
        (
            "sandbox_enviar_lote",
            {"xml": xml.decode(), "registro_ans": "000000"},
            sandbox_result,
        ),
        (
            "autorizacao_build",
            {"mensagem": request},
            {
                "xml": authorization_xml.decode("ISO-8859-1"),
                "hash": tiss.hash_epilogo(authorization_xml),
            },
        ),
        (
            "autorizacao_parse",
            {"xml": authorization_xml.decode("ISO-8859-1")},
            {"mensagem": tiss.parse_autorizacao(authorization_xml)},
        ),
        (
            "autorizacao_check",
            {"solicitacao": request, "contexto": {"operadora": "000000"}},
            tiss.check_autorizacao(request, contexto={"operadora": "000000"}).to_dict(),
        ),
        (
            "sandbox_autorizacao",
            {"solicitacao": request, "cenario": "aprovado"},
            {"xml": authorization_response.decode("ISO-8859-1")},
        ),
        (
            "sandbox_demonstrativo",
            {"protocolo": sandbox_result["protocolo"]},
            {
                "protocolo": sandbox_result["protocolo"],
                "xml": demonstrativo(sandbox_result["protocolo"]).decode(),
            },
        ),
        (
            "build",
            {"lote": lote},
            {"xml": built.decode("ISO-8859-1"), "hash": tiss.hash_epilogo(built)},
        ),
        (
            "hash",
            {"xml": xml.decode("ISO-8859-1")},
            {"hash": tiss.hash_epilogo(xml)},
        ),
        (
            "audit",
            {"lote": lote, "contexto": audit_context, "operadora": "000000"},
            audit_report,
        ),
        (
            "rejection_map",
            {"lotes": [lote]},
            tiss.rejection_map([lote]),
        ),
        (
            "apply_fixes",
            {"lote": fix_lote, "report": fix_report},
            {"lote": tiss.apply_fixes(fix_lote, fix_report)},
        ),
        ("glosa_explain", {"codigo": "1801"}, glosa("1801")),
        ("dominio", {}, {"tabelas": dominio.tables()}),
        (
            "dominio",
            {"tabela": "38", "codigo": "1801"},
            {"resultados": dominio.lookup("38", "1801", include_expired=True)},
        ),
        (
            "dominio",
            {"texto": "glosa", "tabela": "38", "limite": 5},
            {"resultados": dominio.search("glosa", tabela="38", include_expired=False)[:5]},
        ),
        (
            "operadora_lookup",
            {"texto": "005711"},
            {"resultados": operadoras.search("005711", limit=10)},
        ),
        (
            "buscar_docs",
            {"texto": "MCP"},
            {"resultados": search_docs(_docs_corpus(), "MCP", 3)},
        ),
    ]


def _factory(app: Any):
    def create_client(
        headers: dict[str, str] | None = None,
        timeout: httpx.Timeout | None = None,
        auth: httpx.Auth | None = None,
    ) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers=headers,
            timeout=timeout,
            auth=auth,
        )

    return create_client


def test_http_mcp_parity_and_token_budgets(
    mcp_cases,
    monkeypatch,
    tmp_path,
    referencia_sintetica,
    tiss_service,
):
    """Compara respostas HTTP, MCP e os limites de tokens."""
    with monkeypatch.context() as context:
        _check_request_body_limit(context)
    with monkeypatch.context() as context:
        _check_mcp_body_budget(context)
    with monkeypatch.context() as context:
        _check_mcp_resource_admission(tiss_service, context)

    def missing_metadata(package: str) -> Any:
        raise PackageNotFoundError(package)

    monkeypatch.setattr(_docs, "metadata", missing_metadata)
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert readme.strip()
    assert _docs._load_readme() == readme
    cases = _cases()
    assert {name for name, _, _ in cases} == {
        op.name for op in OPS if op.name not in {"rede", "operadora_rede", "referencia"}
    }
    app = create_app()
    routes = {op.name: op for op in OPS}
    with TestClient(app, headers=_bearer()) as client:
        for name, entrada, expected in cases:
            operation = routes[name]
            assert token_estimate(expected) <= operation.max_tokens
            if operation.method == "GET":
                path_parameters = re.findall(r"\{([^}]+)\}", operation.route)
                route = operation.route.format(**{name: entrada[name] for name in path_parameters})
                params = {
                    name: value for name, value in entrada.items() if name not in path_parameters
                }
                response = client.get(route, params=params)
            else:
                response = client.post(operation.route, json=entrada)
            assert response.status_code == HTTP_OK, (name, response.json())
            assert response.json() == expected
            if name == "buscar_docs":
                assert all(len(item["trecho"]) <= 1200 for item in expected["resultados"])
        xml = examples.load("lote-valido")
        response = client.post(
            "/v1/validate",
            content=xml,
            headers={"Content-Type": "application/xml"},
        )
        assert response.status_code == HTTP_OK
        assert response.json() == tiss.validate(xml).to_dict()
        openapi_response = client.get("/openapi.json")
        assert openapi_response.status_code == HTTP_OK
        openapi = openapi_response.json()
        assert (
            "application/xml" in openapi["paths"]["/v1/validate"]["post"]["requestBody"]["content"]
        )
        assert (
            "application/xml" not in openapi["paths"]["/v1/build"]["post"]["requestBody"]["content"]
        )
        mcp_headers = {"Accept": "application/json, text/event-stream"}
        initialize = client.post(
            "/mcp",
            headers=mcp_headers,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "test", "version": "1"},
                },
            },
        )
        assert initialize.status_code == HTTP_OK
        tools = client.post(
            "/mcp",
            headers={**mcp_headers, "MCP-Protocol-Version": "2025-03-26"},
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        )
        assert tools.status_code == HTTP_OK
        tool_definitions = tools.json()["result"]["tools"]
        tool_snapshot = json.loads(
            (ROOT / "schemas" / "mcp-tools.json").read_text(encoding="utf-8")
        )
        listed_tools = [
            {
                key: tool[key]
                for key in ("name", "description", "inputSchema", "outputSchema", "annotations")
                if key in tool
            }
            for tool in tool_definitions
        ]
        assert listed_tools == tool_snapshot
        assert all(tool["inputSchema"].get("type") == "object" for tool in tool_definitions)
        assert all(
            not any(key in tool["inputSchema"] for key in ("oneOf", "anyOf", "allOf"))
            for tool in tool_definitions
        )
        tool_names = [tool["name"] for tool in tool_definitions]
        assert len(tool_names) == len(OPS)
        assert set(tool_names) == {operation.tool_name for operation in OPS}
        reference_files = [
            ROOT / "AGENTS.md",
            *sorted((ROOT / "skills").rglob("*.md")),
            ROOT / ".claude-plugin" / "plugin.json",
            ROOT / "plugin.json",
        ]
        tool_pattern = re.compile(r"`((?:tiss|tuss|glosa|operadora|buscar)_[a-z_]+)`")
        referenced_names = {
            name
            for path in reference_files
            for name in tool_pattern.findall(path.read_text(encoding="utf-8"))
        }
        assert referenced_names, "Nenhuma referência MCP encontrada."
        invalid_names = referenced_names - set(tool_names) - set(PROMPTS)
        assert not invalid_names, (
            f"Referências MCP sem ferramenta ou prompt: {sorted(invalid_names)}"
        )
        assert not any("lista_de_espera" in name for name in tool_names)
        assert all(operation.route != "/v1/lista-de-espera" for operation in OPS)
        limits = client.get("/v1/limits")
        assert limits.json() == LIMITS
        assert LIMITS["niveis"] == ["login", "verified"]
        assert client.get("/v1/operadoras/999999").status_code == HTTP_NOT_FOUND
        for response in (limits, client.get("/v1/inexistente")):
            assert response.headers["x-content-type-options"] == "nosniff"
            assert response.headers["referrer-policy"] == "strict-origin-when-cross-origin"
            assert response.headers["content-type"] == "application/json"
            assert "access-control-allow-credentials" not in response.headers
        assert client.post("/v1/validate", json={"xml": 3}).status_code == HTTP_UNPROCESSABLE
        for entrada in ({}, {"xml": "<mensagem/>", "lote": {}}):
            invalid = client.post("/v1/validate", json=entrada)
            assert invalid.status_code == HTTP_UNPROCESSABLE
            assert invalid.json()["erro"]["mensagem"] == (
                "Informe exatamente um dos campos 'xml' ou 'lote'."
            )
        for parametros in ({}, {"cnpj": "11222333000181", "cnes": "1234567"}):
            invalid = client.get("/v1/rede", params=parametros)
            assert invalid.status_code == HTTP_UNPROCESSABLE
            assert invalid.json()["erro"]["mensagem"] == (
                "Informe exatamente um dos campos 'cnpj' ou 'cnes'."
            )
        assert client.get("/v1/operadoras/abc").status_code == HTTP_UNPROCESSABLE
        assert client.get("/v1/glosas/9999").status_code == HTTP_NOT_FOUND
        assert client.get("/v1/glosas/abc").status_code == HTTP_UNPROCESSABLE
        assert (
            client.get("/v1/dominio", params={"tabela": "999", "codigo": "1"}).status_code
            == HTTP_UNPROCESSABLE
        )
        assert (
            client.get("/v1/dominio", params={"codigo": "1801"}).status_code == HTTP_UNPROCESSABLE
        )
        assert (
            client.get("/v1/dominio", params={"codigo": "1801", "texto": "glosa"}).status_code
            == HTTP_UNPROCESSABLE
        )
        transient = client.post(
            "/v1/sandbox/lotes",
            json={"xml": xml.decode(), "cenario": "falha_transitoria"},
        )
        assert transient.status_code == HTTP_UNAVAILABLE
        assert transient.headers["retry-after"] == "1"
        permanent = client.post(
            "/v1/sandbox/lotes",
            json={"xml": xml.decode(), "cenario": "falha_permanente"},
        )
        assert permanent.status_code == HTTP_UNPROCESSABLE
        assert (
            client.get("/v1/limits", headers={"Authorization": "Bearer invalid"}).status_code
            == HTTP_UNAUTHORIZED
        )
        assert (
            client.post("/mcp", headers={"Authorization": "Bearer invalid"}).status_code
            == HTTP_UNAUTHORIZED
        )
    with TestClient(create_app()) as anonymous:
        for name, entrada, _ in cases:
            operation = routes[name]
            if name.startswith("sandbox_"):
                continue
            if operation.method == "GET":
                path_parameters = re.findall(r"\{([^}]+)\}", operation.route)
                route = operation.route.format(**{key: entrada[key] for key in path_parameters})
                params = {
                    key: value for key, value in entrada.items() if key not in path_parameters
                }
                response = anonymous.get(route, params=params)
            else:
                response = anonymous.post(operation.route, json=entrada)
            assert response.status_code == HTTP_UNAUTHORIZED, name
    mcp_app = create_app()
    _referencia_pipeline_e_interfaces(referencia_sintetica, tmp_path, monkeypatch)

    class RequestRecorder(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.server.requests.append(self.path)
            self.send_response(204)
            self.end_headers()

        def do_POST(self) -> None:
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            self.server.requests.append(self.path)
            self.send_response(204)
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:
            del format, args

    recorder = http.server.ThreadingHTTPServer(("127.0.0.1", 0), RequestRecorder)
    recorder.requests = []
    recorder_thread = threading.Thread(target=recorder.serve_forever, daemon=True)
    recorder_thread.start()

    async def run_transports() -> tuple[Any, Any]:
        async with (
            mcp_app.router.lifespan_context(mcp_app),
            streamablehttp_client(
                "http://test/mcp",
                headers=_bearer(),
                httpx_client_factory=_factory(mcp_app),
            ) as (read_stream, write_stream, _),
            ClientSession(read_stream, write_stream) as session,
        ):
            http_result = await mcp_cases(session, cases)

        backend_url = f"http://127.0.0.1:{recorder.server_port}"
        environment = {
            "PATH": os.environ.get("PATH", ""),
            "PYTHONPATH": str(ROOT / "src"),
            "HOME": str(Path.home()),
            "POSTHOG_KEY": "x",
            "POSTHOG_HOST": backend_url,
            "TISS_BACKEND_URL": backend_url,
            "TISS_SERVICE_SECRET": "s" * 16,
        }
        parameters = StdioServerParameters(
            command=sys.executable,
            args=["-m", "tiss", "mcp"],
            env=environment,
            cwd=ROOT,
        )
        async with (
            stdio_client(parameters) as (read_stream, write_stream),
            ClientSession(read_stream, write_stream) as session,
        ):
            stdio_result = await mcp_cases(session, cases)
        return http_result, stdio_result

    try:
        http_result, stdio_result = asyncio.run(run_transports())
    finally:
        recorder.shutdown()
        recorder.server_close()
        recorder_thread.join(5)
    assert http_result == stdio_result
    assert recorder.requests == []


class _Redirector(http.server.BaseHTTPRequestHandler):
    def _respond(self) -> None:
        self.rfile.read(int(self.headers.get("Content-Length", "0")))
        self.server.requests.append((self.path, self.headers.get("Authorization")))
        if self.path == "/destino":
            self.send_response(200)
            body = self.server.body
        else:
            self.send_response(302)
            self.send_header("Location", self.server.location)
            body = b""
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = _respond

    def log_message(self, format: str, *args: Any) -> None:
        del format, args


_REDIRECT_CALLERS = {
    "servico": (
        {"TISS_BACKEND_URL": "{base}", "TISS_SERVICE_SECRET": "s" * 16},
        lambda base: post("/v1/keys/verify", {}),
        b'{"active": true}',
        f"Bearer {'s' * 16}",
    ),
    "cli_config": (
        {},
        lambda base: _org_secret(f"{base}/v1/submit", "k" * 16),
        json.dumps({"enabled": True, "secret": "a" * 64}).encode(),
        f"Bearer {'k' * 16}",
    ),
    "cli_envio": (
        {},
        lambda base: _send_map(f"{base}/v1/submit", "k" * 16, b"{}"),
        b"{}",
        f"Bearer {'k' * 16}",
    ),
    "cota": (
        {"KV_REST_API_URL": "{base}", "KV_REST_API_TOKEN": "t" * 16},
        lambda base: _quota._redis("cota", 60),
        b'[{"result": 1}]',
        f"Bearer {'t' * 16}",
    ),
    "telemetria": (
        {"POSTHOG_KEY": "phc_teste", "POSTHOG_HOST": "{base}"},
        lambda base: _deliver("evento", {}),
        b"{}",
        None,
    ),
}


def _assert_redirects_within_origin(monkeypatch, environment, call, body, authorization):
    servers = [http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Redirector) for _ in range(2)]
    for server in servers:
        server.requests, server.body = [], body
        threading.Thread(target=server.serve_forever, daemon=True).start()
    origin, other = (f"http://127.0.0.1:{server.server_port}" for server in servers)
    for name, value in environment.items():
        monkeypatch.setenv(name, value.format(base=origin))
    try:
        servers[0].location = f"{other}/destino"
        try:
            refused = call(origin)
        except (OSError, ServiceError):
            refused = None
        assert not refused and servers[1].requests == []
        servers[0].location, servers[0].requests = "/destino", []
        assert call(origin)
        assert servers[0].requests[-1] == ("/destino", authorization)
    finally:
        for server in servers:
            server.shutdown()


_REDIRECTS_RECUSADOS = (
    ("https://api.example/a", "http://api.example/b"),
    ("https://api.example/a", "https://api.example:8443/b"),
    ("https://api.example/a", "https://b.example/"),
    ("https://api.example/a", "https://api.example:0/b"),
    ("https://api.example:0/a", "https://api.example/b"),
    ("http://api.example/a", "http://api.example:0/b"),
    ("http://api.example/a", "https://api.example/b"),
)
_REDIRECTS_SEGUIDOS = (
    ("https://api.example/a", "https://API.example:443/b"),
    ("https://api.example:443/a", "https://api.example/b"),
    ("http://api.example/a", "http://api.example:80/b"),
    ("http://api.example:0/a", "http://api.example:0/b"),
)


def _redirect(handler, origin, target):
    return handler.redirect_request(
        urllib.request.Request(origin, headers={"Authorization": "Bearer x"}),
        io.BytesIO(),
        302,
        "Found",
        http.client.HTTPMessage(),
        target,
    )


def _assert_redirect_handler_rejects_other_origins():
    handler = RedirecionamentoMesmaOrigem()
    for origin, target in _REDIRECTS_RECUSADOS:
        with pytest.raises(RedirecionamentoRecusado, match="outra origem") as refused_error:
            _redirect(handler, origin, target)
        assert target not in str(refused_error.value)
    for origin, target in _REDIRECTS_SEGUIDOS:
        followed = _redirect(handler, origin, target)
        assert followed is not None and followed.get_header("Authorization") == "Bearer x"


def _hosted_mcp(client, path, method, params, key):
    response = client.post(
        path,
        headers={"Authorization": f"Bearer {key}", "Accept": "application/json, text/event-stream"},
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
    )
    assert response.status_code == HTTP_OK
    return response.json()


def _check_hosted_denials(client, key, *, code=None):
    headers = {"Authorization": f"Bearer {key}"}
    rest = client.post("/v1/validate", json={}, headers=headers)
    assert rest.status_code == HTTP_UNAVAILABLE
    if code is not None:
        assert rest.json()["erro"]["codigo"] == code
    assert client.get("/openapi.json", headers=headers).status_code == HTTP_OK
    assert client.get("/v1/limits", headers=headers).status_code == HTTP_OK
    for path in ("/mcp", "/mcp/open-data"):
        listing = _hosted_mcp(client, path, "tools/list", {}, key)
        assert listing["result"]["tools"]
        tool = _hosted_mcp(
            client, path, "tools/call", {"name": "tiss_sadt_catalog", "arguments": {}}, key
        )
        assert tool["result"]["isError"]
        assert tool["result"]["structuredContent"]["erro"]["codigo"] == "cota_indisponivel"
        resource = _hosted_mcp(client, path, "resources/read", {"uri": "tiss://sadt/catalogo"}, key)
        assert resource["error"]["code"] == HTTP_UNAVAILABLE


def _check_hosted_quota(monkeypatch, caplog, service):
    service = type(service)()
    monkeypatch.setattr(_service, "_transport", service)
    monkeypatch.setattr(_quota, "_counter", None)
    key = "sk_tiss_ficticia"
    second_key = "sk_tiss_ficticia_segunda"
    other_key = "sk_tiss_ficticia_outra"
    for item in (key, second_key, other_key):
        service.add_key(item, tier="login")
    service.keys[other_key]["organization"]["id"] = "org-2"
    monkeypatch.setenv("KV_REST_API_URL", "https://contagem.example")
    monkeypatch.setenv("KV_REST_API_TOKEN", "token-sintetico")
    counted = {}
    ttls = {}
    events = []
    monkeypatch.setenv("POSTHOG_KEY", "test-posthog-key")
    monkeypatch.setattr("tiss.server._telemetry._sink", lambda *args: events.append(args))
    date = dt.datetime(2026, 1, 2, 23, 59, 55, tzinfo=dt.timezone.utc)

    class Clock(dt.datetime):
        @classmethod
        def now(cls, tz):
            assert tz is dt.timezone.utc
            return date

    monkeypatch.setattr(
        _quota,
        "dt",
        type(
            "Tempo",
            (),
            {
                "datetime": Clock,
                "timezone": dt.timezone,
                "timedelta": dt.timedelta,
                "time": dt.time,
            },
        ),
    )

    def increment(request, *, timeout):
        assert timeout == 2
        assert request.full_url == "https://contagem.example/pipeline"
        assert request.get_method() == "POST"
        assert request.get_header("Content-type") == "application/json"
        assert request.get_header("Authorization") == "Bearer token-sintetico"
        (incr, name), (expire, expire_name, ttl) = json.loads(request.data)
        assert (incr, expire, expire_name) == ("INCR", "EXPIRE", name)
        counted[name] = counted.get(name, 0) + 1
        ttls[name] = ttl
        return io.BytesIO(json.dumps([{"result": counted[name]}, {"result": 1}]).encode())

    monkeypatch.setattr(_quota, "abrir", increment)
    with TestClient(create_app(hosted=True)) as client:
        for missing in (
            ("TISS_BACKEND_URL",),
            ("TISS_SERVICE_SECRET",),
            ("TISS_BACKEND_URL", "TISS_SERVICE_SECRET"),
            ("KV_REST_API_URL",),
            ("KV_REST_API_TOKEN",),
            ("KV_REST_API_URL", "KV_REST_API_TOKEN"),
            ("TISS_SERVICE_SECRET", "KV_REST_API_URL"),
        ):
            with monkeypatch.context() as patch:
                for name in missing:
                    patch.delenv(name)
                _check_hosted_denials(client, key)
                assert (
                    client.post("/v1/lista-de-espera", content="{").status_code == HTTP_UNAVAILABLE
                )
        assert not counted
        _keys.clear_cache()
        with monkeypatch.context() as patch:
            patch.setattr(service, "down", True)
            _check_hosted_denials(client, key, code="chaves_indisponiveis")
        assert not events

        original_json = Request.json

        async def no_decode(request):
            if request.url.path in {"/v1/lista-de-espera", "/v1/rejection-map/submit"}:
                pytest.fail("JSON decodificado antes da cota.")
            return await original_json(request)

        def broken(*args, **kwargs):
            raise TimeoutError

        with monkeypatch.context() as patch:
            patch.setattr(Request, "json", no_decode)
            patch.setattr(
                _rejection_map, "secret", lambda key: pytest.fail("Serviço chamado antes da cota.")
            )
            for reply in (
                None,
                b"[]",
                b'[{"result":true},{"result":1}]',
                b'[{"result":0},{"result":1}]',
                b'[{"result":"1"},{"result":1}]',
                b'[{"result":1},{"result":0}]',
            ):
                patch.setattr(
                    _quota,
                    "abrir",
                    broken if reply is None else lambda *a, reply=reply, **kw: io.BytesIO(reply),
                )
                _check_hosted_denials(client, key, code="cota_indisponivel")
                for method, path in (
                    ("GET", "/v1/rejection-map/config"),
                    ("POST", "/v1/rejection-map/submit"),
                    ("POST", "/v1/lista-de-espera"),
                ):
                    headers = (
                        {} if path == "/v1/lista-de-espera" else {"Authorization": f"Bearer {key}"}
                    )
                    assert (
                        client.request(method, path, headers=headers, content="{").status_code
                        == HTTP_UNAVAILABLE
                    )
        assert not events

        def validate_status(credential):
            return client.post(
                "/v1/validate",
                json={"xml": examples.load("lote-valido").decode()},
                headers={"Authorization": f"Bearer {credential}"},
            ).status_code

        assert validate_status(key) == HTTP_OK
        assert len(counted) == 1
        org_key = next(iter(counted))
        counted[org_key] = _keys.TIER_LIMITS["login"] - 1
        assert validate_status(second_key) == HTTP_OK
        assert validate_status(key) == HTTP_TOO_MANY
        with monkeypatch.context() as patch:
            patch.setattr(Request, "json", no_decode)
            patch.setattr(
                _rejection_map, "secret", lambda key: pytest.fail("Serviço chamado antes da cota.")
            )
            headers = {"Authorization": f"Bearer {key}"}
            assert (
                client.get("/v1/rejection-map/config", headers=headers).status_code == HTTP_TOO_MANY
            )
            assert (
                client.post("/v1/rejection-map/submit", headers=headers, content="{").status_code
                == HTTP_TOO_MANY
            )
        assert validate_status(other_key) == HTTP_OK
        assert len(counted) == 2
        assert set(ttls.values()) == {6}
        date += dt.timedelta(seconds=5)
        assert validate_status(key) == HTTP_OK
        assert len(counted) == 3
        assert set(ttls.values()) == {6, 86_401}
        assert {name.split(":")[1] for name in counted} == {"2026-01-02", "2026-01-03"}

        first_ip = "192.0.2.1"
        second_ip = "192.0.2.2"
        third_ip = "192.0.2.3"
        for address in (first_ip, second_ip):
            response = client.post(
                "/v1/lista-de-espera", headers={"X-Real-IP": address}, content="{"
            )
            assert response.status_code == HTTP_UNPROCESSABLE
        assert len(counted) == 5
        ip_key = tuple(counted)[-2]
        counted[ip_key] = ANONYMOUS_LIMIT
        with monkeypatch.context() as patch:
            patch.setattr(Request, "json", no_decode)
            assert (
                client.post(
                    "/v1/lista-de-espera", headers={"X-Real-IP": first_ip}, content="{"
                ).status_code
                == HTTP_TOO_MANY
            )
        sandbox_body = {"xml": examples.load("lote-valido").decode()}
        assert (
            client.post(
                "/v1/sandbox/lotes", headers={"X-Real-IP": first_ip}, json=sandbox_body
            ).status_code
            == HTTP_TOO_MANY
        )
        assert (
            client.post(
                "/v1/sandbox/lotes", headers={"X-Real-IP": third_ip}, json=sandbox_body
            ).status_code
            == HTTP_OK
        )
    for value in (key, second_key, other_key, first_ip, second_ip, third_ip, "token-sintetico"):
        assert value not in repr(counted)
        assert value not in repr(events)
        assert value not in caplog.text


def test_keys_usage_tiers_telemetry_and_privacy(monkeypatch, caplog, tiss_service):
    """Verifica chaves, escopos, uso, níveis, telemetria e privacidade dos logs."""
    with monkeypatch.context() as context:
        _check_hosted_quota(context, caplog, tiss_service)
    with monkeypatch.context() as context:
        context.delenv("TISS_BACKEND_URL", raising=False)
        context.setattr(
            "tiss.server._http.authenticate", lambda header, *, hosted: (HTTP_UNAUTHORIZED, None)
        )
        with TestClient(create_app()) as client:
            response = client.post("/mcp/open-data")
            assert response.status_code == HTTP_UNAUTHORIZED
            assert "www-authenticate" not in response.headers
            challenge = client.get("/.well-known/openai-apps-challenge")
            assert challenge.status_code == HTTP_OK
            assert challenge.text == "xYqs1EKAzE2JZx4ugObYkpi3vkRByO8SgrMWHzoSj1c"
            assert challenge.headers["content-type"] == "text/plain; charset=utf-8"
    for path in ["/mcp", "/mcp/open-data"]:
        with monkeypatch.context() as context:
            _check_open_data_contract(path, context)
    for token in [
        None,
        "oauth-test-active",
        "oauth-test-internal",
        "oauth-test-revoked",
        "sk_voa_subset",
    ]:
        with monkeypatch.context() as context:
            _check_open_data_auth(token, context)
    set_transport(None)
    for caller in _REDIRECT_CALLERS.values():
        with monkeypatch.context() as patch:
            _assert_redirects_within_origin(patch, *caller)
    _assert_redirect_handler_rejects_other_origins()
    set_transport(tiss_service)
    monkeypatch.setenv("POSTHOG_KEY", "test-posthog-key")
    events: list[tuple[str, dict[str, Any]]] = []
    set_sink(lambda event, properties: events.append((event, properties)))
    marker = "TISS_PRIVACY_MARKER_74a9b4"
    xml = examples.load("lote-valido").decode()
    xml = xml.replace("</mensagemTISS>", f"<!-- {marker} --></mensagemTISS>")
    app = create_app()
    logging.disable(logging.NOTSET)
    logging.getLogger().setLevel(logging.DEBUG)
    for candidate in logging.Logger.manager.loggerDict.values():
        if isinstance(candidate, logging.Logger):
            candidate.setLevel(logging.DEBUG)
    caplog.set_level(logging.DEBUG)
    with TestClient(app, base_url="https://testserver", follow_redirects=False) as client:
        sandbox = ("/v1/sandbox/lotes", {"xml": examples.load("lote-valido").decode()})
        validate = ("/v1/validate", {"xml": xml})
        key = "sk_voa_verified"
        for _ in range(2):
            response = client.post(validate[0], json=validate[1], headers=_bearer())
            assert response.status_code == HTTP_OK
        assert tiss_service.introspections == [key]
        assert key not in repr(_keys._cache)
        tiss_service.revoke(key)
        assert client.post(validate[0], json=validate[1], headers=_bearer()).status_code == 200
        expired_at = time.monotonic() + _keys.CACHE_SECONDS + 1
        monkeypatch.setattr(_keys, "_now", lambda: expired_at)
        revoked = client.post(validate[0], json=validate[1], headers=_bearer())
        assert revoked.status_code == HTTP_UNAUTHORIZED
        assert revoked.json()["erro"]["codigo"] == "chave_invalida"
        monkeypatch.setattr(_keys, "_now", time.monotonic)
        tiss_service.add_key(key)
        _keys.clear_cache()
        tiss_service.add_key("sk_voa_sandbox", scopes=["tiss:sandbox"])
        only_sandbox = {"Authorization": "Bearer sk_voa_sandbox"}
        denied = client.post(validate[0], json=validate[1], headers=only_sandbox)
        assert denied.status_code == HTTP_FORBIDDEN
        assert denied.json()["erro"]["codigo"] == "escopo_ausente"
        assert client.post(sandbox[0], json=sandbox[1], headers=only_sandbox).status_code == 200
        assert client.get("/v1/limits", headers=only_sandbox).status_code == HTTP_OK
        tiss_service.down = True
        unknown = {"Authorization": "Bearer sk_voa_desconhecida"}
        unavailable = client.post(validate[0], json=validate[1], headers=unknown)
        assert unavailable.status_code == HTTP_UNAVAILABLE
        assert unavailable.headers["retry-after"] == "1"
        tiss_service.down = False
        assert client.post(validate[0], json=validate[1], headers=unknown).status_code == 401

        _usage.wait(5)
        tiss_service.batches.clear()
        tiss_service.usage.clear()
        tiss_service.usage_failures = [HTTP_UNAVAILABLE]
        for _ in range(2):
            response = client.post(validate[0], json=validate[1], headers=_bearer())
            assert response.status_code == HTTP_OK
        _usage.wait(5)
        delivered = [event["source_event_id"] for event in tiss_service.usage]
        assert len(delivered) == len(set(delivered)) == 2
        assert [event["source_event_id"] for event in tiss_service.batches[0]] == delivered[:1]
        first = tiss_service.usage[0]
        assert set(first) == {"source_event_id", "key_id", "kind", "occurred_at", "metadata"}
        assert (first["key_id"], first["kind"]) == ("id-verified", "tiss_api_call")
        assert first["metadata"] == {"operation": "validate"}
        assert dt.datetime.fromisoformat(first["occurred_at"]).tzinfo is not None
        tiss_service.usage_failures = [HTTP_UNAVAILABLE] * 20
        started = time.perf_counter()
        response = client.post(validate[0], json=validate[1], headers=_bearer())
        assert response.status_code == HTTP_OK
        assert time.perf_counter() - started < 2
        _check_key_prefixes(client, tiss_service)
        _usage.wait(5)
        tiss_service.usage_failures = []

        tiers = [
            ({}, sandbox, 9, HTTP_OK),
            ({}, sandbox, 10, HTTP_TOO_MANY),
            ({}, validate, 0, HTTP_UNAUTHORIZED),
            (_bearer("login"), validate, 49, HTTP_OK),
            (_bearer("login"), validate, 50, HTTP_TOO_MANY),
            (_bearer("verified"), validate, 999, HTTP_OK),
            (_bearer("verified"), validate, 1000, HTTP_TOO_MANY),
            ({"Authorization": "Bearer invalid"}, sandbox, 0, HTTP_UNAUTHORIZED),
        ]
        for headers, (route, body), used, status in tiers:
            set_counter(lambda key, ttl, used=used: used + 1)
            response = client.post(route, json=body, headers=headers)
            assert response.status_code == status, (headers, route, used)
            assert (status == HTTP_TOO_MANY) == ("retry-after" in response.headers)
            if status == HTTP_TOO_MANY:
                assert response.json()["erro"]["link"] == "https://console.voa.health"
        requests: list[Any] = []

        def redis(request: Any, timeout: float) -> io.BytesIO:
            requests.append(request)
            if len(requests) > 1:
                raise OSError
            return io.BytesIO(b'[{"result": 11}, {"result": 1}]')

        set_counter(None)
        monkeypatch.setattr(_requisicao_segura._ABRIDOR, "open", redis)
        monkeypatch.setenv("KV_REST_API_URL", "https://kv.example")
        monkeypatch.setenv("KV_REST_API_TOKEN", "kv-token")
        for status in (HTTP_TOO_MANY, HTTP_UNAVAILABLE):
            assert client.post(sandbox[0], json=sandbox[1]).status_code == status
        assert requests[0].full_url == "https://kv.example/pipeline"
        assert json.loads(requests[0].data)[0][0] == "INCR"
        monkeypatch.delenv("KV_REST_API_URL")
        assert client.post(sandbox[0], json=sandbox[1]).status_code == HTTP_OK
        assert client.post("/v1/validate", json={"xml": xml}).status_code == HTTP_UNAUTHORIZED
        delivered_before = len(tiss_service.usage)
        monkeypatch.delenv("TISS_BACKEND_URL")
        for headers in ({}, {"Authorization": "Bearer qualquer"}):
            assert client.post(validate[0], json=validate[1], headers=headers).status_code == 200
        _usage.wait(5)
        assert len(tiss_service.usage) == delivered_before
        monkeypatch.setenv("TISS_BACKEND_URL", "https://backend.example")
        events.clear()
        set_counter(lambda key, ttl: 1)
        assert (
            client.post("/v1/validate", json={"xml": xml}, headers=_bearer()).status_code == HTTP_OK
        )
        event_name, properties = events.pop()
        assert event_name == "tiss_operacao"
        assert set(properties) == {
            "operacao",
            "codigos",
            "registro_ans",
            "versao_tiss",
            "data",
            "$process_person_profile",
            "$geoip_disable",
        }
        assert marker not in str(properties)
        off = {**_bearer(), "X-Voa-Telemetry": "off"}
        assert client.post("/v1/validate", json={"xml": xml}, headers=off).status_code == HTTP_OK
        assert not events
        marked_lote = tiss.parse_lote(examples.load("lote-valido"))
        marked_lote["guias"][0]["dados_solicitante"]["nome_contratado_solicitante"] = marker
        marked_xml = tiss.build_lote(marked_lote).decode("ISO-8859-1")
        marked_request = json.loads(
            (ROOT / "tests/fixtures/autorizacao-solicitacao.json").read_text()
        )
        marked_request["solicitacao"]["dados_beneficiario"]["numero_carteira"] = "CARD-PRIVACY"
        marked_request["solicitacao"]["dados_solicitante"]["profissional_solicitante"][
            "nome_profissional"
        ] = marker
        marked_auth_xml = tiss.build_autorizacao(marked_request).decode("ISO-8859-1")
        marked_auth_response = sandbox_module.responder_autorizacao(marked_request)
        auth_password = tiss.parse_autorizacao(marked_auth_response)["autorizacao"][
            "dados_autorizacao"
        ]["senha"]
        fix_lote = json.loads(
            (ROOT / "tests/fixtures/lotes/corrigivel-valor-divergente.json").read_text()
        )
        fix_lote["guias"][0]["dados_solicitante"]["nome_contratado_solicitante"] = marker
        fix_report = tiss.check(fix_lote).to_dict()
        cpf = "12345678909"
        secret = "s" * 16
        cpf_lote = tiss.parse_lote(examples.load("lote-valido"))
        cpf_lote["prestador"] = {"cpf": cpf}
        cpf_lote["guias"][0]["dados_solicitante"]["nome_contratado_solicitante"] = marker
        privacy_inputs = [
            ("build", {"lote": marked_lote}),
            ("hash", {"xml": marked_xml}),
            ("audit", {"lote": marked_lote, "operadora": "000000"}),
            (
                "rejection_map",
                {"lotes": [cpf_lote], "segredo_pseudonimo": secret},
            ),
            ("autorizacao_build", {"mensagem": marked_request}),
            ("autorizacao_parse", {"xml": marked_auth_xml}),
            ("autorizacao_parse", {"xml": marked_auth_response.decode("ISO-8859-1")}),
            (
                "autorizacao_check",
                {"solicitacao": marked_request, "contexto": {"operadora": "000000"}},
            ),
            (
                "sandbox_autorizacao",
                {"solicitacao": marked_request, "cenario": "aprovado"},
            ),
            ("apply_fixes", {"lote": fix_lote, "report": fix_report}),
            ("glosa_explain", {"codigo": "1801"}),
            ("dominio", {"texto": marker, "tabela": "38"}),
            ("operadora_lookup", {"texto": marker}),
            ("buscar_docs", {"texto": marker}),
        ]
        expected_keys = {
            "operacao",
            "codigos",
            "registro_ans",
            "versao_tiss",
            "data",
            "$process_person_profile",
            "$geoip_disable",
        }
        for name, entrada in privacy_inputs:
            operation = next(op for op in OPS if op.name == name)
            if operation.method == "GET":
                path_parameters = re.findall(r"\{([^}]+)\}", operation.route)
                route = operation.route.format(**{key: entrada[key] for key in path_parameters})
                params = {
                    key: value for key, value in entrada.items() if key not in path_parameters
                }
                response = client.get(route, params=params, headers=_bearer())
            else:
                response = client.post(operation.route, json=entrada, headers=_bearer())
            assert response.status_code == HTTP_OK, (name, response.json())
            event_name, properties = events.pop()
            assert event_name == "tiss_operacao"
            assert set(properties) == expected_keys
            assert marker not in str(properties)
            assert "CARD-PRIVACY" not in str(properties)
            assert auth_password not in str(properties)
            if "lote" in entrada:
                assert properties["registro_ans"] == entrada["lote"]["operadora"]["registro_ans"]
            if name == "rejection_map":
                assert properties["registro_ans"] == "123456"
                assert cpf not in response.text
                assert cpf not in str(properties)
                assert secret not in str(properties)
                assert "hmac" not in str(properties)
        conflict = client.post(
            "/v1/rejection-map",
            json={"lotes": [marked_lote], "operadora": "123456", "regras": {}},
            headers=_bearer(),
        )
        assert conflict.status_code == HTTP_UNPROCESSABLE
        assert conflict.json()["erro"]["mensagem"] == (
            "Informe no máximo um dos campos 'operadora' ou 'regras'."
        )
        events.clear()
        assert (
            client.post(
                "/v1/build",
                json={"lote": marked_lote},
                headers={**_bearer(), "X-Voa-Telemetry": "off"},
            ).status_code
            == HTTP_OK
        )
        assert not events
        set_counter(lambda key, ttl: 1)
        events.clear()
        dominios = operadoras._data()["dominios"]
        assert not (_DOMINIOS_GENERICOS & dominios.keys())
        for generic_domain in ("gmail.com.br", "hotmail.com.br", "uol.com"):
            assert operadoras.por_email(f"x@{generic_domain}") == []
        domain, registros = next(iter(dominios.items()))
        base = {
            "modulo": "recurso",
            "email": f" Teste@{domain} ",
            "empresa": " Clínica   Exemplo ",
            "volume_mensal": "ate_500",
        }
        accepted = client.post("/v1/lista-de-espera", json=base)
        assert accepted.status_code == HTTP_ACCEPTED
        assert accepted.json() == {"recebido": True}
        assert events == [
            (
                "tiss_waitlist_join",
                {
                    "module": "recurso",
                    "volume_mensal": "ate_500",
                    "org_match": registros,
                    "distinct_id": f"teste@{domain}",
                    "$set": {"email": f"teste@{domain}", "empresa": "Clínica Exemplo"},
                    "$geoip_disable": True,
                },
            )
        ]
        for email, expected in (
            (f"x@faturamento.{domain}", registros),
            ("teste@gmail.com", []),
        ):
            events.clear()
            assert (
                client.post("/v1/lista-de-espera", json={**base, "email": email}).status_code == 202
            )
            assert events[0][1]["org_match"] == expected
        for modulo in ("analise_contas", "autorizacao"):
            events.clear()
            assert (
                client.post("/v1/lista-de-espera", json={**base, "modulo": modulo}).status_code
                == 202
            )
            assert events[0][1]["module"] == modulo
        invalid_waitlist = [
            (
                {**base, "modulo": "autorizacao", "tipos_documento": ["guia_pdf"]},
                HTTP_UNPROCESSABLE,
            ),
            ({**base, "modulo": "extrator"}, HTTP_UNPROCESSABLE),
            (
                {
                    **base,
                    "modulo": "extrator",
                    "tipos_documento": ["guia_pdf"],
                },
                HTTP_ACCEPTED,
            ),
            ({**base, "modulo": "cloud", "tipos_documento": ["guia_pdf"]}, HTTP_UNPROCESSABLE),
            ({**base, "email": "invalido"}, HTTP_UNPROCESSABLE),
            ({**base, "extra": "valor"}, HTTP_UNPROCESSABLE),
        ]
        for body, status in invalid_waitlist:
            result = client.post("/v1/lista-de-espera", json=body)
            assert result.status_code == status
        assert events[-1][1]["tipos_documento"] == ["guia_pdf"]
        assert client.post("/v1/lista-de-espera", content="{").status_code == HTTP_UNPROCESSABLE
        assert (
            client.post("/v1/lista-de-espera", json=["nao", "objeto"]).status_code
            == HTTP_UNPROCESSABLE
        )
        events.clear()

        def broken_sink(event, properties):
            raise RuntimeError("telemetria indisponível")

        set_sink(broken_sink)
        assert client.post("/v1/lista-de-espera", json=base).status_code == HTTP_UNAVAILABLE
        set_sink(None)
        monkeypatch.delenv("POSTHOG_KEY", raising=False)
        assert client.post("/v1/lista-de-espera", json=base).status_code == HTTP_UNAVAILABLE
        monkeypatch.setenv("POSTHOG_KEY", "test-posthog-key")
        set_sink(lambda event, properties: events.append((event, properties)))
        assert "authorization" not in client.post("/v1/lista-de-espera", json=base).request.headers
        use: dict[str, int] = {}
        set_counter(lambda key, ttl: use.update({key: use.get(key, 0) + 1}) or use[key])
        for _ in range(ANONYMOUS_LIMIT):
            assert client.post("/v1/lista-de-espera", json=base).status_code == 202
        limited = client.post("/v1/lista-de-espera", json=base)
        assert limited.status_code == HTTP_TOO_MANY
        assert limited.headers["retry-after"]
        allowed = {
            "module",
            "volume_mensal",
            "org_match",
            "tipos_documento",
            "distinct_id",
            "$set",
            "$geoip_disable",
        }
        assert all(set(properties) <= allowed for _, properties in events)
    assert key not in caplog.text

    events.clear()
    mcp_app = create_app()

    async def run_mcp():
        async with mcp_app.router.lifespan_context(mcp_app):
            for headers in ({"X-Voa-Telemetry": "off", **_bearer()}, _bearer(), {}):
                async with (
                    streamablehttp_client(
                        "http://test/mcp",
                        headers=headers,
                        httpx_client_factory=_factory(mcp_app),
                    ) as (read_stream, write_stream, _),
                    ClientSession(read_stream, write_stream) as session,
                ):
                    await session.initialize()
                    result = await session.call_tool("tiss_validate", {"xml": xml})
                    assert result.isError is not bool(headers)
                if "X-Voa-Telemetry" in headers:
                    assert not events
                elif headers:
                    assert [event for event, _ in events] == ["tiss_operacao"]
                else:
                    assert result.structuredContent["erro"]["codigo"] == "chave_obrigatoria"

    asyncio.run(run_mcp())
    assert [event for event, _ in events] == ["tiss_operacao"]
    assert marker not in caplog.text
    assert auth_password not in caplog.text
    _check_published_rules_and_paid_modules(monkeypatch, caplog, tiss_service)
    _check_hosted_maps(monkeypatch, caplog, tiss_service)
    _check_quota_admission(monkeypatch)


def _check_quota_admission(monkeypatch: pytest.MonkeyPatch) -> None:
    with monkeypatch.context() as patch:
        patch.setenv("TISS_BACKEND_URL", "https://backend.example")
        patch.setenv("TISS_SERVICE_SECRET", "synthetic-service")
        patch.delenv("KV_REST_API_URL", raising=False)
        patch.delenv("KV_REST_API_TOKEN", raising=False)

        def unexpected_counter(_key: str, _ttl: int) -> int:
            raise AssertionError("unlimited access must not use the quota counter")

        unlimited = _keys.Access(
            key_id="synthetic-key",
            org="synthetic-org",
            tier=_keys.UNLIMITED_TIER,
            scopes=frozenset({"tiss:validate"}),
        )
        unlimited_context = CallContext(access=unlimited, hosted=True)
        set_counter(unexpected_counter)
        for _ in range(10_000):
            assert _quota.admit("validate", unlimited_context, "tiss:validate") is None

        missing_scope = _keys.Access(
            key_id="synthetic-key",
            org="synthetic-org",
            tier=_keys.UNLIMITED_TIER,
            scopes=frozenset(),
        )
        denied = _quota.admit(
            "validate", CallContext(access=missing_scope, hosted=True), "tiss:validate"
        )
        assert denied is not None and denied[0] == HTTP_FORBIDDEN
        assert denied[1]["erro"]["codigo"] == "escopo_ausente"

        paid_op = Op(
            "tiss_unlimited_payment",
            lambda _value: {"ok": True},
            _object({}),
            _object({}, additional=True),
            "Operação sintética.",
            10,
            usage_kind="tiss_extractor",
        )
        monkeypatch.setitem(_ops._VALIDATORS, paid_op.name, _ops._VALIDATORS["sadt_catalog"])
        paid_access = _keys.Access(
            key_id="synthetic-key",
            org="synthetic-org",
            tier=_keys.UNLIMITED_TIER,
            scopes=frozenset({paid_op.scope}),
            billing=_keys.Billing(
                enforced=True,
                payment_method_active=False,
                billing_url="https://console.voa.health",
                cloud_free_remaining=0,
            ),
        )
        paid_denial = call(paid_op, {}, CallContext(access=paid_access))
        assert paid_denial[0] == HTTP_PAYMENT_REQUIRED

        set_counter(None)
        patch.setenv("VERCEL_ENV", "production")
        login = _keys.Access(
            key_id="synthetic-key",
            org="synthetic-org",
            tier="login",
            scopes=frozenset({"tiss:validate"}),
        )
        login_context = CallContext(access=login)
        anonymous_context = CallContext(client_ip="192.0.2.1")
        for op_name, context, scope in (
            ("validate", CallContext(access=login, hosted=True), "tiss:validate"),
            ("sandbox_enviar_lote", CallContext(client_ip="192.0.2.1", hosted=True), None),
        ):
            unavailable = _quota.admit(op_name, context, scope)
            assert unavailable is not None and unavailable[0] == HTTP_UNAVAILABLE
            assert unavailable[1]["erro"]["codigo"] == "cota_indisponivel"
        assert _quota.admit("validate", unlimited_context, "tiss:validate") is None
        assert _quota.admit("validate", login_context, "tiss:validate") is None
        assert (
            _quota.admit("validate", CallContext(local=True, access=login), "tiss:validate") is None
        )

        for environment in ("preview", None):
            if environment is None:
                patch.delenv("VERCEL_ENV", raising=False)
            else:
                patch.setenv("VERCEL_ENV", environment)
            assert _quota.admit("validate", login_context, "tiss:validate") is None
            assert _quota.admit("sandbox_enviar_lote", anonymous_context) is None

    set_counter(lambda _key, _ttl: 1)


def _map_workers():
    for worker in threading.enumerate():
        if worker.name == "tiss-map":
            worker.join(5)
            assert not worker.is_alive()


def _check_key_prefixes(client, service):
    for key in ("sk_voa_caso", "sk_tiss_caso", "sk_outro_caso"):
        service.add_key(key)
    previous_map_enabled = service.map_enabled
    service.map_enabled = True
    try:
        cases = (
            ("sk_voa_caso", HTTP_OK, None, "a" * 64),
            ("sk_tiss_caso", HTTP_OK, None, "a" * 64),
            ("sk_outro_caso", HTTP_UNAUTHORIZED, "chave_invalida", None),
        )
        xml = examples.load("lote-valido").decode()
        for key, status, error_code, expected_secret in cases:
            _rejection_map.clear_cache()
            assert _rejection_map.secret(key) == expected_secret
            response = client.post(
                "/v1/validate",
                json={"xml": xml},
                headers={"Authorization": f"Bearer {key}"},
            )
            assert response.status_code == status
            if error_code is not None:
                assert response.json()["erro"]["codigo"] == error_code
            if status == HTTP_UNAUTHORIZED:
                assert key not in service.introspections
            else:
                assert key in service.introspections
            _map_workers()
    finally:
        service.map_enabled = previous_map_enabled
        _rejection_map.clear_cache()


def _check_hosted_maps(monkeypatch, caplog, service):
    set_counter(None)
    lote = tiss.parse_lote(examples.load("lote-valido"))
    lote["prestador"] = {"cpf": "00000000000"}
    expected = tiss.rejection_map([lote], operadora="000000", segredo_pseudonimo="a" * 64)
    with TestClient(create_app()) as client:
        for name in ("validate", "audit"):
            for enabled in (False, True):
                _rejection_map.clear_cache()
                service.map_requests.clear()
                service.map_enabled = enabled
                response = client.post(
                    f"/v1/{name}", json={"lote": lote, "operadora": "000000"}, headers=_bearer()
                )
                assert response.status_code == 200
                _map_workers()
                assert len(service.map_requests) == int(enabled)
                if enabled:
                    assert service.map_requests[0] == {
                        "key": "sk_voa_verified",
                        "source": "server",
                        "map": expected,
                    }
            for failure in (403, 503):
                _rejection_map.clear_cache()
                service.map_failure = failure
                response = client.post(
                    f"/v1/{name}", json={"lote": lote, "operadora": "000000"}, headers=_bearer()
                )
                assert response.status_code == 200
                _map_workers()
            service.map_failure = 0

        _rejection_map.clear_cache()
        service.map_enabled = True
        assert _rejection_map.secret("sk_voa_verified") == "a" * 64
        service.map_failure = 503
        for name in ("validate", "audit"):
            assert (
                client.post(
                    f"/v1/{name}", json={"lote": lote, "operadora": "000000"}, headers=_bearer()
                ).status_code
                == 200
            )
            _map_workers()
        service.map_failure = 0

        service.map_requests.clear()
        xml = examples.load("lote-valido").decode("ISO-8859-1")
        assert (
            client.post(
                "/v1/validate", json={"xml": xml, "operadora": "000000"}, headers=_bearer()
            ).status_code
            == 200
        )
        _map_workers()
        assert service.map_requests[0]["map"] == tiss.rejection_map(
            [xml], operadora="000000", segredo_pseudonimo="a" * 64
        )

        _check_map_routes(client, service, expected)
        _check_map_nonblocking(client, monkeypatch, lote)
    assert "00000000000" not in caplog.text
    assert "a" * 64 not in caplog.text


def _check_map_routes(client, service, value):
    _rejection_map.clear_cache()
    service.map_enabled = True
    response = client.get("/v1/rejection-map/config", headers=_bearer())
    assert response.json() == {"enabled": True, "secret": "a" * 64}
    assert response.headers["cache-control"] == "no-store"
    response = client.post("/v1/rejection-map/submit", json=value, headers=_bearer())
    assert response.json() == {"status": "accepted"}
    assert service.map_requests[-1]["source"] == "cli"
    count = len(service.map_requests)
    for extra in (
        {**value, "guia": {}},
        {**value, "providers": [{**value["providers"][0], "guia": {}}]},
        {
            **value,
            "rows": [
                {
                    "provider": "codigo:SINTETICO",
                    "month": None,
                    "code": "TEST",
                    "glosa": None,
                    "rule_id": None,
                    "guias": 1,
                    "affected_amount": "0.00",
                    "guia": {},
                }
            ],
        },
        {**value, "rows": [{"provider": "cpf:00000000000"}]},
    ):
        response = client.post("/v1/rejection-map/submit", json=extra, headers=_bearer())
        assert response.status_code == 400
    assert len(service.map_requests) == count
    for path in ("config", "submit"):
        method = client.get if path == "config" else client.post
        assert method(f"/v1/rejection-map/{path}").status_code == 401
    service.add_key("sk_voa_no_rules", scopes=["tiss:validate"])
    assert (
        client.get(
            "/v1/rejection-map/config", headers={"Authorization": "Bearer sk_voa_no_rules"}
        ).status_code
        == 403
    )
    service.map_failure = 503
    assert client.post("/v1/rejection-map/submit", json=value, headers=_bearer()).status_code == 503
    service.map_failure = 0
    service.map_enabled = False
    assert _rejection_map.secret("sk_voa_verified") == "a" * 64
    assert _rejection_map.secret("sk_voa_other") is None
    _rejection_map.clear_cache()
    assert client.get("/v1/rejection-map/config", headers=_bearer()).status_code == 403


def _check_map_nonblocking(client, monkeypatch, lote):
    started, release = threading.Event(), threading.Event()

    def blocked_post(path, body):
        started.set()
        assert release.wait(5)
        raise OSError("synthetic backend failure")

    _rejection_map.clear_cache()
    with monkeypatch.context() as patch:
        patch.setattr(_rejection_map, "post", blocked_post)
        try:
            response = client.post(
                "/v1/validate", json={"lote": lote, "operadora": "000000"}, headers=_bearer()
            )
            assert response.status_code == 200
            assert started.wait(1)
        finally:
            release.set()
            _map_workers()


def _check_published_rules_and_paid_modules(monkeypatch, caplog, tiss_service):
    set_counter(None)
    monkeypatch.setenv("TISS_BACKEND_URL", "https://backend.example")
    _published_rules.clear_cache()
    tiss_service.rules_requests.clear()
    package = json.loads((ROOT / "src/tiss/rules/000000.json").read_text())
    tiss_service.rules["org-1"] = package
    xml = examples.load("lote-valido").decode()
    lote = tiss.parse_lote(xml)
    published = [
        ("/v1/validate", {"lote": lote}, tiss.check(lote, operadora=package).to_dict()),
        ("/v1/validate", {"xml": xml}, tiss.validate(xml, operadora=package).to_dict()),
        ("/v1/audit", {"lote": lote}, tiss.audit(lote, operadora=package).to_dict()),
        ("/v1/rejection-map", {"lotes": [lote]}, tiss.rejection_map([lote], operadora=package)),
        ("/v1/sandbox/lotes", {"xml": xml}, enviar_lote(xml, registro_ans=package)),
    ]
    explicit = [
        ("/v1/validate", {"lote": lote, "operadora": "123456"}, tiss.check(lote).to_dict()),
        (
            "/v1/audit",
            {"lote": lote, "operadora": "123456"},
            tiss.audit(lote, operadora="123456").to_dict(),
        ),
        (
            "/v1/rejection-map",
            {"lotes": [lote], "operadora": "123456"},
            tiss.rejection_map([lote], operadora="123456"),
        ),
        ("/v1/sandbox/lotes", {"xml": xml, "registro_ans": "999999"}, enviar_lote(xml)),
    ]
    plain = tiss.check(lote).to_dict()
    assert published[0][2] != plain
    with TestClient(create_app(), base_url="https://testserver") as client:

        def post(route: str, body: dict[str, Any], headers: Any = None) -> Any:
            response = client.post(
                route, json=body, headers=_bearer() if headers is None else headers
            )
            assert response.status_code == HTTP_OK, response.text
            return response.json()

        for route, body, expected in published:
            assert post(route, body) == expected, route
        assert tiss_service.rules_requests == ["sk_voa_verified"]
        for route, body, expected in explicit:
            assert post(route, body) == expected, route
        invalid_explicit = deepcopy(package)
        padrao = deepcopy(invalid_explicit["regras"][0])
        padrao["id"] = "regex-invalida"
        padrao["check"] = {
            "tipo": "padrao",
            "pointer": "/operadora/registro_ans",
            "regex": "(",
        }
        invalid_explicit["regras"].append(padrao)
        invalid_response = client.post(
            "/v1/audit",
            json={"lote": lote, "operadora": invalid_explicit},
            headers=_bearer(),
        )
        assert invalid_response.status_code == HTTP_OK, invalid_response.text
        assert any(
            finding["message"] == "Pacote de regras inválido."
            for finding in invalid_response.json()["findings"]
        )
        invalid_utf8_package = deepcopy(package)
        invalid_utf8_rule = deepcopy(package["regras"][0])
        invalid_utf8_rule["id"] = "regex-utf8-invalido"
        invalid_utf8_rule["check"] = {
            "tipo": "padrao",
            "pointer": "/operadora/registro_ans",
            "regex": "\ud800",
        }
        invalid_utf8_package["regras"].append(invalid_utf8_rule)
        invalid_utf8_response = client.post(
            "/v1/audit",
            content=json.dumps(
                {"lote": lote, "operadora": invalid_utf8_package}, ensure_ascii=True
            ).encode("utf-8"),
            headers={**_bearer(), "Content-Type": "application/json"},
        )
        assert invalid_utf8_response.status_code == HTTP_OK, invalid_utf8_response.text
        assert any(
            finding["message"] == "Pacote de regras inválido."
            for finding in invalid_utf8_response.json()["findings"]
        )
        redos_package = deepcopy(package)
        redos_rule = deepcopy(package["regras"][0])
        redos_rule["id"] = "regex-linear"
        redos_rule["check"] = {
            "tipo": "padrao",
            "pointer": "/numero_lote",
            "regex": "^(a+)+$",
        }
        redos_package["regras"].append(redos_rule)
        long_lote = deepcopy(lote)
        long_lote["numero_lote"] = "a" * 100_000 + "!"
        started = time.perf_counter()
        redos_response = client.post(
            "/v1/audit",
            json={"lote": long_lote, "operadora": redos_package},
            headers=_bearer(),
        )
        redos_elapsed = time.perf_counter() - started
        assert redos_response.status_code == HTTP_OK, redos_response.text
        assert redos_elapsed < 0.5
        assert any(
            finding["code"] == "regra.padrao" for finding in redos_response.json()["findings"]
        )
        invalid_published = deepcopy(package)
        invalid_rule = deepcopy(package["regras"][0])
        invalid_rule["id"] = "regex-nao-suportada"
        invalid_rule["check"] = {
            "tipo": "padrao",
            "pointer": "/numero_lote",
            "regex": "(?=a)a",
        }
        invalid_published["regras"].append(invalid_rule)
        tiss_service.rules["org-1"] = invalid_published
        _published_rules.clear_cache()
        caplog.set_level(logging.WARNING, logger="tiss.server")
        invalid_published_response = client.post(
            "/v1/audit", json={"lote": lote}, headers=_bearer()
        )
        assert invalid_published_response.status_code == HTTP_OK, invalid_published_response.text
        assert any(
            finding["code"] == "regra.padrao" and finding["message"] == "Pacote de regras inválido."
            for finding in invalid_published_response.json()["findings"]
        )
        warning = next(
            record.getMessage()
            for record in caplog.records
            if record.getMessage() == "op=regras status=422"
        )
        assert "org-1" not in warning and "sk_voa_verified" not in warning
        tiss_service.rules["org-1"] = package
        _published_rules.clear_cache()
        assert post("/v1/sandbox/lotes", {"xml": xml}, {}) == enviar_lote(xml)
        assert len(tiss_service.rules_requests) == 2

        expired = time.monotonic() + _keys.CACHE_SECONDS + 1
        monkeypatch.setattr(_published_rules, "_now", lambda: expired)
        tiss_service.rules_failures = [HTTP_UNAVAILABLE]
        caplog.set_level(logging.WARNING, logger="tiss.server")
        assert post("/v1/validate", {"lote": lote}) == plain
        assert "op=regras status=503" in caplog.text
        assert "sk_voa_verified" not in caplog.text
        assert post("/v1/validate", {"lote": lote}) == published[0][2]
        assert len(tiss_service.rules_requests) == 4
        del tiss_service.rules["org-1"]
        monkeypatch.setattr(_published_rules, "_now", lambda: expired * 2)
        assert post("/v1/validate", {"lote": lote}) == plain
        assert post("/v1/validate", {"lote": lote}) == plain
        assert len(tiss_service.rules_requests) == 5
        monkeypatch.delenv("TISS_BACKEND_URL")
        _published_rules.clear_cache()
        tiss_service.rules["org-1"] = package
        assert post("/v1/validate", {"lote": lote}) == plain
        assert len(tiss_service.rules_requests) == 5
    monkeypatch.setenv("TISS_BACKEND_URL", "https://backend.example")

    billing = {
        "enforced": True,
        "payment_method_active": False,
        "billing_url": "https://painel.example/org/cobranca",
        "cloud_free_remaining": 0,
    }
    payment_required = {
        "code": 10190002,
        "error_name": "PAYMENT_REQUIRED",
        "error": "Cadastre uma forma de pagamento para usar este módulo.",
        "status": HTTP_PAYMENT_REQUIRED,
        "metadata": {"billing_url": billing["billing_url"]},
    }
    default_url = {
        **payment_required,
        "metadata": {"billing_url": "https://console.voa.health"},
    }
    assert {
        "tiss_cloud_guia",
        "tiss_extractor",
        "tiss_appeal",
        "tiss_accounts_review",
        "tiss_authorization",
    } == PAID_KINDS
    assert {op.usage_kind for op in OPS} <= PAID_KINDS | {_usage.API_CALL}
    cases = [
        ("tiss_extractor", billing, HTTP_PAYMENT_REQUIRED, payment_required),
        ("tiss_appeal", {**billing, "billing_url": None}, HTTP_PAYMENT_REQUIRED, default_url),
        ("tiss_cloud_guia", billing, HTTP_PAYMENT_REQUIRED, payment_required),
        ("tiss_cloud_guia", {**billing, "cloud_free_remaining": 3}, HTTP_OK, {"ok": True}),
        ("tiss_extractor", {**billing, "payment_method_active": True}, HTTP_OK, {"ok": True}),
        ("tiss_extractor", {**billing, "enforced": False}, HTTP_OK, {"ok": True}),
        ("tiss_extractor", None, HTTP_OK, {"ok": True}),
        ("tiss_api_call", billing, HTTP_OK, {"ok": True}),
    ]
    for index, (kind, case_billing, status, expected) in enumerate(cases):
        key = f"sk_voa_caso{index}"
        tiss_service.add_key(key, billing=case_billing)
        case_access = _keys.resolve(key)
        op = Op(
            "modulo_sintetico",
            lambda value: {"ok": True},
            _object({}),
            _object({}, additional=True),
            "Módulo sintético.",
            10,
            usage_kind=kind,
        )
        monkeypatch.setitem(_ops._VALIDATORS, op.name, _ops._VALIDATORS["sadt_catalog"])
        assert call(op, {}, CallContext(access=case_access)) == (status, expected), index


@pytest.mark.parametrize(
    ("scenario", "expected", "code", "registry", "rule_id"),
    [
        ("aprovado", "pago", "", None, None),
        ("duplicidade", "glosado", "3209", None, None),
        ("carteirinha_vencida", "glosado", "1017", None, None),
        ("sem_autorizacao", "glosado", "1818", None, None),
        ("aprovado", "glosado", "1818", "000000", "exige-autorizacao-consulta"),
        ("aprovado", "pago", "", "999999", None),
        ("autorizacao.aprovado", "1", "", None, None),
        ("autorizacao.pendente", "5", "", None, None),
        ("autorizacao.negado", "3", "3217", None, None),
    ],
)
def test_simulated_statement_round_trip(scenario, expected, code, registry, rule_id, monkeypatch):
    """Valida demonstrativos simulados de aprovação e glosa."""
    if scenario.startswith("autorizacao."):
        cenario = scenario.split(".", 1)[1]
        request = json.loads((ROOT / "tests/fixtures/autorizacao-solicitacao.json").read_text())
        xml = sandbox.responder_autorizacao(request, cenario=cenario)
        assert tiss.validate(xml).valid
        response = tiss.parse_autorizacao(xml)["autorizacao"]
        assert response["status_solicitacao"] == expected
        assert response["dados_autorizacao"]["numero_guia_operadora"]
        assert xml == sandbox.responder_autorizacao(request, cenario=cenario)
        for procedure in response["servicos_autorizados"]:
            assert procedure["quantidade_autorizada"] == (
                procedure["quantidade_solicitada"] if cenario == "aprovado" else "0"
            )
        if cenario == "negado":
            [denial_code] = response["motivos_negativa"]
            assert denial_code == code
            assert glosa(denial_code) is not None
            assert "sintética" in response["observacao"]
        return

    lote = examples.load("lote-valido")
    arguments = {"registro_ans": registry} if registry else {}
    response = enviar_lote(lote, cenario=scenario, **arguments)
    assert response["aceito"] is True
    assert len(response["numero_protocolo"]) == PROTOCOL_NUMBER_LENGTH
    assert response["protocolo"] == enviar_lote(lote, cenario=scenario, **arguments)["protocolo"]
    assert ("regras" in response) is (registry == "000000")
    if rule_id:
        assert any(item["rule"]["id"] == rule_id for item in response["regras"])

    xml = demonstrativo(response["protocolo"])
    assert tiss.validate(xml).valid
    decisions = tiss.parse_demonstrativo(xml)
    assert len(decisions) == len(response["resumo"]["guias"])
    if scenario == "sem_autorizacao":
        assert decisions[0].decision == expected
        assert code in decisions[0].motivo
        assert all(decision.decision == "pago" for decision in decisions[1:])
    else:
        assert all(decision.decision == expected for decision in decisions)
        if code:
            assert all(code in decision.motivo for decision in decisions)

    if scenario != "aprovado":
        return
    assert all(glosa(code)["descricao"] == text for code, text in _GLOSAS.values())
    with pytest.raises(SandboxError, match="temporária") as transient:
        enviar_lote(lote, cenario="falha_transitoria")
    assert transient.value.codigo == "sandbox.falha_transitoria"
    assert not transient.value.permanente
    retry = enviar_lote(lote, cenario="falha_transitoria", tentativa=2)
    assert all(
        decision.decision == "pago"
        for decision in tiss.parse_demonstrativo(demonstrativo(retry["protocolo"]))
    )
    with pytest.raises(SandboxError) as permanent:
        enviar_lote(lote, cenario="falha_permanente")
    assert permanent.value.codigo == "sandbox.falha_permanente"
    assert permanent.value.permanente

    invalid = enviar_lote(examples.load("lote-com-erros"))
    assert invalid["aceito"] is False
    assert invalid["protocolo"] is None
    assert invalid["findings"]

    def blocked(*args, **kwargs):
        raise AssertionError("network access attempted")

    monkeypatch.setattr(socket, "socket", blocked)
    monkeypatch.setattr(socket, "create_connection", blocked)
    monkeypatch.setenv("TISS_API_KEY", "local-key")
    assert tiss.validate(lote).valid
    assert tiss.parse_demonstrativo(examples.load("demonstrativo"))
    assert lookup("10101012", tabela="22")
    assert enviar_lote(lote)["aceito"]
