"""Black-box wrapper around the Faustyna workflow: idea + env vars in, deployed app out."""


class FactoryError(Exception):
    """An error whose message is safe and useful to show to the end user."""
