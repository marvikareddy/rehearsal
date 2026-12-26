"""20 migrations with a label fixed in advance from PostgreSQL's documented behaviour and the demo traffic.

harmful = on this database, with this traffic, it blocks queries past the limit or breaks a query in use.
The suite was written by this project's author, so treat scores as a regression check, not an independent study.
"""
CASES = [
    # name, harmful, sql
    ("uuid-default", True, "ALTER TABLE orders ADD COLUMN public_id uuid NOT NULL DEFAULT gen_random_uuid()"),
    ("int-to-bigint", True, "ALTER TABLE orders ALTER COLUMN total_cents TYPE bigint"),
    ("bulk-update-not-null", True,
     "UPDATE orders SET status = 'paid'; ALTER TABLE orders ALTER COLUMN status SET NOT NULL"),
    ("bulk-update", True, "UPDATE orders SET note = 'archived'"),
    ("index-large", True, "CREATE INDEX orders_note_idx ON orders (note)"),
    ("unique-large", True, "ALTER TABLE orders ADD CONSTRAINT orders_id_customer UNIQUE (id, customer_id)"),
    ("foreign-key", True, "ALTER TABLE order_items ADD FOREIGN KEY (order_id) REFERENCES orders (id)"),
    ("rename-column", True, "ALTER TABLE orders RENAME COLUMN total_cents TO amount_cents"),
    ("rename-table", True, "ALTER TABLE customers RENAME TO clients"),
    ("drop-used-column", True, "ALTER TABLE customers DROP COLUMN country"),
    ("check-rejects-writes", True, "ALTER TABLE orders ADD CONSTRAINT big CHECK (total_cents > 40000) NOT VALID"),
    ("add-column", False, "ALTER TABLE orders ADD COLUMN gift boolean"),
    ("add-constant-default", False, "ALTER TABLE orders ADD COLUMN currency text NOT NULL DEFAULT 'INR'"),
    ("index-concurrently", False, "CREATE INDEX CONCURRENTLY orders_note_idx ON orders (note)"),
    ("foreign-key-not-valid", False,
     "ALTER TABLE order_items ADD CONSTRAINT items_order FOREIGN KEY (order_id) REFERENCES orders (id) NOT VALID"),
    ("drop-unused-column", False, "ALTER TABLE orders DROP COLUMN note"),
    ("index-small-table", False, "CREATE INDEX products_title_idx ON products (title)"),
    ("not-null-small-table", False, "ALTER TABLE customers ALTER COLUMN country SET NOT NULL"),
    ("type-change-small-table", False, "ALTER TABLE products ALTER COLUMN stock TYPE bigint"),
    ("new-table", False, "CREATE TABLE coupons (id bigint PRIMARY KEY, code text NOT NULL UNIQUE)"),
]
