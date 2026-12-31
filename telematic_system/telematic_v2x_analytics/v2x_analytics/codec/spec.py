"""Compiled J2735 specification: load it, or build it from the ASN.1 sources.

The J2735 ASN.1 files are SAE-licensed, so neither they nor the compiled spec are in this repo.
Build the spec once where the sources are available, then point V2X_J2735_SPEC at the file:

  python -m v2x_analytics.codec <folder with the .asn files> J2735_2024.pkl --edition 2024

File format: one line of JSON (edition, build date, asn1tools version, hash of the sources),
then the spec as a pickle. Loading a pickle runs code from the file, so only load a file you
built yourself. The JSON line is checked first, and V2X_J2735_SPEC_SHA256, if set, must match
the file before any of the pickle is read.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import pickle
import re
from pathlib import Path

import asn1tools

from ..common.config import j2735_spec_path, j2735_spec_sha256

FORMAT = "v2x-j2735-spec-1"
ASN_SUFFIXES = (".asn", ".asn1")
# asn1tools has no RELATIVE-OID. UPER encodes it as its bytes with a length, as an OCTET STRING,
# so sources that use it without defining it (SAE's 2024 files) get this definition, in memory only.
RELATIVE_OID_STAND_IN = "RELATIVE-OID ::= [UNIVERSAL 13] IMPLICIT OCTET STRING"
# from "--" to the next "--" or the end of the line
ASN_COMMENT = re.compile(r"--(?:[^-\n]|-(?!-))*(?:--)?")


def _with_relative_oid(texts: list[str]) -> list[str]:
    """The sources, with RELATIVE-OID defined in each module that uses it, unless they define it."""
    code = [ASN_COMMENT.sub(" ", text) for text in texts]
    if any(re.search(r"^[ \t]*RELATIVE-OID[ \t]*::=", module, re.M) for module in code):
        return texts
    completed = []
    for text, module in zip(texts, code):
        if re.search(r"\bRELATIVE-OID\b", module) and "\nEND" in text:
            body, end = text.rsplit("\nEND", 1)
            text = f"{body}\n{RELATIVE_OID_STAND_IN}\nEND{end}"
        completed.append(text)
    return completed


def build(asn_dir: str, out: str, edition: str) -> dict:
    """Compile the ASN.1 files of a folder into a spec file. Returns its info and SHA-256."""
    sources = sorted(path for path in Path(asn_dir).iterdir() if path.suffix.lower() in ASN_SUFFIXES)
    if not sources:
        raise FileNotFoundError(f"no .asn files in {asn_dir}")
    sources_hash = hashlib.sha256()
    for source in sources:
        sources_hash.update(source.name.encode())
        sources_hash.update(source.read_bytes())
    info = {"format": FORMAT, "edition": edition, "built": dt.date.today().isoformat(),
            "asn1tools": asn1tools.__version__, "sources_sha256": sources_hash.hexdigest()}
    texts = [source.read_text(encoding="utf-8", errors="replace") for source in sources]
    spec = asn1tools.compile_string("\n".join(_with_relative_oid(texts)), "uper")
    content = json.dumps(info).encode() + b"\n" + pickle.dumps(spec, protocol=pickle.HIGHEST_PROTOCOL)
    Path(out).write_bytes(content)
    return {**info, "file_sha256": hashlib.sha256(content).hexdigest()}


def load(path: str | None = None):
    """Returns (spec, info)."""
    path = path or j2735_spec_path()
    how_to_build = f"build it with: python -m {__package__} <folder with the .asn files> <spec file>"
    try:
        content = Path(path).read_bytes()
    except FileNotFoundError:
        raise RuntimeError(f"J2735 spec file {path} not found; {how_to_build}") from None
    header, _, pickled_spec = content.partition(b"\n")
    try:
        info = json.loads(header)
        if info["format"] != FORMAT:
            raise ValueError
    except (ValueError, KeyError, TypeError):
        raise RuntimeError(f"{path} is not a J2735 spec file of this version; {how_to_build}") from None
    # the spec is asn1tools' own objects: another version may fail to load it, or decode wrongly
    if info["asn1tools"] != asn1tools.__version__:
        raise RuntimeError(f"{path} was built with asn1tools {info['asn1tools']}, but "
                           f"{asn1tools.__version__} is installed; {how_to_build}")
    expected_sha256 = j2735_spec_sha256()
    if expected_sha256 and hashlib.sha256(content).hexdigest() != expected_sha256:
        raise RuntimeError(f"{path} does not match V2X_J2735_SPEC_SHA256")
    try:
        return pickle.loads(pickled_spec), info
    except Exception:                          # cut short or damaged: pickle raises several types
        raise RuntimeError(f"{path} is damaged; {how_to_build}") from None
