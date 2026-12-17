import asyncio
import hashlib
import io
import json
import tarfile

import pytest

from zy_runner.bootstrap import download_model, run_bootstrap, safe_extract
from zy_runner.server import BootstrapError, RunnerState, create_app, load_user_function


async def call(app, method, path, body=b"", headers=None):
    """Minimal ASGI client."""
    sent = []
    hdrs = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    scope = {"type": "http", "method": method, "path": path, "headers": hdrs}
    done = False

    async def receive():
        nonlocal done
        if done:
            await asyncio.sleep(0)
            return {"type": "http.disconnect"}
        done = True
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(msg):
        sent.append(msg)

    await app(scope, receive, send)
    status = sent[0]["status"]
    data = b"".join(m.get("body", b"") for m in sent[1:])
    return status, data


def run(coro):
    return asyncio.run(coro)


def test_invoke_ok():
    app = create_app(lambda p: {"echo": p})
    status, data = run(call(app, "POST", "/invoke", b'{"a": 1}'))
    assert status == 200
    assert json.loads(data)["result"] == {"echo": {"a": 1}}


def test_user_exception_is_function_error_with_traceback():
    def boom(_):
        raise ValueError("nope")

    status, data = run(call(create_app(boom), "POST", "/invoke", b"{}"))
    err = json.loads(data)["error"]
    assert status == 500
    assert err["code"] == "function_error"
    assert err["message"] == "ValueError: nope"
    assert "Traceback" in err["traceback"]


def test_invalid_json_is_400_not_crash():
    status, data = run(call(create_app(lambda p: p), "POST", "/invoke", b"{not json"))
    assert status == 400
    assert json.loads(data)["error"]["code"] == "invalid_body"


def test_unserializable_result():
    status, data = run(call(create_app(lambda p: object()), "POST", "/invoke", b"{}"))
    assert status == 500
    assert json.loads(data)["error"]["code"] == "result_not_serializable"


def test_body_limit():
    app = create_app(lambda p: p, max_body_bytes=10)
    status, _ = run(call(app, "POST", "/invoke", b"x" * 11))
    assert status == 413


def test_token_required_for_invoke_but_not_health():
    app = create_app(lambda p: p, token="s3cret")
    assert run(call(app, "GET", "/healthz"))[0] == 200
    assert run(call(app, "POST", "/invoke", b"{}"))[0] == 401
    assert run(call(app, "POST", "/invoke", b"{}", {"Authorization": "Bearer wrong"}))[0] == 401
    assert run(call(app, "POST", "/invoke", b"{}", {"Authorization": "Bearer s3cret"}))[0] == 200


def test_health_lifecycle():
    state = RunnerState()
    app = create_app(state)
    assert run(call(app, "GET", "/healthz"))[0] == 503
    status, data = run(call(app, "POST", "/invoke", b"{}"))
    assert status == 503 and json.loads(data)["error"]["code"] == "not_ready"
    state.set_failed("pip install failed")
    status, data = run(call(app, "GET", "/healthz"))
    assert status == 500 and json.loads(data)["error"] == "pip install failed"
    assert json.loads(run(call(app, "POST", "/invoke", b"{}"))[1])["error"]["code"] == "bootstrap_failed"
    state2 = RunnerState()
    state2.set_ready(lambda p: 1)
    assert run(call(create_app(state2), "GET", "/healthz"))[0] == 200


def test_unknown_path_404():
    assert run(call(create_app(lambda p: p), "GET", "/nope"))[0] == 404


def test_stream_requires_generator():
    assert run(call(create_app(lambda p: p), "POST", "/invoke/stream", b"{}"))[0] == 400
    def gen(p):
        yield "a"
        yield {"b": 1}
    status, data = run(call(create_app(gen), "POST", "/invoke/stream", b"{}"))
    assert status == 200
    assert b"data: a" in data and b'data: {"b": 1}' in data


def make_tar(files):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, content in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(content)
            tar.addfile(info, io.BytesIO(content))
    return buf.getvalue()


def test_safe_extract_blocks_traversal(tmp_path):
    with pytest.raises(BootstrapError):
        safe_extract(make_tar({"../evil.txt": b"x"}), tmp_path / "app")


def test_bootstrap_loads_function_from_dir(tmp_path, monkeypatch):
    (tmp_path / "main.py").write_text("def hello(p):\n    return {'hi': p}\n")
    monkeypatch.setenv("ZY_APP_DIR", str(tmp_path))
    monkeypatch.delenv("ZY_BUNDLE_URL", raising=False)
    state = RunnerState()
    run_bootstrap(state, "main:hello")
    assert state.status == "ready", state.error
    assert state.fn("x") == {"hi": "x"}


def test_bootstrap_import_error_is_reported(tmp_path, monkeypatch):
    (tmp_path / "bad.py").write_text("import definitely_not_installed_pkg\n")
    monkeypatch.setenv("ZY_APP_DIR", str(tmp_path))
    state = RunnerState()
    run_bootstrap(state, "bad:fn")
    assert state.status == "failed"
    assert "definitely_not_installed_pkg" in state.error


def test_bootstrap_missing_attr_and_bad_entry(tmp_path, monkeypatch):
    (tmp_path / "m2.py").write_text("x = 1\n")
    monkeypatch.setenv("ZY_APP_DIR", str(tmp_path))
    s = RunnerState()
    run_bootstrap(s, "m2:nothing")
    assert s.status == "failed" and "no attribute" in s.error
    s = RunnerState()
    run_bootstrap(s, "nocolon")
    assert s.status == "failed"


def test_bootstrap_bundle_checksum_mismatch(tmp_path, monkeypatch):
    bundle = make_tar({"bundled_mod.py": b"def f(p):\n    return 1\n"})
    f = tmp_path / "b.tar.gz"
    f.write_bytes(bundle)
    monkeypatch.setenv("ZY_APP_DIR", str(tmp_path / "app"))
    monkeypatch.setenv("ZY_BUNDLE_URL", f.as_uri())
    monkeypatch.setenv("ZY_BUNDLE_SHA256", "0" * 64)
    s = RunnerState()
    run_bootstrap(s, "bundled_mod:f")
    assert s.status == "failed" and "checksum" in s.error
    monkeypatch.setenv("ZY_BUNDLE_SHA256", hashlib.sha256(bundle).hexdigest())
    s = RunnerState()
    run_bootstrap(s, "bundled_mod:f")
    assert s.status == "ready", s.error


def test_load_user_function_not_callable(tmp_path, monkeypatch):
    (tmp_path / "m3.py").write_text("v = 3\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    with pytest.raises(BootstrapError):
        load_user_function("m3", "v")


# ── argument dispatch (mirrors the SDK's _build_payload) ────────────────────────
from zy_runner.server import split_payload  # noqa: E402


def test_dispatch_keyword_arguments():
    def f(audio_url, lang="en"):
        return audio_url, lang

    assert split_payload(f, {"audio_url": "x"}) == ((), {"audio_url": "x"})
    assert split_payload(f, {"audio_url": "x", "lang": "fr"}) == ((), {"audio_url": "x", "lang": "fr"})


def test_dispatch_single_payload_parameter_gets_whole_dict():
    def predict(payload):
        return payload

    assert split_payload(predict, {"text": "hi"}) == (({"text": "hi"},), {})
    assert split_payload(predict, {"payload": 1}) == ((), {"payload": 1})  # explicitly named
    assert split_payload(predict, [1, 2]) == (([1, 2],), {})
    assert split_payload(predict, "x") == (("x",), {})


def test_dispatch_args_and_kwargs_envelope_and_lists():
    def g(a, b, c=3):
        return a + b + c

    assert split_payload(g, {"args": [1, 2], "kwargs": {"c": 4}}) == ((1, 2), {"c": 4})
    assert split_payload(g, [1, 2]) == ((1, 2), {})
    assert split_payload(lambda x: x, [1, 2]) == (([1, 2],), {})  # single param keeps the list whole


def test_dispatch_none_and_empty():
    def noargs():
        return 1

    def needs(x):
        return x

    assert split_payload(noargs, None) == ((), {})
    assert split_payload(noargs, {}) == ((), {})
    assert split_payload(needs, None) == ((None,), {})


def test_dispatch_var_kwargs():
    def h(**kw):
        return kw

    assert split_payload(h, {"a": 1, "b": 2}) == ((), {"a": 1, "b": 2})


def test_end_to_end_keyword_call():
    def transcribe(audio_url, lang="en"):
        return {"u": audio_url, "l": lang}

    status, data = run(call(create_app(transcribe), "POST", "/invoke", b'{"audio_url": "http://a"}'))
    assert status == 200 and json.loads(data)["result"] == {"u": "http://a", "l": "en"}


def test_bootstrap_installs_zy_pip_packages_file(tmp_path, monkeypatch):
    (tmp_path / "pk.py").write_text("def f(p):\n    return 1\n")
    monkeypatch.setenv("ZY_APP_DIR", str(tmp_path))
    monkeypatch.setenv("ZY_REQUIREMENTS_FILE", str(tmp_path / "req.txt"))
    monkeypatch.setenv("ZY_PIP_PACKAGES", "definitely-not-a-real-package-zzz==9.9.9\n")
    s = RunnerState()
    run_bootstrap(s, "pk:f")
    assert s.status == "failed" and "pip install failed" in s.error
    assert (tmp_path / "req.txt").read_text().startswith("definitely-not-a-real-package")


def test_printed_output_is_returned_with_errors_and_results():
    def noisy(p):
        print("loading weights")
        if p.get("fail"):
            raise RuntimeError("bad")
        return {"ok": True}

    app = create_app(noisy)
    status, data = run(call(app, "POST", "/invoke", b'{"fail": true}'))
    body = json.loads(data)
    assert status == 500
    assert "loading weights" in body["error"]["logs"]
    status, data = run(call(app, "POST", "/invoke", b"{}"))
    body = json.loads(data)
    assert body["result"] == {"ok": True}
    assert "loading weights" in body["logs"]
    assert "bad" not in body["logs"]


def test_model_files_are_downloaded_and_checked(tmp_path):
    content = b"weights" * 1000
    source = tmp_path / "source.bin"
    source.write_bytes(content)
    entry = {"path": "sub/model.bin", "url": source.as_uri(), "sha256": hashlib.sha256(content).hexdigest()}
    dest = tmp_path / "models"

    download_model(json.dumps([entry]), dest)
    assert (dest / "sub" / "model.bin").read_bytes() == content

    for bad in ({**entry, "sha256": "0" * 64}, {**entry, "path": "../escape"}):
        with pytest.raises(BootstrapError):
            download_model(json.dumps([bad]), tmp_path / "other")
    assert not (tmp_path / "escape").exists()
