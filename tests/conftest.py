import importlib.util

import pytest
from pathlib import Path

SAMPLE_F3Z = Path(__file__).parent.parent / "examples" / "IOMOD-AD5593R-v2_0.f3z"

# The 3D model archive (.f3d) uses Zstandard compression. Its thumbnail can be read
# only when the optional zipfile-zstd package is installed (pip install ".[zstd]").
HAS_ZSTD = importlib.util.find_spec("zipfile_zstd") is not None

THUMBNAIL_SOURCES = {"schematic", "board", "project"} | ({"3d_model"} if HAS_ZSTD else set())


@pytest.fixture(scope="session")
def sample_f3z():
    return SAMPLE_F3Z
