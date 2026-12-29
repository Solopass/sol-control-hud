import json
from types import SimpleNamespace

from sol_control_hud.data.collectors import linux_servers


def test_load_servers_config_missing_and_present(monkeypatch, tmp_path):
    monkeypatch.setattr(linux_servers, "DATA_DIR", tmp_path)
    assert linux_servers.load_servers_config() == []

    (tmp_path / "linux-servers.json").write_text(
        json.dumps({"servers": [{"id": "n100", "name": "N100", "ip": "192.168.0.238"}]}),
        encoding="utf-8",
    )
    loaded = linux_servers.load_servers_config()
    assert len(loaded) == 1
    assert loaded[0]["id"] == "n100"


def test_get_servers_status_parses_telemetry(monkeypatch, tmp_path):
    linux_servers.invalidate_cache()
    (tmp_path / "linux-servers.json").write_text(
        json.dumps({
            "servers": [
                {
                    "id": "n100",
                    "name": "Debian N100",
                    "ip": "192.168.0.238",
                    "ssh_target": "admin@192.168.0.238",
                    "links": [{"label": "Dockge", "url": "http://192.168.0.238:5001", "container": "dockge-dockge-1"}],
                    "commands": ["spark_tps", "bogus_cmd"],
                },
                {
                    "id": "pihole",
                    "name": "Pi-hole",
                    "ip": "192.168.0.249",
                    "pihole_api": True,
                    "commands": ["pihole_pause"],
                },
            ]
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(linux_servers, "DATA_DIR", tmp_path)
    monkeypatch.setattr(linux_servers, "_tcp_up", lambda host, port, timeout=0.25: host == "192.168.0.238" and port == 22)
    monkeypatch.setattr(linux_servers, "_pihole_up", lambda ip: ip == "192.168.0.249")
    monkeypatch.setattr(
        linux_servers,
        "_run_ssh",
        lambda target, cmd, timeout=3.5: (
            0,
            "0.42\n3.7|7.4\n1 hour\n---CONTAINERS---\ndockge-dockge-1|running|Up 1h (healthy)|0.0.0.0:5001->5001/tcp\n",
            "",
        ),
    )

    st = linux_servers.get_servers_status()
    assert st["online_count"] == 2
    assert st["total"] == 2
    n100 = st["servers"][0]
    assert n100["state"] == "online"
    assert n100["load1"] == "0.42"
    assert n100["mem_used_gb"] == 3.7
    assert n100["mem_total_gb"] == 7.4
    assert n100["containers"][0]["name"] == "dockge-dockge-1"
    assert [c["id"] for c in n100["commands"]] == ["spark_tps"]


def test_container_and_command_validation(monkeypatch, tmp_path):
    (tmp_path / "linux-servers.json").write_text(
        json.dumps({
            "servers": [{"id": "n100", "name": "N100", "ssh_target": "admin@192.168.0.238", "commands": ["spark_tps"]}]
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(linux_servers, "DATA_DIR", tmp_path)

    bad_name = linux_servers.control_container("n100", "mc;rm -rf /", "restart")
    assert bad_name["ok"] is False

    bad_op = linux_servers.control_container("n100", "mc-create-integrated", "destroy")
    assert bad_op["ok"] is False

    bad_cmd = linux_servers.run_quick_command("n100", "not_allowed")
    assert bad_cmd["ok"] is False

    calls = []
    monkeypatch.setattr(linux_servers, "_run_ssh", lambda target, cmd, timeout=12.0: calls.append((target, cmd)) or (0, "TPS: 20.0", ""))
    ok_cmd = linux_servers.run_quick_command("n100", "spark_tps")
    assert ok_cmd["ok"] is True
    assert "20.0" in ok_cmd["output"]
    assert calls[0][0] == "admin@192.168.0.238"

    ok_c = linux_servers.control_container("n100", "mc-create-integrated", "restart")
    assert ok_c["ok"] is True
    assert calls[1][1] == "docker restart mc-create-integrated"


def test_open_ssh_terminal(monkeypatch, tmp_path):
    (tmp_path / "linux-servers.json").write_text(
        json.dumps({"servers": [{"id": "n100", "name": "N100", "ssh_target": "admin@192.168.0.238"}]}),
        encoding="utf-8",
    )
    monkeypatch.setattr(linux_servers, "DATA_DIR", tmp_path)
    launched = []
    monkeypatch.setattr(linux_servers.shutil, "which", lambda name: r"C:\Windows\wt.exe")
    monkeypatch.setattr(linux_servers.subprocess, "Popen", lambda cmd, **kw: launched.append(cmd) or SimpleNamespace())
    res = linux_servers.open_ssh_terminal("n100")
    assert res["ok"] is True
    assert launched[0] == [r"C:\Windows\wt.exe", "new-tab", "ssh", "admin@192.168.0.238"]


def test_power_server_uses_sudo_password_via_stdin(monkeypatch, tmp_path):
    (tmp_path / "linux-servers.json").write_text(
        json.dumps({
            "servers": [
                {"id": "pihole", "name": "Pi-hole", "ssh_target": "pihole", "sudo_password": "secret-pw"},
                {"id": "n100", "name": "N100", "ssh_target": "admin@192.168.0.238"},
            ]
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(linux_servers, "DATA_DIR", tmp_path)
    calls = []
    monkeypatch.setattr(
        linux_servers,
        "_run_ssh",
        lambda target, cmd, timeout=6.0, stdin_text=None: calls.append((target, cmd, stdin_text)) or (0, "", ""),
    )

    r1 = linux_servers.power_server("pihole", "reboot")
    assert r1["ok"] is True
    assert calls[0] == ("pihole", "sudo -S -p '' systemctl reboot", "secret-pw\n")

    r2 = linux_servers.power_server("n100", "reboot")
    assert r2["ok"] is True
    assert calls[1] == ("admin@192.168.0.238", "sudo -n systemctl reboot", None)


def test_get_servers_status_includes_logins_and_sudo(monkeypatch, tmp_path):
    linux_servers.invalidate_cache()
    (tmp_path / "linux-servers.json").write_text(
        json.dumps({
            "servers": [
                {
                    "id": "pihole",
                    "name": "Pi-hole",
                    "ip": "192.168.0.249",
                    "sudo_password": "pw1",
                    "logins": [{"label": "Pi-hole Admin", "username": "", "password": "pw2"}],
                }
            ]
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(linux_servers, "DATA_DIR", tmp_path)
    monkeypatch.setattr(linux_servers, "_tcp_up", lambda host, port, timeout=0.25: False)

    st = linux_servers.get_servers_status()
    logins = st["servers"][0]["logins"]
    assert [x["label"] for x in logins] == ["Pi-hole Admin", "sudo"]
    assert logins[0]["password"] == "pw2"
    assert logins[1]["password"] == "pw1"


def test_open_moonlight_launches_client(monkeypatch, tmp_path):
    from sol_control_hud.data.collectors import sol_pad

    (tmp_path / "linux-servers.json").write_text(
        json.dumps({"servers": [{"id": "lynn", "name": "Lynn", "ip": "192.168.0.45", "ssh_target": "lynn", "moonlight": True}]}),
        encoding="utf-8",
    )
    monkeypatch.setattr(linux_servers, "DATA_DIR", tmp_path)
    monkeypatch.setattr(linux_servers, "_tcp_up", lambda host, port, timeout=0.35: host == "192.168.0.45" and port == 47989)
    fake_exe = tmp_path / "Moonlight.exe"
    fake_exe.write_bytes(b"")
    monkeypatch.setattr(sol_pad, "MOONLIGHT_EXE", fake_exe)
    launched = []
    monkeypatch.setattr(sol_pad, "_launch_desktop_client", lambda host: launched.append(host) or "Moonlight")

    res = linux_servers.open_moonlight("lynn")
    assert res["ok"] is True
    assert launched == ["192.168.0.45"]


def test_open_moonlight_popos_delegates_to_sol_pad(monkeypatch, tmp_path):
    from sol_control_hud.data.collectors import sol_pad

    (tmp_path / "linux-servers.json").write_text(
        json.dumps({"servers": [{"id": "popos", "name": "Pop!_OS", "role": "Media · Jellyfin · Moonlight", "ip": "192.168.0.224", "moonlight": True}]}),
        encoding="utf-8",
    )
    monkeypatch.setattr(linux_servers, "DATA_DIR", tmp_path)
    called = []
    monkeypatch.setattr(sol_pad, "open_popos_rdp", lambda: called.append(True) or {"ok": True, "why": "opened Moonlight -> popos.lan"})

    res = linux_servers.open_moonlight("popos")
    assert res["ok"] is True
    assert called == [True]
    assert "Moonlight" in res["why"]


def test_run_quick_command_rejects_when_commands_empty(monkeypatch, tmp_path):
    (tmp_path / "linux-servers.json").write_text(
        json.dumps({"servers": [{"id": "n100", "name": "N100", "ssh_target": "admin@192.168.0.238", "commands": []}]}),
        encoding="utf-8",
    )
    monkeypatch.setattr(linux_servers, "DATA_DIR", tmp_path)
    res = linux_servers.run_quick_command("n100", "spark_tps")
    assert res["ok"] is False
    assert "not enabled" in res["why"]

