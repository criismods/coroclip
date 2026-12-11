from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path

from .util import ensure_dir, rebase_under_home

SCHEMA = """
CREATE TABLE IF NOT EXISTS clips (
    id TEXT PRIMARY KEY,
    source TEXT,
    start REAL,
    end REAL,
    score REAL,
    path TEXT,
    cover TEXT,
    title TEXT,
    caption TEXT,
    summary TEXT DEFAULT '',
    hashtags TEXT DEFAULT '[]',
    created TEXT
);
CREATE TABLE IF NOT EXISTS publications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    clip_id TEXT,
    platform TEXT,
    mode TEXT,
    status TEXT,
    external_id TEXT,
    url TEXT,
    error TEXT,
    created TEXT
);
"""

# Columnas agregadas despues de la primera version. Se anaden con ALTER TABLE
# solo si faltan, asi las bases de datos viejas siguen funcionando.
MIGRATIONS = {
    "summary": "TEXT DEFAULT ''",
    "hashtags": "TEXT DEFAULT '[]'",
    # Editor por texto: metadatos livianos para mantener la base sincronizada
    # con metadata.json sin guardar alli la lista completa de palabras.
    "duration": "REAL DEFAULT 0",
    "transcript": "TEXT DEFAULT ''",
    "edited": "INTEGER NOT NULL DEFAULT 0",
    "subtitle_style": "TEXT DEFAULT ''",
}


class State:
    def __init__(self, path: Path, home: Path | None = None):
        self.path = Path(path)
        ensure_dir(self.path.parent)
        self.conn = sqlite3.connect(str(self.path))
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self._migrate()
        if home is not None:
            self.rebase_paths(home)
        self.conn.commit()

    def _migrate(self):
        existing = {row[1] for row in self.conn.execute("PRAGMA table_info(clips)")}
        for column, definition in MIGRATIONS.items():
            if column not in existing:
                self.conn.execute(f"ALTER TABLE clips ADD COLUMN {column} {definition}")

    def rebase_paths(self, home: Path) -> int:
        """Migra rutas absolutas viejas (path/cover/source) a la raiz actual.

        Pensado para el renombre de la carpeta del proyecto (viralcut ->
        coroclip). Solo actualiza una ruta cuando el archivo viejo ya no existe
        pero el nuevo SI existe bajo `home`; las rutas externas o los archivos
        perdidos (p.ej. ventanas de directo ya limpiadas) no se tocan.

        Antes de escribir nada crea un respaldo unico `state.db.bak` con la API
        de backup de SQLite (consistente aunque haya transacciones abiertas).
        Devuelve la cantidad de rutas actualizadas.
        """
        home = Path(home)
        rows = self.conn.execute("SELECT id, path, cover, source FROM clips").fetchall()
        updates = []
        for row in rows:
            for column in ("path", "cover", "source"):
                new = rebase_under_home(row[column], home)
                if new is not None:
                    updates.append((column, str(new), row["id"]))
        if not updates:
            return 0
        backup = self.path.parent / (self.path.name + ".bak")
        if not backup.exists():
            self.conn.commit()
            dest = sqlite3.connect(str(backup))
            try:
                self.conn.backup(dest)
            finally:
                dest.close()
        for column, value, clip_id in updates:
            self.conn.execute(f"UPDATE clips SET {column}=? WHERE id=?", (value, clip_id))
        self.conn.commit()
        return len(updates)

    def close(self):
        self.conn.close()

    def add_clip(self, clip_id, source, start, end, score, path, cover, title, caption,
                 summary: str = "", hashtags=None) -> str:
        if isinstance(hashtags, str):
            tags_text = hashtags
        else:
            tags_text = json.dumps(list(hashtags or []), ensure_ascii=False)
        self.conn.execute(
            "INSERT OR REPLACE INTO clips "
            "(id, source, start, end, score, path, cover, title, caption, summary, hashtags, created) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                clip_id, str(source), float(start), float(end), float(score),
                str(path), str(cover), title, caption, str(summary or ""), tags_text,
                datetime.now().isoformat(timespec="seconds"),
            ),
        )
        self.conn.commit()
        return clip_id

    def list_clips(self, limit: int = 50):
        rows = self.conn.execute(
            "SELECT * FROM clips ORDER BY created DESC LIMIT ?", (limit,)
        ).fetchall()
        return [dict(row) for row in rows]

    def get_clip(self, clip_id: str):
        row = self.conn.execute("SELECT * FROM clips WHERE id = ?", (clip_id,)).fetchone()
        if row:
            return dict(row)
        row = self.conn.execute(
            "SELECT * FROM clips WHERE path LIKE ? ORDER BY created DESC LIMIT 1",
            (f"%{clip_id}%",),
        ).fetchone()
        return dict(row) if row else None

    def delete_clip(self, clip_id: str):
        self.conn.execute("DELETE FROM clips WHERE id = ?", (clip_id,))
        self.conn.commit()

    def update_clip(self, clip_id, *, title=None, caption=None, summary=None, hashtags=None,
                    duration=None, transcript=None, edited=None, subtitle_style=None):
        """Actualiza solo las columnas recibidas; el resto queda igual."""
        fields, values = [], []
        if title is not None:
            fields.append("title = ?")
            values.append(str(title))
        if caption is not None:
            fields.append("caption = ?")
            values.append(str(caption))
        if summary is not None:
            fields.append("summary = ?")
            values.append(str(summary))
        if hashtags is not None:
            fields.append("hashtags = ?")
            values.append(json.dumps(list(hashtags), ensure_ascii=False))
        if duration is not None:
            fields.append("duration = ?")
            values.append(max(0.0, float(duration)))
        if transcript is not None:
            fields.append("transcript = ?")
            values.append(str(transcript))
        if edited is not None:
            fields.append("edited = ?")
            values.append(1 if edited else 0)
        if subtitle_style is not None:
            fields.append("subtitle_style = ?")
            values.append(str(subtitle_style))
        if not fields:
            return
        values.append(str(clip_id))
        self.conn.execute(f"UPDATE clips SET {', '.join(fields)} WHERE id = ?", values)
        self.conn.commit()

    def add_publication(self, clip_id, platform, mode, status, external_id="", url="", error=""):
        self.conn.execute(
            "INSERT INTO publications (clip_id, platform, mode, status, external_id, url, error, created) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                clip_id, platform, mode, status, external_id, url, error,
                datetime.now().isoformat(timespec="seconds"),
            ),
        )
        self.conn.commit()

    def publications(self, clip_id: str):
        rows = self.conn.execute(
            "SELECT * FROM publications WHERE clip_id = ? ORDER BY id", (clip_id,)
        ).fetchall()
        return [dict(row) for row in rows]

    def dump(self, clip_id: str) -> str:
        data = {
            "clip": self.get_clip(clip_id),
            "publications": self.publications(clip_id),
        }
        return json.dumps(data, ensure_ascii=False, indent=2)
