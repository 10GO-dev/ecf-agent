from unittest.mock import MagicMock, patch
from src.config import Config
from src.main import ECFAgent
from src.queue.retry_queue import RetryQueue, compute_backoff_seconds
from src.sender.api_client import APIError


def test_compute_backoff_seconds_exponential_and_capped():
    assert compute_backoff_seconds(1, base_seconds=30, max_seconds=3600) == 30
    assert compute_backoff_seconds(2, base_seconds=30, max_seconds=3600) == 60
    assert compute_backoff_seconds(3, base_seconds=30, max_seconds=3600) == 120
    assert compute_backoff_seconds(10, base_seconds=30, max_seconds=600) == 600


def test_retry_queue_strict_fifo_and_backoff_gate(tmp_path):
    queue = RetryQueue(db_path=str(tmp_path / "queue.db"))
    queue.add("inv-1", "101010101", {"ecf": "E310000000001"}, ecf_number="E310000000001", initial_delay_seconds=0)
    queue.add("inv-2", "101010101", {"ecf": "E310000000002"}, ecf_number="E310000000002", initial_delay_seconds=0)
    queue.add("inv-delayed", "101010101", {"ecf": "E310000000003"}, ecf_number="E310000000003", initial_delay_seconds=600)

    with queue._get_connection() as conn:
        conn.execute("UPDATE pending_invoices SET created_at = '2026-01-01 00:01:00' WHERE invoice_id = 'inv-1'")
        conn.execute("UPDATE pending_invoices SET created_at = '2026-01-01 00:02:00' WHERE invoice_id = 'inv-2'")
        conn.commit()

    pending = queue.get_pending(max_retries=5, limit=10)
    assert [item["invoice_id"] for item in pending] == ["inv-1", "inv-2"]

    queue.update_attempt("inv-1", error_message="timeout", max_retries=5)
    pending_after_fail = queue.get_pending(max_retries=5, limit=10)
    assert [item["invoice_id"] for item in pending_after_fail] == ["inv-2"]


def test_retry_queue_archive_stale_to_dead_letter_preserves_records(tmp_path):
    queue = RetryQueue(db_path=str(tmp_path / "queue.db"))
    queue.add("old-inv", "101010101", {"ecf": "E310000000099"}, ecf_number="E310000000099", error_message="503", initial_delay_seconds=0)

    with queue._get_connection() as conn:
        conn.execute("UPDATE pending_invoices SET created_at = datetime('now', '-10 days') WHERE invoice_id = 'old-inv'")
        conn.commit()

    archived = queue.cleanup_old(max_age_days=7)
    assert archived == 1
    assert queue.count() == 0

    stats = queue.get_stats()
    assert stats["total_pending"] == 0
    assert stats["total_dead_letter"] == 1

    dead_items = queue.get_dead_letter()
    assert len(dead_items) == 1
    assert dead_items[0]["invoice_id"] == "old-inv"
    assert dead_items[0]["payload"]["ecf"] == "E310000000099"


def test_agent_retry_invoices_circuit_breaker_and_dead_letter(tmp_path):
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        f"""
agent:
  customer_rnc: "101010101"
  batch_size: 10
  max_retries: 2
  retry_pace_seconds: 0
  retry_circuit_breaker_threshold: 2
api:
  base_url: "https://api.tekservices.com.do"
  api_key: "secret"
database:
  driver: "sqlite"
  database: "{str(tmp_path / 'erp.db').replace(chr(92), '/')}"
queue:
  db_path: "{str(tmp_path / 'queue.db').replace(chr(92), '/')}"
""",
        encoding="utf-8",
    )
    cfg = Config(str(cfg_file))
    agent = ECFAgent(cfg)
    agent.db_connector = MagicMock()
    agent.db_connector.__enter__ = MagicMock(return_value=agent.db_connector)
    agent.db_connector.__exit__ = MagicMock(return_value=False)

    for idx in (1, 2, 3):
        agent.retry_queue.add(
            f"inv-{idx}",
            "101010101",
            {"ecf": f"E31000000000{idx}", "invoice_data": {}},
            ecf_number=f"E31000000000{idx}",
            initial_delay_seconds=0,
        )

    with patch.object(agent.api_client, "send_single", side_effect=APIError("DGII 503", status_code=503)):
        agent.retry_invoices()

    assert agent.retry_queue.get_stats()["total_dead_letter"] == 2
    assert agent.retry_queue.count() == 1
