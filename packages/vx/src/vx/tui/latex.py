"""LaTeX math-to-Unicode converter.

Adapted from innomd by Innomatica GmbH (MIT License).
Source: https://github.com/Innomatica-GmbH/innomd
Commit: 35021c740a44d197cae4e8c0ab142e0b5e0cdaec
"""

import os
import re
import unicodedata


def _unicode_enabled(unicode: bool | None) -> bool:
    if unicode is not None:
        return unicode
    env = os.environ.get("VX_LATEX_UNICODE")
    if env is not None:
        return env.lower() not in {"0", "false", "no", "ascii"}
    if os.environ.get("NO_UNICODE") or os.environ.get("ASCII_ONLY"):
        return False
    term = os.environ.get("TERM", "")
    return term != "dumb"


# Reverse maps are built lazily inside _ascii_fallback from SUPERSCRIPT/SUBSCRIPT.

_ASCII_REPL = {
    # greek
    "α": "alpha",
    "β": "beta",
    "γ": "gamma",
    "δ": "delta",
    "ε": "epsilon",
    "ζ": "zeta",
    "η": "eta",
    "θ": "theta",
    "ι": "iota",
    "κ": "kappa",
    "λ": "lambda",
    "μ": "mu",
    "ν": "nu",
    "ξ": "xi",
    "π": "pi",
    "ρ": "rho",
    "σ": "sigma",
    "τ": "tau",
    "υ": "upsilon",
    "φ": "phi",
    "χ": "chi",
    "ψ": "psi",
    "ω": "omega",
    "Γ": "Gamma",
    "Δ": "Delta",
    "Θ": "Theta",
    "Λ": "Lambda",
    "Ξ": "Xi",
    "Π": "Pi",
    "Σ": "Sigma",
    "Υ": "Upsilon",
    "Φ": "Phi",
    "Ψ": "Psi",
    "Ω": "Omega",
    "ϑ": "theta",
    "ϕ": "phi",
    "ϖ": "pi",
    "ϱ": "rho",
    "ς": "sigma",
    "ϰ": "kappa",
    # letterlike / constants
    "ℏ": "hbar",
    "ℓ": "l",
    "ℜ": "Re",
    "ℑ": "Im",
    "℘": "P",
    "℧": "mho",
    "∂": "d",
    "∇": "nabla",
    "ℵ": "aleph",
    "ℶ": "beth",
    "ℷ": "gimel",
    "ℸ": "daleth",
    "Ⅎ": "Finv",
    "⅁": "Game",
    "ℂ": "C",
    "ℍ": "H",
    "ℕ": "N",
    "ℙ": "P",
    "ℚ": "Q",
    "ℝ": "R",
    "ℤ": "Z",
    "𝔸": "A",
    "𝔹": "B",
    "𝔻": "D",
    "𝔼": "E",
    "𝔽": "F",
    "𝔾": "G",
    "𝕀": "I",
    "𝕁": "J",
    "𝕂": "K",
    "𝕃": "L",
    "𝕄": "M",
    "𝕆": "O",
    "𝕊": "S",
    "𝕋": "T",
    "𝕌": "U",
    "𝕍": "V",
    "𝕎": "W",
    "𝕏": "X",
    "𝕐": "Y",
    "𝒜": "A",
    "𝒞": "C",
    "𝒟": "D",
    "𝒢": "G",
    "𝒥": "J",
    "𝒦": "K",
    "𝒩": "N",
    "𝒪": "O",
    "𝒬": "Q",
    "𝒮": "S",
    "𝒯": "T",
    "𝒰": "U",
    "𝒱": "V",
    "𝒲": "W",
    "𝒳": "X",
    "𝒴": "Y",
    "𝒵": "Z",
    "𝔄": "A",
    "𝔅": "B",
    "𝔇": "D",
    "𝔈": "E",
    "𝔉": "F",
    "𝔊": "G",
    "𝔍": "J",
    "𝔎": "K",
    "𝔏": "L",
    "𝔐": "M",
    "𝔑": "N",
    "𝔒": "O",
    "𝔓": "P",
    "𝔔": "Q",
    "𝔖": "S",
    "𝔗": "T",
    "𝔘": "U",
    "𝔙": "V",
    "𝔚": "W",
    "𝔛": "X",
    "𝔜": "Y",
    "ℨ": "Z",
    "𝟘": "0",
    "𝟙": "1",
    "𝟚": "2",
    "𝟛": "3",
    "𝟜": "4",
    "𝟝": "5",
    "𝟞": "6",
    "𝟟": "7",
    "𝟠": "8",
    "𝟡": "9",
    # operators
    "·": "*",
    "×": "x",
    "÷": "/",
    "±": "+/-",
    "∓": "-/+",
    "∗": "*",
    "⋆": "*",
    "∘": "o",
    "•": "*",
    "⊙": "(.)",
    "⊕": "(+)",
    "⊗": "(x)",
    "⊖": "(-)",
    "⊘": "(/)",
    "≤": "<=",
    "≥": ">=",
    "≠": "!=",
    "≈": "~=",
    "≡": "==",
    "∼": "~",
    "≃": "~=",
    "≅": "~=",
    "∝": "prop",
    "≪": "<<",
    "≫": ">>",
    "≐": ".=",
    "≜": ":=",
    "≑": ".=",
    "≓": "=.",
    "≒": "~=",
    "≖": "=/=",
    "≗": "=/=",
    "≏": "~=",
    "≎": "~=",
    "≊": "~=",
    "∽": "~",
    "⋍": "~=",
    "≦": "<=",
    "≧": ">=",
    "≲": "~<",
    "≳": ">~",
    "⪅": "~<",
    "⪆": ">~",
    "⋖": "<*",
    "⋗": ">*",
    "⋘": "<<<",
    "⋙": ">>>",
    "⋚": "<>",
    "⋛": "><",
    "⪋": "<>",
    "⪌": "><",
    "⪕": "<!",
    "⪖": ">!",
    "⪽": "<=",
    "⪾": ">=",
    "∞": "inf",
    "′": "'",
    "‵": "'",
    "∑": "sum",
    "∏": "prod",
    "∐": "coprod",
    "∫": "int",
    "∬": "iint",
    "∭": "iiint",
    "∮": "oint",
    "⋂": "bigcap",
    "⋃": "bigcup",
    "⨆": "bigsqcup",
    "⋁": "bigvee",
    "⋀": "bigwedge",
    "⨄": "biguplus",
    "⋒": "bigcap2",
    "⋓": "bigcup2",
    "∔": "(+)x",
    "⋉": "ltimes",
    "⋊": "rtimes",
    "⋇": "divx",
    "⋋": "ltx",
    "⋌": "rtx",
    "⊛": "(*)",
    "⊚": "(o)",
    "⊝": "(-)",
    "⊡": "boxdot",
    "⊞": "box+",
    "⊠": "boxx",
    "⋏": "curlywedge",
    "⋎": "curlyvee",
    "⊼": "nand",
    "⊻": "xor",
    "⨿": "doublewedge",
    "◦": "o",
    # relations / sets
    "∈": "in",
    "∉": "not in",
    "∋": "ni",
    "⊂": "subset",
    "⊃": "supset",
    "⊆": "subseteq",
    "⊇": "supseteq",
    "⊊": "subset!=",
    "⊋": "supset!=",
    "⊏": "sqsubset",
    "⊐": "sqsupset",
    "⊑": "sqsubseteq",
    "⊒": "sqsupseteq",
    "⋐": "Subset",
    "⋑": "Supset",
    "⫅": "subseteqq",
    "⫆": "supseteqq",
    "∪": "U",
    "∩": "cap",
    "∖": "\\",
    "∅": "{}",
    "∀": "forall",
    "∃": "exists",
    "∄": "!exists",
    "¬": "not",
    "∁": "compl",
    "∧": "and",
    "∨": "or",
    "⊥": "_|_",
    "⊤": "T",
    "∣": "|",
    "∤": "!|",
    "∥": "||",
    "∦": "!||",
    "⊨": "|=",
    "⊢": "|-",
    "⊣": "-|",
    "⊩": "|=",
    "⊪": "|=",
    "⊬": "!|-",
    "⊭": "!|=",
    "⊮": "!|-",
    "⊯": "!|=",
    "≬": "between",
    "⋔": "pitchfork",
    "≮": "!<",
    "≯": "!>",
    "≰": "!<=",
    "≱": "!>=",
    "≢": "!==",
    "≁": "!~",
    "≉": "!~=",
    "⊄": "!subset",
    "⊅": "!supset",
    "⊈": "!subseteq",
    "⊉": "!supseteq",
    "≀": "wr",
    "⨝": "Join",
    # arrows
    "→": "->",
    "←": "<-",
    "⇒": "=>",
    "⇐": "<=",
    "⇔": "<=>",
    "↔": "<->",
    "↑": "^",
    "↓": "v",
    "↦": "|->",
    "↪": "hook->",
    "↩": "<-hook",
    "⟶": "-->",
    "⟵": "<--",
    "⟹": "==>",
    "⟸": "<==",
    "⟺": "<=>",
    "⟼": "|->",
    "↗": "ne",
    "↘": "se",
    "↖": "nw",
    "↙": "sw",
    "⇀": "->",
    "↼": "<-",
    "⇌": "<=>",
    "⇝": "~>",
    "↭": "<~>",
    "⊸": "multimap",
    "↰": "Lsh",
    "↱": "Rsh",
    "↕": "<->",
    "⇕": "<=>",
    "↠": "->>",
    "↞": "<<-",
    "↣": "->|",
    "↢": "|<-",
    "↫": "loopl",
    "↬": "loopr",
    "↶": "cl",
    "↷": "cr",
    "↺": "ol",
    "↻": "or",
    "⇢": "dash->",
    "⇠": "dash<-",
    "↛": "-/->",
    "↚": "<-/-",
    "↮": "<-/->",
    "⇏": "=/=>",
    "⇍": "<=/=",
    "⇎": "<=/=>",
    "↾": "->",
    "↿": "<-",
    "⇁": "^->",
    "⇂": "v->",
    "⇃": "v<-",
    "⇋": "<=>",
    # delimiters / shapes
    "⟨": "<",
    "⟩": ">",
    "⌊": "floor(",
    "⌋": ")",
    "⌈": "ceil(",
    "⌉": ")",
    "⌜": "ulcorner",
    "⌝": "urcorner",
    "⌞": "llcorner",
    "⌟": "lrcorner",
    "□": "[]",
    "◇": "<>",
    "△": "^",
    "▽": "v",
    "◁": "<|",
    "▷": "|>",
    "◀": "<|",
    "▶": "|>",
    "▴": "^",
    "▾": "v",
    "◈": "diamond",
    "⧫": "lozenge",
    "■": "blacksquare",
    "★": "bigstar",
    "◊": "lozenge",
    "⌣": "smile",
    "⌢": "frown",
    "⊲": "vartriangleleft",
    "⊳": "vartriangleright",
    "⊴": "trianglelefteq",
    "⊵": "trianglerighteq",
    "⋪": "ntriangleleft",
    "⋫": "ntriangleright",
    "⋬": "ntrianglelefteq",
    "⋭": "ntrianglerighteq",
    "♣": "club",
    "♢": "diamond",
    "♡": "heart",
    "♠": "spade",
    "†": "+",
    "‡": "++",
    "§": "S",
    "¶": "P",
    "✓": "ok",
    "✠": "maltese",
    # misc
    "⋯": "...",
    "…": "...",
    "⋮": ":",
    "⋱": "...",
    "°": "deg",
    "℮": "E",
    "℞": "Rx",
    "√": "sqrt",
    "∛": "cbrt",
    "∜": "4root",
    # audit-ascii gaps
    "ð": "eth",
    "ı": "i",
    "ȷ": "j",
    "ϝ": "digamma",
    "϶": "backepsilon",
    "∠": "angle",
    "∡": "measuredangle",
    "∴": "therefore",
    "∵": "because",
    "∶": ":",
    "≆": ":~=",
    "≕": "=:",
    "≍": "~=",
    "⪯": "<=",
    "⪰": ">=",
    "⩽": "<=",
    "⩾": ">=",
    "⊓": "sqcap",
    "⊔": "sqcup",
    "⊺": "intercal",
    "⋄": "<>",
    "⋅": "*",
    "⋈": "<>",
    "○": "o",
    "⨀": "bigodot",
    "⨁": "big(+)",
    "⨂": "big(x)",
    "⩞": "&&",
    "‖": "||",
    "−": "-",
    "≺": "<",
    "≻": ">",
    "⊀": "!<",
    "⊁": "!>",
    "⊎": "u+",
    "⎰": "{",
    "⎱": "}",
    "⟦": "[[",
    "⟧": "]]",
    "⟷": "<->",
    "↤": "|<-",
    "⇄": "<=>",
    "⇆": "<=>",
    "⇇": "<<",
    "⇈": "^^",
    "⇉": ">>",
    "⇊": "vv",
    "⇑": "^",
    "⇓": "v",
    "⇚": "<<<-",
    "⇛": "->>>",
}


def _script_ascii(run: str, base: dict, mark: str) -> str:
    s = "".join(base[c] for c in run)
    return mark + s if len(s) == 1 else f"{mark}({s})"


def _ascii_fallback(text: str) -> str:
    """Downgrade Unicode math output to ASCII for limited terminals."""
    # Group script runs so x^{n+1} -> x^(n+1), not x^n^+^1.
    text = _SUPER_RUN_RE.sub(lambda m: _script_ascii(m.group(0), _SUPER_BASE, "^"), text)
    text = _SUB_RUN_RE.sub(lambda m: _script_ascii(m.group(0), _SUB_BASE, "_"), text)
    # Map known symbols before NFKD so decomposable negations (∉, ≮, ...) survive.
    text = text.translate({ord(k): v for k, v in _ASCII_REPL.items() if len(k) == 1})
    text = unicodedata.normalize("NFKD", text)
    combining = ((0x0300, 0x036F), (0x20D0, 0x20FF), (0xFE20, 0xFE2F), (0x1AB0, 0x1AFF))
    text = "".join(c for c in text if not any(lo <= ord(c) <= hi for lo, hi in combining))
    out = []
    for ch in text:
        if ord(ch) < 128:
            out.append(ch)
        elif ch in _ASCII_REPL:
            out.append(_ASCII_REPL[ch])
        else:
            name = unicodedata.name(ch, "")
            if "MATHEMATICAL" in name:
                tail = name.split()[-1]
                if len(tail) == 1 and tail.isalnum():
                    out.append(tail)
                    continue
                digits = {
                    "ZERO": "0",
                    "ONE": "1",
                    "TWO": "2",
                    "THREE": "3",
                    "FOUR": "4",
                    "FIVE": "5",
                    "SIX": "6",
                    "SEVEN": "7",
                    "EIGHT": "8",
                    "NINE": "9",
                }
                if tail in digits:
                    out.append(digits[tail])
                    continue
            decomp = unicodedata.normalize("NFKD", ch)
            decomp = "".join(c for c in decomp if not 0x0300 <= ord(c) <= 0x036F)
            if decomp and all(ord(c) < 128 for c in decomp):
                out.append(decomp)
            else:
                out.append("?")
    return "".join(out)


GREEK = {
    r"\alpha": "α",
    r"\beta": "β",
    r"\gamma": "γ",
    r"\delta": "δ",
    r"\epsilon": "ε",
    r"\varepsilon": "ε",
    r"\zeta": "ζ",
    r"\eta": "η",
    r"\theta": "θ",
    r"\vartheta": "ϑ",
    r"\iota": "ι",
    r"\kappa": "κ",
    r"\varkappa": "ϰ",
    r"\lambda": "λ",
    r"\mu": "μ",
    r"\nu": "ν",
    r"\xi": "ξ",
    r"\pi": "π",
    r"\varpi": "ϖ",
    r"\rho": "ρ",
    r"\varrho": "ϱ",
    r"\sigma": "σ",
    r"\varsigma": "ς",
    r"\tau": "τ",
    r"\upsilon": "υ",
    r"\phi": "φ",
    r"\varphi": "ϕ",
    r"\chi": "χ",
    r"\psi": "ψ",
    r"\omega": "ω",
    r"\Gamma": "Γ",
    r"\Delta": "Δ",
    r"\Theta": "Θ",
    r"\Lambda": "Λ",
    r"\Xi": "Ξ",
    r"\Pi": "Π",
    r"\Sigma": "Σ",
    r"\Upsilon": "Υ",
    r"\Phi": "Φ",
    r"\Psi": "Ψ",
    r"\Omega": "Ω",
    r"\hbar": "ℏ",
    r"\ell": "ℓ",
    r"\Re": "ℜ",
    r"\Im": "ℑ",
    r"\wp": "℘",
    r"\partial": "∂",
    r"\nabla": "∇",
    r"\imath": "ı",
    r"\jmath": "ȷ",
}

OPERATORS = {
    r"\cdot": "·",
    r"\times": "×",
    r"\div": "÷",
    r"\pm": "±",
    r"\mp": "∓",
    r"\ast": "∗",
    r"\star": "⋆",
    r"\circ": "∘",
    r"\bullet": "•",
    r"\leq": "≤",
    r"\le": "≤",
    r"\geq": "≥",
    r"\ge": "≥",
    r"\neq": "≠",
    r"\ne": "≠",
    r"\approx": "≈",
    r"\equiv": "≡",
    r"\sim": "∼",
    r"\simeq": "≃",
    r"\cong": "≅",
    r"\propto": "∝",
    r"\ll": "≪",
    r"\gg": "≫",
    r"\infty": "∞",
    r"\partial": "∂",
    r"\nabla": "∇",
    r"\prime": "′",
    r"\sum": "∑",
    r"\prod": "∏",
    r"\coprod": "∐",
    r"\int": "∫",
    r"\iint": "∬",
    r"\iiint": "∭",
    r"\oint": "∮",
    r"\sqrt": "√",
    r"\rightarrow": "→",
    r"\to": "→",
    r"\leftarrow": "←",
    r"\gets": "←",
    r"\Rightarrow": "⇒",
    r"\Leftarrow": "⇐",
    r"\Leftrightarrow": "⇔",
    r"\leftrightarrow": "↔",
    r"\uparrow": "↑",
    r"\downarrow": "↓",
    r"\mapsto": "↦",
    r"\hookrightarrow": "↪",
    r"\hookleftarrow": "↩",
    r"\longrightarrow": "⟶",
    r"\longleftarrow": "⟵",
    r"\Longrightarrow": "⟹",
    r"\Longleftarrow": "⟸",
    r"\Longleftrightarrow": "⟺",
    r"\longmapsto": "⟼",
    r"\nearrow": "↗",
    r"\searrow": "↘",
    r"\nwarrow": "↖",
    r"\swarrow": "↙",
    r"\leftharpoonup": "⇀",
    r"\leftharpoondown": "↼",
    r"\rightleftharpoons": "⇌",
    r"\in": "∈",
    r"\notin": "∉",
    r"\ni": "∋",
    r"\subset": "⊂",
    r"\supset": "⊃",
    r"\subseteq": "⊆",
    r"\supseteq": "⊇",
    r"\cup": "∪",
    r"\cap": "∩",
    r"\setminus": "∖",
    r"\emptyset": "∅",
    r"\varnothing": "∅",
    r"\forall": "∀",
    r"\exists": "∃",
    r"\nexists": "∄",
    r"\neg": "¬",
    r"\.": "",
    r"\land": "∧",
    r"\wedge": "∧",
    r"\lor": "∨",
    r"\vee": "∨",
    r"\therefore": "∴",
    r"\because": "∵",
    r"\ldots": "…",
    r"\cdots": "⋯",
    r"\vdots": "⋮",
    r"\ddots": "⋱",
    r"\dots": "…",
    r"\colon": "∶",
    r"\smile": "⌣",
    r"\frown": "⌢",
    r"\top": "⊤",
    r"\bot": "⊥",
    r"\angle": "∠",
    r"\measuredangle": "∡",
    r"\triangleleft": "◁",
    r"\triangleright": "▷",
    r"\bigtriangleup": "△",
    r"\bigtriangledown": "▽",
    r"\oplus": "⊕",
    r"\ominus": "⊖",
    r"\otimes": "⊗",
    r"\oslash": "⊘",
    r"\odot": "⊙",
    r"\bigoplus": "⨁",
    r"\bigotimes": "⨂",
    r"\bigodot": "⨀",
    r"\quad": " ",
    r"\qquad": "  ",
    r"\;": " ",
    r"\,": " ",
    r"\:": " ",
    r"\thinspace": " ",
    r"\enspace": " ",
    r"\!": "",
    r"\ ": " ",
    r"\%": "%",
    r"\$": "$",
    r"\&": "&",
    r"\#": "#",
    r"\_": "_",
    r"\{": "{",
    r"\}": "}",
    r"\deg": "°",
    r"\degree": "°",
    r"\preceq": "⪯",
    r"\succeq": "⪰",
    r"\asymp": "≍",
    r"\bowtie": "⋈",
    r"\vdash": "⊢",
    r"\dashv": "⊣",
    r"\models": "⊨",
    r"\perp": "⊥",
    r"\parallel": "∥",
    r"\mid": "∣",
    r"\nmid": "∤",
    r"\langle": "⟨",
    r"\rangle": "⟩",
    r"\lfloor": "⌊",
    r"\rfloor": "⌋",
    r"\lceil": "⌈",
    r"\rceil": "⌉",
    r"\aleph": "ℵ",
    r"\Box": "□",
    r"\Diamond": "◇",
    r"\triangle": "△",
    r"\mathbb{R}": "ℝ",
    r"\mathbb{N}": "ℕ",
    r"\mathbb{Z}": "ℤ",
    r"\mathbb{Q}": "ℚ",
    r"\mathbb{C}": "ℂ",
    r"\mathbb{P}": "ℙ",
    r"\mathcal{L}": "ℒ",
    r"\mathcal{H}": "ℋ",
    # Common function names render upright, without the backslash.
    r"\sin": "sin",
    r"\cos": "cos",
    r"\tan": "tan",
    r"\sec": "sec",
    r"\csc": "csc",
    r"\cot": "cot",
    r"\sinh": "sinh",
    r"\cosh": "cosh",
    r"\tanh": "tanh",
    r"\log": "log",
    r"\ln": "ln",
    r"\lim": "lim",
    r"\max": "max",
    r"\min": "min",
    r"\sup": "sup",
    r"\inf": "inf",
    r"\arg": "arg",
    r"\det": "det",
    r"\exp": "exp",
    r"\gcd": "gcd",
    r"\left": "",
    r"\right": "",
    r"\bigl": "",
    r"\bigr": "",
    r"\bigm": "",
    r"\big": "",
    r"\Big": "",
    r"\bigg": "",
    r"\Bigg": "",
    r"\Bigl": "",
    r"\Bigr": "",
    r"\Biggl": "",
    r"\Biggr": "",
    r"\limits": "",
    r"\nolimits": "",
    r"\displaystyle": "",
    r"\textstyle": "",
    r"\scriptstyle": "",
    r"\atop": "",
    r"\doteq": "≐",
    r"\triangleq": "≜",
    r"\coloneq": ":=",
    r"\bigcirc": "○",
    r"\diamond": "⋄",
    r"\sqcup": "⊔",
    r"\sqcap": "⊓",
    r"\subsetneq": "⊊",
    r"\supsetneq": "⊋",
    r"\lnot": "¬",
    r"\implies": "⟹",
    r"\iff": "⟺",
    r"\square": "□",
    r"\dagger": "†",
    r"\ddagger": "‡",
    r"\S": "§",
    r"\P": "¶",
    r"\checkmark": "✓",
    r"\arcsin": "arcsin",
    r"\arccos": "arccos",
    r"\arctan": "arctan",
    r"\limsup": "limsup",
    r"\liminf": "liminf",
    r"\lg": "lg",
    r"\dim": "dim",
    r"\hom": "hom",
    r"\ker": "ker",
    r"\Pr": "Pr",
    r"\mathbb{H}": "ℍ",
    r"\mathbb{F}": "𝔽",
    r"\mathbb{1}": "𝟙",
    r"\middle": "",
    r"\scriptscriptstyle": "",
    # Letterlike / Hebrew (AMSSymb)
    r"\eth": "ð",
    r"\beth": "ℶ",
    r"\gimel": "ℷ",
    r"\daleth": "ℸ",
    r"\digamma": "ϝ",
    r"\backepsilon": "϶",
    r"\Finv": "Ⅎ",
    r"\Game": "⅁",
    r"\mho": "℧",
    r"\complement": "∁",
    # Dots / primes
    r"\backprime": "‵",
    r"\centerdot": "⋅",
    # Binary operators
    r"\dotplus": "∔",
    r"\ltimes": "⋉",
    r"\rtimes": "⋊",
    r"\divideontimes": "⋇",
    r"\leftthreetimes": "⋋",
    r"\rightthreetimes": "⋌",
    r"\circledast": "⊛",
    r"\circledcirc": "⊚",
    r"\circleddash": "⊝",
    r"\boxdot": "⊡",
    r"\boxplus": "⊞",
    r"\boxtimes": "⊠",
    r"\curlywedge": "⋏",
    r"\curlyvee": "⋎",
    r"\barwedge": "⊼",
    r"\veebar": "⊻",
    r"\doublebarwedge": "⩞",
    r"\intercal": "⊺",
    # N-ary operators
    r"\Cap": "⋒",
    r"\Cup": "⋓",
    r"\doublecap": "⋒",
    r"\doublecup": "⋓",
    r"\bigcup": "⋃",
    r"\bigcap": "⋂",
    r"\bigsqcup": "⨆",
    r"\bigvee": "⋁",
    r"\bigwedge": "⋀",
    r"\biguplus": "⨄",
    # Relations
    r"\doteqdot": "≑",
    r"\Doteq": "≑",
    r"\risingdotseq": "≓",
    r"\fallingdotseq": "≒",
    r"\eqcirc": "≖",
    r"\circeq": "≗",
    r"\bumpeq": "≏",
    r"\Bumpeq": "≎",
    r"\approxeq": "≊",
    r"\backsim": "∽",
    r"\backsimeq": "⋍",
    r"\thicksim": "∼",
    r"\thickapprox": "≈",
    r"\leqq": "≦",
    r"\geqq": "≧",
    r"\leqslant": "⩽",
    r"\geqslant": "⩾",
    r"\eqslantless": "⪕",
    r"\eqslantgtr": "⪖",
    r"\lesssim": "≲",
    r"\gtrsim": "≳",
    r"\lessapprox": "⪅",
    r"\gtrapprox": "⪆",
    r"\lessdot": "⋖",
    r"\gtrdot": "⋗",
    r"\lll": "⋘",
    r"\llless": "⋘",
    r"\ggg": "⋙",
    r"\gggtr": "⋙",
    r"\lesseqgtr": "⋚",
    r"\gtreqless": "⋛",
    r"\lesseqqgtr": "⪋",
    r"\gtreqqless": "⪌",
    r"\eqcolon": "≕",
    r"\colonapprox": "≆",
    r"\subseteqq": "⫅",
    r"\supseteqq": "⫆",
    r"\Subset": "⋐",
    r"\Supset": "⋑",
    r"\sqsubset": "⊏",
    r"\sqsupset": "⊐",
    r"\sqsubseteq": "⊑",
    r"\sqsupseteq": "⊒",
    r"\nsubseteq": "⊈",
    r"\nsupseteq": "⊉",
    r"\Vdash": "⊩",
    r"\Vvdash": "⊪",
    r"\vDash": "⊨",
    r"\nvdash": "⊬",
    r"\nvDash": "⊭",
    r"\nVdash": "⊮",
    r"\nVDash": "⊯",
    r"\between": "≬",
    r"\pitchfork": "⋔",
    r"\backslash": "\\\\",
    # Arrows
    r"\leadsto": "⇝",
    r"\rightsquigarrow": "⇝",
    r"\leftrightsquigarrow": "↭",
    r"\multimap": "⊸",
    r"\Lsh": "↰",
    r"\Rsh": "↱",
    r"\updownarrow": "↕",
    r"\Updownarrow": "⇕",
    r"\twoheadrightarrow": "↠",
    r"\twoheadleftarrow": "↞",
    r"\rightarrowtail": "↣",
    r"\leftarrowtail": "↢",
    r"\looparrowleft": "↫",
    r"\looparrowright": "↬",
    r"\curvearrowleft": "↶",
    r"\curvearrowright": "↷",
    r"\circlearrowleft": "↺",
    r"\circlearrowright": "↻",
    r"\dashrightarrow": "⇢",
    r"\dashleftarrow": "⇠",
    r"\nrightarrow": "↛",
    r"\nleftarrow": "↚",
    r"\nleftrightarrow": "↮",
    r"\nRightarrow": "⇏",
    r"\nLeftarrow": "⇍",
    r"\nLeftrightarrow": "⇎",
    r"\rightharpoonup": "⇀",
    r"\rightharpoondown": "⇁",
    r"\downharpoonleft": "⇃",
    r"\downharpoonright": "⇂",
    r"\upharpoonleft": "↿",
    r"\upharpoonright": "↾",
    r"\leftrightharpoons": "⇋",
    # Geometry / delimiters / shapes
    r"\lozenge": "◊",
    r"\blacklozenge": "⧫",
    r"\blacksquare": "■",
    r"\bigstar": "★",
    r"\blacktriangle": "▴",
    r"\blacktriangledown": "▾",
    r"\blacktriangleleft": "◀",
    r"\blacktriangleright": "▶",
    r"\vartriangleleft": "⊲",
    r"\vartriangleright": "⊳",
    r"\trianglelefteq": "⊴",
    r"\trianglerighteq": "⊵",
    r"\ntriangleleft": "⋪",
    r"\ntriangleright": "⋫",
    r"\ntrianglelefteq": "⋬",
    r"\ntrianglerighteq": "⋭",
    r"\llcorner": "⌞",
    r"\lrcorner": "⌟",
    r"\ulcorner": "⌜",
    r"\urcorner": "⌝",
    r"\maltese": "✠",
    # Misc
    r"\varpropto": "∝",
    r"\smallsmile": "⌣",
    r"\smallfrown": "⌢",
    r"\wr": "≀",
    r"\hdots": "⋯",
    r"\semicolon": ";",
    r"\mathstrut": "",
    r"\mod": " mod ",
    # Delimiters / bars
    r"\|": "‖",
    r"\Vert": "‖",
    r"\vert": "|",
    r"\lVert": "‖",
    r"\rVert": "‖",
    r"\lvert": "|",
    r"\rvert": "|",
    r"\lbrace": "{",
    r"\rbrace": "}",
    r"\lbrack": "[",
    r"\rbrack": "]",
    r"\lgroup": "",
    r"\rgroup": "",
    r"\Uparrow": "⇑",
    r"\Downarrow": "⇓",
    r"\bracevert": "|",
    r"\brack": "[",
    r"\paren": "(",
    r"\llbracket": "⟦",
    r"\rrbracket": "⟧",
    r"\lmoustache": "⎰",
    r"\rmoustache": "⎱",
    # Arrows
    r"\longleftrightarrow": "⟷",
    r"\impliedby": "⇐",
    r"\upuparrows": "⇈",
    r"\downdownarrows": "⇊",
    r"\leftrightarrows": "⇆",
    r"\rightleftarrows": "⇄",
    r"\leftleftarrows": "⇇",
    r"\rightrightarrows": "⇉",
    r"\Lleftarrow": "⇚",
    r"\Rrightarrow": "⇛",
    r"\mapsfrom": "↤",
    # Relations
    r"\prec": "≺",
    r"\succ": "≻",
    r"\nprec": "⊀",
    r"\nsucc": "⊁",
    r"\uplus": "⊎",
    r"\amalg": "⨿",
    r"\minus": "−",
    r"\lhd": "⊲",
    r"\rhd": "⊳",
    r"\unlhd": "⊴",
    r"\unrhd": "⊵",
    r"\owns": "∋",
    r"\eqsim": "≃",
    r"\eqapprox": "≊",
    r"\nmodels": "⊭",
    r"\Join": "⋈",
    r"\lessgtr": "⋛",
    r"\coloneqq": ":=",
}


_MATHBB = {
    "A": "𝔸",
    "B": "𝔹",
    "C": "ℂ",
    "D": "𝔻",
    "E": "𝔼",
    "F": "𝔽",
    "G": "𝔾",
    "H": "ℍ",
    "I": "𝕀",
    "J": "𝕁",
    "K": "𝕂",
    "L": "𝕃",
    "M": "𝕄",
    "N": "ℕ",
    "O": "𝕆",
    "P": "ℙ",
    "Q": "ℚ",
    "R": "ℝ",
    "S": "𝕊",
    "T": "𝕋",
    "U": "𝕌",
    "V": "𝕍",
    "W": "𝕎",
    "X": "𝕏",
    "Y": "𝕐",
    "Z": "ℤ",
    "a": "𝕒",
    "b": "𝕓",
    "c": "𝕔",
    "d": "𝕕",
    "e": "𝕖",
    "f": "𝕗",
    "g": "𝕘",
    "h": "𝕙",
    "i": "𝕚",
    "j": "𝕛",
    "k": "𝕜",
    "l": "𝕝",
    "m": "𝕞",
    "n": "𝕟",
    "o": "𝕠",
    "p": "𝕡",
    "q": "𝕢",
    "r": "𝕣",
    "s": "𝕤",
    "t": "𝕥",
    "u": "𝕦",
    "v": "𝕧",
    "w": "𝕨",
    "x": "𝕩",
    "y": "𝕪",
    "z": "𝕫",
    "0": "𝟘",
    "1": "𝟙",
    "2": "𝟚",
    "3": "𝟛",
    "4": "𝟜",
    "5": "𝟝",
    "6": "𝟞",
    "7": "𝟟",
    "8": "𝟠",
    "9": "𝟡",
}
_MATHCAL = {
    "A": "𝒜",
    "B": "ℬ",
    "C": "𝒞",
    "D": "𝒟",
    "E": "ℰ",
    "F": "ℱ",
    "G": "𝒢",
    "H": "ℋ",
    "I": "ℐ",
    "J": "𝒥",
    "K": "𝒦",
    "L": "ℒ",
    "M": "ℳ",
    "N": "𝒩",
    "O": "𝒪",
    "P": "𝒫",
    "Q": "𝒬",
    "R": "ℛ",
    "S": "𝒮",
    "T": "𝒯",
    "U": "𝒰",
    "V": "𝒱",
    "W": "𝒲",
    "X": "𝒳",
    "Y": "𝒴",
    "Z": "𝒵",
}
_MATHFRAK = {
    "A": "𝔄",
    "B": "𝔅",
    "C": "ℭ",
    "D": "𝔇",
    "E": "𝔈",
    "F": "𝔉",
    "G": "𝔊",
    "H": "ℌ",
    "I": "ℑ",
    "J": "𝔍",
    "K": "𝔎",
    "L": "𝔏",
    "M": "𝔐",
    "N": "𝔑",
    "O": "𝔒",
    "P": "𝔓",
    "Q": "𝔔",
    "R": "ℜ",
    "S": "𝔖",
    "T": "𝔗",
    "U": "𝔘",
    "V": "𝔙",
    "W": "𝔚",
    "X": "𝔛",
    "Y": "𝔜",
    "Z": "ℨ",
    "a": "𝔞",
    "b": "𝔟",
    "c": "𝔠",
    "d": "𝔡",
    "e": "𝔢",
    "f": "𝔣",
    "g": "𝔤",
    "h": "𝔥",
    "i": "𝔦",
    "j": "𝔧",
    "k": "𝔨",
    "l": "𝔩",
    "m": "𝔪",
    "n": "𝔫",
    "o": "𝔬",
    "p": "𝔭",
    "q": "𝔮",
    "r": "𝔯",
    "s": "𝔰",
    "t": "𝔱",
    "u": "𝔲",
    "v": "𝔳",
    "w": "𝔴",
    "x": "𝔵",
    "y": "𝔶",
    "z": "𝔷",
}
_MATHSCR = dict(_MATHCAL)
_MATH_ALPHABETS = {
    "mathbb": _MATHBB,
    "mathcal": _MATHCAL,
    "mathfrak": _MATHFRAK,
    "mathscr": _MATHSCR,
}


def _apply_math_alphabet(style: str, s: str) -> str:
    mapping = _MATH_ALPHABETS.get(style)
    return "".join(mapping.get(ch, ch) for ch in s) if mapping else s


_NOT_MAP = {
    "=": "≠",
    "∈": "∉",
    "∃": "∄",
    "≡": "≢",
    "≺": "⊀",
    "≻": "⊁",
    "⪯": "⋠",
    "⪰": "⋡",
    "<": "≮",
    ">": "≯",
    "≤": "≰",
    "≥": "≱",
    "~": "≁",
    "≈": "≉",
    "⊂": "⊄",
    "⊃": "⊅",
    "⊆": "⊈",
    "⊇": "⊉",
    "|": "∤",
    "∥": "∦",
    "→": "↛",
    "←": "↚",
    "↔": "↮",
    "⇒": "⇏",
    "⇐": "⇍",
    "⇔": "⇎",
}

SUPERSCRIPT = str.maketrans(
    "0123456789+-=()nabcdefghijklmoprstuvwxyzABDEGHIJKLMNOPRTUVW",
    "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾ⁿᵃᵇᶜᵈᵉᶠᵍʰⁱʲᵏˡᵐᵒᵖʳˢᵗᵘᵛʷˣʸᶻᴬᴮᴰᴱᴳᴴᴵᴶᴷᴸᴹᴺᴼᴾᴿᵀᵁⱽᵂ",
)
SUBSCRIPT = str.maketrans("0123456789+-=()aehijklmnoprstuvx", "₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎ₐₑₕᵢⱼₖₗₘₙₒₚᵣₛₜᵤᵥₓ")
_SUPER_BASE = {chr(v): chr(k) for k, v in SUPERSCRIPT.items()}
_SUB_BASE = {chr(v): chr(k) for k, v in SUBSCRIPT.items()}
_SUPER_RUN_RE = re.compile("[" + "".join(sorted(map(re.escape, _SUPER_BASE))) + "]+")
_SUB_RUN_RE = re.compile("[" + "".join(sorted(map(re.escape, _SUB_BASE))) + "]+")
_DISPLAY_DOLLAR_RE = re.compile(r"(?<!\\)\$\$(.+?)\$\$", re.DOTALL)
_DISPLAY_BRACKET_RE = re.compile(r"\\\[(.+?)\\\]", re.DOTALL)
_INLINE_DOLLAR_RE = re.compile(r"(?<!\$)(?<!\\)\$(?=\S)(.+?)(?<!\\)(?<!\s)\$(?!\$)")
_INLINE_PAREN_RE = re.compile(r"\\\((.+?)\\\)", re.DOTALL)
_FENCE_RE = re.compile(
    r"(^ {0,3}(`{3,}|~{3,})[^\n]*\n.*?^ {0,3}\2[ \t]*\r?$)", re.DOTALL | re.MULTILINE
)
_FENCE_OPEN_RE = re.compile(r"(?m)^ {0,3}(?:`{3,}|~{3,})")
#: A body tempered against a nested ``\begin{`` so the *innermost* matrix
#: matches first; ``_convert_matrices`` loops, letting the outer env see the
#: already-converted inner one. A plain ``.*?`` stops at the first
#: ``\end{pmatrix}`` and mangles same-name nesting.
_MATRIX_ENV_RE = re.compile(
    r"\\begin\{(pmatrix|bmatrix|Bmatrix|vmatrix|Vmatrix|matrix|smallmatrix)\}"
    r"(?:\[[lcr]+\])?((?:(?!\\begin\{).)*?)\\end\{\1\}",
    re.DOTALL,
)
_MATRIX_BRACKETS = {
    "pmatrix": ("(", ")"),
    "bmatrix": ("[", "]"),
    "Bmatrix": ("{", "}"),
    "vmatrix": ("|", "|"),
    "Vmatrix": ("‖", "‖"),
    "matrix": ("", ""),
    "smallmatrix": ("(", ")"),
}
_CASES_ENV_RE = re.compile(
    r"\\begin\{(cases|dcases|rcases|scases|lcases)\}(.*?)\\end\{\1\}", re.DOTALL
)
_ARRAY_ENV_RE = re.compile(
    r"\\begin\{(array|tabular|longtable)\}(?:\[[a-zA-Z]*\])?\{[^{}]*\}(.*?)\\end\{\1\}", re.DOTALL
)
_ANY_ENV_RE = re.compile(r"\\(begin|end)\{[^{}]*\}")
_UNKNOWN_ENV_RE = re.compile(
    r"\\begin\{([A-Za-z*]+)\}(?:\[[^\]]*\])?(?:\{[^{}]*\})?(.*?)\\end\{\1\}", re.DOTALL
)
_ROW_SEP_RE = re.compile(r"\\\\(?:\[[^\]]*\])?|\\cr(?![A-Za-z])")


def _to_super(s: str) -> str:
    if s and all(c in "0123456789+-=()nabcdefghijklmoprstuvwxyzABDEGHIJKLMNOPRTUVW" for c in s):
        return s.translate(SUPERSCRIPT)
    if len(s) == 1:
        return "^" + s
    return "^(" + s + ")"


def _to_sub(s: str) -> str:
    if s and all(c in "0123456789+-=()aehijklmnoprstuvx" for c in s):
        return s.translate(SUBSCRIPT)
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
    sup = _to_super(n)
    if sup.startswith("^(") and sup.endswith(")"):
        return sup[2:-1]
    if sup.startswith("^"):
        return sup[1:]
    return n


def _balanced_groups(s: str, start: int) -> tuple[str, int] | None:
    if start >= len(s) or s[start] != "{":
        return None
    depth = 0
    i = start
    while i < len(s):
        ch = s[i]
        if ch == "\\" and i + 1 < len(s) and s[i + 1] in "{}":
            i += 2
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return s[start + 1 : i], i + 1
        i += 1
    return None


def _read_arg(text: str, i: int) -> tuple[str, int] | None:
    """Read one TeX argument at *i*: ``{...}`` group, ``\\cmd``, or single char."""
    while i < len(text) and text[i] in " \t\n":
        i += 1
    if i >= len(text):
        return None
    if text[i] == "{":
        grp = _balanced_groups(text, i)
        return (grp[0], grp[1]) if grp else None
    if text[i] == "\\" and i + 1 < len(text):
        j = i + 1
        while j < len(text) and text[j].isalpha():
            j += 1
        name_end = j
        # Consume following braced args for commands that take them
        # (e.g. \frac{a}{b} used as one \choose/\atop operand).
        if name_end > i + 1:
            cmd = text[i + 1 : name_end]
            k = name_end
            while k < len(text) and text[k] in " \t":
                k += 1
            if k < len(text) and text[k] == "{" and cmd in _ARG_COMMANDS | _TWO_ARG_COMMANDS:
                grp = _balanced_groups(text, k)
                if grp is not None:
                    end = grp[1]
                    if cmd in _TWO_ARG_COMMANDS:
                        m = end
                        while m < len(text) and text[m] in " \t":
                            m += 1
                        grp2 = _balanced_groups(text, m)
                        if grp2 is not None:
                            end = grp2[1]
                    return text[i:end], end
        return text[i:name_end], name_end
    # Single non-space char, or a lone \x escape like \% \& \{ \}
    if text[i] == "\\" and i + 1 < len(text):
        return text[i : i + 2], i + 2
    return text[i], i + 1


_TWO_ARG_COMMANDS = {
    "frac",
    "dfrac",
    "tfrac",
    "cfrac",
    "sfrac",
    "nicefrac",
    "binom",
    "dbinom",
    "tbinom",
    "choose",
    "pmod",
    "sqrt",
    "hat",
    "bar",
    "vec",
    "dot",
    "ddot",
    "dddot",
    "ddddot",
    "tilde",
    "widehat",
    "widetilde",
    "widecheck",
    "overline",
    "underline",
    "overbrace",
    "underbrace",
    "overrightarrow",
    "overleftarrow",
    "underrightarrow",
    "underleftarrow",
    "mathbf",
    "mathrm",
    "mathit",
    "mathsf",
    "mathtt",
    "mathbb",
    "mathcal",
    "mathfrak",
    "mathscr",
    "boldsymbol",
    "bm",
    "pmb",
    "emph",
    "text",
    "textrm",
    "textbf",
    "textit",
    "texttt",
    "textsf",
    "mbox",
    "operatorname",
    "mathop",
    "overset",
    "underset",
    "stackrel",
    "substack",
    "cancel",
    "bcancel",
    "xcancel",
    "sout",
    "boxed",
    "fbox",
    "phantom",
    "hphantom",
    "vphantom",
    "color",
    "textcolor",
    "mathcolor",
    "colorbox",
    "tag",
    "label",
    "ref",
    "eqref",
    "not",
    "bmod",
}


_ARG_COMMANDS = {
    "frac",
    "dfrac",
    "tfrac",
    "binom",
    "choose",
    "sqrt",
    "vec",
    "hat",
    "bar",
    "dot",
    "ddot",
    "tilde",
    "overline",
    "underline",
    "widehat",
    "widetilde",
    "overrightarrow",
    "overleftarrow",
    "overleftrightarrow",
    "text",
    "mathrm",
    "mathbf",
    "mathit",
    "mathsf",
    "mathtt",
    "operatorname",
    "textbf",
    "textit",
    "mathop",
    "buildrel",
    "pmod",
    "bmod",
}


def _strip_layout_directives(body: str) -> str:
    """Drop ``\\hline``/``\\cline{}``/``\\noalign{}`` rows without eating ``\\\\``.

    A row break is ``\\\\``; stripping ``\\noalign{...}`` with a leading
    backslash used to consume the second half of that break, gluing two rows
    into one. Protecting the double backslash first keeps the break intact.
    """
    sentinel = "\x00RS\x00"
    body = body.replace("\\\\", sentinel)
    body = re.sub(r"\\?(?:hline\b|cline\{[^{}]*\}|noalign\{(?:[^{}]|\{[^{}]*\})*\})", "", body)
    return body.replace(sentinel, "\\\\")


def _convert_matrices(tex: str) -> str:
    """Render ``\\begin{pmatrix}...\\end{pmatrix}``-style envs as bracketed rows."""

    def repl(m: re.Match) -> str:
        env, body = m.group(1), m.group(2)
        left, right = _MATRIX_BRACKETS[env]
        body = _strip_layout_directives(body)
        rows = []
        for row in _ROW_SEP_RE.split(body):
            cells = [c.strip() for c in row.split("&")]
            if not any(cells):
                continue
            rows.append(", ".join(_convert_math_impl(c) for c in cells))
        if not rows:
            return ""
        return left + "; ".join(rows) + right

    prev = None
    while prev != tex:
        prev = tex
        tex = _MATRIX_ENV_RE.sub(repl, tex)
    return tex


def _convert_cases(tex: str) -> str:
    """Render ``\\begin{cases} expr & if ... \\\\ ... \\end{cases}`` as ``{...}``."""

    def repl(m: re.Match) -> str:
        env, body = m.group(1), m.group(2)
        left, right = {"rcases": ("}", ""), "lcases": ("{", "")}.get(env, ("{", "}"))
        parts = []
        for row in _ROW_SEP_RE.split(body):
            row = row.strip()
            if not row:
                continue
            if "&" in row:
                expr, cond = row.split("&", 1)
                expr = _convert_math_impl(expr.strip())
                cond = _convert_math_impl(cond.replace(r"\mid", "|").strip())
                parts.append(f"{expr} | {cond}" if expr else f"| {cond}")
            else:
                parts.append(_convert_math_impl(row))
        return left + "; ".join(parts) + right if parts else ""

    return _CASES_ENV_RE.sub(repl, tex)


def _convert_arrays(tex: str) -> str:
    """Render ``\\begin{array}{cols}...\\end{array}`` like a bracket-less matrix."""

    def repl(m: re.Match) -> str:
        body = _strip_layout_directives(m.group(2))
        body = re.sub(r"\\multicolumn\{\d+\}\{[^{}]*\}\{([^{}]*)\}", r"\1", body)
        body = re.sub(r"\\multirow\{\d+\}\{[^{}]*\}\{([^{}]*)\}", r"\1", body)
        rows = []
        for row in _ROW_SEP_RE.split(body):
            cells = [c.strip() for c in row.split("&")]
            if not any(cells):
                continue
            rows.append(", ".join(_convert_math_impl(c) for c in cells))
        return "[" + "; ".join(rows) + "]" if rows else ""

    return _ARRAY_ENV_RE.sub(repl, tex)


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


_GENERIC_ENV_RE = re.compile(
    r"\\begin\{(equation\*?|align\*?|aligned|gather\*?|gathered|multline\*?|split|flalign\*?|alignat\*?|alignedat|xalignat\*?|xxalignat\*?|eqnarray\*?|displaymath|math|subequations)\}"
    r"(?:\s*\[[^\]]*\])?(?:\s*\{\d+\}){0,2}"
    r"(.*?)"
    r"\\end\{\1\}",
    re.DOTALL,
)


def _convert_generic_environments(tex: str) -> str:
    def repl(m: re.Match) -> str:
        body = m.group(2)
        rows = []
        for row in _ROW_SEP_RE.split(body.strip()):
            row = row.strip()
            if not row:
                continue
            row = re.sub(r"\\tag\*?\{[^{}]*\}", "", row)
            row = re.sub(r"\\label\{[^{}]*\}", "", row)
            row = re.sub(r"\\nonumber\b|\\notag\b", "", row)
            row = re.sub(r"\\(?:short)?intertext\{([^{}]*)\}", r"\1", row)
            row = re.sub(r"\\shove(?:left|right)\{([^{}]*)\}", r"\1", row)
            row = row.replace("&", " ")
            row = row.strip()
            if row:
                rows.append(_convert_math_impl(row))
        return " ; ".join(rows)

    prev = None
    while prev != tex:
        prev = tex
        tex = _GENERIC_ENV_RE.sub(repl, tex)
    return tex


_THEOREM_ENV_RE = re.compile(
    r"\\begin\{(theorem|lemma|proposition|corollary|definition|remark|example|proof|axiom|conjecture|claim|assumption|notation|question|solution)\}(.*?)\\end\{\1\}",
    re.DOTALL,
)
_QUOTE_ENV_RE = re.compile(r"\\begin\{(quote|quotation|verse)\}(.*?)\\end\{\1\}", re.DOTALL)
_LIST_ENV_RE = re.compile(r"\\begin\{(itemize|enumerate|description)\}(.*?)\\end\{\1\}", re.DOTALL)


def _convert_text_environments(text: str) -> str:
    """Render text-mode environments (theorem-like, lists, quotes) readably."""

    def theorem_repl(m: re.Match) -> str:
        body = m.group(2).strip()
        label = m.group(1).capitalize()
        if m.group(1) == "proof":
            label = "Proof"
        return f"{label}. {body}" if body else label + "."

    def quote_repl(m: re.Match) -> str:
        body = m.group(2).strip("\n")
        return "\n".join("> " + line if line.strip() else ">" for line in body.split("\n"))

    def list_repl(m: re.Match) -> str:
        env, body = m.group(1), m.group(2)
        items = [it.strip() for it in re.split(r"\\item\b", body) if it.strip()]
        out = []
        for i, it in enumerate(items, 1):
            if env == "itemize":
                out.append("- " + it.replace("\n", "\n  "))
            elif env == "enumerate":
                out.append(f"{i}. " + it.replace("\n", "\n   "))
            else:  # description: \item[label] body
                lm = re.match(r"\[([^\]]+)\]\s*(.*)", it, re.DOTALL)
                if lm:
                    out.append(f"{lm.group(1)}: {lm.group(2).strip()}")
                else:
                    out.append("- " + it)
        return "\n" + "\n".join(out) + "\n"

    prev = None
    while prev != text:
        prev = text
        text = _THEOREM_ENV_RE.sub(theorem_repl, text)
        text = _QUOTE_ENV_RE.sub(quote_repl, text)
        text = _LIST_ENV_RE.sub(list_repl, text)
    return text


_MATHBOLD = {}
for _i, _c in enumerate("ABCDEFGHIJKLMNOPQRSTUVWXYZ"):
    _MATHBOLD[_c] = chr(0x1D400 + _i)
for _i, _c in enumerate("abcdefghijklmnopqrstuvwxyz"):
    _MATHBOLD[_c] = chr(0x1D41A + _i)
for _i, _c in enumerate("0123456789"):
    _MATHBOLD[_c] = chr(0x1D7CE + _i)
del _i, _c


def _bold_math(s: str) -> str:
    return "".join(_MATHBOLD.get(c, c) for c in s)


_SYMBOLS = {**GREEK, **OPERATORS}
_WRAP_PLAIN = {
    "text",
    "textrm",
    "textbf",
    "textit",
    "texttt",
    "textsf",
    "mbox",
    "textsc",
    "textsl",
    "textup",
    "emph",
    "mathop",
    "mathrm",
    "mathit",
    "mathsf",
    "mathtt",
    "mathbin",
    "mathrel",
    "mathord",
    "mathopen",
    "mathclose",
    "mathpunct",
    "mathinner",
    "mathnormal",
    "mathclap",
    "mathllap",
    "mathrlap",
}
_WRAP_BOLD = {"mathbf", "boldsymbol", "bm", "pmb"}
_WRAP_ALPHA = {"mathbb", "mathcal", "mathfrak", "mathscr"}
_FRAC_CMDS = {"frac", "dfrac", "tfrac", "cfrac", "sfrac", "nicefrac"}
_BINOM_CMDS = {"binom", "dbinom", "tbinom"}
_ACCENT_MARK = {
    "overrightarrow": "⃗",
    "overleftarrow": "⃖",
    "overleftrightarrow": "⃡",
    "underrightarrow": "⃠",
    "underleftarrow": "⃜",
    "underleftrightarrow": "⃡",
    "widehat": "̂",
    "widetilde": "̃",
    "hat": "̂",
    "bar": "̄",
    "vec": "⃗",
    "dot": "̇",
    "ddot": "̈",
    "dddot": "⃛",
    "ddddot": "⃜",
    "tilde": "̃",
    "overline": "̅",
    "underline": "̲",
    "widecheck": "̌",
    "mathring": "̊",
    "check": "̌",
    "breve": "̆",
    "acute": "́",
    "grave": "̀",
}
_SUFFIX_MARK = {"cancel": "̸", "bcancel": "̸", "xcancel": "̸", "sout": "̶"}
_BOXED = {"boxed", "fbox"}
_INFIX_CMDS = {"choose", "atop", "over"}
_DOT_SKIP = {"left", "right", "middle"}
_DROP_GROUP = {
    "color",
    "noalign",
    "label",
    "ref",
    "eqref",
    "cite",
    "citep",
    "citet",
    "citealp",
    "citeyear",
}
_SPACE_NONE = {"negthinspace", "negmedspace", "negthickspace"}


def _frac_str(a: str, b: str) -> str:
    return f"({a})/({b})" if any(c in a + b for c in "+-**·× ") else f"{a}/{b}"


def _read_groups(s: str, i: int, n: int) -> tuple[list[str], int] | None:
    args = []
    j = i
    for _ in range(n):
        while j < len(s) and s[j] in " \t\n":
            j += 1
        if j >= len(s) or s[j] != "{":
            return None
        grp = _balanced_groups(s, j)
        if grp is None:
            return None
        args.append(grp[0])
        j = grp[1]
    return args, j


def _read_bracket(s: str, i: int) -> tuple[str, int] | None:
    depth = 0
    j = i
    while j < len(s):
        if s[j] == "[":
            depth += 1
        elif s[j] == "]":
            depth -= 1
            if depth == 0:
                return s[i + 1 : j], j + 1
        j += 1
    return None


def _read_one(s: str, i: int) -> tuple[str, int] | None:
    while i < len(s) and s[i] in " \t\n":
        i += 1
    if i >= len(s):
        return None
    if s[i] == "{":
        grp = _balanced_groups(s, i)
        return (grp[0], grp[1]) if grp else None
    if s[i] == "\\" and i + 1 < len(s):
        j = i + 1
        while j < len(s) and s[j].isalpha():
            j += 1
        if j > i + 1:
            return s[i:j], j
        return s[i : i + 2], i + 2
    return s[i], i + 1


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
                            out.append(
                                (_root_prefix(root) if root is not None else "")
                                + "√("
                                + inner
                                + ")"
                            )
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
            operand = None
            end = k
            if k < n and s[k] == "{":
                grp = _balanced_groups(s, k)
                if grp is not None:
                    operand, end = grp[0], grp[1]
            elif k < n:
                c = s[k]
                if c == "\\" and k + 1 < n and s[k + 1].isalpha():
                    m = k + 1
                    while m < n and s[m].isalpha():
                        m += 1
                    operand, end = s[k:m], m
                elif c == "\\" and k + 2 < n:
                    operand, end = s[k : k + 2], k + 2
                elif c.isalnum() or c in "+-":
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
    s = _convert_choose(s, r"\atop", lambda f, s: f"{f}/{s}")
    s = _convert_choose(s, r"\over", lambda f, s: f"{f}/{s}")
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


def preprocess_latex(text: str, unicode: bool | None = None) -> str:
    r"""Convert LaTeX math delimiters in *text* to Unicode, leaving code fences untouched.

    Handles inline ``$...$``, ``\(...\)``, display ``$$...$$``, and ``\[...\]``.
    Math inside fenced code blocks (`` ``` ``) is preserved verbatim.

    Args:
        unicode: If True, convert to Unicode (default behavior). If False, convert to
            ASCII approximations. If None, auto-detect from environment.
    """
    effective_unicode = _unicode_enabled(unicode)

    if "$" not in text and "\\(" not in text and "\\[" not in text and "\\begin{" not in text:
        return text

    def _process_part(part: str) -> str:
        if "\\begin{" in part or "$" in part or "\\(" in part or "\\[" in part:
            # Bare environments (e.g. \begin{matrix}...\end{matrix}) convert too.
            part = _convert_arrays(_convert_cases(_convert_matrices(part)))
            # Bare display-math envs (equation/align/...) and text envs outside
            # math delimiters convert as well.
            part = _convert_generic_environments(part)
            part = _convert_text_environments(part)
            # Unknown envs (figure/table/verbatim/...) lose tags, keep body.
            prev = None
            while prev != part:
                prev = part
                part = _UNKNOWN_ENV_RE.sub(r"\2", part)
        if "$$" in part:
            part = _DISPLAY_DOLLAR_RE.sub(
                lambda m: "\n\n" + _convert_math(m.group(1)) + "\n\n", part
            )
        if "\\[" in part:
            part = _DISPLAY_BRACKET_RE.sub(
                lambda m: "\n\n" + _convert_math(m.group(1)) + "\n\n", part
            )
        if "$" in part:
            part = _INLINE_DOLLAR_RE.sub(lambda m: _convert_math(m.group(1)), part)
        if "\\(" in part:
            part = _INLINE_PAREN_RE.sub(lambda m: _convert_math(m.group(1)), part)
        result = part
        if not effective_unicode:
            result = _ascii_fallback(result)
        return result

    if not _FENCE_RE.search(text):
        m = _FENCE_OPEN_RE.search(text)
        if m:
            # Unclosed fence: everything from the opener on is literal code.
            return _process_part(text[: m.start()]) + text[m.start() :]
        return _process_part(text)

    out = []
    pos = 0
    for m in _FENCE_RE.finditer(text):
        out.append(_process_part(text[pos : m.start()]))
        out.append(m.group(0))
        pos = m.end()
    out.append(_process_part(text[pos:]))
    return "".join(out)
