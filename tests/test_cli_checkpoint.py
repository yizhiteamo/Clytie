"""Only a temporary example instance and a hand-written fake executable."""

import json
import shutil
import sys
from types import SimpleNamespace

import yaml

from clytie.api.cli import CLI, plugin_command
from clytie.config import load_home

from .test_api_smoke import running_api
from .test_supervisor_smoke import ROOT


async def test_checkpoint_via_companion_api(tmp_path, monkeypatch, capsys):
    home = tmp_path / "fixture-home"
    shutil.copytree(ROOT / "examples/home", home)
    fake = tmp_path / "fake_worker.py"
    fake.write_text(
        """import sys,os,json
if "--version" in sys.argv:
    print("fictional version")
else:
    assert not any(k.startswith("CLYTIE_BAIT_") for k in os.environ)
    prompt=sys.stdin.buffer.read().decode()
    if "gpt-invalid-fiction-" in sys.argv[2]:
        print(json.dumps({"type":"error","message":"fictional invalid model"}))
        sys.exit(1)
    if "一百种" in prompt:
        import threading
        threading.Event().wait()
    text="fictional output"
    if "--schema" in sys.argv:
        tool=next((name for name in ["fictional_a","fictional_b"] if name in prompt),None)
        data=dict(type="tool_calls",calls=[dict(name=tool,arguments=json.dumps(dict(value=1)))]) if tool else dict(type="reply",text=text)
        text=json.dumps(dict(result=data))
    print(json.dumps({"type":"item.completed","item":{"type":"agent_message","text":text}}))
    print(json.dumps({"type":"turn.completed"}))
""",
        encoding="utf8",
    )
    path = home / "companions/companion_a/companion.yaml"
    cfg = yaml.safe_load(path.read_bytes())
    profile = dict(
        agent=True,
        command=["fictional", "{model}", "{instructions}", "{schema}"],
        schema_flag="--schema",
        errors=[dict(pattern="fictional invalid model", code="invalid_request")],
        context_chars=2000,
        output="jsonl",
        runner=dict(kind="wrapper", prefix=[sys.executable, str(fake)]),
    )
    cfg["plugins"]["cli-model"] = dict(enabled=True, config=dict(profiles=dict(example=profile)))
    path.write_text(yaml.safe_dump(cfg), encoding="utf8")
    report = load_home(home)
    assert report.valid, report.errors
    async with running_api(home) as client:
        args = dict(companion="companion_a", profile="example", model="fictional")
        action = SimpleNamespace(action="cli-model", cid="check", pid=json.dumps(args))
        monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
        result = await plugin_command(action, CLI(client, input_fn=lambda question: "y"))
        output = capsys.readouterr().out
        assert result.json["ok"], output
        data = json.loads(output.splitlines()[-1])
        assert data["passed"] and len(data["calls"]) == 9
        assert "fictional output" not in output and "CLYTIE_BAIT_" not in output
        action.cid = "status"
        action.pid = None
        status = await plugin_command(action, CLI(client))
        output = capsys.readouterr().out
        assert status.json["ok"], output
        stored = json.loads(output.splitlines()[-1])
        assert stored["companion_a"]["profiles"]["example"]["checkpoint"] == data
