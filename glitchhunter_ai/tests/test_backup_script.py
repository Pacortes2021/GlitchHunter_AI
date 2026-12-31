"""El respaldo diario (deploy/backup.sh) debe terminar aunque el radar esté escribiendo todo el tiempo."""

import gzip
import os
from pathlib import Path
import sqlite3
import subprocess
import threading
import time

SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "backup.sh"


def _run(data_dir):
    return subprocess.run(
        ["bash", str(SCRIPT)], env={**os.environ, "DATA_DIR": str(data_dir)}, capture_output=True, text=True, timeout=30)


def test_backup_finishes_while_the_radar_keeps_writing(tmp_path):
    db = tmp_path / "glitchhunter.db"
    conn = sqlite3.connect(db, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, a INTEGER, b INTEGER, relleno BLOB);")
    conn.executemany("INSERT INTO t (a, b, relleno) VALUES (0, 0, ?);", [(b"x" * 4000,)] * 10000)   # ~40 MB
    conn.commit()
    stop, writes = threading.Event(), [0]

    def write():
        while not stop.is_set():
            writes[0] += 1
            conn.execute("UPDATE t SET a = ?, b = ? WHERE id IN (1, 9999);", (writes[0], writes[0]))
            conn.commit()
            time.sleep(0.002)

    writer = threading.Thread(target=write)
    writer.start()
    try:
        result = _run(tmp_path)
    finally:
        stop.set()
        writer.join()
        conn.close()
    assert result.returncode == 0, result.stderr
    assert writes[0] > 10
    files = list((tmp_path / "respaldos").iterdir())
    assert len(files) == 1 and files[0].name.endswith(".db.gz")   # sin restos de la copia a medias
    copy = tmp_path / "copia.db"
    copy.write_bytes(gzip.decompress(files[0].read_bytes()))
    with sqlite3.connect(copy) as check:
        assert check.execute("PRAGMA integrity_check;").fetchone()[0] == "ok"
        assert check.execute("SELECT COUNT(*) FROM t;").fetchone()[0] == 10000
        # Una sola foto de la base: la primera y la última fila son de la misma escritura
        assert len(set(check.execute("SELECT a, b FROM t WHERE id IN (1, 9999);").fetchall())) == 1


def test_failed_backup_leaves_no_partial_file(tmp_path):
    (tmp_path / "glitchhunter.db").write_bytes(b"esto no es una base de datos" * 200)
    assert _run(tmp_path).returncode != 0
    assert list((tmp_path / "respaldos").iterdir()) == []


def test_backup_deletes_only_old_backups(tmp_path):
    sqlite3.connect(tmp_path / "glitchhunter.db").execute("CREATE TABLE t (id INTEGER);")
    folder = tmp_path / "respaldos"
    folder.mkdir()
    for name, days in (("glitchhunter-viejo.db.gz", 9), ("glitchhunter-reciente.db.gz", 3), ("env-antes", 30)):
        (folder / name).write_text("x")
        os.utime(folder / name, (time.time() - days * 86400,) * 2)
    result = _run(tmp_path)
    assert result.returncode == 0 and "Respaldo listo" in result.stdout
    names = {f.name for f in folder.iterdir()}
    assert len(names) == 3 and {"glitchhunter-reciente.db.gz", "env-antes"} < names
