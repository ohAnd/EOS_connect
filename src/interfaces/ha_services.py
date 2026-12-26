"""
Home Assistant service calls, as the configuration writes them down.

Two parts of EOS Connect act on hardware through Home Assistant: the inverter, whose
modes are sequences of service calls, and the managed loads, which tell an appliance
when it may run. Both take the same JSON - a list of steps with ``service``,
``entity_id`` and ``data`` - and both fill in ``{{ name }}`` placeholders, so the reading
of a step, the placeholders and the request live here once.
"""

import json
import logging
import re

import requests

logger = logging.getLogger("__main__")

REQUEST_TIMEOUT_S = 10


def parse_service_calls(value, label="HA"):
    """
    The list of service calls in *value*: JSON text, or a list as it is.

    Returns an empty list for anything else, with the reason in the log.
    """
    if isinstance(value, list):
        return value
    if not isinstance(value, str) or not value.strip():
        return []
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError as exc:
        logger.error("[%s] Failed to parse JSON field: %s", label, exc)
        return []
    if isinstance(parsed, list):
        return parsed
    logger.warning("[%s] JSON field parsed but is not a list: %s", label, value)
    return []


def service_calls_error(value):
    """What is wrong with *value* as a list of service calls, or ''."""
    if value in (None, "", []):
        return ""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            return f"Not valid JSON: {exc.msg} (line {exc.lineno}, column {exc.colno})"
    if not isinstance(value, list):
        return 'Must be a list of service calls: [{"service": ...}, ...]'
    for number, step in enumerate(value, start=1):
        if not isinstance(step, dict):
            return f"Step {number} is not an object"
        service = step.get("service")
        if not isinstance(service, str) or not all(service.partition(".")):
            return f'Step {number} needs a "service" like "select.select_option"'
        if not isinstance(step.get("data", step.get("data_template", {})), dict):
            return f'Step {number}: "data" must be an object'
    return ""


_PLACEHOLDER_RE = re.compile(r"\{\{\s*(\w+)\s*\}\}")


def render_value(value, variables):
    """
    Fill ``{{ name }}`` placeholders in *value* from *variables*.

    A value that is nothing but one placeholder becomes the variable itself (an int
    stays an int); a placeholder inside text is replaced as text. Placeholders without a
    variable are left as they are.
    """
    if not (isinstance(value, str) and "{{" in value and "}}" in value):
        return value
    alone = _PLACEHOLDER_RE.fullmatch(value.strip())
    if alone:
        return variables.get(alone.group(1), value)
    return _PLACEHOLDER_RE.sub(
        lambda match: str(variables.get(match.group(1), match.group(0))), value
    )


def call_service(url, token, step, variables=None, ssl_ignore=False, label="HA"):
    """
    Run one service call against the Home Assistant at *url*.

    *step* is the configured call (``service``, ``entity_id``, ``data`` or
    ``data_template``), *variables* fill its placeholders and *label* names the caller in
    the log. Returns whether Home Assistant accepted it.
    """
    domain_service = step.get("service")
    if not domain_service or "." not in domain_service:
        logger.error("[%s] Invalid service format: %s", label, domain_service)
        return False
    domain, service = domain_service.split(".", 1)

    payload = {}
    if "entity_id" in step:
        payload["entity_id"] = step["entity_id"]
    data = step.get("data_template", step.get("data")) or {}
    if variables:
        data = {key: render_value(value, variables) for key, value in data.items()}
    payload.update(data)

    try:
        logger.debug(
            "[%s] Calling service %s with payload %s", label, domain_service, payload
        )
        response = requests.post(
            f"{url}/api/services/{domain}/{service}",
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=REQUEST_TIMEOUT_S,
            verify=not ssl_ignore,
        )
        response.raise_for_status()
        logger.debug("[%s] Service call successful", label)
        return True
    except requests.exceptions.RequestException as exc:
        logger.error("[%s] Failed to call service %s: %s", label, domain_service, exc)
        return False


def run_service_calls(url, token, steps, variables=None, ssl_ignore=False, label="HA"):
    """Run every step in order. Returns whether all of them were accepted."""
    accepted = [
        call_service(url, token, step, variables, ssl_ignore, label) for step in steps
    ]
    return bool(accepted) and all(accepted)
