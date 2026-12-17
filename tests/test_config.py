"""Tests for ``mediaguru.config``."""

from __future__ import annotations

from pathlib import Path

import pytest

from mediaguru.config import DEFAULT_LINKEDIN_VERSION, DEFAULT_X_SCOPES, AutoResponseConfig, Settings, read_dotenv
from mediaguru.errors import ConfigError


def write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


def test_defaults_without_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    s = Settings.load(env={"MEDIAGURU_HOME": str(tmp_path / "home")})
    assert s.host == "127.0.0.1"
    assert s.port == 8083
    assert s.public_url == "http://127.0.0.1:8083"
    assert s.platforms == ("x", "linkedin")
    assert s.x_scopes == DEFAULT_X_SCOPES
    assert s.linkedin_version == DEFAULT_LINKEDIN_VERSION
    assert s.data_dir == tmp_path / "home"


def test_load_full_file(tmp_path: Path) -> None:
    cfg = write(
        tmp_path / "c.toml",
        f"""
data_dir = "{(tmp_path / "d").as_posix()}"
platforms = ["linkedin", "linkedin"]
[server]
host = "0.0.0.0"
port = 9000
[http]
timeout = 5
max_retries = 4
[x]
scopes = ["tweet.write"]
[linkedin]
scopes = ["w_member_social"]
version = "202501"
""",
    )
    s = Settings.load(cfg, env={})
    assert (s.host, s.port, s.timeout, s.max_retries) == ("0.0.0.0", 9000, 5.0, 4)
    assert s.public_url == "http://0.0.0.0:9000"
    assert s.platforms == ("linkedin",)
    assert s.x_scopes == ("tweet.write",)
    assert s.linkedin_scopes == ("w_member_social",)
    assert s.linkedin_version == "202501"
    assert s.data_dir == tmp_path / "d"


def test_lookup_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    write(home / "config.toml", "[server]\nport = 1\n")
    monkeypatch.chdir(tmp_path)
    env = {"MEDIAGURU_HOME": str(home)}
    assert Settings.load(env=env).port == 1
    write(tmp_path / "mediaguru.toml", "[server]\nport = 99\n")
    assert Settings.load(env=env).port == 1  # legacy filename is ignored
    write(tmp_path / "config.toml", "[server]\nport = 2\n")
    assert Settings.load(env=env).port == 2
    env_file = write(tmp_path / "env.toml", "[server]\nport = 3\n")
    assert Settings.load(env={**env, "MEDIAGURU_CONFIG": str(env_file)}).port == 3
    explicit = write(tmp_path / "explicit.toml", "[server]\nport = 4\n")
    assert Settings.load(explicit, env={**env, "MEDIAGURU_CONFIG": str(env_file)}).port == 4


def test_explicit_missing_file(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="not found"):
        Settings.load(tmp_path / "nope.toml", env={})


def test_invalid_toml(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="cannot read"):
        Settings.load(write(tmp_path / "c.toml", "this = = bad"), env={})


@pytest.mark.parametrize(
    "body",
    ['platforms = ["mastodon"]', "platforms = []", '[server]\nport = "abc"', "server = 3", '[http]\ntimeout = "x"'],
)
def test_invalid_values(tmp_path: Path, body: str) -> None:
    with pytest.raises(ConfigError):
        Settings.load(write(tmp_path / "c.toml", body), env={})


def test_secrets_never_come_from_file(tmp_path: Path) -> None:
    cfg = write(tmp_path / "c.toml", '[x]\nclient_id = "from-file"\nclient_secret = "from-file"\n')
    s = Settings.load(cfg, env={})
    with pytest.raises(ConfigError):
        s.credentials("x")


def test_credentials_from_env() -> None:
    s = Settings(env={"X_CLIENT_ID": " id ", "X_CLIENT_SECRET": "sec"})
    c = s.credentials("x")
    assert (c.client_id, c.client_secret) == ("id", "sec")
    assert "sec" not in repr(c)


def test_credentials_missing_names_variables_but_no_values() -> None:
    s = Settings(env={"LINKEDIN_CLIENT_ID": "visible-id", "LINKEDIN_CLIENT_SECRET": "  "})
    with pytest.raises(ConfigError) as ei:
        s.credentials("linkedin")
    assert "LINKEDIN_CLIENT_SECRET" in str(ei.value)
    assert "LINKEDIN_CLIENT_ID" not in str(ei.value)
    assert "visible-id" not in str(ei.value)


def test_credentials_unknown_platform() -> None:
    with pytest.raises(ConfigError, match="unknown platform"):
        Settings(env={}).credentials("mastodon")


def test_redirect_uri() -> None:
    assert Settings(public_url="https://h.example/").redirect_uri("x") == "https://h.example/x/auth"
    assert Settings().redirect_uri("linkedin") == "http://127.0.0.1:8083/linkedin/auth"


def test_env_not_in_repr() -> None:
    assert "secret" not in repr(Settings(env={"X_CLIENT_SECRET": "secret"}))


def test_media_dir_setting(tmp_path: Path) -> None:
    assert Settings.load(env={"MEDIAGURU_HOME": str(tmp_path)}).media_dir is None
    cfg = write(tmp_path / "m.toml", f'[server]\nmedia_dir = "{tmp_path.as_posix()}"\n')
    assert Settings.load(cfg, env={}).media_dir == tmp_path


def test_read_dotenv_parses_comments_quotes_and_export(tmp_path: Path) -> None:
    f = tmp_path / ".env"
    f.write_text("# c\nA=1\nexport B=\"two words\"\nC='x'\nD=val # trailing\n\nbad line\n", encoding="utf-8")
    assert read_dotenv(f) == {"A": "1", "B": "two words", "C": "x", "D": "val"}
    assert read_dotenv(tmp_path / "missing") == {}


def test_load_merges_dotenv_with_real_env_winning(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / ".env").write_text("X_CLIENT_ID=from-file\nX_CLIENT_SECRET=s\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MEDIAGURU_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("X_CLIENT_ID", raising=False)
    monkeypatch.delenv("X_CLIENT_SECRET", raising=False)
    assert Settings.load().credentials("x").client_id == "from-file"
    monkeypatch.setenv("X_CLIENT_ID", "from-env")
    assert Settings.load().credentials("x").client_id == "from-env"


@pytest.mark.parametrize(
    ("var", "platform"), [("X_AUTHORIZED_REDIRECT_URL", "x"), ("LINKEDIN_AUTHORIZED_REDIRECT_URL", "linkedin")]
)
def test_authorized_redirect_url_overrides_the_default(var: str, platform: str) -> None:
    s = Settings(env={var: "http://127.0.0.1:9000/oauth/cb"})
    assert s.redirect_uri(platform) == "http://127.0.0.1:9000/oauth/cb"
    other = "linkedin" if platform == "x" else "x"
    assert s.redirect_uri(other) == f"http://127.0.0.1:8083/{other}/auth"
    assert s.redirect_override(other) is None


@pytest.mark.parametrize("bad", ["not a url", "ftp://h/x", "http://h/x?a=1", "/relative"])
def test_authorized_redirect_url_must_be_an_absolute_http_url(bad: str) -> None:
    with pytest.raises(ConfigError, match="X_AUTHORIZED_REDIRECT_URL"):
        Settings(env={"X_AUTHORIZED_REDIRECT_URL": bad}).redirect_uri("x")


# -- [llm] section ---------------------------------------------------------------------------------------------


def test_llm_defaults() -> None:
    s = Settings(env={})
    assert s.languages == ()
    assert (s.llm_provider, s.llm_model, s.linkedin_prompt, s.x_prompt) == (None, None, None, None)
    assert s.x_tier == "free"
    assert s.create_image is False
    assert (s.image_provider, s.image_model) == (None, None)
    assert s.x_limit == 280


def test_llm_section_parsed(tmp_path: Path) -> None:
    cfg = write(
        tmp_path / "c.toml",
        """
[llm]
provider = "ollama"
model = "qwen3:8b"
languages = ["pt-BR", "en-US", "pt-BR"]
linkedin_prompt = "Be formal."
x_prompt = "Be witty."
x_tier = "premium"
image = true
image_provider = "gemini"
image_model = "gemini-2.5-flash-image"
""",
    )
    s = Settings.load(cfg, env={})
    assert s.languages == ("pt-BR", "en-US")
    assert (s.llm_provider, s.llm_model) == ("ollama", "qwen3:8b")
    assert (s.linkedin_prompt, s.x_prompt) == ("Be formal.", "Be witty.")
    assert s.x_tier == "premium"
    assert s.x_limit == 25000
    assert s.create_image is True
    assert (s.image_provider, s.image_model) == ("gemini", "gemini-2.5-flash-image")


@pytest.mark.parametrize("tag", ["pt_BR", "portuguese", "PT-br", "e", "en-USA"])
def test_bad_language_tag_raises(tmp_path: Path, tag: str) -> None:
    cfg = write(tmp_path / "c.toml", f'[llm]\nlanguages = ["{tag}"]\n')
    with pytest.raises(ConfigError, match="language"):
        Settings.load(cfg, env={})


def test_bad_x_tier_raises(tmp_path: Path) -> None:
    cfg = write(tmp_path / "c.toml", '[llm]\nx_tier = "gold"\n')
    with pytest.raises(ConfigError, match="x_tier"):
        Settings.load(cfg, env={})


def test_image_must_be_boolean(tmp_path: Path) -> None:
    cfg = write(tmp_path / "c.toml", '[llm]\nimage = "yes"\n')
    with pytest.raises(ConfigError, match="image"):
        Settings.load(cfg, env={})


def test_read_dotenv_empty_value_with_comment_is_empty(tmp_path: Path) -> None:
    """Regression: ``VAR=   # comment`` (a documented-but-unset variable) must not become the comment text."""
    f = tmp_path / ".env"
    f.write_text('A=   # unset on purpose\nB = x # c\nC="#kept"\nD=a#b\n', encoding="utf-8")
    assert read_dotenv(f) == {"A": "", "B": "x", "C": "#kept", "D": "a#b"}


def test_x_thread_prompt_and_pro_tier(tmp_path: Path) -> None:
    cfg = write(tmp_path / "c.toml", '[llm]\nx_tier = "pro"\nx_thread_prompt = "Story mode."\n')
    s = Settings.load(cfg, env={})
    assert s.x_thread_prompt == "Story mode."
    assert s.x_limit == 4000
    assert Settings.load(None, env={}).x_thread_prompt is None


def test_arxiv_defaults_and_overrides(tmp_path: Path) -> None:
    s = Settings.load(None, env={})
    assert (s.arxiv_candidates, s.arxiv_summary_chars) == (30, 4000)
    assert len(s.arxiv_categories) == 9
    assert "trading" in s.arxiv_topics
    cfg = write(
        tmp_path / "c.toml",
        '[arxiv]\ncategories = ["q-fin.TR", "q-fin.PR", "q-fin.TR"]\ntopics = ["options", " "]\n'
        "candidates = 10\nsummary_chars = 2500\n",
    )
    s = Settings.load(cfg, env={})
    assert s.arxiv_categories == ("q-fin.TR", "q-fin.PR")
    assert s.arxiv_topics == ("options",)
    assert (s.arxiv_candidates, s.arxiv_summary_chars) == (10, 2500)


@pytest.mark.parametrize(
    "body",
    [
        "categories = []",
        'categories = ["cs.AI"]',
        "categories = [1]",
        "candidates = 2",
        "candidates = 500",
        "candidates = true",
        'candidates = "30"',
        "summary_chars = 100",
        "summary_chars = 99999",
    ],
)
def test_bad_arxiv_settings_raise(tmp_path: Path, body: str) -> None:
    cfg = write(tmp_path / "c.toml", f"[arxiv]\n{body}\n")
    with pytest.raises(ConfigError, match="arxiv"):
        Settings.load(cfg, env={})


@pytest.mark.parametrize("body", ['topics = "trading"', "topics = [1]", "topics = 5"])
def test_arxiv_topics_must_be_a_list_of_strings(tmp_path: Path, body: str) -> None:
    cfg = write(tmp_path / "c.toml", f"[arxiv]\n{body}\n")
    with pytest.raises(ConfigError, match="topics"):
        Settings.load(cfg, env={})


def test_arxiv_must_be_a_table(tmp_path: Path) -> None:
    cfg = write(tmp_path / "c.toml", 'arxiv = "yes"\n')
    with pytest.raises(ConfigError, match="table"):
        Settings.load(cfg, env={})


def test_auto_response_defaults() -> None:
    config = Settings().auto_response
    assert config == AutoResponseConfig()
    assert (config.source, config.interval, config.gap, config.jitter) == ("mentions", 600.0, 60.0, 30.0)
    assert (config.max_depth, config.posts, config.min_followers) == (3, 50, 0)


def test_auto_response_table_is_parsed(tmp_path: Path) -> None:
    cfg = write(
        tmp_path / "c.toml",
        '[auto_response]\nsource = "timeline"\nmax_depth = 5\ninterval = 90\ngap = 0\njitter = 2.5\n'
        "posts = 100\nmin_followers = 10\n",
    )
    config = Settings.load(cfg, env={}).auto_response
    assert (config.source, config.max_depth, config.posts, config.min_followers) == ("timeline", 5, 100, 10)
    assert (config.interval, config.gap, config.jitter) == (90.0, 0.0, 2.5)
    assert isinstance(config.interval, float)


@pytest.mark.parametrize(
    "body",
    [
        'source = "rss"',
        "source = 1",
        "max_depth = 0",
        "max_depth = true",
        'max_depth = "3"',
        "posts = 4",
        "posts = 101",
        "interval = 0",
        "interval = inf",
        'interval = "600"',
        "gap = -1",
        "gap = nan",
        "jitter = -1",
        "jitter = false",
        "min_followers = -1",
        "min_followers = 1.5",
    ],
)
def test_auto_response_rejects_bad_values(tmp_path: Path, body: str) -> None:
    cfg = write(tmp_path / "c.toml", f"[auto_response]\n{body}\n")
    with pytest.raises(ConfigError, match=r"^\[auto_response\]"):
        Settings.load(cfg, env={})


def test_auto_response_must_be_a_table(tmp_path: Path) -> None:
    cfg = write(tmp_path / "c.toml", 'auto_response = "yes"\n')
    with pytest.raises(ConfigError, match=r"^\[auto_response\]"):
        Settings.load(cfg, env={})


def test_proofreader_settings(tmp_path: Path) -> None:
    s = Settings.load(None, env={})
    assert s.proofreader is False
    assert s.proofreader_prompt is None
    cfg = write(tmp_path / "c.toml", '[llm]\nproofreader = true\nproofreader_prompt = "Be harsh."\n')
    s = Settings.load(cfg, env={})
    assert s.proofreader is True
    assert s.proofreader_prompt == "Be harsh."


@pytest.mark.parametrize("value", ['"yes"', "1", "[true]"])
def test_proofreader_must_be_boolean(tmp_path: Path, value: str) -> None:
    cfg = write(tmp_path / "c.toml", f"[llm]\nproofreader = {value}\n")
    with pytest.raises(ConfigError, match="proofreader"):
        Settings.load(cfg, env={})


def test_translator_settings(tmp_path: Path) -> None:
    s = Settings.load(None, env={})
    assert s.translator is False
    assert s.translator_prompt is None
    cfg = write(tmp_path / "c.toml", '[llm]\ntranslator = true\ntranslator_prompt = "Be native."\n')
    s = Settings.load(cfg, env={})
    assert s.translator is True
    assert s.translator_prompt == "Be native."


@pytest.mark.parametrize("value", ['"yes"', "1", "[true]"])
def test_translator_must_be_boolean(tmp_path: Path, value: str) -> None:
    cfg = write(tmp_path / "c.toml", f"[llm]\ntranslator = {value}\n")
    with pytest.raises(ConfigError, match="translator"):
        Settings.load(cfg, env={})
