"""The page on which a person lets an assistant manage a hosted Pandrator."""

from __future__ import annotations

from flask import Response

SCOPE_WORDS = {
    "manager.read": (
        "see what is installed, what is running and what the Manager has done, "
        "and prepare installations and updates for you to look at"
    ),
    "manager.runtime": "start, stop and restart Pandrator and its speech programs",
    "manager.mutate": (
        "carry out what was prepared: install, update, repair and remove parts of Pandrator, "
        "such as speech programs and models"
    ),
}


def duration_words(seconds: int) -> str:
    hours = max(1, seconds // 3600)
    days, rest = divmod(hours, 24)
    number, unit = (days, "day") if days > 1 and not rest else (hours, "hour")
    return f"{number} {unit}{'' if number == 1 else 's'}"


def consent_page(title: str, body: str) -> Response:
    """One panel in the Manager's style. ``body`` is HTML, with everything foreign escaped."""

    return Response(
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>{title}</title>"
        '<link rel="stylesheet" href="/recovery/styles.css">'
        f'</head><body><main><section class="panel"><h1>{title}</h1>{body}</section></main>'
        "</body></html>",
        content_type="text/html; charset=utf-8",
        headers={
            "Cache-Control": "no-store",
            # The answer is a form. With "no-referrer" a browser sends "Origin: null" with it.
            "Referrer-Policy": "same-origin",
        },
    )
