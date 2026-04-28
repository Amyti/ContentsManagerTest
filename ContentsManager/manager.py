import mimetypes
import posixpath
from datetime import datetime, timezone

import nbformat
import sqlalchemy as sa
from sqlalchemy import create_engine, text
from tornado.web import HTTPError
from traitlets import Unicode, default

from jupyter_server.services.contents.checkpoints import (
    Checkpoints,
    GenericCheckpointsMixin,
)
from jupyter_server.services.contents.manager import ContentsManager

_INIT_SQL = """
CREATE TABLE IF NOT EXISTS jnb_files (
    path        TEXT        PRIMARY KEY,
    content     TEXT        NOT NULL,
    format      TEXT        NOT NULL DEFAULT 'text',
    mimetype    TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS jnb_checkpoints (
    path           TEXT        NOT NULL,
    checkpoint_id  TEXT        NOT NULL DEFAULT '1',
    content        TEXT        NOT NULL,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (path, checkpoint_id)
);
CREATE INDEX IF NOT EXISTS jnb_files_path_prefix
    ON jnb_files (path text_pattern_ops);
"""


def _ts(dt):
    if dt is None:
        return datetime.now(timezone.utc).isoformat()
    return dt.isoformat() if hasattr(dt, "isoformat") else str(dt)


def _clean(path: str) -> str:
    """Normalize path and reject traversal attempts."""
    path = path.strip("/")
    for part in (path.split("/") if path else []):
        if part in (".", "..") or not part:
            raise HTTPError(400, "Invalid path")
    return path


def _like_prefix(prefix: str) -> str:
    """Escape SQL LIKE special chars in prefix, then append %."""
    return prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


class _PGCheckpoints(GenericCheckpointsMixin, Checkpoints):

    def __init__(self, engine, **kwargs):
        super().__init__(**kwargs)
        self._engine = engine

    def _exec(self, sql, **params):
        with self._engine.connect() as conn:
            result = conn.execute(text(sql), params)
            conn.commit()
            return result

    def create_file_checkpoint(self, content, format, path):
        self._exec(
            """
            INSERT INTO jnb_checkpoints (path, checkpoint_id, content, created_at)
            VALUES (:path, '1', :content, NOW())
            ON CONFLICT (path, checkpoint_id)
            DO UPDATE SET content = EXCLUDED.content, created_at = NOW()
            """,
            path=path,
            content=content,
        )
        return {"id": "1", "last_modified": datetime.now(timezone.utc).isoformat()}

    def create_notebook_checkpoint(self, nb, path):
        return self.create_file_checkpoint(nbformat.writes(nb), "text", path)

    def get_file_checkpoint(self, checkpoint_id, path):
        with self._engine.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT content, created_at FROM jnb_checkpoints"
                    " WHERE path = :path AND checkpoint_id = :cid"
                ),
                {"path": path, "cid": checkpoint_id},
            ).fetchone()
        if row is None:
            raise HTTPError(404, f"Checkpoint {checkpoint_id} not found for {path}")
        return {
            "type": "file",
            "content": row[0],
            "format": "text",
            "last_modified": _ts(row[1]),
        }

    def get_notebook_checkpoint(self, checkpoint_id, path):
        cp = self.get_file_checkpoint(checkpoint_id, path)
        return {"type": "notebook", "content": nbformat.reads(cp["content"], as_version=4)}

    def delete_checkpoint(self, checkpoint_id, path):
        self._exec(
            "DELETE FROM jnb_checkpoints WHERE path = :path AND checkpoint_id = :cid",
            path=path,
            cid=checkpoint_id,
        )

    def list_checkpoints(self, path):
        with self._engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT checkpoint_id, created_at FROM jnb_checkpoints WHERE path = :path"
                ),
                {"path": path},
            ).fetchall()
        return [{"id": r[0], "last_modified": _ts(r[1])} for r in rows]

    def rename_all_checkpoints(self, old_path, new_path):
        self._exec(
            "UPDATE jnb_checkpoints SET path = :new WHERE path = :old",
            new=new_path,
            old=old_path,
        )

    def delete_all_checkpoints(self, path):
        self._exec("DELETE FROM jnb_checkpoints WHERE path = :path", path=path)


class PostgreSQLContentsManager(ContentsManager):

    db_url = Unicode("", config=True, help="PostgreSQL connection URL (postgresql://...)")

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._engine = create_engine(self.db_url, pool_pre_ping=True)
        with self._engine.connect() as conn:
            conn.execute(text(_INIT_SQL))
            conn.commit()

    @default("checkpoints_class")
    def _checkpoints_class_default(self):
        return _PGCheckpoints

    @default("checkpoints_kwargs")
    def _checkpoints_kwargs_default(self):
        return {"engine": self._engine}

    # --- helpers ---

    def _row_to_model(self, path, row, content=True):
        model = {
            "name": posixpath.basename(path),
            "path": path,
            "last_modified": _ts(row[4]),
            "created": _ts(row[3]),
            "content": None,
            "format": None,
            "mimetype": row[2],
            "writable": True,
            "type": "notebook" if path.endswith(".ipynb") else "file",
        }
        if content:
            if path.endswith(".ipynb"):
                model["content"] = nbformat.reads(row[0], as_version=4)
                model["format"] = "json"
            else:
                model["content"] = row[0]
                model["format"] = row[1]
        return model

    def _dir_model(self, path, content=True):
        model = {
            "name": posixpath.basename(path) if path else "",
            "path": path,
            "last_modified": datetime.now(timezone.utc).isoformat(),
            "created": datetime.now(timezone.utc).isoformat(),
            "content": None,
            "format": "json",
            "mimetype": None,
            "writable": True,
            "type": "directory",
        }
        if not content:
            return model

        prefix = (path + "/") if path else ""
        with self._engine.connect() as conn:
            rows = conn.execute(
                text("SELECT path FROM jnb_files WHERE path LIKE :pat ESCAPE '\\'"),
                {"pat": _like_prefix(prefix)},
            ).fetchall()

        seen = {}
        for (p,) in rows:
            rel = p[len(prefix):]
            top = rel.split("/")[0]
            child_path = prefix + top
            if "/" in rel:
                seen.setdefault(child_path, {
                    "name": top, "path": child_path,
                    "last_modified": datetime.now(timezone.utc).isoformat(),
                    "created": datetime.now(timezone.utc).isoformat(),
                    "content": None, "format": "json", "mimetype": None,
                    "writable": True, "type": "directory",
                })
            else:
                seen.setdefault(child_path, {
                    "name": top, "path": child_path,
                    "last_modified": datetime.now(timezone.utc).isoformat(),
                    "created": datetime.now(timezone.utc).isoformat(),
                    "content": None, "format": None, "mimetype": None,
                    "writable": True,
                    "type": "notebook" if top.endswith(".ipynb") else "file",
                })

        model["content"] = list(seen.values())
        return model

    # --- ContentsManager API ---

    def file_exists(self, path=""):
        path = _clean(path)
        if not path:
            return False
        with self._engine.connect() as conn:
            return conn.execute(
                text("SELECT 1 FROM jnb_files WHERE path = :path"),
                {"path": path},
            ).fetchone() is not None

    def dir_exists(self, path):
        path = _clean(path)
        if not path:
            return True
        with self._engine.connect() as conn:
            return conn.execute(
                text("SELECT 1 FROM jnb_files WHERE path LIKE :pat ESCAPE '\\' LIMIT 1"),
                {"pat": _like_prefix(path + "/")},
            ).fetchone() is not None

    def is_hidden(self, path):
        return False

    def get(self, path, content=True, type=None, format=None):
        path = _clean(path)
        if type == "directory" or not path or (type is None and not self.file_exists(path)):
            if path and not self.dir_exists(path):
                raise HTTPError(404, f"No such directory: {path}")
            return self._dir_model(path, content)

        with self._engine.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT content, format, mimetype, created_at, updated_at"
                    " FROM jnb_files WHERE path = :path"
                ),
                {"path": path},
            ).fetchone()
        if row is None:
            raise HTTPError(404, f"No such file: {path}")
        return self._row_to_model(path, row, content)

    def save(self, model, path):
        path = _clean(path)
        if not path:
            raise HTTPError(400, "Cannot save to root")

        if model["type"] == "directory":
            return self._dir_model(path, content=False)

        if model["type"] == "notebook":
            nb = nbformat.from_dict(model["content"])
            nbformat.validate(nb)
            content_str = nbformat.writes(nb)
            fmt = "text"
            mime = "application/x-ipynb+json"
        elif model["type"] == "file":
            content_str = model.get("content", "")
            fmt = model.get("format", "text")
            mime = model.get("mimetype") or mimetypes.guess_type(path)[0] or "text/plain"
        else:
            raise HTTPError(400, f"Unknown type: {model['type']}")

        self.run_pre_save_hooks(model=model, path=path)

        with self._engine.connect() as conn:
            conn.execute(
                text("""
                    INSERT INTO jnb_files
                        (path, content, format, mimetype, created_at, updated_at)
                    VALUES (:path, :content, :format, :mime, NOW(), NOW())
                    ON CONFLICT (path) DO UPDATE SET
                        content    = EXCLUDED.content,
                        format     = EXCLUDED.format,
                        mimetype   = EXCLUDED.mimetype,
                        updated_at = NOW()
                """),
                {"path": path, "content": content_str, "format": fmt, "mime": mime},
            )
            conn.commit()

        return self.get(path, content=False)

    def delete_file(self, path):
        path = _clean(path)
        with self._engine.connect() as conn:
            conn.execute(text("DELETE FROM jnb_files WHERE path = :path"), {"path": path})
            conn.execute(text("DELETE FROM jnb_checkpoints WHERE path = :path"), {"path": path})
            conn.commit()

    def rename_file(self, old_path, new_path):
        old_path = _clean(old_path)
        new_path = _clean(new_path)
        if self.file_exists(new_path):
            raise HTTPError(409, f"File already exists: {new_path}")
        with self._engine.connect() as conn:
            conn.execute(
                text("UPDATE jnb_files SET path = :new WHERE path = :old"),
                {"new": new_path, "old": old_path},
            )
            conn.execute(
                text("UPDATE jnb_checkpoints SET path = :new WHERE path = :old"),
                {"new": new_path, "old": old_path},
            )
            conn.commit()
