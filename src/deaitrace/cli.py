"""净痕 Studio · PureTrace 命令行入口。

用法示例：
  python deai.py score samples/ai_sample.txt
  python deai.py humanize samples/ai_sample.txt --style academic --strength 2 -o out.txt
  python deai.py code samples/ai_sample.cpp --strength 2 -o out.cpp
  python deai.py inspect photo.jpg
  python deai.py scrub photo.jpg -o clean.jpg
  python deai.py serve --port 8765
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

from . import (
    __app_en__,
    __app_name__,
    __version__,
    codeops,
    custom,
    mediaops,
    score,
    textops,
)


def _read_input(path: str) -> str:
    if path == "-":
        return sys.stdin.read()
    return textops.read_text_file(path)


def _write_output(text: str, output: str | None) -> None:
    if output:
        with open(output, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
    else:
        print(text)


def _cmd_score(args: argparse.Namespace) -> int:
    text = _read_input(args.file)
    res = score.analyze(text)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(score.report(res))
    return 0


def _cmd_humanize(args: argparse.Namespace) -> int:
    if not args.no_custom:
        custom.install(args.rules)
    text = _read_input(args.file)
    before = score.analyze(text)
    res = textops.humanize(
        text,
        style=args.style,
        strength=args.strength,
        seed=args.seed,
        human_touch=args.human_touch,
    )
    after = score.analyze(res["text"])
    _write_output(res["text"], args.output)
    if args.report:
        print(score.report(before, after), file=sys.stderr if not args.output else sys.stdout)
    return 0


def _cmd_code(args: argparse.Namespace) -> int:
    code = _read_input(args.file)
    before = codeops.analyze(code, lang=args.lang)
    if args.analyze_only:
        if args.json:
            print(json.dumps(before, ensure_ascii=False, indent=2))
        else:
            print(codeops.report(before))
        return 0
    res = codeops.deai_code(
        code,
        lang=args.lang,
        strength=args.strength,
        seed=args.seed,
        rename=not args.no_rename,
        scrub_images=not args.no_scrub_images,
    )
    after = codeops.analyze(res["code"], lang=args.lang)
    _write_output(res["code"], args.output)
    if args.report:
        print(codeops.report(before, after), file=sys.stderr if not args.output else sys.stdout)
    return 0


def _cmd_inspect(args: argparse.Namespace) -> int:
    info = mediaops.inspect(args.file)
    print(json.dumps(info, ensure_ascii=False, indent=2))
    return 0


def _cmd_scrub(args: argparse.Namespace) -> int:
    src = args.file
    ext = os.path.splitext(src)[1].lower()
    dst = args.output
    if not dst:
        stem, suffix = os.path.splitext(src)
        dst = f"{stem}_clean{suffix}"

    if ext in (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"):
        res = mediaops.scrub_image(
            src,
            dst,
            mode=args.mode,
            noise=args.noise,
            quality=args.quality,
            crops=args.crops,
        )
    elif ext in (".docx", ".xlsx", ".pptx"):
        res = mediaops.scrub_office(src, dst, author=args.author, scrub_media=not args.keep_media)
    elif ext == ".pdf":
        res = mediaops.scrub_pdf(src, dst)
    else:
        print(f"不支持的文件类型：{ext or '(无扩展名)'}", file=sys.stderr)
        return 2

    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def _cmd_serve(args: argparse.Namespace) -> int:
    from . import webapp

    httpd, url, _state = webapp.start_server(port=args.port, auto_shutdown=False)
    print(f"{__app_name__} Web UI running at {url}", flush=True)
    try:
        while True:
            time.sleep(1.0)
    except KeyboardInterrupt:
        pass
    httpd.shutdown()
    httpd.server_close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="deai",
        description=f"{__app_name__} · {__app_en__} v{__version__} 命令行工具",
    )
    parser.add_argument(
        "-V", "--version",
        action="version",
        version=f"{__app_name__} · {__app_en__} {__version__}",
    )
    sub = parser.add_subparsers(dest="command")

    p_score = sub.add_parser("score", help="评测文本 AI 痕迹分")
    p_score.add_argument("file", help="输入文本路径（- 表示标准输入）")
    p_score.add_argument("--json", action="store_true", help="以 JSON 格式输出结果")
    p_score.set_defaults(func=_cmd_score)

    p_hum = sub.add_parser("humanize", help="净化文本 AI 痕迹")
    p_hum.add_argument("file", help="输入文本路径（- 表示标准输入）")
    p_hum.add_argument("-o", "--output", help="输出文件路径（默认打印到标准输出）")
    p_hum.add_argument(
        "--style",
        choices=("academic", "official", "blog", "plain"),
        default="academic",
        help="目标文体（默认 academic）",
    )
    p_hum.add_argument("--strength", type=int, choices=(0, 1, 2, 3), default=2, help="强度 0~3（默认 2）")
    p_hum.add_argument("--seed", type=int, default=42, help="随机种子（默认 42）")
    p_hum.add_argument("--human-touch", action="store_true", help="注入极短句增强呼吸感")
    p_hum.add_argument("--rules", default=None, help="指定自定义规则文件路径")
    p_hum.add_argument("--no-custom", action="store_true", help="不加载自定义规则文件")
    p_hum.add_argument("--report", action="store_true", help="输出处理前后对比评测报告")
    p_hum.set_defaults(func=_cmd_humanize)

    p_code = sub.add_parser("code", help="评测或净化源码 AI 痕迹")
    p_code.add_argument("file", help="输入源码路径（- 表示标准输入）")
    p_code.add_argument("-o", "--output", help="输出文件路径（默认打印到标准输出）")
    p_code.add_argument("--lang", default="auto", help="源码语言（默认 auto）")
    p_code.add_argument("--strength", type=int, choices=(0, 1, 2, 3), default=2, help="强度 0~3（默认 2）")
    p_code.add_argument("--seed", type=int, default=42, help="随机种子（默认 42）")
    p_code.add_argument("--no-rename", action="store_true", help="不做标识符重命名")
    p_code.add_argument("--no-scrub-images", action="store_true", help="不清理内嵌图片数据")
    p_code.add_argument("--analyze-only", action="store_true", help="仅检测不改写")
    p_code.add_argument("--json", action="store_true", help="配合 --analyze-only 输出 JSON")
    p_code.add_argument("--report", action="store_true", help="输出处理前后对比评测报告")
    p_code.set_defaults(func=_cmd_code)

    p_insp = sub.add_parser("inspect", help="检测图片/文档元数据与隐藏痕迹")
    p_insp.add_argument("file", help="目标文件路径")
    p_insp.set_defaults(func=_cmd_inspect)

    p_scrub = sub.add_parser("scrub", help="清理图片/Office/PDF 元数据痕迹")
    p_scrub.add_argument("file", help="输入文件路径")
    p_scrub.add_argument("-o", "--output", help="输出文件路径（默认同目录 *_clean.*）")
    p_scrub.add_argument("--mode", default="reencode", help="图片清理模式（默认 reencode）")
    p_scrub.add_argument("--noise", type=float, default=1.0, help="图片扰动强度（默认 1.0）")
    p_scrub.add_argument("--quality", type=int, default=92, help="JPEG/WebP 质量（默认 92）")
    p_scrub.add_argument("--crops", type=int, default=0, help="边缘裁切像素（默认 0）")
    p_scrub.add_argument("--author", default="User", help="Office 清理后作者名（默认 User）")
    p_scrub.add_argument("--keep-media", action="store_true", help="Office 清理时保留内嵌图片元数据")
    p_scrub.set_defaults(func=_cmd_scrub)

    p_serve = sub.add_parser("serve", help="启动本地离线 Web UI 服务")
    p_serve.add_argument("--port", type=int, default=0, help="监听端口（0 表示自动分配）")
    p_serve.set_defaults(func=_cmd_serve)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 0
    return int(args.func(args) or 0)


if __name__ == "__main__":
    raise SystemExit(main())
