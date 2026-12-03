"""Static checks of compose.demo.yaml and backend/.env.demo.example (no Compose is run)."""

from pathlib import Path

import yaml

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
    assert [e["path"] if isinstance(e, dict) else e for e in env_file] == ["backend/.env.demo"]
    assert all(not isinstance(e, dict) or e.get("required", True) is True for e in env_file)
    assert api["environment"]["DEMO_MODE"] == "true"
    assert api["environment"]["NOTES_EXPORT"] == "false"

    for name, svc in base.items():
        if name != "api" and "ports" in svc:
            ports = demo[name]["ports"]
            assert ports.tag == "!reset" and ports.value in ([], None), name


def test_env_demo_example_has_no_gemini():
    text = (ROOT / "backend" / ".env.demo.example").read_text()
    assert "GEMINI_API_KEY" not in text
    lines = [ln for ln in text.splitlines() if ln.startswith("TRANSCRIPT_ROUTES=")]
    assert lines and "gemini" not in lines[0].lower()
    assert lines[0] == "TRANSCRIPT_ROUTES=captions,ytdlp_cookies,whisper"
