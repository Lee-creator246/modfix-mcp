"""Old→new hash migration candidates from two game-version resource snapshots (MIT).

Pipeline (all read-only):

1. ``build_resource_snapshot(dump_dir)`` — fingerprint every IB / VB / texture / SRV buffer found
   in a 3DMigoto FrameAnalysis dump (per-draw file names such as
   ``000123-ib=xxxxxxxx-vs=…-ps=….txt`` / ``000123-ps-t0=xxxxxxxx-….dds``).  The snapshot keeps only
   numeric fingerprints (counts, strides, layouts, formats, CRCs, draw context) and is JSON
   serializable, so a snapshot taken *before* a game update can be kept and compared later.
2. ``propose_hash_migrations(old, new)`` — pair resources of the old snapshot with resources of
   the new snapshot, kind by kind, by weighted feature similarity plus draw-context agreement
   (textures/VBs that are bound to already-matched IBs at the same slot).  Every pair gets a
   ``confidence`` and a ``tier``; pairs whose runner-up is nearly as good are flagged
   ``ambiguous``.  Hashes present in both snapshots are reported as ``unchanged``.
3. ``promote_migration_candidates(doc)`` — turn reviewed candidates into a regular catalog
   (``migrations`` + ``migration_meta``) that ``catalog_store.load_game_catalogs`` understands.

Candidates are *never* consumed by the catalog loader directly: only promoted catalogs are.
See ``rules/catalogs/README.md`` for the data formats.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import struct
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .dds_inspect import crc32c
from .native_bridge import inspect_dds_bytes, parse_ini_cst
from .text_codec import UnsupportedTextEncodingError, decode_text_bytes

SNAPSHOT_KIND = "resource_snapshot"
CANDIDATES_KIND = "hash_migration_candidates"
SCHEMA_VERSION = "1.0"

_DRAW_PREFIX_RE = re.compile(r"^(\d{6})-")
_SLOT_TOKEN_RE = re.compile(
    r"(?:^|-)((?:[vpcghd]s-(?:t|cb|u)\d+)|vb\d+|ib|[vpcghd]s|o\d+|od)=([0-9a-fA-F]{8,16})(?=-|$)",
    re.IGNORECASE,
)
_HEX_RE = re.compile(r"^[0-9a-f]{6,16}$")
_SHADER_SLOTS = {"vs", "ps", "cs", "gs", "hs", "ds"}
_RESOURCE_EXTS = {".buf", ".txt", ".dds", ".ib", ".vb"}

# Confidence tiers (after the ambiguity/margin adjustment).
TIER_HIGH = 0.85
TIER_MEDIUM = 0.6
DEFAULT_MIN_SCORE = 0.35
AMBIGUOUS_MARGIN = 0.05
FULL_MARGIN = 0.15
# Textures with no draw context and no CRC evidence are capped below "high": format + size alone
# cannot tell two 2048x2048 BC7 textures apart.
NO_CONTEXT_TEXTURE_CAP = 0.75


# --------------------------------------------------------------------------------------------
# Snapshot building
# --------------------------------------------------------------------------------------------


def parse_dump_filename(name: str) -> dict[str, Any] | None:
    """Split a FrameAnalysis file name into draw id, own (slot, hash) and bound shader hashes.

    Returns ``None`` for names without a recognizable ``slot=hash`` token.
    """
    stem = Path(name).stem
    m = _DRAW_PREFIX_RE.match(stem)
    draw_id = m.group(1) if m else None
    body = stem[m.end() :] if m else stem
    tokens = [(s.lower(), h.lower()) for s, h in _SLOT_TOKEN_RE.findall(body)]
    if not tokens:
        return None
    own_slot, own_hash = tokens[0]
    shaders = {s: h for s, h in tokens[1:] if s in _SHADER_SLOTS}
    return {
        "draw_id": draw_id,
        "slot": own_slot,
        "hash": own_hash,
        "shaders": shaders,
        "ext": Path(name).suffix.lower(),
    }


def classify_slot(slot: str, ext: str) -> str | None:
    """Map a 3DMigoto slot token + file extension to a resource kind (None = not fingerprinted)."""
    if slot == "ib":
        return "ib"
    if re.fullmatch(r"vb\d+", slot):
        return "vb"
    if re.fullmatch(r"[vpcghd]s-t\d+", slot):
        return "texture" if ext == ".dds" else "srv_buffer"
    # Constant buffers change every frame, render targets and shaders are out of scope.
    return None


# A FrameAnalysis .txt header is a few dozen lines; the data rows after it can run to 100 MB.
_TXT_HEADER_MAX_LINES = 512


def _read_txt_header(path: Path) -> dict[str, Any]:
    """Stream only the header of a FrameAnalysis .txt (stops at the first data row)."""
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        return _parse_txt_header(fh)


def _parse_txt_header(source: str | Iterable[str]) -> dict[str, Any]:
    """Parse the ``key: value`` header and ``element[i]`` input layout of a FrameAnalysis .txt.

    ``source`` is the text or any iterable of lines (e.g. an open file, read lazily); parsing
    stops at the first data row or after ``_TXT_HEADER_MAX_LINES`` lines.
    """
    lines = source.splitlines() if isinstance(source, str) else source
    header: dict[str, Any] = {}
    elements: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None
    for n, raw in enumerate(lines):
        if n >= _TXT_HEADER_MAX_LINES:
            break
        line = raw.strip()
        if not line:
            continue
        # Data rows start ("vb0[12]+000 POSITION: ..." or "0 1 2") — header is over.
        if re.match(r"^vb\d+\[", line) or re.match(r"^\d+(\s+\d+)+$", line):
            break
        if re.match(r"^element\[\d+\]:?$", line, re.IGNORECASE):
            cur = {}
            elements.append(cur)
            continue
        if ":" not in line:
            continue
        key, _, val = line.partition(":")
        key = key.strip().lower()
        val = val.strip()
        if cur is not None and key in (
            "semanticname",
            "semanticindex",
            "format",
            "inputslot",
            "alignedbyteoffset",
        ):
            cur[key] = val
            continue
        if key in (
            "stride",
            "first vertex",
            "vertex count",
            "first index",
            "index count",
            "byte offset",
        ):
            try:
                header[key] = int(val.split()[0])
            except (ValueError, IndexError):
                continue
        elif key in ("topology", "format"):
            header[key] = val
    if elements:
        header["elements"] = elements
    return header


def _layout_signature(elements: list[dict[str, Any]], slot_index: int | None) -> list[str]:
    sig: list[str] = []
    for el in elements:
        if slot_index is not None and "inputslot" in el:
            try:
                if int(el["inputslot"]) != slot_index:
                    continue
            except ValueError:
                pass
        name = f"{el.get('semanticname', '?')}{el.get('semanticindex', '0')}".upper()
        fmt = str(el.get("format", "?")).upper().replace("DXGI_FORMAT_", "")
        sig.append(f"{name}:{fmt}")
    return sig


def _index_stride_from_format(fmt: str | None) -> int | None:
    if not fmt:
        return None
    f = fmt.upper()
    if "R16" in f:
        return 2
    if "R32" in f:
        return 4
    return None


def _guess_index_stride(raw: bytes) -> int:
    """Guess R16_UINT (2) vs R32_UINT (4) for an index buffer that has no format header.

    Read as u16 values, an R32 buffer alternates low halves and high halves. Its high halves are
    all zero for meshes below 65536 vertices and stay small (< 256) up to 16M vertices, while its
    low halves then span the full u16 range. An R16 buffer of a small mesh (< 256 vertices) has
    *both* halves below 256, which a plain ``max(u32) < 2^24`` test misreads as R32.
    """
    if len(raw) < 4 or len(raw) % 4 != 0:
        return 2
    vals16 = struct.unpack_from(f"<{len(raw) // 2}H", raw)
    lows, highs = vals16[0::2], vals16[1::2]
    if not any(highs):
        # Every second u16 is zero: R32 indices below 65536 (an R16 mesh would need every
        # odd-position index to be 0, which no real triangle list does).
        return 4 if any(lows) else 2
    if max(highs) >= 256:
        # High halves >= 256 mean u32 values >= 2^24: packed u16 pairs, not real indices.
        return 2
    if max(lows) < 256:
        # Both halves small: a small R16 mesh. An R32 mesh this would require indices of the
        # form k * 65536 + (< 256), which no compact vertex buffer produces.
        return 2
    return 4


def _max_index(raw: bytes, stride: int) -> int | None:
    n = len(raw) // stride
    if n == 0:
        return None
    fmt = "H" if stride == 2 else "I"
    return max(struct.unpack_from(f"<{n}{fmt}", raw))


def _position_signature(raw: bytes, stride: int) -> dict[str, Any] | None:
    """Scale-normalized geometry signature of a float3-at-offset-0 vertex stream."""
    if stride < 12 or len(raw) < stride:
        return None
    count = len(raw) // stride
    pts: list[tuple[float, float, float]] = []
    for i in range(count):
        x, y, z = struct.unpack_from("<fff", raw, i * stride)
        if (
            math.isfinite(x)
            and math.isfinite(y)
            and math.isfinite(z)
            and max(abs(x), abs(y), abs(z)) < 1e7
        ):
            pts.append((x, y, z))
    if len(pts) < 3:
        return None
    n = len(pts)
    cx = sum(p[0] for p in pts) / n
    cy = sum(p[1] for p in pts) / n
    cz = sum(p[2] for p in pts) / n
    radii = sorted(math.sqrt((p[0] - cx) ** 2 + (p[1] - cy) ** 2 + (p[2] - cz) ** 2) for p in pts)
    max_r = max(radii[-1], 1e-9)
    quantiles = [
        round(radii[min(n - 1, int(q * (n - 1)))] / max_r, 5) for q in (0.1, 0.25, 0.5, 0.75, 0.9)
    ]
    ext = [max(p[k] for p in pts) - min(p[k] for p in pts) for k in range(3)]
    ext_sorted = sorted(ext, reverse=True)
    top = max(ext_sorted[0], 1e-9)
    return {
        "radial_quantiles": quantiles,
        "extent_ratios": [round(v / top, 5) for v in ext_sorted],
        "extent": [round(v, 6) for v in ext],
    }


def _resource_entry(rec: dict[str, Any], kind: str) -> dict[str, Any]:
    return rec.setdefault(
        "_entry",
        {
            "kind": kind,
            "slots": set(),
            "draws": set(),
            "files": [],
            "parts": set(),
        },
    )


def build_resource_snapshot(
    dump_dir: str | Path,
    *,
    game_id: str | None = None,
    game_version: str | None = None,
    anonymize: bool = False,
    max_files_listed: int = 3,
) -> dict[str, Any]:
    """Read-only fingerprint of every IB/VB/texture/SRV buffer in a FrameAnalysis dump directory."""
    root = Path(dump_dir).resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"dump_dir does not exist or is not a directory: {dump_dir}")

    draws: dict[str, dict[str, str]] = {}
    per_hash: dict[str, dict[str, Any]] = {}
    digests: list[str] = []
    file_count = 0

    for p in sorted(root.rglob("*")):
        if not p.is_file() or p.suffix.lower() not in _RESOURCE_EXTS:
            continue
        meta = parse_dump_filename(p.name)
        if meta is None:
            continue
        kind = classify_slot(meta["slot"], meta["ext"])
        if kind is None:
            continue
        file_count += 1
        h = meta["hash"]
        rec = per_hash.setdefault(h, {})
        entry = _resource_entry(rec, kind)
        if entry["kind"] != kind:
            # Same hash seen as two kinds (e.g. a buffer bound as VB and SRV): keep the first.
            entry.setdefault("also_bound_as", set()).add(kind)
        entry["slots"].add(meta["slot"])
        if meta["draw_id"]:
            entry["draws"].add(meta["draw_id"])
            draws.setdefault(meta["draw_id"], {})[meta["slot"]] = h
        rel = p.relative_to(root).as_posix()
        if len(entry["files"]) < max_files_listed:
            entry["files"].append(rel)

        ext = meta["ext"]
        if ext == ".txt":
            hdr = _read_txt_header(p)
            if kind == "ib":
                if "index count" in hdr:
                    entry["parts"].add((hdr.get("first index", 0), hdr["index count"]))
                if hdr.get("format"):
                    entry.setdefault("format", hdr["format"])
                if hdr.get("topology"):
                    entry.setdefault("topology", hdr["topology"])
            elif kind in ("vb", "srv_buffer"):
                if "stride" in hdr:
                    entry.setdefault("stride", hdr["stride"])
                if "vertex count" in hdr:
                    entry.setdefault("txt_vertex_count", hdr["vertex count"])
                if hdr.get("elements") and "layout" not in entry:
                    slot_idx = int(meta["slot"][2:]) if meta["slot"].startswith("vb") else None
                    entry["layout"] = _layout_signature(hdr["elements"], slot_idx)
                if hdr.get("topology"):
                    entry.setdefault("topology", hdr["topology"])
        elif ext in (".buf", ".ib", ".vb"):
            # Only remember where the bytes are: they are read one hash at a time below, so the
            # peak memory is one buffer instead of every unique buffer of the dump.
            entry.setdefault("buf_path", p)
        elif ext == ".dds":
            if "content_crc32c" in entry:
                continue
            raw = p.read_bytes()
            digests.append(hashlib.sha256(raw).hexdigest())
            info = inspect_dds_bytes(raw, filename=p.name)
            if not info.get("valid_magic"):
                continue
            entry["byte_len"] = len(raw)
            entry["content_crc32c"] = int(info.get("payload_crc32c") or crc32c(raw[128:]))
            mips = info.get("mip_crc32c") or {}
            if isinstance(mips, list):
                mips = {f"mip{i}": v for i, v in enumerate(mips[:3])}
            entry["texture"] = {
                "width": int(info.get("width", 0)),
                "height": int(info.get("height", 0)),
                "format": str(info.get("dxgi_format_name", "UNKNOWN")),
                "mip_count": int(info.get("mip_count", 1)),
                "is_srgb": bool(info.get("is_srgb")),
                "mip_crc32c": {k: int(v) for k, v in mips.items()},
            }

    # Draw context: (anchor IB hash, slot) for every non-IB resource bound in a draw with an IB.
    contexts: dict[str, set[tuple[str, str]]] = {}
    for slots in draws.values():
        anchor = slots.get("ib")
        if not anchor:
            continue
        for slot, h in slots.items():
            if slot != "ib":
                contexts.setdefault(h, set()).add((anchor, slot))

    resources: dict[str, dict[str, Any]] = {}
    for h, rec in per_hash.items():
        e = rec["_entry"]
        out: dict[str, Any] = {
            "kind": e["kind"],
            "slots": sorted(e["slots"]),
            "draw_count": len(e["draws"]),
            "files": e["files"],
        }
        if "also_bound_as" in e:
            out["also_bound_as"] = sorted(e["also_bound_as"])
        raw: bytes | None = None
        if "buf_path" in e and "content_crc32c" not in e:
            raw = e["buf_path"].read_bytes()
            digests.append(hashlib.sha256(raw).hexdigest())
            e["byte_len"] = len(raw)
            e["content_crc32c"] = crc32c(raw)
        for k in ("byte_len", "content_crc32c", "topology", "texture"):
            if k in e:
                out[k] = e[k]
        if e["kind"] == "ib":
            stride = _index_stride_from_format(e.get("format"))
            if stride is None and raw is not None:
                stride = _guess_index_stride(raw)
            ib: dict[str, Any] = {"index_stride": stride, "format": e.get("format")}
            if raw is not None and stride:
                ib["index_count"] = len(raw) // stride
                ib["vertex_range"] = (_max_index(raw, stride) or 0) + 1
            elif e["parts"]:
                ib["index_count"] = max(fi + cnt for fi, cnt in e["parts"])
            ib["parts"] = [[fi, cnt] for fi, cnt in sorted(e["parts"])]
            out["ib"] = ib
        elif e["kind"] in ("vb", "srv_buffer"):
            stride = e.get("stride")
            vb: dict[str, Any] = {"stride": stride, "layout": e.get("layout", [])}
            if raw is not None and stride:
                vb["vertex_count"] = len(raw) // stride
            elif "txt_vertex_count" in e:
                vb["vertex_count"] = e["txt_vertex_count"]
            layout = vb["layout"]
            if layout:
                pos_ok = layout[0].startswith("POSITION0:R32G32B32")
            else:
                # No layout header: only vb0 conventionally starts with float3 positions; vb1/vb2
                # usually hold UVs or blend indices/weights and would give a noisy signature.
                pos_ok = "vb0" in e["slots"]
            if raw is not None and stride and pos_ok and e["kind"] == "vb":
                sig = _position_signature(raw, stride)
                if sig:
                    vb["geometry"] = sig
            out[e["kind"]] = vb
        raw = None  # drop this buffer before the next one is read
        ctx = contexts.get(h)
        if ctx:
            out["contexts"] = sorted([a, s] for a, s in ctx)
        resources[h] = out

    combined = hashlib.sha256("\n".join(sorted(digests)).encode("utf-8")).hexdigest()
    kinds: dict[str, int] = {}
    for r in resources.values():
        kinds[r["kind"]] = kinds.get(r["kind"], 0) + 1
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": SNAPSHOT_KIND,
        "game_id": game_id.lower() if game_id else None,
        "game_version": game_version,
        "generated_utc": datetime.now(UTC).isoformat(),
        "provenance": {
            "source_dir": "<redacted>" if anonymize else str(root),
            "fingerprinted_files": file_count,
            "draw_count": len(draws),
            "inputs_sha256": combined,
            "anonymized": anonymize,
        },
        "resource_counts": dict(sorted(kinds.items())),
        "resources": dict(sorted(resources.items())),
    }


def load_snapshot(source: str | Path | dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    """Accept a snapshot dict, a snapshot JSON file, or a dump directory (fingerprinted now)."""
    if isinstance(source, dict):
        snap = source
    else:
        p = Path(source)
        if p.is_dir():
            return build_resource_snapshot(p, **kwargs)
        if not p.is_file():
            raise FileNotFoundError(f"snapshot source not found: {source}")
        snap = json.loads(p.read_text(encoding="utf-8-sig"))
    if not isinstance(snap, dict) or snap.get("kind") != SNAPSHOT_KIND:
        raise ValueError(
            f"not a {SNAPSHOT_KIND} document: {source if not isinstance(source, dict) else '<dict>'}"
        )
    return snap


# --------------------------------------------------------------------------------------------
# Pair scoring
# --------------------------------------------------------------------------------------------


def _ratio(a: float | None, b: float | None) -> float | None:
    if a is None or b is None:
        return None
    if a <= 0 and b <= 0:
        return 1.0
    if a <= 0 or b <= 0:
        return 0.0
    return min(a, b) / max(a, b)


def _count_score(a: int | None, b: int | None, tol_pct: float) -> float | None:
    """1.0 for equal counts, 0.5 at the tolerance edge, 0 (gate) beyond it."""
    r = _ratio(a, b)
    if r is None:
        return None
    diff_pct = (1.0 - r) * 100.0
    if diff_pct > tol_pct:
        return 0.0
    return 1.0 - 0.5 * diff_pct / max(tol_pct, 1e-9)


def _weighted(features: dict[str, tuple[float | None, float]]) -> float:
    num = 0.0
    den = 0.0
    for val, w in features.values():
        if val is None:
            continue
        num += val * w
        den += w
    return num / den if den > 0 else 0.0


def _parts_profile_score(
    pa: list[list[int]], pb: list[list[int]], total_a: int | None, total_b: int | None
) -> float | None:
    if not pa or not pb:
        return None
    if len(pa) != len(pb):
        return 0.6 * min(len(pa), len(pb)) / max(len(pa), len(pb))
    ta = max(total_a or 0, max(fi + c for fi, c in pa), 1)
    tb = max(total_b or 0, max(fi + c for fi, c in pb), 1)
    err = sum(abs(a[0] / ta - b[0] / tb) + abs(a[1] / ta - b[1] / tb) for a, b in zip(pa, pb))
    return max(0.0, 1.0 - err / len(pa))


def score_ib(a: dict[str, Any], b: dict[str, Any], tol_pct: float) -> tuple[float, dict[str, Any]]:
    ia, ib_ = a.get("ib", {}), b.get("ib", {})
    count = _count_score(ia.get("index_count"), ib_.get("index_count"), tol_pct)
    if count == 0.0:
        return 0.0, {"gate": "index_count_outside_tolerance"}
    vrange = _count_score(ia.get("vertex_range"), ib_.get("vertex_range"), tol_pct)
    if vrange == 0.0:
        vrange = 0.1
    parts = _parts_profile_score(
        ia.get("parts", []), ib_.get("parts", []), ia.get("index_count"), ib_.get("index_count")
    )
    fmt = None
    if ia.get("index_stride") and ib_.get("index_stride"):
        fmt = 1.0 if ia["index_stride"] == ib_["index_stride"] else 0.85
    feats = {
        "index_count": (count, 0.35),
        "vertex_range": (vrange, 0.25),
        "parts": (parts, 0.25),
        "index_format": (fmt, 0.15),
    }
    return _weighted(feats), {
        k: (round(v, 4) if v is not None else None) for k, (v, _) in feats.items()
    }


def _geometry_score(ga: dict[str, Any] | None, gb: dict[str, Any] | None) -> float | None:
    if not ga or not gb:
        return None
    q1, q2 = ga["radial_quantiles"], gb["radial_quantiles"]
    e1, e2 = ga["extent_ratios"], gb["extent_ratios"]
    rad_err = math.sqrt(sum((x - y) ** 2 for x, y in zip(q1, q2)) / len(q1))
    ext_err = math.sqrt(sum((x - y) ** 2 for x, y in zip(e1, e2)) / len(e1))
    return math.exp(-4.0 * (rad_err + ext_err))


def score_buffer(
    a: dict[str, Any], b: dict[str, Any], kind: str, tol_pct: float
) -> tuple[float, dict[str, Any]]:
    va, vb = a.get(kind, {}), b.get(kind, {})
    count = _count_score(va.get("vertex_count"), vb.get("vertex_count"), tol_pct)
    if count == 0.0:
        return 0.0, {"gate": "vertex_count_outside_tolerance"}
    stride = None
    if va.get("stride") and vb.get("stride"):
        stride = 1.0 if va["stride"] == vb["stride"] else 0.5
    layout = None
    la, lb = set(va.get("layout") or []), set(vb.get("layout") or [])
    if la and lb:
        layout = len(la & lb) / len(la | lb)
    geom = _geometry_score(va.get("geometry"), vb.get("geometry"))
    slots = _jaccard(a.get("slots"), b.get("slots"))
    feats = {
        "vertex_count": (count, 0.35),
        "stride": (stride, 0.15),
        "layout": (layout, 0.2),
        "geometry": (geom, 0.3),
        "slot": (slots, 0.1),
    }
    ev = {k: (round(v, 4) if v is not None else None) for k, (v, _) in feats.items()}
    if stride is not None and stride < 1.0:
        ev["layout_changed"] = True
    return _weighted(feats), ev


def _jaccard(a: list[str] | None, b: list[str] | None) -> float | None:
    if not a or not b:
        return None
    sa, sb = set(a), set(b)
    return len(sa & sb) / len(sa | sb)


def score_texture(a: dict[str, Any], b: dict[str, Any]) -> tuple[float, dict[str, Any]]:
    ta, tb = a.get("texture"), b.get("texture")
    if not ta or not tb:
        return 0.0, {"gate": "missing_texture_header"}
    fmt = 1.0 if ta["format"] == tb["format"] else (0.5 if ta["is_srgb"] == tb["is_srgb"] else 0.2)
    if (ta["width"], ta["height"]) == (tb["width"], tb["height"]):
        dims = 1.0
    elif (
        ta["height"]
        and tb["height"]
        and abs(ta["width"] / ta["height"] - tb["width"] / tb["height"]) < 1e-6
    ):
        dims = 0.6
    else:
        dims = 0.15
    mips = 1.0 if ta["mip_count"] == tb["mip_count"] else 0.7
    slots = _jaccard(a.get("slots"), b.get("slots"))
    feats = {
        "format": (fmt, 0.3),
        "dimensions": (dims, 0.3),
        "mip_count": (mips, 0.1),
        "slot": (slots, 0.3),
    }
    score = _weighted(feats)
    ev = {k: (round(v, 4) if v is not None else None) for k, (v, _) in feats.items()}
    ma, mb = ta.get("mip_crc32c") or {}, tb.get("mip_crc32c") or {}
    shared = sorted(k for k in ma if k in mb and ma[k] == mb[k])
    if shared:
        ev["shared_mip_crc32c"] = shared
        score = 0.5 + 0.5 * score
    return score, ev


def _context_score(
    old_ctx: list[list[str]] | None,
    new_ctx: list[list[str]] | None,
    anchor_map: dict[str, str],
) -> float | None:
    """Dice overlap of (anchor IB, slot) sets after translating old anchors through anchor_map."""
    if not old_ctx or not new_ctx:
        return None
    mapped = {(anchor_map[a], s) for a, s in old_ctx if a in anchor_map}
    if not mapped:
        return None
    new_set = {(a, s) for a, s in new_ctx}
    return 2.0 * len(mapped & new_set) / (len(mapped) + len(new_set))


# --------------------------------------------------------------------------------------------
# Matching
# --------------------------------------------------------------------------------------------


def _tier(conf: float, exact: bool) -> str:
    if exact:
        return "exact"
    if conf >= TIER_HIGH:
        return "high"
    if conf >= TIER_MEDIUM:
        return "medium"
    return "low"


def _match_kind(
    kind: str,
    old_items: dict[str, dict[str, Any]],
    new_items: dict[str, dict[str, Any]],
    *,
    tol_pct: float,
    min_score: float,
    anchor_map: dict[str, str],
) -> tuple[list[dict[str, Any]], set[str], set[str]]:
    """Greedy one-to-one assignment by descending score, with per-pair margin to the runner-up."""
    old_keys = sorted(old_items)
    new_keys = sorted(new_items)

    # Exact content matches first (hash changed but bytes did not, e.g. a descriptor change).
    # Only a *unique* byte-identical pair is "exact". Placeholder resources (flat black/white/
    # normal textures, generic quad buffers) often share identical bytes across several hashes;
    # then identical bytes prove nothing about which target is right, so those pairs are scored
    # by draw context and always flagged ambiguous (never auto-promoted).
    def _content_key(r: dict[str, Any]) -> tuple[int, int] | None:
        if "content_crc32c" in r and r.get("byte_len"):
            return (r["content_crc32c"], r["byte_len"])
        return None

    by_crc: dict[tuple[int, int], list[str]] = {}
    for nk in new_keys:
        key = _content_key(new_items[nk])
        if key is not None:
            by_crc.setdefault(key, []).append(nk)
    old_crc_count: dict[tuple[int, int], int] = {}
    for ok in old_keys:
        key = _content_key(old_items[ok])
        if key is not None:
            old_crc_count[key] = old_crc_count.get(key, 0) + 1

    pairs: list[tuple[float, str, str, dict[str, Any], bool, bool]] = []
    row_best: dict[str, list[float]] = {}
    col_best: dict[str, list[float]] = {}

    def _push_top(store: dict[str, list[float]], key: str, val: float) -> None:
        cur = store.setdefault(key, [])
        cur.append(val)
        cur.sort(reverse=True)
        del cur[2:]

    for ok in old_keys:
        o = old_items[ok]
        okey = _content_key(o)
        exact_hits = by_crc.get(okey, []) if okey is not None else []
        old_sources = old_crc_count.get(okey, 0) if okey is not None else 0
        shared_content = bool(exact_hits) and (len(exact_hits) > 1 or old_sources > 1)
        for nk in new_keys:
            n = new_items[nk]
            forced_ambiguous = False
            if nk in exact_hits and not shared_content:
                score, ev, exact = 1.0, {"content_crc32c": "identical"}, True
            elif nk in exact_hits:
                exact = False
                forced_ambiguous = True
                ev = {
                    "content_crc32c": "identical_shared",
                    "identical_new_targets": len(exact_hits),
                    "identical_old_sources": old_sources,
                }
                ctx = (
                    _context_score(o.get("contexts"), n.get("contexts"), anchor_map)
                    if kind != "ib"
                    else None
                )
                ev["draw_context"] = round(ctx, 4) if ctx is not None else None
                # Identical bytes give a floor; draw context decides between the targets.
                score = 0.5 + 0.5 * ctx if ctx is not None else NO_CONTEXT_TEXTURE_CAP
            else:
                exact = False
                if kind == "ib":
                    score, ev = score_ib(o, n, tol_pct)
                elif kind == "texture":
                    score, ev = score_texture(o, n)
                else:
                    score, ev = score_buffer(o, n, kind, tol_pct)
                if kind != "ib" and score > 0:
                    ctx = _context_score(o.get("contexts"), n.get("contexts"), anchor_map)
                    ev["draw_context"] = round(ctx, 4) if ctx is not None else None
                    if ctx is not None:
                        w_ctx = 0.6 if kind == "texture" else 0.4
                        score = (1 - w_ctx) * score + w_ctx * ctx
                    elif kind == "texture" and not ev.get("shared_mip_crc32c"):
                        score = min(score, NO_CONTEXT_TEXTURE_CAP)
                        ev["capped_no_context"] = True
            if score <= 0:
                continue
            _push_top(row_best, ok, score)
            _push_top(col_best, nk, score)
            if score >= min_score:
                pairs.append((score, ok, nk, ev, exact, forced_ambiguous))

    pairs.sort(key=lambda t: (-t[0], t[1], t[2]))
    used_old: set[str] = set()
    used_new: set[str] = set()
    results: list[dict[str, Any]] = []
    # Second-best new hash per old hash (for the report).
    best_per_old: dict[str, list[tuple[float, str]]] = {}
    for score, ok, nk, _ev, _ex, _fa in pairs:
        lst = best_per_old.setdefault(ok, [])
        if len(lst) < 2:
            lst.append((score, nk))

    for score, ok, nk, ev, exact, forced_ambiguous in pairs:
        if ok in used_old or nk in used_new:
            continue
        used_old.add(ok)
        used_new.add(nk)
        rb = row_best.get(ok, [score])
        cb = col_best.get(nk, [score])
        second = max(rb[1] if len(rb) > 1 else 0.0, cb[1] if len(cb) > 1 else 0.0)
        margin = max(0.0, score - second)
        if exact:
            conf = 1.0
        else:
            conf = score * (0.6 + 0.4 * min(1.0, margin / FULL_MARGIN))
        ambiguous = forced_ambiguous or ((not exact) and margin < AMBIGUOUS_MARGIN)
        cand: dict[str, Any] = {
            "old_hash": ok,
            "new_hash": nk,
            "resource_kind": kind,
            "score": round(score, 4),
            "margin": round(margin, 4),
            "confidence": round(conf, 4),
            "tier": _tier(conf, exact),
            "ambiguous": ambiguous,
            "evidence": ev,
        }
        alts = [alt for alt in best_per_old.get(ok, []) if alt[1] != nk]
        if alts:
            cand["runner_up"] = {"new_hash": alts[0][1], "score": round(alts[0][0], 4)}
        if kind == "ib":
            pm = _part_map(old_items[ok].get("ib", {}), new_items[nk].get("ib", {}))
            if pm:
                cand["part_map"] = pm
        results.append(cand)
    return results, used_old, used_new


def _part_map(ia: dict[str, Any], ib_: dict[str, Any]) -> list[dict[str, int]] | None:
    """Pair sub-mesh draws (first index / index count) in order when both IBs have equal part counts.

    Useful for updating ``match_first_index`` in TextureOverride sections.
    """
    pa, pb = ia.get("parts") or [], ib_.get("parts") or []
    if not pa or len(pa) != len(pb):
        return None
    return [
        {
            "old_first_index": a[0],
            "new_first_index": b[0],
            "old_index_count": a[1],
            "new_index_count": b[1],
        }
        for a, b in zip(pa, pb)
    ]


def propose_hash_migrations(
    old: str | Path | dict[str, Any],
    new: str | Path | dict[str, Any],
    *,
    game_id: str | None = None,
    from_version: str | None = None,
    to_version: str | None = None,
    focus_hashes: list[str] | None = None,
    focus_only: bool = False,
    count_tolerance_pct: float = 15.0,
    min_score: float = DEFAULT_MIN_SCORE,
) -> dict[str, Any]:
    """Propose old→new hash candidates between two snapshots (or dump directories)."""
    old_snap = load_snapshot(old, game_id=game_id, game_version=from_version)
    new_snap = load_snapshot(new, game_id=game_id, game_version=to_version)
    old_res: dict[str, dict[str, Any]] = old_snap["resources"]
    new_res: dict[str, dict[str, Any]] = new_snap["resources"]

    focus = {h.strip().lower() for h in (focus_hashes or []) if _HEX_RE.match(h.strip().lower())}
    unchanged = sorted(h for h in old_res if h in new_res)
    unchanged_set = set(unchanged)

    def _by_kind(res: dict[str, dict[str, Any]]) -> dict[str, dict[str, dict[str, Any]]]:
        out: dict[str, dict[str, dict[str, Any]]] = {}
        for h, r in res.items():
            if h in unchanged_set:
                continue
            out.setdefault(r["kind"], {})[h] = r
        return out

    # Matching always runs on the full snapshots: IB matches are the draw-context anchors of
    # VBs/textures, and unfocused resources are real competitors for the same new hashes.
    # ``focus_only`` only restricts what is reported (see below).
    old_kinds = _by_kind(old_res)
    new_kinds = _by_kind(new_res)

    candidates: list[dict[str, Any]] = []
    matched_old: set[str] = set()
    matched_new: set[str] = set()
    # IBs first: their matches become the anchors for VB/texture draw context.
    anchor_map: dict[str, str] = {h: h for h in unchanged if old_res[h]["kind"] == "ib"}
    for kind in ("ib", "vb", "srv_buffer", "texture"):
        res, uo, un = _match_kind(
            kind,
            old_kinds.get(kind, {}),
            new_kinds.get(kind, {}),
            tol_pct=count_tolerance_pct,
            min_score=min_score,
            anchor_map=anchor_map,
        )
        if kind == "ib":
            for c in res:
                if c["confidence"] >= TIER_MEDIUM and not c["ambiguous"]:
                    anchor_map[c["old_hash"]] = c["new_hash"]
        candidates.extend(res)
        matched_old |= uo
        matched_new |= un

    candidates.sort(key=lambda c: (-c["confidence"], c["resource_kind"], c["old_hash"]))
    unmatched_old = sorted(h for k in old_kinds.values() for h in k if h not in matched_old)
    unmatched_new = sorted(h for k in new_kinds.values() for h in k if h not in matched_new)
    filtered_at_output = bool(focus_only and focus)
    if filtered_at_output:
        candidates = [c for c in candidates if c["old_hash"] in focus]
        unmatched_old = [h for h in unmatched_old if h in focus]

    tiers: dict[str, int] = {}
    for c in candidates:
        tiers[c["tier"]] = tiers.get(c["tier"], 0) + 1

    doc: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "kind": CANDIDATES_KIND,
        "game_id": (game_id or old_snap.get("game_id") or new_snap.get("game_id")),
        "from_version": from_version or old_snap.get("game_version"),
        "to_version": to_version or new_snap.get("game_version"),
        "generated_utc": datetime.now(UTC).isoformat(),
        "generator": {
            "algorithm": "kind_bucketed_feature_similarity+draw_context+greedy_unique_assignment",
            "count_tolerance_pct": count_tolerance_pct,
            "min_score": min_score,
            "tier_thresholds": {"high": TIER_HIGH, "medium": TIER_MEDIUM},
            "ambiguous_margin": AMBIGUOUS_MARGIN,
            "focus_only": filtered_at_output,
        },
        "provenance": {
            "old_snapshot": {
                "inputs_sha256": old_snap.get("provenance", {}).get("inputs_sha256"),
                "resource_counts": old_snap.get("resource_counts"),
            },
            "new_snapshot": {
                "inputs_sha256": new_snap.get("provenance", {}).get("inputs_sha256"),
                "resource_counts": new_snap.get("resource_counts"),
            },
        },
        "summary": {
            "candidate_count": len(candidates),
            "by_tier": dict(sorted(tiers.items())),
            "ambiguous_count": sum(1 for c in candidates if c["ambiguous"]),
            "unchanged_count": len(unchanged),
            "unmatched_old_count": len(unmatched_old),
            "unmatched_new_count": len(unmatched_new),
        },
        "candidates": candidates,
        "unchanged": unchanged,
        "unmatched_old": unmatched_old,
        "unmatched_new": unmatched_new,
    }
    if focus:
        doc["focus_report"] = _focus_report(focus, old_res, unchanged_set, candidates)
    return doc


def _focus_report(
    focus: set[str],
    old_res: dict[str, dict[str, Any]],
    unchanged: set[str],
    candidates: list[dict[str, Any]],
) -> dict[str, Any]:
    by_old = {c["old_hash"]: c for c in candidates}
    items: list[dict[str, Any]] = []
    counts: dict[str, int] = {}
    for h in sorted(focus):
        if h in unchanged:
            item = {"hash": h, "status": "unchanged"}
        elif h in by_old:
            c = by_old[h]
            item = {
                "hash": h,
                "status": "candidate",
                "new_hash": c["new_hash"],
                "confidence": c["confidence"],
                "tier": c["tier"],
                "ambiguous": c["ambiguous"],
            }
        elif h in old_res:
            item = {"hash": h, "status": "unmatched"}
        else:
            item = {"hash": h, "status": "not_in_old_snapshot"}
        counts[item["status"]] = counts.get(item["status"], 0) + 1
        items.append(item)
    return {"focus_count": len(focus), "by_status": dict(sorted(counts.items())), "items": items}


def collect_referenced_hashes(mod_dir: str | Path) -> dict[str, list[str]]:
    """Hashes referenced by active INI sections of a Mod folder → list of section names (read-only)."""
    root = Path(mod_dir)
    if not root.exists():
        raise FileNotFoundError(f"mod_dir not found: {mod_dir}")
    files = [root] if root.is_file() else sorted(root.rglob("*.ini"))
    out: dict[str, list[str]] = {}
    for p in files:
        if root.is_dir() and any(
            part.upper().startswith("DISABLED") for part in p.relative_to(root).parts
        ):
            continue
        raw = p.read_bytes()
        try:
            text, _enc = decode_text_bytes(raw)
        except UnsupportedTextEncodingError:
            text = raw.decode("utf-8", errors="replace")
        doc = parse_ini_cst(text)
        for item in doc.get("symbols", {}).get("hashes", []):
            h = str(item.get("hash", "")).lower()
            if not _HEX_RE.match(h):
                continue
            sec = item.get("section") or ""
            lst = out.setdefault(h, [])
            if sec and sec not in lst:
                lst.append(sec)
    return dict(sorted(out.items()))


# --------------------------------------------------------------------------------------------
# Promotion into a loader-compatible catalog
# --------------------------------------------------------------------------------------------


def promote_migration_candidates(
    doc: dict[str, Any],
    *,
    min_confidence: float = TIER_HIGH,
    accept: list[str] | None = None,
    reject: list[str] | None = None,
    include_ambiguous: bool = False,
) -> dict[str, Any]:
    """Build a regular catalog (``migrations`` + ``migration_meta``) from reviewed candidates.

    * ``accept``: old hashes promoted regardless of confidence/ambiguity (human-reviewed).
    * ``reject``: old hashes never promoted.
    * Otherwise a candidate is promoted when ``confidence >= min_confidence`` and it is not
      ambiguous (unless ``include_ambiguous``).
    """
    if not isinstance(doc, dict) or doc.get("kind") != CANDIDATES_KIND:
        raise ValueError(f"expected a {CANDIDATES_KIND} document")
    acc = {h.strip().lower() for h in (accept or [])}
    rej = {h.strip().lower() for h in (reject or [])}
    overlap = acc & rej
    if overlap:
        raise ValueError(f"hashes both accepted and rejected: {sorted(overlap)}")

    migrations: dict[str, str] = {}
    meta: dict[str, dict[str, Any]] = {}
    skipped: list[dict[str, Any]] = []
    seen_old = {c["old_hash"] for c in doc.get("candidates", [])}
    unknown_accept = sorted(acc - seen_old)

    for c in doc.get("candidates", []):
        old_h, new_h = c["old_hash"], c["new_hash"]
        reviewed = old_h in acc
        if old_h in rej:
            skipped.append({"old_hash": old_h, "reason": "rejected"})
            continue
        if not reviewed:
            if c.get("ambiguous") and not include_ambiguous:
                skipped.append({"old_hash": old_h, "reason": "ambiguous"})
                continue
            if c["confidence"] < min_confidence:
                skipped.append({"old_hash": old_h, "reason": "below_min_confidence"})
                continue
        if old_h == new_h:
            continue
        migrations[old_h] = new_h
        entry: dict[str, Any] = {
            "new_hash": new_h,
            "resource_kind": c["resource_kind"],
            "confidence": c["confidence"],
            "tier": c["tier"],
            "source": "auto_candidate",
            "reviewed": reviewed,
            "from_version": doc.get("from_version"),
            "to_version": doc.get("to_version"),
        }
        if c.get("part_map"):
            entry["part_map"] = c["part_map"]
        meta[old_h] = entry

    # Guard: a promoted new hash must not itself be an old hash being migrated elsewhere in the
    # same version step (a -> b plus b -> c would resolve a to c). Such entries are reported and
    # left out of ``migrations`` / ``migration_meta``; cycles drop every member.
    chained = sorted(o for o, n in migrations.items() if n in migrations)
    for o in chained:
        migrations.pop(o)
        meta.pop(o)
        skipped.append({"old_hash": o, "reason": "intra_step_chain"})
    return {
        "schema_version": SCHEMA_VERSION,
        "game_id": doc.get("game_id"),
        "description": (
            f"Auto-proposed hash migrations {doc.get('from_version') or '?'} -> "
            f"{doc.get('to_version') or '?'} (promoted from {CANDIDATES_KIND})."
        ),
        "migrations": dict(sorted(migrations.items())),
        "migration_meta": dict(sorted(meta.items())),
        "provenance": {
            "promoted_utc": datetime.now(UTC).isoformat(),
            "min_confidence": min_confidence,
            "include_ambiguous": include_ambiguous,
            "accepted": sorted(acc),
            "rejected": sorted(rej),
            "unknown_accepted_hashes": unknown_accept,
            "intra_step_chains": chained,
            "candidates_generated_utc": doc.get("generated_utc"),
            "skipped": skipped,
        },
    }
