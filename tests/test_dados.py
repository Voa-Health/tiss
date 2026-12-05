from __future__ import annotations

import datetime
import hashlib
import io
import json
from typing import ClassVar
from zipfile import ZipFile

import pytest
from conftest import ROOT

from scripts import _manutencao_ans, _manutencao_common, _manutencao_glosa, manutencao
from scripts._manutencao_tuss import bake_tuss_archive, preserve_shrunk_tables
from tiss import dominio, glosa, operadoras
from tiss._schema import (
    PINNED_PROVENANCE,
    compile_schema,
    schema_dir,
    verify_schema_bundle,
)
from tiss.codes import CODE_CATALOG
from tiss.tuss import info, lookup, search, tables
from tiss.tuss._index import TussIndex, content_tokens, fold, is_vigente


def test_tuss_lookup_search_and_copy_contract():
    assert info()["records"] >= 68_022
    assert {row["tabela"] for row in tables()} == {"18", "19", "20", "22"}
    assert lookup("10101012", tabela="22")
    assert search("ressonância magnética", tabela="22")
    row = lookup("10101012", tabela="22")[0]
    row["codigo"] = "changed"
    assert lookup("10101012", tabela="22")[0]["codigo"] == "10101012"
    with pytest.raises(ValueError, match="tabelas disponíveis"):
        lookup("1", tabela="unknown")
    with pytest.raises(ValueError):
        search("")


def _check_fontes_integra(tmp_path, monkeypatch):
    source = b"fonte sintetica"
    digest = hashlib.sha256(source).hexdigest()
    manifest = tmp_path / "fontes.json"
    captured = json.loads(_manutencao_common._SOURCE_MANIFEST.read_text())
    assert _manutencao_ans.PDA_URL in captured
    url = _manutencao_glosa.PAINEL_URL + _manutencao_glosa._arquivo("percentual_glosa_inicial")
    captured[url] = {"max_bytes": len(source), "sha256": digest}
    manifest.write_text(json.dumps(captured), encoding="utf-8")
    monkeypatch.setattr(_manutencao_common, "_SOURCE_MANIFEST", manifest)
    prior = tmp_path / "dados"
    target = prior / url.rsplit("/", 1)[-1]
    out = tmp_path / "indicadores.json"
    prior.mkdir()
    target.write_bytes(b"versao anterior")
    monkeypatch.setattr(
        manutencao, "baixar_painel", lambda _: _manutencao_glosa.baixar_painel(prior)
    )
    args = ["ans-glosa", "--out", str(out)]
    for body, error in (
        (b"fonte alterada", "SHA-256 divergente"),
        (source + b"!", "Tamanho excede o limite"),
    ):
        monkeypatch.setattr(
            _manutencao_common.urllib.request,
            "urlopen",
            lambda *a, body=body, **kw: io.BytesIO(body),
        )
        with pytest.raises(ValueError, match=error):
            manutencao.main(args)
        assert target.read_bytes() == b"versao anterior"
        assert not out.exists()
        assert sorted(prior.iterdir()) == [target]
    monkeypatch.setattr(
        _manutencao_common.urllib.request, "urlopen", lambda *a, **kw: io.BytesIO(source)
    )
    assert _manutencao_common.download(url, target) == digest
    assert target.read_bytes() == source


def test_tuss_bake_and_index_are_deterministic(tmp_path, caplog, capsys, monkeypatch):
    with monkeypatch.context() as patch:
        _check_fontes_integra(tmp_path, patch)
    fixtures = ROOT / "tests/fixtures"
    tables = {name: fixtures / f"tuss_curated_t{name}.csv" for name in ("18", "19", "20", "22")}
    baked = tmp_path / "baked.json"
    arguments = ["tuss", "--out", str(baked)]
    arguments.extend(f"--table={table}={path}" for table, path in tables.items())
    assert manutencao.main(arguments) == 0
    assert baked.read_bytes() == (fixtures / "tuss_curated.json").read_bytes()

    dataset = json.loads(baked.read_text(encoding="utf-8"))
    index = TussIndex(dataset["records"], tables=dataset["tables"])
    assert index.get("10101012", tabela="22")
    assert index.lookup("consulta em consultorio", today=datetime.date(2026, 6, 22))
    assert fold("Consultório") == "consultorio"
    assert content_tokens("ressonância magnética do crânio") == {"rm", "cranio"}
    assert not is_vigente({"vigencia_fim": "2015-12-31"}, "2026-01-01")
    dated = TussIndex(
        [{"tabela": "22", "codigo": "X1", "termo": "Exemplo", "vigencia_fim": "2020-01-01"}],
        tables={"22": "Procedimentos"},
    )
    assert not dated.get("X1", include_expired=False, today=datetime.date(2026, 1, 1))
    assert dated.get("X1", include_expired=True, today=datetime.date(2026, 1, 1))

    notebook = json.loads((ROOT / "docs/tutoriais/01-validar-um-lote.ipynb").read_text())
    output = "".join(notebook["cells"][1]["outputs"][0]["data"]["text/plain"]).rstrip("\n")
    destination = tmp_path / "tutoriais"

    assert manutencao.main(["gitbook", str(destination)]) == 0
    pages = sorted(destination.glob("*.md"))
    assert len(pages) == 9
    first_page = (destination / "01-validar-um-lote.md").read_text()
    assert first_page.startswith(
        "---\ndescription: Comece pelo exemplo incluído. O relatório reúne achados que podem "
        "ser revisados antes de corrigir a guia.\n---"
    )
    colab_url = (
        "https://colab.research.google.com/github/Voa-Health/tiss/blob/main/docs/tutoriais/"
        "01-validar-um-lote.ipynb"
    )
    assert colab_url in first_page
    assert f"```text\n{output}\n```" in first_page
    first_run = {page.name: page.read_bytes() for page in pages}

    assert manutencao.main(["gitbook", str(destination)]) == 0
    assert {page.name: page.read_bytes() for page in pages} == first_run
    _assert_tuss_bake_archive_accepts_ans_columns(tmp_path, caplog, capsys)


def _assert_tuss_bake_archive_accepts_ans_columns(tmp_path, caplog, capsys):
    assert _manutencao_ans.DOMAIN_OUT == ROOT / "src/tiss/dominio/_data/domain.json"
    assert _manutencao_ans.HEALTHPLANS_OUT == ROOT / "src/tiss/operadoras/_data/healthplans.json"
    assert _manutencao_ans.GLOSA_OUT == ROOT / "src/tiss/_data/glosas.json"

    archive = tmp_path / "pda.zip"
    source_tables = {
        "pda-049-tabela_18.csv": (
            "CD_TERMO;NM_TERMO;DS_TERMO_DETALHADA;DT_INICIO_VIGENCIA;DT_FIM_VIGENCIA\n"
            "001;Diária;Descrição detalhada;2012-10-10;\n"
        ),
        "pda-049-tabela_19.csv": (
            "CD_TERMO;NM_TERMO;DT_INICIO_VIGENCIA;DT_FIM_VIGENCIA\n002;Material;2016-10-01;\n"
        ),
        "pda-049-tabela_20.csv": (
            "CD_TERMO;NM_TERMO;DT_INICIO_VIGENCIA;DT_FIM_VIGENCIA\n003;Medicamento;2016-01-01;\n"
        ),
        "pda-049-tabela_22.csv": (
            "CD_TERMO;NM_TERMO;DT_INICIO_VIGENCIA;DT_FIM_VIGENCIA\n004;Procedimento;2009-02-13;\n"
        ),
    }
    with ZipFile(archive, "w") as bundle:
        for name, content in source_tables.items():
            bundle.writestr(name, content)

    dataset = bake_tuss_archive(archive)

    assert set(dataset["tables"]) == {"18", "19", "20", "22"}
    assert dataset["source_records"] == {"18": 1, "19": 1, "20": 1, "22": 1}
    assert dataset["records"][0] == {
        "tabela": "18",
        "codigo": "001",
        "termo": "Diária",
        "descricao": "Descrição detalhada",
        "vigencia_inicio": "2012-10-10",
        "vigencia_fim": "",
    }

    previous_18 = [
        {"tabela": "18", "codigo": f"18-old-{index:02d}", "termo": f"Anterior {index}"}
        for index in range(20)
    ]
    retained_22 = {
        "tabela": "22",
        "codigo": "22-retained",
        "termo": "Anterior retido",
        "vigencia_inicio": "2010-01-01",
        "vigencia_fim": "2025-04-30",
    }
    republished_open_previous = {
        "tabela": "22",
        "codigo": "22-republished-open",
        "termo": "Termo anterior",
        "vigencia_inicio": "2018-01-01",
        "vigencia_fim": "",
    }
    republished_contiguous_previous = {
        "tabela": "22",
        "codigo": "22-republished-contiguous",
        "termo": "Termo anterior",
        "vigencia_inicio": "2018-01-01",
        "vigencia_fim": "2025-05-31",
    }
    gap_previous = {
        "tabela": "22",
        "codigo": "22-gap",
        "termo": "Termo anterior",
        "vigencia_inicio": "2009-01-01",
        "vigencia_fim": "2020-12-31",
    }
    republished_empty_previous = {
        "tabela": "22",
        "codigo": "22-republished-empty",
        "termo": "Termo anterior",
        "vigencia_inicio": "2018-01-01",
        "vigencia_fim": "",
    }
    previous_22 = [
        retained_22,
        republished_open_previous,
        republished_contiguous_previous,
        gap_previous,
        republished_empty_previous,
        {"tabela": "22", "codigo": "22-old-00", "termo": "Anterior"},
    ]
    current_18 = [{"tabela": "18", "codigo": "18-new", "termo": "Novo"}]
    republished_open_current = {
        "tabela": "22",
        "codigo": "22-republished-open",
        "termo": "Termo republicado",
        "vigencia_inicio": "2025-06-01",
        "vigencia_fim": "",
    }
    republished_contiguous_current = {
        "tabela": "22",
        "codigo": "22-republished-contiguous",
        "termo": "Termo republicado",
        "vigencia_inicio": "2025-06-01",
        "vigencia_fim": "",
    }
    gap_current = {
        "tabela": "22",
        "codigo": "22-gap",
        "termo": "Termo republicado",
        "vigencia_inicio": "2025-06-01",
        "vigencia_fim": "",
    }
    republished_empty_current = {
        "tabela": "22",
        "codigo": "22-republished-empty",
        "termo": "Termo republicado",
        "vigencia_inicio": "",
        "vigencia_fim": "",
    }
    current_22 = [
        republished_open_current,
        republished_contiguous_current,
        gap_current,
        republished_empty_current,
        *[
            {"tabela": "22", "codigo": f"22-new-{index:02d}", "termo": f"Novo {index}"}
            for index in range(3)
        ],
    ]
    current = {
        "records": [*reversed(current_22), *current_18],
        "source_records": {"18": 1, "22": 7},
    }
    previous = {
        "records": [*reversed(previous_22), *reversed(previous_18)],
        "source_records": {"18": 20, "22": 6},
    }

    caplog.set_level("INFO")
    preserved = preserve_shrunk_tables(current, previous)

    assert preserved == ["18"]
    assert "Mantidos 2 códigos TUSS ausentes na fonte ANS" in caplog.text
    records_by_key = {(record["tabela"], record["codigo"]): record for record in current["records"]}
    assert len(records_by_key) == len(current["records"])
    assert all(records_by_key[("18", record["codigo"])] == record for record in previous_18)
    assert ("18", "18-new") not in records_by_key
    assert records_by_key[("22", retained_22["codigo"])] == retained_22
    assert all(
        records_by_key[("22", record["codigo"])] == record
        for record in (retained_22, previous_22[-1])
    )
    assert records_by_key[("22", "22-republished-open")] == {
        **republished_open_current,
        "vigencia_inicio": "2018-01-01",
    }
    assert records_by_key[("22", "22-republished-contiguous")] == {
        **republished_contiguous_current,
        "vigencia_inicio": "2018-01-01",
    }
    assert records_by_key[("22", "22-gap")] == gap_current
    assert records_by_key[("22", "22-republished-empty")] == {
        **republished_empty_current,
        "vigencia_inicio": "2018-01-01",
    }
    assert all(records_by_key[("22", record["codigo"])] == record for record in current_22[4:])
    record_keys = [(record["tabela"], record["codigo"]) for record in current["records"]]
    assert record_keys == sorted(record_keys, key=lambda key: (int(key[0]), key[1]))

    out_path = tmp_path / "tuss.json"
    cli_previous = {
        "records": [
            *previous_18,
            {"tabela": "22", "codigo": "22-cli-retained", "termo": "Anterior"},
        ]
    }
    out_path.write_text(json.dumps(cli_previous), encoding="utf-8")
    caplog.clear()
    assert manutencao.main(["tuss", "--pda-zip", str(archive), "--out", str(out_path)]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "::warning::Tabela TUSS 18 encolheu na fonte ANS; mantidos os registros anteriores"
    ]
    assert caplog.text.count("Mantidos 1 códigos TUSS ausentes na fonte ANS") == 1
    _assert_tuss_source_counts()


def _assert_tuss_source_counts():
    previous_records = [
        {"tabela": "18", "codigo": f"18-{index:03d}", "termo": f"Anterior {index}"}
        for index in range(150)
    ]
    previous = {
        "records": previous_records,
        "source_records": {"18": 100},
    }
    current_95_records = [
        {"tabela": "18", "codigo": f"18-{index:03d}", "termo": f"Atual {index}"}
        for index in range(95)
    ]
    current_95 = {"records": current_95_records, "source_records": {"18": 95}}

    assert preserve_shrunk_tables(current_95, previous) == []
    assert len(current_95["records"]) == 150
    records_by_key = {
        record["codigo"]: record for record in current_95["records"] if record["tabela"] == "18"
    }
    assert records_by_key["18-000"] == current_95_records[0]
    assert records_by_key["18-149"] == previous_records[-1]
    assert current_95["source_records"]["18"] == 95

    current_80 = {
        "records": [
            {"tabela": "18", "codigo": f"18-{index:03d}", "termo": f"Nova fonte {index}"}
            for index in range(80)
        ],
        "source_records": {"18": 80},
    }
    assert preserve_shrunk_tables(current_80, previous) == ["18"]
    assert current_80["records"] == previous_records
    assert current_80["source_records"]["18"] == 100


def test_packaged_data_and_catalog_glosas():
    assert dominio.lookup("38", "1801")[0]["descricao"] == glosa("1801")["descricao"]
    assert len(dominio.tables()) >= 14
    assert operadoras.lookup("419761")["registro_ans"] == "419761"
    bradesco = {row["periodo"]: row for row in operadoras.perfil("005711")["indicadores"]["serie"]}
    assert bradesco["2025-01"]["glosa_inicial"] == 19.47
    assert "glosa_inicial" not in bradesco["2025-01"]["inconsistentes"]
    assert bradesco["2025-02"]["glosa_inicial"] == 99.06
    assert "glosa_inicial" in bradesco["2025-02"]["inconsistentes"]
    assert not bradesco["2025-02"]["consistente"]
    assert "guias_sem_retorno" in bradesco["2022-02"]["inconsistentes"]
    assert "guias_sem_retorno" not in bradesco["2024-02"]["inconsistentes"]
    baixa = [{"guias_sem_retorno": valor, "inconsistentes": []} for valor in (0.2, 0.3, 2.0)]
    _manutencao_glosa._inconsistentes(baixa)
    assert not baixa[2]["inconsistentes"]
    ausente = operadoras.perfil("422681")["indicadores"]["serie"][6]
    assert (ausente["periodo"], ausente["glosa_inicial"]) == ("2024-01", None)
    assert "glosa_inicial" in ausente["inconsistentes"]
    assert operadoras.perfil("999999") is None
    expected = {
        "audit.procedimento_fora_da_tabela": "1801",
        "tuss.inexistente": "1801",
        "tuss.fora_de_vigencia": "1801",
        "audit.autorizacao_ausente": "1425",
        "audit.autorizacao_vencida": "1414",
        "audit.carteirinha_ausente": "1001",
        "guia.carteirinha_ausente": "1001",
        "regra.exige_autorizacao": "1818",
        "audit.carteirinha_vencida": "1017",
        "guia.executante_ausente": "1311",
        "guia.sequencial": "3167",
        "audit.data_ausente": "3226",
        "audit.operadora_divergente": "5027",
        "lote.hash_divergente": "5014",
        "versao.nao_suportada": "5028",
        "versao.divergente": "5028",
        "xml.malformado": "5002",
    }
    actual = {code: spec["glosa"] for code, spec in CODE_CATALOG.items() if spec["glosa"]}
    assert actual == expected
    assert all(glosa(code)["descricao"] for code in expected.values())


def test_xsd_data_provenance_and_compile():
    source = schema_dir("4.03.00")
    manifest = json.loads((source / "provenance.json").read_text())
    digest = hashlib.sha256((source / "provenance.json").read_bytes()).hexdigest()
    assert digest == PINNED_PROVENANCE["4.03.00"]
    assert manifest["archive_sha256"] == (
        "db8640e1c3b87085892f54f838bfcea9934439ff365798c8428559f88c13d62d"
    )
    assert len(manifest["files"]) == 7
    assert verify_schema_bundle(source, expected_version="4.03.00").name == manifest["root"]
    assert compile_schema("4.03.00")


def test_tuss_info_uses_shared_index_header(monkeypatch):
    from tiss import tuss

    class Index:
        size = 5
        metadata: ClassVar[dict[str, object]] = {
            "source": "bundle",
            "license": "CC BY-ND",
            "tables": {"22": "Procedimentos"},
        }

    monkeypatch.setattr(tuss, "get_default_index", Index)
    assert tuss.info() == {
        "source": "bundle",
        "license": "CC BY-ND",
        "records": 5,
        "tables": {"22": "Procedimentos"},
    }
