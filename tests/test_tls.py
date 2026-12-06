"""
Unit tests for the TLS context helper.

These tests do not make any network calls; they assert how the SSL context is
configured for the Salesforce connections.
"""

import ssl
from unittest.mock import patch

import pytest

from sfq.exceptions import ConfigurationError
from sfq.tls import create_ssl_context


class TestCreateSSLContext:
    """Tests for create_ssl_context."""

    def test_returns_ssl_context(self):
        """The helper must return a reusable SSLContext."""
        context = create_ssl_context()
        assert isinstance(context, ssl.SSLContext)

    def test_preserves_certificate_verification(self):
        """Enabling TLS 1.3 must not weaken the default verification settings."""
        context = create_ssl_context()
        assert context.verify_mode == ssl.CERT_REQUIRED
        assert context.check_hostname is True

    @pytest.mark.skipif(
        not getattr(ssl, "HAS_TLSv1_3", False),
        reason="TLS 1.3 is not available in this Python/OpenSSL build",
    )
    def test_default_requires_tls_1_3(self):
        """The default must raise the minimum version to TLS 1.3."""
        context = create_ssl_context()
        assert context.minimum_version >= ssl.TLSVersion.TLSv1_3

    def test_disabled_uses_interpreter_default(self):
        """tls_1_3_minimum=False must leave the default minimum version alone."""
        expected = ssl.create_default_context().minimum_version
        context = create_ssl_context(tls_1_3_minimum=False)
        assert context.minimum_version == expected

    @pytest.mark.skipif(
        not getattr(ssl, "HAS_TLSv1_3", False),
        reason="TLS 1.3 is not available in this Python/OpenSSL build",
    )
    def test_keeps_default_when_already_at_least_tls_1_3(self):
        """A default that already meets TLS 1.3 must be kept as-is."""
        default_context = ssl.create_default_context()
        default_context.minimum_version = ssl.TLSVersion.TLSv1_3

        with patch(
            "sfq.tls.ssl.create_default_context", return_value=default_context
        ):
            context = create_ssl_context()

        assert context is default_context
        assert context.minimum_version == ssl.TLSVersion.TLSv1_3

    def test_raises_when_tls_1_3_required_but_unsupported(self):
        """Requiring TLS 1.3 on an unsupported build must fail clearly."""
        with patch("sfq.tls.ssl.HAS_TLSv1_3", False):
            with pytest.raises(ConfigurationError, match="TLS 1.3"):
                create_ssl_context(tls_1_3_minimum=True)

    def test_opt_out_works_when_tls_1_3_unsupported(self):
        """The opt-out must not depend on TLS 1.3 being available."""
        with patch("sfq.tls.ssl.HAS_TLSv1_3", False):
            context = create_ssl_context(tls_1_3_minimum=False)

        assert context.minimum_version == ssl.create_default_context().minimum_version
