"""OAuth grants: one per signed-in device (#1330).

Every live browser session becomes a ``purser-web`` grant that owns it, so
Settings -> Signed-in devices lists the browsers already signed in.
"""

from alembic import op

revision = "0122"
down_revision = "0119"  # main's head: 0117 -> 0121 -> 0118 -> 0119
branch_labels = None
depends_on = None


_END_REASONS = (
    "'unsubscribed', 'expired', 'revoked', 'removed', 'destination_not_allowed', "
    "'retired', 'faulted'"
)


def upgrade() -> None:
    op.execute("""
        CREATE TABLE oauth_grants (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            user_id UUID NOT NULL REFERENCES users(id),
            client_id TEXT NOT NULL,
            device_name TEXT NOT NULL,
            scopes TEXT[] NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            activated_at TIMESTAMPTZ,
            last_used_at TIMESTAMPTZ,
            expires_at TIMESTAMPTZ NOT NULL,
            revoked_at TIMESTAMPTZ,
            code_hash TEXT UNIQUE,
            code_challenge TEXT,
            redirect_uri TEXT,
            refresh_family TEXT UNIQUE,
            refresh_hash TEXT,
            CHECK ((refresh_family IS NULL) = (refresh_hash IS NULL)),
            CHECK ((code_hash IS NULL) = (code_challenge IS NULL)),
            CHECK ((code_hash IS NULL) = (redirect_uri IS NULL))
        )
        """)
    op.execute("CREATE INDEX oauth_grants_user ON oauth_grants (user_id)")
    op.execute("ALTER TABLE api_tokens ADD COLUMN grant_id UUID REFERENCES oauth_grants(id)")
    op.execute("CREATE INDEX api_tokens_grant ON api_tokens (grant_id) WHERE grant_id IS NOT NULL")
    # Each live browser session gets the purser-web grant it would have had
    # if it had signed in on this version. The temporary column carries the
    # session's id into the grant so one UPDATE links them.
    op.execute("ALTER TABLE oauth_grants ADD COLUMN backfill_token UUID")
    op.execute("""
        INSERT INTO oauth_grants (user_id, client_id, device_name, scopes, created_at,
                                  activated_at, last_used_at, expires_at, backfill_token)
        SELECT user_id, 'purser-web', 'Web browser', scopes, created_at, created_at,
               last_used_at, expires_at, id
        FROM api_tokens
        WHERE kind = 'session' AND expires_at > now()
        """)
    op.execute("""
        UPDATE api_tokens t SET grant_id = g.id
        FROM oauth_grants g WHERE g.backfill_token = t.id
        """)
    op.execute("ALTER TABLE oauth_grants DROP COLUMN backfill_token")
    # An MCP event subscription is bound to the access token it was made
    # with, not only to its row: a native grant's row keeps its id while each
    # refresh replaces the token, and the old token's subscription must stop.
    op.execute("ALTER TABLE event_subscriptions ADD COLUMN token_hash TEXT")
    op.execute("""
        UPDATE event_subscriptions s SET token_hash = t.token_hash
        FROM api_tokens t WHERE t.id = s.token_id
        """)
    op.execute("ALTER TABLE event_subscriptions ALTER COLUMN token_hash SET NOT NULL")
    op.execute(
        "ALTER TABLE event_subscriptions DROP CONSTRAINT event_subscriptions_end_reason_check"
    )
    op.execute(f"""
        ALTER TABLE event_subscriptions ADD CONSTRAINT event_subscriptions_end_reason_check
        CHECK (end_reason IN ({_END_REASONS}, 'token_rotated'))
        """)


def downgrade() -> None:
    op.execute(
        "UPDATE event_subscriptions SET end_reason = 'revoked' WHERE end_reason = 'token_rotated'"
    )
    op.execute(
        "ALTER TABLE event_subscriptions DROP CONSTRAINT event_subscriptions_end_reason_check"
    )
    op.execute(f"""
        ALTER TABLE event_subscriptions ADD CONSTRAINT event_subscriptions_end_reason_check
        CHECK (end_reason IN ({_END_REASONS}))
        """)
    op.execute("ALTER TABLE event_subscriptions DROP COLUMN token_hash")
    op.execute("DROP INDEX api_tokens_grant")
    op.execute("ALTER TABLE api_tokens DROP COLUMN grant_id")
    op.execute("DROP TABLE oauth_grants")
