"""
TLS configuration for the SFQ library.

Every Salesforce connection made by the library uses an :class:`ssl.SSLContext`
built here. Salesforce requires TLS 1.2 or later, and SFQ additionally enforces
TLS 1.3 as the minimum version by default.
"""

import ssl

from .exceptions import ConfigurationError
from .utils import get_logger

logger = get_logger(__name__)


def create_ssl_context(tls_1_3_minimum: bool = True) -> ssl.SSLContext:
    """
    Build the SSL context used for Salesforce HTTPS connections.

    :param tls_1_3_minimum: When ``True`` (the default), require TLS 1.3. If the
        interpreter/OpenSSL default is already 1.3 or higher it is kept as-is;
        otherwise the context's minimum version is raised to 1.3. When
        ``False``, the interpreter default is left untouched.
    :return: A configured :class:`ssl.SSLContext`
    :raises ConfigurationError: If TLS 1.3 is required but this Python/OpenSSL
        build does not support it
    """
    context = ssl.create_default_context()

    if not tls_1_3_minimum:
        logger.trace(
            "TLS 1.3 minimum disabled; using default minimum version %s",
            context.minimum_version,
        )
        return context

    if context.minimum_version >= ssl.TLSVersion.TLSv1_3:
        logger.trace(
            "Default TLS minimum version %s already meets 1.3", context.minimum_version
        )
        return context

    if not getattr(ssl, "HAS_TLSv1_3", False):
        raise ConfigurationError(
            "tls_1_3_minimum=True requires TLS 1.3, but this Python/OpenSSL "
            "build does not support it. Pass tls_1_3_minimum=False to use the "
            "interpreter default."
        )

    context.minimum_version = ssl.TLSVersion.TLSv1_3
    logger.trace("Raised TLS minimum version to %s", context.minimum_version)
    return context
