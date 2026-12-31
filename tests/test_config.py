"""Tests for Phase 1 configuration handling."""

import os
import unittest
from unittest.mock import patch

from config import load_settings


class ConfigurationTests(unittest.TestCase):
    @patch("config.load_dotenv")
    def test_missing_credentials(self, _dotenv):
        with patch.dict(os.environ, {}, clear=True):
            settings = load_settings()
        self.assertFalse(any(settings.credential_status().values()))

    @patch("config.load_dotenv")
    def test_configured_credentials_are_not_in_repr(self, _dotenv):
        with patch.dict(os.environ, {"OPENAI_API_KEY": "test-secret"}, clear=True):
            settings = load_settings()
        self.assertTrue(settings.credential_status()["OPENAI_API_KEY"])
        self.assertNotIn("test-secret", repr(settings))

    @patch("config.load_dotenv")
    def test_whitespace_is_missing(self, _dotenv):
        with patch.dict(os.environ, {"WEB_SEARCH_API_KEY": "  "}, clear=True):
            settings = load_settings()
        self.assertFalse(settings.credential_status()["WEB_SEARCH_API_KEY"])

    @patch("config.load_dotenv")
    def test_tavily_key_is_loaded_without_exposure(self, _dotenv):
        with patch.dict(os.environ, {"TAVILY_API_KEY": "tavily-test-secret"}, clear=True):
            settings = load_settings()
        self.assertTrue(settings.credential_status()["TAVILY_API_KEY"])
        self.assertNotIn("tavily-test-secret", repr(settings))
