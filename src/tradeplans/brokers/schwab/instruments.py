"""Normalize supported Schwab instrument classifications without changing wire data."""

def instrument_key(instrument):
    """Canonical asset/symbol identity for equity, ETF and option ownership.

    Schwab accepts EQUITY for ETF orders but can return COLLECTIVE_INVESTMENT
    with type EXCHANGE_TRADED_FUND. Other collective investments are not equity.
    """
    asset = instrument.get("assetType")
    if asset == "COLLECTIVE_INVESTMENT" and instrument.get("type") == "EXCHANGE_TRADED_FUND":
        asset = "EQUITY"
    return asset, instrument.get("symbol")
