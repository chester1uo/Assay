"""Price and liquidity features for ordered order-book snapshots."""

import numpy as np

from ._base import as_float
from .registry import op
from .time_series import ts_delay


def _valid_prices(bid, ask):
    return np.isfinite(bid) & np.isfinite(ask) & (bid > 0) & (ask >= bid)


def _valid_sizes(bid_size, ask_size):
    return (np.isfinite(bid_size) & np.isfinite(ask_size)
            & (bid_size >= 0) & (ask_size >= 0) & (bid_size + ask_size > 0))


@op("book_mid", 2, 2, signature="book_mid(bid_price, ask_price)", category="microstructure")
def book_mid(bid_price, ask_price):
    bid, ask = map(as_float, (bid_price, ask_price))
    return np.where(_valid_prices(bid, ask), bid + (ask - bid) / 2, np.nan)


@op("book_spread_bps", 2, 2, signature="book_spread_bps(bid_price, ask_price)",
    category="microstructure", output_range="[0, inf) bps")
def book_spread_bps(bid_price, ask_price):
    mid = book_mid(bid_price, ask_price)
    return (as_float(ask_price) - as_float(bid_price)) / mid * 10_000


@op("book_imbalance", 2, 2, signature="book_imbalance(bid_size, ask_size)",
    category="microstructure", output_range="[-1, 1]")
def book_imbalance(bid_size, ask_size):
    """Relative excess bid size, using touch sizes or summed depth on each side."""
    bid, ask = map(as_float, (bid_size, ask_size))
    total = np.where(_valid_sizes(bid, ask), bid + ask, np.nan)
    return (bid - ask) / total


@op("book_microprice", 4, 4, signature="book_microprice(bid_price, ask_price, bid_size, ask_size)",
    category="microstructure")
def book_microprice(bid_price, ask_price, bid_size, ask_size):
    """Opposite-side-size weighted touch price."""
    mid = book_mid(bid_price, ask_price)
    imbalance = book_imbalance(bid_size, ask_size)
    return mid + (as_float(ask_price) - as_float(bid_price)) / 2 * imbalance


@op("book_ofi", 4, 4, signature="book_ofi(bid_price, ask_price, bid_size, ask_size)",
    category="microstructure", common_errors=["requires two consecutive valid observations"])
def book_ofi(bid_price, ask_price, bid_size, ask_size):
    """Signed change in touch supply and demand between adjacent rows, in shares."""
    bid, ask, bs, az = np.broadcast_arrays(*map(as_float, (bid_price, ask_price, bid_size, ask_size)))
    prior_bid, prior_ask, prior_bs, prior_az = (ts_delay(x, 1) for x in (bid, ask, bs, az))
    valid = (_valid_prices(bid, ask) & _valid_sizes(bs, az)
             & _valid_prices(prior_bid, prior_ask) & _valid_sizes(prior_bs, prior_az))
    bid_flow = np.where(bid >= prior_bid, bs, 0) - np.where(bid <= prior_bid, prior_bs, 0)
    ask_flow = np.where(ask <= prior_ask, az, 0) - np.where(ask >= prior_ask, prior_az, 0)
    return np.where(valid, bid_flow - ask_flow, np.nan)


@op("book_passive_flow", 4, 4, signature="book_passive_flow(bid_add, ask_add, bid_cancel, ask_cancel)",
    category="microstructure", output_range="[-1, 1]")
def book_passive_flow(bid_add, ask_add, bid_cancel, ask_cancel):
    """Normalize bid adds and ask cancels against opposing passive flow."""
    bid_add, ask_add, bid_cancel, ask_cancel = np.broadcast_arrays(
        *map(as_float, (bid_add, ask_add, bid_cancel, ask_cancel)))
    valid = ((bid_add >= 0) & (ask_add >= 0) & (bid_cancel >= 0) & (ask_cancel >= 0))
    total = bid_add + ask_add + bid_cancel + ask_cancel
    pressure = (bid_add + ask_cancel) - (ask_add + bid_cancel)
    result = np.divide(pressure, total, out=np.zeros_like(total), where=valid & np.isfinite(total) & (total > 0))
    return np.where(valid & np.isfinite(total), result, np.nan)


__all__ = ["book_mid", "book_spread_bps", "book_imbalance", "book_microprice", "book_ofi", "book_passive_flow"]
