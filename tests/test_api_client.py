from unittest.mock import MagicMock, patch
import pytest
from src.sender.api_client import ECFApiClient, APIError


def test_send_batch_accepts_retry_pending():
    client = ECFApiClient({"base_url": "https://api.test", "api_key": "test-key"})
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = {
        "status": "success",
        "results": [
            {
                "ecf": "E310000000001",
                "status": "retry_pending",
                "dgii_status": "not_sent"
            }
        ]
    }

    with patch.object(client, "_get_client") as mock_get_client:
        mock_http = MagicMock()
        mock_http.post.return_value = mock_response
        mock_get_client.return_value = mock_http

        result = client.send_batch("101010101", [{"ecf": "E310000000001", "invoice_data": {}}], compress=False)
        assert result["status"] == "success"
        assert result["results"][0]["status"] == "retry_pending"


def test_send_batch_rejects_unknown_failure_status():
    client = ECFApiClient({"base_url": "https://api.test", "api_key": "test-key"})
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = {
        "status": "success",
        "results": [
            {
                "ecf": "E310000000001",
                "status": "unrecognized_error",
                "dgii_status": "error"
            }
        ]
    }

    with patch.object(client, "_get_client") as mock_get_client:
        mock_http = MagicMock()
        mock_http.post.return_value = mock_response
        mock_get_client.return_value = mock_http

        with pytest.raises(APIError):
            client.send_batch("101010101", [{"ecf": "E310000000001", "invoice_data": {}}], compress=False)


def test_send_batch_sends_deterministic_idempotency_keys():
    client = ECFApiClient({"base_url": "https://api.test", "api_key": "test-key", "environment": "PROD"})
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = {"status": "success", "results": []}

    with patch.object(client, "_get_client") as mock_get_client:
        mock_http = MagicMock()
        mock_http.post.return_value = mock_response
        mock_get_client.return_value = mock_http

        client.send_batch("101010101", [{"ecf": "E310000000001", "invoice_data": {}}], compress=False)
        first_call = mock_http.post.call_args
        first_headers = first_call.kwargs["headers"]
        first_payload = first_call.kwargs["json"]
        assert first_headers["Idempotency-Key"] == "101010101:PROD:E310000000001"
        assert first_payload["invoices"][0]["idempotency_key"] == "101010101:PROD:E310000000001"

        client.send_batch(
            "101010101",
            [
                {"ecf": "E310000000002", "invoice_data": {}},
                {"ecf": "E310000000001", "invoice_data": {}},
            ],
            compress=False,
        )
        second_headers = mock_http.post.call_args.kwargs["headers"]
        assert second_headers["Idempotency-Key"].startswith("batch:")
        assert len(second_headers["Idempotency-Key"]) <= 128

