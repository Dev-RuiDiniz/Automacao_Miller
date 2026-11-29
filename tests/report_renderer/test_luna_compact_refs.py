import hashlib
import json
from copy import deepcopy

import pytest

from infra.report_renderer import anvisa_v8 as v, luna_v8 as luna


def _response(page, records=()):
    return {
        "paginas": [{"pagina": page, "estado": "analisada", "observacao": "Revisão sintética."}],
        "registros": list(records),
        "reconciliacao_anexos": [{
            "estado_revisao": "revisada",
            "paginas": [page],
            "limites": {"inicio": f"P{page}-L2", "fim": f"P{page}-L3"},
            "unidades_fonte": [{"ids_eventos": [record["id"] for record in records]}],
            "pendencias": [],
        }],
    }


@pytest.mark.parametrize(("case", "error"), [
    ("compacto", None),
    ("legado", None),
    ("campo_compartilhado", None),
    ("referencia_desconhecida", "referencia_evidencia_invalida"),
    ("quantidade_invalida", "referencia_evidencia_invalida"),
    ("ordem_invalida", "intervalo_evidencia_invalido"),
    ("evidencia_fora_da_ficha", "pagina_fora_do_registro"),
    ("limite_fora_do_bloco", "referencia_limite_fora_do_bloco"),
    ("limite_incompleto", "limites_bloco_invalidos"),
    ("pagina_pendente", "cobertura_pagina_invalida"),
])
def test_consolidacao_expande_referencias_compactas_antes_de_validar(monkeypatch, case, error):
    markdown = "## Página 1\nCabeçalho.\nContinuação.\n## Página 2\nAto documental.\nFundamento documental.\n"
    calls, diagnostics = [], []

    def diagnose(details):
        diagnostics.append(details)
        return "ANV8D-sintetico"

    first = ["P2-L2"]
    last = ["P2-L2", "P2-L3"]
    limits = ["P2-L2", "P2-L3"]
    if case == "legado":
        first = {"inicio": "P2-L2"}
        last = limits = {"inicio": "P2-L2", "fim": "P2-L3"}
    elif case == "referencia_desconhecida":
        first = ["P2-L99"]
    elif case == "quantidade_invalida":
        first = ["P2-L2", "P2-L3", "P2-L3"]
    elif case == "ordem_invalida":
        last = ["P2-L3", "P2-L2"]
    elif case == "evidencia_fora_da_ficha":
        first = ["P1-L2"]
    elif case == "limite_fora_do_bloco":
        limits = ["P1-L2", "P2-L3"]
    elif case == "limite_incompleto":
        limits = ["P2-L2"]

    record = {"id": "ANV8-P2-A", "categoria": "outros", "destino": "excluido",
              "justificativa": "Escopo sintético.", "paginas_origem": [2],
              "evidencias": [{"trecho_ref": first}]}
    supplement = dict(_response(2, [record]), parte=2)
    block = supplement["reconciliacao_anexos"][0]
    block.update(limites=limits, evidencias=[{"trecho_ref": last}])
    if case == "pagina_pendente":
        supplement["paginas"][0]["estado"] = "pendente"
    returned = {"complementos": [supplement], "sintese": []}
    if case == "campo_compartilhado":
        record.update(destino="incluido", justificativa_destino=record.pop("justificativa"),
                      conferencia_integridade={"estado": "revisada", "pendencias": []}, campos_adicionais={})
        record.update({name: {"$campo": "C1"} for name in v.FIELDS})
        record.update({name: [] for name in v.ARRAYS})
        supplement["campos_compartilhados"] = {
            "C1": {"estado": "confirmado", "valor": "Ato documental.", "evidencias": [{"trecho_ref": first}]},
        }
        returned["sintese"] = [{"texto": "Ato conferido.", "ids_eventos": [record["id"]]}]
    original = deepcopy(returned)

    def request(messages, *_, **options):
        data = json.loads(messages[-1]["content"])
        targets = data.get("paginas_alvo")
        calls.append((targets, options["schema"]))
        if targets == [1]:
            return _response(1)
        if targets == [2]:
            return {"contexto_necessario": [2]}
        return returned

    monkeypatch.setattr(luna, "_request", request)
    args = markdown, 2, hashlib.sha256(markdown.encode()).hexdigest(), "chave-sintetica", 30
    kwargs = {"provider": "openai", "diagnostic_sink": diagnose}
    if error:
        with pytest.raises(v.AnvisaError, match="consolidação final rejeitada"):
            luna.analyze(*args, **kwargs)
        assert diagnostics[-1]["falha"]["motivo"] == error
        assert diagnostics[-1]["resposta_rejeitada"] == original
    else:
        records, coverage = luna.analyze(*args, **kwargs)
        assert records[0]["evidencias"] == [{"pagina": 2, "trecho_literal": "Ato documental."}]
        inventory = coverage["reconciliacao_anexos"][1]
        assert inventory["limites"] == {
            "inicio": {"pagina": 2, "trecho_literal": "Ato documental."},
            "fim": {"pagina": 2, "trecho_literal": "Fundamento documental."},
        }
        assert inventory["evidencias"] == [{"pagina": 2, "trecho_literal": "Ato documental.\nFundamento documental."}]
        if case == "campo_compartilhado":
            assert records[0]["ato"]["evidencias"] == records[0]["evidencias"]

    assert returned == original
    assert [targets for targets, _ in calls] == [[1], [2], None]
    for index, (_, schema) in enumerate(calls):
        schema = schema["properties"] if index < 2 else schema["properties"]["complementos"]["items"]["properties"]
        locator = schema["registros"]["items"]["anyOf"][0]["properties"]["evidencias"]["items"]["properties"]["trecho_ref"]
        if index < 2:
            assert locator["type"] == "object"
        else:
            compact, legacy = locator["anyOf"]
            assert (compact["type"], compact["minItems"], compact["maxItems"], legacy["type"]) == ("array", 1, 2, "object")
            limits = schema["reconciliacao_anexos"]["items"]["properties"]["limites"]["anyOf"]
            assert (limits[0]["minItems"], limits[0]["maxItems"], limits[1]["type"]) == (2, 2, "object")
