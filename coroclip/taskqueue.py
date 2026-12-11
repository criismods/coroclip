"""Cola persistente de tareas en SQLite (tabla `tasks` de data/state.db).

Dos trabajadores por recurso:
- Uno "pesado" (render/transcribe/summary) con candado: solo un proceso
  pesado a la vez (ffmpeg/Whisper no se pisan entre si).
- Uno "liviano" (publish) que puede correr en paralelo al pesado.

La captura de un directo NUNCA entra a la cola: solo el procesamiento de
sus ventanas (como tareas `render` de prioridad baja). Las tareas que
quedaron en `running` de una sesion anterior vuelven a `queued` al arrancar.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable

from .util import ensure_dir

# Tipos de tarea y prioridad por defecto (mayor = antes).
HEAVY_KINDS = ("render", "transcribe", "summary", "rerender")
LIGHT_KINDS = ("publish",)
KINDS = HEAVY_KINDS + LIGHT_KINDS
STATUSES = ("queued", "running", "done", "failed", "cancelled")

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL DEFAULT '{}',
    priority INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'queued',
    created_at TEXT,
    started_at TEXT,
    finished_at TEXT,
    error TEXT DEFAULT '',
    attempts INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_tasks_pick ON tasks(status, priority DESC, created_at);
"""

# Columnas anadidas despues de la primera version: ALTER TABLE solo si faltan
# (mismo patron seguro que state.MIGRATIONS).
MIGRATIONS = {
    "error": "TEXT DEFAULT ''",
    "attempts": "INTEGER NOT NULL DEFAULT 0",
}

# Tope de reintentos automaticos al arrancar: una tarea que ya se intento
# varias veces y sigue incompleta (p. ej. el usuario cerro la app en medio)
# se cierra como fallida en vez de revivir en cada arranque.
MAX_AUTO_ATTEMPTS = 3


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


@dataclass
class TaskContext:
    """Lo que recibe el handler de una tarea mientras corre."""
    id: str
    kind: str
    attempt: int
    stop_event: threading.Event = field(default_factory=threading.Event)


class TaskQueue:
    """Cola persistente con workers por recurso; thread-safe."""

    def __init__(self, db_path: Path, *, log: Callable = print, start_workers: bool = True):
        self.db_path = Path(db_path)
        ensure_dir(self.db_path.parent)
        self.log = log
        # Una sola conexion compartida entre hilos, serializada con _db_lock.
        self.conn = sqlite3.connect(str(self.db_path), check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA busy_timeout=5000")
        self._db_lock = threading.Lock()
        with self._db_lock:
            self.conn.executescript(SCHEMA)
            self._migrate()
        self._handlers: dict[str, Callable] = {}
        # Estado en memoria por tarea: stop_event, resultado y aviso de fin.
        self._runtime: dict[str, dict] = {}
        self._cond = threading.Condition()
        self.heavy_lock = threading.Lock()  # candado: 1 proceso pesado a la vez
        self._stopping = threading.Event()
        self._workers: list[threading.Thread] = []
        recovered = self.recover()
        if recovered:
            self.log(f"[cola] {recovered} tarea(s) de la sesion anterior recuperada(s) a 'queued'")
        if start_workers:
            self.start_workers()

    # -- esquema ----------------------------------------------------------
    def _migrate(self):
        existing = {row[1] for row in self.conn.execute("PRAGMA table_info(tasks)")}
        for column, definition in MIGRATIONS.items():
            if column not in existing:
                self.conn.execute(f"ALTER TABLE tasks ADD COLUMN {column} {definition}")

    def recover(self) -> int:
        """Tareas que quedaron en 'running' (cierre inesperado) vuelven a cola.

        Con tope: si ya lleva MAX_AUTO_ATTEMPTS intentos, se cierra como
        fallida para no re-procesar el mismo video en cada arranque.
        """
        with self._db_lock:
            cursor = self.conn.execute(
                "UPDATE tasks SET status='queued', started_at=NULL "
                "WHERE status='running' AND attempts < ?",
                (MAX_AUTO_ATTEMPTS,),
            )
            requeued = cursor.rowcount or 0
            abandoned = self.conn.execute(
                "UPDATE tasks SET status='failed', finished_at=?, error=? "
                "WHERE status='running'",
                (_now(),
                 "Quedo incompleta tras varios intentos y no se reintenta sola. "
                 "Volve a enviar el trabajo si lo necesitas."),
            )
            if abandoned.rowcount:
                self.log(f"[cola] {abandoned.rowcount} tarea(s) vieja(s) cancelada(s): "
                         "superaron el tope de reintentos automaticos")
            return requeued

    # -- registro y envio ---------------------------------------------------
    def register(self, kind: str, handler: Callable) -> None:
        """Asocia un tipo de tarea con su ejecutor: handler(payload, ctx)."""
        if kind not in KINDS:
            raise ValueError(f"Tipo de tarea desconocido: {kind}")
        self._handlers[kind] = handler

    def start_workers(self) -> None:
        if self._workers:
            return
        for name, kinds, heavy in (("pesado", HEAVY_KINDS, True), ("liviano", LIGHT_KINDS, False)):
            thread = threading.Thread(target=self._worker, args=(kinds, heavy),
                                      name=f"cola-{name}", daemon=True)
            self._workers.append(thread)
            thread.start()

    def submit(self, kind: str, payload: dict, priority: int = 0) -> str:
        """Encola una tarea y devuelve su id (mayor prioridad = antes)."""
        if kind not in KINDS:
            raise ValueError(f"Tipo de tarea desconocido: {kind}")
        task_id = f"{datetime.now():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:6]}"
        with self._db_lock:
            self.conn.execute(
                "INSERT INTO tasks (id, kind, payload, priority, status, created_at, attempts) "
                "VALUES (?, ?, ?, ?, 'queued', ?, 0)",
                (task_id, kind, json.dumps(payload or {}, ensure_ascii=False), int(priority), _now()),
            )
        self._entry(task_id)
        with self._cond:
            self._cond.notify_all()
        return task_id

    # -- consulta -----------------------------------------------------------
    def _row_to_dict(self, row: sqlite3.Row) -> dict:
        data = dict(row)
        try:
            data["payload"] = json.loads(data.get("payload") or "{}")
        except ValueError:
            data["payload"] = {}
        return data

    def get(self, task_id: str) -> dict | None:
        with self._db_lock:
            row = self.conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        return self._row_to_dict(row) if row else None

    def list_tasks(self, limit: int = 100, status: str | None = None) -> list[dict]:
        sql = "SELECT * FROM tasks"
        args: list = []
        if status:
            sql += " WHERE status=?"
            args.append(status)
        sql += " ORDER BY created_at DESC, rowid DESC LIMIT ?"
        args.append(int(limit))
        with self._db_lock:
            rows = self.conn.execute(sql, args).fetchall()
        return [self._row_to_dict(row) for row in rows]

    def queued_count(self) -> int:
        with self._db_lock:
            row = self.conn.execute("SELECT COUNT(*) FROM tasks WHERE status='queued'").fetchone()
        return int(row[0])

    # -- cancelacion y espera -----------------------------------------------
    def cancel(self, task_id: str) -> bool:
        """Cancela una tarea en cola o pide detener la que esta corriendo."""
        task = self.get(task_id)
        if not task:
            return False
        if task["status"] == "queued":
            with self._db_lock:
                self.conn.execute(
                    "UPDATE tasks SET status='cancelled', finished_at=? WHERE id=? AND status='queued'",
                    (_now(), task_id),
                )
            entry = self._entry(task_id)
            entry["done"].set()
            with self._cond:
                self._cond.notify_all()
            return True
        if task["status"] == "running":
            # El worker/handler decide el final usando el stop_event existente.
            self._entry(task_id)["stop"].set()
            return True
        return False

    def wait(self, task_id: str, timeout: float | None = None) -> dict:
        """Espera el fin de una tarea y devuelve {id, status, error, result}."""
        entry = self._entry(task_id)
        entry["done"].wait(timeout)
        task = self.get(task_id) or {"status": "failed", "error": "tarea desconocida"}
        return {
            "id": task_id,
            "status": task.get("status", "failed"),
            "error": task.get("error") or "",
            "result": entry.get("result"),
        }

    # -- workers ------------------------------------------------------------
    def _entry(self, task_id: str) -> dict:
        entry = self._runtime.get(task_id)
        if entry is None:
            entry = {"stop": threading.Event(), "done": threading.Event(), "result": None}
            self._runtime[task_id] = entry
        return entry

    def _pick(self, kinds: tuple) -> sqlite3.Row | None:
        """Toma la tarea en cola de mayor prioridad (y mas antigua) del recurso."""
        marks = ",".join("?" for _ in kinds)
        with self._db_lock:
            row = self.conn.execute(
                f"SELECT * FROM tasks WHERE status='queued' AND kind IN ({marks}) "
                "ORDER BY priority DESC, created_at ASC, rowid ASC LIMIT 1",
                kinds,
            ).fetchone()
            if row is None:
                return None
            self.conn.execute(
                "UPDATE tasks SET status='running', started_at=?, attempts=attempts+1 WHERE id=?",
                (_now(), row["id"]),
            )
            return row

    def _worker(self, kinds: tuple, heavy: bool) -> None:
        while not self._stopping.is_set():
            with self._cond:
                row = self._pick(kinds)
                while row is None and not self._stopping.is_set():
                    self._cond.wait(timeout=0.5)
                    row = self._pick(kinds)
            if row is None:
                break
            task_id = row["id"]
            entry = self._entry(task_id)
            ctx = TaskContext(id=task_id, kind=row["kind"],
                              attempt=int(row["attempts"] or 0), stop_event=entry["stop"])
            try:
                payload = json.loads(row["payload"] or "{}")
            except ValueError:
                payload = {}
            handler = self._handlers.get(row["kind"])
            status, error = "done", ""
            try:
                if handler is None:
                    raise RuntimeError(f"sin handler registrado para '{row['kind']}'")
                if heavy:
                    with self.heavy_lock:
                        entry["result"] = handler(payload, ctx)
                else:
                    entry["result"] = handler(payload, ctx)
                if ctx.stop_event.is_set():
                    status = "cancelled"
            except Exception as exc:  # noqa: BLE001 - la tarea falla, el worker sigue
                status, error = "failed", str(exc)[:500]
                self.log(f"[cola] tarea {task_id} ({row['kind']}) fallo: {exc}")
            with self._db_lock:
                self.conn.execute(
                    "UPDATE tasks SET status=?, finished_at=?, error=? WHERE id=?",
                    (status, _now(), error, task_id),
                )
            entry["done"].set()
            with self._cond:
                self._cond.notify_all()

    # -- cierre -------------------------------------------------------------
    def close(self, timeout: float = 3.0) -> None:
        """Detiene los workers y cierra la base (las tareas en cola persisten)."""
        self._stopping.set()
        with self._cond:
            self._cond.notify_all()
        for thread in self._workers:
            thread.join(timeout=timeout)
        self._workers.clear()
        with self._db_lock:
            try:
                self.conn.close()
            except sqlite3.Error:
                pass
