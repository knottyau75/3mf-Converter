"""CC2 + CANVAS hardware and volumetric limits."""

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class CC2Limits:
    nozzle_diameter: float = 0.4
    bed_width: float = 256.0
    bed_depth: float = 256.0
    bed_height: float = 256.0
    canvas_slots: int = 4
    min_layer_height: float = 0.08
    max_layer_height: float = 0.28
    min_first_layer_height: float = 0.12
    max_first_layer_height: float = 0.32
    min_line_width: float = 0.30
    max_line_width: float = 0.80
    max_bed_temp: float = 110.0
    max_nozzle_temp: float = 300.0
    min_nozzle_temp: float = 170.0
    max_speed_xy: float = 500.0
    max_accel_xy: float = 20000.0


CC2_LIMITS = CC2Limits()


class BoundedZipFile:
    """ZipFile wrapper enforcing entry-count, compression-ratio, and actual streamed-byte budgets."""

    def __init__(self, zf: Any, max_members: int, max_bytes: int, max_ratio: float = 200.0) -> None:
        self._zf = zf
        self._max_members = max_members
        self._max_bytes = max_bytes
        self._max_ratio = max_ratio
        self._bytes_read = 0
        self._validate_header()

    def _validate_header(self) -> None:
        infos = self._zf.infolist()
        non_dirs = [i for i in infos if not i.is_dir()]
        if len(non_dirs) > self._max_members:
            raise ValueError(f"Archive exceeds maximum member count ({len(non_dirs)} > {self._max_members})")
        total_declared = 0
        for info in non_dirs:
            if info.flag_bits & 0x1:
                raise ValueError(f"Archive member is encrypted ({info.filename})")
            total_declared += max(0, info.file_size)
            if total_declared > self._max_bytes:
                raise ValueError(f"Archive uncompressed size exceeds safety limit ({self._max_bytes} bytes)")
            if info.compress_size > 0 and info.file_size > 10 * 1024 * 1024:
                ratio = info.file_size / info.compress_size
                if ratio > self._max_ratio:
                    raise ValueError(f"Suspicious compression ratio ({ratio:.0f}x) in {info.filename}")

    def read(self, name: str) -> bytes:
        chunks: list[bytes] = []
        with self._zf.open(name, "r") as fh:
            while True:
                chunk = fh.read(65536)
                if not chunk:
                    break
                self._bytes_read += len(chunk)
                if self._bytes_read > self._max_bytes:
                    raise ValueError(f"Archive streamed size exceeds safety limit ({self._max_bytes} bytes)")
                chunks.append(chunk)
        return b"".join(chunks)

    def __getattr__(self, item: str) -> Any:
        return getattr(self._zf, item)
