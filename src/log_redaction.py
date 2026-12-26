"""
Keep secrets out of the log.

Everything EOS Connect logs ends up in three places a user shares without a
second thought: the add-on log in Home Assistant (stdout), ``GET /logs`` and
the log file from ``GET /logs/download``, which goes straight into public bug
reports.  The places that log are fixed one by one, but a token can still slip
through: inside an exception text that quotes a URL, in a URL the user typed
with credentials in it, in a traceback.

So the handlers get a filter that rewrites every record before it is written:

- the current values of every password-type setting (tokens, API keys,
  passwords) become ``***``, wherever they appear;
- patterns that look like credentials are masked even when the value is not a
  setting: ``Bearer …``, an ``Authorization`` entry, Digest ``response=``,
  ``token=``/``api_key=``-style query parameters, ``user:password@`` in URLs.

Values shorter than :data:`MIN_SECRET_LENGTH` are not masked by value: a
four-digit PIN would otherwise turn every matching number in the log into
``***``.  Neither are the schema's placeholder defaults (``abc123``,
``password``, …), which are not anybody's secret.
"""

import logging
import re
import threading

#: Shorter values are left alone; see the module docstring.
MIN_SECRET_LENGTH = 6

MASK = "***"

_PATTERNS = (
    # Authorization: Bearer <token>
    (re.compile(r"(\bBearer\s+)[A-Za-z0-9._~+/=-]+"), r"\1" + MASK),
    # A headers dict in repr form: 'Authorization': '<anything>'
    (
        re.compile(r"""(['"]Authorization['"]\s*:\s*(['"]))(?:(?!\2).)*"""),
        r"\1" + MASK,
    ),
    # Digest auth: the response hash lets the password be guessed offline.
    (re.compile(r'(\b(?:response|cnonce)=")[^"]*'), r"\1" + MASK),
    # Credentials as query parameters.
    (
        re.compile(
            r"([?&](?:token|apikey|api_key|api-key|access_token|password|secret|key)=)"
            r"[^&\s'\"#]+",
            re.IGNORECASE,
        ),
        r"\1" + MASK,
    ),
    # user:password@host in a URL.
    (
        re.compile(r"(\b[a-z][a-z0-9+.-]*://)[^/\s:@]+:[^/\s@]+@", re.IGNORECASE),
        r"\1" + MASK + ":" + MASK + "@",
    ),
)


class SecretRedactor:
    """Masks known secret values and credential-shaped text."""

    def __init__(self):
        self._lock = threading.Lock()
        # Longest first, so a secret that contains another is masked whole.
        self._secrets = ()

    def add_secrets(self, values, ignore=()):
        """
        Mask these values from now on.

        Values are only ever added: a token that was just replaced may still sit
        in a message about the change, or in a request that is under way.
        ``ignore`` holds values that are never masked (the schema defaults).
        """
        new = {
            value
            for value in values
            if isinstance(value, str)
            and len(value) >= MIN_SECRET_LENGTH
            and value not in ignore
        }
        if not new:
            return
        with self._lock:
            merged = set(self._secrets) | new
            self._secrets = tuple(sorted(merged, key=len, reverse=True))

    def redact(self, text):
        """``text`` with every secret and credential pattern replaced by ``***``."""
        if not text:
            return text
        for secret in self._secrets:
            if secret in text:
                text = text.replace(secret, MASK)
        for pattern, replacement in _PATTERNS:
            text = pattern.sub(replacement, text)
        return text


class RedactingFilter(logging.Filter):  # pylint: disable=too-few-public-methods
    """
    A handler filter that runs every record through a :class:`SecretRedactor`.

    It sits on the handlers, not on the logger: a logger's filters only see
    records logged on that very logger, while a handler sees everything it is
    about to write.  The record is rewritten in place, so a second handler with
    the same filter finds nothing left to do.
    """

    def __init__(self, redactor):
        super().__init__()
        self._redactor = redactor

    def filter(self, record):
        redact = self._redactor.redact
        try:
            message = record.getMessage()
        except (TypeError, ValueError):
            # Arguments that do not fit the format: log both, masked.
            message = f"{record.msg} {record.args}"
        redacted = redact(message)
        if redacted != message or not isinstance(record.msg, str):
            record.msg = redacted
            record.args = None

        # A traceback quotes exception texts and local URLs. Formatting it here
        # means every handler writes this masked copy instead of its own.
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = redact(record.exc_text)
        if record.stack_info:
            record.stack_info = redact(record.stack_info)
        return True


def password_keys(schema):
    """Dotted keys of every password-type setting in ``schema``."""
    return [
        field.key for field in schema.all_fields() if field.field_type == "password"
    ]


def secret_values(config, schema):
    """
    The current values of every password-type setting in the nested ``config``,
    and the schema defaults for them, which are never masked.

    A section is a dict, or a list of dicts for repeated entries such as
    ``managed_loads``, where every entry carries its own token.
    """
    values, defaults = [], set()
    for field in schema.all_fields():
        if field.field_type != "password":
            continue
        if isinstance(field.default, str):
            defaults.add(field.default)
        section, _, name = field.key.partition(".")
        entries = config.get(section)
        if not isinstance(entries, list):
            entries = [entries]
        for entry in entries:
            value = entry.get(name) if isinstance(entry, dict) else None
            if isinstance(value, str):
                values.append(value)
    return values, defaults


_ENTRY_INDEX = re.compile(r"\.\d+(?=\.)")


def config_change_callback(redactor, schema):
    """A config-store callback that masks a password-type setting once it is saved."""
    keys = frozenset(password_keys(schema))
    _, defaults = secret_values({}, schema)

    def on_config_changed(key, _old_value, new_value):
        # Repeated entries are stored per index: managed_loads.2.data_token.
        if _ENTRY_INDEX.sub("", key) in keys:
            redactor.add_secrets([new_value], defaults)

    return on_config_changed


def install(handlers, redactor=None):
    """Put one shared :class:`RedactingFilter` on every handler; return its redactor."""
    redactor = redactor or SecretRedactor()
    log_filter = RedactingFilter(redactor)
    for handler in handlers:
        handler.addFilter(log_filter)
    return redactor
