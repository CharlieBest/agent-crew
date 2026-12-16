"""Real container computers. Opt-in: CREW_DOCKER_TESTS=1 (needs docker and the computer image)."""

import os
import subprocess
from urllib.parse import quote

import pytest

from crew.llm import Reply, ScriptedLLM, call

pytestmark = pytest.mark.skipif(os.getenv("CREW_DOCKER_TESTS") != "1", reason="set CREW_DOCKER_TESTS=1")
PAGE = "data:text/html," + quote("<title>Hotel portal</title><h1>Rooms</h1><a href='#r12'>Room 12</a><input type=password name=pw>")


def test_docker_computer_end_to_end(make_crew):
    subprocess.run(["docker", "rm", "-f", "crew-computer-concierge"], capture_output=True)
    subprocess.run(["docker", "volume", "rm", "-f", "crew-computer-concierge"], capture_output=True)
    crew = make_crew({"chief": {}, "concierge": {"computer": True}}, [{"bot": "*", "tool": "*", "decision": "allow"}], {},
                     chief="concierge", computers={"backend": "docker", "memory": "1g"})
    try:
        bot = crew.bots["concierge"]
        bot.llm = ScriptedLLM([
            Reply("", [call("browser_navigate", url=PAGE)]),
            Reply("", [call("browser_navigate", url="http://169.254.169.254/latest/meta-data/")]),
            Reply("", [call("computer_shell", command="id -u; touch /etc/pwned 2>&1; echo notes > n.txt; ls")]),
            Reply("done"),
        ])
        bot.run("go")
        out = [m["content"] for m in bot.llm.calls[-1] if m["role"] == "tool"]
        assert "Hotel portal" in out[0] and "Room 12" in out[0]
        assert "private/internal" in out[1]
        assert '"10002' in out[2] and "Read-only file system" in out[2] and "n.txt" in out[2]
        inspect = subprocess.run(["docker", "inspect", "-f", "{{.HostConfig.ReadonlyRootfs}} {{.HostConfig.CapDrop}} {{.Config.User}}",
                                  "crew-computer-concierge"], capture_output=True, text=True).stdout
        assert inspect.startswith("true [ALL]")
    finally:
        crew.close()
    # a new crew process reuses the running container (and its volume: sign-ins survive)
    crew2 = make_crew({"chief": {}, "concierge": {"computer": True}}, [{"bot": "*", "tool": "*", "decision": "allow"}], {},
                      chief="concierge", computers={"backend": "docker"})
    assert "n.txt" in str(crew2.computers.get("concierge").get("/files"))
    subprocess.run(["docker", "rm", "-f", "crew-computer-concierge"], capture_output=True)
    subprocess.run(["docker", "volume", "rm", "-f", "crew-computer-concierge"], capture_output=True)
