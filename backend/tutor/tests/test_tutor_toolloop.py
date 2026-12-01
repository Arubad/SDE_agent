from backend.tutor.tutor.toolloop import drop_typed_markers


def test_drops_markers_the_model_typed():
    assert drop_typed_markers("Pods share a network.[1] Most hold one container [2][3].") == \
        "Pods share a network. Most hold one container."
    assert drop_typed_markers("Resources[12] matter.") == "Resources matter."


def test_keeps_code_links_and_footnotes():
    text = ("Use `arr[1]` here.\n\n```yaml\nargs: [1]\nports: [8080]\n```\n"
            "See [1](https://docs.example/a) and [the docs][1], or [^1].\n\n[1]: https://docs.example/a")
    assert drop_typed_markers(text) == text


def test_text_without_markers_is_unchanged():
    assert drop_typed_markers("No markers here, just [brackets] and a list [a, b].") == \
        "No markers here, just [brackets] and a list [a, b]."
