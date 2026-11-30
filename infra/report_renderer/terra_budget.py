"""Teto cumulativo do teste com Terra na API direta."""

import hashlib
import json

from .analysis_checkpoint import AnalysisCheckpoint, CheckpointStorageError, encode

MODEL = "gpt-6.1-terra"
DEFAULT_LIMIT_MICRODOLLARS = 30_000_000
MAX_INPUT_TOKENS = 1_050_000
MAX_OUTPUT_TOKENS = 128_000
LONG_CONTEXT_TOKENS = 272_000


def _upper_cost(input_tokens, output_tokens):
    # OpenAI Standard, com escrita em cache de 30 min para toda a entrada
    # e margem de 10% para tarifação regional. As taxas são em nanodólares.
    input_rate, output_rate = (2750, 8250) if input_tokens > LONG_CONTEXT_TOKENS else (1375, 5500)
    return (input_tokens * input_rate + output_tokens * output_rate + 999) // 1000


class BudgetPaused(Exception):
    pass


def checkpoint_for(submission_id):
    return AnalysisCheckpoint({"tipo": "orcamento_terra", "modelo": MODEL}, submission_id)


def responses_for(submission_id, source_hash, prompt_hash):
    return AnalysisCheckpoint({"tipo": "respostas_terra", "modelo": MODEL,
                               "fonte": source_hash, "prompt": prompt_hash}, submission_id)


class SavedResponses:
    def __init__(self, checkpoint):
        self.checkpoint = checkpoint
        saved = checkpoint.load()
        if saved is not None and not isinstance(saved, dict):
            raise CheckpointStorageError("Respostas salvas do Terra inválidas.")
        self.responses = saved if saved is not None else {}

    @staticmethod
    def key(messages, schema):
        # A persistência ordena chaves dos objetos. A ordem do JSON dentro da
        # mensagem documental não distingue solicitações equivalentes.
        document = dict(messages[-1], content=json.loads(messages[-1]["content"]))
        return hashlib.sha256(encode([*messages[:-1], document, schema])).hexdigest()

    def get(self, key):
        return self.responses.get(key)

    def review_history(self):
        reviews = [(key, item) for key, item in self.responses.items() if "revisao" in item]
        return sorted(reviews, key=lambda entry: entry[1]["revisao"]["chamada"])

    def save(self, key, result, metrics, review=None):
        response = {"resultado": result, "metricas": metrics}
        if review is not None:
            response["revisao"] = review
        updated = {**self.responses, key: response}
        self.checkpoint.save(updated)
        self.responses = updated


class TerraBudget:
    def __init__(self, checkpoint, limit_microdollars=DEFAULT_LIMIT_MICRODOLLARS):
        self.checkpoint = checkpoint
        self.limit_microdollars = limit_microdollars
        saved = checkpoint.load()
        if saved is None:
            saved = {"microdolares_comprometidos": 0, "chamadas": 0}
        if (not isinstance(saved, dict) or set(saved) != {"microdolares_comprometidos", "chamadas"}
                or any(type(value) is not int or value < 0 for value in saved.values())):
            raise CheckpointStorageError("Estado inválido do orçamento do Terra.")
        self.state = saved

    def reserve(self, output_limit):
        reservation = _upper_cost(MAX_INPUT_TOKENS, output_limit)
        committed = self.state["microdolares_comprometidos"]
        if committed + reservation > self.limit_microdollars:
            raise BudgetPaused(
                f"ORÇAMENTO PAUSADO: teste Terra com US$ {committed / 1_000_000:.2f} "
                f"comprometidos de US$ {self.limit_microdollars / 1_000_000:.2f}. A próxima chamada requer reservar "
                f"US$ {reservation / 1_000_000:.2f}."
            )
        self._save(committed + reservation, self.state["chamadas"] + 1)
        return reservation

    def settle(self, reservation, usage, output_limit):
        input_tokens = usage.get("prompt_tokens")
        output_tokens = usage.get("completion_tokens")
        if (type(input_tokens) is int and 0 <= input_tokens <= MAX_INPUT_TOKENS
                and type(output_tokens) is int and 0 <= output_tokens <= output_limit):
            cost = _upper_cost(input_tokens, output_tokens)
            self._save(self.state["microdolares_comprometidos"] - reservation + cost, self.state["chamadas"])

    def _save(self, committed, calls):
        state = {"microdolares_comprometidos": committed, "chamadas": calls}
        self.checkpoint.save(state)
        self.state = state
