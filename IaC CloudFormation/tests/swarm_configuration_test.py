"""Offline contracts for backend, RabbitMQ and Redis placement (requires PyYAML)."""

import base64
import collections
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[1]


class CloudFormationLoader(yaml.SafeLoader):
    pass


def intrinsic(loader, tag, node):
    if isinstance(node, yaml.ScalarNode):
        value = loader.construct_scalar(node)
    elif isinstance(node, yaml.SequenceNode):
        value = loader.construct_sequence(node)
    else:
        value = loader.construct_mapping(node)
    return {tag if tag in ("Ref", "Condition") else "Fn::" + tag: value}


CloudFormationLoader.add_multi_constructor("!", intrinsic)


def load_template(filename):
    return yaml.load((ROOT / filename).read_text(encoding="utf-8"), Loader=CloudFormationLoader)


class Renderer:
    """Evaluate only the intrinsic functions used by these offline contracts."""

    def __init__(self, template, **parameters):
        self.template = template
        self.parameters = {
            name: definition.get("Default", "test-" + name)
            for name, definition in template.get("Parameters", {}).items()
        }
        self.parameters.update({"AWS::Region": "us-east-1", "AWS::StackId": "test-stack"})
        self.parameters.update(parameters)

    def condition(self, name):
        return self.render(self.template["Conditions"][name])

    def render(self, value):
        if isinstance(value, list):
            return [self.render(item) for item in value]
        if not isinstance(value, dict):
            return value
        if len(value) != 1:
            return {key: self.render(item) for key, item in value.items()}
        key, argument = next(iter(value.items()))
        if key == "Ref":
            return self.parameters.get(argument, argument)
        if key == "Fn::Base64":
            return base64.b64encode(self.render(argument).encode("utf-8")).decode("ascii")
        if key == "Condition":
            return self.condition(argument)
        if key == "Fn::If":
            name, yes, no = argument
            return self.render(yes if self.condition(name) else no)
        if key == "Fn::Equals":
            left, right = self.render(argument)
            return left == right
        if key == "Fn::Not":
            return not self.render(argument[0])
        if key == "Fn::And":
            return all(self.render(item) for item in argument)
        if key == "Fn::Or":
            return any(self.render(item) for item in argument)
        if key == "Fn::GetAtt":
            resource, attribute = argument.split(".", 1) if isinstance(argument, str) else argument
            definition = self.template["Resources"][resource]
            if "Condition" in definition and not self.condition(definition["Condition"]):
                raise AssertionError("Reference to disabled resource: " + resource)
            if resource == "BackendInstanceAz2" and attribute == "PrivateIp":
                return "10.0.0.116"
            return resource.lower() + ".example" if attribute == "DNSName" else "10.0.0.100"
        if key == "Fn::FindInMap":
            mapping, first, second = self.render(argument)
            return self.template["Mappings"][mapping][first][second]
        if key == "Fn::Sub":
            source, variables = (argument, {}) if isinstance(argument, str) else argument

            def substitute(match):
                name = match.group(1)
                if name.startswith("!"):
                    return "${" + name[1:] + "}"
                if name in variables:
                    return str(self.render(variables[name]))
                return str(self.render({"Fn::GetAtt" if "." in name else "Ref": name}))

            return re.sub(r"\$\{([^}]+)\}", substitute, source)
        if key.startswith("Fn::"):
            raise AssertionError("Unsupported test intrinsic: " + key)
        return {key: self.render(argument)}


class SwarmConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.template = load_template("cloudformationCodeTracker.yaml")
        self.renderer = Renderer(self.template)

    def script(self, resource):
        return self.renderer.render(self.template["Resources"][resource]["Properties"]["UserData"]["Fn::Base64"])

    def test_eight_instances_with_two_medium_backends(self):
        instances = {
            name: resource for name, resource in self.template["Resources"].items()
            if resource["Type"] == "AWS::EC2::Instance"
        }
        self.assertEqual(len(instances), 8)
        self.assertEqual(self.template["Resources"]["BootstrapWaitCondition"]["Properties"]["Count"], 8)
        types = collections.Counter(self.renderer.render(instance["Properties"]["InstanceType"]) for instance in instances.values())
        self.assertEqual(types, {"t3.micro": 4, "t3.small": 2, "t3.medium": 2})
        for name in ("BackendInstanceAz1", "BackendInstanceAz2"):
            self.assertEqual(instances[name]["Properties"]["InstanceType"], {"Ref": "BackendInstanceType"})
        self.assertNotIn("RabbitMqInstance", self.template["Resources"])
        self.assertNotIn("RabbitMqInstanceAz2", self.template["Resources"])
        self.assertNotIn("EnableRabbitMq", self.template["Parameters"])

    def test_compose_uses_backend_brokers_and_keeps_replicas(self):
        script = self.script("SwarmManagerInstance")
        compose = yaml.safe_load(self.renderer.render(
            self.template["Resources"]["SwarmManagerInstance"]["Metadata"]["StackCompose"]
        ))
        services = compose["services"]
        self.assertEqual(services["backend"]["deploy"]["replicas"], 4)
        self.assertEqual(services["backend"]["deploy"]["placement"]["max_replicas_per_node"], 2)
        etiquetas = services["etiquetas"]["deploy"]
        self.assertEqual(etiquetas["replicas"], 2)
        self.assertEqual(etiquetas["placement"]["max_replicas_per_node"], 1)
        self.assertEqual(etiquetas["placement"]["constraints"], ["node.labels.tier == backend"])
        self.assertEqual(services["backend"]["environment"]["SPRING_RABBITMQ_ADDRESSES"], "10.0.0.100:5672,10.0.0.116:5672")
        self.assertIn("rabbitmq_password", compose["secrets"])
        self.assertIn("rabbitmq_password", {mount["source"] for mount in services["backend"]["secrets"]})
        worker_script = self.renderer.render(
            self.template["Resources"]["SwarmManagerInstance"]["Metadata"]["WorkerSetupScript"]
        )
        workers = worker_script.split("<<'NODES'\n", 1)[1].split("\nNODES", 1)[0].splitlines()
        self.assertEqual(len([line for line in workers if line.strip()]), 4)

    def test_backend_uses_redis_on_its_own_worker_without_routing_mesh(self):
        compose = yaml.safe_load(self.renderer.render(
            self.template["Resources"]["SwarmManagerInstance"]["Metadata"]["StackCompose"]
        ))
        backend = compose["services"]["backend"]
        redis = compose["services"]["redis"]
        self.assertEqual(redis["deploy"]["mode"], "global")
        self.assertEqual(
            redis["deploy"]["placement"]["constraints"],
            backend["deploy"]["placement"]["constraints"],
        )
        self.assertEqual(backend["environment"]["CACHE_HOST"], "{{.Node.Hostname}}")
        hosts = dict(host.split(":", 1) for host in backend["extra_hosts"])
        for zone, address in (("az1", "10.0.0.100"), ("az2", "10.0.0.116")):
            self.assertEqual(hosts["backend-" + zone], address)
        port = redis["ports"][0]
        self.assertEqual(port["mode"], "host")
        self.assertEqual(port["target"], port["published"])
        self.assertEqual(str(port["published"]), backend["environment"]["CACHE_PORT"])
        self.assertEqual(set(redis["networks"]), {"cache"})
        self.assertIn("cache", backend["networks"])
        self.assertNotIn("cache", compose["services"]["frontend"]["networks"])
        self.assertNotIn("cache", compose["services"]["etiquetas"]["networks"])
        self.assertFalse(compose["networks"]["cache"].get("internal", False))
        self.assertEqual(redis["healthcheck"]["test"][0], "CMD-SHELL")
        self.assertIn('test "$$(redis-cli ping)" = PONG', redis["healthcheck"]["test"])

    def test_smtp_configuration_matches_each_application_image(self):
        services = yaml.safe_load(self.renderer.render(
            self.template["Resources"]["SwarmManagerInstance"]["Metadata"]["StackCompose"]
        ))["services"]
        for service, username, password in (
            ("backend", "MAIL_USERNAME", "MAIL_PASSWORD"),
            ("etiquetas", "SPRING_MAIL_USERNAME", "SPRING_MAIL_PASSWORD"),
        ):
            with self.subTest(service=service):
                environment = services[service]["environment"]
                self.assertEqual(environment[username], self.renderer.parameters["MailUsername"])
                self.assertEqual(environment["SPRING_CONFIG_IMPORT"], "configtree:/run/secrets/")
                mounts = {mount["source"]: mount["target"] for mount in services[service]["secrets"]}
                self.assertEqual(mounts["mail_password"], password)
                self.assertNotIn(password, environment)

    def test_redis_host_port_is_not_opened_in_backend_security_groups(self):
        resources = self.template["Resources"]
        compose = yaml.safe_load(self.renderer.render(
            resources["SwarmManagerInstance"]["Metadata"]["StackCompose"]
        ))
        port = compose["services"]["redis"]["ports"][0]["published"]
        for name in ("BackendInstanceAz1", "BackendInstanceAz2"):
            groups = resources[name]["Properties"]["NetworkInterfaces"][0]["GroupSet"]
            rules = [
                rule for group in groups
                for rule in resources[group["Ref"]]["Properties"].get("SecurityGroupIngress", [])
            ]
            rules.extend(
                resource["Properties"] for resource in resources.values()
                if resource["Type"] == "AWS::EC2::SecurityGroupIngress"
                and resource["Properties"]["GroupId"] in groups
            )
            for rule in rules:
                with self.subTest(backend=name, rule=rule):
                    self.assertNotEqual(str(rule["IpProtocol"]), "-1")
                    if str(rule["IpProtocol"]) in ("tcp", "6"):
                        self.assertFalse(rule["FromPort"] <= port <= rule["ToPort"])

    def test_userdata_fits_after_realistic_and_long_parameter_substitution(self):
        parameters = {
            "AWS::StackId": "arn:aws:cloudformation:us-east-1:123456789012:stack/" + "s" * 128 + "/00000000-0000-0000-0000-000000000000",
            "AWS::StackName": "s" * 128,
            "BootstrapSignalHandle": (
                "https://cloudformation-waitcondition-us-east-1.s3.amazonaws.com/"
                + "s" * 128 + "/BootstrapSignalHandle?X-Amz-Algorithm=AWS4-HMAC-SHA256"
                + "&X-Amz-Credential=" + "c" * 120 + "&X-Amz-Signature=" + "s" * 64
                + "&X-Amz-Security-Token=" + "t" * 256
            ),
            "EnvironmentName": "e" * 25,
            "DockerHubNamespace": "n" * 30,
            "ApplicationImageTag": "t" * 128,
            "MailUsername": "sender" + "m" * 200 + "@example.com",
            "MailPassword": "x" * 4096,
            "DatabasePassword": "d" * 128,
            "RabbitMqPassword": "r" * 128,
            "AdminPassword": "a" * 72,
            "JwtSecret": "j" * 128,
            "GrafanaAdminPassword": "g" * 128,
            "EtiquetaEmailDestinatario": "recipient" + "m" * 200 + "@example.com",
            "BackupArchiveBucket": "b" * 63,
            "BackupArchiveCleanup": "backup-cleanup-" + "b" * 63,
            "BackupGpgSecret": "arn:aws:secretsmanager:us-east-1:123456789012:secret:" + "s" * 64,
        }
        for enabled in ("true", "false"):
            renderer = Renderer(self.template, **parameters, EnableBackupArchive=enabled)
            for name, resource in self.template["Resources"].items():
                if resource["Type"] != "AWS::EC2::Instance":
                    continue
                with self.subTest(instance=name, archive=enabled):
                    script = renderer.render(resource["Properties"]["UserData"]["Fn::Base64"])
                    self.assertLessEqual(len(script.encode("utf-8")), 16384, name)
        manager = self.script("SwarmManagerInstance")
        self.assertIn('["WorkerSetupScript"]', manager)
        self.assertNotIn("WORKERS_READY=false", manager)
        self.assertIn("bash -n /usr/local/sbin/label-swarm-workers", manager)

    def test_manager_metadata_download_writes_all_bootstrap_files(self):
        manager = self.script("SwarmManagerInstance")
        code = manager.split("| python3 -c 'import json, sys; from pathlib import Path\n", 1)[1]
        code = "import json, sys; from pathlib import Path\n" + code.split("'\nbash -n", 1)[0]
        metadata = self.renderer.render(self.template["Resources"]["SwarmManagerInstance"]["Metadata"])
        targets = {
            "/opt/codetracker/stack.yml": "StackCompose",
            "/usr/local/sbin/label-swarm-workers": "WorkerSetupScript",
            "/etc/systemd/system/label-swarm-workers.service": "WorkerSetupUnit",
        }
        with tempfile.TemporaryDirectory() as directory:
            for path, key in targets.items():
                code = code.replace(path, (Path(directory) / key).as_posix())
            result = subprocess.run(
                [sys.executable, "-c", code], input=json.dumps(metadata),
                text=True, capture_output=True, timeout=10,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            for key in targets.values():
                self.assertEqual((Path(directory) / key).read_text(encoding="utf-8"), metadata[key])

    def test_grafana_is_private_and_independent_of_drained_manager_swarm(self):
        manager = self.script("SwarmManagerInstance")
        metadata = self.renderer.render(self.template["Resources"]["SwarmManagerInstance"]["Metadata"])
        compose = yaml.safe_load(metadata["StackCompose"])
        self.assertNotIn("grafana", compose["services"])
        self.assertIn("--availability drain", manager)
        worker = metadata["WorkerSetupScript"]
        self.assertIn('["GrafanaInstaller"]', worker)
        self.assertLess(worker.index('["GrafanaInstaller"]'), worker.index("WORKERS_READY=false"))
        installer = metadata["GrafanaInstaller"]
        self.assertIn("chmod 400 /opt/codetracker/grafana-admin-password", installer)
        self.assertIn("--publish 127.0.0.1:3000:3000", installer)
        self.assertNotIn("--publish 3000:3000", installer)
        self.assertIn("--memory 512m", installer)
        self.assertIn("--restart unless-stopped", installer)
        self.assertIn("--volume grafana-data:/var/lib/grafana", installer)
        self.assertIn("GF_SECURITY_ADMIN_PASSWORD__FILE=/run/secrets/grafana-admin-password", installer)
        self.assertIn("GF_AUTH_ANONYMOUS_ENABLED=false", installer)
        self.assertIn("GF_USERS_ALLOW_SIGN_UP=false", installer)
        self.assertIn("grafana-admin-password,readonly", installer)
        self.assertIn("nao ficou saudavel", installer)
        password = self.template["Parameters"]["GrafanaAdminPassword"]
        self.assertTrue(password["NoEcho"])
        self.assertNotIn("Default", password)
        self.assertGreaterEqual(password["MinLength"], 12)
        output = self.renderer.render(self.template["Outputs"]["GrafanaTunnelCommand"]["Value"])
        self.assertIn("-N -L 3000:localhost:3000", output)

    def test_only_backends_start_persistent_brokers_before_joining(self):
        for name, resource in self.template["Resources"].items():
            if resource["Type"] != "AWS::EC2::Instance":
                continue
            script = self.script(name)
            if name not in ("BackendInstanceAz1", "BackendInstanceAz2"):
                self.assertNotIn("BOOTSTRAP_STAGE=rabbitmq-start", script)
                continue
            with self.subTest(backend=name):
                self.assertLess(script.index("BOOTSTRAP_STAGE=rabbitmq-start"), script.index("BOOTSTRAP_STAGE=swarm-worker-join"))
                self.assertIn("docker volume create rabbitmq-data", script)
                self.assertIn("--volume rabbitmq-data:/var/lib/rabbitmq", script)
                self.assertIn("--restart unless-stopped", script)
                self.assertIn("--health-cmd 'rabbitmq-diagnostics -q ping'", script)
                self.assertIn("RabbitMQ no backend", script)
                health = script.index(".State.Health.Status")
                self.assertLess(health, script.index("BOOTSTRAP_STAGE=swarm-worker-join"))

    def test_broker_network_and_management_are_restricted(self):
        for name in ("BackendInstanceAz1", "BackendInstanceAz2"):
            interface = self.template["Resources"][name]["Properties"]["NetworkInterfaces"][0]
            self.assertIn({"Ref": "RabbitMqSecurityGroup"}, interface["GroupSet"])
            self.assertFalse(interface["AssociatePublicIpAddress"])
            script = self.script(name)
            self.assertIn("--publish 5672:5672", script)
            self.assertIn("--publish 127.0.0.1:15672:15672", script)
            self.assertNotIn("--publish 15672:15672", script)
        ingress = self.template["Resources"]["RabbitMqSecurityGroup"]["Properties"]["SecurityGroupIngress"]
        self.assertEqual(len(ingress), 1)
        self.assertEqual(ingress[0]["FromPort"], 5672)
        self.assertEqual(ingress[0]["SourceSecurityGroupId"], {"Ref": "BackendSecurityGroup"})

    def test_broker_outputs_use_backend_ips_without_conditions(self):
        for name, output in self.template["Outputs"].items():
            if name.startswith("RabbitMq"):
                with self.subTest(output=name):
                    self.assertNotIn("Condition", output)
                    self.assertNotIn("RabbitMqInstance", str(output))
        self.assertEqual(self.template["Outputs"]["RabbitMqPrivateIp"]["Value"], {"Fn::GetAtt": "BackendInstanceAz1.PrivateIp"})
        self.assertEqual(self.template["Outputs"]["RabbitMqAz2PrivateIp"]["Value"], {"Fn::GetAtt": "BackendInstanceAz2.PrivateIp"})
        self.assertEqual(self.renderer.render(self.template["Outputs"]["RabbitMqAddresses"]["Value"]), "10.0.0.100:5672,10.0.0.116:5672")

    def test_broker_password_is_required(self):
        password = self.template["Parameters"]["RabbitMqPassword"]
        self.assertNotIn("Default", password)
        self.assertEqual(password["MinLength"], 12)
        self.assertTrue(password["NoEcho"])

    def test_smtp_password_has_no_character_restriction(self):
        password = self.template["Parameters"]["MailPassword"]
        self.assertNotIn("AllowedPattern", password)
        self.assertNotIn("AllowedValues", password)
        self.assertTrue(password["NoEcho"])
        self.assertEqual(password["MinLength"], 1)
        for name in ("DatabasePassword", "RabbitMqPassword", "AdminPassword"):
            self.assertIn("AllowedPattern", self.template["Parameters"][name])

    def test_smtp_password_is_encoded_before_shell_interpolation(self):
        source, variables = self.template["Resources"]["SwarmManagerInstance"]["Properties"]["UserData"]["Fn::Base64"]["Fn::Sub"]
        self.assertNotIn("${MailPassword}", source)
        self.assertEqual(variables["MailPasswordBase64"], {"Fn::Base64": {"Ref": "MailPassword"}})

    def test_smtp_secret_normalizes_only_gmail_display_spaces(self):
        cases = (
            ("remetente@gmail.com", "xxxx xxxx xxxx xxxx", "xxxxxxxxxxxxxxxx"),
            ("remetente@gmail.com", "xxxxxxxxxxxxxxxx", "xxxxxxxxxxxxxxxx"),
            ("remetente@GoogleMail.COM", "abcd efgh ijkl mnop", "abcdefghijklmnop"),
            ("remetente@example.com", "a b'\"$()\\;`<>\né", "a b'\"$()\\;`<>\né"),
        )
        for username, password, expected in cases:
            with self.subTest(username=username):
                renderer = Renderer(self.template, MailUsername=username, MailPassword=password)
                script = renderer.render(self.template["Resources"]["SwarmManagerInstance"]["Properties"]["UserData"]["Fn::Base64"])
                pipeline = script.split("# Base64", 1)[1].split("# Libera", 1)[0]
                encoded = re.search(r"printf '%s' '([^']*)' \| base64 --decode", pipeline).group(1)
                command = re.search(r"python3 -c '([^']*)' '([^']*)'", pipeline)
                result = subprocess.run(
                    [sys.executable, "-c", command.group(1), command.group(2)],
                    input=base64.b64decode(encoded), capture_output=True, check=True,
                )
                self.assertEqual(result.stdout, expected.encode("utf-8"))
                self.assertEqual(result.stderr, b"")
                self.assertIn("| docker secret create codetracker-mail-password -", pipeline)

    def test_broker_memory_limit_leaves_headroom_on_medium(self):
        for name in ("BackendInstanceAz1", "BackendInstanceAz2"):
            script = self.script(name)
            self.assertIn("--memory 1g", script)
            self.assertIn("vm_memory_high_watermark {absolute,536870912}", script)
        script = self.script("SwarmManagerInstance")
        services = yaml.safe_load(self.renderer.render(
            self.template["Resources"]["SwarmManagerInstance"]["Metadata"]["StackCompose"]
        ))["services"]
        backend = services["backend"]["deploy"]
        etiquetas = services["etiquetas"]["deploy"]
        backend_mib = int(backend["resources"]["limits"]["memory"].removesuffix("M"))
        etiquetas_mib = int(etiquetas["resources"]["limits"]["memory"].removesuffix("M"))
        redis_mib = int(services["redis"]["deploy"]["resources"]["limits"]["memory"].removesuffix("M"))
        total_mib = backend["placement"]["max_replicas_per_node"] * backend_mib + etiquetas_mib + redis_mib + 1024
        self.assertLessEqual(total_mib, 4096 - 768)


if __name__ == "__main__":
    unittest.main()


