# Contributing

Thanks for helping. Bug reports, fixes and small features are all welcome. For anything
big, open an issue first, so we can agree on the shape before you build it.

Security problems: don't open an issue. See [SECURITY.md](SECURITY.md).

## Setting up

You need Python 3.13+ and [uv](https://docs.astral.sh/uv/).

```sh
uv sync
export HELPDESK_DEBUG=1
export DJANGO_SETTINGS_MODULE=config.settings_sqlite   # or skip this and use Postgres, below
uv run python manage.py migrate
uv run python manage.py setup_code    # prints the one-time code the setup page asks for
uv run python manage.py runserver
```

Open http://localhost:8000/. The setup page asks for that code, then makes the first admin.
Or skip it: `uv run python manage.py load_demo` on the empty database makes an admin
(password printed) and a made-up clinic to click around in.

For Postgres (what production runs), point `HELPDESK_DB_HOST`, `HELPDESK_DB_PORT`,
`HELPDESK_DB_NAME`, `HELPDESK_DB_USER` and `HELPDESK_DB_PASSWORD` at any Postgres 16+.
The defaults are localhost:5433, helpdesk/helpdesk/helpdesk.

## Tests

Run the whole suite on both databases before sending a change:

```sh
HELPDESK_DEBUG=1 uv run python manage.py test
HELPDESK_DEBUG=1 DJANGO_SETTINGS_MODULE=config.settings_sqlite uv run python manage.py test
```

Add a test for what you fix or add. Tests run with two-factor turned off unless a test
turns it on.

## How the code is written

- **Plain Django, server-rendered pages**, with htmx for small updates. No frontend build
  step.
- **No inline JavaScript.** The CSP allows scripts from the site only, and a test checks
  every template. Behaviour goes in `static/app.js`, hooked up with `data-` attributes.
- **New dependencies need a good reason.** Ask in an issue first. Every dependency is
  something every install has to trust.
- **Settings:** a new option goes in `siteconfig/conf.py` (and `siteconfig/layout.py` for
  the Settings page), not as a new required environment variable. `.env` stays small.
- **Mail stays internal-only** unless an admin turns on something that says otherwise. The
  helpdesk never sends mail outside the organization's own domain.
- **Words in the UI:** short, plain and specific. Say what happened and what to do next.
- **Migrations:** one per change, reversible where it can be, and safe on a live database
  (an existing install runs `migrate` on start).

## Pull requests

- One change per pull request, with a description of what and why.
- Tests pass on both databases.
- No real names, hostnames, addresses or keys in code, tests or screenshots.

By sending a contribution you agree that it's licensed under the project's license,
AGPL-3.0-or-later (see [LICENSE](LICENSE)).
