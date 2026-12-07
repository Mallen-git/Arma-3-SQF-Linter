"""Arity-aware Pratt parser for Arma 3 SQF driven by HEMTT wiki command metadata."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .lexer import Token
from .wiki_db import WikiDatabase


@dataclass
class ParseDiagnostic:
    line: int
    col: int
    end_line: int
    end_col: int
    message: str
    severity: str = "error"
    code: str = "SYN001"


# --- AST Nodes ---


@dataclass
class Node:
    line: int
    col: int
    end_line: int
    end_col: int


@dataclass
class ProgramNode(Node):
    statements: list[Node] = field(default_factory=list)


@dataclass
class BlockNode(Node):
    statements: list[Node] = field(default_factory=list)


@dataclass
class ArrayNode(Node):
    elements: list[Node] = field(default_factory=list)


@dataclass
class LiteralNode(Node):
    kind: str  # "NUMBER" | "STRING"
    value: str


@dataclass
class IdentNode(Node):
    name: str
    is_local: bool = False


@dataclass
class AssignNode(Node):
    target: IdentNode
    value: Node
    is_private: bool = False


@dataclass
class UnaryNode(Node):
    op: str
    op_token: Token
    operand: Node


@dataclass
class BinaryNode(Node):
    op: str
    op_token: Token
    left: Node
    right: Node


@dataclass
class ErrorNode(Node):
    message: str


@dataclass
class ParseResult:
    ast: ProgramNode
    diagnostics: list[ParseDiagnostic]


# Exact SQF binary precedence table
_OP_PRECEDENCE: dict[str, int] = {
    "||": 1,
    "or": 1,
    "&&": 2,
    "and": 2,
    "==": 3,
    "!=": 3,
    "<": 3,
    "<=": 3,
    ">": 3,
    ">=": 3,
    ">>": 4,
    "else": 6,
    "+": 7,
    "-": 7,
    "max": 7,
    "min": 7,
    "*": 8,
    "/": 8,
    "%": 8,
    "mod": 8,
    "atan2": 8,
    "^": 9,
    "#": 10,
}

_UNARY_PREC = 11
_DEFAULT_BINARY_PREC = 5

# Symbolic operators that have unary forms
_UNARY_SYMBOLIC_OPS = {"!", "+", "-"}

# Symbolic operators that have binary forms
_BINARY_SYMBOLIC_OPS = {
    "||", "&&", "==", "!=", "<", "<=", ">", ">=",
    "+", "-", "*", "/", "%", "^", "#", ">>", ":",
}


class SQFParser:
    """Pratt parser for Arma 3 SQF with error recovery."""

    def __init__(self, wiki_db: WikiDatabase, custom_commands: set[str] | None = None) -> None:
        self.wiki_db = wiki_db
        self.custom_commands = {c.lower() for c in (custom_commands or set())}

    def parse(self, tokens: list[Token]) -> ParseResult:
        self.tokens = tokens
        self.pos = 0
        self.diagnostics: list[ParseDiagnostic] = []

        first = self._peek()
        stmts = self._parse_statements(stop_kinds={"EOF"})
        last = self._prev() if self.pos > 0 else first
        prog = ProgramNode(
            line=first.line,
            col=first.col,
            end_line=last.end_line,
            end_col=last.end_col,
            statements=stmts,
        )
        return ParseResult(ast=prog, diagnostics=self.diagnostics)

    # --- Token helpers ---

    def _peek(self, offset: int = 0) -> Token:
        idx = self.pos + offset
        if idx >= len(self.tokens):
            return self.tokens[-1]
        return self.tokens[idx]

    def _prev(self) -> Token:
        if self.pos <= 0:
            return self.tokens[0]
        return self.tokens[self.pos - 1]

    def _advance(self) -> Token:
        tok = self._peek()
        if tok.kind != "EOF":
            self.pos += 1
        return tok

    def _error(self, tok: Token, message: str, code: str = "SYN001") -> None:
        self.diagnostics.append(
            ParseDiagnostic(
                line=tok.line,
                col=tok.col,
                end_line=tok.end_line,
                end_col=tok.end_col,
                message=message,
                severity="error",
                code=code,
            )
        )

    def _synchronize_stmt(self, stop_kinds: set[str]) -> None:
        """Advance until a statement boundary (';' or stop_kinds) for error recovery."""
        while True:
            tok = self._peek()
            if tok.kind == "EOF" or tok.kind in stop_kinds:
                break
            if tok.kind == "SEMI":
                break
            self._advance()

    # --- Command classification ---

    def _cmd_arities(self, ident: str) -> tuple[bool, bool, bool]:
        """Return (is_nular, is_unary, is_binary) for an identifier."""
        low = ident.lower()
        entry = self.wiki_db.get_command(low)
        if entry is not None:
            return entry.is_nular, entry.is_unary, entry.is_binary
        if low in self.custom_commands:
            # Custom commands from .hemtt/commands may be unary/binary/nular; allow permissive
            return True, True, True
        return False, False, False

    def _binary_prec(self, tok: Token) -> int | None:
        if tok.kind == "OP":
            if tok.value in _BINARY_SYMBOLIC_OPS:
                return _OP_PRECEDENCE.get(tok.value, _DEFAULT_BINARY_PREC)
            return None
        if tok.kind == "IDENT":
            _, _, is_bin = self._cmd_arities(tok.value)
            if is_bin:
                return _OP_PRECEDENCE.get(tok.value.lower(), _DEFAULT_BINARY_PREC)
        return None

    # --- Statements ---

    def _parse_statements(self, stop_kinds: set[str]) -> list[Node]:
        stmts: list[Node] = []
        while True:
            while self._peek().kind == "SEMI":
                self._advance()

            tok = self._peek()
            if tok.kind == "EOF":
                break
            if tok.kind in stop_kinds:
                break
            if tok.kind in {"RPAREN", "RBRACKET", "RBRACE"} and tok.kind not in stop_kinds:
                self._error(tok, f"Unmatched '{tok.value}'", "SYN002")
                self._advance()
                continue

            stmt = self._parse_statement(stop_kinds)
            if stmt is not None:
                stmts.append(stmt)

            # After a statement, we expect ';', a stop token, or EOF
            nxt = self._peek()
            if nxt.kind == "SEMI":
                self._advance()
            elif nxt.kind == "EOF" or nxt.kind in stop_kinds:
                continue
            else:
                # Missing semicolon between statements
                self._error(
                    nxt,
                    f"Missing ';' before '{nxt.value}'" if nxt.value else "Missing ';'",
                    "SYN003",
                )
                self._synchronize_stmt(stop_kinds)

        return stmts

    def _parse_statement(self, stop_kinds: set[str]) -> Node | None:
        tok = self._peek()

        # Check `private _var = expr`
        if tok.kind == "IDENT" and tok.value.lower() == "private":
            nxt = self._peek(1)
            nxt2 = self._peek(2)
            if nxt.kind == "IDENT" and nxt2.kind == "OP" and nxt2.value == "=":
                priv_tok = self._advance()
                var_tok = self._advance()
                eq_tok = self._advance()
                if not var_tok.value.startswith("_"):
                    self._error(
                        var_tok,
                        f"Private variable '{var_tok.value}' must start with '_'",
                        "SYN004",
                    )
                val = self._parse_expr_or_error(eq_tok, stop_kinds | {"SEMI"})
                target = IdentNode(
                    var_tok.line, var_tok.col, var_tok.end_line, var_tok.end_col,
                    name=var_tok.value, is_local=var_tok.value.startswith("_"),
                )
                return AssignNode(
                    priv_tok.line, priv_tok.col, val.end_line, val.end_col,
                    target=target, value=val, is_private=True,
                )

        # Check `ident = expr`
        if tok.kind == "IDENT" and self._peek(1).kind == "OP" and self._peek(1).value == "=":
            var_tok = self._advance()
            eq_tok = self._advance()
            # Prevent assigning to reserved SQF commands
            is_nul, is_un, is_bin = self._cmd_arities(var_tok.value)
            if (is_nul or is_un or is_bin) and not var_tok.value.startswith("_"):
                self._error(
                    var_tok,
                    f"Cannot assign to reserved SQF command '{var_tok.value}'",
                    "SYN006",
                )
            val = self._parse_expr_or_error(eq_tok, stop_kinds | {"SEMI"})
            target = IdentNode(
                var_tok.line, var_tok.col, var_tok.end_line, var_tok.end_col,
                name=var_tok.value, is_local=var_tok.value.startswith("_"),
            )
            return AssignNode(
                var_tok.line, var_tok.col, val.end_line, val.end_col,
                target=target, value=val, is_private=False,
            )

        return self._parse_expr(0, stop_kinds | {"SEMI"})

    def _parse_expr_or_error(self, ctx_tok: Token, stop_kinds: set[str]) -> Node:
        nxt = self._peek()
        if nxt.kind == "EOF" or nxt.kind in stop_kinds:
            self._error(ctx_tok, f"Expected expression after '{ctx_tok.value}'", "SYN007")
            return ErrorNode(ctx_tok.line, ctx_tok.col, ctx_tok.end_line, ctx_tok.end_col, "Missing expression")
        return self._parse_expr(0, stop_kinds)

    # --- Expressions (Pratt) ---

    def _parse_expr(self, min_prec: int, stop_kinds: set[str]) -> Node:
        left = self._parse_nud(stop_kinds)

        while True:
            tok = self._peek()
            if tok.kind == "EOF" or tok.kind in stop_kinds:
                break

            # Detect accidental `=` inside an expression (e.g. `if (_a = 1)` or `a = b = 1`)
            if tok.kind == "OP" and tok.value == "=":
                self._error(
                    tok,
                    "Assignment '=' cannot be used inside an expression (did you mean '=='?)",
                    "SYN008",
                )
                self._advance()
                right = self._parse_expr_or_error(tok, stop_kinds)
                left = BinaryNode(
                    left.line, left.col, right.end_line, right.end_col,
                    op="=", op_token=tok, left=left, right=right,
                )
                continue

            prec = self._binary_prec(tok)
            if prec is None or prec < min_prec:
                break

            op_tok = self._advance()
            right = self._parse_expr_or_error_prec(op_tok, prec + 1, stop_kinds)
            left = BinaryNode(
                line=left.line,
                col=left.col,
                end_line=right.end_line,
                end_col=right.end_col,
                op=op_tok.value,
                op_token=op_tok,
                left=left,
                right=right,
            )

        return left

    def _parse_expr_or_error_prec(self, op_tok: Token, min_prec: int, stop_kinds: set[str]) -> Node:
        nxt = self._peek()
        if nxt.kind == "EOF" or nxt.kind in stop_kinds or nxt.kind in {"RPAREN", "RBRACKET", "RBRACE", "COMMA"}:
            self._error(
                op_tok,
                f"Expected right-hand operand for '{op_tok.value}'",
                "SYN009",
            )
            return ErrorNode(op_tok.line, op_tok.col, op_tok.end_line, op_tok.end_col, "Missing operand")
        return self._parse_expr(min_prec, stop_kinds)

    def _parse_nud(self, stop_kinds: set[str]) -> Node:
        tok = self._peek()

        if tok.kind in {"NUMBER", "STRING"}:
            self._advance()
            return LiteralNode(tok.line, tok.col, tok.end_line, tok.end_col, kind=tok.kind, value=tok.value)

        if tok.kind == "LPAREN":
            open_tok = self._advance()
            if self._peek().kind == "RPAREN":
                close_tok = self._advance()
                self._error(open_tok, "Empty parentheses '()' are invalid in SQF", "SYN010")
                return ErrorNode(open_tok.line, open_tok.col, close_tok.end_line, close_tok.end_col, "Empty parens")
            inner = self._parse_expr(0, stop_kinds | {"RPAREN"})
            if self._peek().kind == "RPAREN":
                self._advance()
            else:
                self._error(open_tok, "Unclosed '(' — expected matching ')'", "SYN011")
            return inner

        if tok.kind == "LBRACKET":
            return self._parse_array()

        if tok.kind == "LBRACE":
            return self._parse_block()

        if tok.kind == "OP":
            if tok.value in _UNARY_SYMBOLIC_OPS:
                op_tok = self._advance()
                operand = self._parse_expr_or_error_prec(op_tok, _UNARY_PREC, stop_kinds)
                return UnaryNode(
                    op_tok.line, op_tok.col, operand.end_line, operand.end_col,
                    op=op_tok.value, op_token=op_tok, operand=operand,
                )
            self._advance()
            self._error(tok, f"Unexpected operator '{tok.value}' (missing left operand)", "SYN012")
            return ErrorNode(tok.line, tok.col, tok.end_line, tok.end_col, f"Unexpected '{tok.value}'")

        if tok.kind == "IDENT":
            self._advance()
            is_nul, is_un, is_bin = self._cmd_arities(tok.value)
            if is_un:
                # For permissive custom commands that may be nular or unary, only parse an
                # operand when the next token can actually start a prefix expression.
                if is_nul:
                    nxt = self._peek()
                    nxt_is_stopper = (
                        nxt.kind in {"EOF", "SEMI", "RPAREN", "RBRACKET", "RBRACE", "COMMA"}
                        or (
                            self._binary_prec(nxt) is not None
                            and not (nxt.kind == "IDENT" and self._cmd_arities(nxt.value)[1])
                        )
                    )
                    if nxt_is_stopper:
                        return IdentNode(
                            tok.line, tok.col, tok.end_line, tok.end_col,
                            name=tok.value, is_local=tok.value.startswith("_"),
                        )
                # Unary command (or Unary+Binary in prefix position)
                operand = self._parse_expr_or_error_prec(tok, _UNARY_PREC, stop_kinds)
                return UnaryNode(
                    tok.line, tok.col, operand.end_line, operand.end_col,
                    op=tok.value, op_token=tok, operand=operand,
                )
            if is_bin and not is_nul:
                self._error(
                    tok,
                    f"Binary command '{tok.value}' is missing a left-hand operand",
                    "SYN013",
                )
                return ErrorNode(tok.line, tok.col, tok.end_line, tok.end_col, "Missing left operand")

            return IdentNode(
                tok.line, tok.col, tok.end_line, tok.end_col,
                name=tok.value, is_local=tok.value.startswith("_"),
            )

        # Fallback for unexpected token
        self._advance()
        self._error(tok, f"Unexpected token '{tok.value or tok.kind}'", "SYN014")
        return ErrorNode(tok.line, tok.col, tok.end_line, tok.end_col, "Unexpected token")

    def _parse_array(self) -> ArrayNode:
        open_tok = self._advance()  # '['
        elements: list[Node] = []

        while True:
            tok = self._peek()
            if tok.kind == "RBRACKET":
                close_tok = self._advance()
                return ArrayNode(
                    open_tok.line, open_tok.col, close_tok.end_line, close_tok.end_col,
                    elements=elements,
                )
            if tok.kind == "EOF":
                self._error(open_tok, "Unclosed '[' — expected matching ']'", "SYN015")
                last = self._prev()
                return ArrayNode(
                    open_tok.line, open_tok.col, last.end_line, last.end_col,
                    elements=elements,
                )
            if tok.kind in {"RBRACE", "RPAREN"}:
                self._error(open_tok, f"Unclosed '[' before '{tok.value}'", "SYN015")
                return ArrayNode(
                    open_tok.line, open_tok.col, tok.end_line, tok.end_col,
                    elements=elements,
                )

            elem = self._parse_expr(0, {"COMMA", "RBRACKET", "SEMI", "RBRACE", "RPAREN"})
            elements.append(elem)

            nxt = self._peek()
            if nxt.kind == "COMMA":
                comma_tok = self._advance()
                if self._peek().kind == "RBRACKET":
                    self._error(comma_tok, "Trailing comma in array literal is invalid in SQF", "SYN016")
            elif nxt.kind == "RBRACKET":
                continue
            else:
                self._error(
                    nxt,
                    f"Expected ',' or ']' in array literal, found '{nxt.value or nxt.kind}'",
                    "SYN017",
                )
                # Recover to ',' or ']'
                while self._peek().kind not in {"COMMA", "RBRACKET", "EOF", "SEMI", "RBRACE"}:
                    self._advance()
                if self._peek().kind == "COMMA":
                    self._advance()
                elif self._peek().kind in {"SEMI", "RBRACE"}:
                    return ArrayNode(
                        open_tok.line, open_tok.col, nxt.end_line, nxt.end_col,
                        elements=elements,
                    )

    def _parse_block(self) -> BlockNode:
        open_tok = self._advance()  # '{'
        stmts = self._parse_statements(stop_kinds={"RBRACE"})
        if self._peek().kind == "RBRACE":
            close_tok = self._advance()
            return BlockNode(
                open_tok.line, open_tok.col, close_tok.end_line, close_tok.end_col,
                statements=stmts,
            )
        self._error(open_tok, "Unclosed '{' — expected matching '}'", "SYN018")
        last = self._prev()
        return BlockNode(
            open_tok.line, open_tok.col, last.end_line, last.end_col,
            statements=stmts,
        )
