from copy import deepcopy

import pytest

from infra.report_renderer import luna_v8 as luna, terra_review


def _record(page, suffix="A"):
    return {"id": f"ANV8-P{page}-{suffix}", "categoria": "outros", "destino": "excluido",
            "justificativa": "Caso sintético.", "paginas_origem": [page],
            "evidencias": [{"pagina": page, "trecho_literal": f"Evento {suffix}{page}"}]}


def _block(start, end, ids=(), *, pending=False):
    return {
        "limites": {"inicio": start, "fim": end},
        "unidades_fonte": [{"ids_eventos": list(ids)}],
        "estado_revisao": "pendente" if pending else "revisada",
        "pendencias": ["Conferir unidades."] if pending else [],
    }


def _response(targets, inventory, records=(), *, pending=()):
    return {
        "paginas": [
            {"pagina": page, "estado": "pendente" if page in pending else "analisada",
             "observacao": "Revisão sintética."}
            for page in targets
        ],
        "registros": list(records),
        "reconciliacao_anexos": inventory,
    }


def _part(pages, targets, raw):
    sent = set(luna._window(targets, len(pages)))
    _, references = luna._input(pages, targets, sorted(sent))
    return luna._validate_part(raw, targets, sent, pages, references, allow_pending=True)


def test_revisao_preserva_bloco_na_mesma_pagina_e_fecha_o_restante():
    pages = {1: "\nInício A\nEvento A1\nFim A\nInício B\nEvento B1\nFim B\n"}
    first, second = _record(1, "A"), _record(1, "B")
    before = _part(pages, [1], _response([1], [
        _block("P1-L2", "P1-L4", [first["id"]]),
        _block("P1-L5", "P1-L7", [second["id"]], pending=True),
    ], [first], pending=[1]))
    work = terra_review.next_batch(before, 1, [1], pages)
    assert work.source["inventario_preservado"][0]["ids_eventos"] == [first["id"]]
    assert work.source["inventario_pendente"][0]["ids_eventos"] == [second["id"]]
    answer = _response([1], [_block("P1-L5", "P1-L7", [second["id"]])], [second])
    after = terra_review.accept_partial(before, [1], pages, work, answer)
    assert after[1] == [first, second]
    assert after[2][0] == before[2][0]
    assert all(block["estado_revisao"] == "revisada" for block in after[2])
    assert after[0][0]["estado"] == "analisada"
    assert terra_review.next_batch(after, 1, [1], pages) is None


def test_revisao_acumula_subblocos_sem_fechar_pagina_antes_da_cobertura():
    pages = {1: "\nInício A\nEvento A1\nFim A\nInício B\nEvento B1\nFim B\n"}
    before = _part(pages, [1], _response([1], [
        _block("P1-L2", "P1-L7", pending=True),
    ], pending=[1]))
    first, second = _record(1, "A"), _record(1, "B")
    work = terra_review.next_batch(before, 1, [1], pages)
    partial = _response([1], [_block("P1-L2", "P1-L4", [first["id"]])], [first], pending=[1])
    in_progress = terra_review.accept_partial(before, [1], pages, work, partial)
    assert in_progress[0][0]["estado"] == "pendente"
    assert in_progress[1] == [first]

    work = terra_review.next_batch(in_progress, 1, [1], pages)
    assert work.source["intervalos_pendentes"] == [{"inicio": "P1-L5", "fim": "P1-L7"}]
    completion = _response([1], [_block("P1-L5", "P1-L7", [second["id"]])], [second])
    after = terra_review.accept_partial(in_progress, [1], pages, work, completion)
    assert after[0][0]["estado"] == "analisada"
    assert after[1] == [first, second]
    assert terra_review.next_batch(after, 1, [1], pages) is None


@pytest.mark.parametrize(("line", "expected"), [
    ("Seção 1    ISSN 0000-0000    Nº 10, segunda-feira, 5 de junho de 2023", "analisada"),
    ("Trecho documental que precisa de conferência.", "pendente"),
])
def test_revisao_ignora_repeticao_editorial_ja_coberta(line, expected):
    pages = {1: "\nEvento A1\n", 2: f"\n{line}\nFim A\n"}
    record = _record(1)
    before = _part(pages, [1, 2], _response([1, 2], [
        _block("P1-L2", "P2-L3", [record["id"]]),
    ], [record], pending=[2]))
    work = terra_review.next_batch(before, 1, [1, 2], pages, max_group_pages=1)
    repeated = _block("P2-L2", "P2-L2")
    repeated["unidades_fonte"][0]["destino"] = "excluido"
    answer = _response([2], [repeated])
    rejections = []

    after = terra_review.accept_partial(before, [1, 2], pages, work, answer, rejections=rejections)

    assert after[0][1]["estado"] == expected
    assert after[1:] == before[1:]
    assert bool(rejections) is (expected == "pendente")


@pytest.mark.parametrize(("page", "quote", "reason"), [
    (1, "Evento A1", None),
    (2, "Evento A1", "pagina_id_fora_alvo"),
    (1, "Trecho ausente", "trecho_nao_localizado"),
])
def test_revisao_restaura_marcador_de_pagina_e_valida_ficha(page, quote, reason):
    pages = {1: "\nEvento A1\n"}
    before = _part(pages, [1], _response([1], [], pending=[1]))
    work = terra_review.next_batch(before, 1, [1], pages)
    identifier = f"ANV8-{page}-A"
    record = dict(_record(1), id=identifier, evidencias=[{"pagina": 1, "trecho_literal": quote}])
    answer = _response([1], [_block("P1-L2", "P1-L2", [identifier])], [record])
    rejections = []

    after = terra_review.accept_partial(before, [1], pages, work, answer, rejections=rejections)

    if reason:
        assert after == before
        assert rejections[0]["motivo"] == reason
    else:
        assert after[1] == [_record(1)]
        assert luna._block_ids(after[2][0]) == {"ANV8-P1-A"}
        assert after[0][0]["estado"] == "analisada"
        assert not rejections
    assert answer["registros"][0]["id"] == identifier


def test_revisao_rejeita_colisao_ao_restaurar_marcador_de_pagina():
    pages = {1: "\nEvento A1\n"}
    before = _part(pages, [1], _response([1], [], pending=[1]))
    work = terra_review.next_batch(before, 1, [1], pages)
    record = _record(1)
    answer = _response([1], [], [record, dict(record, id="ANV8-1-A")])

    with pytest.raises(luna.v.StructureValidationError) as exc:
        terra_review.accept_partial(before, [1], pages, work, answer)

    assert exc.value.diagnostic["motivo"] == "id_colisao_normalizacao"


def test_revisao_isola_ficha_divergente_e_incorpora_outro_bloco():
    pages = {page: f"\nEvento A{page}\nEvento B{page}\n" for page in (1, 2)}
    first, second = _record(1), _record(2)
    before = _part(pages, [1, 2], _response([1, 2], [
        _block("P1-L2", "P1-L2", [first["id"]], pending=True),
        _block("P2-L2", "P2-L2", [second["id"]], pending=True),
    ], [first], pending=[1, 2]))
    work = terra_review.next_batch(before, 1, [1, 2], pages)
    divergent = dict(first, categoria="Declaração conflitante.")
    answer = _response([1, 2], [
        _block("P1-L2", "P1-L2", [first["id"]]),
        _block("P2-L2", "P2-L2", [second["id"]]),
    ], [divergent, second])
    rejections = []
    after = terra_review.accept_partial(before, [1, 2], pages, work, answer, rejections=rejections)
    assert after[1] == [first, second]
    assert [row["estado"] for row in after[0]] == ["pendente", "analisada"]
    assert rejections[0] == {"motivo": "ficha_duplicada_ou_divergente", "paginas": [1]}
    remaining = terra_review.next_batch(after, 1, [1, 2], pages)
    assert remaining.source["paginas_alvo"] == [1]
    assert remaining.source["paginas_contexto"] == [2]


def test_revisao_propoe_recorte_inteiro_quando_unidade_atravessa_o_limite():
    pages = {page: f"\nEvento A{page}\n" for page in range(1, 12)}
    targets = list(pages)
    before = _part(pages, targets, _response(targets, [
        _block("P5-L2", "P8-L2", pending=True),
    ], pending=targets))
    work = terra_review.next_batch(before, 1, targets, pages)
    assert work.source["paginas_alvo"] == list(range(1, 9))
    next_work = terra_review.next_batch(before, 1, targets, pages, excluded={tuple(range(1, 9))})
    assert next_work.source["paginas_alvo"] == [9, 10, 11]


def test_revisao_menor_separa_paginas_independentes_e_preserva_a_unidade():
    pages = {page: f"\nEvento A{page}\n" for page in range(1, 6)}
    targets = list(pages)
    before = _part(pages, targets, _response(targets, [
        _block("P2-L2", "P4-L2", pending=True),
    ], pending=targets))
    first = terra_review.next_batch(before, 1, targets, pages, max_group_pages=1)
    second = terra_review.next_batch(before, 1, targets, pages, excluded={(1,)}, max_group_pages=1)
    assert first.source["paginas_alvo"] == [1]
    assert first.source["paginas_contexto"] == [2, 3]
    assert second.source["paginas_alvo"] == [2, 3, 4]
    assert second.source["paginas_contexto"] == [1, 5]
    deferred = {(1,), (2, 3, 4)}
    without_response = terra_review.next_batch(before, 1, targets, pages, deferred=deferred, max_group_pages=1)
    assert without_response.source["paginas_alvo"] == [5]
    with_response = terra_review.next_batch(before, 1, targets, pages, deferred=deferred,
                                           excluded={(5,)}, max_group_pages=1)
    assert with_response.source["paginas_alvo"] == [1]


def test_revisao_confere_posicao_de_limite_que_repete_na_mesma_pagina():
    pages = {1: "\nAto\nEvento A1\nFim\nAto\nEvento B1\nFim\n"}
    before = _part(pages, [1], _response([1], [], pending=[1]))
    work = terra_review.next_batch(before, 1, [1], pages)
    answer = _response([1], [_block("P1-L5", "P1-L7", ["ANV8-P1-B"])], [_record(1, "B")])
    after = terra_review.accept_partial(before, [1], pages, work, answer)
    assert after[2][0]["limites"]["inicio"] == {"pagina": 1, "linha": 5, "trecho_literal": "Ato"}
    assert after[0][0]["estado"] == "analisada"


def test_revisao_traz_cabecalho_anterior_fora_da_janela():
    pages = {page: f"\nEvento A{page}\n" for page in range(1, 8)}
    pages[1] = "\nRESOLUÇÃO-RE Nº 42\nArt. 1º Dispositivo do ato.\nANEXO\n"
    pages[3] = "\nVeja também RESOLUÇÃO-RE Nº 43.\n"
    targets = list(pages)
    before = _part(pages, targets, _response(targets, [], pending=[5]))

    work = terra_review.next_batch(before, 1, targets, pages)

    assert work.source["paginas_alvo"] == [5]
    assert work.source["paginas_contexto"] == [1, 2, 3, 4, 6, 7]
    assert work.source["titulos_anteriores"] == [{"paginas_alvo": [5], "titulo_ref": "P1-L2"}]
    assert work.references["P1-L3"] == (1, 3, "Art. 1º Dispositivo do ato.")
    assert work.references["P2-L2"] == (2, 2, "Evento A2")


@pytest.mark.parametrize(("start", "declared_open", "accepted"), [(5, False, True), (5, True, False), (4, False, False)])
def test_revisao_usa_linha_verificada_na_analise_para_separar_blocos(start, declared_open, accepted):
    pages = {1: "\nInício A\nEvento A1\nFim repetido\nInício B\nEvento B1\nFim repetido\n"}
    old, new = _record(1, "A"), _record(1, "B")
    answer = _response([1], [_block("P1-L2", "P1-L4", [old["id"]])], [old], pending=[1])
    proofs = {}
    before = luna._part(pages, [1], [], lambda *_: answer, lambda _: None, boundary_proofs=proofs)
    assert "linha" not in before[2][0]["limites"]["fim"]
    work = terra_review.next_batch(before, 1, [1], pages)
    answer = _response([1], [_block(f"P1-L{start}", "P1-L7", [new["id"]])], [new],
                       pending=[1] if declared_open else [])
    rejections = []
    after = terra_review.accept_revision(before, [1], pages, work, answer, proofs, rejections)
    if not accepted:
        assert after == before
        assert rejections == [{"motivo": "sobreposicao_inventario_preservado", "paginas": [1]}]
    else:
        assert after[0][0]["estado"] == "analisada" and after[1] == [old, new]
        assert after[2][0]["limites"]["fim"]["linha"] == 4
        assert after[2][0]["limites"]["inicio"]["linha"] == 2
        assert not rejections


def test_revisao_sem_progresso_preserva_observacao_e_estado_anteriores():
    pages = {1: "\nEvento A1\n"}
    answer = _response([1], [_block("P1-L2", "P1-L2", pending=True)], pending=[1])
    before = _part(pages, [1], answer)
    work = terra_review.next_batch(before, 1, [1], pages)
    repeated = deepcopy(answer)
    repeated["paginas"][0]["observacao"] = "Mudança apenas de redação."
    assert terra_review.accept_partial(before, [1], pages, work, repeated) == before


def test_revisao_preserva_bloco_comprovado_quando_outro_limite_vem_nulo():
    pages = {page: f"\nEvento A{page}\n" for page in (1, 2)}
    before = _part(pages, [1, 2], _response([1, 2], [], pending=[1, 2]))
    work = terra_review.next_batch(before, 1, [1, 2], pages)
    record = _record(1)
    unresolved = dict(_block(None, None, pending=True), paginas=[2], limites=None)
    answer = _response([1, 2], [unresolved, _block("P1-L2", "P1-L2", [record["id"]])], [record], pending=[2])
    rejections = []
    after = terra_review.accept_partial(before, [1, 2], pages, work, answer, rejections=rejections)
    assert after[1] == [record]
    assert len(after[2]) == 1 and after[2][0]["paginas"] == [1]
    assert [row["estado"] for row in after[0]] == ["pendente", "pendente"]
    assert rejections == [{"motivo": "limites_bloco_invalidos", "paginas": [1, 2]}]


@pytest.mark.parametrize("starts_at,accepted", [(6, True), (5, False)])
def test_revisao_protege_todas_as_posicoes_de_um_limite_anterior(starts_at, accepted):
    pages = {1: "\nInício A\nEvento A1\nFim repetido\nFim repetido\nEvento B1\nFim B\n"}
    old, new = _record(1, "A"), _record(1, "B")
    before = _part(pages, [1], _response([1], [
        _block("P1-L2", "P1-L4", [old["id"]]),
        _block("P1-L6", "P1-L7", [new["id"]], pending=True),
    ], [old], pending=[1]))
    work = terra_review.next_batch(before, 1, [1], pages)
    assert work.source["inventario_preservado"][0]["limites"] is None
    answer = _response([1], [_block(f"P1-L{starts_at}", "P1-L7", [new["id"]])], [new])
    after = terra_review.accept_partial(before, [1], pages, work, answer)
    assert after[2][0] == before[2][0]
    assert after[1] == ([old, new] if accepted else [old])


@pytest.mark.parametrize("starts_at,accepted", [(5, True), (4, False)])
def test_revisao_recorta_agregado_somente_se_unidades_respeitam_a_fronteira(starts_at, accepted):
    pages = {1: "\nInício A\nEvento A1\nFim A\nInício B\nEvento B1\nFim B\n"}
    old, new = _record(1, "A"), _record(1, "B")
    before = _part(pages, [1], _response([1], [
        _block("P1-L2", "P1-L4", [old["id"]]),
        _block("P1-L5", "P1-L7", [new["id"]], pending=True),
    ], [old], pending=[1]))
    work = terra_review.next_batch(before, 1, [1], pages)
    aggregate = _block("P1-L2", "P1-L7")
    aggregate["unidades_fonte"] = [
        {"ids_eventos": [old["id"]], "evidencias": [{"trecho_ref": ["P1-L3"]}]},
        {"ids_eventos": [new["id"]], "evidencias": [{"trecho_ref": [f"P1-L{starts_at}", "P1-L6"]}]},
    ]
    after = terra_review.accept_partial(before, [1], pages, work, _response([1], [aggregate], [new]))
    assert after[2][0] == before[2][0]
    if accepted:
        assert after[1] == [old, new]
        assert after[0][0]["estado"] == "analisada"
        assert after[2][1]["limites"]["inicio"] == {"pagina": 1, "linha": 5, "trecho_literal": "Início B"}
    else:
        assert after == before


@pytest.mark.parametrize("unit_start,expected_start", [(5, 5), (3, 3)])
def test_recorte_informa_intervalo_restante_sem_cortar_unidade_comprovada(unit_start, expected_start):
    pages = {
        1: "\nInício A\nEvento A1\nFim A\nInício B\nEvento B1\nFim B\n",
        2: "\nContinuação documental da página vizinha.\n",
    }
    old, new = _record(1, "A"), _record(1, "B")
    pending = _block("P1-L2", "P1-L7", pending=True)
    pending["unidades_fonte"] = [
        {"ids_eventos": [new["id"]], "evidencias": [{"trecho_ref": {"inicio": f"P1-L{unit_start}", "fim": "P1-L6"}}]},
    ]
    before = _part(pages, [1], _response([1], [
        _block("P1-L2", "P1-L4", [old["id"]]), pending,
    ], [old], pending=[1]))
    work = terra_review.next_batch(before, 1, [1], pages)
    assert work.source["intervalos_pendentes"] == [{"inicio": f"P1-L{expected_start}", "fim": "P1-L7"}]
    if unit_start == 3:
        assert work.source["lacunas_de_cobertura"] == [{"inicio": "P1-L5", "fim": "P1-L7"}]
    else:
        assert "lacunas_de_cobertura" not in work.source
    assert work.source["paginas_contexto"] == [2]


def test_recorte_usa_limites_possiveis_e_subtrai_cobertura_comprovada():
    pages = {1: "\nInício A\nAto\nEvento A1\nFim A\nAto\nEvento B1\nFim B\n"}
    old = _record(1)
    before = _part(pages, [1], _response([1], [
        _block("P1-L2", "P1-L5", [old["id"]]),
        _block("P1-L6", "P1-L8", pending=True),
    ], [old], pending=[1]))

    work = terra_review.next_batch(before, 1, [1], pages)

    pending, = work.source["inventario_pendente"]
    assert pending["limites"] is None
    assert pending["limites_possiveis"] == {"inicio": "P1-L3", "fim": "P1-L8"}
    assert work.source["intervalos_pendentes"] == [{"inicio": "P1-L6", "fim": "P1-L8"}]


@pytest.mark.parametrize(("start", "suffix", "closed"), [(2, "A", True), (3, "A", False), (2, "B", False)])
def test_revisao_so_fecha_limite_ambiguo_com_cobertura_e_ids_completos(start, suffix, closed):
    pages = {1: "\nInício repetido\nEvento A1 e Evento B1\nInício repetido\nFim A\n"}
    record = _record(1, suffix)
    before = _part(pages, [1], _response([1], [
        _block("P1-L2", "P1-L5", [_record(1)["id"]], pending=True),
    ], pending=[1]))
    work = terra_review.next_batch(before, 1, [1], pages)
    assert work.source["paginas_alvo"] == [1]
    assert work.source["inventario_pendente"][0]["limites"] is None
    assert work.source["intervalos_pendentes"] == [{"inicio": "P1-L2", "fim": "P1-L5"}]
    answer = _response([1], [_block(f"P1-L{start}", "P1-L5", [record["id"]])], [record])
    after = terra_review.accept_partial(before, [1], pages, work, answer)
    assert after[0][0]["estado"] == ("analisada" if closed else "pendente")
    assert after[1] == [record]
    assert len(after[2]) == (1 if closed else 2)
    assert after[2][-1]["estado_revisao"] == "revisada"
    if not closed:
        assert after[2][0] == before[2][0]
