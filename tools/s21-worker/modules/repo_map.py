#!/usr/bin/env python3
"""modules/repo_map.py — repo-map 컨텍스트 슬라이싱 (표준 라이브러리만).

`mini_coder` 1단계 MVP 자기개선 스킬: 파일 전체를 프롬프트에 넣는 대신
- 클래스/함수 **시그니처 목차(outline)** (파일당 최대 40줄 기본)
- 수정 대상(지시문의 파일명·함수명 매칭) 주변 **±30줄 슬라이스**
만 골라 LLM 입력 토큰을 줄인다.

안전 폴백:
- Python 파일은 `ast.parse` 로 정확히 추출한다.
- `ast.parse` 가 실패하면(수정 중 문법이 깨진 상태 포함) 정규식
  `def / class`(및 Kotlin/JS 헤더) 추출로 안전하게 목차를 만든다.
- 비-Python 파일도 같은 정규식 추출기를 쓴다(없으면 목차 생략).
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

DEFAULT_SLICE_RADIUS = 30
DEFAULT_OUTLINE_MAX_LINES = 40
MAX_OUTLINE_LINE_CHARS = 120
MAX_SYMBOLS = 300
MAX_LINE_HITS = 6
MAX_FOCUS_TERMS = 32
# ctx 슬라이스에서 파일 전체를 그대로 보여줄 최대 줄 수(±radius+1, 최대 61줄)
SMALL_FILE_MAX_LINES = 2 * DEFAULT_SLICE_RADIUS + 1

_FOCUS_TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_.\-/]{2,}")
_RE_FALLBACK = re.compile(
    r"^(?P<indent>[ \t]*)"
    r"(?:(?:async[ \t]+)?def|class|fun|function|object|interface)"
    r"[ \t]+(?P<name>[A-Za-z_][A-Za-z0-9_]*)"
)


@dataclass(frozen=True)
class Symbol:
    kind: str          # "class" | "def"
    name: str
    qualname: str
    start: int         # 1-based 시작 줄
    end: int           # 1-based 끝 줄 (포함)
    signature: str
    depth: int = 0


def _clip(value: Any, limit: int = MAX_OUTLINE_LINE_CHARS) -> str:
    text = re.sub(r"\s+", " ", str(value if value is not None else "")).strip()
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"


def _safe_lineno(node: Any, attr: str = "lineno", default: int = 1) -> int:
    value = getattr(node, attr, None)
    if isinstance(value, int) and value > 0:
        return value
    return default


# ---------------------------------------------------------------------------
# 심볼 추출 (ast 우선 → 실패 시 정규식 폴백)
# ---------------------------------------------------------------------------

def _func_signature(node: Any) -> str:
    name = getattr(node, "name", "?")
    try:
        args = ast.unparse(node.args)
    except Exception:
        args = "..."
    prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
    head = f"{prefix} {name}({args})"
    returns = getattr(node, "returns", None)
    if returns is not None:
        try:
            head += f" -> {ast.unparse(returns)}"
        except Exception:
            pass
    return _clip(head + ":")


def _class_signature(node: Any) -> str:
    name = getattr(node, "name", "?")
    bases: List[str] = []
    for base in getattr(node, "bases", None) or []:
        try:
            bases.append(ast.unparse(base))
        except Exception:
            bases.append("?")
    head = f"class {name}" + (f"({', '.join(bases)})" if bases else "") + ":"
    return _clip(head)


def _walk_ast_symbols(node: Any, prefix: str, out: List[Symbol], depth: int, limit: int) -> None:
    for child in getattr(node, "body", None) or []:
        if len(out) >= limit:
            return
        if isinstance(child, ast.ClassDef):
            qual = f"{prefix}.{child.name}" if prefix else child.name
            start = _safe_lineno(child)
            end = _safe_lineno(child, "end_lineno", start)
            out.append(Symbol("class", child.name, qual, start, max(start, end),
                              _class_signature(child), depth))
            _walk_ast_symbols(child, qual, out, depth + 1, limit)
        elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
            qual = f"{prefix}.{child.name}" if prefix else child.name
            start = _safe_lineno(child)
            end = _safe_lineno(child, "end_lineno", start)
            out.append(Symbol("def", child.name, qual, start, max(start, end),
                              _func_signature(child), depth))
            _walk_ast_symbols(child, qual, out, depth + 1, limit)


def _extract_symbols_ast(source: str, limit: int) -> List[Symbol]:
    tree = ast.parse(source)
    out: List[Symbol] = []
    _walk_ast_symbols(tree, "", out, 0, limit)
    return out


def _leading_indent(line: str) -> int:
    stripped = line.lstrip(" \t")
    if not stripped:
        return -1
    prefix = line[: len(line) - len(stripped)]
    return len(prefix.expandtabs(4))


def _extract_symbols_regex(source: str, limit: int) -> List[Symbol]:
    """ast.parse 실패(수정 중 문법 깨짐) 시 안전 폴백 — 정규식 def/class 헤더 추출."""
    lines = source.splitlines()
    total = len(lines)
    indents = [_leading_indent(line) for line in lines]
    out: List[Symbol] = []
    stack: List[Tuple[int, str]] = []
    for idx, line in enumerate(lines, 0):
        if len(out) >= limit:
            break
        match = _RE_FALLBACK.match(line)
        if not match:
            continue
        indent = indents[idx] if indents[idx] >= 0 else 0
        name = match.group("name")
        header = line.strip()
        kind = "class" if re.search(r"\b(class|object|interface)\b", header.split(name)[0] + " ") else "def"
        # 끝 줄: 다음에 나오는 같은/더 얕은 들여쓰기의 비어있지 않은 줄 직전
        end = total
        for j in range(idx + 1, total):
            if indents[j] >= 0 and indents[j] <= indent:
                end = j
                break
        while end > idx + 1 and not lines[end - 1].strip():
            end -= 1
        while stack and stack[-1][0] >= indent:
            stack.pop()
        qual = ".".join([s[1] for s in stack] + [name])
        depth = len(stack)
        stack.append((indent, name))
        out.append(Symbol(kind, name, qual, idx + 1, max(idx + 1, end),
                          _clip(header), depth))
    return out


def extract_symbols(source: Any, *, max_symbols: int = MAX_SYMBOLS) -> List[Symbol]:
    """클래스/함수 시그니처 목록. ast.parse 실패 시 정규식 폴백."""
    text = "" if source is None else str(source)
    if not text.strip():
        return []
    limit = max(1, int(max_symbols))
    try:
        return _extract_symbols_ast(text, limit)
    except (SyntaxError, ValueError, TypeError, RecursionError, MemoryError):
        try:
            return _extract_symbols_regex(text, limit)
        except Exception:
            return []


def symbol_matches(symbol: Symbol, terms: Sequence[str]) -> bool:
    """심볼 이름/한정 이름이 focus term 과 정확히 일치하는지."""
    names = {symbol.name.lower(), symbol.qualname.lower()}
    for term in terms or ():
        text = str(term or "").strip().lower()
        if text and text in names:
            return True
    return False


# ---------------------------------------------------------------------------
# 목차 · 대상 줄 범위 · 슬라이스
# ---------------------------------------------------------------------------

def render_outline_line(symbol: Symbol) -> str:
    indent = "  " * max(0, int(symbol.depth))
    return _clip(f"L{symbol.start}-{symbol.end} {indent}{symbol.signature}", MAX_OUTLINE_LINE_CHARS + 24)


def select_outline_symbols(symbols: Sequence[Symbol], focus_terms: Sequence[str] = (),
                           max_lines: int = DEFAULT_OUTLINE_MAX_LINES) -> List[Symbol]:
    max_lines = max(1, int(max_lines))
    items = list(symbols or ())
    if len(items) <= max_lines:
        return items
    matched = [s for s in items if symbol_matches(s, focus_terms)]
    rest = [s for s in items if s not in matched]
    chosen = matched[:max_lines]
    room = max_lines - len(chosen)
    if room > 0:
        chosen.extend(rest[:room])
    chosen.sort(key=lambda s: (s.start, s.end))
    return chosen


def extract_outline(source: Any, *, max_lines: int = DEFAULT_OUTLINE_MAX_LINES,
                    focus_terms: Sequence[str] = (),
                    symbols: Optional[Sequence[Symbol]] = None) -> List[str]:
    """파일 1개의 시그니처 목차(최대 max_lines 줄)."""
    syms = list(symbols) if symbols is not None else extract_symbols(source)
    max_lines = max(1, int(max_lines))
    chosen = select_outline_symbols(syms, focus_terms, max_lines=max_lines)
    omitted = len(syms) - len(chosen)
    if omitted > 0 and len(chosen) >= max_lines:
        # 생략 표시 자리를 만들 때는 focus 매칭 심볼을 우선 보존하고 비매칭 항목을 뺀다
        for idx in range(len(chosen) - 1, -1, -1):
            if not symbol_matches(chosen[idx], focus_terms):
                chosen.pop(idx)
                break
        else:
            chosen = chosen[:-1]
        omitted = len(syms) - len(chosen)
    out = [render_outline_line(s) for s in chosen]
    if omitted > 0 and len(out) < max_lines:
        out.append(f"… (+{omitted}개 심볼 생략)")
    return out[:max_lines]


def extract_focus_terms(text: Any, *, limit: int = MAX_FOCUS_TERMS) -> List[str]:
    """지시문·오류문에서 영문 키워드/파일명/함수명 토큰을 뽑는다 (정확 일치 태그용)."""
    tokens: List[str] = []
    for match in _FOCUS_TOKEN_RE.findall(str(text or "")):
        base = match.strip("./").lower()
        if not base:
            continue
        candidates = [base]
        leaf = base.rsplit("/", 1)[-1]
        if leaf != base:
            candidates.append(leaf)
        if "." in leaf:
            stem = leaf.rsplit(".", 1)[0]
            if len(stem) >= 3:
                candidates.append(stem)
        for cand in candidates:
            if len(cand) >= 3 and cand not in tokens:
                tokens.append(cand)
        if len(tokens) >= limit:
            break
    return tokens[:limit]


def _coerce_ranges(ranges: Optional[Iterable[Any]]) -> List[Tuple[int, int]]:
    out: List[Tuple[int, int]] = []
    for item in ranges or ():
        try:
            if isinstance(item, bool):
                continue
            if isinstance(item, int):
                out.append((item, item))
            elif isinstance(item, (tuple, list)) and len(item) == 2:
                start, end = int(item[0]), int(item[1])
                if end < start:
                    start, end = end, start
                out.append((start, end))
        except (TypeError, ValueError):
            continue
    return out


def merge_ranges(ranges: Optional[Iterable[Any]], radius: int, total_lines: int) -> List[Tuple[int, int]]:
    """줄 범위들에 ±radius 를 적용해 겹치는 구간을 합친다 (1..total_lines 로 클램프)."""
    total = int(total_lines)
    if total <= 0:
        return []
    radius = max(0, int(radius))
    expanded: List[Tuple[int, int]] = []
    for start, end in _coerce_ranges(ranges):
        start = max(1, min(start, total))
        end = max(1, min(end, total))
        expanded.append((max(1, start - radius), min(total, end + radius)))
    expanded.sort()
    merged: List[Tuple[int, int]] = []
    for start, end in expanded:
        if merged and start <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def find_focus_ranges(source: Any, focus_terms: Sequence[str], *,
                      symbols: Optional[Sequence[Symbol]] = None) -> List[Tuple[int, int]]:
    """focus term 과 일치하는 심볼 범위. 심볼 일치가 없으면 term 이 나오는 줄(최대 6)을 고른다."""
    text = "" if source is None else str(source)
    terms = [str(t or "").strip().lower() for t in (focus_terms or ()) if str(t or "").strip()]
    if not text or not terms:
        return []
    syms = list(symbols) if symbols is not None else extract_symbols(text)
    matched = [(s.start, s.end) for s in syms if symbol_matches(s, terms)]
    if matched:
        return matched
    lines = text.splitlines()
    hits: List[Tuple[int, int]] = []
    for idx, line in enumerate(lines, 1):
        lowered = line.lower()
        if any(term in lowered for term in terms):
            hits.append((idx, idx))
            if len(hits) >= MAX_LINE_HITS:
                break
    return hits


def _fit_lines_to_budget(lines: Sequence[str], budget: int, suffix: str = "…") -> str:
    if budget <= 0:
        return ""
    out: List[str] = []
    used = 0
    for line in lines:
        piece = line + "\n"
        if used + len(piece) + len(suffix) > budget:
            if not out:
                return piece[: max(0, budget - len(suffix))].rstrip() + suffix
            out.append(suffix)
            break
        out.append(line)
        used += len(piece)
    return "\n".join(out) + ("\n" if out else "")


def build_context_block(path: Any, source: Any, *, focus_terms: Sequence[str] = (),
                        line_ranges: Optional[Iterable[Any]] = None,
                        radius: int = DEFAULT_SLICE_RADIUS,
                        max_outline_lines: int = DEFAULT_OUTLINE_MAX_LINES,
                        max_chars: Optional[int] = None,
                        symbols: Optional[Sequence[Symbol]] = None) -> str:
    """파일 1개의 repo-map 컨텍스트 블록 — 시그니처 목차 + 대상 ±radius줄 슬라이스.

    `line_ranges` 가 없으면 `focus_terms` 로 심볼/줄을 찾아 슬라이스 대상을 정한다.
    대상이 없고 파일이 작으면(≤ 2*radius+1 줄) 파일 전체를 보여 준다.
    """
    rel = str(path or "").replace("\\", "/")
    text = "" if source is None else str(source)
    lines = text.splitlines()
    total = len(lines)
    radius = max(0, int(radius))
    max_outline_lines = max(1, int(max_outline_lines))
    header = f"### FILE: {rel} ({total} lines, repo-map)\n"
    if total == 0:
        return header

    syms = list(symbols) if symbols is not None else extract_symbols(text)
    raw_ranges = _coerce_ranges(line_ranges)
    if not raw_ranges and focus_terms:
        raw_ranges = find_focus_ranges(text, focus_terms, symbols=syms)

    small_limit = min(SMALL_FILE_MAX_LINES, max(1, 2 * radius + 1))
    whole = total <= small_limit
    if whole:
        raw_ranges = [(1, total)]
    blocks = merge_ranges(raw_ranges, 0 if whole else radius, total)

    if whole:
        body = "\n".join(lines) + "\n"
        if max_chars is not None and len(header) + len(body) > int(max_chars):
            allowance = max(0, int(max_chars) - len(header))
            body = _fit_lines_to_budget(lines, allowance)
        result = header + body
        return result[: max(0, int(max_chars))] if max_chars is not None else result

    outline_lines = extract_outline(text, max_lines=max_outline_lines,
                                    focus_terms=focus_terms, symbols=syms)
    outline_text = ("OUTLINE:\n" + "\n".join(outline_lines) + "\n") if outline_lines else ""

    def _render_slice(ranges: Sequence[Tuple[int, int]]) -> str:
        parts: List[str] = []
        for start, end in ranges:
            parts.append(f"--- lines {start}-{end} ---\n")
            parts.append("\n".join(lines[start - 1:end]) + "\n")
        return "".join(parts)

    slice_text = _render_slice(blocks)
    if max_chars is not None:
        max_chars = max(0, int(max_chars))
        if len(header) + len(outline_text) + len(slice_text) > max_chars:
            budget = max(0, max_chars - len(header))
            if outline_text and raw_ranges:
                # 슬라이스(수정 대상) 우선 — 목차는 45%까지만
                outline_budget = int(budget * 0.45)
                if len(outline_text) > outline_budget:
                    outline_body = _fit_lines_to_budget(
                        outline_lines, max(0, outline_budget - len("OUTLINE:\n")))
                    outline_text = ("OUTLINE:\n" + outline_body) if outline_body else ""
            elif outline_text and not raw_ranges:
                outline_body = _fit_lines_to_budget(
                    outline_lines, max(0, budget - len("OUTLINE:\n")))
                outline_text = ("OUTLINE:\n" + outline_body) if outline_body else ""
                slice_text = ""
            slice_budget = max(0, budget - len(outline_text))
            if slice_text and raw_ranges:
                # 예산에 맞게 ±radius 를 줄여가며 대상 중심을 보존한다
                best = _render_slice(merge_ranges(raw_ranges, 0, total))
                if len(best) > slice_budget:
                    slice_text = best
                else:
                    for r in range(radius, -1, -1):
                        candidate = _render_slice(merge_ranges(raw_ranges, r, total))
                        best = candidate
                        if len(candidate) <= slice_budget:
                            break
                    slice_text = best
                if len(slice_text) > slice_budget:
                    slice_text = ((slice_text[: max(0, slice_budget - 1)].rstrip() + "…")
                                  if slice_budget > 1 else "")
    result = header + outline_text + slice_text
    if max_chars is not None:
        result = result[: max(0, int(max_chars))]
    return result


def measure_reduction(original_source: Any, context_block: Any) -> Dict[str, Any]:
    """(참고용) 전체 원문 대비 repo-map 블록의 문자 수 절감률."""
    original = len(str(original_source or ""))
    context = len(str(context_block or ""))
    pct = round((1.0 - (context / original)) * 100.0, 1) if original > 0 else 0.0
    return {"original_chars": original, "context_chars": context, "reduction_pct": pct}
