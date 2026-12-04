"""Static checks of compose.demo.yaml and docker/demo.env.example (no Compose is run)."""

import importlib.util
from pathlib import Path

import yaml

from backend.core import config
from backend.tutor.demo import host
from backend.tutor.settings import load_settings

ROOT = Path(__file__).resolve().parents[3]


class _Loader(yaml.SafeLoader):
    pass


class _Tagged:
    def __init__(self, tag, value):
        self.tag, self.value = tag, value


for _tag in ("!override", "!reset"):
    _Loader.add_constructor(
        _tag,
        lambda loader, node, _t=_tag: _Tagged(
            _t,
            loader.construct_sequence(node, deep=True)
            if isinstance(node, yaml.SequenceNode)
            else loader.construct_mapping(node, deep=True)
            if isinstance(node, yaml.MappingNode)
            else loader.construct_scalar(node),
        ),
    )


def _load(name):
    return yaml.load((ROOT / name).read_text(), Loader=_Loader)


def _value(x):
    return x.value if isinstance(x, _Tagged) else x


def test_demo_compose_overrides():
    demo = _load("compose.demo.yaml")["services"]
    base = _load("compose.yaml")["services"]
    api = demo["api"]

    assert api["ports"].tag == "!override"
    assert api["ports"].value == ["127.0.0.1:8100:8000"]
    assert "RoadmapTutor/notes" not in str(_value(api["volumes"]))
    assert api["volumes"].tag == "!override"
    assert api["volumes"].value == ["whisper_models:/home/tutor/.cache/huggingface"]
    assert api["image"] == "roadmap-tutor-demo-api:local"
    assert api["image"] != base["api"]["image"]
    assert api["env_file"].tag == "!override"
    env_file = api["env_file"].value
    # The real file lives outside the repo (~/RoadmapTutor/demo/demo.env): ./demo always sets DEMO_ENV_FILE, and
    # Compose refuses to run the overlay without it. Nothing under backend/ can be baked into an image or uploaded.
    assert [e["path"] if isinstance(e, dict) else e for e in env_file] == [
        "${DEMO_ENV_FILE:?run ./demo, which sets DEMO_ENV_FILE}"]
    assert all(isinstance(e, dict) and e.get("required") is True for e in env_file)
    assert api["environment"]["DEMO_MODE"] == "true"
    assert api["environment"]["NOTES_EXPORT"] == "false"
    # only the host script needs the Worker URL and secret: the api never sees them
    assert api["environment"]["DEMO_SHARED_SECRET"] == ""
    assert api["environment"]["DEMO_WORKER_URL"] == ""
    # the owner's stack links each turn to Phoenix; the demo never does
    assert base["api"]["environment"]["PHOENIX_UI_URL"] == "http://127.0.0.1:6006"
    assert api["environment"]["PHOENIX_UI_URL"] == ""

    for name, svc in base.items():
        if name != "api" and "ports" in svc:
            ports = demo[name]["ports"]
            assert ports.tag == "!reset" and ports.value in ([], None), name


EXAMPLE = ROOT / "docker" / "demo.env.example"


def test_env_demo_example_has_no_gemini():
    assert not (ROOT / "backend" / ".env.demo.example").exists()
    text = EXAMPLE.read_text()
    assert "GEMINI_API_KEY" not in text
    lines = [ln for ln in text.splitlines() if ln.startswith("TRANSCRIPT_ROUTES=")]
    assert lines and "gemini" not in lines[0].lower()
    assert lines[0] == "TRANSCRIPT_ROUTES=captions,whisper"
    assert "~/RoadmapTutor/demo/demo.env" in text


def test_env_demo_example_boots_the_demo_api(monkeypatch):
    """The example with its blanks filled passes the real settings loader and validate(), as the demo api sees it:
    compose.yaml's and compose.demo.yaml's `environment` win over the env file. The demo image has faster-whisper
    because ./demo builds it with INSTALL_WHISPER=true (asserted in test_demo_host)."""
    # every blank filled, except the optional cookies browser the shipped routes do not need
    filled = {k: (v or ("" if k == "YTDLP_COOKIES_BROWSER" else f"placeholder-{k.lower()}"))
              for k, v in host.read_env(EXAMPLE).items()}
    filled["PUBLIC_BASE_URL"] = "https://box.tail1234.ts.net"  # commented out in the example; ./demo asks for it
    base = _load("compose.yaml")["services"]["api"]["environment"]
    demo = _load("compose.demo.yaml")["services"]["api"]["environment"]
    env = {**filled, **base, **demo}
    monkeypatch.setattr(config, "PREMIUM_PASSCODE", "")
    monkeypatch.setattr(config, "GEMINI_API_KEY", "")
    real = importlib.util.find_spec
    monkeypatch.setattr(importlib.util, "find_spec",
                        lambda name, *a: object() if name == "faster_whisper" else real(name, *a))
    settings = load_settings(env)
    settings.validate()
    assert settings.demo_mode is True and settings.notes_export is False
    assert settings.transcript_routes == ("captions", "whisper")
