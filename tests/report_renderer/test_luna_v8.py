import base64
import errno
import hashlib
import io
import json
import re
from types import SimpleNamespace
from urllib.error import URLError
from zipfile import ZipFile

import pytest
from fastapi.testclient import TestClient
from pypdf import PdfReader

from infra.report_renderer import anvisa_v8 as v, diagnostics, luna_v8 as luna, terra_budget, transport
from infra.report_renderer.app import app
from tests.report_renderer.test_incremental import checkpoint, full_record, response as incremental_response, source


def response(targets, records=()):
    result = incremental_response(targets, records)
    result["reconciliacao_anexos"][0].update(
        paginas=targets,
        limites={"inicio": f"P{targets[0]}-L2", "fim": f"P{targets[-1]}-L4"},
    )
    return result


def _payload(text):
    return {
        "markdown": text, "page_count": text.count("## Página "),
        "markdown_sha256": hashlib.sha256(text.encode()).hexdigest(),
        "source_filename": "sintetico.md",
        "diagnostic_context": {"submission_id": "protocolo-sintetico",
                               "attempt_number": 1, "execution_id": "execucao-sintetica"},
    }


def _client(monkeypatch, model=None, provider="openrouter"):
    if model is None:
        monkeypatch.delenv("ANVISA_V8_MODEL", raising=False)
    else:
        monkeypatch.setenv("ANVISA_V8_MODEL", model)
    monkeypatch.setenv("ANVISA_V8_PROVIDER", provider)
    monkeypatch.setenv("INTERNAL_API_TOKEN", "token-sintetico")
    monkeypatch.setenv("OPENROUTER_API_KEY", "chave-sintetica")
    monkeypatch.setenv("OPENAI_API_KEY", "chave-openai-sintetica")
    return TestClient(app)


def _sse_event(event_type, **fields):
    lines = json.dumps({"type": event_type, **fields}, indent=2).encode().splitlines()
    return b"event: " + event_type.encode() + b"\r\n" + b"".join(b"data: " + line + b"\r\n" for line in lines) + b"\r\n"


def _mock_responses(content, **fields):
    body = {"model": luna.OPENAI_MODEL, "status": "completed", "id": "resp_sintetica", "output": [
        {"type": "reasoning", "summary": []},
        {"type": "message", "role": "assistant", "status": "completed", "content": content},
    ]}
    body.update(fields)
    return io.BytesIO(b": heartbeat\n\n"
                      + _sse_event("response.created", response={"status": "in_progress"})
                      + _sse_event("response.output_text.delta", delta='{"fragmento":true}')
                      + _sse_event("response." + body["status"], response=body))


@pytest.mark.parametrize("committed,prior_calls,limit", [(0, 0, None), (31_250_123, 17, "61250123")])
def test_terra_analisa_duas_faixas_e_consolida_com_orcamento_persistido(
    monkeypatch, diagnostics_root, committed, prior_calls, limit,
):
    calls = []

    def open_request(request, *, timeout):
        assert request.full_url == luna.OPENAI_RESPONSES_URL
        payload = json.loads(request.data)
        assert payload["model"] == terra_budget.MODEL
        assert payload["service_tier"] == "default"
        assert payload["prompt_cache_options"] == {"mode": "implicit", "ttl": "30m"}
        assert payload["stream"] and not payload["store"] and not payload["background"]
        data = json.loads(payload["input"][-1]["content"])
        targets = data.get("paginas_alvo")
        calls.append(targets)
        if targets:
            result = response(targets)
        else:
            assert [part["paginas"][0]["pagina"] for part in data["partes"]] == [1, 2]
            result = {"sintese": []}
        return _mock_responses([{"type": "output_text", "text": json.dumps(result)}],
                               model=terra_budget.MODEL, service_tier="default",
                               usage={"input_tokens": 2000, "output_tokens": 300})

    monkeypatch.setenv("ANVISA_TERRA_TEST_SUBMISSION", "protocolo-sintetico")
    if limit is not None:
        monkeypatch.setenv("ANVISA_TERRA_TEST_BUDGET_MICRODOLLARS", limit)
        with terra_budget.checkpoint_for("protocolo-sintetico") as ledger:
            ledger.save({"microdolares_comprometidos": committed, "chamadas": prior_calls})
    monkeypatch.setattr(luna, "build_opener", lambda *_: SimpleNamespace(open=open_request))
    result = _client(monkeypatch, provider="openai").post("/v1/analyze-anvisa-v8", json=_payload(source(2)),
                                                         headers={"X-Internal-Token": "token-sintetico"})
    assert result.status_code == 200, result.text
    assert calls == [[1], [2], None]
    assert base64.b64decode(result.json()["report_pdf_base64"]).startswith(b"%PDF-")
    context = result.json()["report_context"]
    assert context["model"] == terra_budget.MODEL
    assert context["analysis_checkpoint"]["chamadas"] == 3
    expected = {"microdolares_comprometidos": committed + 13_200, "chamadas": prior_calls + 3}
    assert context["analysis_checkpoint"]["orcamento_terra"] == expected
    with terra_budget.checkpoint_for("protocolo-sintetico") as ledger:
        assert ledger.load() == expected


@pytest.mark.parametrize("limit, status", [("20000000", 200), ("3955000", 409)])
def test_terra_revisa_so_o_bloco_pendente_e_reutiliza_respostas(monkeypatch, diagnostics_root, limit, status):
    calls = []

    def open_request(request, *, timeout):
        upstream = json.loads(request.data)
        schema = upstream["text"]["format"]["schema"]
        data = json.loads(upstream["input"][-1]["content"])
        calls.append(data.get("paginas_alvo"))
        if len(calls) == 1:
            assert data["paginas_alvo"] == [1, 2]
            result = response([1, 2])
        elif len(calls) == 2:
            assert data["paginas_alvo"] == [3, 4]
            result = {"contexto_necessario": [4]}
        elif len(calls) == 3:
            assert data["pendencias"][0]["paginas_alvo"] == [3, 4]
            partial = response([3], [full_record(3)])
            partial["paginas"].append({"pagina": 4, "estado": "pendente", "observacao": "Revisão pendente."})
            result = {"complementos": [dict(partial, parte=2)], "sintese": []}
        else:
            assert len(calls) == 4 and schema["title"] == luna.REVIEW_SCHEMA_TITLE
            assert data["paginas_alvo"] == [4]
            records = schema["properties"]["registros"]
            assert records["maxItems"] == 12
            assert all(variant["properties"]["id"]["pattern"].startswith("^ANV8-P")
                       for variant in records["items"]["anyOf"])
            instructions = upstream["input"][-2]["content"]
            assert "estado_revisao revisada e pendencias igual a []" in instructions
            assert "ANV8-P3-L12-A" in instructions
            result = response([4], [full_record(4)])
        return _mock_responses([{"type": "output_text", "text": json.dumps(result)}], model=terra_budget.MODEL,
                               service_tier="default", usage={"input_tokens": 2000, "output_tokens": 300})

    monkeypatch.setenv("ANVISA_TERRA_TEST_SUBMISSION", "protocolo-sintetico")
    monkeypatch.setenv("ANVISA_TERRA_TEST_BUDGET_MICRODOLLARS", limit)
    monkeypatch.setattr(luna, "build_opener", lambda *_: SimpleNamespace(open=open_request))
    client = _client(monkeypatch, provider="openai")
    payload = _payload(source(4))
    for attempt in (1, 2):
        if attempt == 2:
            monkeypatch.setattr(luna, "REVIEW_INSTRUCTIONS", luna.REVIEW_INSTRUCTIONS + "\nOriente a revisão pelos limites.")
        payload["diagnostic_context"].update(attempt_number=attempt, execution_id=f"execucao-{attempt}")
        result = client.post("/v1/analyze-anvisa-v8", json=payload, headers={"X-Internal-Token": "token-sintetico"})
        assert result.status_code == status, result.text
        if status == 409:
            assert "ORÇAMENTO PAUSADO" in result.json()["detail"]
            continue
        progress = result.json()["report_context"]["analysis_checkpoint"]
        assert progress["chamadas"] == len(progress["metricas_chamadas"]) == 4
        with ZipFile(io.BytesIO(base64.b64decode(result.json()["bundle_base64"]))) as bundle:
            coverage = json.loads(bundle.read("cobertura_anvisa_v8.json"))
            assert [row["estado"] for row in coverage["paginas"]] == ["analisada"] * 4
            assert coverage["sintese"][0]["ids_eventos"] == ["ANV8-P3-A", "ANV8-P4-A"]
            assert bundle.read("relatorio_anvisa_v8.pdf").startswith(b"%PDF-")
    expected_calls = [[1, 2], [3, 4], None] + ([[4]] if status == 200 else [])
    assert calls == expected_calls
    with terra_budget.checkpoint_for("protocolo-sintetico") as ledger:
        assert ledger.load() == {"microdolares_comprometidos": 4_400 * len(expected_calls),
                                 "chamadas": len(expected_calls)}


def test_terra_aplica_esforco_maximo_nas_duas_analises_densas_e_na_consolidacao(monkeypatch, diagnostics_root):
    calls = []

    def open_request(request, *, timeout):
        assert request.full_url == luna.OPENAI_RESPONSES_URL
        payload = json.loads(request.data)
        assert payload["model"] == terra_budget.MODEL
        assert payload["reasoning"] == {"effort": "max"}
        assert payload["max_output_tokens"] == terra_budget.MAX_OUTPUT_TOKENS
        messages = payload["input"]
        assert any(luna.INSTRUCTIONS == item["content"] for item in messages[:-1])
        data = json.loads(messages[-1]["content"])
        targets = data.get("paginas_alvo")
        calls.append(targets)
        if targets is not None:
            assert any(luna.ANALYSIS_INSTRUCTIONS == item["content"] for item in messages[:-1])
            result = response(targets) if targets == [1] else {"contexto_necessario": targets}
        else:
            assert any(luna.COMPLETION_INSTRUCTIONS == item["content"] for item in messages[:-1])
            assert [part["paginas"][0]["pagina"] for part in data["partes"]] == [1, 2]
            pending, = data["pendencias"]
            assert pending["parte"] == 2 and pending["paginas_alvo"] == [2]
            result = {"complementos": [dict(response([2]), parte=2)], "sintese": []}
        return _mock_responses([{"type": "output_text", "text": json.dumps(result)}],
                               model=terra_budget.MODEL, service_tier="default",
                               usage={"input_tokens": 2000, "output_tokens": 300})

    monkeypatch.setattr(luna, "DENSE_REQUEST_BYTES", 1)
    monkeypatch.setattr(luna, "build_opener", lambda *_: SimpleNamespace(open=open_request))
    monkeypatch.setenv("ANVISA_TERRA_TEST_SUBMISSION", "protocolo-sintetico")
    result = _client(monkeypatch, provider="openai").post("/v1/analyze-anvisa-v8", json=_payload(source(2)),
                                                         headers={"X-Internal-Token": "token-sintetico"})
    assert result.status_code == 200, result.text
    assert calls == [[1], [2], None]
    assert base64.b64decode(result.json()["report_pdf_base64"]).startswith(b"%PDF-")


@pytest.mark.parametrize("reused,changes,expected_status", [
    (1, {}, 200), (2, {}, 200), (3, {}, 200), (1, {"provider": "openrouter"}, 409),
    (1, {"bloco": {}}, 422), (1, {"resposta_rejeitada": {}}, 422),
    (2, {"retomada_primeira_analise": {}}, 409), (2, {"bloco": {}}, 422),
    (3, {"retomada_segunda_analise": {}}, 409),
])
def test_terra_revalida_respostas_guardadas_antes_da_proxima_chamada(
    monkeypatch, diagnostics_root, reused, changes, expected_status,
):
    markdown = source(2)
    payload = _payload(markdown)
    markers = list(v.PAGE.finditer(markdown))
    pages = {1: markdown[markers[0].end():markers[1].start()], 2: markdown[markers[1].end():]}
    def frame_for(number):
        frame, _ = luna._input(pages, [number], luna._window([number], len(pages)))
        return {field: frame[field] for field in ("paginas_alvo", "paginas_enviadas", "markdown_documental")}

    prior = payload["diagnostic_context"]
    prior_metrics = {"prompt_tokens": 2000, "completion_tokens": 300, "total_tokens": 2300}
    saved_budget = {"microdolares_comprometidos": 4400, "chamadas": 1}
    initial = diagnostics.DiagnosticWriter(payload["markdown_sha256"], prior)({
        "model": terra_budget.MODEL, "provider": "openai", "prompt_sha256": v.PROMPT_HASH,
        "bloco": frame_for(1), "resposta_rejeitada": response([1]), "metricas_chamadas": [prior_metrics],
        "orcamento_terra": saved_budget, **(changes if reused == 1 else {}),
    })
    reference = initial
    if reused >= 2:
        second_context = dict(prior, attempt_number=2, execution_id="execucao-parte-dois")
        saved_budget = {"microdolares_comprometidos": 8800, "chamadas": 2}
        reference = diagnostics.DiagnosticWriter(payload["markdown_sha256"], second_context)({
            "model": terra_budget.MODEL, "provider": "openai", "prompt_sha256": v.PROMPT_HASH,
            "bloco": frame_for(2), "resposta_rejeitada": response([2]), "metricas_chamadas": [prior_metrics, prior_metrics],
            "orcamento_terra": saved_budget,
            "retomada_primeira_analise": {"diagnostico": initial, "execucao": prior["execution_id"]},
            **(changes if reused == 2 else {}),
        })
    second = reference
    if reused == 3:
        consolidation = dict(prior, attempt_number=3, execution_id="consolidacao-rejeitada")
        saved_budget = {"microdolares_comprometidos": 13_200, "chamadas": 3}
        reference = diagnostics.DiagnosticWriter(payload["markdown_sha256"], consolidation)({
            "model": terra_budget.MODEL, "provider": "openai", "prompt_sha256": v.PROMPT_HASH,
            "resposta_rejeitada": {"complementos": [], "sintese": []}, "partes_validadas": [{}, {}],
            "metricas_chamadas": [prior_metrics] * 3, "orcamento_terra": saved_budget,
            "retomada_primeira_analise": {"diagnostico": initial, "execucao": prior["execution_id"]},
            "retomada_segunda_analise": {"diagnostico": second, "execucao": "execucao-parte-dois"}, **changes,
        })
    payload["diagnostic_context"] = dict(prior, attempt_number=reused + 1, execution_id="execucao-retomada")
    with terra_budget.checkpoint_for(prior["submission_id"]) as ledger:
        ledger.save(saved_budget)
    calls = []

    def open_request(request, *, timeout):
        upstream = json.loads(request.data)
        data = json.loads(upstream["input"][-1]["content"])
        targets = data.get("paginas_alvo")
        calls.append(targets)
        if targets is not None:
            assert targets == [2]
            result = response(targets)
        else:
            assert [part["paginas"][0]["pagina"] for part in data["partes"]] == [1, 2]
            result = {"sintese": []}
        return _mock_responses([{"type": "output_text", "text": json.dumps(result)}],
                               model=terra_budget.MODEL, service_tier="default",
                               usage={"input_tokens": 2000, "output_tokens": 300})

    monkeypatch.setenv("ANVISA_TERRA_TEST_SUBMISSION", prior["submission_id"])
    monkeypatch.setenv("ANVISA_TERRA_TEST_RESUME_DIAGNOSTIC", reference)
    monkeypatch.setattr(luna, "build_opener", lambda *_: SimpleNamespace(open=open_request))
    result = _client(monkeypatch, provider="openai").post("/v1/analyze-anvisa-v8", json=payload,
                                                         headers={"X-Internal-Token": "token-sintetico"})
    assert result.status_code == expected_status, result.text
    restored = min(reused, 2)
    assert calls == ([[2], None][restored - 1:] if expected_status == 200 else [])
    with terra_budget.checkpoint_for(prior["submission_id"]) as ledger:
        assert ledger.load()["chamadas"] == reused + len(calls)
    if expected_status == 200:
        assert base64.b64decode(result.json()["report_pdf_base64"]).startswith(b"%PDF-")
        report = result.json()["report_context"]["analysis_checkpoint"]
        assert report["chamadas"] == len(report["metricas_chamadas"]) == 3
        assert report["metricas_chamadas"][:restored] == [prior_metrics] * restored
        assert report["lotes_reutilizados"] == restored
        assert report["retomada_primeira_analise"] == {"diagnostico": initial, "execucao": prior["execution_id"]}
        if restored == 2:
            assert report["retomada_segunda_analise"] == {"diagnostico": second, "execucao": "execucao-parte-dois"}


@pytest.mark.parametrize("committed,limit", [(29_000_000, None), (53_000_000, "53500000"), (31_000_000, None)])
def test_terra_pausa_antes_de_enviar_quando_o_saldo_nao_cobre_a_reserva(
    monkeypatch, diagnostics_root, committed, limit,
):
    saved = {"microdolares_comprometidos": committed, "chamadas": 17}
    with terra_budget.checkpoint_for("protocolo-sintetico") as ledger:
        ledger.save(saved)

    def unexpected_request(*_):
        pytest.fail("Uma chamada sem saldo reservado não pode ser enviada.")

    monkeypatch.setenv("ANVISA_TERRA_TEST_SUBMISSION", "protocolo-sintetico")
    if limit is not None:
        monkeypatch.setenv("ANVISA_TERRA_TEST_BUDGET_MICRODOLLARS", limit)
    monkeypatch.setattr(luna, "build_opener", unexpected_request)
    result = _client(monkeypatch, provider="openai").post("/v1/analyze-anvisa-v8", json=_payload(source(2)),
                                                         headers={"X-Internal-Token": "token-sintetico"})
    assert result.status_code == 409 and "ORÇAMENTO PAUSADO" in result.json()["detail"]
    with terra_budget.checkpoint_for("protocolo-sintetico") as ledger:
        assert ledger.load() == saved


def test_terra_rejeita_teto_invalido_antes_de_enviar(monkeypatch, diagnostics_root):
    def unexpected_request(*_):
        pytest.fail("Uma chamada sem teto válido não pode ser enviada.")

    monkeypatch.setenv("ANVISA_TERRA_TEST_SUBMISSION", "protocolo-sintetico")
    monkeypatch.setenv("ANVISA_TERRA_TEST_BUDGET_MICRODOLLARS", "0")
    monkeypatch.setattr(luna, "build_opener", unexpected_request)
    result = _client(monkeypatch, provider="openai").post("/v1/analyze-anvisa-v8", json=_payload(source(2)),
                                                         headers={"X-Internal-Token": "token-sintetico"})
    assert result.status_code == 503 and "teto cumulativo do Terra inválido" in result.json()["detail"]


@pytest.mark.parametrize("has_usage", [True, False])
def test_terra_contabiliza_falha_e_preserva_reserva_sem_uso(monkeypatch, diagnostics_root, has_usage):
    def open_request(request, *, timeout):
        if not has_usage:
            raise URLError(TimeoutError())
        return _mock_responses([], model=terra_budget.MODEL, status="incomplete", service_tier="default",
                               incomplete_details={"reason": "max_output_tokens"},
                               usage={"input_tokens": 280_000, "output_tokens": 48_000})

    monkeypatch.setenv("ANVISA_TERRA_TEST_SUBMISSION", "protocolo-sintetico")
    monkeypatch.setattr(luna, "build_opener", lambda *_: SimpleNamespace(open=open_request))
    result = _client(monkeypatch, provider="openai").post("/v1/analyze-anvisa-v8", json=_payload(source(2)),
                                                         headers={"X-Internal-Token": "token-sintetico"})
    assert result.status_code == 502, result.text
    expected = 1_166_000 if has_usage else 3_283_500
    with terra_budget.checkpoint_for("protocolo-sintetico") as ledger:
        assert ledger.load() == {"microdolares_comprometidos": expected, "chamadas": 1}


def test_luna_agenda_grupos_contiguos_sem_incluir_paginas_de_contexto():
    pages = {n: f"\nTexto da página {n}\n" for n in range(1, 15)}
    targets = [1, 2, 3, 4, 5, 6, 7, 8, 10, 11, 13]
    data, references = luna._input(pages, targets, range(1, 15))
    assert data["grupos_revisao"] == [[1, 2, 3, 4, 5, 6], [7, 8], [10, 11], [13]]
    assert data["paginas_alvo"] == targets
    assert data["paginas_contexto"] == [9, 12, 14]
    assert references["P9-L2"] == (9, 2, "Texto da página 9")


def test_luna_indice_compacto_reconstroi_ocorrencias_e_escopos():
    first = "11111.222222/2026-01"
    second = "33333.444444/2026-02"
    pages = {
        1: f"\nContexto {second}, {first}, {second}\n\nContinuação {first}\n",
        2: f"\nAlvo {first} e {second}\n",
        3: "\nPágina sem identificadores\n",
        4: f"\nFora da janela {first}\n",
    }
    data, references = luna._input(pages, [2, 3], [1, 2, 3])
    body = json.loads(v._json(data))
    expanded = [{"pagina": int(page), "linha": line, "identificadores": identifiers,
                 "alvo": int(page) in body["paginas_alvo"]}
                for page, lines in body["indice_ocorrencias_literais"].items()
                for line, *identifiers in lines]
    assert expanded == [
        {"pagina": 1, "linha": 2, "identificadores": [second, first, second], "alvo": False},
        {"pagina": 1, "linha": 4, "identificadores": [first], "alvo": False},
        {"pagina": 2, "linha": 2, "identificadores": [first, second], "alvo": True},
    ]
    assert body["paginas_contexto"] == [1]
    assert references["P1-L4"] == (1, 4, f"Continuação {first}")
    assert f"[P1-L4] Continuação {first}" in body["markdown_documental"]


def test_luna_informa_limites_textuais_das_paginas_enviadas_preservando_rotulos():
    pages = {
        1: "\n\nInício na linha três\n\nFim na linha cinco\n\n---\n",
        2: "\nLinha única\n\n",
        3: "\n---\n\n",
        4: "\nContexto textual\n\n\n[1] Número literal no Markdown\n",
        5: "Fora da janela\n",
    }
    data, references = luna._input(pages, [2, 3], [1, 2, 3, 4])
    assert data["limites_linhas_por_pagina"] == {"1": [3, 5], "2": [2, 2], "4": [2, 5]}
    assert data["paginas_contexto"] == [1, 4]
    assert "[P1-L3] Início na linha três\n[P1-L5] Fim na linha cinco" in data["markdown_documental"]
    assert "[P4-L2] Contexto textual\n[P4-L5] [1] Número literal no Markdown" in data["markdown_documental"]
    assert re.sub(r"(?m)^\[P[0-9]+-L[0-9]+\] ", "", data["markdown_documental"]) == "".join(
        f"## Página {page}\n" + "".join(f"{line}\n" for line in pages[page].splitlines() if line.strip())
        for page in [1, 2, 3, 4]
    )
    assert references["P1-L3"] == (1, 3, "Início na linha três")
    assert references["P1-L4"] == (1, 4, "")
    assert references["P1-L7"] == (1, 7, "---")
    assert "P5-L1" not in references


@pytest.mark.parametrize(("provider", "large", "completion", "effort", "limit"), [
    ("openai", True, False, "xhigh", 128000),
    ("openai", True, True, "max", 128000),
    ("openai", False, True, "max", 128000),
    ("openai", False, False, "medium", 48000),
    ("openrouter", True, False, "medium", 48000),
    ("openrouter", True, True, "medium", 48000),
])
def test_luna_registra_orcamento_e_metricas_da_chamada(monkeypatch, provider, large, completion, effort, limit):
    model = luna.OPENAI_MODEL if provider == "openai" else luna.MODEL
    calls = []

    def open_request(outbound, *, timeout):
        payload = json.loads(outbound.data)
        calls.append(outbound.full_url)
        assert timeout == 20
        if provider == "openai" and (large or completion):
            assert outbound.full_url == "https://api.openai.com/v1/responses"
            assert outbound.get_header("Accept") == "text/event-stream"
            assert payload == {
                "model": model, "input": messages, "stream": True,
                "reasoning": {"effort": effort}, "store": False, "background": False,
                "max_output_tokens": limit,
                "text": {"format": {"type": "json_schema", "name": "miller_anvisa_v8",
                                     "strict": False, "schema": schema}},
            }
            return _mock_responses([{"type": "output_text", "text": "{"}, {"type": "output_text", "text": "}"}],
                                   usage={"input_tokens": 123, "output_tokens": 456, "total_tokens": 579,
                                          "output_tokens_details": {"reasoning_tokens": 321}})
        assert outbound.full_url == (luna.OPENAI_URL if provider == "openai" else v.URL)
        assert payload["max_completion_tokens"] == limit
        assert payload["response_format"] == {
            "type": "json_schema",
            "json_schema": {"name": "miller_anvisa_v8", "strict": False, "schema": schema},
        }
        assert payload["messages"] == messages
        actual_effort = payload["reasoning_effort"] if provider == "openai" else payload["reasoning"]["effort"]
        assert actual_effort == effort
        return io.BytesIO(json.dumps({
            "model": model,
            "choices": [{"finish_reason": "stop", "message": {"content": "{}"}}],
            "usage": {"prompt_tokens": 123, "completion_tokens": 456,
                      "completion_tokens_details": {"reasoning_tokens": 321}},
        }).encode())

    monkeypatch.setattr(luna, "build_opener", lambda *_: SimpleNamespace(open=open_request))
    messages = [{"role": "user", "content": "a" * (luna.DENSE_REQUEST_BYTES if large else 1)}]
    schema = {"properties": {"complementos" if completion else "registros": {}}}
    result = luna._request(messages, "sintetica", 20, provider=provider, schema=schema)
    assert len(calls) == 1
    assert result == {}
    assert result.metrics["esforco"] == effort
    assert result.metrics["limite_saida"] == limit
    assert result.metrics["prompt_tokens"] == 123
    assert result.metrics["completion_tokens"] == 456
    assert result.metrics["reasoning_tokens"] == 321


@pytest.mark.parametrize(("case", "error", "message"), [
    ("recusa", v.AnvisaError, "incompleta ou interrompida"),
    ("limite_saida", v.AnvisaOutputLimit, "limite de saída"),
    ("filtro", v.AnvisaError, "incompleta ou interrompida"),
    ("sem_texto", v.AnvisaError, "JSON esperado"),
    ("modelo_errado", v.AnvisaError, "não confirmou o modelo"),
    ("eof", v.AnvisaError, "falha de conexão ou tempo limite"),
    ("terminal_sem_fim_de_evento", v.AnvisaError, "falha de conexão ou tempo limite"),
    ("evento_erro", v.AnvisaError, "incompleta ou interrompida"),
    ("evento_grande", v.AnvisaError, "resposta HTTP do modelo inválida"),
])
def test_luna_rejeita_resposta_final_invalida_sem_fallback(monkeypatch, case, error, message):
    calls = []

    def open_request(outbound, *, timeout):
        calls.append((outbound.full_url, timeout))
        assert outbound.full_url == "https://api.openai.com/v1/responses"
        if case == "recusa":
            return _mock_responses([{"type": "refusal", "refusal": "Recusa sintética."}])
        if case in {"limite_saida", "filtro"}:
            reason = "max_output_tokens" if case == "limite_saida" else "content_filter"
            return _mock_responses([], status="incomplete", incomplete_details={"reason": reason})
        if case == "sem_texto":
            return _mock_responses([])
        if case == "eof":
            return io.BytesIO(_sse_event("response.output_text.delta", delta="{}"))
        if case == "terminal_sem_fim_de_evento":
            return io.BytesIO(_mock_responses([{"type": "output_text", "text": "{}"}]).getvalue()[:-2])
        if case == "evento_erro":
            return io.BytesIO(_sse_event("error", message="Detalhe interno sintético."))
        if case == "evento_grande":
            return io.BytesIO(b"data: " + b"x" * (8 * 1024 * 1024))
        return _mock_responses([{"type": "output_text", "text": "{}"}], model="modelo-sintetico-diferente")

    monkeypatch.setattr(luna, "build_opener", lambda *_: SimpleNamespace(open=open_request))
    with pytest.raises(error, match=message):
        luna._request([{"role": "user", "content": "análise sintética"}], "sintetica", None,
                      provider="openai", schema={"properties": {"complementos": {}}})
    assert calls == [("https://api.openai.com/v1/responses", 900)]


@pytest.mark.parametrize("stage", ["abertura", "leitura"])
def test_luna_streaming_respeita_saldo_e_diferencia_timeout_antes_e_depois_dos_cabecalhos(monkeypatch, stage):
    calls = []

    class DelayedRead(io.BytesIO):
        def readline(self, *args):
            raise TimeoutError(errno.ETIMEDOUT, "Detalhe interno sintético.")

    def open_request(outbound, *, timeout):
        calls.append((outbound.full_url, timeout))
        if stage == "abertura":
            raise TimeoutError(errno.ETIMEDOUT, "Detalhe interno sintético.")
        return DelayedRead()

    monkeypatch.setattr(luna, "build_opener", lambda *_: SimpleNamespace(open=open_request))
    with pytest.raises(luna._TransportError) as caught:
        luna._request([{"role": "user", "content": "análise sintética"}], "sintetica", 720,
                      provider="openai", schema={"properties": {"complementos": {}}})
    assert calls == [("https://api.openai.com/v1/responses", 720)]
    assert caught.value.diagnostic == {"motivo": "timeout", "etapa": stage, "codigo": "ETIMEDOUT"}


def test_luna_progresso_do_stream_nao_estende_prazo_total(monkeypatch):
    now = 0
    calls = []

    class LateCompletion(io.BytesIO):
        def readline(self, *args):
            nonlocal now
            line = super().readline(*args)
            if line.startswith(b"event: response.completed"):
                now = 21
            return line

    def open_request(outbound, *, timeout):
        calls.append((outbound.full_url, timeout))
        result = _mock_responses([{"type": "output_text", "text": "{}"}])
        return LateCompletion(result.getvalue())

    monkeypatch.setattr(luna, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(luna, "build_opener", lambda *_: SimpleNamespace(open=open_request))
    with pytest.raises(luna._TransportError) as caught:
        luna._request([{"role": "user", "content": "análise sintética"}], "sintetica", 20,
                      provider="openai", schema={"properties": {"complementos": {}}})
    assert calls == [("https://api.openai.com/v1/responses", 20)]
    assert caught.value.diagnostic == {"motivo": "timeout", "etapa": "leitura"}


def test_luna_exige_inventario_mesmo_quando_api_retorna_json_sem_ele(monkeypatch, diagnostics_root):
    calls = []

    def open_request(outbound, *, timeout):
        payload = json.loads(outbound.data)
        calls.append(payload)
        result = response([1, 2], [full_record(1)])
        result.pop("reconciliacao_anexos")
        return io.BytesIO(json.dumps({"model": luna.OPENAI_MODEL, "choices": [{
            "finish_reason": "stop", "message": {"content": json.dumps(result)},
        }]}).encode())

    monkeypatch.setattr(luna, "build_opener", lambda *_: SimpleNamespace(open=open_request))
    result = _client(monkeypatch, provider="openai").post(
        "/v1/analyze-anvisa-v8", json=_payload(source(4)), headers={"X-Internal-Token": "token-sintetico"},
    )
    assert result.status_code == 422
    assert "report_pdf_base64" not in result.json()
    payload, = calls
    response_schema = payload["response_format"]["json_schema"]
    assert response_schema["strict"] is False
    assert "reconciliacao_anexos" in response_schema["schema"]["required"]
    record_schema, _ = response_schema["schema"]["properties"]["registros"]["items"]["anyOf"]
    assert record_schema["additionalProperties"] is True
    assert record_schema["properties"]["campos_adicionais"]["anyOf"][0] == {"type": "object"}
    path, = diagnostics_root.rglob("ANV8D-*.json")
    fault = json.loads(path.read_text())["falha"]
    assert (fault["motivo"], fault["campo"]) == ("lista_obrigatoria", "/reconciliacao_anexos")


@pytest.mark.parametrize(("outer_part", "two_parts", "accepted"), [
    (2, False, True), (1, False, False), (None, False, False), (True, False, False), (2, True, False),
])
def test_luna_recupera_metadado_de_parte_so_quando_complemento_e_inequivoco(
    monkeypatch, diagnostics_root, outer_part, two_parts, accepted,
):
    calls = []

    def request(messages, *_, **_options):
        data = json.loads(messages[-1]["content"])
        targets = data.get("paginas_alvo")
        calls.append(targets)
        if targets is not None:
            if targets == [2] or two_parts:
                return {"contexto_necessario": targets}
            return response(targets)
        assert [work["parte"] for work in data["pendencias"]] == ([1, 2] if two_parts else [2])
        result = {"complementos": [response([2])], "sintese": []}
        if outer_part is not None:
            result["parte"] = outer_part
        return result

    monkeypatch.setattr(luna, "_request", request)
    result = _client(monkeypatch, provider="openai").post(
        "/v1/analyze-anvisa-v8", json=_payload(source(2)), headers={"X-Internal-Token": "token-sintetico"},
    )
    assert calls == [[1], [2], None]
    if accepted:
        assert result.status_code == 200, result.text
        assert PdfReader(io.BytesIO(base64.b64decode(result.json()["report_pdf_base64"]))).pages
    else:
        assert result.status_code == 422, result.text
        assert "report_pdf_base64" not in result.json()
        path, = diagnostics_root.rglob("ANV8D-*.json")
        assert json.loads(path.read_text())["falha"]["motivo"] == "complementos_invalidos"


@pytest.mark.parametrize("case", ["valido", "campo_desconhecido", "campo_encadeado", "campo_com_sobrescrita",
                                 "campo_proibido", "expansao_excessiva", "entre_partes", "metadado_sem_uso",
                                 "metadado_usado", "metadado_encadeado", "metadado_escalar", "metadado_complemento",
                                 "metadado_escalar_usado", "campo_canonico_escalar", "metadado_escalar_complemento"])
def test_luna_expande_campos_iguais_da_propria_resposta_sem_perder_fatos(monkeypatch, diagnostics_root, case):
    calls = []
    approved = []
    extra_key = "nota_da_resposta"
    extra_value = {"observacao": "Texto sintético fora das fichas."}
    scalar_metadata = {extra_key: "Texto sintético fora das fichas.", "Limite": "Estado da faixa.",
                       "Observacao": None, "Resultado": False, "Contagem": 2}

    def compact(targets):
        page = targets[0]
        expected = [full_record(page, suffix) for suffix in ("A", "B")]
        for record in expected:
            record["ato"] = expected[0]["ato"]
            record["ressalvas"] = [{"pagina": page, "trecho_literal": f"Evento A{page}\nEvento B{page}"}]
        approved.extend(expected)
        marker = {"trecho_ref": {"inicio": f"P{page}-L2", "fim": f"P{page}-L3"}}
        pool = {"C1": dict(expected[0]["ato"], evidencias=[{"trecho_ref": {"inicio": f"P{page}-L2"}}]),
                "C2": [marker]}
        packed = [dict(record, ato={"$campo": "C1"}, ressalvas={"$campo": "C2"}) for record in expected]
        return dict(response(targets, packed), campos_compartilhados=pool)

    def request(messages, *_, **options):
        data = json.loads(messages[-1]["content"])
        targets = data.get("paginas_alvo")
        calls.append(targets)
        if targets == [3, 4]:
            return {"contexto_necessario": targets}
        if targets is None:
            assert data["partes"][0]["registros"] == approved
            assert "campos_compartilhados" not in data["partes"][0]
            supplement = compact([3, 4])
            if case == "entre_partes":
                supplement.pop("campos_compartilhados")
            if case == "metadado_complemento":
                supplement["campos_compartilhados"][extra_key] = extra_value
            if case == "metadado_escalar_complemento":
                supplement["campos_compartilhados"].update(scalar_metadata)
            return {"complementos": [dict(supplement, parte=2)],
                    "sintese": [{"texto": "Duas unidades conferidas.", "ids_eventos": [r["id"] for r in approved]}]}

        schema = options["schema"]
        assert "campos_compartilhados" in schema["properties"] and "campos_compartilhados" not in schema["required"]
        result = compact(targets)
        if case == "campo_desconhecido":
            result["registros"][0]["ato"] = {"$campo": "C99"}
        if case == "campo_encadeado":
            result["campos_compartilhados"]["C1"] = {"$campo": "C2"}
        if case == "campo_com_sobrescrita":
            result["registros"][0]["ato"] = {"$campo": "C1", "valor": "Outro valor."}
        if case == "campo_proibido":
            result["registros"][0]["categoria"] = {"$campo": "C1"}
        if case in {"metadado_sem_uso", "metadado_usado"}:
            result["campos_compartilhados"][extra_key] = extra_value
        if case == "metadado_usado":
            result["registros"][0]["ato"] = {"$campo": extra_key}
        if case == "metadado_encadeado":
            result["campos_compartilhados"][extra_key] = {"outro": {"$campo": "C1"}}
        if case == "metadado_escalar":
            result["campos_compartilhados"].update(scalar_metadata)
        if case == "metadado_escalar_usado":
            result["campos_compartilhados"]["Limite"] = scalar_metadata["Limite"]
            result["registros"][0]["ato"] = {"$campo": "Limite"}
        if case == "campo_canonico_escalar":
            result["campos_compartilhados"]["C3"] = scalar_metadata[extra_key]
        return result

    if case == "expansao_excessiva":
        monkeypatch.setattr(transport, "MAX_EXPANDED_BYTES", 1000)
    monkeypatch.setattr(luna, "_request", request)
    result = _client(monkeypatch).post("/v1/analyze-anvisa-v8", json=_payload(source(4)),
                                      headers={"X-Internal-Token": "token-sintetico"})
    successful_cases = {"valido", "metadado_sem_uso", "metadado_escalar"}
    three_calls = successful_cases | {"entre_partes", "metadado_complemento", "metadado_escalar_complemento"}
    assert calls == ([[1, 2], [3, 4], None] if case in three_calls else [[1, 2]])
    if case in successful_cases:
        assert result.status_code == 200, result.text
        with ZipFile(io.BytesIO(base64.b64decode(result.json()["bundle_base64"]))) as bundle:
            assert [json.loads(line) for line in bundle.read("dados_anvisa_v8.jsonl").splitlines()] == approved
            assert PdfReader(io.BytesIO(bundle.read("relatorio_anvisa_v8.pdf"))).pages
        if case in {"metadado_sem_uso", "metadado_escalar"}:
            path, = diagnostics_root.rglob("ANV8D-*.json")
            raw = path.read_text()
            assert extra_key not in raw and extra_value["observacao"] not in raw
            assert all(key not in raw for key in scalar_metadata)
            diagnostic = json.loads(raw)
            ignored = len(scalar_metadata) if case == "metadado_escalar" else 1
            assert diagnostic["campos_compartilhados_ignorados"] == {"motivo": "id_nao_canonico_sem_uso", "quantidade": ignored}
            assert "resposta_rejeitada" not in diagnostic
    else:
        assert result.status_code == 422
        assert "report_pdf_base64" not in result.json()
        path, = diagnostics_root.rglob("ANV8D-*.json")
        invalid_pool = {"campo_encadeado", "metadado_usado", "metadado_encadeado", "metadado_complemento",
                        "metadado_escalar_usado", "campo_canonico_escalar", "metadado_escalar_complemento"}
        expected = "campo_compartilhado_invalido" if case in invalid_pool else "referencia_campo_invalida"
        if case == "expansao_excessiva":
            expected = "expansao_excessiva"
        assert json.loads(path.read_text())["falha"]["motivo"] == expected


@pytest.mark.parametrize(("case", "reason"), [
    ("id_zero_e_peticao", None),
    ("id_zero_encadeado", "campo_compartilhado_invalido"),
    ("peticao_valor_incompleto", "referencia_campo_invalida"),
    ("peticao_campo_proibido", "referencia_campo_invalida"),
    ("peticao_objeto_em_vez_de_lista", "referencia_campo_invalida"),
    ("id_zero_complemento", "campo_compartilhado_invalido"),
    ("peticao_complemento", None),
    ("peticao_campo_proibido_complemento", "referencia_campo_invalida"),
    ("alias_alfanumerico", None),
    ("alias_alfanumerico_complemento", "campo_compartilhado_invalido"),
    ("alias_longo", "campo_compartilhado_invalido"),
    ("alias_grafia_diferente", "referencia_campo_invalida"),
    ("alias_campo_aninhado_proibido", "referencia_campo_invalida"),
    ("alias_campo_adicional_proibido", "referencia_campo_invalida"),
    ("alias_trecho_nao_literal", "trecho_nao_localizado"),
])
def test_luna_expande_campos_compartilhados_conforme_a_etapa(monkeypatch, diagnostics_root, case, reason):
    calls = []
    expanded = []

    def compact(targets):
        record = full_record(targets[0], "A")
        field = record["ato"]
        if case.startswith("alias_"):
            alias = "A" * 33 if case == "alias_longo" else "CampoTexto2"
            used_alias = alias.lower() if case == "alias_grafia_diferente" else alias
            entity_field = "evidencias" if case == "alias_campo_aninhado_proibido" else "cnpj"
            additional_field = "evidencias" if case == "alias_campo_adicional_proibido" else "valor_anterior"
            expanded.append(dict(record, entidades=[{entity_field: field, "nome": field, "autorizacao_especial": field}],
                                 apresentacoes=[{"registro": field}], campos_adicionais={additional_field: field}))
            record["relacoes"] = {"$campo": "ListaVazia"}
            record["entidades"] = [{entity_field: {"$campo": used_alias}, "nome": {"$campo": used_alias},
                                     "autorizacao_especial": {"$campo": used_alias}}]
            record["apresentacoes"] = [{"registro": {"$campo": used_alias}}]
            record["campos_adicionais"] = {additional_field: {"$campo": used_alias}}
            if case == "alias_trecho_nao_literal":
                field = dict(field, evidencias=[{"pagina": targets[0], "trecho_literal": "Texto fora da fonte."}])
            return dict(response(targets, [record]), campos_compartilhados={alias: field, "ListaVazia": []})
        expanded.append(dict(record, peticoes=[{"assunto": field, "motivo": field}]))
        pool = {"C1": field}
        if case in {"id_zero_e_peticao", "id_zero_complemento", "id_zero_encadeado"}:
            pool["C0"] = [] if case != "id_zero_encadeado" else {"$campo": "C1"}
            record["apresentacoes"] = {"$campo": "C0"}
        if case != "id_zero_complemento":
            petition = {"assunto": {"$campo": "C1"}, "motivo": {"$campo": "C1"}}
            record["peticoes"] = {"0": petition} if case == "peticao_objeto_em_vez_de_lista" else [petition]
            if case in {"peticao_campo_proibido", "peticao_campo_proibido_complemento"}:
                petition["evidencias"] = {"$campo": "C1"}
            if case == "peticao_valor_incompleto":
                pool["C1"] = {"estado": "nao_localizado", "valor": None}
        return dict(response(targets, [record]), campos_compartilhados=pool)

    def request(messages, *_, **options):
        data = json.loads(messages[-1]["content"])
        targets = data.get("paginas_alvo")
        calls.append(targets)
        if targets == [1, 2]:
            return response(targets) if case.endswith("_complemento") else compact(targets)
        if targets == [3, 4]:
            return {"contexto_necessario": targets} if case.endswith("_complemento") else response(targets)
        if case.endswith("_complemento"):
            supplement = dict(compact([3, 4]), parte=2)
            return {"complementos": [supplement],
                    "sintese": [{"texto": "Petição conferida.", "ids_eventos": [expanded[0]["id"]]}]}
        assert data["partes"][0]["registros"] == expanded
        return {"sintese": [{"texto": "Petição conferida.", "ids_eventos": [expanded[0]["id"]]}]}

    monkeypatch.setattr(luna, "_request", request)
    result = _client(monkeypatch).post("/v1/analyze-anvisa-v8", json=_payload(source(4)),
                                      headers={"X-Internal-Token": "token-sintetico"})
    assert calls == ([[1, 2], [3, 4], None] if reason is None or case.endswith("_complemento") else [[1, 2]])
    if reason is None:
        assert result.status_code == 200, result.text
        assert base64.b64decode(result.json()["report_pdf_base64"]).startswith(b"%PDF-")
        with ZipFile(io.BytesIO(base64.b64decode(result.json()["bundle_base64"]))) as bundle:
            assert [json.loads(line) for line in bundle.read("dados_anvisa_v8.jsonl").splitlines()] == expanded
    else:
        assert result.status_code == 422, result.text
        path, = diagnostics_root.rglob("ANV8D-*.json")
        assert json.loads(path.read_text())["falha"]["motivo"] == reason


@pytest.mark.parametrize(("failed_call", "reason", "stage", "phase", "error_code", "expected_timeout"), [
    (1, "conexao", "abertura", "analise_parcial", "ECONNREFUSED", 360),
    (3, "timeout", "leitura", "consolidacao", "ETIMEDOUT", 900),
    (3, "http_incompleto", "leitura", "consolidacao", None, 900),
    (3, "evento_erro", "leitura", "consolidacao", None, 900),
    (3, "limite_saida", "leitura", "consolidacao", None, 900),
])
def test_luna_registra_diagnostico_privado_de_transporte_sem_repetir_chamada(
    monkeypatch, diagnostics_root, failed_call, reason, stage, phase, error_code, expected_timeout,
):
    calls = []
    secret = "chave-openai-sintetica"

    class DelayedRead(io.BytesIO):
        def readline(self, *args):
            raise TimeoutError(errno.ETIMEDOUT, secret)

    def open_request(outbound, *, timeout):
        payload = json.loads(outbound.data)
        key = "input" if outbound.full_url == "https://api.openai.com/v1/responses" else "messages"
        data = json.loads(payload[key][-1]["content"])
        calls.append((data.get("paginas_alvo"), timeout))
        if len(calls) == failed_call:
            if stage == "abertura":
                raise URLError(ConnectionRefusedError(errno.ECONNREFUSED, secret))
            if reason == "http_incompleto":
                return io.BytesIO(_sse_event("response.output_text.delta", delta=secret))
            if reason == "evento_erro":
                return io.BytesIO(_sse_event("error", message=secret))
            if reason == "limite_saida":
                return _mock_responses([], status="incomplete", incomplete_details={"reason": "max_output_tokens"})
            return DelayedRead()
        pages = data["paginas_alvo"]
        result = response(pages) if pages == [1] else {"contexto_necessario": [2]}
        return io.BytesIO(json.dumps({"model": luna.OPENAI_MODEL, "choices": [{
            "finish_reason": "stop", "message": {"content": json.dumps(result)},
        }]}).encode())

    monkeypatch.setattr(luna, "build_opener", lambda *_: SimpleNamespace(open=open_request))
    monkeypatch.setenv("OPENROUTER_TIMEOUT_SECONDS", "0")
    result = _client(monkeypatch, provider="openai").post(
        "/v1/analyze-anvisa-v8", json=_payload(source(2)), headers={"X-Internal-Token": "token-sintetico"},
    )
    assert result.status_code == 502
    assert len(calls) == failed_call
    assert calls[-1][1] == expected_timeout
    path, = diagnostics_root.rglob("ANV8D-*.json")
    raw = path.read_text()
    assert secret not in raw and secret not in result.text
    assert "Evento" not in raw
    document = json.loads(raw)
    assert document["diagnostic_id"] in result.json()["detail"]
    expected = {"motivo": reason, "etapa": stage}
    if error_code is not None:
        expected["codigo"] = error_code
    assert document["falha"] == expected
    assert document["chamada"]["fase"] == phase
    assert document["chamada"]["numero"] == failed_call
    assert document["chamada"]["respostas_anteriores"] == failed_call - 1
    assert document["chamada"]["timeout_segundos"] == expected_timeout
    assert len(document["metricas_chamadas"]) == failed_call - 1
    assert "metricas_resposta_incompleta" not in document


@pytest.mark.parametrize("case", ["contagens_validas", "campos_invalidos", "modelo_incorreto"])
def test_luna_separa_metricas_do_terminal_truncado_da_primeira_analise(monkeypatch, diagnostics_root, case):
    calls = []
    private_text = "trecho-sintetico-que-nao-pode-entrar-no-diagnostico"
    usage = {"input_tokens": 540_000, "output_tokens": 128_000, "total_tokens": 668_000,
             "output_tokens_details": {"reasoning_tokens": 36_000, "raw": private_text},
             "metadata": private_text}
    expected = {"prompt_tokens": 540_000, "completion_tokens": 128_000, "total_tokens": 668_000,
                "reasoning_tokens": 36_000}
    if case == "campos_invalidos":
        usage.update(input_tokens=True, total_tokens=-1, output_tokens_details={"reasoning_tokens": "36000"})
        expected = {"completion_tokens": 128_000}
    text = source(2).replace("Evento A1\n", f"Evento A1\n{private_text}\n" + "x" * luna.DENSE_REQUEST_BYTES + "\n")

    def open_request(outbound, *, timeout):
        payload = json.loads(outbound.data)
        calls.append((outbound.full_url, payload["max_output_tokens"], payload["reasoning"]["effort"]))
        return _mock_responses(
            [{"type": "output_text", "text": json.dumps({"parcial": private_text})}],
            model="modelo-sintetico-diferente" if case == "modelo_incorreto" else luna.OPENAI_MODEL,
            status="incomplete", incomplete_details={"reason": "max_output_tokens"}, usage=usage,
        )

    monkeypatch.setattr(luna, "build_opener", lambda *_: SimpleNamespace(open=open_request))
    result = _client(monkeypatch, provider="openai").post(
        "/v1/analyze-anvisa-v8", json=_payload(text), headers={"X-Internal-Token": "token-sintetico"},
    )
    assert result.status_code == 502
    assert "report_pdf_base64" not in result.json()
    assert calls == [(luna.OPENAI_RESPONSES_URL, 128000, "xhigh")]
    path, = diagnostics_root.rglob("ANV8D-*.json")
    raw = path.read_text()
    assert private_text not in raw and private_text not in result.text
    diagnostic = json.loads(raw)
    assert diagnostic["falha"]["motivo"] == "limite_saida"
    assert diagnostic["chamada"]["numero"] == 1 and diagnostic["chamada"]["respostas_anteriores"] == 0
    assert diagnostic["metricas_chamadas"] == []
    if case == "modelo_incorreto":
        assert "metricas_resposta_incompleta" not in diagnostic
    else:
        assert diagnostic["metricas_resposta_incompleta"] == expected


def test_luna_limita_chamadas_densas_e_complemento_ao_prazo_total(monkeypatch):
    calls = []
    elapsed = iter([200, 500, 650])
    now = 0
    extra = "Linha sintética de tamanho conhecido. " * 17_000
    text = source(2).replace("Evento A1\n", f"Evento A1\n{extra}\n").replace("Evento A2\n", f"Evento A2\n{extra}\n")

    def open_request(outbound, *, timeout):
        nonlocal now
        payload = json.loads(outbound.data)
        responses = outbound.full_url == "https://api.openai.com/v1/responses"
        key = "input" if responses else "messages"
        data = json.loads(payload[key][-1]["content"])
        pages = data.get("paginas_alvo")
        effort = payload["reasoning"]["effort"] if responses else payload["reasoning_effort"]
        calls.append((pages, timeout, outbound.full_url, effort))
        now = next(elapsed)
        if pages == [1]:
            result = response(pages)
        elif pages == [2]:
            result = {"contexto_necessario": [2]}
        else:
            response_schema = payload["text"]["format"]["schema"]
            assert set(response_schema["required"]) == {"sintese", "complementos"}
            supplement = response_schema["properties"]["complementos"]["items"]
            assert "reconciliacao_anexos" in supplement["required"]
            assert supplement["properties"]["parte"]["enum"] == [2]
            result = {"sintese": [], "complementos": [dict(response([2]), parte=2)]}
        return _mock_responses([{"type": "output_text", "text": json.dumps(result)}])

    monkeypatch.setattr(luna, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(luna, "build_opener", lambda *_: SimpleNamespace(open=open_request))
    monkeypatch.setenv("OPENROUTER_TIMEOUT_SECONDS", "700")
    result = _client(monkeypatch, provider="openai").post(
        "/v1/analyze-anvisa-v8", json=_payload(text), headers={"X-Internal-Token": "token-sintetico"},
    )
    assert result.status_code == 200, result.text
    assert calls == [([1], 700, luna.OPENAI_RESPONSES_URL, "xhigh"),
                     ([2], 500, luna.OPENAI_RESPONSES_URL, "xhigh"),
                     (None, 200, luna.OPENAI_RESPONSES_URL, "max")]
    assert result.json()["report_context"]["analysis_checkpoint"]["chamadas"] == 3


def test_luna_reduz_evidencia_longa_na_sintese_e_preserva_literal_no_pacote(monkeypatch):
    quote = "Trecho sintético para conferir a fonte. " * 8
    text = source(2).replace("Evento C1\n", f"Evento C1\n{quote}\n")
    evidence = {"pagina": 1, "trecho_literal": quote}
    calls = []

    def request(messages, *_, **_options):
        data = json.loads(messages[-1]["content"])
        calls.append(data.get("paginas_alvo"))
        if "partes" in data:
            part = data["partes"][0]
            record = part["registros"][0]
            assert record["ato"]["evidencias"] == [{"pagina": 1, "trecho_literal": "Evento A1"}]
            assert record["ressalvas"] == [{
                "pagina": 1, "trecho_validado_sha256": hashlib.sha256(quote.encode()).hexdigest(),
            }]
            assert part["reconciliacao_anexos"][0]["limites"]["fim"] == evidence
            return {"sintese": [{"texto": "Ficha validada.", "ids_eventos": ["ANV8-P1-A"]}]}
        if data["paginas_alvo"] == [2]:
            return response([2])
        record = full_record(1)
        record["ressalvas"] = [evidence]
        result = response([1], [record])
        result["reconciliacao_anexos"][0]["limites"]["fim"] = "P1-L5"
        return result

    monkeypatch.setattr(luna, "_request", request)
    result = _client(monkeypatch, provider="openai").post(
        "/v1/analyze-anvisa-v8", json=_payload(text), headers={"X-Internal-Token": "token-sintetico"},
    )
    assert result.status_code == 200, result.text
    assert calls == [[1], [2], None]
    with ZipFile(io.BytesIO(base64.b64decode(result.json()["bundle_base64"]))) as bundle:
        record = json.loads(bundle.read("dados_anvisa_v8.jsonl"))
        assert record["ressalvas"] == [evidence]
        coverage = json.loads(bundle.read("cobertura_anvisa_v8.json"))
        assert coverage["reconciliacao_anexos"][0]["limites"]["fim"] == evidence
        assert PdfReader(io.BytesIO(bundle.read("relatorio_anvisa_v8.pdf"))).pages


@pytest.mark.parametrize(("model", "provider"), [(None, "openrouter"), ("", "openrouter"), (luna.MODEL, "openai")])
def test_luna_analisa_em_ordem_e_renderiza_sintese_com_evidencias_de_fronteira(monkeypatch, model, provider):
    text = source(8).replace("Evento A4", "Evento A4, processo 25351.004110/2026-19")
    text = text.replace("Evento B5\nEvento C5", "Evento B5\nEvento C5\nEvento B5\nEvento C5")
    calls = []
    approved_records = []
    synthesis_text = "Os dois recortes registram eventos distintos."
    expected_model = luna.OPENAI_MODEL if provider == "openai" else luna.MODEL

    def request(outbound, *, timeout):
        payload = json.loads(outbound.data)
        assert payload["model"] == expected_model
        assert 0 < timeout <= 360
        if provider == "openai":
            assert outbound.full_url == "https://api.openai.com/v1/chat/completions"
            assert outbound.get_header("Authorization") == "Bearer chave-openai-sintetica"
            assert payload["store"] is False and payload["reasoning_effort"] == "medium"
            assert {"provider", "plugins", "reasoning"}.isdisjoint(payload)
        else:
            assert outbound.full_url == v.URL
            assert outbound.get_header("Authorization") == "Bearer chave-sintetica"
            assert payload["provider"]["allow_fallbacks"] is False and payload["provider"]["data_collection"] == "deny"
        data = json.loads(payload["messages"][-1]["content"])
        if "partes" in data:
            calls.append("síntese")
            assert list(data) == ["partes"]
            assert [part["registros"][0] for part in data["partes"]] == approved_records
            for part, record in zip(data["partes"], approved_records):
                inventory = part["reconciliacao_anexos"][0]
                start, end = inventory["paginas"][0], inventory["paginas"][-1]
                start_text = f"Evento A{start}"
                end_text = f"Evento C{end}"
                assert inventory["limites"] == {
                    "inicio": {"pagina": start, "trecho_literal": start_text},
                    "fim": {"pagina": end, "trecho_literal": end_text},
                }
                unit = inventory["unidades_fonte"][0]
                assert unit["evidencias"] == record["ressalvas"]
            result = {"sintese": [{"texto": synthesis_text, "ids_eventos": [entry["id"] for entry in approved_records]}]}
        else:
            targets = data["paginas_alvo"]
            calls.append(targets)
            start = targets[-1] if targets[0] == 1 else targets[0]
            other = 5 if start == 4 else 4
            assert f"## Página {other}\n[P{other}-L2] Evento A{other}" in data["markdown_documental"]
            assert data["indice_ocorrencias_literais"]["4"] == [[2, "25351.004110/2026-19"]]
            assert (4 in data["paginas_alvo"]) == (start == 4)
            record = full_record(start)
            record["paginas_origem"] = [4, 5]
            record["ressalvas"] = [{"pagina": other, "trecho_literal": f"Evento B{other}\nEvento C{other}"}]
            approved_records.append(record)
            evidence = {"pagina": other, "trecho_literal": f"Evento B{other}\tEvento C{other}"}
            result = response(targets, [{**record, "ressalvas": [evidence]}])
            result["reconciliacao_anexos"][0]["unidades_fonte"][0]["evidencias"] = [evidence]
        return io.BytesIO(json.dumps({"model": expected_model, "choices": [
            {"finish_reason": "stop", "message": {"content": json.dumps(result)}}]}).encode())

    monkeypatch.setattr(luna, "build_opener", lambda *_: SimpleNamespace(open=request))
    result = _client(monkeypatch, model, provider).post("/v1/analyze-anvisa-v8", json=_payload(text),
                                      headers={"X-Internal-Token": "token-sintetico"})
    assert result.status_code == 200, result.text
    output = result.json()
    assert calls == [[1, 2, 3, 4], [5, 6, 7, 8], "síntese"]
    assert output["report_context"]["model"] == expected_model
    assert output["report_context"]["provider"] == provider
    assert output["report_context"]["pdf"]["fichas_no_pdf"] == 2
    assert output["report_context"]["analysis_checkpoint"]["chamadas"] == 3
    assert output["report_context"]["references_confirmed"] > 0
    assert synthesis_text in output["report_markdown"]
    pdf = PdfReader(io.BytesIO(base64.b64decode(output["report_pdf_base64"])))
    assert synthesis_text in " ".join(" ".join(page.extract_text().split()) for page in pdf.pages)


@pytest.mark.parametrize("invalid_part", [1, 2])
def test_luna_interrompe_na_primeira_parte_invalida(monkeypatch, invalid_part):
    calls = []

    def request(messages, *_, **_options):
        targets = json.loads(messages[-1]["content"])["paginas_alvo"]
        calls.append(targets)
        record = full_record(targets[0])
        if len(calls) == invalid_part:
            record.pop("justificativa_destino")
        return response(targets, [record])

    monkeypatch.setattr(luna, "_request", request)
    result = _client(monkeypatch, luna.MODEL).post("/v1/analyze-anvisa-v8", json=_payload(source(8)),
                                      headers={"X-Internal-Token": "token-sintetico"})
    assert result.status_code == 422
    assert "ANV8D-" in result.json()["detail"]
    assert len(calls) == invalid_part


@pytest.mark.parametrize(("quote", "whitespace_match"), [
    ("Item\tItem", True),
    ("Evento A1, Evento B1", False),
    ("Evento A2 Evento B2", False),
])
def test_luna_preserva_diagnostico_quando_citacao_nao_pode_ser_recuperada(
    monkeypatch, diagnostics_root, quote, whitespace_match
):
    text = source(4).replace("Evento C1", "Evento C1\nItem\nItem Item")
    calls = []
    evidence = [{"pagina": 1, "trecho_literal": "Evento A1 Evento B1"},
                {"pagina": 1, "trecho_literal": quote}]

    def request(messages, *_, **_options):
        targets = json.loads(messages[-1]["content"])["paginas_alvo"]
        calls.append(targets)
        result = response(targets)
        result["reconciliacao_anexos"][0]["unidades_fonte"][0]["evidencias"] = evidence
        return result

    monkeypatch.setattr(luna, "_request", request)
    result = _client(monkeypatch).post("/v1/analyze-anvisa-v8", json=_payload(text),
                                     headers={"X-Internal-Token": "token-sintetico"})
    assert result.status_code == 422
    assert calls == [[1, 2]]
    path, = diagnostics_root.rglob("ANV8D-*.json")
    diagnostic = json.loads(path.read_text())
    unit = diagnostic["resposta_rejeitada"]["reconciliacao_anexos"][0]["unidades_fonte"][0]
    assert unit["evidencias"] == evidence
    assert unit["evidencias"][0]["trecho_literal"] == "Evento A1 Evento B1"
    assert diagnostic["falha"]["motivo"] == "trecho_nao_localizado"
    assert diagnostic["falha"]["trecho_rejeitado"] == quote
    assert diagnostic["falha"]["coincide_apenas_normalizando_espacos"] is whitespace_match


@pytest.mark.parametrize(("limits", "reason"), [
    ({"inicio": "P1-L2", "fim": "P4-L4"}, "referencia_limite_fora_do_bloco"),
    ({"inicio": "P1-L2", "fim": "P6-L4"}, "referencia_limite_invalida"),
    ({"inicio": "P1-L2", "fim": "P1-L5"}, "referencia_limite_invalida"),
    ({"inicio": "P1-L2", "fim": {"pagina": 1, "trecho_literal": "Evento A1"}}, "referencia_limite_invalida"),
    ({"inicio": "P1-L4", "fim": "P1-L2"}, "ordem_limites_invalida"),
])
def test_luna_rejeita_limites_sem_referencia_valida(monkeypatch, diagnostics_root, limits, reason):
    calls = []

    def request(messages, *_, **_options):
        targets = json.loads(messages[-1]["content"])["paginas_alvo"]
        calls.append(targets)
        result = response(targets)
        result["reconciliacao_anexos"][0]["limites"] = limits
        return result

    monkeypatch.setattr(luna, "_request", request)
    result = _client(monkeypatch).post("/v1/analyze-anvisa-v8", json=_payload(source(6)),
                                     headers={"X-Internal-Token": "token-sintetico"})
    assert result.status_code == 422
    assert calls == [[1, 2, 3]]
    path, = diagnostics_root.rglob("ANV8D-*.json")
    diagnostic = json.loads(path.read_text())
    assert diagnostic["falha"]["motivo"] == reason
    assert diagnostic["resposta_rejeitada"]["reconciliacao_anexos"][0]["limites"] == limits


@pytest.mark.parametrize("case", ["corroborado", "bloco_revisado", "fora_da_pagina", "pagina_analisada",
                                 "ambiguidade", "texto_intermediario", "sem_unidade_confirmando", "complemento",
                                 "unidade_divergente"])
def test_luna_recupera_limite_textual_corroborado_de_bloco_pendente(monkeypatch, diagnostics_root, case):
    calls = []
    text = source(8).replace("Evento C3\n", "Evento C3\n---\n\n")
    if case == "unidade_divergente":
        text = text.replace("---\n\n", "---\n\nEvento posterior\n")

    def draft():
        limit = "P3-L3" if case == "texto_intermediario" else "P3-L4"
        unit_end = "P3-L3" if case == "sem_unidade_confirmando" else limit
        block = response([2, 3])["reconciliacao_anexos"][0]
        block.update(estado_revisao="pendente", pendencias=["Conferir a unidade."],
                     evidencias=[{"trecho_ref": {"inicio": "P2-L2", "fim": limit}}],
                     unidades_fonte=[{"ids_eventos": [], "evidencias": [
                         {"trecho_ref": {"inicio": "P3-L2", "fim": unit_end}},
                     ]}])
        block["limites"]["fim"] = "P3-L5"
        if case in {"bloco_revisado", "fora_da_pagina"}:
            block.update(estado_revisao="revisada", pendencias=[])
        if case == "fora_da_pagina":
            block["limites"]["fim"] = "P3-L99"
        if case == "ambiguidade":
            block["evidencias"].append({"trecho_ref": {"inicio": "P2-L2", "fim": "P3-L3"}})
        if case == "unidade_divergente":
            block["unidades_fonte"].append({"ids_eventos": [], "evidencias": [{"trecho_ref": {"inicio": "P3-L7"}}]})
        return block

    def request(messages, *_, **_options):
        data = json.loads(messages[-1]["content"])
        targets = data.get("paginas_alvo")
        calls.append(targets)
        if targets == [5, 6, 7, 8]:
            return response(targets)
        if targets is None:
            pending, = data["pendencias"]
            assert pending["paginas_alvo"] == [2, 3]
            preserved_draft, = data["partes"][0]["reconciliacao_anexos"]
            assert preserved_draft["estado_revisao"] == "pendente"
            assert preserved_draft["limites"]["fim"] == {"pagina": 3, "trecho_literal": "Evento C3"}
            supplement = response([2, 3])
            if case == "complemento":
                supplement["reconciliacao_anexos"] = [draft()]
            return {"sintese": [], "complementos": [dict(supplement, parte=1)]}

        block = draft()
        if case == "complemento":
            block["limites"]["fim"] = "P3-L4"
        result = response(targets)
        result["reconciliacao_anexos"] = [block]
        for row in result["paginas"]:
            if row["pagina"] == 2 or (row["pagina"] == 3 and case not in {"pagina_analisada", "fora_da_pagina"}):
                row["estado"] = "pendente"
        return result

    monkeypatch.setattr(luna, "_request", request)
    result = _client(monkeypatch).post("/v1/analyze-anvisa-v8", json=_payload(text),
                                      headers={"X-Internal-Token": "token-sintetico"})
    if case in {"corroborado", "complemento"}:
        assert calls == [[1, 2, 3, 4], [5, 6, 7, 8], None]
    else:
        assert calls == [[1, 2, 3, 4]]
    if case == "corroborado":
        assert result.status_code == 200, result.text
        assert PdfReader(io.BytesIO(base64.b64decode(result.json()["report_pdf_base64"]))).pages
    else:
        assert result.status_code == 422
        assert "report_pdf_base64" not in result.json()
        diagnostic, = diagnostics_root.rglob("ANV8D-*.json")
        failure = json.loads(diagnostic.read_text())["falha"]
        assert failure["motivo"] == "referencia_limite_invalida"
        assert failure["campo"] == "/reconciliacao_anexos/0/limites/fim"


@pytest.mark.parametrize(("case", "fatal"), [
    ("ficha_pendente", None),
    ("bloco_pendente", None),
    ("ficha_fora_da_janela", "referencia_evidencia_invalida"),
    ("ficha_fora_da_origem", "referencia_evidencia_invalida"),
    ("vinculo_ambiguo", "referencia_evidencia_invalida"),
    ("vinculo_revisado_com_acento", "referencia_evidencia_invalida"),
    ("bloco_revisado", "referencia_limite_invalida"),
    ("limites_sem_ancora_valida", "referencia_limite_invalida"),
    ("limite_fora_do_bloco", "referencia_limite_invalida"),
    ("escopo_descontinuo", "referencia_limite_invalida"),
    ("complemento_invalido", "referencia_limite_invalida"),
])
def test_luna_quarentena_rascunho_pendente_sem_validar_referencias_ausentes(monkeypatch, diagnostics_root, case, fatal):
    calls = []
    eligible_block = case in {"bloco_pendente", "complemento_invalido"}
    record = full_record(2)
    record["paginas_origem"] = [2, 3]
    record["evidencias"] = [{"trecho_ref": {"inicio": "P2-L2"}}]
    for field in v.FIELDS:
        record[field]["evidencias"] = record["evidencias"]
    invalid_record = {
        "ficha_fora_da_janela": "P7-L99", "ficha_fora_da_origem": "P4-L99",
        "ficha_pendente": "P3-L99", "vinculo_ambiguo": "P3-L99", "vinculo_revisado_com_acento": "P3-L99",
        "bloco_pendente": "P3-L99", "complemento_invalido": "P3-L99",
    }.get(case)
    if invalid_record:
        record["ato"]["evidencias"] = [{"trecho_ref": {"inicio": invalid_record}}]

    def request(messages, *_, **_options):
        data = json.loads(messages[-1]["content"])
        targets = data.get("paginas_alvo")
        calls.append(targets)
        if targets == [5, 6, 7, 8]:
            return response(targets)
        if targets is None:
            work, = data["pendencias"]
            assert work["paginas_alvo"] == [2, 3]
            assert "## Página 3" in work["markdown_documental"]
            first = data["partes"][0]
            assert first["registros"] == []
            assert bool(first["reconciliacao_anexos"]) is not eligible_block
            supplement = response([2, 3], [full_record(2)])
            if case == "complemento_invalido":
                supplement["reconciliacao_anexos"][0]["limites"]["fim"] = "P3-L101"
            return {"sintese": [{"texto": "Evento conferido na fonte.", "ids_eventos": [record["id"]]}],
                    "complementos": [dict(supplement, parte=1)]}

        result = response(targets, [record])
        for row in result["paginas"]:
            if row["pagina"] in {2, 3}:
                row["estado"] = "pendente"
        block = response([2, 3], [record])["reconciliacao_anexos"][0]
        block.update(estado_revisao="pendente", pendencias=["Revisar a unidade na fonte."])
        block["unidades_fonte"][0]["evidencias"] = [{"trecho_ref": {"inicio": "P2-L2"}}]
        if eligible_block:
            block["limites"]["fim"] = "P3-L101"
            block["unidades_fonte"][0]["evidencias"][0]["trecho_ref"]["fim"] = "P3-L101"
        if case == "bloco_revisado":
            block.update(estado_revisao="revisada", pendencias=[])
            block["limites"]["fim"] = "P3-L101"
        if case == "limites_sem_ancora_valida":
            block["limites"] = {"inicio": "P2-L100", "fim": "P3-L101"}
        if case in {"limite_fora_do_bloco", "escopo_descontinuo"}:
            block["limites"]["fim"] = "P4-L101"
            if case == "escopo_descontinuo":
                block["paginas"] = [2, 4]
        result["reconciliacao_anexos"] = [block]
        if case == "vinculo_ambiguo":
            result["reconciliacao_anexos"].append(dict(block))
        if case == "vinculo_revisado_com_acento":
            shared = response([2, 3])["reconciliacao_anexos"][0]
            shared["unidades_fonte"][0]["ids_eventos"] = ["ANV8-P2-Á"]
            result["reconciliacao_anexos"].append(shared)
        return result

    monkeypatch.setattr(luna, "_request", request)
    result = _client(monkeypatch).post("/v1/analyze-anvisa-v8", json=_payload(source(8)),
                                      headers={"X-Internal-Token": "token-sintetico"})
    documents = [json.loads(path.read_text()) for path in diagnostics_root.rglob("ANV8D-*.json")]
    if not fatal or case == "complemento_invalido":
        assert calls == [[1, 2, 3, 4], [5, 6, 7, 8], None]
        notice, = [document for document in documents if "rascunhos_rejeitados" in document]
        assert "resposta_rejeitada" not in notice and "bloco" not in notice
        entry, = notice["rascunhos_rejeitados"]
        assert entry["paginas"] == [2, 3]
        assert "P3-L99" in entry["referencias_nao_resolvidas"]
        if eligible_block:
            assert "P3-L101" in entry["referencias_nao_resolvidas"]
    else:
        assert calls == [[1, 2, 3, 4]]
    if fatal:
        assert result.status_code == 422
        rejected, = [document for document in documents if "falha" in document]
        assert rejected["falha"]["motivo"] == fatal
        assert "report_pdf_base64" not in result.json()
    else:
        assert result.status_code == 200, result.text
        assert PdfReader(io.BytesIO(base64.b64decode(result.json()["report_pdf_base64"]))).pages


@pytest.mark.parametrize("case", ["pendente", "bloco_revisado", "pagina_analisada", "unidade_revisada",
                                 "sem_ancora_independente", "fora_dos_limites", "fora_da_unidade",
                                 "entre_paginas", "fora_da_janela", "vinculo_duplicado", "ancora_sem_texto",
                                 "complemento"])
def test_luna_quarentena_intervalo_invertido_sem_ordenar_ancoras(monkeypatch, diagnostics_root, case):
    calls = []
    draft = full_record(2, pending=True)
    draft["destino"] = "pendente"
    draft["evidencias"] = [{"trecho_ref": {"inicio": "P2-L2"}}]
    for field in v.FIELDS:
        draft[field]["evidencias"] = draft["evidencias"]

    def pending_block():
        pages = [2, 3] if case == "entre_paginas" else [2]
        block = response(pages, [draft])["reconciliacao_anexos"][0]
        block.update(estado_revisao="pendente", pendencias=["Conferir a unidade."])
        unit = block["unidades_fonte"][0]
        first = {"entre_paginas": "P3-L3", "fora_da_janela": "P7-L3"}.get(case, "P2-L3")
        unit.update(destino="incluido" if case == "unidade_revisada" else "pendente",
                    paginas_origem=[3] if case == "fora_da_unidade" else pages,
                    evidencias=[{"trecho_ref": {"inicio": "P2-L4" if case == "sem_ancora_independente" else "P2-L2"}},
                                {"trecho_ref": {"inicio": first, "fim": "P2-L2"}}])
        if case == "bloco_revisado":
            block.update(estado_revisao="revisada", pendencias=[])
        if case == "fora_dos_limites":
            block["limites"]["fim"] = "P2-L2"
        if case == "vinculo_duplicado":
            block["unidades_fonte"].append(dict(unit))
        return block

    def request(messages, *_, **_options):
        data = json.loads(messages[-1]["content"])
        targets = data.get("paginas_alvo")
        calls.append(targets)
        if targets == [5, 6, 7, 8]:
            return response(targets)
        if targets is None:
            work, = data["pendencias"]
            assert work["paginas_alvo"] == [2]
            assert data["partes"][0]["registros"] == []
            assert data["partes"][0]["reconciliacao_anexos"] == []
            supplement = response([2], [full_record(2)])
            if case == "complemento":
                supplement["reconciliacao_anexos"] = [pending_block()]
            return {"complementos": [dict(supplement, parte=1)],
                    "sintese": [{"texto": "Unidade conferida na fonte.", "ids_eventos": [draft["id"]]}]}

        result = response(targets, [draft])
        result["reconciliacao_anexos"] = [pending_block()]
        if case != "pagina_analisada":
            result["paginas"][1]["estado"] = "pendente"
        if case == "entre_paginas":
            result["paginas"][2]["estado"] = "pendente"
        return result

    monkeypatch.setattr(luna, "_request", request)
    text = source(8).replace("Evento B2", "---") if case == "ancora_sem_texto" else source(8)
    result = _client(monkeypatch).post("/v1/analyze-anvisa-v8", json=_payload(text),
                                      headers={"X-Internal-Token": "token-sintetico"})
    documents = [json.loads(path.read_text()) for path in diagnostics_root.rglob("ANV8D-*.json")]
    if case in {"pendente", "complemento"}:
        assert calls == [[1, 2, 3, 4], [5, 6, 7, 8], None]
        notice, = [document for document in documents if "rascunhos_rejeitados" in document]
        assert "resposta_rejeitada" not in notice
        entry, = notice["rascunhos_rejeitados"]
        assert entry["paginas"] == [2] and entry["fichas_afetadas"] == 1
        assert entry["referencias_nao_resolvidas"] == []
        assert entry["intervalos_invertidos"] == [{"inicio": "P2-L3", "fim": "P2-L2"}]
    else:
        assert calls == [[1, 2, 3, 4]]
    if case == "pendente":
        assert result.status_code == 200, result.text
        assert PdfReader(io.BytesIO(base64.b64decode(result.json()["report_pdf_base64"]))).pages
    else:
        assert result.status_code == 422
        assert "report_pdf_base64" not in result.json()
        failure, = [document["falha"] for document in documents if "falha" in document]
        expected = "referencia_evidencia_invalida" if case == "fora_da_janela" else "intervalo_evidencia_invalido"
        assert failure["motivo"] == expected


@pytest.mark.parametrize("case", ["pendente", "bloco_revisado", "pagina_analisada", "dois_limites_vazios",
                                 "sem_prova_bloco", "sem_prova_unidade", "unidade_revisada", "vinculo_duplicado",
                                 "complemento"])
def test_luna_quarentena_limite_sem_texto_que_bloco_e_unidade_repetem(monkeypatch, diagnostics_root, case):
    text = source(8).replace("Evento C3\n", "Evento C3\n\n")
    calls = []
    record = full_record(2)
    record["evidencias"] = [{"trecho_ref": {"inicio": "P2-L2"}}]
    for field in v.FIELDS:
        record[field]["evidencias"] = record["evidencias"]

    def draft():
        block = response([2, 3], [record])["reconciliacao_anexos"][0]
        first = "P2-L1" if case == "dois_limites_vazios" else "P2-L2"
        block.update(estado_revisao="pendente", pendencias=["Conferir a unidade."],
                     limites={"inicio": first, "fim": "P3-L5"})
        if case != "sem_prova_bloco":
            block["evidencias"] = [{"trecho_ref": {"inicio": first, "fim": "P3-L5"}}]
        unit = block["unidades_fonte"][0]
        unit.update(destino="incluido" if case == "unidade_revisada" else "pendente", evidencias=[{
            "trecho_ref": {"inicio": "P2-L3", "fim": "P3-L4" if case == "sem_prova_unidade" else "P3-L5"},
        }])
        if case == "bloco_revisado":
            block.update(estado_revisao="revisada", pendencias=[])
        if case == "vinculo_duplicado":
            block["unidades_fonte"].append(dict(unit))
        return block

    def request(messages, *_, **_options):
        data = json.loads(messages[-1]["content"])
        targets = data.get("paginas_alvo")
        calls.append(targets)
        if targets == [5, 6, 7, 8]:
            return response(targets)
        if targets is None:
            work, = data["pendencias"]
            assert work["paginas_alvo"] == [2, 3]
            assert data["partes"][0]["registros"] == []
            assert data["partes"][0]["reconciliacao_anexos"] == []
            supplement = response([2, 3], [full_record(2)])
            if case == "complemento":
                supplement["reconciliacao_anexos"] = [draft()]
            return {"complementos": [dict(supplement, parte=1)],
                    "sintese": [{"texto": "Unidade conferida na fonte.", "ids_eventos": [record["id"]]}]}

        result = response(targets, [record])
        result["reconciliacao_anexos"] = [draft()]
        result["paginas"][1]["estado"] = "pendente"
        if case != "pagina_analisada":
            result["paginas"][2]["estado"] = "pendente"
        return result

    monkeypatch.setattr(luna, "_request", request)
    result = _client(monkeypatch).post("/v1/analyze-anvisa-v8", json=_payload(text),
                                      headers={"X-Internal-Token": "token-sintetico"})
    documents = [json.loads(path.read_text()) for path in diagnostics_root.rglob("ANV8D-*.json")]
    if case in {"pendente", "complemento"}:
        assert calls == [[1, 2, 3, 4], [5, 6, 7, 8], None]
        notice, = [document for document in documents if "rascunhos_rejeitados" in document]
        assert "resposta_rejeitada" not in notice
        entry, = notice["rascunhos_rejeitados"]
        assert entry["paginas"] == [2, 3] and entry["fichas_afetadas"] == 1
        assert entry["referencias_nao_resolvidas"] == []
        assert entry["referencias_limite_sem_texto"] == ["P3-L5"]
    else:
        assert calls == [[1, 2, 3, 4]]
    if case == "pendente":
        assert result.status_code == 200, result.text
        assert PdfReader(io.BytesIO(base64.b64decode(result.json()["report_pdf_base64"]))).pages
    else:
        assert result.status_code == 422
        assert "report_pdf_base64" not in result.json()
        failure, = [document["falha"] for document in documents if "falha" in document]
        assert failure["motivo"] == "referencia_limite_invalida"


@pytest.mark.parametrize("case", ["comprovada", "comprovada_no_complemento", "sem_evidencia", "sobreposta",
                                 "pagina_intermediaria_omitida"])
def test_luna_confere_pagina_compartilhada_por_blocos_vizinhos(monkeypatch, diagnostics_root, case):
    calls = []

    def shared_blocks(targets):
        result = response(targets)
        if targets[0] == 5:
            second_start = "P7-L2" if case == "sobreposta" else "P7-L3"
            first_evidence = "P6-L4" if case == "sem_evidencia" else "P7-L2"
            result["reconciliacao_anexos"] = [
                {"paginas": [5] if case == "pagina_intermediaria_omitida" else [5, 6],
                 "limites": {"inicio": "P5-L2", "fim": "P7-L2"},
                 "estado_revisao": "revisada", "pendencias": [],
                 "unidades_fonte": [{"ids_eventos": [], "evidencias": [
                     {"trecho_ref": {"inicio": "P6-L4", "fim": first_evidence}},
                 ]}]},
                {"paginas": [8], "limites": {"inicio": second_start, "fim": "P8-L4"},
                 "estado_revisao": "revisada", "pendencias": [],
                 "unidades_fonte": [{"ids_eventos": [], "evidencias": [
                     {"trecho_ref": {"inicio": second_start, "fim": "P8-L2"}},
                 ]}]},
            ]
        return result

    def request(messages, *_, **_options):
        data = json.loads(messages[-1]["content"])
        targets = data.get("paginas_alvo")
        calls.append(targets)
        if targets is None:
            if case == "comprovada_no_complemento":
                assert data["pendencias"][0]["paginas_alvo"] == [5, 6, 7, 8]
                return {"sintese": [], "complementos": [dict(shared_blocks([5, 6, 7, 8]), parte=2)]}
            blocks = data["partes"][1]["reconciliacao_anexos"]
            assert [block["paginas"] for block in blocks] == [[5, 6, 7], [7, 8]]
            assert blocks[0]["limites"]["fim"] == {"pagina": 7, "trecho_literal": "Evento A7"}
            assert blocks[1]["limites"]["inicio"] == {"pagina": 7, "trecho_literal": "Evento B7"}
            assert blocks[0]["unidades_fonte"][0]["evidencias"][-1] == blocks[0]["limites"]["fim"]
            return {"sintese": []}
        if case == "comprovada_no_complemento" and targets[0] == 5:
            return {"contexto_necessario": [5]}
        return shared_blocks(targets)

    monkeypatch.setattr(luna, "_request", request)
    result = _client(monkeypatch).post("/v1/analyze-anvisa-v8", json=_payload(source(8)),
                                      headers={"X-Internal-Token": "token-sintetico"})
    if case.startswith("comprovada"):
        assert result.status_code == 200, result.text
        assert calls == [[1, 2, 3, 4], [5, 6, 7, 8], None]
        assert PdfReader(io.BytesIO(base64.b64decode(result.json()["report_pdf_base64"]))).pages
    else:
        assert result.status_code == 422, result.text
        assert calls == [[1, 2, 3, 4], [5, 6, 7, 8]]
        path, = diagnostics_root.rglob("ANV8D-*.json")
        diagnostic = json.loads(path.read_text())
        assert diagnostic["falha"]["motivo"] == "referencia_limite_fora_do_bloco"
        assert diagnostic["falha"]["campo"] == "/reconciliacao_anexos/0/limites/fim"


@pytest.mark.parametrize(("case", "diagnostic"), [
    ("vinculo_unico", None),
    ("vinculo_ambiguo", "pagina_fora_do_registro"),
    ("vinculo_normalizado_duplicado", "pagina_fora_do_registro"),
    ("ficha_duplicada", "pagina_fora_do_registro"),
    ("fora_da_janela", "referencia_evidencia_invalida"),
    ("fora_da_unidade", "pagina_fora_do_registro"),
])
@pytest.mark.parametrize("grouped", [False, True])
def test_luna_encaminha_ficha_com_origem_inconsistente_em_unidade_pendente(
    monkeypatch, diagnostics_root, case, diagnostic, grouped,
):
    calls = []
    ready = [full_record(7, "B")] if grouped else []

    def request(messages, *_, **_options):
        data = json.loads(messages[-1]["content"])
        targets = data.get("paginas_alvo")
        calls.append(targets)
        if targets is None:
            assert data["partes"][1]["registros"] == ready
            assert data["pendencias"][0]["paginas_alvo"] == [6, 7]
            verified = full_record(6)
            supplement = response([6, 7], [verified, *ready])
            supplement["registros"] = [verified]
            return {"sintese": [{"texto": "Unidade conferida na fonte.",
                                 "ids_eventos": [item["id"] for item in [verified, *ready]]}],
                    "complementos": [dict(supplement, parte=2)]}
        if targets[0] == 1:
            return response(targets)
        record = full_record(7)
        record["evidencias"] = [{"trecho_ref": {"inicio": "P7-L2"}}]
        for field in v.FIELDS:
            record[field]["evidencias"] = record["evidencias"]
        first = {"fora_da_janela": "P2-L2", "fora_da_unidade": "P6-L2"}.get(case, "P6-L3")
        record["ato"]["evidencias"] = [{"trecho_ref": {"inicio": first, "fim": "P7-L2"}}]
        result = response(targets, [record, *ready])
        if case == "ficha_duplicada":
            result["registros"].append(dict(record))
        block = result["reconciliacao_anexos"][0]
        block.update(paginas=[6, 7], limites={"inicio": "P6-L3", "fim": "P7-L3"},
                     pendencias=["Conferir a unidade."], unidades_fonte=[{
                         "ids_eventos": [item["id"] for item in [record, *ready]],
                         "evidencias": [{"trecho_ref": {"inicio": "P6-L3", "fim": "P7-L3"}}],
                     }])
        if grouped:
            block["estado_revisao"] = "pendente"
        if case == "vinculo_ambiguo":
            block["unidades_fonte"].append(dict(block["unidades_fonte"][0]))
        if case == "vinculo_normalizado_duplicado":
            block["unidades_fonte"][0]["ids_eventos"].append("ANV8-P7-Á")
        return result

    monkeypatch.setattr(luna, "_request", request)
    result = _client(monkeypatch).post("/v1/analyze-anvisa-v8", json=_payload(source(8)),
                                      headers={"X-Internal-Token": "token-sintetico"})
    if diagnostic is None:
        assert result.status_code == 200, result.text
        assert calls == [[1, 2, 3, 4], [5, 6, 7, 8], None]
        with ZipFile(io.BytesIO(base64.b64decode(result.json()["bundle_base64"]))) as bundle:
            records = [json.loads(line) for line in bundle.read("dados_anvisa_v8.jsonl").splitlines()]
            assert {record["id"]: record for record in records} == {record["id"]: record for record in [full_record(6), *ready]}
            assert PdfReader(io.BytesIO(bundle.read("relatorio_anvisa_v8.pdf"))).pages
    else:
        assert result.status_code == 422
        assert calls == [[1, 2, 3, 4], [5, 6, 7, 8]]
        path, = diagnostics_root.rglob("ANV8D-*.json")
        assert json.loads(path.read_text())["falha"]["motivo"] == diagnostic


@pytest.mark.parametrize("case", ["pendente_comprovado", "origem_analisada", "inventario_revisado",
                                 "unidade_revisada", "vinculo_ambiguo", "id_duplicado",
                                 "citacao_invalida", "complemento_invalido"])
def test_luna_reabre_rascunho_pendente_sem_promover_pagina_do_id(monkeypatch, diagnostics_root, case):
    calls = []
    draft = full_record(3, pending=True)
    draft.update(id="ANV8-P2-A", destino="pendente", paginas_origem=[3, 4])
    draft["ato"]["evidencias"] = [
        {"trecho_ref": {"inicio": "P3-L2"}},
        {"trecho_ref": {"inicio": "P4-L2"}} if case != "citacao_invalida"
        else {"pagina": 4, "trecho_literal": "Texto ausente da fonte."},
    ]

    def request(messages, *_, **_options):
        data = json.loads(messages[-1]["content"])
        targets = data.get("paginas_alvo")
        calls.append(targets)
        if targets == [5, 6, 7, 8]:
            return response(targets)
        if targets is None:
            work, = data["pendencias"]
            assert work["paginas_alvo"] == [2, 3, 4]
            first = data["partes"][0]
            assert first["registros"] == []
            assert first["reconciliacao_anexos"][0]["unidades_fonte"][0]["ids_eventos"] == ["ANV8-P2-A"]
            record = draft if case == "complemento_invalido" else full_record(3)
            return {"complementos": [dict(response([2, 3, 4], [record]), parte=1)],
                    "sintese": [{"texto": "Evento conferido na fonte.", "ids_eventos": [record["id"]]}]}

        records = [draft, full_record(2)] if case == "id_duplicado" else [draft]
        result = response(targets, records)
        for row in result["paginas"]:
            if row["pagina"] in {2, 3, 4} and not (case == "origem_analisada" and row["pagina"] == 4):
                row["estado"] = "pendente"
        block = response([3, 4], [draft])["reconciliacao_anexos"][0]
        block.update(estado_revisao="pendente", pendencias=["Conferir o início da unidade."],
                     unidades_fonte=[{
                         "ids_eventos": [draft["id"]], "paginas_origem": [3, 4],
                         "destino": "incluido" if case == "unidade_revisada" else "pendente",
                         "evidencias": [{"trecho_ref": {"inicio": "P3-L3", "fim": "P4-L2"}}],
                     }])
        if case == "inventario_revisado":
            block.update(estado_revisao="revisada", pendencias=[])
        if case == "vinculo_ambiguo":
            block["unidades_fonte"].append(dict(block["unidades_fonte"][0]))
        result["reconciliacao_anexos"] = [block]
        return result

    monkeypatch.setattr(luna, "_request", request)
    result = _client(monkeypatch).post("/v1/analyze-anvisa-v8", json=_payload(source(8)),
                                      headers={"X-Internal-Token": "token-sintetico"})
    if case in {"pendente_comprovado", "complemento_invalido"}:
        assert calls == [[1, 2, 3, 4], [5, 6, 7, 8], None]
    else:
        assert calls == [[1, 2, 3, 4]]
    if case == "pendente_comprovado":
        assert result.status_code == 200, result.text
        with ZipFile(io.BytesIO(base64.b64decode(result.json()["bundle_base64"]))) as bundle:
            assert json.loads(bundle.read("dados_anvisa_v8.jsonl"))["id"] == "ANV8-P3-A"
            assert PdfReader(io.BytesIO(bundle.read("relatorio_anvisa_v8.pdf"))).pages
    else:
        assert result.status_code == 422
        assert "report_pdf_base64" not in result.json()
        path, = diagnostics_root.rglob("ANV8D-*.json")
        assert json.loads(path.read_text())["falha"]["motivo"] == "pagina_id_ausente_origem"


@pytest.mark.parametrize("case", ["reabre", "ficha_ausente", "fora_da_unidade", "vinculo_duplicado",
                                 "outra_ficha_ausente", "erro_no_complemento"])
def test_luna_reabre_inventario_revisado_apos_descarte_comprovado(monkeypatch, diagnostics_root, case):
    calls = []
    draft = full_record(3)
    draft["evidencias"] = [{"trecho_ref": {"inicio": "P3-L2"}}]
    for field in v.FIELDS:
        draft[field]["evidencias"] = draft["evidencias"]
    draft["ato"]["evidencias"] = [
        {"trecho_ref": {"inicio": "P2-L4" if case == "fora_da_unidade" else "P2-L2"}},
        {"trecho_ref": {"inicio": "P3-L2"}},
    ]
    ready = full_record(3, "B")
    ids = [draft["id"], ready["id"]]
    if case == "outra_ficha_ausente":
        ids.append("ANV8-P3-C")

    def request(messages, *_, **_options):
        data = json.loads(messages[-1]["content"])
        targets = data.get("paginas_alvo")
        calls.append(targets)
        if targets == [5, 6, 7, 8]:
            return response(targets)
        if targets is None:
            work, = data["pendencias"]
            assert work["paginas_alvo"] == [2, 3]
            first = data["partes"][0]
            assert first["registros"] == [ready]
            reopened, = first["reconciliacao_anexos"]
            assert reopened["estado_revisao"] == "pendente"
            assert reopened["unidades_fonte"][0]["ids_eventos"] == ids
            addition = draft if case == "erro_no_complemento" else full_record(3)
            supplement = response([2, 3], [addition, ready])
            supplement["registros"] = [addition]
            return {"complementos": [dict(supplement, parte=1)],
                    "sintese": [{"texto": "Fichas da unidade conferidas.", "ids_eventos": ids}]}

        records = [ready] if case == "ficha_ausente" else [draft, ready]
        result = response(targets, records)
        result["paginas"][2]["estado"] = "pendente"
        block = response([2, 3])["reconciliacao_anexos"][0]
        block["unidades_fonte"] = [{"ids_eventos": ids, "paginas_origem": [2, 3], "evidencias": [
            {"trecho_ref": {"inicio": "P2-L2", "fim": "P2-L3"}},
            {"trecho_ref": {"inicio": "P3-L2", "fim": "P3-L4"}},
        ]}]
        if case == "vinculo_duplicado":
            block["unidades_fonte"].append({"ids_eventos": [draft["id"]]})
        result["reconciliacao_anexos"] = [block]
        return result

    monkeypatch.setattr(luna, "_request", request)
    result = _client(monkeypatch).post("/v1/analyze-anvisa-v8", json=_payload(source(8)),
                                      headers={"X-Internal-Token": "token-sintetico"})
    if case in {"reabre", "erro_no_complemento"}:
        assert calls == [[1, 2, 3, 4], [5, 6, 7, 8], None]
    else:
        assert calls == [[1, 2, 3, 4]]
    if case == "reabre":
        assert result.status_code == 200, result.text
        with ZipFile(io.BytesIO(base64.b64decode(result.json()["bundle_base64"]))) as bundle:
            checked = [json.loads(line)["id"] for line in bundle.read("dados_anvisa_v8.jsonl").splitlines()]
            assert set(checked) == set(ids)
            assert PdfReader(io.BytesIO(bundle.read("relatorio_anvisa_v8.pdf"))).pages
    else:
        assert result.status_code == 422
        assert "report_pdf_base64" not in result.json()
        path, = diagnostics_root.rglob("ANV8D-*.json")
        reason = "pagina_fora_do_registro" if case == "erro_no_complemento" else "ids_inventario_divergentes"
        assert json.loads(path.read_text())["falha"]["motivo"] == reason


@pytest.mark.parametrize("case", ["valida", "sem_reciprocidade", "sem_prova_da_unidade", "vinculo_ambiguo",
                                 "fora_de_relacoes", "sem_pagina_pendente", "malformada_na_terceira"])
def test_luna_reabre_relacao_reciproca_somente_com_prova_nas_duas_unidades(monkeypatch, diagnostics_root, case):
    calls = []
    original = [full_record(2, "B"), full_record(3, "B")]
    identifiers = [record["id"] for record in original]
    evidence = [{"trecho_ref": {"inicio": f"P{page}-L3"}} for page in (2, 3)]

    def records_and_blocks(*, completion):
        records = [dict(record, relacoes=[{"tipo": "vinculo_documental", "id_evento": counterpart,
                                          "evidencias": evidence}])
                   for record, counterpart in zip(original, reversed(identifiers))]
        if completion and case != "malformada_na_terceira":
            for record in records:
                record["paginas_origem"] = [2, 3]
        blocks = [response([page], [record])["reconciliacao_anexos"][0]
                  for page, record in zip((2, 3), records)]
        for block, own_evidence in zip(blocks, evidence):
            block["unidades_fonte"][0]["evidencias"] = [own_evidence]
        return records, blocks

    def request(messages, *_, **_options):
        data = json.loads(messages[-1]["content"])
        targets = data.get("paginas_alvo")
        calls.append(targets)
        if targets == [5, 6, 7, 8]:
            return response(targets)
        if targets is None:
            work, = data["pendencias"]
            assert work["paginas_alvo"] == [2, 3]
            first = data["partes"][0]
            assert first["registros"] == []
            assert [block["estado_revisao"] for block in first["reconciliacao_anexos"]] == [
                "revisada", "pendente", "pendente", "revisada",
            ]
            records, blocks = records_and_blocks(completion=True)
            supplement = dict(response([2, 3], records), parte=1, reconciliacao_anexos=blocks)
            return {"complementos": [supplement],
                    "sintese": [{"texto": "Ambas as unidades conferidas.", "ids_eventos": identifiers}]}

        records, blocks = records_and_blocks(completion=False)
        if case == "sem_reciprocidade":
            records[0]["relacoes"][0]["id_evento"] = records[0]["id"]
        if case == "sem_prova_da_unidade":
            blocks[0]["unidades_fonte"][0]["evidencias"] = [{"trecho_ref": {"inicio": "P2-L2"}}]
        if case == "vinculo_ambiguo":
            blocks[0]["unidades_fonte"].append(dict(blocks[0]["unidades_fonte"][0]))
        if case == "fora_de_relacoes":
            records[0]["ato"] = dict(records[0]["ato"], evidencias=[evidence[1]])
        result = response(targets, records)
        if case != "sem_pagina_pendente":
            result["paginas"][1]["estado"] = "pendente"
        result["reconciliacao_anexos"] = [response([1])["reconciliacao_anexos"][0], *blocks,
                                           response([4])["reconciliacao_anexos"][0]]
        return result

    monkeypatch.setattr(luna, "_request", request)
    result = _client(monkeypatch).post("/v1/analyze-anvisa-v8", json=_payload(source(8)),
                                      headers={"X-Internal-Token": "token-sintetico"})
    continues = case in {"valida", "malformada_na_terceira"}
    assert calls == ([[1, 2, 3, 4], [5, 6, 7, 8], None] if continues else [[1, 2, 3, 4]])
    diagnostics = [json.loads(path.read_text()) for path in diagnostics_root.rglob("ANV8D-*.json")]
    if continues:
        notices = [item for item in diagnostics if "relacoes_em_revisao" in item]
        notice, = notices[0]["relacoes_em_revisao"]
        assert notice["paginas"] == [2, 3] and notice["fichas"] == identifiers
        assert len(notice["relacoes"]) == 2 and notice["relacoes"][0]["evidencias"] == evidence
    if case != "valida":
        assert result.status_code == 422 and "report_pdf_base64" not in result.json()
        failure, = [item["falha"] for item in diagnostics if "falha" in item]
        assert failure["motivo"] == "pagina_fora_do_registro"
        return
    assert result.status_code == 200, result.text
    with ZipFile(io.BytesIO(base64.b64decode(result.json()["bundle_base64"]))) as bundle:
        records = [json.loads(line) for line in bundle.read("dados_anvisa_v8.jsonl").splitlines()]
        assert [record["id"] for record in records] == identifiers
        quotes = [{"pagina": page, "trecho_literal": f"Evento B{page}"} for page in (2, 3)]
        assert all(record["relacoes"][0]["evidencias"] == quotes for record in records)
        assert bundle.read("relatorio_anvisa_v8.pdf").startswith(b"%PDF-")


@pytest.mark.parametrize("case", ["valida", "unidades_externas_ambiguas", "contraparte_nao_pendente",
                                 "expediente_divergente", "intervalo_fora_da_unidade", "erro_na_terceira"])
def test_luna_reabre_relacao_de_expediente_com_ambas_as_unidades_comprovadas(monkeypatch, diagnostics_root, case):
    calls = []
    expediente = "1234567890"
    externo = "1234567891" if case == "expediente_divergente" else expediente
    text = source(8).replace("Evento C2", "Evento A2")
    text = text.replace("Evento B2", f"Evento B2 expediente {expediente}").replace("Evento B3", f"Evento B3 expediente {externo}")
    own_ref = {"trecho_ref": {"inicio": "P2-L3"}}
    external_ref = {"trecho_ref": {"inicio": "P3-L3"}}
    valid_flow = case in {"valida", "erro_na_terceira"}

    def records_and_units(*, completion=False):
        record = full_record(2, "B")
        record["peticoes"] = [{"expedientes": [{"estado": "confirmado", "valor": expediente, "evidencias": [own_ref]}]}]
        record["relacoes"] = [{"tipo": "mesmo_expediente_em_outro_ato", "evidencias": [external_ref]}]
        if completion and case != "erro_na_terceira":
            record["paginas_origem"] = [2, 3]
        own = response([2], [record])["reconciliacao_anexos"][0]
        own["unidades_fonte"][0]["evidencias"] = [own_ref]
        other = response([3])["reconciliacao_anexos"][0]
        bounds = {"trecho_ref": {"inicio": "P3-L2", "fim": "P3-L4" if case != "intervalo_fora_da_unidade" else "P3-L2"}}
        other["unidades_fonte"][0]["evidencias"] = [bounds]
        if not completion and case != "contraparte_nao_pendente":
            other.update(estado_revisao="pendente", pendencias=["Conferir a unidade externa."])
        if case == "unidades_externas_ambiguas":
            other["unidades_fonte"].append(dict(other["unidades_fonte"][0]))
        return record, own, other

    def request(messages, *_, **_options):
        data = json.loads(messages[-1]["content"])
        targets = data.get("paginas_alvo")
        calls.append(targets)
        if targets == [5, 6, 7, 8]:
            return response(targets)
        if targets is None:
            work, = data["pendencias"]
            assert work["paginas_alvo"] == [2, 3] and data["partes"][0]["registros"] == []
            assert data["partes"][0]["reconciliacao_anexos"][1]["estado_revisao"] == "pendente"
            record, own, other = records_and_units(completion=True)
            supplement = dict(response([2, 3], [record]), parte=1, reconciliacao_anexos=[own, other])
            return {"complementos": [supplement],
                    "sintese": [{"texto": "Expediente conferido na fonte.", "ids_eventos": [record["id"]]}]}
        record, own, other = records_and_units()
        result = response(targets, [record])
        result["paginas"][1]["estado"] = "pendente"
        if case != "contraparte_nao_pendente":
            result["paginas"][2]["estado"] = "pendente"
        result["reconciliacao_anexos"] = [response([1])["reconciliacao_anexos"][0], own, other,
                                           response([4])["reconciliacao_anexos"][0]]
        return result

    monkeypatch.setattr(luna, "_request", request)
    result = _client(monkeypatch).post("/v1/analyze-anvisa-v8", json=_payload(text),
                                      headers={"X-Internal-Token": "token-sintetico"})
    assert calls == ([[1, 2, 3, 4], [5, 6, 7, 8], None] if valid_flow else [[1, 2, 3, 4]])
    diagnostics = [json.loads(path.read_text()) for path in diagnostics_root.rglob("ANV8D-*.json")]
    if valid_flow:
        notices = [item for item in diagnostics if "relacoes_em_revisao" in item]
        notice, = notices[0]["relacoes_em_revisao"]
        assert notice["paginas"] == [2, 3] and notice["relacoes"][0]["evidencias"] == [external_ref]
    if case != "valida":
        assert result.status_code == 422 and "report_pdf_base64" not in result.json()
        failure, = [item["falha"] for item in diagnostics if "falha" in item]
        assert failure["motivo"] == ("pagina_fora_do_registro" if valid_flow else "ids_inventario_divergentes")
        return
    assert result.status_code == 200, result.text
    with ZipFile(io.BytesIO(base64.b64decode(result.json()["bundle_base64"]))) as bundle:
        record = json.loads(bundle.read("dados_anvisa_v8.jsonl"))
        assert record["relacoes"][0]["evidencias"] == [{"pagina": 3, "trecho_literal": f"Evento B3 expediente {expediente}"}]
        assert bundle.read("relatorio_anvisa_v8.pdf").startswith(b"%PDF-")


def test_luna_resolve_pagina_e_citacao_por_referencia_na_ficha_e_no_inventario(monkeypatch):
    # O mesmo texto aparece nas páginas 2 e 3, mas o modelo seleciona a página 2.
    text = source(4).replace("Evento B3\nEvento C3", "Evento B2\nEvento C2")
    calls = []
    expected = {"pagina": 2, "trecho_literal": "Evento B2\nEvento C2"}
    summary = "A síntese está ancorada na fonte."

    def request(messages, *_, **options):
        data = json.loads(messages[-1]["content"])
        calls.append(data)
        if "partes" in data:
            first = data["partes"][0]
            assert first["registros"][0]["ato"]["evidencias"] == [expected]
            assert first["reconciliacao_anexos"][0]["unidades_fonte"][0]["evidencias"] == [expected]
            return {"sintese": [{"texto": summary, "ids_eventos": ["ANV8-P1-A"]}]}
        targets = data["paginas_alvo"]
        if targets[0] == 3:
            return response(targets)
        item = full_record(1)
        item["paginas_origem"] = [1, 2, 3]
        full = options["schema"]["properties"]["registros"]["items"]["anyOf"][0]
        fields = full["properties"]["ato"]["anyOf"][0]["properties"]["evidencias"]["items"]["properties"]
        if "trecho_ref" in fields:
            evidence = {"trecho_ref": {"inicio": "P2-L3", "fim": "P2-L4"}}
        else:
            evidence = {**expected, "pagina": 1}
        item["ato"]["evidencias"] = [evidence]
        result = response(targets, [item])
        result["reconciliacao_anexos"][0]["unidades_fonte"][0]["evidencias"] = [evidence]
        return result

    monkeypatch.setattr(luna, "_request", request)
    result = _client(monkeypatch, provider="openai").post(
        "/v1/analyze-anvisa-v8", json=_payload(text), headers={"X-Internal-Token": "token-sintetico"},
    )
    assert result.status_code == 200, result.text
    assert [call.get("paginas_alvo") for call in calls] == [[1, 2], [3, 4], None]
    pdf = PdfReader(io.BytesIO(base64.b64decode(result.json()["report_pdf_base64"])))
    assert summary in " ".join(" ".join(page.extract_text().split()) for page in pdf.pages)


def test_luna_resolve_intervalo_com_linha_vazia_e_paginas_omitidas(monkeypatch):
    text = source(6).replace("Evento A1\nEvento B1", "Evento A1\n\nEvento B1")
    calls = []

    def request(messages, *_, **_options):
        data = json.loads(messages[-1]["content"])
        calls.append(data.get("paginas_alvo"))
        if "partes" in data:
            part = data["partes"][0]
            assert part["registros"][0]["ato"]["evidencias"] == [
                {"pagina": 1, "trecho_literal": "Evento B1\nEvento C1"},
            ]
            assert part["reconciliacao_anexos"][0]["paginas"] == [1, 2, 3]
            return {"sintese": [{"texto": "Evidência conferida.", "ids_eventos": ["ANV8-P1-A"]}]}
        targets = data["paginas_alvo"]
        if 1 not in targets:
            return response(targets)
        record = full_record(1)
        record["ato"]["evidencias"] = [{"trecho_ref": {"inicio": "P1-L3", "fim": "P1-L5"}}]
        result = response(targets, [record])
        result["reconciliacao_anexos"][0].pop("paginas")
        return result

    monkeypatch.setattr(luna, "_request", request)
    result = _client(monkeypatch).post("/v1/analyze-anvisa-v8", json=_payload(text),
                                     headers={"X-Internal-Token": "token-sintetico"})
    assert result.status_code == 200, result.text
    assert calls == [[1, 2, 3], [4, 5, 6], None]
    assert PdfReader(io.BytesIO(base64.b64decode(result.json()["report_pdf_base64"]))).pages


def test_luna_preserva_evidencia_que_atravessa_paginas(monkeypatch):
    calls = []
    evidence = {"trecho_ref": {"inicio": "P2-L3", "fim": "P3-L3"}}
    expected = [
        {"pagina": 2, "trecho_literal": "Evento B2\nEvento C2"},
        {"pagina": 3, "trecho_literal": "Evento A3\nEvento B3"},
    ]

    def request(messages, *_, **_options):
        data = json.loads(messages[-1]["content"])
        calls.append(data.get("paginas_alvo"))
        if "partes" in data:
            first = data["partes"][0]
            assert first["registros"][0]["ato"]["evidencias"] == expected
            assert first["reconciliacao_anexos"][0]["unidades_fonte"][0]["evidencias"] == expected
            return {"sintese": [{"texto": "Evidências da unidade.", "ids_eventos": ["ANV8-P1-A"]}]}
        targets = data["paginas_alvo"]
        if 1 not in targets:
            return response(targets)
        record = full_record(1)
        record["paginas_origem"] = [1, 2, 3]
        record["ato"]["evidencias"] = [evidence]
        result = response(targets, [record])
        result["reconciliacao_anexos"][0]["unidades_fonte"][0]["evidencias"] = [evidence]
        return result

    monkeypatch.setattr(luna, "_request", request)
    result = _client(monkeypatch).post("/v1/analyze-anvisa-v8", json=_payload(source(6)),
                                     headers={"X-Internal-Token": "token-sintetico"})
    assert result.status_code == 200, result.text
    assert calls == [[1, 2, 3], [4, 5, 6], None]
    assert PdfReader(io.BytesIO(base64.b64decode(result.json()["report_pdf_base64"]))).pages


def test_luna_rejeita_intervalo_com_pagina_intermediaria_ausente():
    pages = {number: f"\nEvento {number}\n" for number in range(1, 4)}
    _, references = luna._input(pages, [1], [1, 3])
    record = full_record(1)
    record["ato"]["evidencias"] = [{"trecho_ref": {"inicio": "P1-L2", "fim": "P3-L2"}}]
    with pytest.raises(v.StructureValidationError) as error:
        luna._validate_part(response([1], [record]), [1], {1, 3}, pages, references)
    assert error.value.diagnostic["motivo"] == "intervalo_evidencia_invalido"


@pytest.mark.parametrize("linked", [True, False])
def test_luna_reconcilia_ficha_sem_vinculo_na_terceira_chamada(monkeypatch, linked):
    calls = []
    record = full_record(1)

    def request(messages, *_, **_options):
        data = json.loads(messages[-1]["content"])
        calls.append(data.get("paginas_alvo"))
        if "partes" in data:
            assert data["partes"][0]["registros"] == [record]
            assert data["pendencias"][0]["paginas_alvo"] == [1, 2]
            supplement = response([1, 2], [record] if linked else [])
            supplement["registros"] = []
            return {"complementos": [{"parte": 1, **supplement}],
                    "sintese": [{"texto": "Ficha consolidada.", "ids_eventos": [record["id"]]}]}
        targets = data["paginas_alvo"]
        if 1 not in targets:
            return response(targets)
        result = response(targets, [record])
        result["reconciliacao_anexos"][0]["unidades_fonte"][0]["ids_eventos"] = []
        return result

    monkeypatch.setattr(luna, "_request", request)
    result = _client(monkeypatch).post("/v1/analyze-anvisa-v8", json=_payload(source(4)),
                                     headers={"X-Internal-Token": "token-sintetico"})
    assert calls == [[1, 2], [3, 4], None]
    if not linked:
        assert result.status_code == 422
        assert "consolidação final" in result.json()["detail"]
        return
    assert result.status_code == 200, result.text
    assert PdfReader(io.BytesIO(base64.b64decode(result.json()["report_pdf_base64"]))).pages


@pytest.mark.parametrize(("locator", "reason"), [
    ({"inicio": "P8-L2"}, "referencia_evidencia_invalida"),
    ({"inicio": "P1-L3", "fim": "P2-L2"}, "pagina_fora_do_registro"),
    ({"inicio": "P2-L3", "fim": "P1-L2"}, "intervalo_evidencia_invalido"),
    ({"inicio": "P1-L4", "fim": "P1-L2"}, "intervalo_evidencia_invalido"),
    ({"inicio": "P2-L2"}, "pagina_fora_do_registro"),
    ({"inicio": "P1-L1"}, "referencia_evidencia_sem_texto"),
])
def test_luna_rejeita_referencia_de_citacao_invalida(monkeypatch, diagnostics_root, locator, reason):
    def request(messages, *_, **_options):
        targets = json.loads(messages[-1]["content"])["paginas_alvo"]
        item = full_record(1)
        item["ato"]["evidencias"] = [{"trecho_ref": locator}]
        return response(targets, [item])

    monkeypatch.setattr(luna, "_request", request)
    result = _client(monkeypatch).post("/v1/analyze-anvisa-v8", json=_payload(source(4)),
                                     headers={"X-Internal-Token": "token-sintetico"})
    assert result.status_code == 422
    path, = diagnostics_root.rglob("ANV8D-*.json")
    diagnostic = json.loads(path.read_text())
    assert diagnostic["falha"]["motivo"] == reason
    assert diagnostic["resposta_rejeitada"]["registros"][0]["ato"]["evidencias"] == [{"trecho_ref": locator}]


def test_luna_rejeita_sintese_com_referencia_nao_validada(monkeypatch):
    def request(messages, *_, **_options):
        data = json.loads(messages[-1]["content"])
        if "partes" in data:
            return {"sintese": [{"texto": "Surgiu uma ficha sem fonte.", "ids_eventos": ["ANV8-P99-A"]}]}
        targets = data["paginas_alvo"]
        return response(targets, [full_record(targets[0])])

    monkeypatch.setattr(luna, "_request", request)
    result = _client(monkeypatch).post("/v1/analyze-anvisa-v8", json=_payload(source(2)),
                                     headers={"X-Internal-Token": "token-sintetico"})
    assert result.status_code == 422
    assert "síntese final" in result.json()["detail"]
    assert "ANV8D-" in result.json()["detail"]


@pytest.mark.parametrize(("page_count", "suffix", "canonical"), [
    (4, "CAFÉ", "CAFE"),
    (7, "SAU\u0301DE", "SAUDE"),
])
def test_luna_normaliza_id_e_vinculos_sem_alterar_evidencia(monkeypatch, page_count, suffix, canonical):
    calls = []
    page = (page_count + 1) // 2
    original_id = f"ANV8-P{page}-{suffix}"
    expected_id = f"ANV8-P{page}-{canonical}"
    markdown = source(page_count).replace(f"Evento A{page}\n", f"Evento A{page}\n{original_id}\n")

    def request(messages, *_, **_options):
        data = json.loads(messages[-1]["content"])
        calls.append(data.get("paginas_alvo"))
        if "partes" in data:
            record, = data["partes"][0]["registros"]
            assert record["id"] == expected_id
            assert record["ressalvas"] == [{"pagina": page, "trecho_literal": original_id}]
            inventory = data["partes"][0]["reconciliacao_anexos"]
            assert inventory[0]["unidades_fonte"][0]["ids_eventos"] == [expected_id]
            return {"sintese": [{"texto": "Síntese das análises.", "ids_eventos": [original_id]}]}
        targets = data["paginas_alvo"]
        if 1 not in targets:
            return response(targets)
        record = full_record(page)
        record["id"] = original_id
        record["ressalvas"] = [{"pagina": page, "trecho_literal": original_id}]
        return response(targets, [record])

    monkeypatch.setattr(luna, "_request", request)
    result = _client(monkeypatch).post("/v1/analyze-anvisa-v8", json=_payload(markdown),
                                     headers={"X-Internal-Token": "token-sintetico"})
    assert result.status_code == 200, result.text
    assert calls == [list(range(1, page + 1)), list(range(page + 1, page_count + 1)), None]
    with ZipFile(io.BytesIO(base64.b64decode(result.json()["bundle_base64"]))) as bundle:
        coverage = json.loads(bundle.read("cobertura_anvisa_v8.json"))
        assert coverage["sintese"][0]["ids_eventos"] == [expected_id]
        assert PdfReader(io.BytesIO(bundle.read("relatorio_anvisa_v8.pdf"))).pages


@pytest.mark.parametrize("wrong_page", [False, True])
def test_luna_rejeita_colisao_ao_normalizar_identificadores(monkeypatch, diagnostics_root, wrong_page):
    def request(messages, *_, **_options):
        targets = json.loads(messages[-1]["content"])["paginas_alvo"]
        if wrong_page:
            return response(targets, [{**full_record(2), "id": "ANV8-P1-A"}, full_record(2)])
        return response(targets, [{**full_record(1), "id": "ANV8-P1-CAFÉ"},
                                  {**full_record(1), "id": "ANV8-P1-CAFE"}])

    monkeypatch.setattr(luna, "_request", request)
    result = _client(monkeypatch).post("/v1/analyze-anvisa-v8", json=_payload(source(4)),
                                     headers={"X-Internal-Token": "token-sintetico"})
    assert result.status_code == 422
    path, = diagnostics_root.rglob("ANV8D-*.json")
    assert json.loads(path.read_text())["falha"]["motivo"] == "id_colisao_normalizacao"


@pytest.mark.parametrize("origins", [[2], [2, 3]])
def test_luna_corrige_pagina_do_id_somente_com_origem_unica_evidenciada(monkeypatch, diagnostics_root, origins):
    calls = []

    def request(messages, *_, **_options):
        data = json.loads(messages[-1]["content"])
        calls.append(data.get("paginas_alvo"))
        if "partes" in data:
            part = data["partes"][0]
            assert [record["id"] for record in part["registros"]] == ["ANV8-P2-A"]
            assert part["reconciliacao_anexos"][0]["unidades_fonte"][0]["ids_eventos"] == ["ANV8-P2-A"]
            return {"sintese": [{"texto": "Ficha consolidada.", "ids_eventos": ["ANV8-P2-A"]}]}
        targets = data["paginas_alvo"]
        if 1 not in targets:
            return response(targets)
        record = full_record(2)
        record.update(id="ANV8-P1-A", paginas_origem=origins)
        return response(targets, [record])

    monkeypatch.setattr(luna, "_request", request)
    result = _client(monkeypatch).post("/v1/analyze-anvisa-v8", json=_payload(source(6)),
                                     headers={"X-Internal-Token": "token-sintetico"})
    if len(origins) > 1:
        assert result.status_code == 422 and calls == [[1, 2, 3]]
        path, = diagnostics_root.rglob("ANV8D-*.json")
        assert json.loads(path.read_text())["falha"]["motivo"] == "pagina_id_ausente_origem"
        return
    assert result.status_code == 200, result.text
    assert calls == [[1, 2, 3], [4, 5, 6], None]
    assert PdfReader(io.BytesIO(base64.b64decode(result.json()["report_pdf_base64"]))).pages


def test_luna_nao_presume_revisao_de_inventario_sem_estado_nem_pendencias(monkeypatch, diagnostics_root):
    def request(messages, *_, **_options):
        targets = json.loads(messages[-1]["content"])["paginas_alvo"]
        result = response(targets)
        result["reconciliacao_anexos"][0].pop("estado_revisao")
        return result

    monkeypatch.setattr(luna, "_request", request)
    result = _client(monkeypatch).post("/v1/analyze-anvisa-v8", json=_payload(source(4)),
                                     headers={"X-Internal-Token": "token-sintetico"})
    assert result.status_code == 422
    path, = diagnostics_root.rglob("ANV8D-*.json")
    assert json.loads(path.read_text())["falha"]["motivo"] == "inventario_nao_revisado"


@pytest.mark.parametrize("pending_part", [1, 2])
def test_luna_consolida_pedido_de_pagina_de_contexto_ja_enviada(monkeypatch, pending_part):
    calls = []
    ranges = [list(range(1, 5)), list(range(5, 9))]
    context_pages = [5, 4]

    def request(messages, *_, **_options):
        data = json.loads(messages[-1]["content"])
        calls.append(data)
        if "partes" in data:
            assert [part["paginas"][0]["pagina"] for part in data["partes"]] == [1, 5]
            pending = data["partes"][pending_part - 1]
            assert all(row["estado"] == "pendente" for row in pending["paginas"])
            assert pending["registros"] == []
            work, = data["pendencias"]
            assert work["parte"] == pending_part
            assert work["paginas_alvo"] == ranges[pending_part - 1]
            assert context_pages[pending_part - 1] in work["paginas_contexto"]
            return {"complementos": [{"parte": pending_part, **response(work["paginas_alvo"])}],
                    "sintese": []}
        number = len(calls)
        targets = data["paginas_alvo"]
        assert targets == ranges[number - 1]
        if number == pending_part:
            return {"contexto_necessario": [context_pages[number - 1]]}
        return response(targets)

    monkeypatch.setattr(luna, "_request", request)
    result = _client(monkeypatch).post("/v1/analyze-anvisa-v8", json=_payload(source(8)),
                                     headers={"X-Internal-Token": "token-sintetico"})
    assert result.status_code == 200, result.text
    assert len(calls) == 3
    assert calls[0]["paginas_enviadas"] == list(range(1, 7))
    assert calls[0]["paginas_contexto"] == [5, 6]
    assert calls[1]["paginas_contexto"] == [3, 4]
    with ZipFile(io.BytesIO(base64.b64decode(result.json()["bundle_base64"]))) as bundle:
        coverage = json.loads(bundle.read("cobertura_anvisa_v8.json"))
        assert [row["pagina"] for row in coverage["paginas"] if row["estado"] == "analisada"] == list(range(1, 9))
        assert PdfReader(io.BytesIO(bundle.read("relatorio_anvisa_v8.pdf"))).pages


@pytest.mark.parametrize(("case", "reason"), [
    ("revisao_integral", None),
    ("referencia_de_outro_complemento", "referencia_campo_invalida"),
    ("complementos_vazios", "complementos_invalidos"),
    ("pagina_pendente", "cobertura_pagina_invalida"),
    ("impedimento_tecnico", "consolidacao_pendente"),
    ("impedimento_motivo_detalhado", "consolidacao_pendente"),
    ("impedimento_motivo_excessivo", "impedimentos_invalidos"),
    ("impedimento_fora_da_parte", "impedimentos_invalidos"),
    ("impedimento_com_sintese", "impedimentos_invalidos"),
])
def test_luna_consolidacao_exige_fechamento_e_isola_complementos(monkeypatch, diagnostics_root, case, reason):
    calls = []
    expanded = []

    def request(messages, *_, schema, **_options):
        data = json.loads(messages[-1]["content"])
        targets = data.get("paginas_alvo")
        calls.append(targets)
        if targets is not None:
            assert schema["properties"]["paginas"]["items"]["properties"]["estado"]["enum"] == ["analisada", "pendente"]
            return {"contexto_necessario": targets}
        props = schema["properties"]
        assert set(props) == {"sintese", "complementos"} and schema["additionalProperties"] is False
        complements_schema = props["complementos"]
        assert complements_schema["minItems"] == complements_schema["maxItems"] == len(data["pendencias"])
        supplement = complements_schema["items"]["properties"]
        page_schema = supplement["paginas"]["items"]["properties"]
        assert page_schema["estado"]["enum"] == ["analisada", "pendente"]
        assert page_schema["observacao"]["maxLength"] == luna.OBSERVATION_LIMIT
        inventory = supplement["reconciliacao_anexos"]["items"]["properties"]
        review = supplement["registros"]["items"]["anyOf"][0]["properties"]["conferencia_integridade"]["properties"]
        assert inventory["estado_revisao"]["enum"] == review["estado"]["enum"] == ["revisada", "pendente"]
        if case == "complementos_vazios":
            return {"complementos": [], "sintese": []}
        if case.startswith("impedimento_"):
            page = 3 if case == "impedimento_fora_da_parte" else 1
            summary = [{"texto": "Síntese parcial indevida."}] if case == "impedimento_com_sintese" else []
            detail = "Fim da unidade ausente na fonte enviada."
            if case == "impedimento_motivo_detalhado":
                detail += " A última página termina no meio da unidade, antes da decisão e do limite final que devem ser conferidos."
            if case == "impedimento_motivo_excessivo":
                detail = "x" * (luna.IMPEDIMENT_REASON_LIMIT + 1)
            return {"impedimentos": [{"parte": 1, "paginas": [page], "motivo": detail}],
                    "complementos": [], "sintese": summary}
        complements = []
        for pending in data["pendencias"]:
            number, pages = pending["parte"], pending["paginas_alvo"]
            record = full_record(pages[0], "A")
            field = record["ato"]
            expanded.append(dict(record, peticoes=[{"motivo": field}]))
            record["peticoes"] = [{"motivo": {"$campo": "C1"}}]
            local_key = "C2" if case == "referencia_de_outro_complemento" and number == 2 else "C1"
            complements.append(dict(response(pages, [record]), parte=number, campos_compartilhados={local_key: field}))
        if case == "pagina_pendente":
            complements[0]["paginas"][0]["estado"] = "pendente"
        return {"complementos": complements,
                "sintese": [{"texto": "Petições conferidas.", "ids_eventos": [record["id"] for record in expanded]}]}

    monkeypatch.setattr(luna, "_request", request)
    result = _client(monkeypatch).post("/v1/analyze-anvisa-v8", json=_payload(source(4)),
                                      headers={"X-Internal-Token": "token-sintetico"})
    assert calls == [[1, 2], [3, 4], None]
    if reason is None:
        assert result.status_code == 200, result.text
        with ZipFile(io.BytesIO(base64.b64decode(result.json()["bundle_base64"]))) as bundle:
            assert [json.loads(line) for line in bundle.read("dados_anvisa_v8.jsonl").splitlines()] == expanded
            assert bundle.read("relatorio_anvisa_v8.pdf").startswith(b"%PDF-")
    else:
        assert result.status_code == 422, result.text
        assert "report_pdf_base64" not in result.json()
        path, = diagnostics_root.rglob("ANV8D-*.json")
        diagnostic = json.loads(path.read_text())
        assert diagnostic["falha"]["motivo"] == reason
        if case == "pagina_pendente":
            assert len(diagnostic["resposta_rejeitada"]["complementos"]) == 2


@pytest.mark.parametrize("requested", [[8], [99], [True], ["5"]])
def test_luna_rejeita_pedido_de_contexto_que_nao_foi_enviado(monkeypatch, diagnostics_root, requested):
    calls = []

    def request(messages, *_, **_options):
        calls.append(messages)
        return {"contexto_necessario": requested}

    monkeypatch.setattr(luna, "_request", request)
    result = _client(monkeypatch).post("/v1/analyze-anvisa-v8", json=_payload(source(8)),
                                     headers={"X-Internal-Token": "token-sintetico"})
    assert result.status_code == 422 and len(calls) == 1
    path, = diagnostics_root.rglob("ANV8D-*.json")
    assert json.loads(path.read_text())["falha"]["motivo"] == "luna_contexto_ou_impedimento"


@pytest.mark.parametrize("scenario", ["valida", "sobreposicao_no_complemento", "id_compartilhado",
                                       "limite_ambiguo", "sobreposicao_original", "paginas_omitidas",
                                       "referencia_exata_no_complemento"])
def test_luna_preserva_bloco_fechado_na_pagina_de_fronteira(monkeypatch, diagnostics_root, scenario):
    calls = []
    exact_new_limit = scenario == "referencia_exata_no_complemento"
    record = full_record(8, "C" if exact_new_limit else "B")
    identifier = record["id"]
    text = source(12)
    if scenario == "limite_ambiguo" or exact_new_limit:
        text = text.replace("Evento C8\n", "Evento C8\nEvento B8\n")
    overlapping = scenario in {"sobreposicao_no_complemento", "paginas_omitidas"}
    preserve = overlapping or scenario == "valida" or exact_new_limit
    closed_pages = list(range(8, 10 if scenario == "paginas_omitidas" else 13))
    closed_start = "P8-L4" if exact_new_limit else "P8-L3"
    closed_end = f"P{closed_pages[-1]}-L4"

    def request(messages, *_, **_options):
        data = json.loads(messages[-1]["content"])
        targets = data.get("paginas_alvo")
        calls.append(targets)
        if targets == list(range(1, 7)):
            return response(targets)
        if targets == list(range(7, 13)):
            result = response(targets, [record])
            for row in result["paginas"][:2]:
                row["estado"] = "pendente"
            open_block = response([7, 8])["reconciliacao_anexos"][0]
            open_block.update(estado_revisao="pendente", pendencias=["Conferir a unidade inicial."],
                              limites={"inicio": "P7-L2", "fim": "P8-L3" if scenario == "sobreposicao_original"
                                       else "P8-L2"})
            if scenario == "id_compartilhado":
                open_block["unidades_fonte"][0]["ids_eventos"] = [identifier]
            closed = response(closed_pages, [record])["reconciliacao_anexos"][0]
            closed["limites"]["inicio"] = closed_start
            result["reconciliacao_anexos"] = [open_block, closed]
            return result

        work, = data["pendencias"]
        assert work["parte"] == 2
        assert "## Página 8\n[P8-L2] Evento A8\n[P8-L3] Evento B8" in work["markdown_documental"]
        if preserve:
            assert work["paginas_alvo"] == [7, 8]
            assert work["paginas_enviadas"] == list(range(5, 11))
            assert work["inventario_preservado"] == [{
                "paginas": closed_pages, "limites": {"inicio": closed_start, "fim": closed_end},
                "ids_eventos": [identifier],
            }]
            supplement = response([7, 8])
            addition = supplement["reconciliacao_anexos"][0]
            addition["limites"]["fim"] = "P8-L3" if overlapping or exact_new_limit else "P8-L2"
            if scenario == "paginas_omitidas":
                addition["paginas"] = [7, 10]
                addition["limites"]["fim"] = "P10-L4"
        else:
            assert work["paginas_alvo"] == list(range(7, 13))
            assert "inventario_preservado" not in work
            supplement = response(work["paginas_alvo"], [record])
            supplement["registros"] = []  # O registro revisado permanece válido e segue vinculado.
        return {"complementos": [dict(supplement, parte=2)],
                "sintese": [{"texto": "Evento conferido na fonte.", "ids_eventos": [identifier]}]}

    monkeypatch.setattr(luna, "_request", request)
    result = _client(monkeypatch).post("/v1/analyze-anvisa-v8", json=_payload(text),
                                      headers={"X-Internal-Token": "token-sintetico"})
    assert calls == [list(range(1, 7)), list(range(7, 13)), None]
    if overlapping:
        assert result.status_code == 422, result.text
        path, = diagnostics_root.rglob("ANV8D-*.json")
        assert json.loads(path.read_text())["falha"]["motivo"] == "sobreposicao_inventario_preservado"
        assert "report_pdf_base64" not in result.json()
        return
    assert result.status_code == 200, result.text
    with ZipFile(io.BytesIO(base64.b64decode(result.json()["bundle_base64"]))) as bundle:
        assert json.loads(bundle.read("dados_anvisa_v8.jsonl")) == record
        coverage = json.loads(bundle.read("cobertura_anvisa_v8.json"))
        assert all(row["estado"] == "analisada" for row in coverage["paginas"])
        if preserve:
            closed, = [block for block in coverage["reconciliacao_anexos"] if block["paginas"] == closed_pages]
            assert closed["limites"]["inicio"] == {"pagina": 8,
                                                    "trecho_literal": "Evento C8" if exact_new_limit else "Evento B8"}
            assert closed["unidades_fonte"][0]["ids_eventos"] == [identifier]
        assert PdfReader(io.BytesIO(bundle.read("relatorio_anvisa_v8.pdf"))).pages


@pytest.mark.parametrize("separate_blocks", [False, True])
def test_luna_reduz_revisao_ao_trecho_pendente_quando_os_limites_sao_distintos(monkeypatch, separate_blocks):
    ranges = [list(range(1, 5)), list(range(5, 9))]
    calls = []
    records = [full_record(n, "B" if n == 2 else "A") for n in ranges[0]]
    draft = full_record(2, "B", pending=True)
    left = response([1, 2], records[:1])["reconciliacao_anexos"][0]
    left["limites"]["fim"] = "P2-L2"
    right = response([2, 3, 4], records[2:])["reconciliacao_anexos"][0]
    right["limites"]["inicio"] = "P2-L4"

    def request(messages, *_, schema, **_options):
        data = json.loads(messages[-1]["content"])
        targets = data.get("paginas_alvo")
        calls.append(targets)
        if targets is not None:
            assert any(luna.ANALYSIS_INSTRUCTIONS == msg["content"] for msg in messages[:-1])
            rules = schema["properties"]["reconciliacao_anexos"]["items"]["anyOf"]
            assert [rule["properties"] for rule in rules] == [
                {"estado_revisao": {"enum": ["revisada"]}, "pendencias": {"maxItems": 0}},
                {"estado_revisao": {"enum": ["pendente"]}, "pendencias": {"minItems": 1}},
            ]
            if targets == ranges[1]:
                return response(targets)
            initial = response(targets, [records[0], draft, *records[2:]])
            initial["paginas"][1]["estado"] = "pendente"
            note = {"pendencias": ["Conferir a petição localizada na segunda linha textual da página 2."]}
            if separate_blocks:
                pending = response([2], [draft])["reconciliacao_anexos"][0]
                pending.update(estado_revisao="pendente", limites={"inicio": "P2-L3", "fim": "P2-L3"}, **note)
                initial["reconciliacao_anexos"] = [left, pending, right]
            else:
                initial["reconciliacao_anexos"][0].update(**note)
            return initial

        work, = data["pendencias"]
        affected = [2] if separate_blocks else ranges[0]
        assert work["paginas_alvo"] == affected
        supplement = response(affected, records if not separate_blocks else [records[1]])
        supplement["registros"] = [records[1]]
        if separate_blocks:
            assert len(work["inventario_preservado"]) == 2
            assert "[P2-L3] Evento B2" in work["markdown_documental"]
            supplement["reconciliacao_anexos"][0]["limites"] = {"inicio": "P2-L3", "fim": "P2-L3"}
        else:
            assert "inventario_preservado" not in work
        return {"complementos": [dict(supplement, parte=1)],
                "sintese": [{"texto": "Eventos conferidos.", "ids_eventos": [r["id"] for r in records]}]}

    monkeypatch.setattr(luna, "_request", request)
    result = _client(monkeypatch).post("/v1/analyze-anvisa-v8", json=_payload(source(8)),
                                      headers={"X-Internal-Token": "token-sintetico"})
    assert calls == [*ranges, None]
    assert result.status_code == 200, result.text
    with ZipFile(io.BytesIO(base64.b64decode(result.json()["bundle_base64"]))) as bundle:
        restored = [json.loads(line) for line in bundle.read("dados_anvisa_v8.jsonl").splitlines()]
        assert {record["id"]: record for record in restored} == {record["id"]: record for record in records}
        assert bundle.read("relatorio_anvisa_v8.pdf").startswith(b"%PDF-")


@pytest.mark.parametrize("completion", ["valida", "cobertura_pendente", "ficha_preservada_duplicada"])
def test_luna_fecha_54_paginas_pendentes_na_terceira_chamada(monkeypatch, diagnostics_root, completion):
    calls = []
    first = list(range(1, 100))
    second = list(range(100, 199))
    # Simula faixas salvas no formato anterior ao limite de 50 páginas.
    monkeypatch.setattr(luna, "_luna_analysis_ranges", lambda pages: [first, second])
    pending = list(range(114, 168))
    summary = "As duas faixas foram consolidadas após conferência da fonte."

    def request(messages, *_, **_options):
        data = json.loads(messages[-1]["content"])
        calls.append(data)
        if len(calls) == 1:
            assert data["paginas_alvo"] == first
            assert [page for group in data["grupos_revisao"] for page in group] == first
            return response(first, [full_record(1)])
        if len(calls) == 2:
            assert data["paginas_alvo"] == second
            assert [page for group in data["grupos_revisao"] for page in group] == second
            draft = full_record(167)
            draft["ato"]["evidencias"][0]["trecho_literal"] = "Citação incorreta."
            result = response(second, [full_record(114), draft])
            for row in result["paginas"]:
                if row["pagina"] in pending:
                    row.update(estado="pendente", observacao="Inventário integral pendente.")
            reopened = response(pending, [full_record(114), draft])["reconciliacao_anexos"][0]
            reopened.pop("estado_revisao")
            reopened["pendencias"] = ["Conferência das unidades incompleta."]
            result["reconciliacao_anexos"] = [
                response(list(range(100, 114)))["reconciliacao_anexos"][0],
                reopened,
                response(list(range(168, 199)))["reconciliacao_anexos"][0],
            ]
            return result
        assert len(calls) == 3
        assert [part["paginas"][0]["pagina"] for part in data["partes"]] == [1, 100]
        work, = data["pendencias"]
        assert work["parte"] == 2 and work["paginas_alvo"] == pending
        assert work["grupos_revisao"] == [pending[start:start + 6] for start in range(0, len(pending), 6)]
        assert "## Página 114\n[P114-L2] Evento A114" in work["markdown_documental"]
        assert "## Página 100\n" not in work["markdown_documental"]
        assert data["partes"][1]["registros"] == [full_record(114)]
        supplement = response(pending, [full_record(114), {**full_record(167), "id": "ANV8-P166-A"}])
        supplement["registros"][-1]["ato"]["evidencias"] = [{"trecho_ref": {"inicio": "P167-L2"}}]
        if completion != "ficha_preservada_duplicada":
            supplement["registros"].pop(0)
        if completion == "cobertura_pendente":
            supplement["paginas"][0]["estado"] = "pendente"
        return {
            "complementos": [{"parte": 2, **supplement}],
            "sintese": [{"texto": summary, "ids_eventos": ["ANV8-P1-A", "ANV8-P114-A", "ANV8-P166-A"]}],
        }

    monkeypatch.setattr(luna, "_request", request)
    result = _client(monkeypatch, provider="openai").post(
        "/v1/analyze-anvisa-v8", json=_payload(source(198)),
        headers={"X-Internal-Token": "token-sintetico"},
    )
    assert len(calls) == 3
    if completion != "valida":
        assert result.status_code == 422
        assert "consolidação final" in result.json()["detail"]
        assert "report_pdf_base64" not in result.json()
        path, = diagnostics_root.rglob("ANV8D-*.json")
        failure = json.loads(path.read_text())["falha"]
        expected = "cobertura_pagina_invalida" if completion == "cobertura_pendente" else "id_duplicado"
        assert failure["motivo"] == expected
        return
    assert result.status_code == 200, result.text
    assert len(calls) == result.json()["report_context"]["analysis_checkpoint"]["chamadas"] == 3
    with ZipFile(io.BytesIO(base64.b64decode(result.json()["bundle_base64"]))) as bundle:
        coverage = json.loads(bundle.read("cobertura_anvisa_v8.json"))
        assert [row["pagina"] for row in coverage["paginas"]] == list(range(1, 199))
        assert all(row["estado"] == "analisada" for row in coverage["paginas"])
        assert all(block["estado_revisao"] == "revisada" for block in coverage["reconciliacao_anexos"])
        assert coverage["totais_por_destino"] == {"incluido": 3}
        assert coverage["sintese"][0]["ids_eventos"] == ["ANV8-P1-A", "ANV8-P114-A", "ANV8-P167-A"]
        assert (bundle.read("relatorio_anvisa_v8.pdf") == base64.b64decode(result.json()["report_pdf_base64"]))
        pdf = PdfReader(io.BytesIO(bundle.read("relatorio_anvisa_v8.pdf")))
        assert summary in " ".join(" ".join(page.extract_text().split()) for page in pdf.pages)


def test_luna_de_uma_pagina_consolida_sem_fichas(monkeypatch):
    calls = []

    def request(messages, *_, **_options):
        data = json.loads(messages[-1]["content"])
        calls.append(data)
        return {"sintese": []} if "partes" in data else response([1])

    monkeypatch.setattr(luna, "_request", request)
    result = _client(monkeypatch).post("/v1/analyze-anvisa-v8", json=_payload(source()),
                                     headers={"X-Internal-Token": "token-sintetico"})
    assert result.status_code == 200, result.text
    assert result.json()["report_context"]["analysis_checkpoint"]["chamadas"] == 2
    assert calls[0]["paginas_alvo"] == [1] and len(calls[1]["partes"]) == 1


def test_openai_local_exige_a_propria_chave(monkeypatch):
    client = _client(monkeypatch, provider="openai")
    monkeypatch.delenv("OPENAI_API_KEY")
    result = client.post("/v1/analyze-anvisa-v8", json=_payload(source(2)),
                         headers={"X-Internal-Token": "token-sintetico"})
    assert result.status_code == 503
    assert "OPENAI_API_KEY" in result.json()["detail"]


def test_luna_bloqueia_protocolo_com_checkpoint_terra(monkeypatch):
    text = source(8)
    with checkpoint(text) as saved:
        saved.save({"completed": [{"lote": n} for n in range(26)]})
    before = saved.path.read_bytes()
    monkeypatch.setattr(luna, "_request", lambda *_: (_ for _ in ()).throw(AssertionError("Luna não pode ser chamado.")))
    result = _client(monkeypatch).post("/v1/analyze-anvisa-v8", json=_payload(text),
                                      headers={"X-Internal-Token": "token-sintetico"})
    assert result.status_code == 409
    assert saved.path.read_bytes() == before


def test_esquema_luna_exige_ficha_completa_e_ids_do_inventario():
    props = luna.output_schema()["properties"]
    full = props["registros"]["items"]["anyOf"][0]
    assert len(full["required"]) == 18
    assert v.FIELDS | v.ARRAYS | {"justificativa_destino", "conferencia_integridade"} <= set(full["required"])
    unit = props["reconciliacao_anexos"]["items"]["properties"]["unidades_fonte"]["items"]
    assert unit["required"] == ["ids_eventos"]
    assert props["paginas"]["items"]["properties"]["observacao"]["maxLength"] == 96

def test_consolidacao_luna_em_tres_faixas_preserva_fichas_no_servidor():
    records = [full_record(page) for page in (1, 2, 3)]
    parts = [([{"pagina": page, "estado": "analisada"}], [record], [], 0)
             for page, record in enumerate(records, 1)]

    def request(messages, schema):
        data = json.loads(messages[-1]["content"])
        for page, (part, record) in enumerate(zip(data["partes"], records), 1):
            assert part["paginas"] == [page]
            assert set(part["registros"][0]) == {"id", "destino", "categoria", "ato", "decisao", "objeto"}
            assert part["registros"][0]["id"] == record["id"]
        assert "inventário pertinente" in messages[-2]["content"]
        return {"sintese": [{"texto": "Síntese.", "ids_eventos": [records[0]["id"]]}]}

    result, summary = luna._consolidate(parts, [[1], [2], [3]], {}, [], request, None)
    assert result is parts
    assert summary == [{"texto": "Síntese.", "ids_eventos": [records[0]["id"]]}]


@pytest.mark.parametrize("total", [1, 50, 51, 100, 101, 279])
def test_luna_limita_faixas_a_cinquenta_paginas_alvo(total):
    pages = {page: f"Página {page}" for page in range(1, total + 1)}
    ranges = luna._luna_analysis_ranges(pages)
    assert all(1 <= len(targets) <= 50 for targets in ranges)
    assert [page for targets in ranges for page in targets] == list(pages)
    if total == 279:
        assert [len(targets) for targets in ranges] == [50, 50, 50, 50, 50, 29]

def test_luna_adia_ficha_exclusiva_do_contexto_sem_duplicar_na_fronteira():
    context = {"id": "ANV8-P101-bio1", "paginas_origem": [101]}
    crossing = {"id": "ANV8-P100-outro", "paginas_origem": [100, 101]}
    response = {"registros": [context, crossing], "reconciliacao_anexos": []}
    assert luna._defer_context_records(response, [99, 100], {99, 100, 101, 102}, {}) == [
        {"id": "ANV8-P101-bio1", "pagina": 101},
    ]
    owner = {"registros": [context], "reconciliacao_anexos": []}
    assert luna._defer_context_records(owner, [101, 102], {99, 100, 101, 102}, {}) == []
    assert response["registros"] + owner["registros"] == [crossing, context]

def test_luna_continua_outra_faixa_e_entrega_pdf_com_ressalvas(monkeypatch):
    calls = []
    monkeypatch.setenv("ANVISA_LUNA_CONCLUIR_COM_RESSALVAS", "true")

    def request(messages, *args, **kwargs):
        targets = json.loads(messages[-1]["content"])["paginas_alvo"]
        calls.append(targets)
        if targets == [1, 2]:
            invalid = full_record(2)
            invalid["ato"]["evidencias"][0]["trecho_literal"] = "Trecho inexistente."
            return response(targets, [full_record(1), invalid])
        return response(targets, [full_record(3)])

    monkeypatch.setattr(luna, "_request", request)
    result = _client(monkeypatch).post("/v1/analyze-anvisa-v8", json=_payload(source(4)),
                                       headers={"X-Internal-Token": "token-sintetico"})
    assert result.status_code == 200, result.text
    data = result.json()
    assert calls == [[1, 2], [3, 4]]
    assert data["com_ressalvas"]
    assert data["report_context"]["pdf"]["fichas_no_pdf"] == 2
    assert "Ficha ANV8-P2-A" not in data["report_markdown"]
    assert "Fonte p. 2 —" in data["report_markdown"]
    assert len(PdfReader(io.BytesIO(base64.b64decode(data["report_pdf_base64"]))).pages) <= 25


def test_luna_reduz_lotes_densos_sem_perder_paginas():
    pages = {page: ("| dado | valor |\n" * 350 if 95 <= page <= 105 else "Texto.")
             for page in range(1, 145)}
    ranges = luna._luna_analysis_ranges(pages)
    assert [page for targets in ranges for page in targets] == list(pages)
    assert len(ranges) > 3
    assert max(map(len, ranges)) <= 50


def test_luna_isola_citacao_sem_prova_e_aceita_intervalo_literal_de_fronteira():
    pages = {99: "Cabeçalho do ato.\n", 100: "Continuação do ato.\n"}
    references = {"P99-L1": (99, 1, "Cabeçalho do ato."),
                  "P100-L1": (100, 1, "Continuação do ato.")}
    valid = {"id": "ANV8-P100-A", "paginas_origem": [100],
             "evidencias": [{"trecho_ref": {"inicio": "P99-L1", "fim": "P100-L1"}}]}
    invalid = {"id": "ANV8-P100-B", "paginas_origem": [100],
               "evidencias": [{"pagina": 99, "trecho_literal": "Cabeçalho do ato."}]}
    result = {"registros": [valid, invalid], "paginas": [{"pagina": 100, "estado": "analisada"}],
              "reconciliacao_anexos": []}
    issues = luna._isolate_invalid_citations(result, [100], {99, 100}, pages, references)
    assert [issue["registro_id"] for issue in issues] == ["ANV8-P100-B"]
    assert [record["id"] for record in result["registros"]] == ["ANV8-P100-A"]
    assert result["registros"][0]["paginas_origem"] == [99, 100]
    assert result["registros"][0]["evidencias"] == [
        {"pagina": 99, "trecho_literal": "Cabeçalho do ato."},
        {"pagina": 100, "trecho_literal": "Continuação do ato."},
    ]
    assert result["paginas"][0]["estado"] == "pendente"


def test_luna_truncamento_posterior_preserva_fichas_e_pdf(monkeypatch):
    monkeypatch.setenv("ANVISA_LUNA_CONCLUIR_COM_RESSALVAS", "true")
    calls = []

    def request(messages, *args, **kwargs):
        targets = json.loads(messages[-1]["content"])["paginas_alvo"]
        calls.append(targets)
        if targets == [1, 2]:
            return response(targets, [full_record(1)])
        raise v.AnvisaOutputLimit("Resposta salva incompleta.")

    monkeypatch.setattr(luna, "_request", request)
    result = _client(monkeypatch).post("/v1/analyze-anvisa-v8", json=_payload(source(4)),
                                       headers={"X-Internal-Token": "token-sintetico"})
    assert result.status_code == 200, result.text
    data = result.json()
    assert calls == [[1, 2], [3, 4]]
    assert data["com_ressalvas"]
    assert data["report_context"]["pdf"]["fichas_no_pdf"] == 1
    assert "Fonte pp. 3–4" in data["report_markdown"]
    assert len(PdfReader(io.BytesIO(base64.b64decode(data["report_pdf_base64"]))).pages) <= 25


def test_luna_checkpoint_retoma_so_pendencia_e_preserva_ficha(monkeypatch):
    monkeypatch.setenv("ANVISA_LUNA_CONCLUIR_COM_RESSALVAS", "true")
    monkeypatch.setattr(luna, "_luna_analysis_ranges", lambda pages: [[1], [2], [3]])
    calls = []
    approved = full_record(2)

    def request(messages, *args, **kwargs):
        data = json.loads(messages[-1]["content"])
        targets = data.get("paginas_alvo")
        calls.append(targets)
        if targets is None:
            return {"sintese": [{"texto": "Fichas conferidas.", "ids_eventos": ["ANV8-P1-A"]}]}
        if targets == [2] and "ids_fichas_preservadas" in data:
            assert data["ids_fichas_preservadas"] == ["ANV8-P2-A"]
            return response(targets, [full_record(2), dict(full_record(2), id="ANV8-P2-ALIAS"),
                                      full_record(2, suffix="B")])
        result = response(targets, [full_record(targets[0])])
        if targets == [2]:
            result["paginas"][0].update(estado="pendente", observacao="Inventário em conferência.")
        return result

    monkeypatch.setattr(luna, "_request", request)
    client = _client(monkeypatch)
    payload = _payload(source(3))
    headers = {"X-Internal-Token": "token-sintetico"}
    first = client.post("/v1/analyze-anvisa-v8", json=payload, headers=headers)
    assert first.status_code == 200, first.text
    assert first.json()["com_ressalvas"]
    assert calls == [[1], [2], [3]]
    calls.clear()
    payload["resume_luna_pending"] = True
    second = client.post("/v1/analyze-anvisa-v8", json=payload, headers=headers)
    assert second.status_code == 200, second.text
    result = second.json()
    assert not result["com_ressalvas"]
    assert calls == [[2], None]
    assert result["report_context"]["analysis_checkpoint"]["lotes_reutilizados"] == 3
    with ZipFile(io.BytesIO(base64.b64decode(result["bundle_base64"]))) as bundle:
        records = [json.loads(row) for row in bundle.read("dados_anvisa_v8.jsonl").splitlines()]
    assert {r["id"] for r in records} == {"ANV8-P1-A", approved["id"], "ANV8-P2-B", "ANV8-P3-A"}
    assert len(records) == 4
    assert 1 <= len(PdfReader(io.BytesIO(base64.b64decode(result["report_pdf_base64"])), strict=True).pages) <= 25
    calls.clear()
    third = client.post("/v1/analyze-anvisa-v8", json=payload, headers=headers)
    assert third.status_code == 200, third.text
    assert calls == []


def test_luna_rejeita_retomada_sem_checkpoint(monkeypatch):
    monkeypatch.setenv("ANVISA_LUNA_CONCLUIR_COM_RESSALVAS", "true")
    monkeypatch.setattr(luna, "_request", lambda *a, **kw: pytest.fail("Retomada sem checkpoint não pode chamar o modelo."))
    payload = dict(_payload(source(1)), resume_luna_pending=True)
    result = _client(monkeypatch).post("/v1/analyze-anvisa-v8", json=payload,
                                       headers={"X-Internal-Token": "token-sintetico"})
    assert result.status_code == 409


def test_luna_checkpoint_sobrevive_a_falha_em_lote_posterior(monkeypatch):
    monkeypatch.setenv("ANVISA_LUNA_CONCLUIR_COM_RESSALVAS", "true")
    monkeypatch.setattr(luna, "_luna_analysis_ranges", lambda pages: [[1], [2]])
    calls = []
    blocked = True

    def request(messages, *args, **kwargs):
        targets = json.loads(messages[-1]["content"]).get("paginas_alvo")
        calls.append(targets)
        if targets is None:
            return {"sintese": [{"texto": "Fichas conferidas.", "ids_eventos": ["ANV8-P1-A"]}]}
        if blocked and targets == [2]:
            raise v.AnvisaError("IA: falha de transporte simulada.")
        return response(targets, [full_record(targets[0])])

    monkeypatch.setattr(luna, "_request", request)
    client = _client(monkeypatch)
    payload = _payload(source(2))
    headers = {"X-Internal-Token": "token-sintetico"}
    assert client.post("/v1/analyze-anvisa-v8", json=payload, headers=headers).status_code == 502
    assert calls == [[1], [2]]
    calls.clear()
    blocked = False
    result = client.post("/v1/analyze-anvisa-v8", json=payload, headers=headers)
    assert result.status_code == 200, result.text
    assert calls == [[2], None]
    assert result.json()["report_context"]["analysis_checkpoint"]["lotes_reutilizados"] == 1


@pytest.mark.parametrize(("owner_pending", "interrupted"), [(False, False), (True, False), (True, True)])
def test_luna_finaliza_pdf_quando_lote_vizinho_devolve_inventario_pendente(monkeypatch, owner_pending, interrupted):
    monkeypatch.setenv("ANVISA_LUNA_CONCLUIR_COM_RESSALVAS", "true")
    calls = []

    def request(messages, *args, **kwargs):
        data = json.loads(messages[-1]["content"])
        targets = data["paginas_alvo"]
        calls.append(targets)
        if targets == [1, 2]:
            assert 4 in data["paginas_contexto"]
            result = response(targets, [full_record(1), full_record(2)])
            result["reconciliacao_anexos"].append({
                "estado_revisao": "pendente", "paginas": [4],
                "limites": {"inicio": "P4-L2", "fim": "P4-L4"},
                "unidades_fonte": [{"ids_eventos": []}],
                "pendencias": ["Continuação ausente na fonte."],
            })
            return result
        if interrupted:
            raise v.AnvisaError("IA: interrupção simulada antes do lote responsável.")
        result = response(targets, [full_record(3)])
        result["reconciliacao_anexos"][0].update(paginas=[3], limites={"inicio": "P3-L2", "fim": "P3-L4"})
        if owner_pending:
            result["paginas"][1].update(estado="pendente", observacao="Continuação ausente na fonte.")
        return result

    monkeypatch.setattr(luna, "_request", request)
    client = _client(monkeypatch)
    payload = _payload(source(4))
    headers = {"X-Internal-Token": "token-sintetico"}
    if interrupted:
        failed = client.post("/v1/analyze-anvisa-v8", json=payload, headers=headers)
        assert failed.status_code == 502, failed.text
        interrupted = False
        expected = [[1, 2], [3, 4], [3, 4]]
    else:
        expected = [[1, 2], [3, 4]]
    result = client.post("/v1/analyze-anvisa-v8", json=payload, headers=headers)
    assert result.status_code == 200, result.text
    report = result.json()
    assert calls == expected
    assert report["com_ressalvas"]
    with ZipFile(io.BytesIO(base64.b64decode(report["bundle_base64"]))) as bundle:
        coverage = json.loads(bundle.read("cobertura_anvisa_v8.json"))
        records = [json.loads(line) for line in bundle.read("dados_anvisa_v8.jsonl").splitlines()]
        assert [row["pagina"] for row in coverage["ressalvas_de_cobertura"]] == [4]
        assert {r["id"] for r in records} == {"ANV8-P1-A", "ANV8-P2-A", "ANV8-P3-A"}
    pdf = PdfReader(io.BytesIO(base64.b64decode(report["report_pdf_base64"])), strict=True)
    assert 1 <= len(pdf.pages) <= 25
    assert "Concluído com ressalvas" in (pdf.pages[-1].extract_text() or "")
    assert "Concluído com ressalvas" not in (pdf.pages[0].extract_text() or "")


def test_luna_json_invalido_em_101_a_114_preserva_nove_lotes_e_103_fichas(monkeypatch, diagnostics_root):
    from infra.report_renderer import analysis_checkpoint

    monkeypatch.setenv("ANVISA_LUNA_CONCLUIR_COM_RESSALVAS", "true")
    ranges = [list(range(a, b + 1)) for a, b in
              [(1, 10), (11, 14), (15, 22), (23, 43), (44, 50), (51, 68),
               (69, 84), (85, 99), (100, 100), (101, 114), (115, 115)]]
    monkeypatch.setattr(luna, "_luna_analysis_ranges", lambda pages: ranges)
    calls = []
    real_request = luna._request

    def open_invalid(request, *, timeout):
        body = {"model": luna.MODEL, "choices": [
            {"finish_reason": "stop", "message": {"content": '{"paginas": ['}}]}
        return io.BytesIO(json.dumps(body).encode())

    monkeypatch.setattr(luna, "build_opener", lambda *_: SimpleNamespace(open=open_invalid))
    interrupted = True

    def request(messages, *args, **kwargs):
        targets = json.loads(messages[-1]["content"])["paginas_alvo"]
        calls.append(targets)
        if targets[0] == 101:
            if interrupted:
                raise v.AnvisaError("IA: interrupção sintética para gravar o checkpoint.")
            return real_request(messages, *args, **kwargs)
        records = [full_record(p) if p == targets[0] else
                   dict(full_record(p), destino="excluido") for p in targets if p <= 100]
        if targets[0] == 1:
            records.extend(full_record(p, suffix="B") for p in (1, 2, 3))
        return response(targets, records)

    monkeypatch.setattr(luna, "_request", request)
    client = _client(monkeypatch)
    payload = _payload(source(115))
    headers = {"X-Internal-Token": "token-sintetico"}
    assert client.post("/v1/analyze-anvisa-v8", json=payload, headers=headers).status_code == 502
    identity = luna.checkpoint_identity(payload["markdown_sha256"], 115, "openrouter")
    with analysis_checkpoint.AnalysisCheckpoint(identity, "protocolo-sintetico") as saved:
        before = saved.load()["parts"]
    assert len(before) == 9
    assert sum(len(part[1]) for part in before.values()) == 103

    interrupted = False
    calls.clear()
    result = client.post("/v1/analyze-anvisa-v8", json=payload, headers=headers)
    assert result.status_code == 200, result.text
    report = result.json()
    diagnostics_saved = [json.loads(path.read_bytes()) for path in diagnostics_root.rglob("*.json")
                         if path.name.startswith("ANV8D-")]
    assert any(item.get("paginas_alvo") == list(range(101, 115))
               and item.get("falha", {}).get("motivo") == "json_conteudo_invalido"
               and "resposta_rejeitada" not in item for item in diagnostics_saved)
    assert calls == ranges[9:]
    assert report["com_ressalvas"]
    with analysis_checkpoint.AnalysisCheckpoint(identity, "protocolo-sintetico") as saved:
        after = saved.load()["parts"]
    assert all(after[k] == part for k, part in before.items())
    with ZipFile(io.BytesIO(base64.b64decode(report["bundle_base64"]))) as bundle:
        coverage = json.loads(bundle.read("cobertura_anvisa_v8.json"))
        records = [json.loads(line) for line in bundle.read("dados_anvisa_v8.jsonl").splitlines()]
    assert len(records) == len({r["id"] for r in records}) == 103
    assert [r["pagina"] for r in coverage["ressalvas_de_cobertura"]] == list(range(101, 115))
    pdf = PdfReader(io.BytesIO(base64.b64decode(report["report_pdf_base64"])), strict=True)
    assert 1 < len(pdf.pages) <= 25
    assert "101–114" in pdf.pages[-1].extract_text()
