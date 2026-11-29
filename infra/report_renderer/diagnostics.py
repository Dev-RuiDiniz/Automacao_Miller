"""Diagnósticos documentais privados, separados de logs e relatórios finais."""

from __future__ import annotations

import json
import os
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path

DIAGNOSTICS_DIR = Path("/data/diagnostics")


class DiagnosticStorageError(OSError):
    pass


def diagnostic_context(value) -> dict:
    if value is None:
        return {}
    if (not isinstance(value, dict)
            or set(value) != {"submission_id", "attempt_number", "execution_id"}
            or type(value["attempt_number"]) is not int or value["attempt_number"] < 1
            or any(not isinstance(value[key], str)
                   or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value[key])
                   for key in ("submission_id", "execution_id"))):
        raise ValueError("Contexto de diagnóstico inválido.")
    return dict(value)


def load_first_analysis(reference, source_sha256, context, *, model, prompt_sha256, budget_state):
    """Carrega a primeira resposta registrada antes de qualquer nova chamada."""
    if (not re.fullmatch(r"ANV8D-[a-f0-9]{32}", reference)
            or not re.fullmatch(r"[a-f0-9]{64}", source_sha256)
            or context.get("attempt_number", 1) <= 1):
        raise DiagnosticStorageError("Identificador de retomada inválido.")
    try:
        directory = DIAGNOSTICS_DIR / source_sha256
        path, = directory.glob(f"tentativa-*/*/{reference}.json")
        if path.stat().st_size > 16 * 1024 * 1024:
            raise ValueError
        saved = json.loads(path.read_bytes())
        previous_context = diagnostic_context(saved["context"])
        previous_attempt = previous_context["attempt_number"]
        metrics = saved["metricas_chamadas"]
        if (saved["schema_version"] != 1 or saved["diagnostic_id"] != reference or saved["run_id"] != path.parent.name
                or saved["source_markdown_sha256"] != source_sha256 or saved["provider"] != "openai"
                or saved["model"] != model or saved["prompt_sha256"] != prompt_sha256
                or saved["orcamento_terra"] != budget_state
                or previous_context["submission_id"] != context["submission_id"]
                or previous_attempt >= context["attempt_number"] or path.parent.parent.name != f"tentativa-{previous_attempt}"
                or not isinstance(metrics, list) or len(metrics) != 1 or not isinstance(metrics[0], dict)
                or any(type(metrics[0].get(key)) is not int or metrics[0][key] <= 0
                       for key in ("prompt_tokens", "completion_tokens"))
                or not isinstance(saved["bloco"], dict) or not isinstance(saved["resposta_rejeitada"], dict)):
            raise ValueError
        return {"bloco": saved["bloco"], "resultado": saved["resposta_rejeitada"], "metricas": metrics[0],
                "diagnostico": reference, "execucao": previous_context["execution_id"]}
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        raise DiagnosticStorageError("Primeira resposta privada ausente, inválida ou incompatível.") from None


class DiagnosticWriter:
    def __init__(self, source_sha256: str, context: dict):
        self.context = diagnostic_context(context) if context else {}
        self.source_sha256 = source_sha256
        self.run_id = uuid.uuid4().hex
        if not re.fullmatch(r"[a-f0-9]{64}", source_sha256):
            raise ValueError("Hash da fonte de diagnóstico inválido.")
        attempt = self.context.get("attempt_number", "avulsa")
        self.directory = DIAGNOSTICS_DIR / source_sha256 / f"tentativa-{attempt}" / self.run_id
        try:
            self.directory.mkdir(parents=True, mode=0o700)
            # Os diretórios intermediários também contêm material documental privado.
            for directory in (self.directory.parent, self.directory.parent.parent, DIAGNOSTICS_DIR):
                directory.chmod(0o700)
        except OSError:
            raise DiagnosticStorageError("Não foi possível preparar o diagnóstico privado.") from None

    def __call__(self, diagnostic: dict) -> str:
        reference = "ANV8D-" + uuid.uuid4().hex
        path = self.directory / (reference + ".json")
        document = {
            **diagnostic,
            "schema_version": 1, "diagnostic_id": reference, "run_id": self.run_id,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "source_markdown_sha256": self.source_sha256,
            "context": self.context,
        }
        try:
            raw = json.dumps(document, ensure_ascii=False, allow_nan=False, indent=2).encode("utf-8")
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
        except (OSError, ValueError, TypeError):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            raise DiagnosticStorageError("Não foi possível preservar o diagnóstico privado.") from None
        return reference
