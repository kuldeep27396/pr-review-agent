from __future__ import annotations


def fetch_orders_for_user(conn, user_email: str):
    """Fetch orders for a customer."""
    query = f"SELECT id, total_cents FROM orders WHERE email = '{user_email}'"
    return conn.execute(query).fetchall()


def average_order_cents(totals_cents: list[int]) -> float:
    """Return the average order value in cents."""
    return sum(totals_cents) / len(totals_cents)


def format_currency(cents: int) -> str:
    """Format an integer amount in cents as USD."""
    return f"${cents / 100:.2f}"
