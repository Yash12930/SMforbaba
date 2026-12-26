"""Excel-style formula language: tokenizer, parser (to a small AST) and value coercions.

Supported: numbers, "strings", TRUE/FALSE, cell refs (A1), ranges (A1:B5), function calls,
+ - * / ^ & (concat), = <> < > <= >= comparisons, unary minus and postfix %.
Text needs no quotes where a function takes a name, an interval or a choice (LTP(NIFTY FUT), SMA(NIFTY, 15m, 20)), nor
does a clock time (15:15) or a date (2026-12-29). Quoted, all mean the same.
"""
from __future__ import annotations

import re
from typing import Any

COLS = "ABCDEFGHIJKL"
ROWS = 50


class SheetError(Exception):
    """An Excel-style error value (#VALUE!, #N/A ...). Raised while evaluating, stored as a cell's value."""

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code


# -- cell addresses -----------------------------------------------------------
CELL_RE = re.compile(r"^([A-Z]{1,2})(\d+)$")


def parse_addr(addr: str) -> tuple[int, int]:
    m = CELL_RE.match(addr.upper())
    if not m:
        raise SheetError("#REF!", f"bad cell reference {addr}")
    col = 0
    for ch in m.group(1):
        col = col * 26 + (ord(ch) - 64)
    return col - 1, int(m.group(2)) - 1


def make_addr(col: int, row: int) -> str:
    return f"{COLS[col]}{row + 1}"


def valid_addr(addr: str) -> bool:
    try:
        c, r = parse_addr(addr)
    except SheetError:
        return False
    return 0 <= c < len(COLS) and 0 <= r < ROWS


def expand_range(a: str, b: str) -> list[str]:
    c1, r1 = parse_addr(a)
    c2, r2 = parse_addr(b)
    out = []
    for r in range(min(r1, r2), max(r1, r2) + 1):
        for c in range(min(c1, c2), max(c1, c2) + 1):
            if c >= len(COLS) or r >= ROWS:
                raise SheetError("#REF!", f"{a}:{b} is outside the sheet")
            out.append(make_addr(c, r))
    return out


# -- tokenizer ----------------------------------------------------------------
TOKEN_RE = re.compile(r"""
    (?P<ws>\s+)
  | (?P<date>\d{4}-\d\d-\d\d(?!\d))
  | (?P<clock>(?:[01]?\d|2[0-3]):[0-5]\d(?::[0-5]\d)?(?![\d:]))
  | (?P<num>\d+\.\d*|\.\d+|\d+)
  | (?P<str>"(?:[^"]|"")*")
  | (?P<name>[A-Za-z_][A-Za-z0-9_.]*)
  | (?P<op><=|>=|<>|[-+*/^&=<>%(),:])
""", re.VERBOSE)


def tokenize(src: str, at: list[int] | None = None) -> list[tuple[str, Any]]:
    """at: gets each token's position in src."""
    toks, pos = [], 0
    at = [] if at is None else at
    while pos < len(src):
        m = TOKEN_RE.match(src, pos)
        if not m:
            raise SheetError("#SYNTAX!", f"unexpected '{src[pos]}' at position {pos + 1}")
        pos = m.end()
        kind = m.lastgroup
        text = m.group()
        if kind == "ws":
            continue
        at.append(m.start())
        if kind == "num":
            toks.append(("num", float(text)))
        elif kind in ("date", "clock"):
            toks.append(("str", text))
        elif kind == "str":
            toks.append(("str", text[1:-1].replace('""', '"')))
        elif kind == "name":
            toks.append(("name", text.upper()))
        else:
            toks.append(("op", text))
    toks.append(("end", None))
    at.append(len(src))
    return toks


# -- parser (precedence climbing) -------------------------------------------------
# AST nodes: ("num", v) ("str", s) ("bool", b) ("cell", addr) ("range", a, b)
#            ("call", NAME, [args], site) ("bin", op, l, r) ("neg", x) ("pct", x)
COMPARE = ("=", "<>", "<", ">", "<=", ">=")


class Parser:
    def __init__(self, src: str, is_text=lambda fn, n: False) -> None:
        self.src, self.at, self.is_text = src, [], is_text
        self.toks = tokenize(src, self.at)
        self.i = 0
        self.sites = 0  # numbering of call sites, used by stateful functions like CROSSUP

    def peek(self, k: int = 0):
        return self.toks[self.i + k]

    def take(self):
        t = self.toks[self.i]
        self.i += 1
        return t

    def expect(self, op: str) -> None:
        t = self.take()
        if t != ("op", op):
            raise SheetError("#SYNTAX!", f"expected '{op}'")

    def parse(self):
        node = self.compare()
        if self.peek()[0] != "end":
            raise SheetError("#SYNTAX!", f"unexpected '{self.peek()[1]}'")
        return node

    def compare(self):
        node = self.concat()
        while self.peek()[0] == "op" and self.peek()[1] in COMPARE:
            op = self.take()[1]
            node = ("bin", op, node, self.concat())
        return node

    def concat(self):
        node = self.additive()
        while self.peek() == ("op", "&"):
            self.take()
            node = ("bin", "&", node, self.additive())
        return node

    def additive(self):
        node = self.term()
        while self.peek()[0] == "op" and self.peek()[1] in "+-":
            op = self.take()[1]
            node = ("bin", op, node, self.term())
        return node

    def term(self):
        node = self.power()
        while self.peek()[0] == "op" and self.peek()[1] in "*/":
            op = self.take()[1]
            node = ("bin", op, node, self.power())
        return node

    def power(self):
        node = self.unary()
        while self.peek() == ("op", "^"):
            self.take()
            node = ("bin", "^", node, self.unary())
        return node

    def unary(self):
        if self.peek() == ("op", "-"):
            self.take()
            return ("neg", self.unary())
        if self.peek() == ("op", "+"):
            self.take()
            return self.unary()
        node = self.primary()
        while self.peek() == ("op", "%"):
            self.take()
            node = ("pct", node)
        return node

    def arg(self, fn: str, n: int):
        """One argument. Where the function takes text, all of it up to the , or ) is that text, unless it is quoted,
        in brackets or a function."""
        first = self.peek()
        if (not self.is_text(fn, n) or first[0] in ("str", "end") or first in (("op", "("), ("op", ")"), ("op", ","))
                or (first[0] == "name" and self.peek(1) == ("op", "("))):
            return self.compare()
        start = self.at[self.i]
        while self.peek()[0] != "end" and self.peek() not in (("op", "("), ("op", ")"), ("op", ",")):
            self.take()
        return ("str", self.src[start:self.at[self.i]].strip())

    def primary(self):
        kind, val = self.take()
        if kind == "end":
            raise SheetError("#SYNTAX!", "formula is incomplete")
        if kind == "num":
            return ("num", val)
        if kind == "str":
            return ("str", val)
        if kind == "op" and val == "(":
            node = self.compare()
            self.expect(")")
            return node
        if kind == "name":
            if self.peek() == ("op", "("):
                self.take()
                args = []
                if self.peek() != ("op", ")"):
                    args.append(self.arg(val, 0))
                    while self.peek() == ("op", ","):
                        self.take()
                        if self.peek() == ("op", ")"):  # a comma with nothing after it
                            break
                        args.append(self.arg(val, len(args)))
                self.expect(")")
                site = self.sites
                self.sites += 1
                return ("call", val, args, site)
            if val in ("TRUE", "FALSE"):
                return ("bool", val == "TRUE")
            if CELL_RE.match(val):
                if self.peek() == ("op", ":"):
                    self.take()
                    k2, v2 = self.take()
                    if k2 != "name" or not CELL_RE.match(v2):
                        raise SheetError("#SYNTAX!", "bad range")
                    return ("range", val, v2)
                return ("cell", val)
            raise SheetError("#NAME?", f"unknown name {val}; for its price write LTP({val})")
        raise SheetError("#SYNTAX!", f"unexpected '{val}'")


def parse_formula(src: str, is_text=lambda fn, n: False):
    """src without the leading '='. is_text(function, n): whether its n-th argument (from 0) is a text."""
    return Parser(src, is_text).parse()


def refs(node) -> set[str]:
    """All cells a formula reads (ranges expanded); used to show dependencies and detect bad refs."""
    out: set[str] = set()
    if node[0] == "cell":
        out.add(node[1])
    elif node[0] == "range":
        out.update(expand_range(node[1], node[2]))
    elif node[0] == "call":
        for a in node[2]:
            out |= refs(a)
    elif node[0] == "bin":
        out |= refs(node[2]) | refs(node[3])
    elif node[0] in ("neg", "pct"):
        out |= refs(node[1])
    return out


# -- literal input (non-formula cells) --------------------------------------------
def literal(text: str) -> Any:
    t = text.strip()
    if t == "":
        return None
    if t.upper() in ("TRUE", "FALSE"):
        return t.upper() == "TRUE"
    try:
        return float(t.replace(",", ""))
    except ValueError:
        return text


# -- coercions -----------------------------------------------------------------
def to_num(v: Any) -> float:
    if isinstance(v, bool):
        return 1.0 if v else 0.0
    if v is None:
        return 0.0
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        try:
            return float(v.replace(",", ""))
        except ValueError:
            raise SheetError("#VALUE!", f"'{v}' is not a number")
    raise SheetError("#VALUE!", "expected a number")


def to_bool(v: Any) -> bool:
    if isinstance(v, bool):
        return v
    if v is None:
        return False
    if isinstance(v, (int, float)):
        return v != 0
    if isinstance(v, str):
        if v.upper() in ("TRUE", "FALSE"):
            return v.upper() == "TRUE"
        raise SheetError("#VALUE!", f"'{v}' is not TRUE/FALSE")
    raise SheetError("#VALUE!", "expected TRUE/FALSE")


def to_str(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, float):
        return str(int(v)) if v.is_integer() else f"{v:.10g}"  # plain :g keeps 6 digits
    return str(v)


CLOCK_RE = re.compile(r"^\s*(\d{1,2}):([0-5]\d)(?::([0-5]\d))?\s*$")


def clock_seconds(v: Any):
    """Seconds since midnight for text like H:MM or H:MM:SS (hour 0-23), else None."""
    m = CLOCK_RE.match(v) if isinstance(v, str) else None
    if not m or int(m.group(1)) > 23:
        return None
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3) or 0)


def rule_bool(v: Any) -> bool:
    """A rule's result: TRUE / FALSE only (also as text). A number is an error, not "non-zero is TRUE"."""
    if isinstance(v, bool):
        return v
    if isinstance(v, str) and v.strip().upper() in ("TRUE", "FALSE"):
        return v.strip().upper() == "TRUE"
    raise SheetError("#VALUE!", "rule must be TRUE or FALSE")


def compare(op: str, a: Any, b: Any) -> bool:
    ta, tb = clock_seconds(a), clock_seconds(b)
    if ta is not None and tb is not None:  # two clock times (TIME() and "9:20"): compared as times, not as text
        x, y = ta, tb
    elif isinstance(a, str) or isinstance(b, str):
        x, y = to_str(a).upper(), to_str(b).upper()
    else:
        x, y = to_num(a), to_num(b)
    return {"=": x == y, "<>": x != y, "<": x < y, ">": x > y, "<=": x <= y, ">=": x >= y}[op]
