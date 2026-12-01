"""Role commands: one image, multiple roles (serve / worker / migrate)."""

import time
from pathlib import Path
from typing import Annotated

import typer
import uvicorn
from sqlalchemy import Connection, create_engine, text
from sqlalchemy.pool import NullPool

from purser import crypto
from purser.config import get_settings
from purser.config_secrets import SecretFileError
from purser.logging import configure_logging, get_logger

# pretty_exceptions_show_locals=False whatever typer's default: a traceback
# that printed local variables would print the settings' secrets (#760).
app = typer.Typer(
    help="Purser — the privately hosted finance back-end for your personal AI agent.",
    pretty_exceptions_show_locals=False,
)


def _version(value: bool) -> None:
    if value:
        from purser import build

        typer.echo(build.line())
        raise typer.Exit()


@app.callback()
def _main(
    version: Annotated[
        bool,
        typer.Option(
            "--version",
            callback=_version,
            is_eager=True,
            help="Print the version, the commit and the build time of this build, and exit.",
        ),
    ] = False,
) -> None:
    """Purser — the privately hosted finance back-end for your personal AI agent."""


admin_app = typer.Typer(
    help="Guarded remediation commands (offline; back up first).",
    pretty_exceptions_show_locals=False,
)
app.add_typer(admin_app, name="admin")

log = get_logger(__name__)

# Session-level advisory lock serializing startup migrations (issue #215):
# `serve` and `worker` both migrate at startup, so roles started together (the
# split compose file, the Helm chart's worker) would otherwise race two Alembic
# upgrades. Any fixed bigint works as long as every purser process uses the
# same one; Postgres scopes advisory locks to the current database.
MIGRATION_LOCK_KEY = 0x7075727365720001  # ASCII "purser", then 0x0001


def _require_settings() -> None:
    """Every role fails fast, pre-bind, on a setting it cannot use (#633): one
    ``error:`` line per bad variable instead of a validation traceback. A
    secret file that cannot be used (#760) is one line too, naming the
    variable and the path; only messages are printed, never an input value."""
    from pydantic import ValidationError

    try:
        get_settings()
    except ValidationError as exc:
        for error in exc.errors(include_input=False):
            message = str(error["msg"]).removeprefix("Value error, ")
            # pydantic's own messages ("Input should be a valid integer") do
            # not say which variable; ours start with it.
            if error["loc"] and not message.startswith("PURSER_"):
                message = f"PURSER_{str(error['loc'][0]).upper()}: {message}"
            typer.echo(f"error: {message}", err=True)
        raise typer.Exit(1) from None
    except SecretFileError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(1) from None


def _require_encryption_key() -> None:
    """Every role fails fast, pre-bind, without a usable key (issue #93)."""
    _require_settings()
    try:
        crypto.ensure_key()
    except (crypto.EncryptionKeyMissing, crypto.EncryptionKeyInvalid) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(1) from exc


def _acquire_migration_lock(connection: Connection) -> None:
    """Blocking acquire: a process that loses the race waits here until the
    winner's upgrade has committed, then finds the schema at head."""
    key = {"key": MIGRATION_LOCK_KEY}
    if not connection.execute(text("SELECT pg_try_advisory_lock(:key)"), key).scalar_one():
        log.info("migration lock held by another purser process; waiting for it")
        connection.execute(text("SELECT pg_advisory_lock(:key)"), key)
    # The lock is session-level, so it outlives this commit; the upgrade then
    # opens a fresh transaction whose snapshot sees the winner's schema.
    connection.commit()


def _release_migration_lock(connection: Connection) -> None:
    connection.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": MIGRATION_LOCK_KEY})
    connection.commit()


def _record_env_timezone(connection: Connection) -> None:
    """Write this process's PURSER_TIMEZONE to ``ledger_clock`` (#471,
    decision 105), so the readmodel's SQL ledger day sees the same env default
    as the app (a runtime override in ``app_settings`` wins over both). Runs
    on every startup under the migration lock; a zone the database's tz data
    does not know stops startup, because the readmodel views would fail on it.
    Not audited: it mirrors deployment configuration, like the derived tables
    (section 3.5), and changes nothing a user wrote."""
    tz = get_settings().timezone
    known = connection.execute(
        text("SELECT 1 FROM pg_timezone_names WHERE name = :tz"), {"tz": tz}
    ).first()
    if known is None:
        raise RuntimeError(f"PURSER_TIMEZONE {tz!r} is not known to the database's time zone data")
    connection.execute(
        text(
            "UPDATE ledger_clock SET env_timezone = :tz, updated_at = now()"
            " WHERE env_timezone IS DISTINCT FROM :tz"
        ),
        {"tz": tz},
    )


def run_migrations(database_url: str | None = None) -> None:
    """Upgrade the database to head under the migration lock, then check the
    encryption canary. ``database_url`` defaults to PURSER_DATABASE_URL.

    The lock and the upgrade share one connection: it is handed to
    migrations/env.py via ``cfg.attributes``, so the lock is held by the very
    session that runs every revision (env.py runs them all in one transaction)
    and is released in ``finally`` only after that transaction has committed
    or rolled back. NullPool makes closing the connection end the session, so
    the lock can never linger in a connection pool.
    """
    from alembic import command
    from alembic.config import Config

    # Repo layout first; fall back to the copy packaged into the wheel so
    # wheel installs (`uvx --from git+<repo-url> purser` — not on PyPI)
    # can migrate without a checkout (issue #15).
    root = Path(__file__).resolve().parent.parent
    ini = root / "alembic.ini"
    migrations = root / "migrations"
    if not migrations.exists():
        packaged = Path(__file__).resolve().parent / "_migrations"
        if packaged.exists():
            ini = packaged / "alembic.ini"
            migrations = packaged / "migrations"
    cfg = Config(str(ini))
    cfg.set_main_option("script_location", str(migrations))

    engine = create_engine(
        database_url or get_settings().database_url, poolclass=NullPool, hide_parameters=True
    )
    try:
        with engine.connect() as connection:
            _acquire_migration_lock(connection)
            try:
                cfg.attributes["connection"] = connection
                command.upgrade(cfg, "head")
                _record_env_timezone(connection)
                # env.py has committed already; committing again pins the order
                # "commit, then unlock" whatever its transaction handling becomes.
                connection.commit()
            except BaseException:
                connection.rollback()  # leave no aborted transaction for the unlock
                raise
            finally:
                _release_migration_lock(connection)

            # Wrong-key detection: the canary was encrypted under the key this
            # database was initialized with — fail closed before serving anything.
            crypto.verify_canary(connection)
    finally:
        engine.dispose()


def _run_migrations_checked() -> None:
    try:
        run_migrations()
    except crypto.EncryptionKeyMismatch as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(1) from exc


@app.command()
def keygen() -> None:
    """Print a fresh Fernet key for PURSER_ENCRYPTION_KEY (or its key file)."""
    from cryptography.fernet import Fernet

    typer.echo(Fernet.generate_key().decode())


@app.command()
def migrate() -> None:
    """Apply database migrations to head."""
    _require_encryption_key()
    configure_logging(get_settings().log_level)
    _run_migrations_checked()
    log.info("migrations applied")


def _close_proc_entry() -> None:
    """Close this process's ``/proc`` entry (its environment holds the
    encryption key and the database URL) to other processes of the same
    user, such as a Quicken reader's child (#878), from the start: not only
    once this process has read a file itself."""
    from purser import quicken_reader

    if not quicken_reader.not_dumpable():
        log.warning(
            "process environment stays readable by other processes of this user",
            reason="prctl(PR_SET_DUMPABLE, 0) failed or is not available",
        )


@app.command()
def serve() -> None:
    """Run migrations, then serve the API with the in-process scheduler."""
    _require_encryption_key()
    settings = get_settings()
    configure_logging(settings.log_level)
    _close_proc_entry()
    _run_migrations_checked()
    log.info("migrations applied")
    # First-run setup needs the code this prints (issue #657, decision 157):
    # one log line, at every start, until the first administrator exists.
    from purser.admin import setup_code

    setup_code.announce()

    scheduler = None
    if not settings.disable_scheduler:
        from purser.scheduler import build_scheduler

        scheduler = build_scheduler()
        scheduler.start()
    # Searchable text in memory (#141, DESIGN §9), built in the background:
    # searches decrypt per row until it is ready, so serving never waits.
    from purser.search import textcache

    textcache.start_background()
    # Forwarded headers only from the proxies the operator names (#784,
    # decision 164). The app applies them itself (api.middleware.
    # ForwardedHeaders, from FORWARDED_ALLOW_IPS), so uvicorn's own proxy
    # handling is off: its default believes X-Forwarded-For and
    # X-Forwarded-Proto from 127.0.0.1 and ::1, which let any caller on
    # loopback pick its own throttle key.
    from purser import network

    trusted = network.trusted_proxies()
    if trusted is None:
        log.info(
            "forwarded headers not trusted",
            reason=f"{network.TRUST_SETTING} is not set",
            hint=f"needed only behind a reverse proxy: set {network.TRUST_SETTING} to its address",
        )
    elif network.trusts_everyone(trusted):
        log.warning(
            "forwarded headers trusted from every address",
            from_addresses=trusted,
            consequence=(
                "any client can choose the address that sign-in and setup-code throttling "
                "count and the audit log records"
            ),
            fix=f"set {network.TRUST_SETTING} to the reverse proxy's address only",
        )
    else:
        log.info("forwarded headers trusted", from_addresses=trusted)
    try:
        uvicorn.run(
            "purser.api.app:create_app",
            factory=True,
            host=settings.host,
            port=settings.port,
            log_config=None,
            proxy_headers=False,
        )
    finally:
        if scheduler is not None:
            scheduler.shutdown(wait=False)


@app.command()
def seed_demo(
    force: bool = typer.Option(
        False,
        "--force",
        help="Seed even though the database already holds user data "
        "(real accounts, transactions, or connections). The run is audited.",
    ),
) -> None:
    """Seed a small realistic demo dataset (accounts, two complete months of
    transactions and the current month to date, a transfer pair a month, one
    recurring bill). Skips silently when the database already holds user
    data unless --force is given."""
    _require_settings()
    configure_logging(get_settings().log_level)
    from purser.seed import seed_demo_command

    seed_demo_command(force=force)


@app.command()
def worker() -> None:
    """Run only the scheduled jobs (optional role split; same image)."""
    _require_encryption_key()
    settings = get_settings()
    configure_logging(settings.log_level)
    _close_proc_entry()
    _run_migrations_checked()

    from purser.scheduler import build_scheduler

    scheduler = build_scheduler()
    scheduler.start()
    log.info("worker started")
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        scheduler.shutdown(wait=False)


@app.command("reset-password")
def reset_password(
    email: Annotated[str, typer.Argument(help="The email of the user who forgot the password.")],
    cancel: Annotated[
        bool,
        typer.Option(
            "--cancel",
            help="Withdraw the account's outstanding reset code instead of issuing one.",
        ),
    ] = False,
) -> None:
    """Print a one-time code that lets this user choose a new password.

    For a person who cannot sign in, a sole administrator included (#785,
    decision 164). Run it where Purser runs: `docker compose exec purser
    purser reset-password you@example.com`. The person enters their email,
    the code and a new password on Purser's reset page; nobody types or sees
    the password here. The code works once, for one hour. The user's browser
    sign-ins end now; the current password works until the code is used, and
    API tokens keep working. Audited as `user.password_reset_issued`. The
    code is printed here only: never logged, never in the audit log.
    Whoever can run this controls the installation already.

    While a code from this command is outstanding, Purser's web app and API
    can neither withdraw nor replace it, whoever asks (#870): run the command
    again to replace it, or with `--cancel` to withdraw it.
    """
    _require_encryption_key()
    configure_logging(get_settings().log_level)
    _run_migrations_checked()

    from purser.admin.password import reset_password_command

    raise typer.Exit(reset_password_command(email, cancel=cancel))


@app.command("import-quicken")
def import_quicken(
    path: Annotated[
        Path,
        typer.Argument(
            help="The Quicken for Mac data file: the file named 'data' inside the "
            ".quicken bundle, or the bundle folder itself."
        ),
    ],
    request: Annotated[
        Path | None,
        typer.Option(
            "--request",
            help="A JSON file with the import options, the same as the REST request: "
            "account_map, category_map, category_overrides, account_options, "
            "uncleared_older_than, close_closed.",
        ),
    ] = None,
    write_request: Annotated[
        Path | None,
        typer.Option(
            "--write-request",
            help="On a dry run, write a starting request to this file: every account "
            "with history set to be created at its suggested type and path.",
        ),
    ] = None,
    apply: Annotated[
        bool, typer.Option("--apply", help="Import (default is a dry run that writes nothing).")
    ] = False,
    as_json: Annotated[
        bool, typer.Option("--json", help="Print the full preview or result as JSON.")
    ] = False,
) -> None:
    """Import a Quicken for Mac data file from this machine's disk.

    Reads the file directly (read-only): every account, open or closed, its
    register rows, split lines, categories and exact transfer links. A dry
    run by default: it prints each account with what would be imported and
    the file's balance at each year end, and changes nothing. With --request
    and --apply it imports through the same pipeline as the QIF and CSV
    imports (content-hash idempotent: a second run creates nothing), then
    prints the ledger's balance beside the file's.

    Quit Quicken first, or copy the .quicken file while Quicken is closed.
    An operator command: it needs the database and the encryption key, not a
    token, and its audit rows (`quicken.import`, `account.create`,
    `account.close`) carry no actor. Run it where Purser runs, for example
    `docker compose exec purser purser import-quicken /data/Example.quicken`.
    """
    _require_encryption_key()
    configure_logging(get_settings().log_level)
    _close_proc_entry()
    _run_migrations_checked()

    from purser.admin.quicken import run_import

    run_import(
        path, request_file=request, write_request=write_request, apply=apply, as_json=as_json
    )


@admin_app.command("delete-account")
def delete_account(
    ref: str = typer.Argument(..., help="Account path or UUID to hard-delete."),
    yes: bool = typer.Option(
        False, "--yes", help="Execute the delete (default is a dry-run pre-flight report)."
    ),
) -> None:
    """Hard-delete a DUPLICATE account and free its content hashes for re-import.

    Dry-run by default: prints a pre-flight report and changes nothing. Pass
    --yes to execute. Refuses on virtual / SimpleFIN-attached / parent accounts.
    """
    _require_encryption_key()
    configure_logging(get_settings().log_level)
    _run_migrations_checked()

    from purser.admin.account_delete import run_delete

    run_delete(ref, execute=yes)


@admin_app.command("move-opening-balances")
def move_opening_balances(
    yes: bool = typer.Option(
        False, "--yes", help="Move them (default is a dry run that lists them)."
    ),
) -> None:
    """Move imported opening balances out of income (issue #860).

    File imports book an account's opening balance against the system account
    equity.opening_balances, neither income nor spending. Imports made before
    that booked it to the category income.opening_balances, where it counts as
    income in the account's first year. This moves those rows: each is
    corrected through the ledger's reversal pair, dated its own date, so no
    account balance changes and importing the same file again still creates
    nothing. Rows booked there by hand are left alone; a row on a closed
    account is refused and listed (reopen the account, run this, close it).
    Dry run by default; --yes writes. Audited as
    `transaction.opening_balance_moved`.
    """
    _require_encryption_key()
    configure_logging(get_settings().log_level)
    _run_migrations_checked()

    from purser.admin.opening_balances import run_move

    run_move(execute=yes)


@admin_app.command("purge-feed-rows")
def purge_feed_rows(
    ref: str = typer.Argument(..., help="Account path or UUID whose feed rows to purge."),
    since: str | None = typer.Option(
        None, "--since", help="Only purge rows dated on/after this ISO date."
    ),
    yes: bool = typer.Option(
        False, "--yes", help="Execute the purge (default is a dry-run pre-flight report)."
    ),
    include_corrections: bool = typer.Option(
        False,
        "--include-corrections",
        help="Purge each corrected feed row's whole correction chain (refused without it).",
    ),
    keep_earlier_feeds: bool = typer.Option(
        False,
        "--keep-earlier-feeds",
        help="Keep the rows an earlier feed delivered (the account's feed was replaced or "
        "removed) and purge only what a replay rebuilds (refused without a choice).",
    ),
    include_earlier_feeds: bool = typer.Option(
        False,
        "--include-earlier-feeds",
        help="Delete the rows an earlier feed delivered too; a replay does not rebuild them.",
    ),
) -> None:
    """Hard-delete an account's FEED-ORIGIN rows so the archive can re-derive them.

    The repair half-step for wrong-imported feed data (e.g. a sign-inverted
    stream, issue #170): purge frees the content hashes, then
    `replay-archive` re-imports from raw_fetches — with `feed_invert` set,
    rows re-land corrected under their original identities. QIF/manual/agent
    rows are never touched. Dry-run by default.

    A replay re-imports only the bank account that feeds the account now, so
    rows an earlier feed delivered (#786) are refused unless you keep them
    (`--keep-earlier-feeds`) or delete them knowingly
    (`--include-earlier-feeds`).
    """
    if keep_earlier_feeds and include_earlier_feeds:
        typer.echo(
            "error: --keep-earlier-feeds and --include-earlier-feeds exclude each other", err=True
        )
        raise typer.Exit(2)
    _require_encryption_key()
    configure_logging(get_settings().log_level)
    _run_migrations_checked()

    from datetime import date as date_type

    from purser.admin.feed_repair import run_purge

    run_purge(
        ref,
        since=date_type.fromisoformat(since) if since else None,
        execute=yes,
        include_corrections=include_corrections,
        earlier_feeds=(
            "keep" if keep_earlier_feeds else "include" if include_earlier_feeds else "refuse"
        ),
    )


@admin_app.command("replay-archive")
def replay_archive(
    connection_id: str = typer.Argument(..., help="Connection UUID whose archive to replay."),
    since: str | None = typer.Option(
        None, "--since", help="Only replay fetches archived on/after this ISO date."
    ),
    yes: bool = typer.Option(
        False, "--yes", help="Execute the replay (default reports the plan only)."
    ),
) -> None:
    """Re-import a connection's archived payloads, oldest first.

    Content-hash idempotent: rows already in the ledger skip, purged rows
    re-land. Commits per fetch, so an interrupted replay keeps its progress
    and a re-run is safe.
    """
    _require_encryption_key()
    configure_logging(get_settings().log_level)
    _run_migrations_checked()

    from datetime import date as date_type

    from purser.admin.feed_repair import run_replay

    run_replay(connection_id, since=date_type.fromisoformat(since) if since else None, execute=yes)


@admin_app.command("purge-retired-rows")
def purge_retired_rows(
    ref: Annotated[
        str | None,
        typer.Argument(help="Account path or UUID whose rows to purge (omit with --all-accounts)."),
    ] = None,
    batch: Annotated[
        list[str] | None,
        typer.Option(
            "--batch",
            help="A creation batch to purge: its created_at timestamp exactly as the "
            "listing prints it (repeatable). Omit --batch and --row to list the batches.",
        ),
    ] = None,
    row: Annotated[
        list[str] | None,
        typer.Option(
            "--row",
            help="A hand-entered or imported row to purge, by the id of any row of its "
            "correction chain (repeatable): an old-form opening balance, a patch row.",
        ),
    ] = None,
    all_accounts: Annotated[
        bool,
        typer.Option(
            "--all-accounts",
            help="Select the batches on every account (a multi-account import is one "
            "batch), so a transfer between two of its accounts goes whole.",
        ),
    ] = False,
    include_corrections: Annotated[
        bool,
        typer.Option(
            "--include-corrections",
            help="Remove each corrected row with its whole correction chain "
            "(recategorizations, conversions to a transfer: the other leg goes too).",
        ),
    ] = False,
    unlink: Annotated[
        bool,
        typer.Option(
            "--unlink",
            help="Undo links to rows outside the selection instead of refusing: restore "
            "rows merged into removed transfers, revert transfers that absorbed selected "
            "rows to the rows they were made from, release matched bills.",
        ),
    ] = False,
    full: Annotated[
        bool,
        typer.Option(
            "--full",
            help="List every row of each list in the report instead of the first 10.",
        ),
    ] = False,
    apply: Annotated[
        bool,
        typer.Option("--apply", "--yes", help="Execute the purge (default is a dry run)."),
    ] = False,
) -> None:
    """Remove an import batch or hand-entered rows, with everything derived from them.

    For rows no feed can rebuild (issues #284, #846, #847): an import's
    creation batch (QIF, CSV, Quicken, or a retired ingest's), or rows a person
    or an agent entered. Without --batch or --row, lists the batches. The dry
    run prints the rows that go (every one with --full), every outside row that
    comes back, every transfer that absorbed a selected row, each
    account's balance change, starting balance and reconciliations after, and
    what it refuses; --apply hard-deletes exactly that, audited. Manual imports
    are batches too — name only the batch you mean.
    """
    _require_encryption_key()
    configure_logging(get_settings().log_level)
    _run_migrations_checked()

    from purser.admin.retired_rows import run_purge_retired

    run_purge_retired(
        ref,
        batch_values=batch or [],
        row_values=row or [],
        unlink=unlink,
        execute=apply,
        include_corrections=include_corrections,
        all_accounts=all_accounts,
        full=full,
    )


@admin_app.command("withdraw-reconciliation")
def withdraw_reconciliation(
    ref: Annotated[str, typer.Argument(help="Account path or UUID.")],
    as_of: Annotated[
        str | None,
        typer.Option(
            "--as-of", help="The reconciliation's date (ISO). Omit to list the account's."
        ),
    ] = None,
    include_later: Annotated[
        bool,
        typer.Option("--include-later", help="Withdraw every later reconciliation too."),
    ] = False,
    keep_later: Annotated[
        bool,
        typer.Option(
            "--keep-later",
            help="Leave later reconciliations in place; they then read out of balance.",
        ),
    ] = False,
    include_reviewed: Annotated[
        bool,
        typer.Option(
            "--include-reviewed",
            help="Withdraw even an adjustment a person accepted or explained.",
        ),
    ] = False,
    unlink: Annotated[
        bool,
        typer.Option(
            "--unlink",
            help="Undo links from the adjustment's lineage to rows outside it instead of refusing.",
        ),
    ] = False,
    full: Annotated[
        bool,
        typer.Option(
            "--full",
            help="List every row of each list in the report instead of the first 10.",
        ),
    ] = False,
    apply: Annotated[
        bool,
        typer.Option("--apply", "--yes", help="Execute (default is a dry run)."),
    ] = False,
) -> None:
    """Withdraw a reconciliation: delete its adjustment (with its lineage) and its claim.

    For a reconciliation whose adjustment plugged history that has since been
    imported (issue #847). Refused while later reconciliations build on it or
    a person accepted or explained the adjustment, unless asked explicitly.
    Dry run by default; audited.
    """
    if include_later and keep_later:
        typer.echo("error: --include-later and --keep-later exclude each other", err=True)
        raise typer.Exit(2)
    _require_encryption_key()
    configure_logging(get_settings().log_level)
    _run_migrations_checked()

    from datetime import date as date_type

    from purser.admin.reconciliation_withdraw import run_withdraw

    try:
        on = date_type.fromisoformat(as_of) if as_of else None
    except ValueError as exc:
        typer.echo(f"error: {as_of!r} is not an ISO date", err=True)
        raise typer.Exit(2) from exc
    run_withdraw(
        ref,
        as_of=on,
        later="include" if include_later else "keep" if keep_later else "refuse",
        include_reviewed=include_reviewed,
        unlink=unlink,
        execute=apply,
        full=full,
    )


@admin_app.command("rotate-key")
def rotate_key() -> None:
    """Re-encrypt every encrypted column under the new primary key (#137).

    Run with both keys configured (`PURSER_ENCRYPTION_KEY="<new>,<old>"`, or
    `<new>,<old>` in the file PURSER_ENCRYPTION_KEY_FILE names); MultiFernet
    re-wraps each ciphertext under the new primary without exposing plaintext.
    Blind indexes and content hashes stay byte-identical (the wrapped DEK rows
    are re-wrapped, not re-derived). Restart every running Purser process with
    both keys before you run it (or stop them), and drop the old key and
    restart again afterwards.
    """
    _require_encryption_key()
    configure_logging(get_settings().log_level)

    from purser.admin.rotate_key import run_rotate

    run_rotate()


@admin_app.command("rotate-plaid-tokens", hidden=True)  # Plaid is not released (#1030)
def rotate_plaid_tokens() -> None:
    """Have Plaid issue a new access token for every Plaid link (#688).

    For use after a suspected leak of the database or its backups: Plaid's
    `/item/access_token/invalidate` returns a new token and the old one
    stops working at once. Each link is rotated and committed on its own and
    audited as `connection.rotate_token`; a link Plaid refuses is reported
    and left as it was. Needs the Plaid keys stored in Settings. Prints only
    institution names and outcomes, never a token.
    """
    from purser.api.plaid import UNAVAILABLE

    if not get_settings().plaid_enabled:  # Plaid is not released (#1030)
        typer.echo(UNAVAILABLE, err=True)
        raise typer.Exit(1)
    _require_encryption_key()
    configure_logging(get_settings().log_level)
    _run_migrations_checked()

    from purser.db import get_sessionmaker
    from purser.feed import plaid_link

    failed = 0
    with get_sessionmaker()() as session:
        items = plaid_link.active_items(session)
        if not items:
            typer.echo("No Plaid links to rotate.")
            return
        for item in items:
            label = item.institution_name or str(item.connection_id)
            try:
                plaid_link.rotate_token(
                    session, connection_id=item.connection_id, actor_token_id=None
                )
                session.commit()
                typer.echo(f"rotated: {label}")
            except plaid_link.PlaidLinkError as exc:
                session.rollback()
                failed += 1
                typer.echo(f"not rotated: {label}: {exc}", err=True)
    if failed:
        raise typer.Exit(1)


if __name__ == "__main__":
    app()
