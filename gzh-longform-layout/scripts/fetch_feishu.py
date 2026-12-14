#!/usr/bin/env python3
"""Fetch a Feishu document as Markdown and download its image tokens locally."""

import argparse
from html import unescape
import json
from pathlib import Path
import re
import shutil
import subprocess


def run_cli(args, cwd=None):
    executable = shutil.which("lark-cli")
    if not executable:
        raise RuntimeError("lark-cli is not installed or is missing from PATH")
    result = subprocess.run([executable, *args], cwd=cwd, capture_output=True, text=True, encoding="utf-8")
    if result.returncode:
        raise RuntimeError(result.stderr or result.stdout)
    response = json.loads(result.stdout)
    if not response.get("ok"):
        raise RuntimeError(str(response.get("error", response)))
    return response["data"]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("url")
    parser.add_argument("output_dir", type=Path)
    parser.add_argument("--slug", default="article")
    args = parser.parse_args()
    output_dir = args.output_dir.resolve()
    assets = output_dir / "assets"
    assets.mkdir(parents=True, exist_ok=True)

    document = run_cli(["docs", "+fetch", "--doc", args.url, "--doc-format", "markdown", "--as", "user"])["document"]
    xml_document = run_cli(["docs", "+fetch", "--doc", args.url, "--doc-format", "xml", "--as", "user"])["document"]
    image_meta = {}
    for tag in re.findall(r"<img\b[^>]*>", xml_document["content"]):
        attrs = dict(re.findall(r'([\w-]+)="([^"]*)"', tag))
        if attrs.get("src"):
            image_meta[attrs["src"]] = {key: unescape(attrs[key]) for key in ("crop", "caption", "scale") if attrs.get(key)}
    markdown = document["content"]
    tokens = {}
    ordered_meta = []

    def replace(match):
        alt, token = match.groups()
        ordered_meta.append(image_meta.get(token, {}))
        if token not in tokens:
            index = len(tokens) + 1
            saved = run_cli(["docs", "+media-download", "--token", token, "--output", f"img_{index:03d}", "--as", "user", "--overwrite"], cwd=assets)["saved_path"]
            image = Path(saved)
            if not image.is_file() or image.resolve().parent != assets:
                raise RuntimeError(f"Image was not saved in the expected folder: {saved}")
            tokens[token] = image.name
        return f"![{alt}](assets/{tokens[token]})"

    markdown = re.sub(r"!\[([^\]]*)\]\(https://feishu\.cn/file/([^)]+)\)", replace, markdown)
    if "https://feishu.cn/file/" in markdown:
        raise RuntimeError("Some Feishu image links were not converted to local files")
    output = output_dir / f"{args.slug}.md"
    output.write_text(markdown, encoding="utf-8")
    (output_dir / f"{args.slug}-image-meta.json").write_text(json.dumps(ordered_meta, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"markdown": str(output), "images": len(tokens), "revision": document.get("revision_id")}, ensure_ascii=False))


if __name__ == "__main__":
    main()
