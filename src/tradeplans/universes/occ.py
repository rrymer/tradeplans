"""OCC documented daily directory endpoint; raw data for schema validation."""
from datetime import date
from .sources import Download, download

URL = "https://marketdata.theocc.com/daily-delo-download"


def fetch_listed_products(report_date: date, *, fetch=download) -> Download:
    """Request a specific report date; never substitute another trading day."""
    if type(report_date) is not date:
        raise ValueError("A report date is required")
    return fetch("OCC", URL, params={"reportDate": report_date.strftime("%Y%m%d"),
                                     "format": "xml"})
