"""
Qué hacer con cada factura según la respuesta del backend (PRE-12-HU04).

Entiende la respuesta actual, donde una rechazada llega con `status: "success"`, y la nueva, donde llega con
`status: "error"` y el campo `retryable`.
"""

import json
from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable, Dict, List, Optional

SUCCESS_STATUSES = {"ok", "success", "processed", "200", "retry_pending"}

# El backend ya tiene la factura o no sabe cómo terminó el envío. Su estado llega con la sincronización
AWAITING_STATUS_CODES = {"DUPLICATE_INVOICE", "SEQUENCE_PENDING_VERIFICATION"}


class OutcomeKind(Enum):
    SENT = "sent"  # aceptada o pendiente
    REJECTED = "rejected"  # rechazada por DGII: repetir el mismo envío no sirve
    FAILED = "failed"  # no se puede procesar hasta corregirla en el ERP
    RETRY = "retry"  # se puede repetir el mismo envío


@dataclass(frozen=True)
class InvoiceOutcome:
    kind: OutcomeKind
    reason: str = ""
    dgii_status: Optional[str] = None
    track_id: str = ""


def to_text(value: Any) -> str:
    """Los mensajes pueden llegar como texto, como objeto o como texto convertido a JSON."""
    if value is None:
        return ""
    if isinstance(value, str):
        if value.startswith('"'):
            try:
                decoded = json.loads(value)
                return decoded if isinstance(decoded, str) else value
            except ValueError:
                pass
        return value
    return json.dumps(value, ensure_ascii=False)


def dgii_reason(item: Dict[str, Any]) -> str:
    return to_text(item.get("dgii_message")) or to_text(item.get("dgii_error"))


def _classify(item: Dict[str, Any], is_known_validation_error: Callable[[Dict[str, Any]], bool]) -> InvoiceOutcome:
    status = str(item.get("status") or "").lower()
    dgii_status = str(item.get("dgii_status") or "").lower()
    track_id = str(item.get("dgii_track_id") or "")
    code = str(item.get("error") or item.get("code") or "").upper()

    if dgii_status == "rejected":
        reason = dgii_reason(item) or to_text(item.get("message")) or "Rechazada por DGII"
        return InvoiceOutcome(OutcomeKind.REJECTED, reason, dgii_status, track_id)

    if dgii_status in ("accepted", "conditional_accepted"):
        reason = dgii_reason(item) if dgii_status == "conditional_accepted" else to_text(item.get("dgii_error"))
        return InvoiceOutcome(OutcomeKind.SENT, reason, dgii_status, track_id)

    if code in AWAITING_STATUS_CODES:
        return InvoiceOutcome(OutcomeKind.SENT)

    has_error = bool(item.get("error") or item.get("errors")) or bool(status and status not in SUCCESS_STATUSES)
    if not has_error:
        return InvoiceOutcome(OutcomeKind.SENT, to_text(item.get("dgii_error")), dgii_status or status or None, track_id)

    reason = to_text(item.get("message")) or dgii_reason(item) or to_text(item.get("error")) or "Error sin detalle"
    retryable = item.get("retryable")
    if not isinstance(retryable, bool):
        retryable = not is_known_validation_error(item)
    return InvoiceOutcome(OutcomeKind.RETRY if retryable else OutcomeKind.FAILED, reason)


def invoice_items(response: Any) -> List[Dict[str, Any]]:
    """Elementos de la respuesta que hablan de una factura concreta."""
    if not isinstance(response, dict):
        return []
    items: List[Dict[str, Any]] = []
    for value in (
        response.get("errors"),
        response.get("results") or response.get("invoices") or response.get("invoice_results"),
    ):
        if isinstance(value, list):
            for item in value:
                if not isinstance(item, dict) or not item.get("ecf"):
                    continue
                # Lo que venga en `errors` es un error aunque no lo diga
                items.append({"status": "error", **item} if value is response.get("errors") else item)
    return items


def classify_response(
    response: Any, is_known_validation_error: Callable[[Dict[str, Any]], bool]
) -> Dict[str, InvoiceOutcome]:
    """Resultado de cada factura por su e-NCF. Si aparece dos veces, vale el de `results`."""
    return {str(item["ecf"]): _classify(item, is_known_validation_error) for item in invoice_items(response)}
