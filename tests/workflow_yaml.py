"""Hand-rolled loader for the block-style YAML subset the workflows use: the tests need no third-party package.

Supported: nested mappings and sequences by indentation, `|` and `>` block scalars, quoted and plain scalars,
inline `[a, b]` and `{}`, and comments. Keys stay strings, so `on` is never read as a boolean.
"""

import json
import re


KEY = re.compile(r"([A-Za-z_][A-Za-z0-9_-]*):(?:\s|$)")


def load(text):
    parser = _Parser(text.splitlines())
    if parser.indent() < 0:
        return None
    return parser.node(parser.indent())


def strip_comment(value):
    quote = None
    for index, character in enumerate(value):
        if quote:
            if character == quote:
                quote = None
        elif character in "'\"" and (index == 0 or value[index - 1] in " [,"):
            quote = character
        elif character == "#" and (index == 0 or value[index - 1] == " "):
            return value[:index].rstrip()
    return value.rstrip()


def scalar(value):
    if value.startswith("'") and value.endswith("'") and len(value) > 1:
        return value[1:-1].replace("''", "'")
    if value.startswith('"') and value.endswith('"') and len(value) > 1:
        return json.loads(value)
    if value.startswith("[") and value.endswith("]"):
        inner = value[1:-1].strip()
        return [scalar(item.strip()) for item in inner.split(",")] if inner else []
    if value == "{}":
        return {}
    if value in ("true", "false"):
        return value == "true"
    if re.fullmatch(r"-?[0-9]+", value):
        return int(value)
    return value


class _Parser:
    def __init__(self, lines):
        self.lines = lines
        self.index = 0

    def current(self):
        return self.lines[self.index].strip()

    def indent(self):
        """The indentation of the next content line, skipping blanks and comments, or -1 at the end."""
        while self.index < len(self.lines):
            text = self.current()
            if text and not text.startswith("#"):
                line = self.lines[self.index]
                return len(line) - len(line.lstrip(" "))
            self.index += 1
        return -1

    def is_item(self):
        return self.current() == "-" or self.current().startswith("- ")

    def node(self, indent):
        return self.sequence(indent) if self.is_item() else self.mapping(indent)

    def mapping(self, indent):
        result = {}
        while self.indent() == indent and not self.is_item():
            match = KEY.match(self.current())
            if not match:
                raise ValueError(f"Line {self.index + 1}: expected a mapping key.")
            key, rest = match[1], self.current()[match.end():]
            if key in result:
                raise ValueError(f"Line {self.index + 1}: duplicate key {key}.")
            self.index += 1
            result[key] = self.value(strip_comment(rest.strip()), indent)
        return result

    def sequence(self, indent):
        result = []
        while self.indent() == indent and self.is_item():
            content = self.lines[self.index][indent + 2:]
            if not content.strip():
                self.index += 1
                result.append(self.node(self.indent()))
            elif KEY.match(content):
                # The item is a mapping whose first key shares the dash's line.
                self.lines[self.index] = " " * (indent + 2) + content
                result.append(self.mapping(indent + 2))
            else:
                self.index += 1
                result.append(scalar(strip_comment(content.strip())))
        return result

    def value(self, rest, indent):
        if rest in ("|", "|-", ">", ">-"):
            return self.block_scalar(rest, indent)
        if rest:
            return scalar(rest)
        child = self.indent()
        return self.node(child) if child > indent else None

    def block_scalar(self, style, indent):
        lines, block_indent = [], None
        while self.index < len(self.lines):
            line = self.lines[self.index]
            if not line.strip():
                lines.append("")
                self.index += 1
                continue
            line_indent = len(line) - len(line.lstrip(" "))
            if line_indent <= indent or (block_indent is not None and line_indent < block_indent):
                break
            block_indent = line_indent if block_indent is None else block_indent
            lines.append(line[block_indent:])
            self.index += 1
        while lines and not lines[-1]:
            lines.pop()
        text = " ".join(lines) if style.startswith(">") else "\n".join(lines)
        return text if style.endswith("-") else text + "\n"
