"""Masks credentials in everything steptrace shows, so output and screenshots can be shared.

Session logs are full of secrets: API keys in shell commands, tokens in tool results,
passwords in edited `.env` files. Redaction happens on the way out (CLI, JSON and web UI
alike); parsing and reconstruction keep the real text, because diffs must apply exactly.

Only recognisable credentials are masked: known token formats, secret-named assignments
and command-line flags, `Authorization` and API-key headers, URL and `curl -u` passwords,
`mysql -p` and private keys. Hashes, ids and ordinary code stay.
"""

import os
import re
import shlex
from pathlib import Path
from typing import Any

from pydantic import BaseModel

MASK = "[REDACTED]"

# Names that mark the value next to them as a credential. A word may carry a prefix
# (`GITHUB_TOKEN`, `client_secret`) or an `_suffix` (`SECRET_ACCESS_KEY`), but not a
# plain-letter suffix, so `max_tokens` and `tokenizer` are not secrets.
_SECRET_NAME = re.compile(
    r"(?i)(?:secret|token|password|passwd|pwd|api[_-]?key|access[_-]?key|private[_-]?key)"
    r"(?:_[\w-]*)?$"
)

_KNOWN_TOKENS = re.compile(
    r"""
    \b(?:
        sk-ant-[A-Za-z0-9_-]{16,}                     # Anthropic
      | sk-(?:proj-|svcacct-|admin-)?[A-Za-z0-9_-]{32,} # OpenAI
      | gh[pousr]_[A-Za-z0-9]{30,}                    # GitHub
      | github_pat_[A-Za-z0-9_]{40,}
      | glpat-[A-Za-z0-9_-]{20,}                      # GitLab
      | xox[abposr]-[A-Za-z0-9-]{10,}                 # Slack
      | (?:AKIA|ASIA)[0-9A-Z]{16}                     # AWS access key id
      | AIza[0-9A-Za-z_-]{35}                         # Google
      | (?:sk|rk)_(?:live|test)_[0-9A-Za-z]{16,}      # Stripe
      | npm_[A-Za-z0-9]{36}
      | hf_[A-Za-z0-9]{30,}                           # Hugging Face
      | eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}  # JWT
    )
    """,
    re.VERBOSE,
)

_PRIVATE_KEY = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.DOTALL
)

# Keys are bounded and must start a word, so long words (minified code, base64) cost little;
# whether a key names a secret is checked afterwards with `_SECRET_NAME`.

# `GITHUB_TOKEN=abc…` in a shell command or a .env file.
_ENV_ASSIGNMENT = re.compile(r"(?<![\w-])([A-Z][A-Z0-9_]{2,63}=)(['\"]?)([^\s'\"$`{][^\s'\"]{7,})")

# `api_key = "abc…"`, `"password": "abc…"`, `token: 'abc…'`: a quoted literal only, so code
# such as `password = request.form["password"]` is left alone.
_QUOTED_ASSIGNMENT = re.compile(
    r"""(?x)
    (?<![\w.-])(["']?([A-Za-z_][\w.-]{2,63})["']?\s*[:=]\s*)  # the key and the separator
    (["'])([^"'\s$<{]{8,})\3                                  # a quoted value without spaces
    """
)

# `export my_token=abc…` or `password=abc…` in a script. A URL parameter (left to
# `_QUERY_SECRET`), a call (`password=get_password()`) or a path is not a value.
_LOWER_ASSIGNMENT = re.compile(
    r"""(?x)
    (?<![\w.?&-])([a-z_][a-z0-9_]{2,63}=)(['"]?)
    ([^\s'"$`{&()\[\],;/.~=<>][^\s'"&()\[\],;]{6,})(?=[\s'"]|$)
    """
)

# `--password hunter2`, `--api-key=abc…`, `--token "abc def"`; `--password-store=basic` and
# `--token-file x` do not end in a secret word, `--password $PW` is a reference.
_CLI_FLAG = re.compile(
    r"""(?x)
    (?<![\w-])--([A-Za-z][\w-]{1,40})(=|[ \t]+)
    (?:(["'])([^"'\n$`]{3,}?)\3 | ([^\s'"$`<{(/.~=-][^\s'"`]{2,}))
    """
)

# `password: hunter2hunter2` (YAML, a header such as `x-api-key: …`): the whole rest of the
# line, so a type annotation (`password: str = …`) or prose is left alone.
_COLON_ASSIGNMENT = re.compile(
    r"""(?xm)
    (?<![\w.-])([A-Za-z_][\w.-]{2,63}):([ \t]+)
    ([^\s'"$`<{(\[/.~\#,;&*!|>-][\w.~+/=@%^*!-]{7,})
    (?=[ \t]*(?:\#.*|["']|$))
    """
)

# `mysql -u root -pHUNTER2`: the password follows the flag directly.
_MYSQL_PASSWORD = re.compile(
    r"(\b(?:mysql|mysqldump|mysqladmin|mysqlpump|mariadb)\b[^\n|]{0,300}?\s-p)([^\s'\"$-][^\s'\"]*)"
)

# `curl -u user:password`, `curl --user=user:password`.
_CURL_USER = re.compile(
    r"(\bcurl\b[^\n|]{0,300}?\s(?:-u\s*|--user[=\s]\s*)[\"']?[^\s:'\"]+:)([^\s'\"$][^\s'\"]{2,})"
)

_AUTH_HEADER = re.compile(r"\b((?:Bearer|Basic|bearer)\s+)([A-Za-z0-9][A-Za-z0-9._~+/-]{15,}=*)")

# `Authorization: token ghp_…` (GitHub's scheme, in the header only: elsewhere it is a word).
_AUTH_TOKEN_SCHEME = re.compile(
    r"(?i)(\bauthorization[\"']?[ \t]*[:=][ \t]*[\"']?token[ \t]+)"
    r"([A-Za-z0-9][A-Za-z0-9._~+/-]{7,})"
)

# `scheme://user:password@host`; `$PASSWORD` references and string concatenation are not values.
_URL_PASSWORD = re.compile(
    r"\b([a-z][a-z0-9+.-]{0,20}://[A-Za-z0-9._%-]+:)([^\s@/\"'`$+(){}<>]{3,})(@)"
)

_QUERY_SECRET = re.compile(
    r"([?&](?:token|access_token|api_key|apikey|key|secret|password|sig|signature)=)([^&\s\"'#]{8,})"
)


def redact_text(text: str) -> str:
    """The text with every recognised credential replaced by `[REDACTED]`."""
    if len(text) < 8:
        return text
    text = _PRIVATE_KEY.sub(MASK, text)
    text = _KNOWN_TOKENS.sub(MASK, text)
    text = _ENV_ASSIGNMENT.sub(
        lambda m: f"{m[1]}{m[2]}{_masked(m[3])}" if _SECRET_NAME.search(m[1][:-1]) else m[0],
        text,
    )
    text = _LOWER_ASSIGNMENT.sub(_mask_lower_assignment, text)
    text = _QUOTED_ASSIGNMENT.sub(
        lambda m: f"{m[1]}{m[3]}{_masked(m[4])}{m[3]}" if _SECRET_NAME.search(m[2]) else m[0],
        text,
    )
    text = _CLI_FLAG.sub(_mask_cli_flag, text)
    text = _COLON_ASSIGNMENT.sub(_mask_colon_assignment, text)
    text = _MYSQL_PASSWORD.sub(lambda m: f"{m[1]}{_masked(m[2])}", text)
    text = _CURL_USER.sub(lambda m: f"{m[1]}{_masked(m[2])}", text)
    text = _AUTH_HEADER.sub(lambda m: f"{m[1]}{_masked(m[2])}", text)
    text = _AUTH_TOKEN_SCHEME.sub(lambda m: f"{m[1]}{_masked(m[2])}", text)
    text = _URL_PASSWORD.sub(lambda m: f"{m[1]}{_masked(m[2])}{m[3]}", text)
    return _QUERY_SECRET.sub(lambda m: f"{m[1]}{_masked(m[2])}", text)


def _is_reference(value: str) -> bool:
    """`self.password`, `settings.api_key`: code that names a secret, not a secret."""
    return re.fullmatch(r"[A-Za-z_]\w*(?:\.\w+)+", value) is not None


def _mask_lower_assignment(m: re.Match[str]) -> str:
    if not _SECRET_NAME.search(m[1][:-1]) or _is_reference(m[3]):
        return m[0]
    return f"{m[1]}{m[2]}{_masked(m[3])}"


def _mask_cli_flag(m: re.Match[str]) -> str:
    if not _SECRET_NAME.search(m[1]):
        return m[0]
    quote, value = m[3] or "", m[4] or m[5]
    if not quote and m[2] != "=" and len(value) < 4:
        return m[0]  # `--token ok`: too short to be told from a word
    return f"--{m[1]}{m[2]}{quote}{_masked(value)}{quote}"


def _mask_colon_assignment(m: re.Match[str]) -> str:
    value = m[3]
    # A type (`password: SecretStr`) or an attribute is code, not a value.
    if (
        not _SECRET_NAME.search(m[1])
        or _is_reference(value)
        or re.fullmatch(r"(?:[A-Z][a-z]+)+", value)
    ):
        return m[0]
    return f"{m[1]}:{m[2]}{_masked(value)}"


def _masked(value: str) -> str:
    # A value already masked by an earlier pattern stays as it is.
    return value if MASK in value else MASK


def shown_path(path: str | None) -> str:
    """A path for display: `~/…` under the home directory, so shared output has no user name."""
    if not path:
        return "-"
    home = str(Path.home())
    inside = path == home or path.startswith((home + "/", home + os.sep))
    return "~" + path[len(home) :] if inside else path


def shell_path(path: str) -> str:
    """Like `shown_path`, but quoted to paste into a shell (where `~/` still expands)."""
    shown = shown_path(path)
    return "~/" + shlex.quote(shown[2:]) if shown.startswith("~/") else shlex.quote(shown)


def contains_secret(text: str) -> bool:
    return redact_text(text) != text


def redact_model[M: BaseModel](model: M) -> M:
    """A copy of `model` with credentials masked in every string; `model` itself if none."""
    data, changed = _redact_value(model.model_dump())
    return type(model).model_validate(data) if changed else model


def _redact_value(value: Any) -> tuple[Any, bool]:
    if isinstance(value, str):
        redacted = redact_text(value)
        return redacted, redacted != value
    if isinstance(value, dict):
        out: dict[Any, Any] = {}
        changed = False
        for key, item in value.items():
            out[key], item_changed = _redact_value(item)
            changed |= item_changed
        return out, changed
    if isinstance(value, list | tuple):
        pairs = [_redact_value(item) for item in value]
        return type(value)(p[0] for p in pairs), any(p[1] for p in pairs)
    return value, False
