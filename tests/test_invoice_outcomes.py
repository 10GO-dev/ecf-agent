"""Cada factura se trata según su resultado (PRE-12-HU04). ERP y cola reales en SQLite, y HTTP simulado."""
import json
import sqlite3

import httpx
import pytest

from src.config import Config
from src.main import ECFAgent

E1, E2, E3 = "E310000000001", "E310000000002", "E310000000003"
STATUS = {"accepted": 1, "rejected": 2, "pending": 3, "conditional_accepted": 4}


class Erp:
    def __init__(self, tmp_path, **agent_options):
        self.path = tmp_path / "erp.db"
        with sqlite3.connect(self.path) as db:
            db.execute("CREATE TABLE f (id INTEGER, encf TEXT, estado TEXT DEFAULT '0', dgii TEXT DEFAULT '', motivo TEXT DEFAULT '')")
            db.executemany("INSERT INTO f (id, encf) VALUES (?, ?)", [(1, E1), (2, E2), (3, E3)])
        config = Config()
        config._config = {
            "agent": {"customer_rnc": "101010101", "batch_size": 10, "max_retries": 5, "retry_pace_seconds": 0, **agent_options},
            "api": {"base_url": "https://api.test", "api_key": "test", "compression": "none"},
            "queue": {"db_path": str(tmp_path / "queue.db")},
            "database": {
                "driver": "sqlite", "database": str(self.path), "ecf_field": "encf",
                "query": "SELECT id, encf FROM f WHERE estado = '0' LIMIT {batch_size}",
                "update_query": "UPDATE f SET estado = '1' WHERE id = {id}",
                "update_error_query": "UPDATE f SET estado = '2', motivo = '{error}' WHERE encf = '{ecf}'",
                "update_status_query": "UPDATE f SET dgii = '{status}', motivo = '{error}' WHERE encf = '{ecf}'",
                "pending_status_query": "SELECT id, encf FROM f WHERE estado = '1' AND dgii = ''",
                "status_mapping": STATUS,
            },
        }
        self.agent = ECFAgent(config)
        self.requests = []

    def answers(self, body, status_code=200):
        def handler(request):
            self.requests.append(json.loads(request.content))
            if isinstance(body, Exception):
                raise body
            return httpx.Response(status_code, json=body)

        self.agent.api_client._client = httpx.Client(base_url="https://api.test", transport=httpx.MockTransport(handler))
        return self

    def poll(self):
        self.agent.poll_invoices()
        return self

    def retry(self):
        with self.agent.retry_queue._get_connection() as db:
            db.execute("UPDATE pending_invoices SET next_retry_at = NULL")
        self.agent.retry_invoices()
        return self

    def row(self, ecf):
        with sqlite3.connect(self.path) as db:
            return db.execute("SELECT estado, dgii, motivo FROM f WHERE encf = ?", (ecf,)).fetchone()

    def queued(self):
        with self.agent.retry_queue._get_connection() as db:
            return [r["ecf_number"] for r in db.execute("SELECT ecf_number FROM pending_invoices WHERE status = 'pending' ORDER BY id")]


@pytest.fixture
def erp(tmp_path):
    return Erp(tmp_path)


def ok(ecf, dgii="accepted", **extra):
    return {"ecf": ecf, "status": "success", "dgii_status": dgii, **extra}


def error(ecf, **extra):
    return {"ecf": ecf, "status": "error", **extra}


OTHERS = [ok(E2), ok(E3, "pending")]

NOT_RETRIED = {
    "aceptada": (ok(E1, dgii_message="Aceptado"), ("1", "1", "")),
    "aceptada condicionalmente": (ok(E1, "conditional_accepted", dgii_message="Falta un dato"), ("1", "4", "Falta un dato")),
    "pendiente": (ok(E1, "pending"), ("1", "3", "")),
    "en cola del backend": ({"ecf": E1, "status": "retry_pending", "dgii_status": "not_sent"}, ("1", "", "")),
    "rechazada, respuesta actual": (ok(E1, "rejected", dgii_message="Total d'error"), ("1", "2", "Total d'error")),
    "rechazada, respuesta nueva": (
        error(E1, dgii_status="rejected", error="DGII_REJECTED", retryable=False, dgii_message="Total incorrecto"),
        ("1", "2", "Total incorrecto"),
    ),
    "rechazada, aunque se pueda repetir": (error(E1, dgii_status="rejected", retryable=True, message="Firma"), ("1", "2", "Firma")),
    "rechazada, motivo como objeto": (ok(E1, "rejected", dgii_message={"codigo": 1}), ("1", "2", '{"codigo": 1}')),
    "rechazada, motivo en dgii_error": (ok(E1, "rejected", dgii_error="Motivo"), ("1", "2", "Motivo")),
}


@pytest.mark.parametrize("item,expected", NOT_RETRIED.values(), ids=NOT_RETRIED.keys())
def test_result_is_saved_and_not_retried(erp, item, expected):
    erp.answers({"ok": True, "results": [item, *OTHERS], "errors": []}).poll().poll()
    assert erp.row(E1) == expected
    assert [erp.row(E2), erp.row(E3)] == [("1", "1", ""), ("1", "3", "")]
    assert erp.queued() == []
    assert len(erp.requests) == 1


FAILED = {
    "retryable false": (dict(error="DATOS", retryable=False, message="Corrija el RNC"), "Corrija el RNC"),
    "código conocido, sin retryable": (dict(error="INVALID_XSD", message="No cumple"), "No cumple"),
}


@pytest.mark.parametrize("where", ["results", "errors"])
@pytest.mark.parametrize("extra,reason", FAILED.values(), ids=FAILED.keys())
def test_failed_invoice_is_not_retried(erp, where, extra, reason):
    body = {"results": list(OTHERS), "errors": []}
    body[where].append(error(E1, **extra))
    erp.answers({**body, "invoices_failed": len(body["errors"])}).poll().poll()
    assert erp.row(E1) == ("2", "", reason)
    assert [erp.row(E2), erp.row(E3)] == [("1", "1", ""), ("1", "3", "")]
    assert erp.queued() == [] and len(erp.requests) == 1


RETRIED = {
    "retryable true": dict(error="SERVICE_UNAVAILABLE", retryable=True, message="x"),
    "retryable true con código conocido": dict(error="INVALID_XSD", retryable=True, message="x"),
    "otro código, sin retryable": dict(error="PROCESSING_ERROR", message="x"),
}


@pytest.mark.parametrize("extra", RETRIED.values(), ids=RETRIED.keys())
def test_retryable_invoice_goes_to_the_queue_alone(erp, extra):
    erp.answers({"results": OTHERS, "errors": [error(E1, **extra)]}).poll()
    assert erp.row(E1) == ("0", "", "")
    assert erp.queued() == [E1]
    assert [erp.row(E2), erp.row(E3)] == [("1", "1", ""), ("1", "3", "")]


def test_whole_batch_failing_is_read_per_invoice(erp):
    erp.answers({"error": "INVALID_XSD", "invoices_failed": 3, "errors": [
        error(E1, error="INVALID_XSD", message="No cumple"), error(E2, error="PROCESSING_ERROR"), error(E3, error="X", retryable=False, message="y"),
    ]}, 422).poll()
    assert (erp.row(E1), erp.row(E2), erp.row(E3)) == (("2", "", "No cumple"), ("0", "", ""), ("2", "", "y"))
    assert erp.queued() == [E2]


@pytest.mark.parametrize("body,status_code", [
    (httpx.ConnectError("sin red"), 0), (httpx.ReadTimeout("lento"), 0), ({"error": "INTERNAL_ERROR"}, 500),
], ids=["sin conexión", "sin respuesta", "error general"])
def test_batch_failure_queues_everything(erp, body, status_code):
    erp.answers(body, status_code).poll()
    assert erp.queued() == [E1, E2, E3]
    assert {erp.row(e) for e in (E1, E2, E3)} == {("0", "", "")}


def test_invoice_without_result_is_retried(erp):
    erp.answers({"results": OTHERS}).poll()
    assert erp.queued() == [E1]


@pytest.mark.parametrize("code", ["SEQUENCE_PENDING_VERIFICATION", "DUPLICATE_INVOICE"])
def test_sent_without_known_result_waits_for_the_sync(erp, code):
    erp.answers({"results": OTHERS, "errors": [error(E1, error=code, retryable=False, message="x")]}).poll()
    assert erp.row(E1) == ("1", "", "") and erp.queued() == []
    erp.answers({"results": [{"ecf": E1, "dgii_status": "rejected", "dgii_error": json.dumps("Total incorrecto")}]})
    erp.agent.sync_statuses()
    assert erp.row(E1) == ("1", "2", "Total incorrecto")


def test_rejected_on_retry_leaves_the_queue_without_pausing_the_rest(tmp_path):
    erp = Erp(tmp_path, retry_circuit_breaker_threshold=1).answers(httpx.ConnectError("sin red")).poll()
    erp.requests.clear()
    erp.answers({"results": [
        error(E1, dgii_status="rejected", dgii_message="Mal", retryable=False), error(E2, error="X", message="y", retryable=False), ok(E3),
    ]}).retry()
    assert (erp.row(E1), erp.row(E2), erp.row(E3)) == (("1", "2", "Mal"), ("2", "", "y"), ("1", "1", ""))
    assert erp.queued() == [] and len(erp.requests) == 3


def test_retryable_errors_still_pause_the_cycle(tmp_path):
    erp = Erp(tmp_path, retry_circuit_breaker_threshold=2).answers(httpx.ConnectError("sin red")).poll()
    erp.requests.clear()
    erp.answers({"errors": [error(e, error="SERVICE_UNAVAILABLE", retryable=True) for e in (E1, E2, E3)]}, 503).retry()
    assert len(erp.requests) == 2 and erp.queued() == [E1, E2, E3]


def test_debug_send_does_not_mark_failed_invoices_as_sent(erp, monkeypatch):
    monkeypatch.setattr(erp.agent.config, "sync_remote", lambda *_: False)
    erp.answers({"results": [ok(E2), ok(E3, "rejected", dgii_message="Mal")], "errors": [error(E1, error="PROCESSING_ERROR")]})
    erp.agent.debug_invoices(limit=10, send=True)
    assert (erp.row(E1), erp.row(E2), erp.row(E3)) == (("0", "", ""), ("1", "1", ""), ("1", "2", "Mal"))
    assert erp.queued() == []
