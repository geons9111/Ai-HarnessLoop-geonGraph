#!/usr/bin/env python3
"""Generic Document Hygiene & External Lint Normalization Engine.

Provides:
- Shared filesystem safety primitives (non-symlink / non-reparse-point detection
  and non-blocking single-open regular-file reading)
- Pure-Python document hygiene checks (CommonMark container-aware fences,
  Mermaid contrast/label/init/frame rules, task-record reference prohibition)
- Fail-closed external lint output normalization (0/1/2)
- Standalone CLI and Python engine API (`run_doc_lint_engine`)
"""
from __future__ import annotations

import argparse
import errno
import hashlib
import json
import os
import pathlib
import posixpath
import re
import stat
import subprocess
import sys
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
REPO_ROOT_DEFAULT = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import adapter_loader as al  # noqa: E402

STANDARD_MERMAID_INIT = (
    '%%{init: {"theme":"base","themeVariables":{"darkMode":false,"background":"#ffffff",'
    '"primaryColor":"#e8f0fe","primaryTextColor":"#000000","primaryBorderColor":"#1f2933",'
    '"secondaryColor":"#fff4cc","secondaryTextColor":"#000000","secondaryBorderColor":"#1f2933",'
    '"tertiaryColor":"#eef1f4","tertiaryTextColor":"#000000","tertiaryBorderColor":"#1f2933",'
    '"lineColor":"#1f2933","textColor":"#000000","mainBkg":"#e8f0fe","nodeBorder":"#1f2933",'
    '"nodeTextColor":"#000000","clusterBkg":"#eef1f4","clusterBorder":"#1f2933",'
    '"titleColor":"#000000","edgeLabelBackground":"#e8f0fe","noteBkgColor":"#fff8c4",'
    '"noteTextColor":"#000000","noteBorderColor":"#1f2933","actorBkg":"#e8f0fe",'
    '"actorBorder":"#1f2933","actorTextColor":"#000000","actorLineColor":"#1f2933",'
    '"signalColor":"#1f2933","signalTextColor":"#000000","labelBoxBkgColor":"#e8f0fe",'
    '"labelBoxBorderColor":"#1f2933","labelTextColor":"#000000","loopTextColor":"#000000",'
    '"activationBkgColor":"#d0e0ff","activationBorderColor":"#1f2933","labelColor":"#000000",'
    '"altBackground":"#eef1f4","classText":"#000000","sequenceNumberColor":"#ffffff"}}}%%'
)

FAILURE_CLASS_PRIORITY: Tuple[str, ...] = (
    "timeout",
    "process_crash",
    "new_tool_required",
    "tool_missing_restore",
    "env_error",
    "invalid_output",
)

_FINDING_ALLOWED_KEYS = {"severity", "code", "message", "path", "line"}
_FINDING_SEVERITIES = {"error", "warning", "info"}
_FILE_ATTRIBUTE_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)

_TASK_RECORD_REF_RE = re.compile(r"(?:^|/)\.agents/\.?tasks/HRN-[0-9]{8}-[0-9]{3}(?:/|$)")
_EXTERNAL_SCHEME_RE = re.compile(r"^(?:https?|mailto|tel):", re.IGNORECASE)
_MD_LINK_RE = re.compile(r"\[[^\]]*\]\(([^)\s]+)(?:\s+[\"'][^\"']*[\"'])?\)")
_MD_REF_DEF_RE = re.compile(r"^\s*\[[^\]]+\]:\s*<?([^\s>]+)>?")
_PROSE_PATH_TOKEN_RE = re.compile(r"[A-Za-z0-9._/~-]+(?:/[A-Za-z0-9._~-]+)+")

_MERMAID_ESCAPE_TOKEN_RE = re.compile(
    r"&#[0-9]+;|&#[xX][0-9A-Fa-f]+;|&[A-Za-z][A-Za-z0-9]*;|#[0-9]+;|#[A-Za-z][A-Za-z0-9]*;"
)
_MERMAID_STYLE_LINE_RE = re.compile(r"^\s*(?:style|classDef)\s+\S+\s+(.+)$")
_MERMAID_DOTTED_LABEL_RE = re.compile(r"-\.\s*(?!->)(?!-)(?:[^.]|\.(?!-))+\.\-(?:>|o|x)?")
_MERMAID_SEQ_PARTICIPANT_RE = re.compile(r'^\s*(?:participant|actor)\s+\S+\s+as\s+"[^"]*"\s*$')
_MERMAID_SEQ_MSG_RE = re.compile(r'^\s*\S+\s*(?:->>|-->>|->|-->|-x|--x|-\)|--\))\s*\S+\s*:\s*"[^"]*"\s*$')
_MERMAID_SEQ_NOTE_RE = re.compile(r'^\s*Note\s+[^:]+:\s*"[^"]*"\s*$', re.IGNORECASE)
_MERMAID_FRAME_SUBGRAPH_RE = re.compile(r'^\s*subgraph\s+docframe\s*\[\s*"\s*"\s*\]\s*$')
_MERMAID_FRAME_STYLE_RE = re.compile(r"^\s*style\s+docframe\s+.*fill\s*:\s*#dde1e5\b", re.IGNORECASE)
_MERMAID_SEQ_RECT_RE = re.compile(r"^\s*rect\s+rgb\(\s*221\s*,\s*225\s*,\s*229\s*\)\s*$", re.IGNORECASE)

_HEX3_RE = re.compile(r"^#([0-9a-fA-F])([0-9a-fA-F])([0-9a-fA-F])$")
_HEX6_RE = re.compile(r"^#([0-9a-fA-F]{2})([0-9a-fA-F]{2})([0-9a-fA-F]{2})$")
_RGB_FUNC_RE = re.compile(
    r"^rgb\(\s*([0-9]{1,3}%?)\s*,\s*([0-9]{1,3}%?)\s*,\s*([0-9]{1,3}%?)\s*\)$",
    re.IGNORECASE,
)

# Common standard CSS color names mapped to (R, G, B)
_CSS_COLORS: Dict[str, Tuple[int, int, int]] = {
    "black": (0, 0, 0),
    "white": (255, 255, 255),
    "red": (255, 0, 0),
    "lime": (0, 255, 0),
    "blue": (0, 0, 255),
    "yellow": (255, 255, 0),
    "cyan": (0, 255, 255),
    "aqua": (0, 255, 255),
    "magenta": (255, 0, 255),
    "fuchsia": (255, 0, 255),
    "silver": (192, 192, 192),
    "gray": (128, 128, 128),
    "grey": (128, 128, 128),
    "maroon": (128, 0, 0),
    "olive": (128, 128, 0),
    "green": (0, 128, 0),
    "purple": (128, 0, 128),
    "teal": (0, 128, 128),
    "navy": (0, 0, 128),
    "orange": (255, 165, 0),
    "pink": (255, 192, 203),
    "brown": (165, 42, 42),
    "indigo": (75, 0, 130),
    "violet": (238, 130, 238),
    "gold": (255, 215, 0),
    "darkblue": (0, 0, 139),
    "darkgreen": (0, 100, 0),
    "darkred": (139, 0, 0),
    "darkslategray": (47, 79, 79),
    "darkslategrey": (47, 79, 79),
    "midnightblue": (25, 25, 112),
    "dimgray": (105, 105, 105),
    "dimgrey": (105, 105, 105),
    "lightgray": (211, 211, 211),
    "lightgrey": (211, 211, 211),
    "lightblue": (173, 216, 230),
    "lightgreen": (144, 238, 144),
    "lightyellow": (255, 255, 224),
    "beige": (245, 245, 220),
    "ivory": (255, 255, 240),
    "snow": (255, 250, 250),
    "whitesmoke": (245, 245, 245),
    "gainsboro": (220, 220, 220),
}


class NonRegularFileError(ValueError):
    """Raised when a target path is a symlink, reparse point, escapes anchor_root, or is not a regular file."""


def _is_symlink_or_reparse_point(st: Any) -> bool:
    """Detect POSIX symlinks and Windows symlinks/junctions/reparse points uniformly."""
    if stat.S_ISLNK(st.st_mode):
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    if attrs and bool(attrs & _FILE_ATTRIBUTE_REPARSE_POINT):
        return True
    if getattr(st, "st_reparse_tag", 0) != 0:
        return True
    return False


def _lexical_relative_segments(target_path: pathlib.Path, anchor_root: pathlib.Path, anchor_res: pathlib.Path) -> List[str]:
    """Compute lexical path segments from anchor_root to target_path without calling .resolve()."""
    if ".." in target_path.parts:
        raise NonRegularFileError(f"path_traversal_forbidden:{target_path}")
    if not target_path.is_absolute():
        segs = [p for p in target_path.parts if p not in ("", ".")]
    else:
        rel: Optional[pathlib.Path] = None
        for base in (anchor_root, anchor_res):
            try:
                rel = target_path.relative_to(base)
                break
            except ValueError:
                continue
        if rel is None:
            raise NonRegularFileError(f"path_outside_anchor_root:{target_path}")
        if ".." in rel.parts:
            raise NonRegularFileError(f"path_traversal_forbidden:{target_path}")
        segs = [p for p in rel.parts if p not in ("", ".")]
    if not segs:
        raise NonRegularFileError(f"target_is_anchor_directory:{target_path}")
    return segs


def _use_nt_lstat_mode() -> bool:
    return os.name == "nt"


def read_regular_file_bytes_nonblocking(target_path: pathlib.Path, *, anchor_root: pathlib.Path) -> bytes:
    """Safely read a regular file once without following symlinks/reparse points or blocking on FIFOs."""
    anchor_res = pathlib.Path(os.path.realpath(anchor_root))
    segs = _lexical_relative_segments(pathlib.Path(target_path), pathlib.Path(anchor_root), anchor_res)

    if _use_nt_lstat_mode():
        cur = anchor_res
        for idx, seg in enumerate(segs):
            cur = cur / seg
            st = os.lstat(cur)
            if _is_symlink_or_reparse_point(st):
                raise NonRegularFileError(f"symlink_or_reparse_point_forbidden:{cur}")
            if idx < len(segs) - 1:
                if not stat.S_ISDIR(st.st_mode):
                    raise NonRegularFileError(f"intermediate_not_directory:{cur}")
            else:
                if not stat.S_ISREG(st.st_mode):
                    raise NonRegularFileError(f"not_regular_file:{cur}")
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
        fd = os.open(str(cur), flags)
        try:
            st_fd = os.fstat(fd)
            if _is_symlink_or_reparse_point(st_fd) or not stat.S_ISREG(st_fd.st_mode):
                raise NonRegularFileError(f"not_regular_file_after_open:{cur}")
            chunks: List[bytes] = []
            while True:
                buf = os.read(fd, 65536)
                if not buf:
                    break
                chunks.append(buf)
            return b"".join(chunks)
        finally:
            os.close(fd)

    # POSIX path using dir_fd + O_NOFOLLOW + O_DIRECTORY + O_NONBLOCK
    o_dir = getattr(os, "O_DIRECTORY", 0)
    o_nofollow = getattr(os, "O_NOFOLLOW", 0)
    o_nonblock = getattr(os, "O_NONBLOCK", 0)

    cur_fd = os.open(str(anchor_res), os.O_RDONLY | o_dir)
    leaf_fd: Optional[int] = None
    try:
        for seg in segs[:-1]:
            try:
                next_fd = os.open(seg, os.O_RDONLY | o_nofollow | o_dir, dir_fd=cur_fd)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise NonRegularFileError(f"symlink_or_non_dir_parent:{seg}") from exc
                raise
            os.close(cur_fd)
            cur_fd = next_fd

        leaf = segs[-1]
        try:
            leaf_fd = os.open(leaf, os.O_RDONLY | o_nofollow | o_nonblock, dir_fd=cur_fd)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR, errno.EISDIR, errno.ENXIO):
                raise NonRegularFileError(f"symlink_or_non_regular_leaf:{leaf}") from exc
            raise

        st_leaf = os.fstat(leaf_fd)
        if _is_symlink_or_reparse_point(st_leaf) or not stat.S_ISREG(st_leaf.st_mode):
            raise NonRegularFileError(f"not_regular_file:{leaf}")

        chunks = []
        while True:
            buf = os.read(leaf_fd, 65536)
            if not buf:
                break
            chunks.append(buf)
        return b"".join(chunks)
    finally:
        if leaf_fd is not None:
            try:
                os.close(leaf_fd)
            except OSError:
                pass
        try:
            os.close(cur_fd)
        except OSError:
            pass


def _parse_rgb_channel(token: str) -> Optional[int]:
    if token.endswith("%"):
        v = int(token[:-1])
        if 0 <= v <= 100:
            return round(v * 255 / 100)
        return None
    v = int(token)
    if 0 <= v <= 255:
        return v
    return None


def _parse_css_color_rgb(raw: str) -> Optional[Tuple[int, int, int]]:
    s = raw.strip().lower()
    if not s:
        return None
    m3 = _HEX3_RE.match(s)
    if m3:
        return (int(m3.group(1) * 2, 16), int(m3.group(2) * 2, 16), int(m3.group(3) * 2, 16))
    m6 = _HEX6_RE.match(s)
    if m6:
        return (int(m6.group(1), 16), int(m6.group(2), 16), int(m6.group(3), 16))
    mrgb = _RGB_FUNC_RE.match(s)
    if mrgb:
        r = _parse_rgb_channel(mrgb.group(1))
        g = _parse_rgb_channel(mrgb.group(2))
        b = _parse_rgb_channel(mrgb.group(3))
        if r is not None and g is not None and b is not None:
            return (r, g, b)
        return None
    return _CSS_COLORS.get(s)


def _wcag_relative_luminance(rgb: Tuple[int, int, int]) -> float:
    def _lin(c: int) -> float:
        srgb = c / 255.0
        return srgb / 12.92 if srgb <= 0.03928 else ((srgb + 0.055) / 1.055) ** 2.4

    r, g, b = rgb
    return 0.2126 * _lin(r) + 0.7152 * _lin(g) + 0.0722 * _lin(b)


def _split_attrs_outside_parens(text: str) -> List[str]:
    parts: List[str] = []
    buf: List[str] = []
    depth = 0
    for ch in text:
        if ch == "(":
            depth += 1
            buf.append(ch)
        elif ch == ")":
            depth = max(0, depth - 1)
            buf.append(ch)
        elif ch == "," and depth == 0:
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    if buf:
        parts.append("".join(buf))
    return parts


def _strip_inline_code_spans(line: str) -> str:
    """Replace CommonMark single/multi-backtick inline code spans with spaces."""
    out: List[str] = []
    i = 0
    n = len(line)
    while i < n:
        if line[i] == "`":
            j = i
            while j < n and line[j] == "`":
                j += 1
            tick_len = j - i
            # Search for matching exact sequence of tick_len backticks
            k = j
            matched_end = -1
            while k < n:
                if line[k] == "`":
                    m = k
                    while m < n and line[m] == "`":
                        m += 1
                    if m - k == tick_len:
                        matched_end = m
                        break
                    k = m
                else:
                    k += 1
            if matched_end != -1:
                out.append(" " * (matched_end - i))
                i = matched_end
                continue
            out.append(line[i:j])
            i = j
        else:
            out.append(line[i])
            i += 1
    return "".join(out)


def _strip_blockquote_prefixes(line: str) -> Tuple[int, str]:
    depth = 0
    rest = line
    while True:
        m = re.match(r"^ {0,3}> ?(.*)$", rest)
        if not m:
            break
        depth += 1
        rest = m.group(1)
    return depth, rest


def _strip_fixed_quotes(line: str, count: int) -> Optional[str]:
    rest = line
    for _ in range(count):
        m = re.match(r"^ {0,3}> ?(.*)$", rest)
        if not m:
            return None
        rest = m.group(1)
    return rest


def _parse_markdown_fences_and_outside_lines(
    lines: List[str],
) -> Tuple[List[Dict[str, Any]], List[Tuple[int, str]]]:
    """CommonMark container-aware (blockquote + list continuation) fenced code block parser."""
    fences: List[Dict[str, Any]] = []
    outside_lines: List[Tuple[int, str]] = []

    in_fence = False
    fence_char = ""
    fence_len = 0
    fence_info = ""
    fence_qdepth = 0
    fence_list_indent = 0
    fence_start_line = 0
    fence_body: List[Tuple[int, str]] = []

    active_list_indent = 0
    active_list_qdepth = 0

    for lineno, raw_line in enumerate(lines, start=1):
        reprocess = True
        while reprocess:
            reprocess = False
            if in_fence:
                stripped_q = _strip_fixed_quotes(raw_line, fence_qdepth)
                if stripped_q is None:
                    # Blockquote container ended -> auto-close fence and reprocess line outside fence
                    fences.append({
                        "start_line": fence_start_line,
                        "info": fence_info,
                        "body": fence_body,
                    })
                    in_fence = False
                    active_list_indent = 0
                    reprocess = True
                    continue

                if fence_list_indent > 0:
                    if stripped_q.strip() == "":
                        inner = ""
                    else:
                        lead_spaces = len(stripped_q) - len(stripped_q.lstrip(" "))
                        if lead_spaces < fence_list_indent:
                            fences.append({
                                "start_line": fence_start_line,
                                "info": fence_info,
                                "body": fence_body,
                            })
                            in_fence = False
                            active_list_indent = 0
                            reprocess = True
                            continue
                        inner = stripped_q[fence_list_indent:]
                else:
                    inner = stripped_q

                # Check closing fence: 0..3 spaces + M >= fence_len of fence_char + optional spaces/tabs
                close_m = re.match(r"^( {0,3})(" + re.escape(fence_char) + r"+)[ \t]*$", inner)
                if close_m and len(close_m.group(2)) >= fence_len:
                    fences.append({
                        "start_line": fence_start_line,
                        "info": fence_info,
                        "body": fence_body,
                    })
                    in_fence = False
                    continue

                fence_body.append((lineno, inner))
                continue

            # Outside fence
            qdepth, after_q = _strip_blockquote_prefixes(raw_line)
            if qdepth != active_list_qdepth:
                active_list_indent = 0
                active_list_qdepth = qdepth

            list_m = re.match(r"^( {0,3}(?:[-+*]|[0-9]{1,9}[.)]))([ \t]+|$)(.*)$", after_q)
            cur_list_indent = 0
            if list_m:
                marker = list_m.group(1)
                sp = list_m.group(2)
                after_marker = list_m.group(3)
                if sp:
                    # CommonMark: marker + 1..4 spaces -> content indent; if >4 spaces, 1 space belongs to list marker
                    sp_expanded = sp.replace("\t", "    ")
                    used_sp = 1 if len(sp_expanded) >= 5 else len(sp_expanded)
                    cur_list_indent = len(marker) + used_sp
                    inner = sp_expanded[used_sp:] + after_marker
                else:
                    cur_list_indent = len(marker) + 1
                    inner = after_marker
                active_list_indent = cur_list_indent
            elif active_list_indent > 0:
                if after_q.strip() == "":
                    cur_list_indent = active_list_indent
                    inner = ""
                else:
                    lead_spaces = len(after_q) - len(after_q.lstrip(" "))
                    if lead_spaces >= active_list_indent:
                        cur_list_indent = active_list_indent
                        inner = after_q[active_list_indent:]
                    else:
                        active_list_indent = 0
                        cur_list_indent = 0
                        inner = after_q
            else:
                inner = after_q

            open_m = re.match(r"^( {0,3})(`{3,}|~{3,})(.*)$", inner)
            if open_m:
                fseq = open_m.group(2)
                fchar = fseq[0]
                info = open_m.group(3)
                if not (fchar == "`" and "`" in info):
                    in_fence = True
                    fence_char = fchar
                    fence_len = len(fseq)
                    fence_info = info.strip()
                    fence_qdepth = qdepth
                    fence_list_indent = cur_list_indent
                    fence_start_line = lineno
                    fence_body = []
                    continue

            outside_lines.append((lineno, raw_line))

    if in_fence:
        fences.append({
            "start_line": fence_start_line,
            "info": fence_info,
            "body": fence_body,
        })
    return fences, outside_lines


_FLOWCHART_DIRECTIVES = {"style", "classdef", "class", "linkstyle", "click", "direction", "end"}
_NODE_SHAPES: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("([", ("])",)),
    ("[[", ("]]",)),
    ("((", ("))",)),
    ("{{", ("}}",)),
    ("[/", ("/]", "\\]")),
    ("[\\", ("\\]", "/]")),
    ("[", ("]",)),
    ("(", (")",)),
    ("{", ("}",)),
)


def _is_valid_quoted_mermaid_label(raw_inner: str) -> bool:
    s = raw_inner.strip()
    if len(s) < 2 or not (s.startswith('"') and s.endswith('"')):
        return False
    content = s[1:-1]
    if '"' in content:
        return False
    stripped = _MERMAID_ESCAPE_TOKEN_RE.sub("", content)
    if ";" in stripped or "#" in stripped:
        return False
    return True


def _check_flowchart_node_labels(line: str) -> List[str]:
    """Return list of offending node label expressions on a flowchart/graph line."""
    s = line.strip()
    if not s or s.startswith("%%"):
        return []
    first_tok = re.split(r"\s+", s, maxsplit=1)[0].lower()
    if first_tok in _FLOWCHART_DIRECTIVES:
        return []
    if first_tok in {"flowchart", "graph"}:
        return []
    if first_tok == "subgraph":
        if "[" not in s:
            return []
        s = s[len("subgraph"):].lstrip()

    bad: List[str] = []
    n = len(s)
    i = 0
    expect_node = True

    while i < n:
        # Skip whitespace
        if s[i].isspace():
            i += 1
            continue

        # Skip pipe edge labels |...|
        if s[i] == "|":
            end_p = s.find("|", i + 1)
            if end_p != -1:
                i = end_p + 1
                expect_node = True
                continue
            break

        # Skip edge arrows and inline text arrows (-- text -->, == text ==>, -. text .->)
        edge_m = re.match(
            r"^(?:<-->|<==>|<-+\.->|o--o|x--x|-\.\s*(?:[^.]|\.(?!-))+\.\-(?:>|o|x)?|"
            r"-\.->|-\.-|--\s+[^-\n]+?\s+-->|==\s+[^=\n]+?\s+==>|-->|---|==>|===|--o|--x|&)",
            s[i:],
        )
        if edge_m:
            i += edge_m.end()
            expect_node = True
            continue

        # Skip class shorthand :::className
        if s[i:i + 3] == ":::":
            cm = re.match(r"^:::[A-Za-z0-9_-]+", s[i:])
            if cm:
                i += cm.end()
                continue

        # Match node id
        id_m = re.match(r"^[A-Za-z0-9_][A-Za-z0-9_-]*", s[i:])
        if id_m and expect_node:
            j = i + id_m.end()
            # Check if immediately followed by a node shape opener
            matched_shape = False
            for opener, closers in _NODE_SHAPES:
                if s.startswith(opener, j):
                    pos = j + len(opener)
                    in_quote = False
                    found_closer: Optional[Tuple[int, str]] = None
                    while pos < n:
                        if s[pos] == '"':
                            in_quote = not in_quote
                            pos += 1
                            continue
                        if not in_quote:
                            for cl in closers:
                                if s.startswith(cl, pos):
                                    found_closer = (pos, cl)
                                    break
                            if found_closer is not None:
                                break
                        pos += 1
                    if found_closer is not None:
                        cpos, cl = found_closer
                        inner = s[j + len(opener):cpos]
                        if not _is_valid_quoted_mermaid_label(inner):
                            bad.append(s[i:cpos + len(cl)])
                        i = cpos + len(cl)
                        expect_node = False
                        matched_shape = True
                    else:
                        bad.append(s[i:])
                        i = n
                        matched_shape = True
                    break
            if matched_shape:
                continue
            i = j
            expect_node = False
            continue

        i += 1

    return bad


def _check_mermaid_fence(fence: Dict[str, Any], rel_path: str) -> List[Dict[str, Any]]:
    findings: List[Dict[str, Any]] = []
    body: List[Tuple[int, str]] = fence["body"]
    start_line: int = fence["start_line"]

    if not body or body[0][1].rstrip() != STANDARD_MERMAID_INIT:
        findings.append({
            "severity": "warning",
            "code": "DOC_MERMAID_MISSING_STANDARD_INIT",
            "message": "Mermaid fence is missing the exact STANDARD_MERMAID_INIT directive on line 1",
            "path": rel_path,
            "line": body[0][0] if body else start_line,
        })

    # Determine diagram type from first non-empty non-comment line
    diagram_kind = ""
    for _, ln in body:
        st = ln.strip()
        if not st or st.startswith("%%"):
            continue
        first_word = re.split(r"\s+", st, maxsplit=1)[0]
        diagram_kind = first_word
        break

    is_flowchart = diagram_kind in {"flowchart", "graph"}
    is_sequence = diagram_kind == "sequenceDiagram"

    has_docframe_sub = False
    has_docframe_style = False
    has_seq_rect = False

    for lineno, ln in body:
        st = ln.strip()
        if not st or st.startswith("%%"):
            continue

        if is_flowchart:
            if _MERMAID_FRAME_SUBGRAPH_RE.match(ln):
                has_docframe_sub = True
            if _MERMAID_FRAME_STYLE_RE.match(ln):
                has_docframe_style = True
        elif is_sequence:
            if _MERMAID_SEQ_RECT_RE.match(ln):
                has_seq_rect = True

        # Check style / classDef fill contrast rule
        sm = _MERMAID_STYLE_LINE_RE.match(ln)
        if sm:
            attr_str = sm.group(1)
            attrs: Dict[str, str] = {}
            for chunk in _split_attrs_outside_parens(attr_str):
                if ":" in chunk:
                    k, v = chunk.split(":", 1)
                    attrs[k.strip().lower()] = v.strip()
            if "fill" in attrs:
                color_val = attrs.get("color")
                if not color_val:
                    findings.append({
                        "severity": "error",
                        "code": "DOC_MERMAID_FILL_NO_DARK_COLOR",
                        "message": "Mermaid style/classDef specifies fill without dark color",
                        "path": rel_path,
                        "line": lineno,
                    })
                else:
                    rgb = _parse_css_color_rgb(color_val)
                    if rgb is None or _wcag_relative_luminance(rgb) > 0.20:
                        findings.append({
                            "severity": "error",
                            "code": "DOC_MERMAID_FILL_NO_DARK_COLOR",
                            "message": f"Mermaid style/classDef color {color_val!r} is unparseable or too light (L > 0.20)",
                            "path": rel_path,
                            "line": lineno,
                        })
            continue

        if is_flowchart:
            for bad_expr in _check_flowchart_node_labels(ln):
                findings.append({
                    "severity": "error",
                    "code": "DOC_MERMAID_UNQUOTED_LABEL",
                    "message": f"Flowchart node label must be double-quoted with escaped ';'/'#': {bad_expr}",
                    "path": rel_path,
                    "line": lineno,
                })
            if _MERMAID_DOTTED_LABEL_RE.search(ln):
                findings.append({
                    "severity": "warning",
                    "code": "DOC_MERMAID_DOTTED_ARROW_LABEL",
                    "message": "Avoid direct label on dotted arrow; use standard arrow label syntax",
                    "path": rel_path,
                    "line": lineno,
                })
        elif is_sequence:
            if (
                _MERMAID_SEQ_PARTICIPANT_RE.match(ln)
                or _MERMAID_SEQ_MSG_RE.match(ln)
                or _MERMAID_SEQ_NOTE_RE.match(ln)
            ):
                findings.append({
                    "severity": "warning",
                    "code": "DOC_MERMAID_SEQ_QUOTED_TEXT",
                    "message": "Avoid outer double quotes on sequenceDiagram alias, message, or Note text",
                    "path": rel_path,
                    "line": lineno,
                })

    if is_flowchart and not (has_docframe_sub and has_docframe_style):
        findings.append({
            "severity": "warning",
            "code": "DOC_MERMAID_MISSING_FRAME",
            "message": 'Flowchart fence is missing subgraph docframe[" "] or style docframe fill:#dde1e5',
            "path": rel_path,
            "line": start_line,
        })
    elif is_sequence and not has_seq_rect:
        findings.append({
            "severity": "warning",
            "code": "DOC_MERMAID_MISSING_FRAME",
            "message": "sequenceDiagram fence is missing rect rgb(221,225,229)",
            "path": rel_path,
            "line": start_line,
        })

    return findings


def _matches_forbidden_task_record_ref(candidate: str, policy_rel: str) -> bool:
    s = candidate.strip().strip("<>\"'")
    if not s or _EXTERNAL_SCHEME_RE.match(s):
        return False
    # Strip #fragment and ?query
    s = s.split("#", 1)[0].split("?", 1)[0].strip()
    if not s:
        return False
    s = s.replace("\\", "/")

    base_dir = posixpath.dirname(policy_rel)
    norms = []
    if base_dir and not s.startswith("/"):
        norms.append(posixpath.normpath(posixpath.join(base_dir, s)))
    norms.append(posixpath.normpath(s))

    for nm in norms:
        cleaned = nm
        while cleaned.startswith("../"):
            cleaned = cleaned[3:]
        while cleaned.startswith("./"):
            cleaned = cleaned[2:]
        if _TASK_RECORD_REF_RE.search(cleaned):
            return True
    return False


def _check_markdown_hygiene(
    rel_path: str,
    raw_bytes: bytes,
    *,
    policy_rel: str,
    task_ref_check_applicable: bool,
) -> List[Dict[str, Any]]:
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        return [{
            "severity": "error",
            "code": "DOC_LINT_INVALID_UTF8",
            "message": f"Invalid UTF-8 encoding: {exc}",
            "path": rel_path,
            "line": None,
        }]

    lines = text.splitlines()
    fences, outside_lines = _parse_markdown_fences_and_outside_lines(lines)
    findings: List[Dict[str, Any]] = []

    for fence in fences:
        info = fence["info"]
        lang = info.split()[0].lower() if info else ""
        if lang == "mermaid":
            findings.extend(_check_mermaid_fence(fence, rel_path))

    if task_ref_check_applicable:
        for lineno, raw_line in outside_lines:
            cleaned_line = _strip_inline_code_spans(raw_line)
            found_on_line = False
            for m in _MD_LINK_RE.finditer(cleaned_line):
                if _matches_forbidden_task_record_ref(m.group(1), policy_rel):
                    findings.append({
                        "severity": "error",
                        "code": "DOC_TASK_RECORD_REF_FORBIDDEN",
                        "message": f"Forbidden reference to task record path: {m.group(1)}",
                        "path": rel_path,
                        "line": lineno,
                    })
                    found_on_line = True
            if not found_on_line:
                rm = _MD_REF_DEF_RE.match(cleaned_line)
                if rm and _matches_forbidden_task_record_ref(rm.group(1), policy_rel):
                    findings.append({
                        "severity": "error",
                        "code": "DOC_TASK_RECORD_REF_FORBIDDEN",
                        "message": f"Forbidden reference definition to task record path: {rm.group(1)}",
                        "path": rel_path,
                        "line": lineno,
                    })
                    found_on_line = True
            if not found_on_line:
                # Strip markdown links and URLs before checking prose paths
                prose = _MD_LINK_RE.sub(" ", cleaned_line)
                prose = re.sub(r"(?:https?|mailto|tel):\S+", " ", prose, flags=re.IGNORECASE)
                for pm in _PROSE_PATH_TOKEN_RE.finditer(prose):
                    tok = pm.group(0).rstrip(".,;:)]}'\"")
                    if _matches_forbidden_task_record_ref(tok, policy_rel):
                        findings.append({
                            "severity": "error",
                            "code": "DOC_TASK_RECORD_REF_FORBIDDEN",
                            "message": f"Forbidden prose reference to task record path: {tok}",
                            "path": rel_path,
                            "line": lineno,
                        })
                        break

    return findings


def _reject_duplicate_json_keys(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
    obj: Dict[str, Any] = {}
    for k, v in pairs:
        if k in obj:
            raise ValueError(f"Duplicate JSON key: {k!r}")
        obj[k] = v
    return obj


def _loads_json_strict(raw_text: str) -> Any:
    return json.loads(raw_text, object_pairs_hook=_reject_duplicate_json_keys)


def _is_strict_pos_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool) and val >= 1


def _is_strict_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _is_valid_finding(item: Any) -> bool:
    if not isinstance(item, dict):
        return False
    if not set(item.keys()).issubset(_FINDING_ALLOWED_KEYS):
        return False
    sev = item.get("severity")
    code = item.get("code")
    msg = item.get("message")
    if sev not in _FINDING_SEVERITIES:
        return False
    if not isinstance(code, str) or not code:
        return False
    if not isinstance(msg, str) or not msg:
        return False
    if "path" in item and item["path"] is not None and not isinstance(item["path"], str):
        return False
    if "line" in item and item["line"] is not None and not _is_strict_pos_int(item["line"]):
        return False
    return True


def _pick_failure_class(candidates: Sequence[str], *, fallback: str) -> str:
    cset = set(candidates)
    for cls in FAILURE_CLASS_PRIORITY:
        if cls in cset:
            return cls
    return fallback


def _run_external_markdownlint(
    md_files: List[str],
    policy: Mapping[str, Any],
    runner_fn: Callable[..., Tuple[int, str, str]],
) -> Tuple[str, List[str], List[Dict[str, Any]]]:
    cmd = ["markdownlint-cli2"]
    if policy.get("markdownlint_config"):
        cmd.extend(["--config", str(policy["markdownlint_config"])])
    cmd.extend(md_files)
    try:
        rc, stdout, _stderr = runner_fn(
            backend="markdownlint",
            cmd=cmd,
            files=list(md_files),
            timeout=int(policy.get("timeout_sec", 60)),
        )
    except (subprocess.TimeoutExpired, TimeoutError):
        return "error", ["timeout"], [{
            "severity": "error",
            "code": "DOC_LINT_TIMEOUT",
            "message": "markdownlint-cli2 timed out",
            "path": None,
            "line": None,
        }]
    except FileNotFoundError:
        return "error", ["tool_missing_restore"], [{
            "severity": "error",
            "code": "DOC_LINT_TOOL_MISSING",
            "message": "markdownlint-cli2 binary not found",
            "path": None,
            "line": None,
        }]

    if rc < 0:
        return "error", ["process_crash"], [{
            "severity": "error",
            "code": "DOC_LINT_TOOL_CRASHED",
            "message": f"markdownlint-cli2 crashed with signal {-rc}",
            "path": None,
            "line": None,
        }]
    if rc >= 2:
        return "error", ["env_error"], [{
            "severity": "error",
            "code": "DOC_LINT_TOOL_ERROR",
            "message": f"markdownlint-cli2 exited with error code {rc}",
            "path": None,
            "line": None,
        }]

    try:
        data = _loads_json_strict(stdout)
    except Exception as exc:
        return "error", ["invalid_output"], [{
            "severity": "error",
            "code": "DOC_LINT_OUTPUT_INVALID",
            "message": f"Invalid markdownlint JSON output: {exc}",
            "path": None,
            "line": None,
        }]

    if not isinstance(data, list):
        return "error", ["invalid_output"], [{
            "severity": "error",
            "code": "DOC_LINT_OUTPUT_INVALID",
            "message": "markdownlint output must be a JSON list",
            "path": None,
            "line": None,
        }]

    out_findings: List[Dict[str, Any]] = []
    for entry in data:
        if not isinstance(entry, dict):
            return "error", ["invalid_output"], [{
                "severity": "error",
                "code": "DOC_LINT_OUTPUT_INVALID",
                "message": "markdownlint finding item must be an object",
                "path": None,
                "line": None,
            }]
        fn = entry.get("fileName")
        ln = entry.get("lineNumber")
        rnames = entry.get("ruleNames")
        rdesc = entry.get("ruleDescription")
        if (
            not isinstance(fn, str) or not fn
            or (ln is not None and not _is_strict_pos_int(ln))
            or not isinstance(rnames, list) or not rnames or not all(isinstance(x, str) and x for x in rnames)
            or not isinstance(rdesc, str) or not rdesc
        ):
            return "error", ["invalid_output"], [{
                "severity": "error",
                "code": "DOC_LINT_OUTPUT_INVALID",
                "message": "markdownlint finding failed schema validation",
                "path": None,
                "line": None,
            }]
        out_findings.append({
            "severity": "error",
            "code": "DOC_LINT_MD_FINDING",
            "message": f"{'/'.join(rnames)}: {rdesc}",
            "path": fn,
            "line": ln,
        })

    if rc == 0 and len(out_findings) == 0:
        return "pass", [], []
    if rc == 1 and len(out_findings) >= 1:
        return "fail", ["invalid_output"], out_findings
    return "error", ["invalid_output"], [{
        "severity": "error",
        "code": "DOC_LINT_OUTPUT_INVALID",
        "message": f"markdownlint exit code {rc} inconsistent with {len(out_findings)} finding(s)",
        "path": None,
        "line": None,
    }]


def _run_external_lint_runner(
    md_files: List[str],
    policy: Mapping[str, Any],
    runner_fn: Callable[..., Tuple[int, str, str]],
) -> Tuple[str, List[str], List[Dict[str, Any]]]:
    runner_path = pathlib.Path(str(policy["lint_runner_path"]))
    expected_sha = policy.get("lint_runner_sha256")
    if not runner_path.is_file():
        return "error", ["tool_missing_restore"], [{
            "severity": "error",
            "code": "DOC_LINT_TOOL_MISSING",
            "message": f"lint_runner_path missing: {runner_path}",
            "path": None,
            "line": None,
        }]
    actual_sha = f"sha256:{hashlib.sha256(runner_path.read_bytes()).hexdigest()}"
    if not expected_sha or actual_sha != expected_sha:
        return "error", ["invalid_output"], [{
            "severity": "error",
            "code": "DOC_LINT_OUTPUT_INVALID",
            "message": f"lint_runner_path SHA-256 mismatch: expected {expected_sha}, got {actual_sha}",
            "path": None,
            "line": None,
        }]

    cmd = [sys.executable, str(runner_path), *md_files]
    try:
        rc, stdout, _stderr = runner_fn(
            backend="lint_runner",
            cmd=cmd,
            files=list(md_files),
            timeout=int(policy.get("timeout_sec", 60)),
        )
    except (subprocess.TimeoutExpired, TimeoutError):
        return "error", ["timeout"], [{
            "severity": "error",
            "code": "DOC_LINT_TIMEOUT",
            "message": "lint_runner timed out",
            "path": None,
            "line": None,
        }]
    except FileNotFoundError:
        return "error", ["tool_missing_restore"], [{
            "severity": "error",
            "code": "DOC_LINT_TOOL_MISSING",
            "message": "lint_runner executable or script not found",
            "path": None,
            "line": None,
        }]

    if rc < 0:
        return "error", ["process_crash"], [{
            "severity": "error",
            "code": "DOC_LINT_TOOL_CRASHED",
            "message": f"lint_runner crashed with signal {-rc}",
            "path": None,
            "line": None,
        }]
    if rc >= 3:
        return "error", ["env_error"], [{
            "severity": "error",
            "code": "DOC_LINT_TOOL_ERROR",
            "message": f"lint_runner exited with error code {rc}",
            "path": None,
            "line": None,
        }]

    try:
        data = _loads_json_strict(stdout)
    except Exception as exc:
        return "error", ["invalid_output"], [{
            "severity": "error",
            "code": "DOC_LINT_OUTPUT_INVALID",
            "message": f"Invalid lint_runner JSON output: {exc}",
            "path": None,
            "line": None,
        }]

    if not isinstance(data, dict) or set(data.keys()) != {"status", "findings"}:
        return "error", ["invalid_output"], [{
            "severity": "error",
            "code": "DOC_LINT_OUTPUT_INVALID",
            "message": "lint_runner output must be a JSON object with exactly keys 'status' and 'findings'",
            "path": None,
            "line": None,
        }]
    st = data.get("status")
    flist = data.get("findings")
    if st not in {"pass", "fail", "error"} or not isinstance(flist, list):
        return "error", ["invalid_output"], [{
            "severity": "error",
            "code": "DOC_LINT_OUTPUT_INVALID",
            "message": "lint_runner output has invalid 'status' or 'findings' type",
            "path": None,
            "line": None,
        }]
    for item in flist:
        if not _is_valid_finding(item):
            return "error", ["invalid_output"], [{
                "severity": "error",
                "code": "DOC_LINT_OUTPUT_INVALID",
                "message": "lint_runner finding failed check.schema.json validation",
                "path": None,
                "line": None,
            }]

    norm_findings = [
        {
            "severity": f["severity"],
            "code": f["code"],
            "message": f["message"],
            "path": f.get("path"),
            "line": f.get("line"),
        }
        for f in flist
    ]
    err_cnt = sum(1 for f in norm_findings if f["severity"] == "error")
    if rc == 0 and st == "pass" and err_cnt == 0:
        return "pass", [], norm_findings
    if rc == 1 and st == "fail" and err_cnt >= 1:
        return "fail", ["invalid_output"], norm_findings
    if rc == 2 and st == "error":
        err_findings = [f for f in norm_findings if f["severity"] == "error"]
        if not err_findings:
            err_findings = [{
                "severity": "error",
                "code": "DOC_LINT_TOOL_ERROR",
                "message": "lint_runner returned status='error' with no error findings",
                "path": None,
                "line": None,
            }]
        return "error", ["env_error"], err_findings
    return "error", ["invalid_output"], [{
        "severity": "error",
        "code": "DOC_LINT_OUTPUT_INVALID",
        "message": f"lint_runner rc={rc} inconsistent with status={st!r} and errors={err_cnt}",
        "path": None,
        "line": None,
    }]


def _run_external_shellcheck(
    sh_files: List[str],
    policy: Mapping[str, Any],
    runner_fn: Callable[..., Tuple[int, str, str]],
) -> Tuple[str, List[str], List[Dict[str, Any]]]:
    cmd = ["shellcheck", "-f", "json1", *sh_files]
    try:
        rc, stdout, _stderr = runner_fn(
            backend="shellcheck",
            cmd=cmd,
            files=list(sh_files),
            timeout=int(policy.get("timeout_sec", 60)),
        )
    except (subprocess.TimeoutExpired, TimeoutError):
        return "error", ["timeout"], [{
            "severity": "error",
            "code": "DOC_LINT_TIMEOUT",
            "message": "shellcheck timed out",
            "path": None,
            "line": None,
        }]
    except FileNotFoundError:
        return "error", ["tool_missing_restore"], [{
            "severity": "error",
            "code": "DOC_LINT_TOOL_MISSING",
            "message": "shellcheck binary not found",
            "path": None,
            "line": None,
        }]

    if rc < 0:
        return "error", ["process_crash"], [{
            "severity": "error",
            "code": "DOC_LINT_TOOL_CRASHED",
            "message": f"shellcheck crashed with signal {-rc}",
            "path": None,
            "line": None,
        }]
    if rc >= 2:
        return "error", ["env_error"], [{
            "severity": "error",
            "code": "DOC_LINT_TOOL_ERROR",
            "message": f"shellcheck exited with error code {rc}",
            "path": None,
            "line": None,
        }]

    try:
        data = _loads_json_strict(stdout)
    except Exception as exc:
        return "error", ["invalid_output"], [{
            "severity": "error",
            "code": "DOC_LINT_OUTPUT_INVALID",
            "message": f"Invalid shellcheck JSON output: {exc}",
            "path": None,
            "line": None,
        }]

    if not isinstance(data, dict) or not isinstance(data.get("comments"), list):
        return "error", ["invalid_output"], [{
            "severity": "error",
            "code": "DOC_LINT_OUTPUT_INVALID",
            "message": "shellcheck output must be an object containing a 'comments' list",
            "path": None,
            "line": None,
        }]

    out_findings: List[Dict[str, Any]] = []
    for c in data["comments"]:
        if not isinstance(c, dict):
            return "error", ["invalid_output"], [{
                "severity": "error",
                "code": "DOC_LINT_OUTPUT_INVALID",
                "message": "shellcheck comment item must be an object",
                "path": None,
                "line": None,
            }]
        cfile = c.get("file")
        cline = c.get("line")
        clevel = c.get("level")
        ccode = c.get("code")
        cmsg = c.get("message")
        if (
            not isinstance(cfile, str)
            or not _is_strict_pos_int(cline)
            or clevel not in {"error", "warning", "info", "style"}
            or not _is_strict_int(ccode)
            or not isinstance(cmsg, str)
        ):
            return "error", ["invalid_output"], [{
                "severity": "error",
                "code": "DOC_LINT_OUTPUT_INVALID",
                "message": "shellcheck comment failed schema validation",
                "path": None,
                "line": None,
            }]
        sev = "error" if clevel in {"error", "warning"} else "warning"
        out_findings.append({
            "severity": sev,
            "code": "DOC_LINT_SH_FINDING",
            "message": f"SC{ccode}: {cmsg}",
            "path": cfile,
            "line": cline,
        })

    if rc == 0 and len(out_findings) == 0:
        return "pass", [], []
    if rc == 1 and len(out_findings) >= 1:
        err_cnt = sum(1 for f in out_findings if f["severity"] == "error")
        if err_cnt >= 1:
            return "fail", ["invalid_output"], out_findings
        return "pass", [], out_findings
    return "error", ["invalid_output"], [{
        "severity": "error",
        "code": "DOC_LINT_OUTPUT_INVALID",
        "message": f"shellcheck exit code {rc} inconsistent with {len(out_findings)} comment(s)",
        "path": None,
        "line": None,
    }]


def sanitize_findings_and_finalize(
    raw_findings: Sequence[Any],
    *,
    base_status: str,
    failure_classes: Sequence[str],
    checked_files: int,
    duration_ms: int,
) -> Tuple[int, Dict[str, Any]]:
    """Validate all findings against check.schema.json L52-L65, upgrading to error(2) on any invalid entry."""
    sanitized: List[Dict[str, Any]] = []
    status = base_status
    fclasses = list(failure_classes)

    for item in raw_findings:
        if _is_valid_finding(item):
            sanitized.append({
                "severity": item["severity"],
                "code": item["code"],
                "message": item["message"],
                "path": item.get("path"),
                "line": item.get("line"),
            })
        else:
            sanitized.append({
                "severity": "error",
                "code": "DOC_LINT_OUTPUT_INVALID",
                "message": "Malformed finding entry replaced during sanitization",
                "path": None,
                "line": None,
            })
            status = "error"
            fclasses.append("invalid_output")

    errors = sum(1 for f in sanitized if f["severity"] == "error")
    warnings = sum(1 for f in sanitized if f["severity"] == "warning")

    if status != "error" and errors > 0:
        status = "fail"
        if not fclasses:
            fclasses.append("invalid_output")

    if status == "error":
        rc = 2
        fcls: Optional[str] = _pick_failure_class(fclasses, fallback="env_error")
    elif status == "fail":
        rc = 1
        fcls = _pick_failure_class(fclasses, fallback="invalid_output")
    else:
        rc = 0
        fcls = None

    report = {
        "status": status,
        "failure_classification": fcls,
        "metrics": {
            "duration_ms": max(0, int(duration_ms)),
            "checked_files": max(0, int(checked_files)),
            "errors": errors,
            "warnings": warnings,
        },
        "findings": sanitized,
    }
    return rc, report


def run_doc_lint_engine(
    *,
    policy: Dict[str, Any],
    root_kind: str,
    adapter: Dict[str, Any],
    effective_harness_rel: str,
    target_root: Optional[pathlib.Path] = None,
    file_rels: Optional[Sequence[str]] = None,
    blobs: Optional[Mapping[str, bytes]] = None,
    runner_fn: Optional[Callable[..., Tuple[int, str, str]]] = None,
) -> Tuple[int, Dict[str, Any]]:
    """Run pure-Python document hygiene and external lint normalization, returning (rc, report)."""
    t0 = time.monotonic()
    if file_rels is not None and blobs is not None:
        raise ValueError("file_rels and blobs cannot both be specified")
    if file_rels is not None and target_root is None:
        raise ValueError("target_root is required when file_rels is specified")

    # Validate effective_harness_rel consistency
    al.resolve_effective_harness_rel(
        root_kind=root_kind,
        adapter=adapter,
        actual_harness_rel=effective_harness_rel if root_kind == "product" else None,
    )

    findings: List[Dict[str, Any]] = []
    fclasses: List[str] = []
    status_rank = 0  # 0=pass, 1=fail, 2=error

    def _upgrade(st: str, cls_list: Sequence[str]) -> None:
        nonlocal status_rank
        rank = {"pass": 0, "fail": 1, "error": 2}[st]
        if rank > status_rank:
            status_rank = rank
        fclasses.extend(cls_list)

    loaded_items: List[Tuple[str, bytes]] = []
    checked_count = 0

    if blobs is not None:
        for rel in sorted(blobs.keys()):
            rel_norm = posixpath.normpath(str(rel).replace("\\", "/"))
            while rel_norm.startswith("./"):
                rel_norm = rel_norm[2:]
            raw = bytes(blobs[rel])
            loaded_items.append((rel_norm, raw))
            checked_count += 1
    elif file_rels is not None:
        assert target_root is not None
        anchor = pathlib.Path(os.path.realpath(target_root))
        for raw_rel in file_rels:
            rel_str = str(raw_rel).replace("\\", "/")
            if rel_str.startswith("/") or ".." in rel_str.split("/"):
                findings.append({
                    "severity": "error",
                    "code": "DOC_LINT_NON_REGULAR_FILE",
                    "message": f"Unsafe relative file path: {raw_rel}",
                    "path": rel_str,
                    "line": None,
                })
                _upgrade("error", ["env_error"])
                continue
            rel_norm = posixpath.normpath(rel_str)
            while rel_norm.startswith("./"):
                rel_norm = rel_norm[2:]
            try:
                raw_bytes = read_regular_file_bytes_nonblocking(anchor / rel_norm, anchor_root=anchor)
            except NonRegularFileError as exc:
                findings.append({
                    "severity": "error",
                    "code": "DOC_LINT_NON_REGULAR_FILE",
                    "message": str(exc),
                    "path": rel_norm,
                    "line": None,
                })
                _upgrade("error", ["env_error"])
                continue
            except (FileNotFoundError, OSError) as exc:
                findings.append({
                    "severity": "error",
                    "code": "DOC_LINT_READ_ERROR",
                    "message": str(exc),
                    "path": rel_norm,
                    "line": None,
                })
                _upgrade("error", ["env_error"])
                continue
            loaded_items.append((rel_norm, raw_bytes))
            checked_count += 1

    md_targets: List[str] = []
    sh_targets: List[str] = []
    doc_rules_enabled = bool(policy.get("doc_rules_enabled", True))

    for rel_norm, raw_bytes in loaded_items:
        lower = rel_norm.lower()
        if lower.endswith(".md"):
            md_targets.append(rel_norm)
            if doc_rules_enabled:
                cls_info = al.normalize_doc_policy_target(
                    rel_norm,
                    root_kind=root_kind,
                    adapter=adapter,
                    effective_harness_rel=effective_harness_rel,
                )
                md_findings = _check_markdown_hygiene(
                    rel_norm,
                    raw_bytes,
                    policy_rel=cls_info["policy_rel"],
                    task_ref_check_applicable=cls_info["task_ref_check_applicable"],
                )
                findings.extend(md_findings)
                if any(f["severity"] == "error" for f in md_findings):
                    _upgrade("fail", ["invalid_output"])
        elif lower.endswith(".sh"):
            sh_targets.append(rel_norm)
            if doc_rules_enabled:
                try:
                    raw_bytes.decode("utf-8")
                except UnicodeDecodeError as exc:
                    findings.append({
                        "severity": "error",
                        "code": "DOC_LINT_INVALID_UTF8",
                        "message": f"Invalid UTF-8 encoding: {exc}",
                        "path": rel_norm,
                        "line": None,
                    })
                    _upgrade("fail", ["invalid_output"])

    ext_mode = str(policy.get("external_lint") or "off")
    if ext_mode == "required":
        if runner_fn is None:
            # Phase 1 fail-closed block without launching any external binary (even on 0 files)
            findings.append({
                "severity": "error",
                "code": "DOC_LINT_EXTERNAL_UNREGISTERED",
                "message": "external_lint='required' is blocked in Phase 1 until external lint tools are registered",
                "path": None,
                "line": None,
            })
            _upgrade("error", ["new_tool_required"])
        else:
            if md_targets:
                if policy.get("lint_runner_path"):
                    st_md, cls_md, f_md = _run_external_lint_runner(md_targets, policy, runner_fn)
                else:
                    st_md, cls_md, f_md = _run_external_markdownlint(md_targets, policy, runner_fn)
                findings.extend(f_md)
                _upgrade(st_md, cls_md)
            if sh_targets:
                st_sh, cls_sh, f_sh = _run_external_shellcheck(sh_targets, policy, runner_fn)
                findings.extend(f_sh)
                _upgrade(st_sh, cls_sh)

    base_status = {0: "pass", 1: "fail", 2: "error"}[status_rank]
    dur_ms = max(0, int((time.monotonic() - t0) * 1000))
    return sanitize_findings_and_finalize(
        findings,
        base_status=base_status,
        failure_classes=fclasses,
        checked_files=checked_count,
        duration_ms=dur_ms,
    )


class _CliArgumentError(Exception):
    """Raised by _JsonErrorArgumentParser instead of exiting directly."""


class _JsonErrorArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise _CliArgumentError(message)


def _emit_cli_error(code: str, message: str) -> int:
    report = {
        "status": "error",
        "failure_classification": "env_error",
        "metrics": {"duration_ms": 0, "checked_files": 0, "errors": 1, "warnings": 0},
        "findings": [{
            "severity": "error",
            "code": code,
            "message": message,
            "path": None,
            "line": None,
        }],
    }
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 2


def _resolve_cli_root_kind(
    requested: str,
    *,
    target_root_res: pathlib.Path,
    harness_root_res: pathlib.Path,
) -> Tuple[str, Optional[str]]:
    if requested == "auto":
        if harness_root_res == target_root_res:
            return "harness", None
        try:
            rel = harness_root_res.relative_to(target_root_res).as_posix()
            return "product", rel
        except ValueError as exc:
            raise ValueError(
                f"Cannot auto-detect root_kind: harness_root {harness_root_res} is not inside target_root {target_root_res}"
            ) from exc
    if requested == "harness":
        return "harness", None
    if requested == "product":
        try:
            rel = harness_root_res.relative_to(target_root_res).as_posix()
        except ValueError:
            rel = None
        return "product", rel
    raise ValueError(f"Unsupported --root-kind: {requested!r}")


def _resolve_cli_file_arg(raw_arg: str, *, cwd_res: pathlib.Path, target_root_res: pathlib.Path) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    p = pathlib.Path(raw_arg)
    if ".." in p.parts:
        return None, {
            "severity": "error",
            "code": "DOC_LINT_NON_REGULAR_FILE",
            "message": f"Target file path traversal forbidden: {raw_arg}",
            "path": raw_arg,
            "line": None,
        }
    cand = (cwd_res / p) if not p.is_absolute() else p
    try:
        rel_p = cand.relative_to(target_root_res)
        return rel_p.as_posix(), None
    except ValueError:
        return None, {
            "severity": "error",
            "code": "DOC_LINT_NON_REGULAR_FILE",
            "message": f"Target file is outside target_root: {raw_arg}",
            "path": raw_arg,
            "line": None,
        }


def main(argv: Optional[List[str]] = None) -> int:
    parser = _JsonErrorArgumentParser(description="Generic Document Hygiene & External Lint Checker")
    parser.add_argument("--files", nargs="+", required=True, help="Target file paths (1 or more)")
    parser.add_argument("--target-root", default=None, help="Target workspace/repository root (default: CWD)")
    parser.add_argument("--harness-root", default=str(REPO_ROOT_DEFAULT), help="Harness root directory")
    parser.add_argument("--adapter", default=None, help="Explicit adapter ID")
    parser.add_argument("--root-kind", choices=("auto", "harness", "product"), default="auto")
    parser.add_argument("--external-lint", choices=("off", "required"), default=None)

    try:
        args = parser.parse_args(argv)
    except _CliArgumentError as exc:
        return _emit_cli_error("DOC_LINT_CLI_ERROR", str(exc))

    cwd_res = pathlib.Path(os.path.realpath(pathlib.Path.cwd()))
    target_root_res = pathlib.Path(os.path.realpath(args.target_root)) if args.target_root else cwd_res
    harness_root_res = pathlib.Path(os.path.realpath(args.harness_root))

    try:
        cli_overrides = {"external_lint": args.external_lint} if args.external_lint is not None else None
        adapter = al.load_adapter(harness_root_res, adapter_id=args.adapter)
        policy = al.resolve_doc_lint_policy(
            harness_root_res,
            adapter_id=args.adapter,
            cli_overrides=cli_overrides,
        )
        root_kind, actual_hrel = _resolve_cli_root_kind(
            args.root_kind,
            target_root_res=target_root_res,
            harness_root_res=harness_root_res,
        )
        effective_hrel = al.resolve_effective_harness_rel(
            root_kind=root_kind,
            adapter=adapter,
            actual_harness_rel=actual_hrel,
        )
    except (ValueError, FileNotFoundError, OSError) as exc:
        return _emit_cli_error("DOC_LINT_POLICY_INVALID", str(exc))

    rel_files: List[str] = []
    pre_findings: List[Dict[str, Any]] = []
    for raw_f in args.files:
        rel, err_f = _resolve_cli_file_arg(raw_f, cwd_res=cwd_res, target_root_res=target_root_res)
        if err_f is not None:
            pre_findings.append(err_f)
        elif rel is not None:
            rel_files.append(rel)

    rc, report = run_doc_lint_engine(
        policy=policy,
        root_kind=root_kind,
        adapter=adapter,
        effective_harness_rel=effective_hrel,
        target_root=target_root_res,
        file_rels=rel_files,
    )
    if pre_findings:
        combined = pre_findings + list(report["findings"])
        fcls = ["env_error"]
        if report.get("failure_classification"):
            fcls.append(str(report["failure_classification"]))
        rc, report = sanitize_findings_and_finalize(
            combined,
            base_status="error",
            failure_classes=fcls,
            checked_files=report["metrics"]["checked_files"],
            duration_ms=report["metrics"]["duration_ms"],
        )

    print(json.dumps(report, indent=2, ensure_ascii=False))
    return rc


if __name__ == "__main__":
    sys.exit(main())
