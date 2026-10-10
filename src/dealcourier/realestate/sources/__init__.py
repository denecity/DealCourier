"""Real-estate sources, keyed by platform id."""

from dealcourier.realestate.sources.base import PropertySource


def registry() -> dict[str, type[PropertySource]]:
    # Imported here so importing the package stays cheap and import-cycle free.
    from dealcourier.realestate.sources.flatfox import FlatfoxSource
    from dealcourier.realestate.sources.realadvisor import RealAdvisorSource
    from dealcourier.realestate.sources.tutti import TuttiPropertySource

    return {
        "flatfox": FlatfoxSource,
        "realadvisor": RealAdvisorSource,
        "tutti": TuttiPropertySource,
    }
