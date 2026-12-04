"""The single-pass LaTeX-to-Unicode converter."""

from __future__ import annotations

import os
import re
import sys

from .environments import (
    _ANY_ENV_RE,
    _convert_arrays,
    _convert_cases,
    _convert_generic_environments,
    _convert_matrices,
)
from .symbols import (
    _ACCENT_MARK,
    _BINOM_CMDS,
    _BOXED,
    _DOT_SKIP,
    _DROP_GROUP,
    _FRAC_CMDS,
    _INFIX_CMDS,
    _NOT_MAP,
    _SPACE_NONE,
    _SUFFIX_MARK,
    _SYMBOLS,
    _WRAP_ALPHA,
    _WRAP_BOLD,
    _WRAP_PLAIN,
    SUBSCRIPT,
    SUPERSCRIPT,
    _apply_math_alphabet,
    _bold_math,
)
from .tex import _ROW_SEP_RE, _balanced_groups, _read_arg, _read_bracket, _read_groups, _read_one

# KaTeX-style ANSI accents for terminal rendering. Kept as SGR wrappers so
# ascii_fallback (which preserves ESC sequences) and plain-text tests (which
# strip them) both remain stable.
_BOLD = "\x1b[1m"
_DIM = "\x1b[2m"
_ITALIC = "\x1b[3m"
_RESET = "\x1b[22;23m"


def _style_enabled() -> bool:
    """Whether ANSI KaTeX styling should be emitted.

    Off by default for non-TTY/piped output to preserve existing plain Unicode
    behavior and test expectations; opt-in via VX_LATEX_STYLE=1.
    """
    env = os.environ.get("VX_LATEX_STYLE")
    if env is not None:
        return env.lower() not in {"0", "false", "no", "off"}
    if os.environ.get("NO_COLOR") or os.environ.get("TERM", "") == "dumb":
        return False
    try:
        return sys.stdout.isatty()
    except Exception:
        return False


def _style_frac(num: str, den: str) -> str:
    """Style an inline fraction with KaTeX-like emphasis on the vinculum."""
    if not _style_enabled():
        return f"{num}/{den}"
    return f"{num}{_DIM}/{_RESET}{den}"


def _style_sqrt(prefix: str, inner: str) -> str:
    """Style a radical: dim the root index/symbol, keep radicand readable."""
    if not _style_enabled():
        return f"{prefix}√({inner})"
    return f"{_DIM}{prefix}√{_RESET}({inner})"


def _style_sup(s: str) -> str:
    """Style a superscript that fell back to the ^(...) form."""
    if not _style_enabled():
        return f"^{s}"
    return f"{_DIM}^{_RESET}{s}"


# Unicode only provides modifier forms for a few Greek letters; the rest
# fall back to the ``^(...)`` wrapper in _to_super/_to_sub.
_SUPER_GREEK = str.maketrans("αβγδεθιφχ", "ᵅᵝᵞᵟᵋᶿᶥᵠᵡ")
_SUB_GREEK = str.maketrans("βγρχφ", "ᵦᵧᵨᵩᵪ")


def _to_super(s: str) -> str:
    if s and all(
        c in "0123456789+-=()nabcdefghijklmoprstuvwxyzABDEGHIJKLMNOPRTUVWαβγδεθιφχ" for c in s
    ):
        return s.translate(SUPERSCRIPT).translate(_SUPER_GREEK)
    if len(s) == 1:
        return _style_sup(s)
    return _style_sup("(" + s + ")")


def _to_sub(s: str) -> str:
    if s and all(c in "0123456789+-=()aehijklmnoprstuvxβγρχφ" for c in s):
        return s.translate(SUBSCRIPT).translate(_SUB_GREEK)
    if len(s) == 1:
        return "_" + s
    return "_(" + s + ")"


_ROOT_SUP = {
    "2": "²",
    "3": "³",
    "4": "⁴",
    "5": "⁵",
    "6": "⁶",
    "7": "⁷",
    "8": "⁸",
    "9": "⁹",
    "n": "ⁿ",
}


def _root_prefix(n: str) -> str:
    n = n.strip()
    if n in _ROOT_SUP:
        return _ROOT_SUP[n]
    # Multi-char roots superscript fully when possible (``10`` -> ``¹⁰``);
    # anything else keeps the ``^(...)`` form so it stays unambiguous.
    return _to_super(n) if n else ""


def _convert_choose(tex: str, cmd: str = r"\choose", out_fmt=None) -> str:
    """``{a \\choose b}`` / ``a \\choose b`` -> ``C(a, b)`` (or ``a/b`` for atop)."""
    fmt = out_fmt or (lambda f, s: f"C({f}, {s})")
    out = []
    i = 0
    while True:
        j = tex.find(cmd, i)
        if j < 0:
            out.append(tex[i:])
            break
        if j + len(cmd) < len(tex) and tex[j + len(cmd)].isalpha():
            # Command-name prefix (e.g. \over inside \overline); keep searching.
            k2 = j + 1
            while True:
                j = tex.find(cmd, k2)
                if j < 0:
                    out.append(tex[i:])
                    return "".join(out)
                if j + len(cmd) >= len(tex) or not tex[j + len(cmd)].isalpha():
                    break
                k2 = j + 1
        # Backtrack over the first operand: a braced group or a single token.
        k = j - 1
        while k >= 0 and tex[k] in " \t":
            k -= 1
        if k < 0:
            end = j + len(cmd)
            out.append(tex[i:end])
            i = end
            continue
        first = None
        if tex[k] == "}":
            # find matching open brace
            depth = 0
            m = k
            while m >= 0:
                if tex[m] == "}":
                    depth += 1
                elif tex[m] == "{":
                    depth -= 1
                    if depth == 0:
                        first = tex[m + 1 : k]
                        lead_end = m
                        break
                m -= 1
            if first is None:
                end = j + len(cmd)
                out.append(tex[i:end])
                i = end
                continue
        else:
            m = k
            while m >= 0 and tex[m] not in " \t{}":
                m -= 1
            first = tex[m + 1 : k + 1]
            lead_end = m + 1
        arg2 = _read_arg(tex, j + len(cmd))
        if arg2 is None:
            end = j + len(cmd)
            out.append(tex[i:end])
            i = end
            continue
        out.append(tex[i:lead_end])
        out.append(fmt(first.strip(), arg2[0].strip()))
        i = arg2[1]
    return "".join(out)


def _frac_str(a: str, b: str) -> str:
    a, b = a.strip(), b.strip()
    if not a:
        a = " "
    if not b:
        b = " "
    inner_needs_parens = any(c in a + b for c in "+-*/·×= ")
    if inner_needs_parens:
        return _style_frac(f"({a})", f"({b})")
    return _style_frac(a, b)


def _convert_math_impl(tex: str) -> str:
    if "\\" not in tex and not any(c in tex for c in "^_{&}"):
        return re.sub(r"[ \t]+", " ", tex).strip()
    s = _convert_arrays(_convert_cases(_convert_matrices(tex)))
    s = _convert_generic_environments(s)
    s = _ANY_ENV_RE.sub("", s)
    out = []
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if ch == "\\":
            if i + 1 >= n:
                out.append("\\")
                break
            nxt = s[i + 1]
            if nxt == "\\":
                out.append("; ")
                i += 2
                continue
            if nxt.isalpha():
                j = i + 1
                while j < n and s[j].isalpha():
                    j += 1
                name = s[i + 1 : j]
                i = j
                if name in _INFIX_CMDS:
                    out.append("\\" + name)
                    continue
                if name in _WRAP_PLAIN or name in _WRAP_BOLD or name in _WRAP_ALPHA:
                    r = _read_groups(s, i, 1)
                    if r is not None:
                        inner = _convert_math_impl(r[0][0])
                        if name in _WRAP_BOLD:
                            inner = _bold_math(inner)
                        elif name in _WRAP_ALPHA:
                            inner = _apply_math_alphabet(name, inner)
                        out.append(inner)
                        i = r[1]
                        continue
                elif name in _FRAC_CMDS or name in _BINOM_CMDS:
                    r = _read_groups(s, i, 2)
                    if r is None:
                        # TeX allows unbraced single-token args: ``\frac12``.
                        first = _read_one(s, i)
                        second = _read_one(s, first[1]) if first is not None else None
                        if first is not None and second is not None:
                            r = ([first[0], second[0]], second[1])
                    if r is not None:
                        a0 = _convert_math_impl(r[0][0])
                        a1 = _convert_math_impl(r[0][1])
                        if name in _BINOM_CMDS:
                            out.append(f"C({a0}, {a1})")
                        else:
                            out.append(_frac_str(a0, a1))
                        i = r[1]
                        continue
                elif name == "genfrac":
                    args = []
                    j = i
                    while len(args) < 6:
                        while j < n and s[j] in " \t\n":
                            j += 1
                        if j >= n or s[j] != "{":
                            break
                        grp = _balanced_groups(s, j)
                        if grp is None:
                            break
                        args.append(grp[0])
                        j = grp[1]
                    if len(args) >= 5:
                        if len(args) >= 6:
                            num, den = args[4], args[5]
                            ld, rd = args[0], args[1]
                        else:
                            num, den = args[3], args[4]
                            ld = rd = ""
                        frac = _frac_str(_convert_math_impl(num), _convert_math_impl(den))
                        if ld or rd:
                            frac = _convert_math_impl(ld) + frac + _convert_math_impl(rd)
                        out.append(frac)
                        i = j
                        continue
                elif name == "sqrt":
                    k = i
                    while k < n and s[k] in " \t\n":
                        k += 1
                    root = None
                    if k < n and s[k] == "[":
                        br = _read_bracket(s, k)
                        if br is not None:
                            root = br[0]
                            k = br[1]
                            while k < n and s[k] in " \t\n":
                                k += 1
                    if k < n and s[k] == "{":
                        grp = _balanced_groups(s, k)
                        if grp is not None:
                            inner = _convert_math_impl(grp[0])
                            # Convert the root too: ``\sqrt[\frac{1}{2}]{x}``
                            # must not leak raw TeX into the prefix.
                            prefix = (
                                _root_prefix(_convert_math_impl(root)) if root is not None else ""
                            )
                            out.append(_style_sqrt(prefix, inner))
                            i = grp[1]
                            continue
                elif name == "not":
                    k = i
                    while k < n and s[k] in " \t\n":
                        k += 1
                    if k < n and s[k] == "\\" and k + 1 < n and s[k + 1].isalpha():
                        m = k + 1
                        while m < n and s[m].isalpha():
                            m += 1
                        nm = s[k + 1 : m]
                        mapped = _SYMBOLS.get("\\" + nm, nm)
                        out.append(_NOT_MAP.get(mapped, "not " + mapped))
                        i = m
                        continue
                    if k < n and s[k] == "{":
                        grp = _balanced_groups(s, k)
                        if grp is not None:
                            inner = _convert_math_impl(grp[0]).strip()
                            out.append(_NOT_MAP.get(inner, "not " + inner))
                            i = grp[1]
                            continue
                    if k < n and s[k] in "=<>~|":
                        out.append(_NOT_MAP.get(s[k], "not " + s[k]))
                        i = k + 1
                        continue
                    out.append("not")
                    continue
                elif name in _ACCENT_MARK:
                    r = _read_one(s, i)
                    if r is not None:
                        out.append(_convert_math_impl(r[0]) + _ACCENT_MARK[name])
                        i = r[1]
                        continue
                elif name in ("overbrace", "underbrace"):
                    r = _read_groups(s, i, 1)
                    if r is not None:
                        inner = _convert_math_impl(r[0][0])
                        j = r[1]
                        mark = "^" if name == "overbrace" else "_"
                        if j < n and s[j] == mark and j + 1 < n and s[j + 1] == "{":
                            grp = _balanced_groups(s, j + 1)
                            if grp is not None:
                                inner += mark + "(" + _convert_math_impl(grp[0]) + ")"
                                j = grp[1]
                        out.append(inner)
                        i = j
                        continue
                elif name in ("overset", "stackrel", "underset"):
                    r = _read_groups(s, i, 2)
                    if r is not None:
                        top = _convert_math_impl(r[0][0])
                        base = _convert_math_impl(r[0][1])
                        if name == "underset":
                            out.append(base + "_(" + top + ")")
                        else:
                            out.append(base + "^(" + top + ")")
                        i = r[1]
                        continue
                elif name in ("xrightarrow", "xleftarrow", "smash"):
                    k = i
                    while k < n and s[k] in " \t\n":
                        k += 1
                    if k < n and s[k] == "[":
                        br = _read_bracket(s, k)
                        if br is not None:
                            k = br[1]
                            while k < n and s[k] in " \t\n":
                                k += 1
                    r = _read_groups(s, k, 1)
                    if r is not None:
                        inner = _convert_math_impl(r[0][0])
                        if name == "xrightarrow":
                            out.append("--" + inner + "-->")
                        elif name == "xleftarrow":
                            out.append("<--" + inner + "--")
                        else:
                            out.append(inner)
                        i = r[1]
                        continue
                elif name in _SUFFIX_MARK:
                    r = _read_groups(s, i, 1)
                    if r is not None:
                        out.append(_convert_math_impl(r[0][0]) + _SUFFIX_MARK[name])
                        i = r[1]
                        continue
                elif name in _BOXED:
                    r = _read_groups(s, i, 1)
                    if r is not None:
                        out.append("[" + _convert_math_impl(r[0][0]) + "]")
                        i = r[1]
                        continue
                elif name in ("phantom", "hphantom", "vphantom"):
                    r = _read_groups(s, i, 1)
                    if r is not None:
                        if name != "vphantom":
                            out.append("\u00a0" * max(1, len(_convert_math_impl(r[0][0]))))
                        i = r[1]
                        continue
                elif name == "substack":
                    r = _read_groups(s, i, 1)
                    if r is not None:
                        out.append(
                            "; ".join(
                                _convert_math_impl(p.strip())
                                for p in _ROW_SEP_RE.split(r[0][0])
                                if p.strip()
                            )
                        )
                        i = r[1]
                        continue
                elif name == "bmod":
                    r = _read_one(s, i)
                    if r is not None:
                        out.append("mod(" + _convert_math_impl(r[0]) + ")")
                        i = r[1]
                        continue
                elif name == "pmod":
                    r = _read_groups(s, i, 1)
                    if r is not None:
                        out.append("(mod " + _convert_math_impl(r[0][0]) + ")")
                        i = r[1]
                        continue
                elif name == "pod":
                    r = _read_groups(s, i, 1)
                    if r is not None:
                        out.append("(" + _convert_math_impl(r[0][0]) + ")")
                        i = r[1]
                        continue
                elif name == "operatorname":
                    k = i
                    if k < n and s[k] == "*":
                        k += 1
                    r = _read_groups(s, k, 1)
                    if r is not None:
                        out.append(_convert_math_impl(r[0][0]))
                        i = r[1]
                        continue
                elif name in ("ket", "bra"):
                    r = _read_groups(s, i, 1)
                    if r is not None:
                        inner = _convert_math_impl(r[0][0])
                        out.append(("|" + inner + "⟩") if name == "ket" else ("⟨" + inner + "|"))
                        i = r[1]
                        continue
                elif name in ("braket", "Braket"):
                    r = _read_groups(s, i, 2)
                    if r is not None:
                        out.append(
                            "⟨"
                            + _convert_math_impl(r[0][0])
                            + "|"
                            + _convert_math_impl(r[0][1])
                            + "⟩"
                        )
                        i = r[1]
                        continue
                elif name in ("hspace", "vspace", "mspace", "medspace", "thickspace"):
                    k = i
                    if k < n and s[k] == "*":
                        k += 1
                    kk = k
                    while kk < n and s[kk] in " \t\n":
                        kk += 1
                    if kk < n and s[kk] == "{":
                        grp = _balanced_groups(s, kk)
                        if grp is not None:
                            k = grp[1]
                    elif kk < n and s[kk] == "[":
                        br = _read_bracket(s, kk)
                        if br is not None:
                            k = br[1]
                    out.append(" ")
                    i = k
                    continue
                elif name in _DOT_SKIP:
                    if i < n and s[i] == ".":
                        i += 1
                    continue
                elif name == "tag":
                    k = i
                    if k < n and s[k] == "*":
                        k += 1
                    r = _read_groups(s, k, 1)
                    i = r[1] if r is not None else k
                    continue
                elif name in ("textcolor", "mathcolor", "colorbox"):
                    r = _read_groups(s, i, 2)
                    if r is not None:
                        out.append(_convert_math_impl(r[0][1]))
                        i = r[1]
                        continue
                elif name in ("fcolorbox", "multicolumn", "multirow"):
                    r = _read_groups(s, i, 3)
                    if r is not None:
                        out.append(_convert_math_impl(r[0][2]))
                        i = r[1]
                        continue
                elif name in _DROP_GROUP:
                    k = i
                    # Consume any optional ``[...]`` args first (``\citep[see][p.1]{x}``).
                    while k < n:
                        while k < n and s[k] in " \t\n":
                            k += 1
                        if k < n and s[k] == "*":
                            k += 1
                            continue
                        if k < n and s[k] == "[":
                            br = _read_bracket(s, k)
                            if br is not None:
                                k = br[1]
                                continue
                        break
                    r = _read_groups(s, k, 1)
                    if r is not None:
                        i = r[1]
                        continue
                elif name in _SPACE_NONE:
                    continue
                if name in ("lbrace", "rbrace"):
                    out.append("\ue000" if name == "lbrace" else "\ue001")
                    continue
                sym = _SYMBOLS.get("\\" + name)
                out.append(sym if sym is not None else name)
                continue
            key = s[i : i + 2]
            if key in ("\\{", "\\}"):
                out.append("\ue000" if key == "\\{" else "\ue001")
                i += 2
                continue
            sym = _SYMBOLS.get(key)
            out.append(sym if sym is not None else key)
            i += 2
            continue
        if ch == "^" or ch == "_":
            conv = _to_super if ch == "^" else _to_sub
            k = i + 1
            while k < n and s[k] in " \t\n":
                k += 1
            operand = None
            end = k
            if k < n and s[k] == "{":
                grp = _balanced_groups(s, k)
                if grp is not None:
                    operand, end = grp[0], grp[1]
            elif k < n and s[k] == "\\":
                # ``_read_arg`` keeps ``\frac{a}{b}`` (and friends) as one
                # operand instead of superscripting the bare command name.
                r = _read_arg(s, k)
                if r is not None:
                    operand, end = r
                    # ``\frac12``-style unbraced args are outside _read_arg's
                    # span; extend so the whole command becomes the operand.
                    m = k + 1
                    while m < n and s[m].isalpha():
                        m += 1
                    if end == m and s[k + 1 : m] in _FRAC_CMDS | _BINOM_CMDS:
                        a1 = _read_one(s, m)
                        a2 = _read_one(s, a1[1]) if a1 is not None else None
                        if a1 is not None and a2 is not None:
                            operand, end = s[k : a2[1]], a2[1]
            elif k < n:
                c = s[k]
                if c not in "{}":
                    operand, end = c, k + 1
            if operand is not None:
                out.append(conv(_convert_math_impl(operand)))
                i = end
            else:
                out.append(ch)
                i += 1
            continue
        if ch == "&":
            out.append(" ")
        else:
            out.append(ch)
        i += 1
    s = "".join(out)
    s = _convert_choose(s)
    s = _convert_choose(s, r"\atop", _frac_str)
    s = _convert_choose(s, r"\over", _frac_str)
    s = re.sub(
        r"\bnot\s*([∈∃≡<≤>≥~≈⊂⊃⊆⊇|∥→←↔⇒⇐⇔=])",
        lambda m: _NOT_MAP.get(m.group(1), "not " + m.group(1)),
        s,
    )
    prev = None
    while prev != s:
        prev = s
        s = re.sub(r"\{([^{}]*)\}", r"\1", s)
    # Explicit brace delimiters (``\lbrace``/``\{``) survived grouping as
    # private-use sentinels; restore them now the grouping braces are gone.
    s = s.replace("\ue000", "{").replace("\ue001", "}")
    return re.sub(r"[ \t]+", " ", s).strip()


def _convert_math(tex: str) -> str:
    return _convert_math_impl(tex).replace("\u00a0", " ")
