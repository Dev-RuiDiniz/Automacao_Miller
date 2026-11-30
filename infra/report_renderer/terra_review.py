"""Incorpora revisões comprovadas e delimita pendências para o ensaio Terra."""

import re
from bisect import bisect_right
from collections import Counter
from itertools import accumulate

from . import luna_v8 as luna

v = luna.v
ACT_HEADING = re.compile(r"^\s*(?:[#>*]+\s*)*RESOLUÇÃO\s*(?:[-–—]\s*(?:RE|RDC))?\s+N[º°O.]\s*\d")
DOU_EDITION_HEADER = re.compile(
    r"\s*Seção\s+\d+\s+ISSN\s+\d{4}-[\dX]{4}\s+N[º°]\s+\d+,\s+[a-zÀ-ÿ-]+,"
    r"\s+\d+\s+de\s+[a-zÀ-ÿ]+\s+de\s+\d{4}\s*", re.IGNORECASE,
)


def _block_pending(block):
    return block.get("estado_revisao") == "pendente" or bool(block.get("pendencias"))


def _scope(block, targets):
    return luna._inventory_extent(block) & targets


def _bounds(block, pages):
    limits = block["limites"]
    if not all("linha" in limits[edge] for edge in ("inicio", "fim")):
        return luna._inventory_bounds(block, pages)
    points = []
    for edge in ("inicio", "fim"):
        limit = limits[edge]
        page, line = limit["pagina"], limit["linha"]
        lines = pages.get(page, "").splitlines(keepends=True)
        if type(line) is not int or not 1 <= line <= len(lines) or lines[line - 1].rstrip("\r\n") != limit["trecho_literal"]:
            return None
        points.append((page, line))
    start, end = points
    return (start, end) if start <= end and block["paginas"] == list(range(start[0], end[0] + 1)) else None


def _intervals_overlap(first, second):
    return max(first[0], second[0]) <= min(first[1], second[1])


def _protection_bounds(block, pages):
    exact = _bounds(block, pages)
    if exact is not None:
        return exact
    # Um limite literal repetido protege todas as posições possíveis, inclusive
    # quando o registro anterior preservou o trecho sem a linha numerada.
    endpoints = []
    for edge, choose in (("inicio", min), ("fim", max)):
        limit = block["limites"][edge]
        page = limit["pagina"]
        matches = [number for number, line in enumerate(pages[page].splitlines(), 1)
                   if line == limit["trecho_literal"]]
        if not matches:
            return None
        endpoints.append((page, choose(matches)))
    start, end = endpoints
    return (start, end) if start <= end and block["paginas"] == list(range(start[0], end[0] + 1)) else None


def _document_position(bounds, pages):
    for page in range(bounds[0][0], bounds[1][0] + 1):
        for number, line in enumerate(pages[page].splitlines(), 1):
            point = (page, number)
            if bounds[0] <= point <= bounds[1] and any(char.isalnum() for char in line):
                yield point


def _citation_bounds(evidence, pages):
    if not isinstance(evidence, dict):
        return None
    page, quote = evidence.get("pagina"), evidence.get("trecho_literal")
    if type(page) is not int or page not in pages or not isinstance(quote, str) or not quote.strip():
        return None
    source = pages[page]
    start = source.find(quote)
    if start < 0 or source.find(quote, start + 1) >= 0:
        return None
    offsets = list(accumulate(map(len, source.splitlines(keepends=True)), initial=0))
    end = start + len(quote.rstrip("\r\n")) - 1
    first, last = bisect_right(offsets, start), bisect_right(offsets, end)
    return (page, first), (page, last)


def _contained(locations, bounds):
    return bool(locations) and all(location is not None and bounds[0] <= location[0] <= location[1] <= bounds[1]
                                   for location in locations)


def _clip_preserved_edge(block, bounds, earlier, pages):
    previous = _bounds(earlier, pages)
    if previous is None:
        return None
    start, end = bounds
    if start == previous[0] and previous[1] < end:
        side = [point for point in _document_position(bounds, pages) if point > previous[1]]
    elif previous[0] > start and previous[1] == end:
        side = [point for point in _document_position(bounds, pages) if point < previous[0]]
    else:
        return None
    if not side:
        return None
    remainder = side[0], side[-1]
    previous_ids = luna._block_ids(earlier)
    kept_units = []
    for unit in block["unidades_fonte"]:
        evidence = unit.get("evidencias")
        if not isinstance(evidence, list):
            return None
        locations = [_citation_bounds(item, pages) for item in evidence]
        ids = set(unit["ids_eventos"])
        if _contained(locations, remainder) and not ids & previous_ids:
            kept_units.append(unit)
        elif not (_contained(locations, previous) and ids <= previous_ids):
            return None
    if not kept_units:
        return None
    limits = {edge: {"pagina": page, "linha": line, "trecho_literal": pages[page].splitlines()[line - 1]}
              for edge, (page, line) in zip(("inicio", "fim"), remainder)}
    clipped = dict(block, limites=limits, paginas=list(range(remainder[0][0], remainder[1][0] + 1)),
                   unidades_fonte=kept_units)
    if "evidencias" in block:
        if not isinstance(block["evidencias"], list):
            return None
        clipped["evidencias"] = [item for item in block["evidencias"]
                                 if _contained([_citation_bounds(item, pages)], remainder)]
    return clipped, remainder


def _inventory_check(block, records, targets, sent, pages):
    rows = [{"pagina": page, "estado": "analisada", "observacao": "Unidade revisada."}
            for page in targets]
    v._validate_block(
        {"paginas": rows, "registros": records, "reconciliacao_anexos": [block]},
        targets, sent, pages,
    )


def _record_review(previous, received, targets, sent, pages, reject):
    known = {record["id"]: record for record in previous}
    approved = {rid: record for rid, record in known.items() if not luna._review_pending(record)}
    ids = Counter(record.get("id") for record in received if isinstance(record, dict)
                  and isinstance(record.get("id"), str))
    additions = {}
    conflicts = set()
    for record in received:
        try:
            v._validate_records([record], targets, sent, pages)
        except (v.StructureValidationError, v.EvidenceValidationError) as exc:
            rid = record.get("id") if isinstance(record, dict) else None
            if isinstance(rid, str):
                conflicts.add(rid)
            reject(exc.diagnostic["motivo"])
            continue
        rid = record["id"]
        if ids[rid] != 1 or (rid in approved and approved[rid] != record):
            conflicts.add(rid)
            reject("ficha_duplicada_ou_divergente", {luna._record_page(record)})
            continue
        if rid not in approved:
            additions[rid] = record
    return approved, additions, conflicts


def _validate_rows(rows, targets):
    valid = (isinstance(rows, list) and len(rows) == len(targets) and all(
        isinstance(row, dict) and type(row.get("pagina")) is int and row["pagina"] == page
        and row.get("estado") in ("analisada", "pendente")
        and isinstance(row.get("observacao"), str) and row["observacao"].strip()
        and len(row["observacao"]) <= luna.OBSERVATION_LIMIT
        for row, page in zip(rows, targets)
    ))
    if not valid:
        raise v.StructureValidationError("cobertura_parcial_invalida", "/paginas", rows,
                                         {"paginas_alvo_em_ordem": targets})


def _prepare(supplement, work, pages, reject):
    targets = work.source["paginas_alvo"]
    sent = set(work.source["paginas_enviadas"])
    localized = "inventario_pendente" in work.source
    if not isinstance(supplement, dict):
        raise v.StructureValidationError("complemento_invalido", "/complemento", supplement, "Objeto JSON.")
    _validate_rows(supplement.get("paginas"), targets)
    for key in ("registros", "reconciliacao_anexos"):
        if not isinstance(supplement.get(key), list):
            raise v.StructureValidationError("lista_obrigatoria", f"/{key}", supplement.get(key),
                                             "Lista JSON obrigatória.")
    raw = luna._expand_complement_references(supplement)
    if localized:
        inventory = []
        for block in raw["reconciliacao_anexos"]:
            if isinstance(block, dict) and block.get("estado_revisao") == "pendente" and block.get("limites") is None:
                # Um rascunho sem âncora não prova o próprio escopo no recorte.
                reject("limites_bloco_invalidos", targets)
            else:
                inventory.append(block)
        raw["reconciliacao_anexos"] = inventory
    raw, _ = luna._ignore_unused_shared_metadata(raw)
    raw = luna._expand_shared_fields(raw, pages, sent, allow_opaque_ids=True)
    result = luna._restore_literal_evidence(raw, pages, sent)
    luna._resolve_evidence_references(result, pages, work.references, sent)
    luna._normalize_event_ids(result, set(targets), restore_page_marker=localized)
    luna._resolve_inventory_limits(result, raw["reconciliacao_anexos"], work.references,
                                   set(targets), sent, allow_pending=True)
    for block, original in zip(result["reconciliacao_anexos"], raw["reconciliacao_anexos"]):
        if not isinstance(block, dict) or block.get("estado_revisao") not in ("revisada", "pendente"):
            raise v.StructureValidationError("estado_inventario_invalido", "/reconciliacao_anexos", block,
                                             "Bloco revisado ou pendente.")
        if _block_pending(block) or luna._inventory_bounds(block, pages) is not None:
            continue
        for edge in ("inicio", "fim"):
            position = work.references.get(original["limites"][edge])
            if position is not None and block["limites"][edge] == {"pagina": position[0], "trecho_literal": position[2]}:
                block["limites"][edge]["linha"] = position[1]
    return result


def _protected_overlaps(spans, scope, bounds):
    return [earlier for previous, location, earlier in spans if scope & previous
            and (location is None or _intervals_overlap(bounds, location))]


def _repeated_edition_header(block, bounds, earlier, pages):
    previous = _bounds(earlier, pages)
    start, end = bounds
    units = block["unidades_fonte"]
    if (previous is None or start != end or not previous[0] <= start <= previous[1]
            or not units or any(unit["ids_eventos"] or unit.get("destino") != "excluido" for unit in units)):
        return False
    page, line = start
    return DOU_EDITION_HEADER.fullmatch(pages[page].splitlines()[line - 1]) is not None


def _inventory_review(incoming, protected, records, conflicts, targets, sent, pages, reject, *, localized):
    target_set = set(targets)
    protection = _protection_bounds if localized else _bounds
    protected_spans = [(_scope(block, sent), protection(block, pages), block) for block in protected]
    protected_ids = set().union(*(luna._block_ids(block) for block in protected))
    candidates = []
    for block in incoming:
        if _block_pending(block):
            continue
        bounds = _bounds(block, pages)
        if bounds is None:
            reject("limites_de_bloco_sem_prova_unica", set(block.get("paginas", [])) & target_set)
            continue
        scope = _scope(block, sent)
        try:
            ids = luna._block_ids(block)
            if conflicts & ids or not ids <= records.keys():
                reject("fichas_do_bloco_ainda_pendentes", scope & target_set)
                continue
            matched = [records[rid] for rid in sorted(ids)]
            if any(luna._record_page(record) not in scope for record in matched):
                reject("ficha_fora_do_bloco", scope & target_set)
                continue
            _inventory_check(block, matched, targets, sent, pages)
        except (v.StructureValidationError, v.EvidenceValidationError) as exc:
            reject(exc.diagnostic["motivo"], scope & target_set)
            continue
        except (TypeError, KeyError):
            reject("unidade_inventario_invalida", scope & target_set)
            continue
        overlapped = _protected_overlaps(protected_spans, scope, bounds)
        if any(_same_inventory(block, earlier) for earlier in overlapped):
            continue
        if localized and len(overlapped) == 1:
            if _repeated_edition_header(block, bounds, overlapped[0], pages):
                continue
            clipped = _clip_preserved_edge(block, bounds, overlapped[0], pages)
            if clipped is not None:
                block, bounds = clipped
                ids = luna._block_ids(block)
                scope = _scope(block, sent)
                try:
                    _inventory_check(block, [records[rid] for rid in sorted(ids)], targets, sent, pages)
                except (v.StructureValidationError, v.EvidenceValidationError) as exc:
                    reject(exc.diagnostic["motivo"], scope & target_set)
                    continue
                overlapped = _protected_overlaps(protected_spans, scope, bounds)
        if not scope & target_set or overlapped or ids & protected_ids:
            reject("sobreposicao_inventario_preservado", scope & target_set)
            continue
        candidates.append((block, bounds, ids))
    approved = []
    for index, (block, bounds, ids) in enumerate(candidates):
        if any(index != other and (_intervals_overlap(bounds, old_bounds) or ids & old_ids)
               for other, (_, old_bounds, old_ids) in enumerate(candidates)):
            reject("sobreposicao_entre_blocos_recebidos", _scope(block, target_set))
        else:
            approved.append((block, bounds, ids))
    return approved


def _same_inventory(first, second):
    def limits(block):
        return [(item["pagina"], item["trecho_literal"]) for item in
                (block["limites"]["inicio"], block["limites"]["fim"])]

    return first["paginas"] == second["paginas"] and limits(first) == limits(second) and (
        luna._block_ids(first) == luna._block_ids(second)
    )


def _closed_pending(block, certified, pages):
    # Para um limite ambíguo, exija cobertura de todas as posições possíveis.
    bounds = _protection_bounds(block, pages)
    if bounds is None:
        return False
    overlaps = [(location, ids) for _, location, ids in certified if location is not None
                and _intervals_overlap(bounds, location)]
    return (bool(overlaps) and luna._block_ids(block) <= set().union(*(ids for _, ids in overlaps))
            and all(any(start <= point <= end for (start, end), _ in overlaps)
                    for point in _document_position(bounds, pages)))


def accept_partial(part, targets, pages, work, supplement, *, rejections=None):
    """Aceita cada bloco comprovado e preserva a cobertura ainda inconclusiva."""
    reviewed, previous_records, previous_inventory, _ = part
    pending_scope = set(work.source["paginas_alvo"])
    sent = set(work.source["paginas_enviadas"])
    blocked = set()

    def reject(reason, scope=()):
        blocked.update(scope)
        if rejections is not None:
            rejections.append({"motivo": reason, "paginas": sorted(scope)})

    result = _prepare(supplement, work, pages, reject)
    approved, additions, conflicts = _record_review(
        previous_records, result["registros"], work.source["paginas_alvo"], sent, pages, reject)
    protected = [block for block in previous_inventory if not _block_pending(block)]
    open_before = {row["pagina"] for row in reviewed if row["estado"] == "pendente"}
    for block in previous_inventory:
        if _block_pending(block):
            open_before.update(_scope(block, pending_scope))
    open_before.update(luna._record_page(record) for record in previous_records if luna._review_pending(record))
    new = _inventory_review(
        result["reconciliacao_anexos"], protected, {**approved, **additions}, conflicts,
        work.source["paginas_alvo"], sent, pages, reject,
        localized="inventario_pendente" in work.source)
    certified = [(block, _bounds(block, pages), luna._block_ids(block))
                 for block in protected] + new
    inventory = [block for block in previous_inventory if not _block_pending(block)
                 or not _scope(block, pending_scope) or not _closed_pending(block, certified, pages)]
    inventory.extend(block for block, _, _ in new)
    adopted_ids = set().union(*(ids for _, _, ids in new))
    linked_ids = set().union(*(luna._block_ids(block) for block in inventory))
    records = [record for record in previous_records if record["id"] not in adopted_ids & additions.keys()]
    records.extend(record for rid, record in additions.items() if rid in adopted_ids)
    blocked.update(luna._record_page(record) for record in records
                   if luna._review_pending(record) or record["id"] not in linked_ids)
    for block in inventory:
        if _block_pending(block):
            blocked.update(_scope(block, pending_scope))
    for block in result["reconciliacao_anexos"]:
        if _block_pending(block):
            blocked.update(_scope(block, pending_scope))
    updates = {row["pagina"]: row for row in result["paginas"]}
    coverage = []
    for row in reviewed:
        target = row["pagina"]
        update = updates.get(target)
        if update is not None and target in open_before:
            if target in blocked or update["estado"] == "pendente":
                if row["estado"] != "pendente":
                    row = dict(row, estado="pendente", observacao="Revisão documental ainda pendente.")
            elif row["estado"] == "pendente":
                row = update
        coverage.append(row)
    if inventory != previous_inventory:
        inventory.sort(key=lambda block: (block["limites"]["inicio"]["pagina"],
                                          (_bounds(block, pages) or ((0, 0),))[0][1]))
    return luna._validate_coverage(
        {"paginas": coverage, "registros": records, "reconciliacao_anexos": inventory},
        targets, set(luna._window(targets, len(pages))), pages, allow_pending=True,
    )


def accept_revision(part, targets, pages, work, supplement, boundary_proofs, rejections):
    updated = accept_partial(part, targets, pages, work, supplement, rejections=rejections)
    if (updated != part or not boundary_proofs or not rejections
            or any(item["motivo"] != "sobreposicao_inventario_preservado" for item in rejections)):
        return updated

    affected = set().union(*(item["paginas"] for item in rejections))
    declared = {row["pagina"] for row in supplement["paginas"] if row["estado"] == "analisada"}
    if not affected or not affected <= declared:
        return updated

    inventory = []
    for block in part[2]:
        proof = boundary_proofs.get(id(block))
        if proof and not _block_pending(block) and _scope(block, affected) and _bounds(block, pages) is None:
            _, locations = proof
            limits = {edge: {"pagina": page, "linha": line, "trecho_literal": literal}
                      for edge, (page, line, literal) in locations.items()}
            exact = dict(block, limites=limits)
            if (all(block["limites"][edge] == {"pagina": page, "trecho_literal": literal}
                    for edge, (page, _, literal) in locations.items()) and _bounds(exact, pages) is not None):
                block = exact
        inventory.append(block)
    if inventory == part[2]:
        return updated

    retry_rejections = []
    before = {row["pagina"] for row in part[0] if row["estado"] == "analisada"}
    precise_part = [dict(row) for row in part[0]], part[1], inventory, part[3]
    reviewed = accept_partial(precise_part, targets, pages, work, supplement, rejections=retry_rejections)
    after = {row["pagina"] for row in reviewed[0] if row["estado"] == "analisada"}
    if not retry_rejections and before <= after and affected & (after - before):
        rejections.clear()
        return reviewed
    return updated


def _bounded_scopes(pending, dependencies, max_group_pages):
    while pending:
        start = end = min(pending)
        while True:
            connected = {page for scope in dependencies if any(start <= n <= end for n in scope)
                         for page in scope}
            extended = max({end, *connected})
            if extended != end:
                end = extended
            elif end - start + 1 < max_group_pages and end + 1 in pending:
                end += 1
            else:
                break
        batch = set(range(start, end + 1)) & pending
        pending.difference_update(batch)
        yield sorted(batch)


def _numbered_limits(bounds):
    return {edge: f"P{page}-L{line}" for edge, (page, line) in zip(("inicio", "fim"), bounds)}


def _inventory_prompt(block, pages):
    bounds = _bounds(block, pages)
    limits = _numbered_limits(bounds) if bounds else None
    result = {"paginas": block["paginas"], "ids_eventos": sorted(luna._block_ids(block)),
              "limites": limits}
    if bounds is None and _block_pending(block) and (possible := _protection_bounds(block, pages)) is not None:
        result["limites_possiveis"] = _numbered_limits(possible)
    return result


def _unit_extent(unit, pages):
    evidence = unit.get("evidencias")
    if not isinstance(evidence, list):
        return None
    locations = [_citation_bounds(item, pages) for item in evidence]
    if not locations or any(location is None for location in locations):
        return None
    return min(start for start, _ in locations), max(end for _, end in locations)


def _points_in_intervals(points, selected):
    start = end = None
    for point in points:
        if point in selected:
            start = start or point
            end = point
        elif start is not None:
            yield start, end
            start = end = None
    if start is not None:
        yield start, end


def _missing_intervals(pending, preserved, pages):
    certified = [(bounds, luna._block_ids(block)) for block in preserved
                 if (bounds := _bounds(block, pages)) is not None]
    intervals = set()
    uncovered = set()
    for block in pending:
        bounds = _protection_bounds(block, pages)
        if bounds is None:
            continue
        points = list(_document_position(bounds, pages))
        previous = [(extent, ids) for extent, ids in certified if _intervals_overlap(extent, bounds)]
        missing = {point for point in points if not any(start <= point <= end for (start, end), _ in previous)}
        uncovered.update(_points_in_intervals(points, missing))
        for unit in block["unidades_fonte"]:
            unit_ids = set(unit["ids_eventos"])
            extent = _unit_extent(unit, pages)
            if extent is None:
                # IDs reservados que não podem ser localizados impedem estreitar o recorte.
                if unit_ids - set().union(*(ids for _, ids in previous)):
                    missing.update(points)
            elif not any(start <= extent[0] <= extent[1] <= end and unit_ids <= ids
                         for (start, end), ids in previous):
                missing.update(point for point in points if extent[0] <= point <= extent[1])
        intervals.update(_points_in_intervals(points, missing))
    return ([_numbered_limits(interval) for interval in sorted(intervals)],
            [_numbered_limits(interval) for interval in sorted(uncovered)])


def _prior_act_titles(pages, targets, scope, context):
    """Localiza cabeçalhos anteriores, sem atribuir suas unidades às fichas."""
    headings = {}
    latest = None
    for page in luna._window(targets, len(pages)):
        if page > scope[-1]:
            break
        if page in scope and latest is not None and latest[0] not in context:
            headings.setdefault(latest, []).append(page)
        for line, text in enumerate(pages[page].splitlines(), 1):
            if ACT_HEADING.match(text):
                latest = (page, line)
    references = [{"paginas_alvo": target_pages, "titulo_ref": f"P{page}-L{line}"}
                  for (page, line), target_pages in headings.items()]
    continuation = {page for (start, _), target_pages in headings.items()
                    for page in range(start, target_pages[0])}
    return references, continuation


def next_batch(part, number, targets, pages, *, excluded=(), deferred=(), max_group_pages=luna.REVIEW_GROUP_PAGES):
    """Prepara o próximo recorte contíguo e mantém unidades inteiras nas fronteiras."""
    reviewed, records, inventory, _ = part
    target_set = set(targets)
    pending_inventory = [block for block in inventory if _block_pending(block)]
    linked = set().union(*(luna._block_ids(block) for block in inventory))
    pending_records = [record for record in records if luna._review_pending(record) or record["id"] not in linked]
    dependencies = ([_scope(block, target_set) for block in pending_inventory] +
                    [{luna._record_page(record)} for record in pending_records])
    pending = {row["pagina"] for row in reviewed if row["estado"] == "pendente"}
    pending.update(set().union(*dependencies))
    scopes = (scope for scope in _bounded_scopes(pending, dependencies, max_group_pages)
              if tuple(scope) not in excluded)
    scope = min(scopes, key=lambda item: tuple(item) in deferred, default=None)
    if scope is None:
        return None
    scope_set = set(scope)
    touched = [block for block in pending_inventory if _scope(block, scope_set)]
    affected_ids = set().union(*(luna._block_ids(block) for block in touched))
    preserved_records = [record for record in records if not luna._review_pending(record)
                         and (luna._record_page(record) in scope_set or record["id"] in affected_ids)]
    context = {page for target in scope for page in luna._window([target], len(pages))}
    context.intersection_update(luna._window(targets, len(pages)))
    prior_titles, act_pages = _prior_act_titles(pages, targets, scope, context)
    context.update(act_pages)
    for block in touched:
        context.update(luna._inventory_extent(block))
    for record in [*preserved_records, *pending_records]:
        if luna._record_page(record) in scope_set or record["id"] in affected_ids:
            context.update(record["paginas_origem"])
    source, references = luna._input(pages, scope, sorted(context))
    if prior_titles:
        source["titulos_anteriores"] = prior_titles
    preserved = [block for block in inventory if not _block_pending(block)]
    intervals, gaps = _missing_intervals(touched, preserved, pages)
    if gaps and gaps != intervals:
        source["lacunas_de_cobertura"] = gaps
    source.update(
        parte=number,
        inventario_pendente=[_inventory_prompt(block, pages) for block in touched],
        inventario_preservado=[_inventory_prompt(block, pages) for block in preserved if _scope(block, scope_set)],
        intervalos_pendentes=intervals,
        fichas_preservadas=luna._consolidation_view(preserved_records),
    )
    return luna._Completion(source, references, preserved)
