"""Safe declarative FormulaAST parser & complexity validator for RBI-4.

Zero eval(), exec(), compile(), SQL execution, imports, lambdas, or attribute traversal.
Parses formulas strictly into typed frozen AST nodes validated against FormulaComplexityLimits.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Final

from workora_engine.core.exceptions import DataError, ErrorCode, ProcessingError, SecurityError
from workora_engine.services.reporting.metric_models import FormulaComplexityLimits

ALLOWED_AGG_FUNCTIONS: Final[frozenset[str]] = frozenset(
    {"SUM", "COUNT", "COUNT_DISTINCT", "MIN", "MAX", "AVG"}
)
ALLOWED_COND_FUNCTIONS: Final[frozenset[str]] = frozenset({"IF", "CASE", "COALESCE", "NULLIF"})
ALLOWED_SPECIAL_FUNCTIONS: Final[frozenset[str]] = frozenset({"METRIC"})
ALLOWED_FUNCTIONS: Final[frozenset[str]] = (
    ALLOWED_AGG_FUNCTIONS | ALLOWED_COND_FUNCTIONS | ALLOWED_SPECIAL_FUNCTIONS
)
_BLOCKED_SECURITY_TOKENS: Final[tuple[str, ...]] = (
    "__",
    "import ",
    "exec(",
    "eval(",
    "compile(",
    "open(",
    "lambda",
    "getattr",
    "setattr",
    "delattr",
    "globals(",
    "locals(",
    "os.",
    "sys.",
    "subprocess",
    ";",
    "--",
    "/*",
    "*/",
    "drop ",
    "delete ",
    "insert ",
    "update ",
    "select ",
    "union ",
)
_TOKEN_RE: Final[re.Pattern[str]] = re.compile(
    r"""
    (?P<WS>\s+)
    |(?P<NUM>[0-9]+(?:\.[0-9]+)?)
    |(?P<STR>"[^"\\]*"|'[^'\\]*')
    |(?P<OP>==|!=|>=|<=|[+\-*/%().,<>])
    |(?P<IDENT>[A-Za-z_][A-Za-z0-9_]*)
    |(?P<BAD>.)
    """,
    re.VERBOSE,
)


@dataclass(frozen=True, slots=True)
class LiteralNode:
    value_type: str  # "DECIMAL" / "STRING" / "BOOL" / "NULL"
    raw: str


@dataclass(frozen=True, slots=True)
class FieldRefNode:
    dataset_name: str | None
    field_name: str


@dataclass(frozen=True, slots=True)
class MetricRefNode:
    metric_name: str
    version: str | None = None


@dataclass(frozen=True, slots=True)
class UnaryOpNode:
    operator: str  # "NEG" / "NOT"
    operand: FormulaNode


@dataclass(frozen=True, slots=True)
class BinaryOpNode:
    operator: str  # ADD/SUBTRACT/MULTIPLY/DIVIDE/MODULO/AND/OR/cmp
    left: FormulaNode
    right: FormulaNode


@dataclass(frozen=True, slots=True)
class FunctionCallNode:
    name: str
    args: tuple[FormulaNode, ...]


FormulaNode = (
    LiteralNode | FieldRefNode | MetricRefNode | UnaryOpNode | BinaryOpNode | FunctionCallNode
)


@dataclass(frozen=True, slots=True)
class ParsedFormula:
    root: FormulaNode
    depth: int
    operator_count: int
    field_refs: tuple[FieldRefNode, ...]
    metric_refs: tuple[MetricRefNode, ...]
    has_division: bool


def _tokenize(expr: str) -> list[tuple[str, str]]:
    tokens: list[tuple[str, str]] = []
    for match in _TOKEN_RE.finditer(expr):
        kind = match.lastgroup
        val = match.group()
        if kind == "WS":
            continue
        if kind == "BAD":
            raise SecurityError(
                f"Disallowed character {val!r} in metric formula.",
                code=ErrorCode.UNSAFE_EXPRESSION_REJECTED,
                customer_message="Formula contains disallowed characters or syntax.",
            )
        if kind is None:
            continue
        tokens.append((kind, val))
    return tokens


class _Parser:
    """Strict recursive-descent parser for declarative metric formulas."""

    def __init__(self, tokens: list[tuple[str, str]]) -> None:
        self._toks = tokens
        self._pos = 0

    def _peek(self) -> tuple[str, str] | None:
        return self._toks[self._pos] if self._pos < len(self._toks) else None

    def _consume(self) -> tuple[str, str]:
        tok = self._toks[self._pos]
        self._pos += 1
        return tok

    def _expect(self, kind: str, val: str | None = None) -> tuple[str, str]:
        tok = self._peek()
        if tok is None or tok[0] != kind or (val is not None and tok[1] != val):
            raise DataError(
                f"Unexpected token {tok!r} in formula; expected ({kind}, {val}).",
                code=ErrorCode.METRIC_FORMULA_INVALID,
                customer_message="Formula syntax is invalid.",
            )
        return self._consume()

    def parse(self) -> FormulaNode:
        if not self._toks:
            raise DataError(
                "Formula expression must not be empty.",
                code=ErrorCode.METRIC_FORMULA_INVALID,
            )
        node = self._parse_or()
        if self._pos != len(self._toks):
            raise DataError(
                f"Unexpected trailing token {self._toks[self._pos]!r} in formula.",
                code=ErrorCode.METRIC_FORMULA_INVALID,
            )
        return node

    def _parse_or(self) -> FormulaNode:
        left = self._parse_and()
        while (tok := self._peek()) is not None and tok[0] == "IDENT" and tok[1].upper() == "OR":
            self._consume()
            left = BinaryOpNode("OR", left, self._parse_and())
        return left

    def _parse_and(self) -> FormulaNode:
        left = self._parse_not()
        while (tok := self._peek()) is not None and tok[0] == "IDENT" and tok[1].upper() == "AND":
            self._consume()
            left = BinaryOpNode("AND", left, self._parse_not())
        return left

    def _parse_not(self) -> FormulaNode:
        tok = self._peek()
        if tok is not None and tok[0] == "IDENT" and tok[1].upper() == "NOT":
            self._consume()
            return UnaryOpNode("NOT", self._parse_not())
        return self._parse_cmp()

    def _parse_cmp(self) -> FormulaNode:
        left = self._parse_add()
        cmp_map = {
            "==": "EQUAL",
            "!=": "NOT_EQUAL",
            ">": "GREATER_THAN",
            "<": "LESS_THAN",
            ">=": "GREATER_OR_EQUAL",
            "<=": "LESS_OR_EQUAL",
        }
        tok = self._peek()
        if tok is not None and tok[0] == "OP" and tok[1] in cmp_map:
            self._consume()
            return BinaryOpNode(cmp_map[tok[1]], left, self._parse_add())
        return left

    def _parse_add(self) -> FormulaNode:
        left = self._parse_mul()
        while (tok := self._peek()) is not None and tok[0] == "OP" and tok[1] in {"+", "-"}:
            self._consume()
            op = "ADD" if tok[1] == "+" else "SUBTRACT"
            left = BinaryOpNode(op, left, self._parse_mul())
        return left

    def _parse_mul(self) -> FormulaNode:
        left = self._parse_unary()
        op_map = {"*": "MULTIPLY", "/": "DIVIDE", "%": "MODULO"}
        while (tok := self._peek()) is not None and tok[0] == "OP" and tok[1] in op_map:
            self._consume()
            left = BinaryOpNode(op_map[tok[1]], left, self._parse_unary())
        return left

    def _parse_unary(self) -> FormulaNode:
        tok = self._peek()
        if tok is not None and tok[0] == "OP" and tok[1] == "-":
            self._consume()
            return UnaryOpNode("NEG", self._parse_unary())
        return self._parse_primary()

    def _parse_primary(self) -> FormulaNode:
        tok = self._peek()
        if tok is None:
            raise DataError(
                "Unexpected end of formula expression.",
                code=ErrorCode.METRIC_FORMULA_INVALID,
            )
        kind, val = tok
        if kind == "NUM":
            self._consume()
            return LiteralNode("DECIMAL", val)
        if kind == "STR":
            self._consume()
            return LiteralNode("STRING", val[1:-1])
        if kind == "OP" and val == "(":
            self._consume()
            inner = self._parse_or()
            self._expect("OP", ")")
            return inner
        if kind == "IDENT":
            self._consume()
            upper = val.upper()
            if upper in {"TRUE", "FALSE"}:
                return LiteralNode("BOOL", upper)
            if upper == "NULL":
                return LiteralNode("NULL", "NULL")
            nxt = self._peek()
            # Function call?
            if nxt is not None and nxt == ("OP", "("):
                if upper not in ALLOWED_FUNCTIONS:
                    raise SecurityError(
                        f"Unsupported or disallowed function '{val}' in formula.",
                        code=ErrorCode.UNSAFE_EXPRESSION_REJECTED,
                        customer_message=f"Function '{val}' is not allowed in metric formulas.",
                    )
                self._consume()
                args: list[FormulaNode] = []
                if self._peek() != ("OP", ")"):
                    while True:
                        args.append(self._parse_or())
                        if self._peek() == ("OP", ","):
                            self._consume()
                            continue
                        break
                self._expect("OP", ")")
                if upper == "METRIC":
                    if (
                        not args
                        or not isinstance(args[0], LiteralNode)
                        or args[0].value_type != "STRING"
                    ):
                        raise DataError(
                            "METRIC() requires a quoted metric name string literal.",
                            code=ErrorCode.METRIC_FORMULA_INVALID,
                        )
                    ver: str | None = None
                    if len(args) >= 2:
                        if not isinstance(args[1], LiteralNode) or args[1].value_type != "STRING":
                            raise DataError(
                                "METRIC() optional second argument must be a SemVer string.",
                                code=ErrorCode.METRIC_FORMULA_INVALID,
                            )
                        ver = args[1].raw
                    if len(args) > 2:
                        raise DataError(
                            "METRIC() accepts at most 2 arguments (name, optional version).",
                            code=ErrorCode.METRIC_FORMULA_INVALID,
                        )
                    return MetricRefNode(metric_name=args[0].raw, version=ver)
                _validate_function_arity(upper, args)
                return FunctionCallNode(name=upper, args=tuple(args))

            # Field reference (optional single dataset prefix: dataset.field).
            if nxt == ("OP", "."):
                self._consume()
                _tk2, field_part = self._expect("IDENT")
                if self._peek() == ("OP", "."):
                    raise SecurityError(
                        "Nested attribute traversal is rejected in metric formulas.",
                        code=ErrorCode.UNSAFE_EXPRESSION_REJECTED,
                    )
                return FieldRefNode(dataset_name=val, field_name=field_part)
            return FieldRefNode(dataset_name=None, field_name=val)

        raise DataError(
            f"Invalid token {tok!r} in formula.",
            code=ErrorCode.METRIC_FORMULA_INVALID,
        )


def _validate_function_arity(name: str, args: list[FormulaNode]) -> None:
    if name in ALLOWED_AGG_FUNCTIONS and len(args) != 1:
        raise DataError(
            f"{name}() requires exactly 1 argument.",
            code=ErrorCode.METRIC_FORMULA_INVALID,
        )
    if name == "IF" and len(args) != 3:
        raise DataError(
            "IF() requires exactly 3 arguments (condition, then, else).",
            code=ErrorCode.METRIC_FORMULA_INVALID,
        )
    if name == "NULLIF" and len(args) != 2:
        raise DataError(
            "NULLIF() requires exactly 2 arguments.",
            code=ErrorCode.METRIC_FORMULA_INVALID,
        )
    if name == "COALESCE" and len(args) < 2:
        raise DataError(
            "COALESCE() requires at least 2 arguments.",
            code=ErrorCode.METRIC_FORMULA_INVALID,
        )
    if name == "CASE" and (len(args) < 3 or len(args) % 2 == 0):
        raise DataError(
            "CASE() requires odd arity >= 3: (cond1, val1, ..., default).",
            code=ErrorCode.METRIC_FORMULA_INVALID,
        )


def _inspect_ast(
    root: FormulaNode,
) -> tuple[int, int, list[FieldRefNode], list[MetricRefNode], bool]:
    """Iteratively compute AST depth, operator count, field/metric refs & division flag."""
    stack: list[tuple[FormulaNode, int]] = [(root, 1)]
    max_depth = 0
    op_count = 0
    fields: list[FieldRefNode] = []
    metrics: list[MetricRefNode] = []
    has_div = False

    while stack:
        node, depth = stack.pop()
        if depth > max_depth:
            max_depth = depth
        if isinstance(node, FieldRefNode):
            fields.append(node)
        elif isinstance(node, MetricRefNode):
            metrics.append(node)
        elif isinstance(node, UnaryOpNode):
            op_count += 1
            stack.append((node.operand, depth + 1))
        elif isinstance(node, BinaryOpNode):
            op_count += 1
            if node.operator in {"DIVIDE", "MODULO"}:
                has_div = True
            stack.append((node.right, depth + 1))
            stack.append((node.left, depth + 1))
        elif isinstance(node, FunctionCallNode):
            op_count += 1
            for arg in reversed(node.args):
                stack.append((arg, depth + 1))
    return max_depth, op_count, fields, metrics, has_div


def parse_formula(
    expression: str,
    *,
    limits: FormulaComplexityLimits | None = None,
) -> ParsedFormula:
    """Safely parse & enforce security/complexity bounds on a metric formula expression."""
    lim = limits if limits is not None else FormulaComplexityLimits()
    if not isinstance(expression, str) or not expression.strip():
        raise DataError(
            "Formula expression must be a non-empty string.",
            code=ErrorCode.METRIC_FORMULA_INVALID,
        )
    if len(expression) > lim.max_formula_length:
        raise ProcessingError(
            f"Formula length {len(expression)} exceeds max_formula_length "
            f"({lim.max_formula_length}).",
            code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
        )
    lowered = expression.casefold()
    for bad in _BLOCKED_SECURITY_TOKENS:
        if bad in lowered:
            raise SecurityError(
                f"Disallowed token {bad!r} detected in formula expression.",
                code=ErrorCode.UNSAFE_EXPRESSION_REJECTED,
                customer_message="Formula contains unsafe or disallowed syntax.",
            )

    tokens = _tokenize(expression)
    root = _Parser(tokens).parse()
    depth, ops, fields, metrics, has_div = _inspect_ast(root)

    if depth > lim.max_ast_depth:
        raise ProcessingError(
            f"Formula AST depth {depth} exceeds max_ast_depth ({lim.max_ast_depth}).",
            code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
        )
    if ops > lim.max_operators:
        raise ProcessingError(
            f"Formula operator count {ops} exceeds max_operators ({lim.max_operators}).",
            code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
        )
    if len(metrics) > lim.max_metric_references:
        raise ProcessingError(
            f"Metric references ({len(metrics)}) exceed max_metric_references "
            f"({lim.max_metric_references}).",
            code=ErrorCode.RESOURCE_LIMIT_EXCEEDED,
        )
    return ParsedFormula(
        root=root,
        depth=depth,
        operator_count=ops,
        field_refs=tuple(fields),
        metric_refs=tuple(metrics),
        has_division=has_div,
    )
