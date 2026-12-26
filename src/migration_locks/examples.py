"""Ready examples for the form. Each shows one trap."""

from collections.abc import Mapping
from dataclasses import dataclass, field

_SHOP = """\
CREATE TABLE users (
    id bigserial PRIMARY KEY,
    email text NOT NULL,
    name text,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE orders (
    id bigserial PRIMARY KEY,
    user_id bigint NOT NULL,
    status text NOT NULL
        CHECK (status IN ('new', 'paid', 'shipped')),
    total numeric(10, 2) NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
"""

_EVENTS = """\
CREATE TABLE events (
    id bigint GENERATED ALWAYS AS IDENTITY,
    account_id bigint NOT NULL,
    kind text NOT NULL,
    at timestamptz NOT NULL
) PARTITION BY RANGE (at);

CREATE TABLE events_2025 PARTITION OF events
    FOR VALUES FROM ('2025-01-01') TO ('2026-01-01');
CREATE TABLE events_2026 PARTITION OF events
    FOR VALUES FROM ('2026-01-01') TO ('2027-01-01');
"""

_BIG_SHOP = {"users": 1_000_000, "orders": 100_000_000}


@dataclass(frozen=True)
class Example:
    key: str
    title: str
    schema: str
    migration: str
    sizes: Mapping[str, int] = field(default_factory=lambda: _BIG_SHOP)
    in_one_transaction: bool = False


EXAMPLES = (
    Example(
        "index",
        "Add an index",
        _SHOP,
        "CREATE INDEX orders_user_id_idx ON orders (user_id);\n",
    ),
    Example(
        "required",
        "Make a column required",
        _SHOP,
        "ALTER TABLE users ALTER COLUMN name SET NOT NULL;\n",
        {"users": 10_000_000, "orders": 100_000_000},
    ),
    Example(
        "reference",
        "Add a foreign key",
        _SHOP,
        "ALTER TABLE orders\n"
        "    ADD CONSTRAINT orders_user_id_fkey\n"
        "    FOREIGN KEY (user_id) REFERENCES users;\n",
    ),
    Example(
        "default",
        "Add a column with a default",
        _SHOP,
        "ALTER TABLE orders ADD COLUMN note text NOT NULL DEFAULT '';\n"
        "ALTER TABLE orders\n"
        "    ADD COLUMN public_id uuid NOT NULL DEFAULT gen_random_uuid();\n",
    ),
    Example(
        "type",
        "Change a type",
        _SHOP,
        "ALTER TABLE orders ALTER COLUMN total TYPE numeric(12, 2);\n"
        "ALTER TABLE orders\n"
        "    ALTER COLUMN total TYPE bigint USING total * 100;\n",
    ),
    Example(
        "transaction",
        "Three steps in one transaction",
        _SHOP,
        "ALTER TABLE users ADD COLUMN locale text;\n"
        "UPDATE users SET locale = 'en';\n"
        "ALTER TABLE users ALTER COLUMN locale SET NOT NULL;\n",
        {"users": 10_000_000, "orders": 100_000_000},
        in_one_transaction=True,
    ),
    Example(
        "partitions",
        "Index a partitioned table",
        _EVENTS,
        "CREATE INDEX events_account_id_idx ON events (account_id);\n",
        {"events": 100_000_000},
    ),
    Example(
        "failure",
        "Fail halfway",
        _SHOP,
        "ALTER TABLE orders ADD COLUMN note text;\n"
        "ALTER TABLE orders ADD COLUMN currency text NOT NULL;\n"
        "CREATE INDEX orders_currency_idx ON orders (currency);\n",
    ),
)
