"""Connected Slack channels default to two-way (read-write) threads: add `slack_thread_links.managed` to distinguish
channel-list links from manually linked threads, index active links for socket catch-up, and re-gate existing
read-only channel links as two-way links with a fresh outbound fence. Idempotent."""


def up(conn):
    cols = {row[1] for row in conn.execute("PRAGMA table_info(slack_thread_links)")}
    if "managed" not in cols:
        conn.execute("ALTER TABLE slack_thread_links ADD COLUMN managed INTEGER NOT NULL DEFAULT 0")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS slack_thread_links_active "
        "ON slack_thread_links(state) WHERE state='active' AND channel_id<>''"
    )
    # Active read-only links re-enter `requested` with a fresh outbound fence (`activated_at=''`) and empty audience
    # so the gateway upgrades public channels to company threads, adds mapped members on private channels, and attaches
    # outside delivery to the root and existing sub-threads without exporting pre-upgrade Tico-only messages.
    conn.execute(
        "UPDATE slack_thread_links "
        "SET read_only=0, managed=1, state='requested', audience='', activated_at='', reason='', "
        "updated_at=strftime('%Y-%m-%dT%H:%M:%fZ', 'now') "
        "WHERE read_only=1 AND state='active'"
    )
    conn.execute(
        "UPDATE slack_thread_links "
        "SET read_only=0, managed=1, audience='', updated_at=strftime('%Y-%m-%dT%H:%M:%fZ', 'now') "
        "WHERE read_only=1 AND state IN ('requested', 'suspended', 'refused')"
    )
    conn.execute("UPDATE slack_thread_links SET managed=1 WHERE read_only=1 AND state='unlinked'")
