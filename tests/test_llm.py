import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sim import llm
from sim.config import load_dotenv


class LLMConfigTest(unittest.TestCase):
    def test_env_and_provider_prefix(self):
        env = {"SIM_LLM_BASE_URL": "http://example.test/v1/", "SIM_LLM_API_KEY": "k",
               "SIM_LLM_MODEL": "my-model", "SIM_LLM_PROVIDER": "local"}
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(llm.resolve_endpoint(),
                             ("http://example.test/v1", "k", "local", "my-model"))
            self.assertEqual(llm.resolve_endpoint("local/other")[3], "other")
            self.assertEqual(llm.resolve_endpoint("meta-llama/Llama-3")[3], "meta-llama/Llama-3")
            client = llm.LLMClient()
            self.assertEqual(client.base_url, "http://example.test/v1")
            self.assertEqual(client.context_limit, llm.DEFAULT_CONTEXT_LIMIT)

    def test_openai_fallback_and_limit(self):
        env = {"OPENAI_BASE_URL": "https://x/v1", "OPENAI_API_KEY": "o", "SIM_CONTEXT_LIMIT": "4096"}
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(llm.resolve_endpoint(), ("https://x/v1", "o", "openai", llm.DEFAULT_MODEL))
            self.assertEqual(llm.resolve_context_limit(), 4096)

    def test_dotenv_does_not_override_existing(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env"
            path.write_text("# comment\nA=1\nexport B='two words'\nA=2\n", encoding="utf-8")
            with patch.dict(os.environ, {"A": "keep"}, clear=True):
                load_dotenv(path)
                self.assertEqual(os.environ["A"], "keep")
                self.assertEqual(os.environ["B"], "two words")


if __name__ == "__main__":
    unittest.main()
