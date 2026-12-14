"""
Cola de reintentos usando SQLite.
Almacena facturas que no se pudieron enviar para reintentar más tarde.
"""

import json
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional

from loguru import logger


def compute_backoff_seconds(attempts: int, base_seconds: int = 30, max_seconds: int = 3600) -> int:
    exponent = max(0, int(attempts) - 1)
    return min(int(base_seconds) * (2 ** exponent), int(max_seconds))


class RetryQueue:
    """
    Cola persistente para reintentos de facturas fallidas.

    Usa SQLite para almacenar las facturas que no se pudieron enviar,
    permitiendo reintentar el envío más tarde con backoff exponencial,
    orden cronológico estricto y respaldo en dead_letter.
    """

    def __init__(self, db_path: str = "./data/queue.db", base_backoff_seconds: int = 30, max_backoff_seconds: int = 3600):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.base_backoff_seconds = base_backoff_seconds
        self.max_backoff_seconds = max_backoff_seconds
        self._init_db()
        logger.info(f"Cola de reintentos inicializada: {self.db_path}")

    def _init_db(self):
        with self._get_connection() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS pending_invoices (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    invoice_id TEXT UNIQUE NOT NULL,
                    customer_rnc TEXT NOT NULL,
                    ecf_type TEXT,
                    ecf_number TEXT,
                    payload TEXT NOT NULL,
                    error_message TEXT,
                    attempts INTEGER DEFAULT 0,
                    last_attempt TIMESTAMP,
                    next_retry_at TIMESTAMP,
                    status TEXT NOT NULL DEFAULT 'pending',
                    dead_letter_at TIMESTAMP,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            columns = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(pending_invoices)").fetchall()
            }
            if "next_retry_at" not in columns:
                conn.execute("ALTER TABLE pending_invoices ADD COLUMN next_retry_at TIMESTAMP")
            if "status" not in columns:
                conn.execute("ALTER TABLE pending_invoices ADD COLUMN status TEXT NOT NULL DEFAULT 'pending'")
            if "dead_letter_at" not in columns:
                conn.execute("ALTER TABLE pending_invoices ADD COLUMN dead_letter_at TIMESTAMP")

            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_pending_attempts 
                ON pending_invoices(attempts, last_attempt)
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_pending_status_next_retry
                ON pending_invoices(status, next_retry_at, created_at)
            """)

            conn.commit()

    def _get_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        return conn

    def add(
        self,
        invoice_id: str,
        customer_rnc: str,
        payload: Dict[str, Any],
        ecf_type: Optional[str] = None,
        ecf_number: Optional[str] = None,
        error_message: Optional[str] = None,
        initial_delay_seconds: Optional[int] = None,
    ) -> bool:
        try:
            with self._get_connection() as conn:
                existing = conn.execute(
                    "SELECT attempts FROM pending_invoices WHERE invoice_id = ?",
                    (invoice_id,),
                ).fetchone()
                next_attempts = (int(existing["attempts"]) if existing else 0) + 1
                delay_seconds = (
                    max(0, int(initial_delay_seconds))
                    if initial_delay_seconds is not None
                    else compute_backoff_seconds(
                        next_attempts,
                        base_seconds=self.base_backoff_seconds,
                        max_seconds=self.max_backoff_seconds,
                    )
                )

                conn.execute(
                    """
                    INSERT INTO pending_invoices
                    (invoice_id, customer_rnc, ecf_type, ecf_number, payload, error_message, attempts, last_attempt, next_retry_at, status, dead_letter_at)
                    VALUES (?, ?, ?, ?, ?, ?, 1, CURRENT_TIMESTAMP, datetime('now', '+' || ? || ' seconds'), 'pending', NULL)
                    ON CONFLICT(invoice_id) DO UPDATE SET
                        customer_rnc = excluded.customer_rnc,
                        ecf_type = excluded.ecf_type,
                        ecf_number = excluded.ecf_number,
                        payload = excluded.payload,
                        error_message = excluded.error_message,
                        attempts = pending_invoices.attempts + 1,
                        last_attempt = CURRENT_TIMESTAMP,
                        next_retry_at = datetime('now', '+' || ? || ' seconds'),
                        status = 'pending',
                        dead_letter_at = NULL
                    """,
                    (
                        invoice_id,
                        customer_rnc,
                        ecf_type,
                        ecf_number,
                        json.dumps(payload, ensure_ascii=False),
                        error_message,
                        delay_seconds,
                        delay_seconds,
                    ),
                )
                conn.commit()
                logger.debug(f"Factura {invoice_id} en cola (intento {next_attempts}, próximo reintento en {delay_seconds}s)")
                return True
        except Exception as e:
            logger.error(f"Error agregando factura a cola: {e}")
            return False

    def get_pending(self, max_retries: int = 5, limit: int = 50) -> List[Dict[str, Any]]:
        with self._get_connection() as conn:
            cursor = conn.execute(
                """
                SELECT id, invoice_id, customer_rnc, ecf_type, ecf_number,
                       payload, error_message, attempts, last_attempt, next_retry_at,
                       status, dead_letter_at, created_at
                FROM pending_invoices
                WHERE status = 'pending'
                  AND attempts < ?
                  AND (next_retry_at IS NULL OR next_retry_at <= CURRENT_TIMESTAMP)
                ORDER BY created_at ASC, id ASC
                LIMIT ?
                """,
                (max_retries, limit),
            )

            results = []
            for row in cursor.fetchall():
                results.append({
                    "id": row["id"],
                    "invoice_id": row["invoice_id"],
                    "customer_rnc": row["customer_rnc"],
                    "ecf_type": row["ecf_type"],
                    "ecf_number": row["ecf_number"],
                    "payload": json.loads(row["payload"]),
                    "error_message": row["error_message"],
                    "attempts": row["attempts"],
                    "last_attempt": row["last_attempt"],
                    "next_retry_at": row["next_retry_at"],
                    "status": row["status"],
                    "dead_letter_at": row["dead_letter_at"],
                    "created_at": row["created_at"],
                })

            logger.debug(f"Obtenidas {len(results)} facturas pendientes de reintento")
            return results

    def remove(self, invoice_id: str) -> bool:
        try:
            with self._get_connection() as conn:
                cursor = conn.execute(
                    "DELETE FROM pending_invoices WHERE invoice_id = ?",
                    (invoice_id,),
                )
                conn.commit()
                if cursor.rowcount > 0:
                    logger.debug(f"Factura {invoice_id} eliminada de cola de reintentos")
                    return True
                return False
        except Exception as e:
            logger.error(f"Error eliminando factura de cola: {e}")
            return False

    def exists(self, invoice_id: str) -> bool:
        try:
            with self._get_connection() as conn:
                cursor = conn.execute(
                    "SELECT 1 FROM pending_invoices WHERE invoice_id = ? AND status = 'pending'",
                    (invoice_id,),
                )
                return cursor.fetchone() is not None
        except Exception as e:
            logger.error(f"Error verificando existencia en cola: {e}")
            return False

    def update_attempt(
        self,
        invoice_id: str,
        error_message: Optional[str] = None,
        max_retries: Optional[int] = None,
    ) -> int:
        try:
            with self._get_connection() as conn:
                row = conn.execute(
                    "SELECT attempts FROM pending_invoices WHERE invoice_id = ?",
                    (invoice_id,),
                ).fetchone()
                current_attempts = int(row["attempts"]) if row else 0
                new_attempts = current_attempts + 1

                if max_retries is not None and new_attempts >= max_retries:
                    conn.execute(
                        """
                        UPDATE pending_invoices
                        SET attempts = ?,
                            last_attempt = CURRENT_TIMESTAMP,
                            error_message = ?,
                            status = 'dead_letter',
                            dead_letter_at = CURRENT_TIMESTAMP
                        WHERE invoice_id = ?
                        """,
                        (new_attempts, error_message, invoice_id),
                    )
                    conn.commit()
                    logger.error(f"Factura {invoice_id} movida a dead_letter tras {new_attempts} intentos: {error_message}")
                    return new_attempts

                delay_seconds = compute_backoff_seconds(
                    new_attempts,
                    base_seconds=self.base_backoff_seconds,
                    max_seconds=self.max_backoff_seconds,
                )
                conn.execute(
                    """
                    UPDATE pending_invoices
                    SET attempts = ?,
                        last_attempt = CURRENT_TIMESTAMP,
                        next_retry_at = datetime('now', '+' || ? || ' seconds'),
                        error_message = ?
                    WHERE invoice_id = ?
                    """,
                    (new_attempts, delay_seconds, error_message, invoice_id),
                )
                conn.commit()
                return new_attempts
        except Exception as e:
            logger.error(f"Error actualizando intento: {e}")
            return 0

    def mark_dead_letter(self, invoice_id: str, error_message: Optional[str] = None) -> bool:
        try:
            with self._get_connection() as conn:
                cursor = conn.execute(
                    """
                    UPDATE pending_invoices
                    SET status = 'dead_letter',
                        dead_letter_at = CURRENT_TIMESTAMP,
                        error_message = COALESCE(?, error_message)
                    WHERE invoice_id = ?
                    """,
                    (error_message, invoice_id),
                )
                conn.commit()
                if cursor.rowcount > 0:
                    logger.error(f"ALERTA DEAD_LETTER: Factura {invoice_id} preservada en dead_letter para revisión manual.")
                    return True
                return False
        except Exception as e:
            logger.error(f"Error marcando factura en dead_letter: {e}")
            return False

    def get_dead_letter(self, limit: int = 50) -> List[Dict[str, Any]]:
        with self._get_connection() as conn:
            cursor = conn.execute(
                """
                SELECT id, invoice_id, customer_rnc, ecf_type, ecf_number,
                       payload, error_message, attempts, last_attempt, dead_letter_at, created_at
                FROM pending_invoices
                WHERE status = 'dead_letter'
                ORDER BY dead_letter_at DESC, created_at ASC
                LIMIT ?
                """,
                (limit,),
            )
            return [
                {
                    "id": row["id"],
                    "invoice_id": row["invoice_id"],
                    "customer_rnc": row["customer_rnc"],
                    "ecf_type": row["ecf_type"],
                    "ecf_number": row["ecf_number"],
                    "payload": json.loads(row["payload"]),
                    "error_message": row["error_message"],
                    "attempts": row["attempts"],
                    "last_attempt": row["last_attempt"],
                    "dead_letter_at": row["dead_letter_at"],
                    "created_at": row["created_at"],
                }
                for row in cursor.fetchall()
            ]

    def get_stats(self) -> Dict[str, Any]:
        with self._get_connection() as conn:
            total = conn.execute(
                "SELECT COUNT(*) as count FROM pending_invoices WHERE status = 'pending'"
            ).fetchone()["count"]
            total_dead_letter = conn.execute(
                "SELECT COUNT(*) as count FROM pending_invoices WHERE status = 'dead_letter'"
            ).fetchone()["count"]

            by_attempts = {}
            for row in conn.execute(
                "SELECT attempts, COUNT(*) as count FROM pending_invoices WHERE status = 'pending' GROUP BY attempts"
            ).fetchall():
                by_attempts[row["attempts"]] = row["count"]

            oldest = conn.execute(
                "SELECT MIN(created_at) as oldest FROM pending_invoices WHERE status = 'pending'"
            ).fetchone()["oldest"]

            return {
                "total_pending": total,
                "total_dead_letter": total_dead_letter,
                "by_attempts": by_attempts,
                "oldest_pending": oldest,
            }

    def count(self) -> int:
        try:
            with self._get_connection() as conn:
                row = conn.execute(
                    "SELECT COUNT(*) as count FROM pending_invoices WHERE status = 'pending'"
                ).fetchone()
                return int(row["count"]) if row else 0
        except Exception:
            return 0

    def archive_stale_to_dead_letter(self, max_age_days: int = 7) -> int:
        with self._get_connection() as conn:
            cursor = conn.execute(
                """
                UPDATE pending_invoices
                SET status = 'dead_letter',
                    dead_letter_at = CURRENT_TIMESTAMP,
                    error_message = CASE
                        WHEN error_message IS NULL OR error_message = '' THEN '[ARCHIVED_STALE_DEAD_LETTER]'
                        ELSE error_message || ' [ARCHIVED_STALE_DEAD_LETTER]'
                    END
                WHERE status = 'pending'
                  AND created_at < datetime('now', '-' || ? || ' days')
                """,
                (max_age_days,),
            )
            conn.commit()
            archived = cursor.rowcount

            if archived > 0:
                logger.error(
                    f"ALERTA: {archived} factura(s) con más de {max_age_days} días movida(s) a dead_letter sin eliminar datos."
                )

            return archived

    def cleanup_old(self, max_age_days: int = 7) -> int:
        return self.archive_stale_to_dead_letter(max_age_days=max_age_days)
