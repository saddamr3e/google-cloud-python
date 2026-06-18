# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import re
import sys
import tempfile
import subprocess
import concurrent.futures
from pathlib import Path
from typing import Dict, List, Tuple, Set, Any

# --- Paths Configuration ---
TESTING_DIR: Path = Path(__file__).parent.resolve()
TEMPLATES_DIR: Path = TESTING_DIR.parent


def parse_dynamic_packages() -> Dict[str, Dict[str, str]]:
    """Parses package specifications out of a Jinja2 configuration file.

    Extracts package names alongside their defined version bounds.
    
    Returns:
        A dictionary mapping lowercase package names to a dictionary containing
        their 'lower_bound' and 'upper_bound'. For example:
        {"requests": {"lower_bound": "2.28.0", "upper_bound": "3.0.0"}}
    """
    content: str = (TEMPLATES_DIR / "_pypi_packages.j2").read_text()
    
    matches: List[Tuple[str, str, str]] = re.findall(
        r'"package_name":\s*"([^"]+)"[,\s]+"lower_bound":\s*"([^"]+)"[,\s]+"upper_bound":\s*"([^"]+)"',
        content
    )
    return {name: {"lower_bound": lb, "upper_bound": ub} for name, lb, ub in matches}


def run_pip_compile(all_pins: Dict[str, str], python_version: str) -> str:
    """Compiles an abstract dictionary of pinned requirements using `uv pip compile`.

    Args:
        all_pins: Mapping of package names to version constraint suffixes (e.g., "==2.24.2").
        python_version: Target python engine version string (e.g., "3.11").

    Returns:
        The text content of the generated/compiled requirements.txt file.
    """
    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_path: Path = Path(tmp_dir)
        in_file: Path = tmp_path / "requirements.in"
        txt_file: Path = tmp_path / "requirements.txt"
        
        lines: List[str] = []
        for pkg, spec in all_pins.items():
            if any(op in spec for op in ("==", ">=", "<=", ">", "<")):
                lines.append(f"{pkg}{spec}")
            else:
                lines.append(f"{pkg}=={spec}")
            
        in_file.write_text("\n".join(lines) + "\n")
        
        try:
            subprocess.run(
                [
                    sys.executable, "-m",
                    "uv", "pip", "compile",
                    "--python", python_version,
                    "--generate-hashes",
                    "--no-strip-extras",
                    "--output-file", str(txt_file),
                    str(in_file)
                ],
                check=True,
                capture_output=True,
                text=True
            )
        except subprocess.CalledProcessError:
            raise
        
        output: str = txt_file.read_text()
        output = output.replace(str(in_file), "requirements.in")
        return output


def parse_compiled_requirements(
    compiled_text: str, dynamic_package_names: Set[str]
) -> Tuple[List[str], Dict[str, Dict[str, Any]]]:
    """Splits compiled outputs into static blocks vs. critical dynamic package groups.

    Args:
        compiled_text: The raw output direct from uv pip compile.
        dynamic_package_names: A set of package strings to extract for dynamic evaluation.

    Returns:
        A tuple containing:
            1. List of static package text blocks containing pins/hashes.
            2. Dict containing explicit resolved versions and hashes for dynamic dependencies.
    """
    blocks: List[str] = []
    current_block: List[str] = []
    
    for line in compiled_text.splitlines():
        if line.startswith("#") or line.startswith("--"):
            if current_block:
                blocks.append("\n".join(current_block))
                current_block = []
            continue
            
        if not line.strip():
            if current_block:
                blocks.append("\n".join(current_block))
                current_block = []
            continue

        if not line.startswith(" "):
            if current_block:
                blocks.append("\n".join(current_block))
                current_block = []
        
        current_block.append(line)
        
    if current_block:
        blocks.append("\n".join(current_block))
        
    base_blocks: List[str] = []
    dynamic_data: Dict[str, Dict[str, Any]] = {}
    
    for block in blocks:
        match = re.match(r"^([a-zA-Z0-9\-_]+)==([^\s\\]+)", block)
        if not match:
            continue
        pkg_name: str = match.group(1).lower()
        version: str = match.group(2)
        
        if pkg_name in [n.lower() for n in dynamic_package_names]:
            hashes: List[str] = re.findall(r"--hash=sha256:([a-f0-9]{64})", block)
            dynamic_data[pkg_name] = {
                "version": version,
                "hashes": hashes
            }
        else:
            base_blocks.append(block)
            
    return base_blocks, dynamic_data


def format_dynamic_data(dynamic_data: Dict[str, Dict[str, Any]]) -> str:
    """Builds a Jinja2 structural metadata dictionary representing python requirements."""
    lines: List[str] = ["{% set pypi_package_data = {"]
    pkg_entries: List[str] = []
    
    for pkg_name, data in sorted(dynamic_data.items()):
        entry_lines: List[str] = [f'    "{pkg_name}": {{']
        entry_lines.append(f'        "version": "{data["version"]}",')
        entry_lines.append('        "hashes": [')
        
        hash_entries: List[str] = [f'            "{h}"' for h in data["hashes"]]
        entry_lines.append(",\n".join(hash_entries))
        entry_lines.append('        ]')
        entry_lines.append('    }')
        pkg_entries.append("\n".join(entry_lines))
        
    lines.append(",\n".join(pkg_entries))
    lines.append("} %}")
    return "\n".join(lines)


def generate_loop_template() -> str:
    """Returns the Jinja2 rendering logic appended to dynamic template layouts."""
    return f"""{{% for package_tuple, package_info in pypi_packages.items() %}}
{{% if api.naming.warehouse_package_name != package_info.package_name %}}
{{% if api.requires_package(package_tuple) %}}
{{{{ package_info.package_name }}}}=={{{{ pypi_package_data[package_info.package_name].version }}}} \\
{{% for h in pypi_package_data[package_info.package_name].hashes %}}
    --hash=sha256:{{{{ h }}}}{{% if not loop.last %}} \\{{% endif %}}
{{% endfor %}}

{{% endif %}}
{{% endif %}}
{{% endfor %}}"""


def update_template_file(
    template_path: Path, base_blocks: List[str], dynamic_data: Dict[str, Dict[str, Any]], python_version: str
) -> None:
    """Aggregates requirements and outputs a fully structured Jinja2 template file."""
    content_lines: List[str] = [
        "#",
        f"# This file is autogenerated by uv with {python_version}",
        "#",
        "{% from '_pypi_packages.j2' import pypi_packages %}"
    ]
    
    for block in base_blocks:
        content_lines.append(block)
        content_lines.append("")
        
    content_lines.append(format_dynamic_data(dynamic_data))
    content_lines.append(generate_loop_template())
    
    template_path.write_text("\n".join(content_lines) + "\n")


def update_runtime(
    filename: str,
    py_label: str,
    base_pins: Dict[str, str],
    dyn_type: str,
    dynamic_packages: Dict[str, Dict[str, str]],
    python_version: str
) -> None:
    """Orchestrates processing pipeline for a target runtime environment configuration."""
    all_pins: Dict[str, str] = base_pins.copy()
    
    if dyn_type == "lower_bound":
        all_pins.update({pkg: f"=={info['lower_bound']}" for pkg, info in dynamic_packages.items()})
    else:
        all_pins.update({pkg: f"=={int(info['upper_bound'].split('.')[0]) - 1}.*" for pkg, info in dynamic_packages.items()})
        
    try:
        compiled: str = run_pip_compile(all_pins, python_version)
        base_blocks, dynamic_data = parse_compiled_requirements(compiled, set(dynamic_packages.keys()))
        update_template_file(TESTING_DIR / filename, base_blocks, dynamic_data, py_label)
    except Exception:
        pass


def main() -> None:
    """Main execution point mapping out all required environment matrix combinations."""
    dynamic_packages: Dict[str, Dict[str, str]] = parse_dynamic_packages()
    
    base_pins_lower: Dict[str, str] = {
        "google-api-core": "==2.24.2",
        "google-auth": "==2.14.1",
        "grpcio": "==1.59.0",
        "proto-plus": "==1.26.1",
        "protobuf": "==6.33.5"
    }
    
    base_pins_async: Dict[str, str] = base_pins_lower.copy()
    base_pins_async["google-auth"] = "==2.35.0"
    
    base_pins_latest: Dict[str, str] = {
        "google-api-core": ">=2",
        "google-auth": ">=2",
        "grpcio": ">=1",
        "proto-plus": ">=1",
        "protobuf": ">=7",
        "cryptography": ">=0"
    }

    runtimes: List[Tuple[str, str, Dict[str, str], str, str]] = [
        ("requirements-3.10.txt.j2", "Python 3.10", base_pins_lower, "lower_bound", "3.10"),
        ("requirements-3.10-async-rest.txt.j2", "Python 3.10", base_pins_async, "lower_bound", "3.10"),
        ("requirements-3.11.txt.j2", "Python 3.11", base_pins_latest, "latest", "3.11"),
        ("requirements-3.12.txt.j2", "Python 3.12", base_pins_latest, "latest", "3.12"),
        ("requirements-3.13.txt.j2", "Python 3.13", base_pins_latest, "latest", "3.13"),
        ("requirements-3.14.txt.j2", "Python 3.14", base_pins_latest, "latest", "3.14"),
    ]

    with concurrent.futures.ThreadPoolExecutor(max_workers=len(runtimes)) as executor:
        futures = [
            executor.submit(
                update_runtime, r[0], r[1], r[2], r[3], dynamic_packages, r[4]
            )
            for r in runtimes
        ]
        concurrent.futures.wait(futures)


if __name__ == "__main__":
    main()
