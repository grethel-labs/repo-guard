"""Stands in for Renovate in tests: reads the configuration, writes a report."""

import json
import os
import pathlib
import sys

config = json.loads(pathlib.Path(os.environ["RENOVATE_CONFIG_FILE"]).read_text())
report = json.loads(pathlib.Path(os.environ["FAKE_RENOVATE_REPORT"]).read_text())
seen = pathlib.Path(os.environ["FAKE_RENOVATE_SEEN"])
with seen.open("a") as file:
    file.write(json.dumps({"config": config, "token": os.environ["RENOVATE_TOKEN"]}) + "\n")
print(f"INFO: using token {os.environ['RENOVATE_TOKEN']}")
print(f"INFO: repository {config['repositories'][0]} finished")
if config["repositories"][0].endswith("/broken"):
    sys.exit(1)
pathlib.Path(config["reportPath"]).write_text(json.dumps(report))
