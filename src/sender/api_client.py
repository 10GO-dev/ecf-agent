"""
Cliente HTTP para envío de comprobantes a la API de TekServices.
Soporta compresión gzip y zstd (default) con base64.
"""

import hashlib
import json
import os
from typing import Any, Dict, List, Optional

import httpx
from loguru import logger

from .compressor import compress_data


class APIError(Exception):
    """Error de comunicación con la API."""
    
    def __init__(self, message: str, status_code: Optional[int] = None, response: Optional[Dict] = None):
        super().__init__(message)
        self.status_code = status_code
        self.response = response


def build_invoice_idempotency_key(customer_rnc: str, environment: str, ecf_number: str) -> str:
    rnc = str(customer_rnc or "").strip()
    env = str(environment or "DEV").strip().upper()
    ecf = str(ecf_number or "").strip().upper()
    return f"{rnc}:{env}:{ecf}"[:128]


def build_batch_idempotency_key(customer_rnc: str, environment: str, ecf_numbers: List[str]) -> str:
    normalized = sorted({str(e or "").strip().upper() for e in ecf_numbers if str(e or "").strip()})
    if len(normalized) == 1:
        return build_invoice_idempotency_key(customer_rnc, environment, normalized[0])
    rnc = str(customer_rnc or "").strip()
    env = str(environment or "DEV").strip().upper()
    raw = f"{rnc}:{env}:{','.join(normalized)}".encode("utf-8")
    digest = hashlib.sha256(raw).hexdigest()[:32]
    return f"batch:{digest}"


class ECFApiClient:
    """
    Cliente para enviar comprobantes fiscales a la API de TekServices.
    
    Soporta autenticación por API Key (header x-api-key) y compresión de datos.
    """

    def __init__(self, config: Dict[str, Any]):
        """
        Inicializa el cliente API.
        
        Args:
            config: Configuración de la API (base_url, endpoint, api_key, timeout)
        """
        self.base_url = (config.get("base_url") or os.environ.get("ECF_API_URL") or "https://api.tekservices.com.do").rstrip("/")
        self.endpoint = config.get("endpoint") or "/private/ecf/invoices"
        self.api_key = config.get("api_key") or os.environ.get("ECF_API_KEY")
        self.environment = config.get("environment") or os.environ.get("ECF_ENVIRONMENT") or "DEV"
        self.timeout = config.get("timeout_seconds", 30)
        
        if not self.base_url:
            raise ValueError("base_url es requerido")
        if not self.api_key:
            raise ValueError("api_key es requerido para autenticación")
        
        # Cliente HTTP
        self._client: Optional[httpx.Client] = None

    def _get_client(self) -> httpx.Client:
        """Obtiene o crea el cliente HTTP."""
        if self._client is None:
            self._client = httpx.Client(
                base_url=self.base_url,
                timeout=self.timeout,
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    "User-Agent": "ECF-Agent/1.0",
                    "x-api-key": self.api_key,
                    "x-environment": self.environment,
                },
            )
        return self._client

    def close(self):
        """Cierra el cliente HTTP."""
        if self._client:
            self._client.close()
            self._client = None

    def send_batch(
        self,
        customer_rnc: str,
        invoices: List[Dict[str, Any]],
        compress: bool = True,
        compression_method: str = "zstd",
    ) -> Dict[str, Any]:
        """
        Envía un batch de facturas a la API.
        
        Args:
            customer_rnc: RNC del cliente (emisor)
            invoices: Lista de facturas con estructura:
                      {rnc_buyer, ecf, total_amount, invoice_data}
            compress: Si comprimir los datos de cada factura
            compression_method: Método de compresión ("gzip", "zstd", "none")
        
        Returns:
            Respuesta de la API
        
        Raises:
            APIError: Si hay error en el envío
        """
        # Determinar método efectivo
        effective_method = compression_method if compress else "none"
        
        # Construir payload según el formato del endpoint
        payload = {
            "rnc_customer": customer_rnc,
            "compression": effective_method,
            "invoices": [],
        }
        
        ecf_numbers: List[str] = []
        for invoice in invoices:
            invoice_data = invoice.get("invoice_data", {})
            ecf_str = str(invoice.get("ecf", ""))
            ecf_numbers.append(ecf_str)
            item_key = str(
                invoice.get("idempotency_key")
                or invoice.get("idempotencyKey")
                or build_invoice_idempotency_key(customer_rnc, self.environment, ecf_str)
            )[:128]

            invoice_payload = {
                "rnc_buyer": str(invoice.get("rnc_buyer", "")),
                "ecf": ecf_str,
                "total_amount": str(invoice.get("total_amount", "0.00")),
                "compression": effective_method,
                "idempotency_key": item_key,
            }

            invoice_payload["invoice_data"] = compress_data(invoice_data, method=effective_method)

            payload["invoices"].append(invoice_payload)

        batch_idempotency_key = build_batch_idempotency_key(customer_rnc, self.environment, ecf_numbers)
        logger.info(f"Enviando {len(invoices)} facturas para RNC {customer_rnc} (compresión: {effective_method})")
        logger.debug(f"URL: {self.base_url}{self.endpoint}")

        try:
            client = self._get_client()
            response = client.post(
                self.endpoint,
                json=payload,
                headers={"Idempotency-Key": batch_idempotency_key},
            )
            
            # Parsear respuesta
            try:
                response_data = response.json()
            except json.JSONDecodeError:
                response_data = {"raw": response.text}
            
            # Interceptar y asimilar DUPLICATE_INVOICE como éxito
            if isinstance(response_data, dict):
                errors = response_data.get("errors", [])
                if isinstance(errors, list) and errors:
                    for i in range(len(errors) - 1, -1, -1):
                        err = errors[i]
                        if isinstance(err, dict) and err.get("error") == "DUPLICATE_INVOICE":
                            ecf = err.get("ecf")
                            logger.info(f"Interceptado DUPLICATE_INVOICE para {ecf}. Asimilando como éxito.")
                            if "results" not in response_data:
                                response_data["results"] = []
                            response_data["results"].append({
                                "ecf": ecf,
                                "status": "success",
                                "dgii_status": "pending" 
                            })
                            errors.pop(i)
                            
                            if isinstance(response_data.get("invoices_failed"), int):
                                response_data["invoices_failed"] = max(0, response_data["invoices_failed"] - 1)
                            if isinstance(response_data.get("invoices_processed"), int):
                                response_data["invoices_processed"] += 1
                                
                    if not errors and response.status_code == 422:
                        response.status_code = 200
                        response_data.pop("error", None)
                        response_data.pop("message", None)

            # Verificar condiciones de error incluso si HTTP 200
            is_error = False
            error_reason = None

            def extract_error_detail(data: Any) -> Optional[str]:
                if isinstance(data, dict):
                    try:
                        return json.dumps(data, indent=2, ensure_ascii=False)
                    except Exception:
                        pass
                return str(data) if data is not None else None

            if response.status_code != 200:
                is_error = True
                error_detail = extract_error_detail(response_data)
                error_reason = f"HTTP {response.status_code}"
                if error_detail:
                    error_reason = f"{error_reason} - {error_detail}"
            else:
                if isinstance(response_data, dict):
                    sc = response_data.get("statusCode") or response_data.get("status")
                    if isinstance(sc, int) and sc != 200:
                        is_error = True
                        error_reason = f"statusCode in body: {sc}"

                    invoices_failed = response_data.get("invoices_failed")
                    if isinstance(invoices_failed, int) and invoices_failed > 0:
                        is_error = True
                        error_reason = f"invoices_failed={invoices_failed}"

                    if response_data.get("error") or response_data.get("errors"):
                        is_error = True
                        if not error_reason:
                            error_reason = "error field in response body"

                    message = response_data.get("message")
                    if isinstance(message, str) and "error" in message.lower():
                        is_error = True
                        if not error_reason:
                            error_reason = "message indicates error"

                    results = response_data.get("results") or response_data.get("invoices") or response_data.get("invoice_results")
                    if isinstance(results, list):
                        for r in results:
                            if isinstance(r, dict):
                                status = r.get("status")
                                if isinstance(status, str) and status.lower() not in ("ok", "success", "processed", "200", "retry_pending"):
                                    is_error = True
                                    error_reason = f"item status: {status}"
                                    break
                                if r.get("error") or r.get("errors"):
                                    is_error = True
                                    error_reason = "item error"
                                    break

            if is_error:
                error_detail = extract_error_detail(response_data) or str(response_data)
                logger.error(f"API returned error-like response (HTTP {response.status_code}):\n{error_detail} (reason: {error_reason})")
                raise APIError(
                    f"Error {response.status_code}:\n{error_detail}",
                    status_code=response.status_code,
                    response=response_data,
                )

            logger.info(f"Batch enviado exitosamente")
            return response_data
                
        except httpx.TimeoutException:
            logger.error(f"Timeout al enviar batch ({self.timeout}s)")
            raise APIError(f"Timeout después de {self.timeout} segundos")
        except httpx.RequestError as e:
            logger.error(f"Error de conexión: {e}")
            raise APIError(f"Error de conexión: {e}")

    def send_single(
        self,
        customer_rnc: str,
        invoice: Dict[str, Any],
        compress: bool = True,
        compression_method: str = "zstd",
    ) -> Dict[str, Any]:
        """
        Envía una sola factura a la API.
        
        Args:
            customer_rnc: RNC del cliente (emisor)
            invoice: Factura con estructura {rnc_buyer, ecf, total_amount, invoice_data}
            compress: Si comprimir los datos
            compression_method: Método de compresión
        
        Returns:
            Respuesta de la API
        """
        return self.send_batch(customer_rnc, [invoice], compress, compression_method)

    def sync_status(self, customer_rnc: str, ecf_numbers: List[str]) -> Dict[str, Any]:
        """
        Consulta el estado de uno o más ECFs al backend.
        
        Args:
            customer_rnc: RNC del cliente (emisor)
            ecf_numbers: Lista de números de comprobantes (e-CFs)
        
        Returns:
            Respuesta de la API con los estados actuales
        """
        if not ecf_numbers:
            return {"ok": True, "results": []}

        payload = {
            "rnc_customer": customer_rnc,
            "ecfs": ecf_numbers,
        }
        
        # Construir el endpoint de status-sync desde la base URL directamente
        # para no depender de cómo esté configurado self.endpoint
        status_endpoint = "/private/ecf/status-sync"
        
        logger.info(f"Consultando estado de {len(ecf_numbers)} ECFs...")
        
        try:
            client = self._get_client()
            response = client.post(status_endpoint, json=payload)
            
            try:
                response_data = response.json()
            except json.JSONDecodeError:
                response_data = {"raw": response.text}
            
            if response.status_code == 200:
                logger.info("Consulta de estados exitosa")
                return response_data
            else:
                logger.error(f"Error en API al consultar estados: {response.status_code} - {response_data}")
                raise APIError(
                    f"Error {response.status_code}: {response_data}",
                    status_code=response.status_code,
                    response=response_data,
                )
        except httpx.TimeoutException:
            logger.error(f"Timeout al consultar estados ({self.timeout}s)")
            raise APIError(f"Timeout al consultar estados")
        except httpx.RequestError as e:
            logger.error(f"Error de conexión al consultar estados: {e}")
            raise APIError(f"Error de conexión al consultar estados: {e}")

    def fetch_remote_config(self, etag: Optional[str] = None) -> tuple[int, Optional[Dict[str, Any]], Optional[str]]:
        headers = {}
        if etag:
            clean_etag = etag if etag.startswith('"') else f'"{etag}"'
            headers["If-None-Match"] = clean_etag

        client = self._get_client()
        endpoints = ["/private/ecf/agent/config", "/agent/config"]

        for ep in endpoints:
            try:
                response = client.get(ep, headers=headers)
                if response.status_code == 304:
                    return 304, None, etag

                if response.status_code == 200:
                    raw_etag = response.headers.get("etag") or response.headers.get("ETag")
                    new_etag = raw_etag.replace('"', '') if raw_etag else None
                    data = response.json()
                    return 200, data.get("data", data), new_etag
            except httpx.HTTPStatusError as e:
                if e.response.status_code == 304:
                    return 304, None, etag
            except Exception as e:
                logger.debug(f"Error fetching remote config from {ep}: {e}")

        return 0, None, None

    def send_heartbeat(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        client = self._get_client()
        endpoints = ["/private/ecf/agent/heartbeat", "/agent/heartbeat"]

        for ep in endpoints:
            try:
                response = client.post(ep, json=payload)
                if response.status_code == 200:
                    return response.json()
                elif response.status_code not in (404, 301, 302):
                    logger.warning(f"Heartbeat endpoint {ep} respondió HTTP {response.status_code}: {response.text}")
            except Exception as e:
                logger.debug(f"Heartbeat attempt to {ep} failed: {e}")

        return {"success": False, "config_outdated": False, "pending_commands": []}

    def send_command_result(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        client = self._get_client()
        endpoints = ["/private/ecf/agent/command-result", "/agent/command-result"]

        for ep in endpoints:
            try:
                response = client.post(ep, json=payload)
                if response.status_code == 200:
                    return response.json()
            except Exception as e:
                logger.debug(f"Command result send to {ep} failed: {e}")

        return {"success": False}

    def test_connection(self) -> bool:
        """
        Prueba la conexión a la API.
        
        Returns:
            True si la conexión es exitosa
        """
        try:
            client = self._get_client()
            response = client.get("/health")
            logger.info(f"Test de conexión API: {response.status_code}")
            return response.status_code in (200, 404)
        except Exception as e:
            logger.error(f"Error en test de conexión API: {e}")
            return False

    def __enter__(self):
        """Context manager: abrir cliente."""
        self._get_client()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """Context manager: cerrar cliente."""
        self.close()
        return False
