"""Funções compartilhadas para preparar dados locais."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import tempfile
import urllib.request
from pathlib import Path
from typing import Any

_SOURCE_MANIFEST = Path(__file__).with_name("fontes-ans.json")
_CHUNK_BYTES = 1024 * 1024


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(_CHUNK_BYTES), b""):
            digest.update(chunk)
    return digest.hexdigest()


def download(url: str, destination: Path) -> str:
    """Baixe e substitua a fonte somente após verificar tamanho e SHA-256."""
    sources = json.loads(_SOURCE_MANIFEST.read_text(encoding="utf-8"))
    if url not in sources:
        raise ValueError(f"Fonte sem manifesto: {destination.name}")
    expected = sources[url]["sha256"]
    limit = sources[url]["max_bytes"]
    destination.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256()
    size = 0
    with tempfile.TemporaryDirectory(dir=destination.parent) as staging:
        path = Path(staging) / destination.name
        with urllib.request.urlopen(url, timeout=120) as response, path.open("wb") as target:
            while chunk := response.read(min(_CHUNK_BYTES, limit - size + 1)):
                size += len(chunk)
                if size > limit:
                    raise ValueError(f"Tamanho excede o limite: {destination.name}")
                digest.update(chunk)
                target.write(chunk)
        actual = digest.hexdigest()
        if actual != expected:
            raise ValueError(f"SHA-256 divergente: {destination.name}")
        path.replace(destination)
    return actual


def write_json(path: Path, data: Any, *, sort_keys: bool = True) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(data, ensure_ascii=False, sort_keys=sort_keys, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )


def read_csv(
    raw: bytes | Path,
    *,
    delimiter: str = ";",
    encoding: str | None = None,
) -> list[dict[str, str]]:
    source = raw.read_bytes() if isinstance(raw, Path) else raw
    encodings = (
        ("utf-8-sig", "latin-1")
        if encoding is None or encoding.lower() in {"utf-8", "utf-8-sig"}
        else (encoding, "utf-8-sig", "latin-1")
    )
    for codec in dict.fromkeys(encodings):
        try:
            text = source.decode(codec)
        except UnicodeDecodeError:
            continue
        return list(csv.DictReader(io.StringIO(text, newline=""), delimiter=delimiter))
    raise ValueError("Codificação CSV não reconhecida")
