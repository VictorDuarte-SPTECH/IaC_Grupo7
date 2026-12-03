"""Offline execution tests for the EC2/Docker Fluent Bit bootstrap."""

import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest

from backup_archive_test import BASH, bash_path
from swarm_configuration_test import Renderer, load_template


TEMPLATE = load_template("cloudformationCodeTracker.yaml")
COMMON = TEMPLATE["Mappings"]["Bootstrap"]["Common"]["Script"]
INSTALLER = TEMPLATE["Resources"]["BootstrapSignalHandle"]["Metadata"]["FluentBitInstaller"]


class FluentBitTests(unittest.TestCase):
    def run_bash(self, script, **environment):
        return subprocess.run(
            [BASH, "-s"], input=script, text=True, capture_output=True,
            encoding="utf-8", timeout=30, env={**os.environ, **environment},
        )

    def test_all_hosts_use_conditional_bucket_and_install_after_cli(self):
        for enabled in ("true", "false"):
            renderer = Renderer(TEMPLATE, EnableBackupArchive=enabled)
            for name, resource in TEMPLATE["Resources"].items():
                if resource["Type"] != "AWS::EC2::Instance":
                    continue
                with self.subTest(enabled=enabled, host=name):
                    source = resource["Properties"]["UserData"]["Fn::Base64"]
                    script = renderer.render(source)
                    call = f"install_fluent_bit '{enabled}'"
                    self.assertIn(call, script)
                    self.assertLess(script.rindex("\n  install_aws_cli" if name == "BastionInstance"
                                                 else "\ninstall_aws_cli"), script.rindex(call))
                    line = next(line for line in script.splitlines() if line.strip().startswith(call))
                    self.assertEqual(shlex.split(line)[-1],
                                     "BackupArchiveBucket" if enabled == "true" else "")
                    result = self.run_bash("bash -n <<'SCRIPT'\n" + script + "\nSCRIPT\n")
                    self.assertEqual(result.returncode, 0, result.stderr)

    def test_hook_skips_disabled_installation_and_forwards_metadata_context(self):
        for enabled in ("true", "false"):
            with self.subTest(enabled=enabled), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                metadata = root / "metadata.json"
                output = root / "installed.txt"
                metadata.write_text(json.dumps({
                    "FluentBitInstaller": 'printf "%s\\n" "$@" > "$INSTALL_OUTPUT"\n',
                }), encoding="utf-8")
                common = COMMON.rsplit("\nupdate_apt", 1)[0].replace(
                    "/root/fluent-bit-installer.XXXXXXXX", bash_path(root / "installer.XXXXXXXX"),
                )
                result = self.run_bash(
                    "BOOTSTRAP_RESOURCE=WebInstanceAz1\n" + common
                    + "\ntrap - EXIT\n"
                    + "aws() { cat \"$METADATA\"; }\n"
                    + f"python3() {{ {shlex.quote(bash_path(sys.executable))} \"$@\"; }}\n"
                    + f"install_fluent_bit {enabled} us-east-1 my-stack backup-bucket\n",
                    METADATA=bash_path(metadata), INSTALL_OUTPUT=bash_path(output),
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                if enabled == "true":
                    self.assertEqual(output.read_text().splitlines(),
                                     ["us-east-1", "backup-bucket", "WebInstanceAz1"])
                else:
                    self.assertFalse(output.exists())
                self.assertFalse(list(root.glob("installer.*")))

    def install(self, root, mode="host", failure=""):
        shell_root = bash_path(root)
        installer = INSTALLER
        for path in (
            "/etc/fluent-bit", "/etc/apt", "/usr/share/keyrings",
            "/etc/systemd", "/var/lib/fluent-bit", "/opt/fluent-bit", "/etc/os-release",
        ):
            installer = installer.replace(path, shell_root + path)
        for path in ("etc/apt/sources.list.d", "usr/share/keyrings", "opt/fluent-bit/bin"):
            (root / path).mkdir(parents=True)
        (root / "etc/os-release").write_text("VERSION_CODENAME=noble\n", encoding="utf-8")
        agent = root / "opt/fluent-bit/bin/fluent-bit"
        agent.write_text(
            '#!/bin/bash\nprintf "validate\\n" >> "$EVENTS"\n'
            '[ "$FAILURE" != config ]\n', encoding="utf-8",
        )
        agent.chmod(0o700)
        result = self.run_bash(
            """set -Eeuo pipefail
install_packages() { printf 'packages %s\\n' "$*" >> "$EVENTS"; }
update_apt() { printf 'apt-update\\n' >> "$EVENTS"; }
sleep() { :; }
install() { shift 3; mkdir -p "$@"; }
curl() {
  case "$*" in
    *fluentbit.key*) printf 'public-key' ;;
    */api/token*) printf 'test-token' ;;
    */instance-id*)
      if [ "$FAILURE" = imds ]; then printf 'not-an-instance'; else printf 'i-0123456789abcdef0'; fi ;;
    *) return 99 ;;
  esac
}
gpg() { cat > "${@: -1}"; }
command() {
  if [ "$1" = -v ] && [[ "$2" = docker || "$2" = mysqld ]]; then
    [[ "$MODE:$2" = docker:docker || "$MODE:$2" = mysql:mysqld ]]
  else
    builtin command "$@"
  fi
}
aws() {
  printf 'aws %s\\n' "$*" >> "$EVENTS"
  [ "$FAILURE" != s3 ]
}
systemctl() {
  printf 'systemctl %s\\n' "$*" >> "$EVENTS"
  [[ "$1:$FAILURE" != is-active:service ]]
}
journalctl() { printf 'service-diagnostics\\n' >&2; }
"""
            + "\n" + installer.split('configure_fluent_bit "$@"', 1)[0]
            + "\nconfigure_fluent_bit us-east-1 backup-bucket BackendInstanceAz1\n"
            + "printf 'INSTALL_DONE\\n'\n",
            MODE=mode, FAILURE=failure, EVENTS=bash_path(root / "events"),
        )
        return result

    def test_generated_sources_and_hourly_output_for_each_host_type(self):
        for mode in ("host", "docker", "mysql"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                result = self.install(root, mode)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("INSTALL_DONE", result.stdout)
                config = (root / "etc/fluent-bit/fluent-bit.conf").read_text()
                self.assertIn("Systemd_Filter      _TRANSPORT=kernel", config)
                self.assertNotIn("cloud-init", config)
                self.assertEqual("/var/lib/docker/containers/" in config, mode == "docker")
                self.assertEqual("/var/log/mysql/error.log" in config, mode == "mysql")
                self.assertIn("upload_timeout       1h", config)
                self.assertIn("total_file_size      50M", config)
                self.assertIn("bucket               backup-bucket", config)
                self.assertIn("/logs/fluent-bit/BackendInstanceAz1/i-0123456789abcdef0/$TAG/", config)
                self.assertIn("$UUID.json.gz", config)
                events = (root / "events").read_text()
                self.assertLess(events.index("validate"), events.index("aws s3 cp"))
                self.assertLess(events.index("aws s3 cp"), events.index("systemctl restart"))
                self.assertIn("systemctl is-active --quiet fluent-bit", events)
                self.assertFalse((root / "var/lib/fluent-bit/bootstrap.json").exists())

    def test_invalid_identity_config_upload_and_service_fail_explicitly(self):
        for failure in ("imds", "config", "s3", "service"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                result = self.install(root, failure=failure)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("INSTALL_DONE", result.stdout)
                events = (root / "events").read_text()
                if failure in ("s3", "service"):
                    self.assertIn("aws s3 cp", events)
                elif failure == "config":
                    self.assertIn("validate", events)
                else:
                    self.assertIn("identificador EC2 invalido", result.stderr)
                if failure != "service":
                    self.assertNotIn("systemctl restart", events)
                else:
                    self.assertIn("service-diagnostics", result.stderr)


if __name__ == "__main__":
    unittest.main()
