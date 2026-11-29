import hashlib
import json

import pytest

from infra.report_renderer import luna_v8 as luna


def test_luna_preserva_o_corte_por_paginas_sem_identificadores_de_processo():
    pages = {1: "Texto longo. " * 100, 2: "Texto breve.", 3: "Outro texto."}

    assert luna._analysis_ranges(pages) == [[1, 2], [3]]
    assert luna._analysis_ranges({1: "Documento de uma página."}) == [[1]]


def test_luna_conta_identificadores_distintos_por_pagina():
    repeated = "12345.000001/2026-09\n" * 25
    distinct = "".join(f"12345.{index:06d}/2026-09\n" for index in range(1, 26))
    pages = dict.fromkeys(range(1, 9), "x" * len(repeated))
    pages.update({2: repeated, 7: distinct})

    assert luna._analysis_ranges(pages) == [list(range(1, 7)), [7, 8]]


@pytest.mark.parametrize(("last_page_bytes", "cut"), [(1200, 10), (1800, 9)])
def test_luna_equilibra_ids_sem_aumentar_bruscamente_contexto(last_page_bytes, cut):
    pages = dict.fromkeys(range(1, 13), "x" * 1200)
    for page in range(9, 13):
        ids = "".join(f"12345.{page * 100 + index:06d}/2026-09\n" for index in range(20))
        size = last_page_bytes if page == 12 else 1200
        pages[page] = ids + "x" * (size - len(ids))

    first, second = luna._analysis_ranges(pages)
    assert first == list(range(1, cut + 1))
    assert second == list(range(cut + 1, 13))
    assert list(luna._window(first, 12)) == list(range(1, cut + 3))
    assert list(luna._window(second, 12)) == list(range(cut - 1, 13))


def test_luna_balanceia_carga_mantendo_duas_analises_e_a_sintese(monkeypatch):
    pages = dict.fromkeys(range(1, 13), "Página sintética.\n")
    for page in (8, 9, 10):
        start = 1 + (page - 8) * 10
        pages[page] += "".join(f"12345.{index:06d}/2026-09\n" for index in range(start, start + 10))
    markdown = "".join(f"## Página {page}\n{text}" for page, text in pages.items())
    calls = []

    def request(messages, *_args, **_kwargs):
        data = json.loads(messages[-1]["content"])
        calls.append(data)
        if "partes" in data:
            return {"sintese": []}
        return {
            "paginas": [{"pagina": page, "estado": "analisada", "observacao": "Revisão sintética."}
                        for page in data["paginas_alvo"]],
            "registros": [],
            "reconciliacao_anexos": [],
        }

    def diagnose(details):
        raise AssertionError(details["falha"])

    monkeypatch.setattr(luna, "_request", request)
    _, coverage = luna.analyze(markdown, len(pages), hashlib.sha256(markdown.encode()).hexdigest(),
                               "chave-sintetica", 0, provider="openai", diagnostic_sink=diagnose)

    first, second, summary = calls
    assert first["paginas_alvo"] == list(range(1, 9))
    assert first["paginas_contexto"] == [9, 10]
    assert second["paginas_alvo"] == list(range(9, 13))
    assert second["paginas_contexto"] == [7, 8]
    assert [[row["pagina"] for row in part["paginas"]] for part in summary["partes"]] == [
        first["paginas_alvo"], second["paginas_alvo"],
    ]
    assert [row["pagina"] for row in coverage["paginas"]] == list(pages)
    assert coverage["processamento_incremental"]["chamadas"] == 3
