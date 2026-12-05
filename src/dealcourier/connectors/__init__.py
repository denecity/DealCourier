"""Listing sources behind one contract (see base.py), keyed by name."""

from dealcourier.connectors.base import Connector, Query, Result, Sighting  # noqa: F401


def registry() -> dict[str, type[Connector]]:
    # Imported here so importing the package stays cheap and import-cycle free.
    from dealcourier.connectors.ebay import Ebay
    from dealcourier.connectors.flatfox import Flatfox
    from dealcourier.connectors.immobilier import Immobilier
    from dealcourier.connectors.immostreet import ImmoStreet
    from dealcourier.connectors.kleinanzeigen import Kleinanzeigen
    from dealcourier.connectors.mailbox import Mailbox
    from dealcourier.connectors.realadvisor import RealAdvisor
    from dealcourier.connectors.ricardo import Ricardo
    from dealcourier.connectors.tutti import Anibis, Tutti

    return {c.name: c for c in (Tutti, Ricardo, Anibis, Ebay, Kleinanzeigen, Flatfox, ImmoStreet,
                                     RealAdvisor, Immobilier, Mailbox)}
