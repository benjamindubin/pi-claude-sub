"""The one table of credential shapes the tests drive through every output path of the endpoint and the connectors.

A shape added here is tested on every path at once (tests/core/test_receipts.py EveryOutputPathTest, the bounding
tests and each connector's scrub test). Each row is built at run time, so the repository's secret scanner sees no
credential in the source. Every row's text contains MARK, which must not survive anywhere.
"""

from __future__ import annotations

import json
import random
from pathlib import Path
from typing import Any, Callable

MARK = "Zq9Xw7Vb"
# The value of a credential-named environment variable: recognizable only because the environment holds it.
ENV_NAME = "SOME_SERVICE_API_TOKEN"
ENV_VALUE = MARK + "opaq"
ENV = {ENV_NAME: ENV_VALUE}


def shapes() -> dict[str, tuple[str, str]]:
    """Each credential shape: (the text as it appears, a distinctive part that must not survive)."""
    mark = MARK
    jwt_head = "ey" + "JhbGciOiJIUzI1NiJ9"
    return {
        "jwt with short segments": (f"{jwt_head}.e30.{mark}", mark),
        "jwt with a short first segment": ("ey" + f"J0eXAi.{mark}Payload.sig", mark),
        "jwt": (f"{jwt_head}.{mark}Payload1234.{mark}Sig", mark),
        "bearer": ("Bearer " + mark + "tok3n", mark),
        "bearer in double quotes": ('Bearer "' + mark + 'tok3n"', mark),
        "bearer in single quotes": ("Bearer '" + mark + "tok3n'", mark),
        "bearer in angle brackets": ("Bearer <" + mark + "tok3n>", mark),
        "basic": ("Basic " + mark + "dXNlcjpwYXNz", mark),
        "basic in double quotes": ('Basic "' + mark + 'dXNlcjpwYXNz"', mark),
        "basic in angle brackets": ("Basic <" + mark + "dXNlcjpwYXNz>", mark),
        "authorization header": ("Authorization: Bearer " + mark + "abc", mark),
        "authorization header, quoted bearer": ('Authorization: Bearer "' + mark + 'abc"', mark),
        "quoted assignment": ('"token": "' + mark + 'value"', mark),
        "single-quoted assignment": ("'password'='" + mark + "pw'", mark),
        "plain assignment": ("api_key=" + mark + "k3y", mark),
        "assignment with a suffix and a short value": ('access_token_value="' + mark + '"', mark),
        "assignment with a prefix and a suffix": ("my_api_key_v2=" + mark, mark),
        "assignment, short bare value": ("client_secret: " + mark[:6], mark[:6]),
        "header-style assignment": ("x-api-key: " + mark + "h", mark),
        "assignment in angle brackets": ("password=<" + mark + "pw>", mark),
        "url userinfo": ("https://someone:" + mark + "pw@example.invalid/path", mark),
        "known environment secret": (f"failed with {ENV_VALUE} in it", mark),
        "google access token": ("ya" + "29." + mark + "A0Abc_def-ghi", mark),
        "anthropic key": ("sk" + "-ant-" + mark + "AbCdEf0123456789", mark),
        "google api key": ("AI" + "za" + mark + "SyA0123456789abcdefghijklm", mark),
        "e-mail address": (f"someone.{mark}@example.invalid", mark),
        "long mixed key-like run": (mark + "Q1w2E3r4T5y6U7i8O9p0AaBbCc", mark),
    }


def positions(text: str) -> list[str]:
    """The text embedded in longer text: in a sentence, quoted, in angle brackets and as a JSON value."""
    return [
        f"The CLI failed: {text} and then stopped.",
        f'error "{text}" at line 3',
        f"<{text}> was refused",
        json.dumps({"note": text}),
    ]


def tail_cases() -> list[dict[str, Any]]:
    """The chunk sequences in tests/core/tail_cases.json, which the endpoint's Tail must keep exactly as the table
    says, with MARK put in."""
    table = json.loads((Path(__file__).with_name("tail_cases.json")).read_text(encoding="utf-8"))
    return [json.loads(json.dumps(row).replace("${MARK}", MARK)) for row in table["cases"]]


def leak_corpus() -> list[dict[str, Any]]:
    """The rows of tests/core/leak_corpus.json, every input a review round found leaking, with MARK put in and each
    repeated input built. A row whose `expected` is None passes unchanged."""
    table = json.loads((Path(__file__).with_name("leak_corpus.json")).read_text(encoding="utf-8"))
    rows = [json.loads(json.dumps(row).replace("${MARK}", MARK)) for row in table["rows"]]
    for row in rows:
        if isinstance(row.get("input"), dict):
            row["input"] = row["input"]["repeat"] * row["input"]["times"]
        if row["kind"] == "chunks":
            row["chunks"] = [
                c["repeat"] * c["times"] + c.get("then", "") if isinstance(c, dict) else c for c in row["chunks"]
            ]
        if row["kind"] in ("text", "known") and row["expected"] is None:
            row["expected"] = row["input"]
    return rows


# The differential test's credential shapes: each makes text holding a secret (and names the part that must not
# survive), from a random secret in which every 5 characters hold a digit, so no part of it can occur in the filler.
PLANTED: dict[str, Callable[[str], tuple[str, str]]] = {
    "jwt": lambda s: ("ey" + f"JhbGciOiJIUzI1NiJ9.{s}.sig", s),
    "jwt with short segments": lambda s: ("ey" + f"JhbGciOiJIUzI1NiJ9.e30.{s}", s),
    "jwt glued to a word": lambda s: ("word" + "ey" + f"J0eXAi.{s}.sig", s),
    "bearer": lambda s: (f"Bearer {s}", s),
    "bearer in double quotes": lambda s: (f'Bearer "{s}"', s),
    "bearer in single quotes": lambda s: (f"Bearer '{s}'", s),
    "bearer in angle brackets": lambda s: (f"Bearer <{s}>", s),
    "bearer glued to a word": lambda s: (f"xBearer {s}", s),
    "basic": lambda s: (f"Basic {s}", s),
    "basic in double quotes": lambda s: (f'Basic "{s}"', s),
    "basic in angle brackets": lambda s: (f"Basic <{s}>", s),
    "authorization header": lambda s: (f"Authorization: Bearer {s}", s),
    "authorization header, quoted bearer": lambda s: (f'Authorization: Bearer "{s}"', s),
    "quoted assignment": lambda s: (f'"token": "{s}"', s),
    "single-quoted assignment": lambda s: (f"'password'='{s}'", s),
    "escaped-quoted assignment": lambda s: (f'\\"api_key\\": \\"{s}\\"', s),
    "plain assignment": lambda s: (f"api_key={s}", s),
    "assignment with a suffix": lambda s: (f'access_token_value="{s}"', s),
    "assignment with a prefix and a suffix": lambda s: (f"my_api_key_v2={s}", s),
    "assignment, short bare value": lambda s: (f"client_secret: {s[:6]}", s[:6]),
    "header-style assignment": lambda s: (f"x-api-key: {s}", s),
    "assignment in angle brackets": lambda s: (f"password=<{s}>", s),
    "multi-line value in double quotes": lambda s: (f'password="first\n{s}"', s),
    "multi-line value in single quotes": lambda s: (f"secret='first\n{s}'", s),
    "multi-line value in angle brackets": lambda s: (f"token=<first\n{s}>", s),
    "multi-line value in escaped quotes": lambda s: (f'\\"token\\": \\"first\n{s}\\"', s),
    "an escaped quote inside a value": lambda s: (f'password="a\\"{s}"', s),
    "an unterminated quoted value": lambda s: (f'password="{s}', s),
    "url user information": lambda s: (f"https://someone:{s}@example.invalid/path", s),
    "google access token": lambda s: ("ya" + f"29.{s}", s),
    "anthropic key": lambda s: ("sk" + f"-ant-{s}", s),
    "google api key": lambda s: ("AI" + f"za{s}", s),
    "e-mail address": lambda s: (f"someone.{s}@example.invalid", s),
    "long mixed key-like run": lambda s: (s + s, s),
    "whitespace-padded assignment": lambda s: ("password" + " " * (9 + len(s)) + f"={s}", s),
    "assignment padded with tabs and spaces": lambda s: (f"api_key\t \t{' ' * len(s)}\t: {s}", s),
    "assignment with a long suffix": lambda s: ("key" + "a" * (64 + len(s)) + f"={s}", s),
    "assignment name past the read-back bound": lambda s: ("key" + "a" * (300 + len(s)) + f"={s}", s),
    "control sequence inside the name": lambda s: (f'pass\x1b[0mword="first\n{s}"', s),
    "control sequence inside the delimiter": lambda s: (f'token\x1b[31m=\x1b[0m"first\n{s}"', s),
    "control sequence inside the value": lambda s: (f'secret="fi\x1b[1mrst\n{s}"', s),
    "title sequence inside a padded name": lambda s: ("pass\x1b]0;title\x07word" + " " * 25 + f'="first\n{s}"', s),
    "control sequence inside the padding": lambda s: (
        "password" + " " * 12 + "\x1b[0m" + " " * 12 + f'="first\n{s}"',
        s,
    ),
    "known environment secret": lambda s: (f"failed with {s} in it", s),
    "known secret stored with whitespace": lambda s: (f"failed with {s}", s),
}
# The shapes whose secret is known only because the environment holds it, and the value it holds.
PLANTED_ENV: dict[str, Callable[[str], str]] = {
    "known environment secret": lambda s: s,
    "known secret stored with whitespace": lambda s: f" {s}\t ",
}
PIECE = 5  # no 5 characters in a row of a planted secret may survive: at most 4 of a prefix
FILLER = ["the", "cli", "failed", "while", "monkey", "keyboard", "tokenizer", "reading", "line", "at", "from", "ok"]
SEPARATORS = [" ", "\n", ", ", ": ", " - ", "\t", ". ", " (", ") "]


def secret(rng: random.Random) -> str:
    """A random secret of 24 to 40 letters and digits with a digit in every 4 characters."""
    letters = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
    size = rng.randrange(24, 41)
    return "".join(rng.choice("0123456789") if i % 4 == 0 else rng.choice(letters) for i in range(size))


def filler(rng: random.Random, words: int) -> str:
    return "".join(rng.choice(FILLER) + rng.choice(SEPARATORS) for _ in range(words))


def planted_samples(count: int, seed: int = 20261111) -> list[dict[str, Any]]:
    """`count` texts, each with one credential planted at a random position in random filler, with the secret that
    must not survive, its shape, the environment the shape needs, and random chunk boundaries for standard error."""
    rng = random.Random(seed)  # noqa: S311  # nosec B311: test data from a fixed seed, not a secret
    names = sorted(PLANTED)
    samples = []
    for _ in range(count):
        name = rng.choice(names)
        value = secret(rng)
        text, gone = PLANTED[name](value)
        whole = (
            filler(rng, rng.randrange(0, 60)) + text + rng.choice(SEPARATORS[:4]) + filler(rng, rng.randrange(0, 60))
        )
        cuts = sorted(rng.sample(range(1, len(whole)), min(len(whole) - 1, rng.randrange(1, 12))))
        chunks = [whole[a:b] for a, b in zip([0, *cuts], [*cuts, len(whole)])]
        env = {ENV_NAME: PLANTED_ENV[name](value)} if name in PLANTED_ENV else {}
        samples.append({"shape": name, "text": whole, "secret": gone, "env": env, "chunks": chunks})
    return samples


def survivors(secret_text: str, out: str) -> list[str]:
    """Each PIECE-character part of the secret that is in `out`."""
    return [
        secret_text[i : i + PIECE] for i in range(len(secret_text) - PIECE + 1) if secret_text[i : i + PIECE] in out
    ]
