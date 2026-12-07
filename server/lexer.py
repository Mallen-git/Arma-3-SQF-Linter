"""SQF tokenizer with exact source positions, two-word commands, and error detection."""

from __future__ import annotations

from dataclasses import dataclass

from .wiki_db import WikiDatabase


@dataclass
class Token:
    kind: str  # IDENT, NUMBER, STRING, OP, LPAREN, RPAREN, LBRACKET, RBRACKET, LBRACE, RBRACE, COMMA, SEMI, EOF
    value: str
    line: int      # 0-based
    col: int       # 0-based
    end_line: int  # 0-based
    end_col: int   # 0-based


@dataclass
class LexerDiagnostic:
    line: int
    col: int
    end_line: int
    end_col: int
    message: str
    severity: str = "error"
    code: str = "LEX001"


@dataclass
class LexResult:
    tokens: list[Token]
    diagnostics: list[LexerDiagnostic]


_TWO_CHAR_OPS = {"==", "!=", "<=", ">=", "&&", "||", ">>"}
_ONE_CHAR_OPS = set("+-*/%^<>!=:#")


class SQFLexer:
    """Lexes preprocessed SQF text into tokens mapped back to original file locations."""

    def __init__(self, wiki_db: WikiDatabase | None = None) -> None:
        self.two_word_prefixes = wiki_db.two_word_prefixes if wiki_db else {"diag", "buldozer"}
        self.two_word_commands = wiki_db.two_word_commands if wiki_db else {}

    def tokenize(
        self, text: str, line_map: list[tuple[int, int]] | None = None
    ) -> LexResult:
        tokens: list[Token] = []
        diagnostics: list[LexerDiagnostic] = []
        n = len(text)
        i = 0

        def pos_of(idx: int) -> tuple[int, int]:
            if line_map and 0 <= idx < len(line_map):
                return line_map[idx]
            if line_map and line_map:
                last_l, last_c = line_map[-1]
                return last_l, last_c
            # Fallback direct calculation
            prefix = text[:idx]
            line = prefix.count("\n")
            last_nl = prefix.rfind("\n")
            col = idx if last_nl == -1 else idx - last_nl - 1
            return line, col

        def end_pos_of(start_idx: int, end_idx: int) -> tuple[int, int]:
            if end_idx <= start_idx:
                l, c = pos_of(start_idx)
                return l, c + 1
            l, c = pos_of(end_idx - 1)
            return l, c + 1

        while i < n:
            ch = text[i]

            if ch in " \t\r\n":
                i += 1
                continue

            # Line comment //
            if ch == "/" and i + 1 < n and text[i + 1] == "/":
                nl = text.find("\n", i + 2)
                i = n if nl == -1 else nl + 1
                continue

            # Block comment /* ... */
            if ch == "/" and i + 1 < n and text[i + 1] == "*":
                close = text.find("*/", i + 2)
                if close == -1:
                    sl, sc = pos_of(i)
                    diagnostics.append(
                        LexerDiagnostic(
                            sl, sc, sl, sc + 2,
                            "Unterminated block comment '/*'",
                            "error",
                            "LEX001",
                        )
                    )
                    break
                i = close + 2
                continue

            # String literals "..." or '...' (SQF escapes via doubled quote "" or '')
            if ch in ('"', "'"):
                quote = ch
                start = i
                i += 1
                closed = False
                while i < n:
                    if text[i] == quote:
                        if i + 1 < n and text[i + 1] == quote:
                            i += 2
                            continue
                        i += 1
                        closed = True
                        break
                    i += 1
                sl, sc = pos_of(start)
                if not closed:
                    diagnostics.append(
                        LexerDiagnostic(
                            sl, sc, sl, sc + 1,
                            f"Unterminated string literal ({quote}...{quote})",
                            "error",
                            "LEX002",
                        )
                    )
                    el, ec = end_pos_of(start, n)
                    tokens.append(Token("STRING", text[start:n], sl, sc, el, ec))
                    break
                el, ec = end_pos_of(start, i)
                tokens.append(Token("STRING", text[start:i], sl, sc, el, ec))
                continue

            # Numbers: 0xHEX, $HEX, decimal/float/scientific
            if ch == "$" and i + 1 < n and text[i + 1] in "0123456789abcdefABCDEF":
                start = i
                i += 1
                while i < n and text[i] in "0123456789abcdefABCDEF":
                    i += 1
                sl, sc = pos_of(start)
                el, ec = end_pos_of(start, i)
                tokens.append(Token("NUMBER", text[start:i], sl, sc, el, ec))
                continue

            if ch.isdigit() or (ch == "." and i + 1 < n and text[i + 1].isdigit()):
                start = i
                if ch == "0" and i + 1 < n and text[i + 1] in "xX":
                    i += 2
                    hex_start = i
                    while i < n and text[i] in "0123456789abcdefABCDEF":
                        i += 1
                    if i == hex_start:
                        sl, sc = pos_of(start)
                        diagnostics.append(
                            LexerDiagnostic(sl, sc, sl, sc + 2, "Invalid hexadecimal literal", "error", "LEX003")
                        )
                else:
                    while i < n and text[i].isdigit():
                        i += 1
                    if i < n and text[i] == "." and (i + 1 >= n or text[i + 1] != "."):
                        i += 1
                        while i < n and text[i].isdigit():
                            i += 1
                    if i < n and text[i] in "eE":
                        exp_pos = i
                        i += 1
                        if i < n and text[i] in "+-":
                            i += 1
                        if i < n and text[i].isdigit():
                            while i < n and text[i].isdigit():
                                i += 1
                        else:
                            i = exp_pos
                sl, sc = pos_of(start)
                el, ec = end_pos_of(start, i)
                tokens.append(Token("NUMBER", text[start:i], sl, sc, el, ec))
                continue

            # Identifiers & variables (_foo, player, BIS_fnc_foo)
            if ch.isalpha() or ch == "_":
                start = i
                i += 1
                while i < n and (text[i].isalnum() or text[i] == "_"):
                    i += 1
                val = text[start:i]
                sl, sc = pos_of(start)
                el, ec = end_pos_of(start, i)

                # Merge two-word SQF commands like `diag log` or `buldozer enableRoadDiag`
                if val.lower() in self.two_word_prefixes:
                    j = i
                    while j < n and text[j] in " \t":
                        j += 1
                    if j < n and (text[j].isalpha() or text[j] == "_"):
                        k = j
                        while k < n and (text[k].isalnum() or text[k] == "_"):
                            k += 1
                        second = text[j:k]
                        if (val.lower(), second.lower()) in self.two_word_commands:
                            i = k
                            el, ec = end_pos_of(start, i)
                            tokens.append(Token("IDENT", f"{val} {second}", sl, sc, el, ec))
                            continue

                tokens.append(Token("IDENT", val, sl, sc, el, ec))
                continue

            # Delimiters
            sl, sc = pos_of(i)
            if ch == "(":
                tokens.append(Token("LPAREN", ch, sl, sc, sl, sc + 1))
                i += 1
                continue
            if ch == ")":
                tokens.append(Token("RPAREN", ch, sl, sc, sl, sc + 1))
                i += 1
                continue
            if ch == "[":
                tokens.append(Token("LBRACKET", ch, sl, sc, sl, sc + 1))
                i += 1
                continue
            if ch == "]":
                tokens.append(Token("RBRACKET", ch, sl, sc, sl, sc + 1))
                i += 1
                continue
            if ch == "{":
                tokens.append(Token("LBRACE", ch, sl, sc, sl, sc + 1))
                i += 1
                continue
            if ch == "}":
                tokens.append(Token("RBRACE", ch, sl, sc, sl, sc + 1))
                i += 1
                continue
            if ch == ",":
                tokens.append(Token("COMMA", ch, sl, sc, sl, sc + 1))
                i += 1
                continue
            if ch == ";":
                tokens.append(Token("SEMI", ch, sl, sc, sl, sc + 1))
                i += 1
                continue

            # Two-char operators
            if i + 1 < n and text[i : i + 2] in _TWO_CHAR_OPS:
                op = text[i : i + 2]
                tokens.append(Token("OP", op, sl, sc, sl, sc + 2))
                i += 2
                continue

            # One-char operators
            if ch in _ONE_CHAR_OPS:
                tokens.append(Token("OP", ch, sl, sc, sl, sc + 1))
                i += 1
                continue

            # Unexpected character
            diagnostics.append(
                LexerDiagnostic(
                    sl, sc, sl, sc + 1,
                    f"Unexpected character '{ch}'",
                    "error",
                    "LEX004",
                )
            )
            i += 1

        eof_line, eof_col = pos_of(n) if n > 0 else (0, 0)
        tokens.append(Token("EOF", "", eof_line, eof_col, eof_line, eof_col))
        return LexResult(tokens=tokens, diagnostics=diagnostics)
