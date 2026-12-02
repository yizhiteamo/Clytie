import json

import pytest

from clytie.plugin_host.manifests import ManifestError, read_manifest
from clytie.sdk.testing.samples import sample_invocation

from .test_host_discovery import ROOT, make_manifest


def sample_manifest(tmp_path, *, maximum=4, permission=True, sdk=">=0.29,<1", own_images=False):
    tool = json.loads((ROOT / "plugins/echo-tool/plugin.json").read_bytes())["contributes"][
        "tools"
    ][0]
    if maximum is not None:
        tool["image_input"] = {"max": maximum}
    if own_images:
        tool["parameters"]["properties"]["images"] = {"type": "string"}
    return make_manifest(
        tmp_path,
        "fictional-reader",
        contributes={"tools": [tool]},
        permissions=["media.inbound.read"] if permission else [],
        requires={"sdk": sdk},
    )


@pytest.mark.parametrize(
    "kwargs,field",
    [
        ({"maximum": 0}, "image_input"),
        ({"maximum": 9}, "image_input"),
        ({"maximum": 1.5}, "image_input"),
        ({"permission": False}, "image_input"),
        ({"own_images": True}, "parameters"),
        ({"sdk": ">=0.28,<1"}, "requires/sdk"),
        ({"sdk": ">=0.29rc1,<1"}, "requires/sdk"),
    ],
)
def test_image_input_rejects_invalid_manifest(tmp_path, kwargs, field):
    with pytest.raises(ManifestError) as error:
        read_manifest(sample_manifest(tmp_path, **kwargs), repo_root=ROOT)
    assert any(field in issue.pointer for issue in error.value.issues)


@pytest.mark.parametrize("maximum", [1, 8])
def test_image_input_accepts_supported_limits(tmp_path, maximum):
    m = read_manifest(sample_manifest(tmp_path, maximum=maximum), repo_root=ROOT)
    assert m.data["contributes"]["tools"][0]["image_input"]["max"] == maximum


def test_image_input_reserves_images_in_composed_arguments_but_not_nested_objects(tmp_path):
    path = sample_manifest(tmp_path)
    manifest = json.loads(path.read_bytes())
    params = manifest["contributes"]["tools"][0]["parameters"]
    inner = {"properties": {"images": {"type": "string"}}}
    params["$defs"] = {"inner": inner}
    params["properties"]["example"] = {"$ref": "#/$defs/inner"}
    path.write_text(json.dumps(manifest), encoding="utf-8")
    read_manifest(path, repo_root=ROOT)
    params["allOf"] = [{"$ref": "#/$defs/inner"}]
    path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ManifestError, match="images reserved"):
        read_manifest(path, repo_root=ROOT)


def test_old_tool_keeps_ordinary_images_argument_and_empty_invocation(tmp_path):
    path = sample_manifest(
        tmp_path, maximum=None, permission=False, sdk=">=0.8,<1", own_images=True
    )
    m = read_manifest(path, repo_root=ROOT)
    assert (
        m.data["contributes"]["tools"][0]["parameters"]["properties"]["images"]["type"] == "string"
    )
    assert not sample_invocation().images
