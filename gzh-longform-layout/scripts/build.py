#!/usr/bin/env python3
"""Reuse bggg Markdown conversion, then apply a local account's WeChat layout."""

import argparse
import base64
import copy
from difflib import SequenceMatcher
import json
import mimetypes
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from html import escape
from io import BytesIO

from bs4 import BeautifulSoup, NavigableString
from PIL import Image


def style(tag, **changes):
    current = {}
    for part in tag.get("style", "").split(";"):
        if ":" in part:
            key, value = part.split(":", 1)
            current[key.strip()] = value.strip()
    for key, value in changes.items():
        key = key.replace("_", "-")
        if value is None:
            current.pop(key, None)
        else:
            current[key] = value
    tag["style"] = ";".join(f"{key}:{value}" for key, value in current.items()) + ";"


def apply_source_text_styles(soup, root, annotations, config):
    """Restore Feishu inline styles after the Markdown converter has run."""
    containers = root.find_all("p") + [tag for tag in root.find_all("section")
                                       if not tag.find(["p", "section"]) and tag.get_text(strip=True)]
    for entry in annotations:
        target = entry["text"]
        color = entry.get("color")
        if color and not re.fullmatch(r"#[0-9a-fA-F]{3,8}|rgba?\([\d.,\s%]+\)", color):
            raise ValueError(f"Unsupported Feishu text color: {color}")
        choices = []
        for container in containers:
            nodes = [node for node in container.find_all(string=True) if target in str(node)]
            if nodes:
                score = SequenceMatcher(None, entry["paragraph"].strip(), container.get_text().strip()).ratio()
                choices.append((score, container, nodes))
        if not choices:
            raise RuntimeError(f"Could not place Feishu text style: {target[:40]}")
        _, container, nodes = max(choices, key=lambda item: item[0])
        node = nodes[0]
        if str(node) == target and node.parent.name == "span":
            styled = node.parent
            if color:
                style(styled, color=color)
            if entry.get("bold"):
                style(styled, font_weight="700")
            if entry.get("underline"):
                styled["data-underline"] = ""
                style(styled, text_decoration_line="underline", text_decoration_style="dashed",
                      text_decoration_color=config["muted_accent"], text_decoration_thickness="1px",
                      text_underline_offset="5px")
            continue
        before, after = str(node).split(target, 1)
        styled = soup.new_tag("span")
        styled.string = target
        if color:
            style(styled, color=color)
        if entry.get("bold"):
            style(styled, font_weight="700")
        if entry.get("underline"):
            styled["data-underline"] = ""
            style(styled, text_decoration_line="underline", text_decoration_style="dashed",
                  text_decoration_color=config["muted_accent"], text_decoration_thickness="1px",
                  text_underline_offset="5px")
        if before:
            node.insert_before(NavigableString(before))
        node.insert_before(styled)
        if after:
            node.insert_before(NavigableString(after))
        node.extract()


def data_uri(path):
    kind = mimetypes.guess_type(path.name)[0] or "image/png"
    return f"data:{kind};base64,{base64.b64encode(path.read_bytes()).decode('ascii')}"


def crop_data_uri(src, crop):
    if not crop or not src.startswith("data:image/"):
        return src
    fractions = [float(value) for value in re.findall(r"\d+(?:\.\d+)?", crop)]
    if len(fractions) != 4 or not (0 <= fractions[0] < fractions[2] <= 1 and 0 <= fractions[1] < fractions[3] <= 1):
        raise ValueError(f"Invalid Feishu image crop: {crop}")
    mime = src.split(";", 1)[0][5:]
    output_mime = "image/jpeg" if mime == "image/jpeg" else "image/png"
    with Image.open(BytesIO(base64.b64decode(src.split(",", 1)[1]))) as picture:
        box = (round(fractions[0] * picture.width), round(fractions[1] * picture.height), round(fractions[2] * picture.width), round(fractions[3] * picture.height))
        clipped = picture.crop(box)
        buffer = BytesIO()
        if output_mime == "image/jpeg" and clipped.mode not in ("RGB", "L"):
            clipped = clipped.convert("RGB")
        clipped.save(buffer, format="JPEG" if output_mime == "image/jpeg" else "PNG")
    return f"data:{output_mime};base64,{base64.b64encode(buffer.getvalue()).decode('ascii')}"


def question_blocks(markdown):
    blocks = []

    def replace(match):
        blocks.append([line.strip() for line in match.group(1).splitlines() if line.strip()])
        return f"\n\nGZHQUESTION{len(blocks) - 1}END\n\n"

    return re.sub(r"(?ms)^:::question\s*\n(.*?)\n:::\s*$", replace, markdown), blocks


def absolute_image_paths(markdown, source_dir):
    def replace(match):
        path = match.group(2)
        if path.startswith(("http://", "https://", "data:")) or Path(path).is_absolute():
            return match.group(0)
        return f"![{match.group(1)}]({(source_dir / path).resolve().as_posix()})"

    return re.sub(r"!\[([^\]]*)\]\(([^)]+)\)", replace, markdown)


def extract_grids(markdown):
    grids = []

    def replace(match):
        columns = []
        for ratio, body in re.findall(r'<column width-ratio="([\d.]+)">(.*?)</column>', match.group(1), re.S):
            images = re.findall(r'!\[([^\]]*)\]\(([^)]+)\)', body)
            if images:
                columns.append((float(ratio), images))
        if len(columns) < 2:
            return match.group(0)
        placeholders = []
        for start in range(0, len(columns), 3):
            grids.append(columns[start:start + 3])
            placeholders.append(f"GZHGRID{len(grids)-1}END")
        return "\n\n" + "\n\n".join(placeholders) + "\n\n"

    markdown = re.sub(r'<grid>\s*(.*?)\s*</grid>', replace, markdown, flags=re.S)
    # Feishu exports occasional single-star literal emphasis; do not expose Markdown tokens.
    markdown = re.sub(r'(?<!\*)\*([^*\n]+)\*(?!\*)', r'\1', markdown)
    return markdown, grids


def protect_list_markers(markdown):
    markers = []
    pattern = re.compile(r"^(\s*)([①-⑳]|\d{1,2}[.、．)]|[（(]\d{1,2}[）)]|[一二三四五六七八九十]+[、.．]|[●•·]|[-+*])\s+(.+)$")
    lines = []
    for line in markdown.splitlines():
        match = pattern.match(line)
        if match:
            _, marker, body = match.groups()
            markers.append("●" if marker in ("-", "+", "*") else marker)
            line = f"GZHLIST{len(markers)-1}END {body}"
        lines.append(line)
    return "\n".join(lines) + "\n", markers


def make_grid(soup, columns, index, config):
    group = soup.new_tag("section", style="width:100%;max-width:100%;margin:22px auto 31px;font-size:0;line-height:0;text-align:center;box-sizing:border-box;")
    group["data-grid"] = str(index)
    group["data-layout"] = "side"
    total = sum(ratio for ratio, _ in columns)
    for ratio, images in columns:
        cell_width = f"{ratio / total * 100:.3f}%"
        cell = soup.new_tag("section", style=f"display:inline-block;width:{cell_width};vertical-align:top;padding:0 2px;box-sizing:border-box;line-height:normal;")
        cell["data-grid-column"] = ""
        cell["data-source-ratio"] = cell_width
        for image_index, (alt, path) in enumerate(images):
            item = soup.new_tag("section", style=f"margin:0 0 {'12px' if image_index < len(images) - 1 else '0'};")
            wrap = soup.new_tag("section", style=f"width:100%;margin:0 auto;border:2px solid {config['pale']};border-radius:10px;padding:4px;box-sizing:border-box;")
            wrap["data-image-wrap"] = ""
            img = soup.new_tag("img", src=data_uri(Path(path)), alt=alt, style="display:block;width:100%;height:auto;margin:0 auto;")
            wrap.append(img)
            item.append(wrap)
            cell.append(item)
        group.append(cell)
    return group


def normalize_heading_levels(markdown):
    """Map the source's distinct # depths to H1/H2/H3, without reading title numbers."""
    depths = sorted({len(m.group(1)) for line in markdown.splitlines()
                     if (m := re.match(r"^(#{1,6})\s+", line))})
    lines = []
    for line in markdown.splitlines():
        reference_title = re.sub(r"^#{1,6}\s*", "", line.strip()).strip("* ")
        if reference_title in ("参考资料", "参考文献"):
            lines.append(f"## {reference_title}")
            continue
        match = re.match(r"^(#{1,6})\s+(.+?)\s*$", line)
        if match:
            level, text = match.groups()
            line = f"{'#' * min(depths.index(len(level)) + 1, 3)} {text}"
        lines.append(line)
    return "\n".join(lines) + "\n"


def normalize_reference_citations(markdown):
    return re.sub(r"\$\{\}\^\{((?:\[\d{1,3}\])+)\}\$", r"\1", markdown)


def format_inline_citations(soup, root):
    citation = re.compile(r"(?:\[\d{1,3}\])+")
    for node in list(root.find_all(string=True)):
        if node.parent.find_parent(attrs={"data-reference": True}):
            continue
        parts = re.split(f"({citation.pattern})", str(node))
        if len(parts) == 1:
            continue
        for part in parts:
            if citation.fullmatch(part):
                marker = soup.new_tag("sup", style="font-size:10px;vertical-align:super;line-height:0;color:#666;white-space:nowrap;")
                marker.string = part
                node.insert_before(marker)
            elif part:
                node.insert_before(NavigableString(part))
        node.extract()


def make_heading(soup, text, config):
    outer = soup.new_tag("section", style="margin:58px 0 25px;text-align:center;")
    outer["data-heading-level"] = "1"
    motif = soup.new_tag("section", style="display:none;height:20px;margin:0 0 4px;text-align:left;")
    motif["data-heading-motif"] = ""
    motif.append(BeautifulSoup(
        f'<span style="display:inline-block;width:76px;height:18px;background:{config["accent"]};clip-path:polygon(0 0,100% 0,88% 100%,0 100%);"></span>'
        f'<span style="display:inline-block;width:7px;height:20px;background:{config["accent"]};transform:skew(-25deg);margin-left:1px;"></span>'
        f'<span style="display:inline-block;width:4px;height:20px;background:{config["accent"]};transform:skew(-25deg);margin-left:6px;"></span>', "html.parser"))
    outer.append(motif)
    box = soup.new_tag("section", style="display:block;max-width:100%;box-sizing:border-box;text-align:center;")
    box["data-heading-box"] = ""
    bar = soup.new_tag("span", style=f"display:none;width:8px;height:30px;background:{config['accent']};vertical-align:middle;margin-right:12px;")
    bar["data-heading-bar"] = ""
    box.append(bar)
    match = re.match(r"^\s*(\d{1,2})\s+(.+)$", text)
    if match:
        n = soup.new_tag("section", style="display:block;margin:0 0 3px;color:#f7d6dd;font-size:62px;line-height:1;font-weight:900;")
        n["data-heading-number"] = ""
        n.string = match.group(1)
        box.append(n)
        text = match.group(2)
    title = soup.new_tag("section", style="display:block;font-size:19px;line-height:1.4;font-weight:800;color:#181818;max-width:100%;")
    title["data-heading-title"] = ""
    title.string = text
    line = soup.new_tag("section", style="display:none;width:100%;border-top:1px solid #d9d9d9;margin:8px auto 0;")
    line["data-heading-line"] = ""
    title.append(line)
    box.append(title)
    outer.append(box)
    source_line = soup.new_tag("section", style="display:block;width:16%;border-top:1px dashed #aaa;margin:9px auto 0;")
    source_line["data-heading-source-line"] = ""
    outer.append(source_line)
    sport_line = soup.new_tag("section", style="display:none;width:18%;border-top:2px solid #e9a5b4;margin:10px 0 0 auto;")
    sport_line["data-heading-sport-line"] = ""
    outer.append(sport_line)
    if not match:
        outer["data-heading-final"] = ""
        outer["style"] = "margin:58px 0 25px;text-align:center;"
        box["style"] = "display:block;max-width:100%;text-align:center;"
        title["style"] = "display:inline-block;font-size:19px;line-height:1.4;font-weight:800;color:#181818;max-width:100%;"
    return outer


def make_secondary_heading(soup, text, config):
    outer = soup.new_tag("section", style="margin:30px 0 16px;line-height:24px;")
    outer["data-heading-level"] = "2"
    box = soup.new_tag("span", style="display:inline-block;max-width:100%;box-sizing:border-box;padding:8px 0;vertical-align:top;")
    box["data-heading-box"] = ""
    bar = soup.new_tag("span", style=f"display:none;width:8px;height:24px;background:{config['accent']};vertical-align:middle;margin-right:10px;")
    bar["data-heading-bar"] = ""
    box.append(bar)
    match = re.match(r"^\s*([①-⑳]|\d{1,2}[.、．)])\s*(.*)$", text)
    if match:
        mark = soup.new_tag("span", style=f"display:inline-block;vertical-align:baseline;margin-right:8px;font-size:20px;line-height:24px;font-weight:800;color:{config['accent']};")
        mark["data-heading-marker"] = ""
        mark["data-source-marker"] = match.group(1)
        mark.string = match.group(1)
        box.append(mark)
        text = match.group(2)
    text_box = soup.new_tag("span", style="display:inline-block;position:relative;vertical-align:baseline;max-width:100%;line-height:24px;")
    title = soup.new_tag("span", style="display:block;font-size:15px;line-height:24px;font-weight:800;color:#181818;")
    title["data-heading-title"] = ""
    title.string = text
    text_box.append(title)
    line = soup.new_tag("span", style="display:block;position:absolute;top:calc(100% + 3px);left:-5px;width:calc(100% + 10px);border-bottom:1px solid #e5e5e5;height:0;")
    line["data-heading-line"] = ""
    text_box.append(line)
    box.append(text_box)
    outer.append(box)
    return outer


def make_question(soup, lines):
    card = soup.new_tag("section", style="border:1px solid #d29aa8;border-radius:8px;margin:30px 0;overflow:hidden;background:#fff;")
    header = soup.new_tag("section", style="background:#fff3f6;padding:13px 18px;font-size:15px;font-weight:800;line-height:1.5;color:#181818;")
    header.string = "💬 互动提问"
    card.append(header)
    body = soup.new_tag("section", style="padding:14px 18px 16px;background:#fff;")
    for index, line in enumerate(lines):
        p = soup.new_tag("p", style=("margin:0;font-size:15px;line-height:1.8;font-weight:700;color:#181818;" if index == 0 else "margin:7px 0 0;font-size:15px;line-height:1.8;color:#777;"))
        p.string = line
        body.append(p)
    card.append(body)
    return card


def make_list_row(soup, marker_text, body_parts, accent):
    row = soup.new_tag("section", style="display:block;line-height:28px;margin:0 0 9px;")
    row["data-ordered-list-row"] = ""
    content = soup.new_tag("span", style="display:inline-block;max-width:100%;box-sizing:border-box;vertical-align:top;padding:8px 0;")
    content["data-list-content"] = ""
    marker_width = max(22, len(marker_text) * 13)
    mark = soup.new_tag("span", style=f"display:inline-block;vertical-align:middle;position:relative;top:-3px;width:{marker_width}px;margin-right:8px;font-size:20px;font-weight:800;line-height:28px;color:{accent};text-align:center;")
    mark.string = marker_text
    mark["data-list-marker"] = marker_text
    mark["data-source-marker"] = marker_text
    body = soup.new_tag("span", style="display:inline;vertical-align:middle;font-size:15px;line-height:28px;color:#303030;")
    for child in body_parts:
        part = copy.deepcopy(child)
        if isinstance(part, NavigableString):
            part = str(part).lstrip("\u00a0 ")
        if part:
            body.append(part)
    bold = body.find(["b", "strong"]) or body.find("span", style=lambda value: value and re.search(r"font-weight:\s*(?:700|bold)", value))
    if bold and bold.get_text(strip=True) == body.get_text(strip=True):
        body["data-list-heading"] = ""
    content.extend([mark, body])
    line = soup.new_tag("span", style="display:block;width:100%;border-bottom:1px solid #e5e5e5;height:0;")
    line["data-list-line"] = ""
    content.append(line)
    row.append(content)
    return row


def transform(soup, root, config, questions, grids, image_meta, list_markers):
    colors = {
        "#f5f7f4": "#ffffff", "#303832": "#303030", "#7a837c": "#777777",
        "#f3f8f1": "#fff3f6", "#eef7eb": "#fff3f6",
        "#57b560": config["accent"], "#2f7d3b": config["accent"],
        "#161a17": "#181818", "#dfe8dd": "#e9e9e9", "#dbe6d8": config["pale"],
    }
    for tag in root.find_all(True):
        if tag.has_attr("style"):
            value = tag["style"]
            for old, new in colors.items():
                value = value.replace(old, new)
            tag["style"] = value
    root["style"] = "max-width:600px;margin:0 auto;padding:28px 15px 46px;background:#fff;text-align:justify;box-sizing:border-box;"

    for p in root.find_all("p"):
        if "font-size:15.5px" in p.get("style", ""):
            style(p, font_size="15px", line_height="2", margin="0 0 18px", letter_spacing="1px", color="#303030", text_align="justify")
    for span in root.find_all("span"):
        value = span.get("style", "")
        if "rgba(87,181,96" in value and re.search(r"\d", span.get_text()):
            style(span, background=None, padding=None, border_radius=None, color=config["accent"], font_weight="700")
        if "text-decoration:underline" in value:
            span["data-underline"] = ""
            style(span, text_decoration_line="underline", text_decoration_style="dashed", text_decoration_color=config["muted_accent"], text_decoration_thickness="1px", text_underline_offset="5px")
        if "box-shadow:inset" in value:
            span["data-highlight"] = ""
            style(span, box_shadow="none", background=config["highlight"], padding="3px 0", border_radius="2px", color="#181818", font_weight="700")

    for tag in list(root.find_all("section", recursive=False)):
        if tag.parent is not root:
            continue
        number = tag.find("section", style=lambda value: value and "font-size:38px" in value)
        if number:
            text_section = number.find_next_sibling("section")
            title = text_section.get_text(" ", strip=True) if text_section else ""
            if title in ("参考资料", "参考文献"):
                box = soup.new_tag("section", style="border:1px solid #e5e5e5;border-radius:7px;padding:14px 17px;margin:31px 0;background:#fbfbfb;color:#555;")
                box["data-reference"] = ""
                label = soup.new_tag("section", style="font-size:13px;line-height:1.6;color:#555;font-weight:400;text-align:center;margin:0 0 10px;")
                label.string = "----------------参考文献----------------"
                box.append(label)
                scroll = soup.new_tag("section", style="max-height:125px;overflow-y:auto;")
                sibling = tag.find_next_sibling()
                while sibling and sibling.name == "p":
                    next_sibling = sibling.find_next_sibling()
                    style(sibling, font_size="12px", line_height="1.45", margin="0 0 5px", letter_spacing="0.4px", color="#555555")
                    for strong in list(sibling.find_all(["b", "strong"])):
                        strong.unwrap()
                    for inline in sibling.find_all(["a", "span"]):
                        style(inline, color="#555555", font_weight="400", background=None, box_shadow=None)
                        if inline.name == "a":
                            style(inline, border_bottom=None, text_decoration="underline", text_decoration_color="#999999")
                    scroll.append(sibling.extract())
                    sibling = next_sibling
                box.append(scroll)
                tag.replace_with(box)
            else:
                tag.replace_with(make_heading(soup, title, config))
            continue
        if re.search(r"(?:^|;)\s*border-left\s*:\s*3px\s+solid\b", tag.get("style", "")):
            tag.replace_with(make_secondary_heading(soup, tag.get_text(" ", strip=True), config))

    for tag in list(root.find_all("section", recursive=False)):
        rows = tag.find_all("p", recursive=False)
        if not rows or not all(p.find("span", recursive=False) for p in rows):
            continue
        if not all(re.fullmatch(r"\d+[.)、．]?|[①-⑳]|[●•·]|[（(]\d+[）)]|[一二三四五六七八九十]+[、.．]", p.find("span", recursive=False).get_text(strip=True)) for p in rows):
            continue
        style(tag, margin="20px 0 24px")
        for p in rows:
            marker = p.find("span", recursive=False)
            p.replace_with(make_list_row(soup, marker.get_text(strip=True), [child for child in p.contents if child is not marker], config["accent"]))

    for p in list(root.find_all("p", recursive=False)):
        if not p.contents:
            continue
        first_node = p.contents[0]
        first = first_node.get_text() if getattr(first_node, "name", None) else str(first_node)
        protected = re.match(r"^\s*GZHLIST(\d+)END\s*", first)
        if protected:
            marker_text = list_markers[int(protected.group(1))]
            if isinstance(first_node, NavigableString):
                body_parts = [first[protected.end():], *p.contents[1:]]
            else:
                remaining = copy.deepcopy(first_node)
                remaining.string = first[protected.end():]
                body_parts = [remaining, *p.contents[1:]]
            p.replace_with(make_list_row(soup, marker_text, body_parts, config["accent"]))
            continue
        match = re.match(r"^\s*([①-⑳]|(?:\d{1,2}|[一二三四五六七八九十]+)[.、．)](?!\d)|[（(](?:\d{1,2}|[一二三四五六七八九十]+)[）)]|[●•·])\s*", first)
        if not match:
            continue
        if isinstance(first_node, NavigableString):
            body_parts = [first[match.end():], *p.contents[1:]]
        else:
            remaining = copy.deepcopy(first_node)
            remaining.string = first[match.end():]
            body_parts = [remaining, *p.contents[1:]]
        p.replace_with(make_list_row(soup, match.group(1), body_parts, config["accent"]))

    for p in list(root.find_all("p")):
        match = re.fullmatch(r"GZHQUESTION(\d+)END", p.get_text(strip=True))
        if match:
            p.replace_with(make_question(soup, questions[int(match.group(1))]))

    for p in list(root.find_all("p")):
        match = re.fullmatch(r"GZHGRID(\d+)END", p.get_text(strip=True))
        if match:
            p.replace_with(make_grid(soup, grids[int(match.group(1))], int(match.group(1)), config))

    for index, img in enumerate(root.find_all("img"), 1):
        img["data-image"] = str(index)
        meta = image_meta[index - 1] if index <= len(image_meta) else {}
        original_src = img.get("src", "")
        original_width = 0
        if original_src.startswith("data:"):
            with Image.open(BytesIO(base64.b64decode(original_src.split(",", 1)[1]))) as original:
                original_width = original.width
        src = crop_data_uri(original_src, meta.get("crop"))
        img["src"] = src
        width = height = 0
        if src.startswith("data:"):
            try:
                with Image.open(BytesIO(base64.b64decode(src.split(",", 1)[1]))) as picture:
                    width, height = picture.size
            except (ValueError, OSError):
                pass
        if width:
            img["data-w"] = str(width)
        square = bool(width and height and 0.95 <= width / height <= 1.05)
        meme = square or bool(re.search(r"表情包|梗图|思考ing|meme|gif", img.get("alt", ""), re.I))
        if meta.get("kind") in ("meme", "image"):
            meme = meta["kind"] == "meme"
        img["data-kind"] = "meme" if meme else "image"
        img["data-original-size"] = f"{width}×{height}"
        in_grid = img.find_parent(attrs={"data-grid": True}) is not None
        wrap = img.find_parent(attrs={"data-image-wrap": True}) if in_grid else img.parent
        if not in_grid:
            try:
                original_display_width = round(original_width * float(meta.get("scale", 0)))
            except (TypeError, ValueError):
                original_display_width = 0
            # The desktop reading area is 600 - 2*22 = 556px. Keep its
            # approximate Feishu size, but use a percentage for phone widths.
            target_width = "42%" if meme else (f"{max(36, min(90, round(original_display_width / 556 * 100)))}%" if original_display_width else "78%")
            img["data-default-width"] = target_width
            wrap["data-image-wrap"] = ""
            style(wrap, width=target_width, max_width="100%", margin="24px auto 33px")
        img["style"] = "width:100%;max-width:100%;height:auto;display:block;margin:0 auto;box-sizing:border-box;"
        frame_on = (not meme) if meta.get("frame") not in ("on", "off") else meta["frame"] == "on"
        wrap["data-frame"] = "on" if frame_on else "off"
        if not frame_on:
            style(wrap, border="0", padding="0", border_radius="0")
        else:
            style(wrap, border=f"2px solid {config['pale']}", border_radius="10px", padding="10px")
        if meta.get("caption"):
            if not in_grid:
                style(wrap, margin_bottom="0")
            caption = soup.new_tag("p", style="font-size:12px;line-height:1.5;color:#777;margin:6px auto 5px;text-align:center;")
            caption.string = meta["caption"]
            wrap.insert_after(caption)
        if meta.get("href"):
            link = soup.new_tag("a", href=meta["href"], style="display:block;text-decoration:none;")
            img.wrap(link)

    format_inline_citations(soup, root)

    footer_module = config.get("footer_module")
    if footer_module:
        module_path = Path(footer_module)
        hotspot_scripts = Path(__file__).resolve().parents[2] / "gzh-svg-layout" / "scripts"
        sys.path.insert(0, str(hotspot_scripts))
        from build_hotspots import render_image
        for panel in json.loads(module_path.read_text(encoding="utf-8")):
            asset = module_path.parent / panel["image"]
            footer = soup.new_tag("section", style="margin:32px 0 0;")
            footer.append(BeautifulSoup(render_image(asset, panel["regions"]), "html.parser"))
            for tile in footer.find_all("img"):
                tile["data-w"] = tile.attrs.pop("width")
                tile.attrs.pop("height")
            for link in footer.find_all("a", href=True):
                label = link.find("img").get("alt", "")
                link["data-hotspot-label"] = label
                link["title"] = f"点击前往{label}"
                link["target"] = "_blank"
                link["rel"] = "noopener noreferrer"
            root.append(footer)

    for key, at_start in (() if footer_module else (("footer_image", False),)):
        path = config.get(key)
        if not path:
            continue
        asset = Path(path).expanduser()
        if not asset.is_file():
            raise FileNotFoundError(f"{key}: {asset}")
        img = soup.new_tag("img", src=data_uri(asset), alt="", style=("display:block;width:124px;max-width:100%;height:auto;margin:0 0 25px;" if at_start else "display:block;width:100%;max-width:100%;height:auto;margin:32px 0 0;"))
        with Image.open(asset) as picture:
            img["data-w"] = str(picture.width)
        if at_start:
            root.insert(0, img)
        else:
            root.append(img)


def shell(fragment, title):
    list_controls = '''<label>序号列表版式<select id="list"><option value="line" selected>文字长度短横线</option><option value="cards">白底细框</option></select></label>
<label>序号列表标识<select id="listmark"><option value="source" selected>原稿序号</option><option value="plain">不带圈的 1/2</option><option value="dot">红色圆点 ●</option></select></label>''' if 'data-ordered-list-row' in fragment else ''
    controls = '''<button id="copy" type="button">一键复制整个正文</button><small id="status">本页图片用于本地预览；公众号后台保存时可能清除内嵌图片，需上传到微信后复核。</small><section class="text-tools-panel"><h2>所选文字样式</h2><small>在右侧同一段内选中文字。再次点击当前样式可取消；清除只作用于所选文字。</small><div class="text-tools"><button type="button" data-text-format="underline">虚线下划线</button><button type="button" data-text-format="black">黑色加粗</button><button type="button" data-text-format="red">红色加粗</button><button type="button" data-text-format="highlight">高亮</button><button type="button" data-text-format="clear">清除所选全部样式</button></div></section><h2>排版样式</h2>
<small>文档标题之外，正文标题按本篇出现的井号数量从少到多分级。</small>
<label>一级标题样式<select id="heading1"><option value="circle">红圈白字序号</option><option value="pale" selected>浅色大数字</option><option value="sport">左上运动元素＋右下横线</option></select></label>
<label>二级标题版式<select id="heading2"><option value="line" selected>文字长度短横线</option><option value="cards">白底细框</option></select></label>
<label>二级标题序号<select id="headingmark"><option value="circle" selected>原稿圈号 ①②</option><option value="plain">不带圈的 1/2</option><option value="bar">左侧红色竖块</option></select></label>
GZHLISTCONTROLS
<label>虚线下划线<select id="underline"><option value="red">柔和玫红虚线</option><option value="gray">灰色虚线</option></select></label>
<label>整字高亮<select id="highlight"><option value="yellow">浅黄</option><option value="pink">浅粉</option><option value="blue">浅蓝</option><option value="mint">浅绿</option></select></label>
<label>参考文献<select id="ref"><option value="plain">白灰底边框模块</option><option value="soft">暖白灰底边框模块</option></select></label>
<label>表格表头<select id="table"><option value="light">浅红底＋黑字</option><option value="red">品牌红底＋白字</option></select></label>
<details><summary>逐张调整图片大小与边框</summary><div id="image-controls"></div></details><details><summary>并排图片布局</summary><div id="grid-controls"></div></details>'''
    controls = controls.replace('GZHLISTCONTROLS', list_controls)
    script = r'''const article=document.querySelector('#article > section'),status=document.querySelector('#status');
const $=(s,r=document)=>r.querySelector(s), $$=(s,r=document)=>[...r.querySelectorAll(s)];
const options=['heading1','heading2','headingmark','underline','highlight','ref','table'];
if($('#list'))options.push('list','listmark');
function apply(){
  const o=Object.fromEntries(options.map(id=>[id,$('#'+id).value]));
  $$('[data-heading-level="1"]',article).forEach(el=>{
    const mode=o.heading1,num=$('[data-heading-number]',el),box=$('[data-heading-box]',el),title=$('[data-heading-title]',el);
    if(el.hasAttribute('data-heading-final')){
      el.style.margin=mode==='circle'?'50px 0 25px':'58px 0 25px';
      el.style.textAlign=mode==='sport'?'left':'center';
      box.style.display=mode==='circle'?'inline-block':'block';
      box.style.textAlign=mode==='sport'?'left':'center';
      title.style.display='inline-block';
      title.style.padding='0';
      title.style.borderRadius='0';
      title.style.background='transparent';
      title.style.color='#181818';
      title.style.fontSize='19px';
      title.style.lineHeight='1.4';
      $('[data-heading-motif]',el).style.display=mode==='sport'?'block':'none';
      $('[data-heading-line]',el).style.display=mode==='circle'?'block':'none';
      $('[data-heading-source-line]',el).style.display=mode==='pale'?'block':'none';
      $('[data-heading-sport-line]',el).style.display=mode==='sport'?'block':'none';
      return;
    }
    el.style.margin=mode==='circle'?'50px 0 25px':'58px 0 25px';el.style.padding=mode==='sport'?'20px 0 24px':'0';$('[data-heading-motif]',el).style.display=mode==='sport'?'block':'none';box.style.display=mode==='circle'?'inline-block':'block';num.style.display='block';num.style.width=mode==='circle'?'52px':'';num.style.height=mode==='circle'?'52px':'';num.style.margin=mode==='circle'?'0 auto 8px':'0 0 3px';num.style.borderRadius=mode==='circle'?'50%':'0';num.style.background=mode==='circle'?'#e00030':'transparent';num.style.color=mode==='circle'?'#fff':'#f7d6dd';num.style.fontSize=mode==='circle'?'26px':'62px';num.style.lineHeight=mode==='circle'?'52px':'1';title.style.display=mode==='circle'?'inline-block':'block';$('[data-heading-line]',el).style.display=mode==='circle'?'block':'none';$('[data-heading-source-line]',el).style.display=mode==='pale'?'block':'none';$('[data-heading-sport-line]',el).style.display=mode==='sport'?'block':'none'
  });
  $$('[data-heading-level="2"]',article).forEach(el=>{const box=$('[data-heading-box]',el),line=$('[data-heading-line]',el),mark=$('[data-heading-marker]',el),bar=$('[data-heading-bar]',el);box.style.display=o.heading2==='cards'?'block':'inline-block';box.style.width=o.heading2==='cards'?'100%':'auto';box.style.border=o.heading2==='cards'?'1px solid #e5e5e5':'0';box.style.borderRadius=o.heading2==='cards'?'6px':'0';box.style.padding=o.heading2==='cards'?'12px 15px':'8px 0';line.style.display=o.heading2==='cards'?'none':'block';bar.style.display=o.headingmark==='bar'?'inline-block':'none';if(mark){const source=mark.dataset.sourceMarker,n='①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮⑯⑰⑱⑲⑳'.indexOf(source)+1;mark.style.display=o.headingmark==='bar'?'none':'inline-block';mark.textContent=o.headingmark==='plain'?(n?String(n):source.replace(/[.、．)]$/,'')):source}});
  $$('[data-underline]',article).forEach(el=>el.style.textDecorationColor=o.underline==='gray'?'#aaa':'#c36c7e');
  const colors={yellow:'#fff6b8',pink:'#ffe7ed',blue:'#e7f2ff',mint:'#e4f5eb'};
  $$('[data-highlight]',article).forEach(el=>{el.style.background=colors[o.highlight];el.style.padding='3px 0';el.style.borderRadius='2px'});
  $$('[data-ordered-list-row]',article).forEach(el=>{const box=$('[data-list-content]',el),line=$('[data-list-line]',el),mark=$('[data-list-marker]',el),source=mark.dataset.sourceMarker,n='①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮⑯⑰⑱⑲⑳'.indexOf(source)+1;box.style.border=o.list==='cards'?'1px solid #e5e5e5':'0';box.style.borderRadius=o.list==='cards'?'6px':'0';box.style.padding=o.list==='cards'?'12px 15px':'8px 0';line.style.display=o.list==='cards'?'none':'block';mark.textContent=o.listmark==='dot'?'●':o.listmark==='plain'?(n?String(n):source.replace(/[.、．)]$/,'')):source;mark.style.fontSize=o.listmark==='dot'?'17px':'20px';mark.style.width=o.listmark==='dot'?'22px':Math.max(22,mark.textContent.length*13)+'px'});
  $$('[data-reference]',article).forEach(el=>el.style.background=o.ref==='soft'?'#fffaf8':'#fbfbfb');
  $$('table:not([data-grid]) th',article).forEach(el=>{el.style.background=o.table==='red'?'#e00030':'#fff3f6';el.style.color=o.table==='red'?'#fff':'#181818'});
}
options.forEach(id=>$('#'+id).addEventListener('change',apply));
function formatSelection(kind){
  const selection=window.getSelection();
  if(!selection.rangeCount||selection.isCollapsed){status.textContent='请先选中右侧正文中的文字。';return}
  const range=selection.getRangeAt(0),start=range.startContainer.nodeType===1?range.startContainer:range.startContainer.parentElement,end=range.endContainer.nodeType===1?range.endContainer:range.endContainer.parentElement;
  const startBlock=start.closest('p,section'),endBlock=end.closest('p,section');
  if(!article.contains(start)||!article.contains(end)||startBlock!==endBlock||range.cloneContents().querySelector('img,a,section,p,sup')){status.textContent='一次只能设置同一段内的纯文字。';return}
  const parent=start.closest('[data-manual-text]');
  const source=start.closest('span');
  const reuse=parent&&parent===end.closest('[data-manual-text]')&&range.toString()===parent.textContent;
  const reuseSource=!reuse&&source&&source===end.closest('span')&&range.toString()===source.textContent;
  if(source&&source===end.closest('span')&&!reuse&&!reuseSource&&(source.hasAttribute('data-manual-text')||source.hasAttribute('data-underline')||source.hasAttribute('data-highlight'))){status.textContent='请选中完整的已格式化文字后再切换样式。';return}
  let span;
  if(reuse){span=parent}else if(reuseSource){
    span=source;span.dataset.manualText='';
    if(span.style.fontWeight==='bold'||parseInt(span.style.fontWeight,10)>=600)span.dataset.weight=/224,\s*0,\s*48|#e00030/i.test(span.style.color)?'red':'black';
    if(span.style.textDecoration.includes('underline'))span.dataset.underline='on';
    if(span.style.background&&!/transparent/i.test(span.style.background))span.dataset.highlight='on';
  }else{span=document.createElement('span');span.dataset.manualText='';span.append(range.extractContents());range.insertNode(span)}
  if(kind==='clear'){
    span.replaceChildren(document.createTextNode(span.textContent));
    delete span.dataset.weight;delete span.dataset.underline;delete span.dataset.highlight;
  }else if(kind==='underline'){
    if(span.dataset.underline==='on')delete span.dataset.underline;else span.dataset.underline='on';
  }else if(kind==='highlight'){
    if(span.dataset.highlight==='on')delete span.dataset.highlight;else span.dataset.highlight='on';
  }else{
    if(span.dataset.weight===kind)delete span.dataset.weight;else span.dataset.weight=kind;
    span.querySelectorAll('span').forEach(child=>{child.style.color='';child.style.fontWeight=''});
  }
  span.style.cssText='';
  if(span.dataset.weight){span.style.fontWeight='700';span.style.color=span.dataset.weight==='red'?'#e00030':'#181818'}
  if(span.dataset.underline==='on'){span.style.textDecorationLine='underline';span.style.textDecorationStyle='dashed';span.style.textDecorationColor=$('#underline').value==='gray'?'#aaa':'#c36c7e';span.style.textDecorationThickness='1px';span.style.textUnderlineOffset='5px'}
  if(span.dataset.highlight==='on'){span.style.background={yellow:'#fff6b8',pink:'#ffe7ed',blue:'#e7f2ff',mint:'#e4f5eb'}[$('#highlight').value];span.style.padding='3px 0';span.style.borderRadius='2px'}
  range.selectNodeContents(span);selection.removeAllRanges();selection.addRange(range);
  status.textContent=kind==='clear'?'已清除所选文字样式。':'已切换所选文字样式；复制时会保留当前格式。';
}
$$('[data-text-format]').forEach(button=>button.addEventListener('mousedown',event=>event.preventDefault()));
$$('[data-text-format]').forEach(button=>button.addEventListener('click',()=>formatSelection(button.dataset.textFormat)));
function imageLabel(img,i){const alt=(img.getAttribute('alt')||'').trim();return '图 '+(i+1)+' · '+(img.dataset.kind==='meme'?'表情包':'图片')+(alt&&alt.length<=12?' · '+alt:'')+' · '+img.dataset.originalSize}
let pinnedImage=null;
function showImage(img,scroll=false){
  $$('.preview-target',article).forEach(el=>{el.classList.remove('preview-target');delete el.dataset.previewNumber});
  $$('.is-current',$('#image-controls')).forEach(el=>el.classList.remove('is-current'));
  if(!img)return;
  const wrap=img.closest('[data-image-wrap]');wrap.classList.add('preview-target');wrap.dataset.previewNumber=img.dataset.image;
  const control=$('[data-control-image="'+img.dataset.image+'"]',$('#image-controls'));if(control)control.classList.add('is-current');
  if(scroll)wrap.scrollIntoView({behavior:'smooth',block:'center'});
}
$$('img[data-image]',article).forEach((img,i)=>{
  const wrap=img.closest('[data-image-wrap]'),inGrid=!!img.closest('[data-grid]'),block=document.createElement('div');
  block.className='image-control';block.dataset.controlImage=img.dataset.image;
  const header=document.createElement('div');header.className='image-control-head';
  const thumb=document.createElement('img');thumb.className='image-control-thumb';thumb.src=img.src;thumb.alt='';thumb.loading='lazy';header.append(thumb);
  const label=document.createElement('strong');label.textContent=imageLabel(img,i);header.append(label);
  const locate=document.createElement('button');locate.type='button';locate.className='locate-button';locate.textContent='定位';locate.addEventListener('click',()=>{pinnedImage=img;showImage(img,true)});header.append(locate);block.append(header);
  block.addEventListener('mouseenter',()=>showImage(img));
  block.addEventListener('mouseleave',()=>showImage(pinnedImage));
  block.addEventListener('focusin',()=>showImage(img));
  const size=document.createElement('select');['28','36','42','50','65','78','90','100'].forEach(v=>size.add(new Option('宽度 '+v+'%',v)));
  const defaultWidth=img.dataset.defaultWidth||'78%',defaultValue=defaultWidth.replace('%','');
  if(!inGrid&&![...size.options].some(o=>o.value===defaultValue))size.add(new Option('飞书原稿约 '+defaultWidth,defaultValue),1);
  size.value=inGrid?'100':defaultValue;
  size.addEventListener('change',()=>{const width=size.value+'%';if(inGrid){img.style.width=width}else{wrap.style.width=width}});block.append(size);
  const frame=document.createElement('select');frame.add(new Option('无边框','off'));frame.add(new Option('浅粉边框','on'));frame.value=wrap.dataset.frame;
  frame.addEventListener('change',()=>{const on=frame.value==='on';wrap.dataset.frame=frame.value;wrap.style.border=on?'2px solid #f7d6dd':'0';wrap.style.borderRadius=on?'10px':'0';wrap.style.padding=on?'10px':'0'});block.append(frame);
  img.addEventListener('click',event=>{if(img.closest('a'))event.preventDefault();pinnedImage=img;block.closest('details').open=true;showImage(img);block.scrollIntoView({behavior:'smooth',block:'nearest'})});
  $('#image-controls').append(block);
});
$$('[data-grid]',article).forEach((grid,i)=>{const cells=$$('[data-grid-column]',grid),block=document.createElement('label');block.textContent='并排图片 '+(i+1);const select=document.createElement('select');select.add(new Option('按飞书原稿并排','side'));if(cells.length===3)select.add(new Option('前两张并排＋第三张居中','twoone'));select.add(new Option('纵向排列','stack'));select.value=grid.dataset.layout;select.addEventListener('change',()=>{const mode=select.value;cells.forEach((cell,j)=>{cell.style.display=mode==='stack'?'block':'inline-block';cell.style.width=mode==='stack'?'82%':mode==='twoone'?(j===2?'70%':'50%'):cell.dataset.sourceRatio;cell.style.margin=mode==='stack'?'0 auto 10px':'0';cell.style.verticalAlign='top'});grid.dataset.layout=mode});block.append(select);$('#grid-controls').append(block)});
apply();
$('#copy').addEventListener('click',async()=>{
  status.textContent='正在复制正文…';
  try{
    const clean=article.cloneNode(true);
    $$('.preview-target',clean).forEach(el=>{el.classList.remove('preview-target');delete el.dataset.previewNumber});
    const html=clean.outerHTML,plain=article.innerText;
    if(navigator.clipboard&&window.ClipboardItem){
      try{
        await navigator.clipboard.write([new ClipboardItem({'text/html':new Blob([html],{type:'text/html'}),'text/plain':new Blob([plain],{type:'text/plain'})})]);
        status.textContent='已复制富文本；请到公众号粘贴并保存复核图片。';return;
      }catch(error){/* Older browsers may require the copy event path. */}
    }
    let copied=false;
    function write(event){if(!event.clipboardData)return;event.clipboardData.setData('text/html',html);event.clipboardData.setData('text/plain',plain);event.preventDefault();copied=true}
    document.addEventListener('copy',write,{once:true});
    try{document.execCommand('copy')}finally{document.removeEventListener('copy',write)}
    status.textContent=copied?'已复制富文本；请到公众号粘贴并保存复核图片。':'复制失败：浏览器未提供富文本剪贴板权限。';
  }catch(error){status.textContent='复制失败：'+(error&&error.message?error.message:String(error))}
});'''
    page = f'''<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{escape(title)}</title><style>
body{{margin:0;background:#f2f2f2;color:#222;font-family:Arial,"Microsoft YaHei",sans-serif}}main{{max-width:1100px;margin:20px auto;display:grid;grid-template-columns:260px minmax(0,1fr);gap:20px;padding:0 14px}}aside{{align-self:start;position:sticky;top:16px;max-height:calc(100vh - 32px);overflow:auto;background:#fff;padding:18px;border:1px solid #e9e9e9;box-sizing:border-box}}aside h2{{font-size:15px;margin:20px 0 13px}}aside label,.image-control{{display:block;font-size:12px;font-weight:700;margin:0 0 13px}}aside select{{display:block;width:100%;margin:5px 0 0;padding:7px;border:1px solid #ddd;background:#fff;color:#333}}aside details{{border-top:1px solid #eee;padding-top:12px;margin-top:14px}}aside summary{{cursor:pointer;font-size:13px;font-weight:700}}aside .text-tools{{display:grid;grid-template-columns:1fr 1fr;gap:6px}}aside .text-tools button{{padding:7px 4px;font-size:12px}}.image-control{{border-top:1px solid #eee;padding:11px 7px 5px;margin:0 -7px;border-radius:6px}}.image-control.is-current{{background:#fff2f5;box-shadow:inset 3px 0 #e00030}}.image-control-head{{display:flex;align-items:center;gap:8px}}.image-control-thumb{{width:46px;height:46px;flex:none;object-fit:cover;border:1px solid #ddd;border-radius:4px}}.image-control strong{{display:block;line-height:1.4;font-size:12px;flex:1;min-width:0}}button{{width:100%;border:0;background:#e00030;color:#fff;padding:12px;font-size:15px;font-weight:700;cursor:pointer}}button.locate-button{{width:auto;flex:none;padding:6px 7px;font-size:11px;background:#fff;color:#c22139;border:1px solid #e7a6b1;border-radius:4px}}small{{display:block;color:#666;line-height:1.5;margin-top:10px}}#article{{background:#fff;min-width:0}}#article .preview-target{{outline:3px solid #e00030;outline-offset:4px;position:relative}}#article .preview-target::after{{content:'图 ' attr(data-preview-number);position:absolute;left:5px;top:5px;background:#e00030;color:#fff;font-size:12px;line-height:1.4;padding:2px 5px;border-radius:3px;z-index:1}}@media(max-width:700px){{main{{display:block;margin:10px auto;padding:0 10px}}aside{{position:static;max-height:none;margin-bottom:12px}}}}</style></head><body><main><aside>{controls}</aside><div id="article">{fragment}</div></main><script>{script}</script></body></html>'''
    hotspot_preview = ('<style>#article a[data-hotspot-label]{outline:2px dashed #e00030;'
                       'outline-offset:-2px;cursor:pointer}#article a[data-hotspot-label]:hover,'
                       '#article a[data-hotspot-label]:focus{outline:3px solid #e00030;'
                       'outline-offset:-3px}</style>')
    return page.replace("</head>", hotspot_preview + "</head>", 1)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("input", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--converter", type=Path, default=Path.home() / ".agents/skills/bggg-creator-md2html/scripts/convert.js")
    args = parser.parse_args()
    config = json.loads(args.config.read_text(encoding="utf-8"))
    for key in ("footer_image", "footer_module"):
        if config.get(key) and not Path(config[key]).is_absolute():
            config[key] = str(args.config.resolve().parent / config[key])
    markdown, questions = question_blocks(normalize_reference_citations(args.input.read_text(encoding="utf-8")))
    meta_path = args.input.with_name(f"{args.input.stem}-image-meta.json")
    image_meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.is_file() else []
    text_styles_path = args.input.with_name(f"{args.input.stem}-text-styles.json")
    text_styles = json.loads(text_styles_path.read_text(encoding="utf-8")) if text_styles_path.is_file() else []
    overrides_path = args.input.with_name(f"{args.input.stem}-image-overrides.json")
    if overrides_path.is_file():
        for number, overrides in json.loads(overrides_path.read_text(encoding="utf-8")).items():
            index = int(number) - 1
            if index < 0:
                raise ValueError(f"Invalid image override index: {number}")
            while len(image_meta) <= index:
                image_meta.append({})
            image_meta[index].update(overrides)
    markdown = absolute_image_paths(markdown, args.input.resolve().parent)
    markdown, grids = extract_grids(markdown)
    markdown = normalize_heading_levels(markdown)
    markdown, list_markers = protect_list_markers(markdown)
    with tempfile.TemporaryDirectory() as temp:
        staged = Path(temp) / args.input.name
        staged.write_text(markdown, encoding="utf-8")
        base = Path(temp) / "base.html"
        result = subprocess.run(["node", str(args.converter), str(staged), "-o", str(base), "--plain-lists", "--keep-heading-numbers"], capture_output=True, text=True, encoding="utf-8", errors="replace")
        if result.returncode:
            raise RuntimeError(result.stderr or result.stdout)
        soup = BeautifulSoup(base.read_text(encoding="utf-8"), "html.parser")
        root = soup.body.find("section")
        if root is None:
            raise RuntimeError("bggg converter did not return an article section")
        transform(soup, root, config, questions, grids, image_meta, list_markers)
        apply_source_text_styles(soup, root, text_styles, config)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(shell(str(root), soup.title.get_text(strip=True)), encoding="utf-8")
        print(json.dumps({"output": str(args.output), "images": len(root.find_all("img")), "paragraphs": len(root.find_all("p"))}, ensure_ascii=False))


if __name__ == "__main__":
    main()
