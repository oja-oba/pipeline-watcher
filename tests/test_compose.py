"""Stage 6 and 7: both compose files keep the CI tokens with the proxy alone."""

from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).parents[1]
FILES = [ROOT / "docker-compose.yml", ROOT / "deploy" / "docker-compose.yml"]


def services(path):
    return yaml.safe_load(path.read_text())["services"]


@pytest.mark.parametrize("path", FILES, ids=["local", "aws"])
def test_only_the_proxy_sees_the_ci_tokens(path):
    for name, service in services(path).items():
        mounts = " ".join(str(v) for v in service.get("volumes", []))
        env_files = " ".join(str(v) for v in ([service["env_file"]] if isinstance(service.get("env_file"), str)
                                               else service.get("env_file", [])))
        holds_tokens = ".env.ci" in mounts or "ci.env" in mounts or "ci.env" in env_files or ".env.ci" in env_files
        assert holds_tokens == (name == "proxy"), name


@pytest.mark.parametrize("path", FILES, ids=["local", "aws"])
def test_worker_and_proxy_are_cut_off_from_the_edge(path):
    s = services(path)
    assert s["worker"]["networks"] == ["ci"] and s["proxy"]["networks"] == ["ci"]
    assert "ci" not in s["handler"]["networks"]
    assert "ports" not in s["worker"] and "ports" not in s["proxy"]


def test_local_handler_listens_on_this_computer_only():
    ports = services(FILES[0])["handler"]["ports"]
    assert all(str(p).startswith("127.0.0.1:") for p in ports)


@pytest.mark.parametrize("path", FILES, ids=["local", "aws"])
def test_one_service_builds_the_image(path):
    assert [name for name, s in services(path).items() if "build" in s] == ["worker"]
