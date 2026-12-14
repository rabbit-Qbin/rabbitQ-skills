---
name: gzh-longform-layout
description: 把飞书文档或带图片的 Markdown 转成可调样式、逐图尺寸与边框，并一键复制到微信公众号正文的 HTML。需要图片局部链接或 SVG 互动时配合 gzh-svg-layout。
---

# 公众号长文排版

## 输入与工作流

用户可给飞书文档链接，也可给已导出的 Markdown 与图片。飞书链接先用 `scripts/fetch_feishu.py` 导出 Markdown、图片和同名 `-image-meta.json`；保留原文顺序、加粗、下划线、表格、列表、图片裁切和已有备注。原文没有的图片说明不要补写。

把 Markdown 交给 `scripts/build.py`，由已安装的 `bggg-creator-md2html` 转换后应用长文样式。该转换器是外部依赖，**不包含在此仓库中**；用 `--converter` 指定其 `scripts/convert.js`，或将它安装在 `~/.agents/skills/bggg-creator-md2html/`。Python 依赖见 `requirements.txt`，另需 Node.js；从飞书抓取还需 `lark-cli` 及用户授权。

```text
python scripts/fetch_feishu.py "飞书文档URL" 本地输出目录 --slug article
python scripts/build.py input.md 指定输出.html --config config.json --converter /path/to/bggg-creator-md2html/scripts/convert.js
```

用户指定 HTML 保存位置时，第二个位置参数使用该路径。未指定时放到当前工作目录的任务文件夹。仓库提供 `config.example.json`；账号颜色、固定文末图片和真实链接应写在**仓库外**的本地配置中。`footer_image` 可用相对配置文件的路径。图片特殊设置或单图链接写在 Markdown 同目录的 `文件名-image-overrides.json` 中，以图片序号为键，例如 `{"3":{"kind":"meme","frame":"off","href":"https://example.com"}}`。原稿图片顺序改变后，重新核对这些序号。

若用户已经提供整套图片而不是长文，使用 [gzh-svg-layout](../gzh-svg-layout/SKILL.md) 排序、拼接、设置局部链接和互动。长文中若有图片交互，也可先按该 Skill 制作模块，再插入指定位置。

## 样式与图片

- 正文默认 15px、行高 2、段后 18px、字距 1px。普通加粗保持黑色，下划线保留为细虚线；明确标记的金额等强调使用红色加粗，不保留旧转换器的浅绿色底。
- 一级标题居中，大号浅红编号与标题文字间隔 3px，下面是短灰虚线，段前留白大于段后。二级标题默认左侧短竖线，15px、行高 1.7、段前 40px、段后 16px。预览页左侧可切换标题、下划线、高亮、分点等样式。
- 原稿列表的 `1.`、`1)`、`（1）`、`一、`、圈号和圆点等编号应保留，不让 Markdown 转换器重排。序号和文字使用同一行的内联对齐，复制后检查是否仍居中。
- 飞书 `<grid>/<column>` 每行最多三列；同一列内的多张图片要按原顺序上下排列，不能只取第一张。并排图使用无外框分栏，避免公众号编辑器给表格单元格加灰色边框。普通图片可加浅色圆角边框，表情包默认无框、约占正文宽度 42%。已有备注置于对应图片下方居中，与图片间隔 6px；没有原稿备注时不生成备注。
- 图片宽度使用百分比并限制在正文安全区；每张图保留实际像素宽度 `data-w`。左侧逐图显示缩略图，可定位、调整宽度和边框；三图可选择 2+1 或纵向排列。复制正文使用当前调整后的内联样式。

## 复制与验收

打开 HTML，使用「一键复制整个正文」按钮，获取 `text/html` 富文本；不要直接拖选预览区。至少在 375、414、677px 视口检查没有横向溢出。内嵌图片保证本地预览，**不等于公众号已成功上传图片**。粘贴后须确认公众号处理完成、保存重开、手机预览，核对图片数量与顺序、链接、加粗下划线、列表、段距和文末模块；如有图片丢失，先通过有权限的微信上传流程取得微信图片地址，再替换正文图片源。
