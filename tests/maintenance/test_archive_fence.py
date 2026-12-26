"""The live archive inode is the only capture boundary. No service calls."""
import fcntl
from io import BytesIO

import pytest

from ocpp_reports import diagnostic_archive as archive, diagnostic_requests as requests


def test_capture_refuses_mutations_and_releases(tmp_path):
    import os
    fd = os.open(tmp_path, os.O_DIRECTORY | os.O_RDONLY)
    try:
        with archive.archive_writer(tmp_path):
            with pytest.raises(BlockingIOError):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(BlockingIOError):
            archive.store(tmp_path, "local", "CP1", "x.zip", BytesIO(b"x"))
        with pytest.raises(BlockingIOError):
            archive.refresh_published(tmp_path)
        with pytest.raises(BlockingIOError):
            archive.import_local(tmp_path, tmp_path, tmp_path, "local")
        with pytest.raises(BlockingIOError):
            with requests.index(tmp_path):
                pytest.fail("upload index admitted")
        assert not list(tmp_path.iterdir())
    finally:
        os.close(fd)
    with archive.archive_writer(tmp_path):
        archive.store(tmp_path, "local", "CP1", "x.zip", BytesIO(b"x"))
    assert len(archive.inventory(tmp_path)) == 1
