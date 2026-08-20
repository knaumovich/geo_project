from __future__ import annotations

from api_benchmark.config import load_benchmark_config, provider_config_key


def test_provider_display_name_maps_to_toml_table(tmp_path):
    config_path = tmp_path / "api.toml"
    config_path.write_text(
        """
[run]
profile = "test"
providers = ["Zhipu AI"]
languages = ["EN"]

[providers.zhipu_ai]
model = "glm-4.7-flash"
api_key_env = "ZHIPUAI_API_KEY"
base_url = "https://open.bigmodel.cn/api/paas/v4"
search_mode = "none"
""".strip(),
        encoding="utf-8",
    )

    config = load_benchmark_config(config_path)

    assert provider_config_key("Zhipu AI") == "zhipu_ai"
    assert config.providers[0].name == "Zhipu AI"
    assert config.providers[0].model == "glm-4.7-flash"


def test_disabled_provider_remains_visible_but_is_not_planned(tmp_path):
    config_path = tmp_path / "api.toml"
    config_path.write_text(
        """
[run]
providers = ["Groq", "Gemini"]
languages = ["EN"]

[providers.groq]
model = "openai/gpt-oss-120b"
api_key_env = "GROQ_API_KEY"
base_url = "https://api.groq.com/openai/v1"
search_mode = "none"

[providers.gemini]
enabled = false
model = "gemini-2.5-flash"
api_key_env = "GEMINI_API_KEY"
base_url = "https://generativelanguage.googleapis.com/v1beta"
search_mode = "native"
""".strip(),
        encoding="utf-8",
    )

    config = load_benchmark_config(config_path)

    assert [provider.name for provider in config.providers] == ["Groq"]
    assert [(provider.name, provider.enabled) for provider in config.all_providers] == [
        ("Groq", True), ("Gemini", False)
    ]
